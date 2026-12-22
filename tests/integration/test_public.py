"""公開口（ADR 0031）を、本物の Server を 2 本の待ち受けで立てて確かめる。"""

import asyncio
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.types import Implementation

from relkb.adapters.home import Home
from relkb.adapters.inbound import server as server_module
from relkb.adapters.inbound.cli import main, public_port
from relkb.adapters.inbound.public import (
    DEFAULT_NETWORKS,
    PUBLIC_INSTRUCTIONS,
    PublicPort,
    parse_networks,
)
from relkb.adapters.inbound.server import Server
from relkb.ports.outbound.page_fetcher import Page, PageFetcher

from .conftest import SOURCE, FakeClock
from .test_fetch_doc import LINE, URL, FakeFetcher
from .test_server import WAIT, Running, calls, free_port, wait_until
from .test_server import call as private_call

PUBLIC_HOST = "relkb-pub.example.ts.net"
# Anthropic の範囲の中のアドレス
INSIDE = "160.79.104.10"


@dataclass
class Both:
    private: Running
    public_url: str
    public_token: str
    server: Server
    thread: threading.Thread


def start_both(
    home: Home, clock: FakeClock, hosts: tuple[str, ...] = (), fetcher: PageFetcher | None = None
) -> Both:
    public = PublicPort(0, frozenset({PUBLIC_HOST}), parse_networks(DEFAULT_NETWORKS))
    server = Server(home, 0, clock, allowed_hosts=hosts, fetcher=fetcher, public=public)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_until(lambda: server.started or not thread.is_alive())
    assert server.started
    assert server.address is not None
    assert server.public_address is not None
    port, public_port_ = server.address[1], server.public_address[1]
    assert port != public_port_
    private = Running(f"http://127.0.0.1:{port}/mcp", home.token(), port)
    return Both(
        private,
        f"http://127.0.0.1:{public_port_}/mcp",
        home.public_token(),
        server,
        thread,
    )


@pytest.fixture
def both(home: Home, clock: FakeClock) -> Iterator[Both]:
    handle = start_both(home, clock)
    yield handle
    handle.server.stop()
    handle.thread.join(WAIT)
    assert not handle.thread.is_alive()


def headers(both: Both, **overrides: str) -> dict[str, str]:
    """公開口に通る要求のヘッダー。overrides で 1 つずつ変える（空の値は外す）。"""
    base = {
        "Authorization": f"Bearer {both.public_token}",
        "Host": PUBLIC_HOST,
        "X-Forwarded-For": INSIDE,
    }
    merged = {**base, **{k.replace("_", "-"): v for k, v in overrides.items()}}
    return {k: v for k, v in merged.items() if v}


def post(url: str, sent: dict[str, str], body: bytes = b"{}") -> tuple[int, str, dict[str, str]]:
    base = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    request = urllib.request.Request(url, data=body, headers={**base, **sent}, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=WAIT) as response:  # noqa: S310
            return response.status, response.read().decode(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), dict(error.headers)


def client(both: Both, name: str = "claude-ai", **overrides: str) -> Client[Any]:
    sent = headers(both, **overrides)
    token = sent.pop("Authorization", "").removeprefix("Bearer ")
    transport = StreamableHttpTransport(both.public_url, headers=sent, auth=token or None)
    return Client(transport, client_info=Implementation(name=name, version="1"))


def public_call(both: Both, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    async def run() -> tuple[bool, str]:
        async with client(both) as session:
            result = await session.call_tool_mcp(tool, arguments)
        (text,) = [block.text for block in result.content]
        return result.is_error, text

    return asyncio.run(run())


def test_the_public_port_lists_only_the_three_read_tools(both: Both) -> None:
    async def run() -> tuple[str | None, dict[str, Any], list[Any]]:
        async with client(both) as session:
            tools = {tool.name: tool.annotations for tool in await session.list_tools()}
            return session.instructions, tools, await session.list_resources()

    instructions, tools, resources = asyncio.run(run())
    assert instructions == PUBLIC_INSTRUCTIONS
    # read_ops は読むだけだが、公開してよい名前に無いので出さない
    assert sorted(tools) == ["history", "read_doc", "search"]
    assert all(a.read_only_hint is True for a in tools.values())
    # スキルは配らない
    assert resources == []


def test_the_public_port_searches_and_records_with_a_public_prefix(both: Both, home: Home) -> None:
    fact = {"text": "relate は組み込みのグラフ DB", "kind": "fact", "sources": [SOURCE]}
    error, text = private_call(both.private, "remember", {**fact, "recheck_days": 30})
    assert error is False, text
    error, text = public_call(both, "search", {"query": "relate"})
    assert error is False
    assert "relate は組み込みのグラフ DB" in text
    assert public_call(both, "history", {"id": "c1"})[0] is False
    # 今の口からの呼び出しは今までどおりの名前、公開口からの呼び出しは public: が付く
    assert [(c.client, c.tool) for c in calls(home)] == [
        ("claude-code", "remember"),
        ("public:claude-ai", "search"),
        ("public:claude-ai", "history"),
    ]


@pytest.mark.parametrize("tool", ["remember", "fetch_doc", "share_procedure", "read_ops"])
def test_tools_outside_the_public_set_do_not_exist_there(both: Both, home: Home, tool: str) -> None:
    arguments = {"text": "x", "kind": "fact", "sources": [SOURCE], "url": "https://example.com/"}
    error, text = public_call(both, tool, arguments)
    assert error is True
    assert f"Unknown tool: '{tool}'" in text
    # 保存先は変わらない（主張も、呼び出しの記録も増えない）
    assert calls(home) == []


def test_the_public_port_refuses_without_the_public_token(both: Both) -> None:
    assert post(both.public_url, headers(both, Authorization=""))[0] == 401
    assert post(both.public_url, headers(both, Authorization="Bearer wrong"))[0] == 401
    # tailnet の合言葉では、公開口に入れない
    tailnet = headers(both, Authorization=f"Bearer {both.private.token}")
    assert post(both.public_url, tailnet)[0] == 401
    # 公開トークンなら MCP の層まで届く（中身が空なので JSON-RPC として断る）
    assert post(both.public_url, headers(both))[0] == 400


def test_the_private_port_refuses_the_public_token(both: Both) -> None:
    auth = {"Authorization": f"Bearer {both.public_token}"}
    status, _, _ = post(both.private.url, auth)
    assert status == 401
    assert post(both.private.url, {"Authorization": f"Bearer {both.private.token}"})[0] == 400


@pytest.mark.parametrize(
    "forwarded",
    [
        "",  # 付いていない
        "203.0.113.5",  # 範囲の外
        "160.79.104.10, 203.0.113.5",  # 最後の値だけを見る
        "not-an-address",
    ],
)
def test_a_source_outside_the_networks_is_refused_before_the_token(
    both: Both, forwarded: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # トークンが無くても 403（送信元をトークンより先に見る）
    status, _, _ = post(both.public_url, headers(both, Authorization="", X_Forwarded_For=forwarded))
    assert status == 403
    line = capsys.readouterr().err.splitlines()[-1]
    assert line.startswith("公開口: 403 ")
    assert line.endswith(" /mcp")


def test_the_last_forwarded_value_inside_the_networks_passes(both: Both) -> None:
    sent = headers(both, X_Forwarded_For="203.0.113.5, 153.61.208.1")
    assert post(both.public_url, sent)[0] == 400


def test_a_host_other_than_the_public_name_is_refused(both: Both) -> None:
    for host in ("evil.example", "127.0.0.1", "localhost", f"{PUBLIC_HOST}.evil.example"):
        assert post(both.public_url, headers(both, Host=host))[0] == 421
    # 名前は大文字小文字とポートを見ない
    assert post(both.public_url, headers(both, Host=f"{PUBLIC_HOST.upper()}:443"))[0] == 400


def test_the_private_port_does_not_take_the_public_name(both: Both) -> None:
    auth = {"Authorization": f"Bearer {both.private.token}", "Host": PUBLIC_HOST}
    assert post(both.private.url, auth)[0] == 421


def test_too_many_requests_get_429_with_retry_after(
    both: Both, capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(60):
        assert post(both.public_url, headers(both))[0] == 400
    status, _, sent = post(both.public_url, headers(both))
    assert status == 429
    assert 1 <= int(sent["retry-after"]) <= 60
    assert capsys.readouterr().err.splitlines()[-1] == f"公開口: 429 {INSIDE} /mcp"
    # トークンが合った要求は全体で 1 つの枠（claude.ai は誰のコネクタでも同じ範囲から来る）
    assert post(both.public_url, headers(both, X_Forwarded_For="160.79.104.11"))[0] == 429


def test_ten_failed_tokens_lock_out_only_failures_of_the_source(
    both: Both, capsys: pytest.CaptureFixture[str]
) -> None:
    wrong = headers(both, Authorization="Bearer wrong")
    for _ in range(10):
        assert post(both.public_url, wrong)[0] == 401
    err = capsys.readouterr().err
    # トークンの値は書かない
    assert "wrong" not in err
    assert err.splitlines()[-1] == f"公開口: 401 {INSIDE} /mcp"
    # 11 回目の失敗は、照合の結果を返さずに断る
    status, _, sent = post(both.public_url, wrong)
    assert status == 429
    assert 1 <= int(sent["retry-after"]) <= 600
    # 正しいトークンの要求は締め出さない。別の送信元の失敗は別に数える
    assert post(both.public_url, headers(both))[0] == 400
    assert (
        post(
            both.public_url,
            headers(both, Authorization="Bearer x", X_Forwarded_For="160.79.104.11"),
        )[0]
        == 401
    )


def test_the_public_port_refuses_a_body_over_one_megabyte(both: Both) -> None:
    status, text, _ = post(both.public_url, headers(both), b"[" + b" " * (1024 * 1024) + b"]")
    assert status == 413
    assert text.splitlines()[0] == "rejected: too_long"


def test_the_private_port_keeps_every_tool(both: Both) -> None:
    # 公開口を開いても、今の口の作りは変わらない（全部のツール・合言葉・名乗る名前）
    async def run() -> tuple[int, str | None, str | None]:
        async with Client(both.private.url, auth=both.private.token) as session:
            tools = await session.list_tools()
            private = session.server_info
        async with client(both) as public:
            exposed = public.server_info
        return len(tools), private and private.name, exposed and exposed.name

    # 公開口は別の名前で名乗る（呼び出しの記録の public: は、この名前で見分ける）
    assert asyncio.run(run()) == (15, "relkb", "relkb-public")


def test_the_public_token_file_is_private(home: Home) -> None:
    with home.lock():
        token = home.public_token()
    assert (home.root / "public-token").stat().st_mode & 0o777 == 0o600
    assert len(bytes.fromhex(token)) == 32
    assert token != home.token()
    assert home.public_token() == token


def test_a_broken_public_token_file_stops_the_start(
    home: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setenv("RELKB_PUBLIC_PORT", "0")
    monkeypatch.setenv("RELKB_PUBLIC_HOSTS", PUBLIC_HOST)
    home.root.mkdir(parents=True)
    home.public_token_file.write_text("abc\n", encoding="utf-8")
    assert main(["serve"]) == 1
    last = capsys.readouterr().err.splitlines()[-1]
    # 合言葉と公開トークンのどちらを作り直すのかを名指しし、中身は書き換えない
    assert last.startswith(f"公開トークンのファイル（{home.public_token_file}）の形が違う")
    assert home.public_token_file.read_text(encoding="utf-8") == "abc\n"


def test_without_the_setting_only_one_port_is_opened(
    home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELKB_PUBLIC_PORT", raising=False)
    assert public_port() is None
    server = Server(home, 0, clock)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_until(lambda: server.started or not thread.is_alive())
    try:
        assert server.public_address is None
        assert not home.public_token_file.exists()
    finally:
        server.stop()
        thread.join(WAIT)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"RELKB_PUBLIC_PORT": "x"}, "RELKB_PUBLIC_PORT は 0〜65535 の整数にする"),
        ({"RELKB_PUBLIC_PORT": "65536"}, "RELKB_PUBLIC_PORT は 0〜65535 の整数にする"),
        ({"RELKB_PUBLIC_HOSTS": " , "}, "RELKB_PUBLIC_HOSTS に公開の名前を書く"),
        *(
            ({"RELKB_PUBLIC_HOSTS": f"a{mark}ts.net"}, "名前だけを書く")
            for mark in ("*", "?", "[", "]", ":", "/")
        ),
        ({"RELKB_ALLOWED_HOSTS": "x.ts.net, A.ts.net"}, "RELKB_ALLOWED_HOSTS に書かない"),
        ({"RELKB_PUBLIC_NETWORKS": "160.79.104.1/21"}, "ホストの部分は 0 にする"),
        ({"RELKB_PUBLIC_NETWORKS": "nope"}, "ホストの部分は 0 にする"),
    ],
)
def test_a_bad_public_setting_is_refused(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], message: str
) -> None:
    monkeypatch.delenv("RELKB_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("RELKB_PUBLIC_NETWORKS", raising=False)
    base = {"RELKB_PUBLIC_PORT": "0", "RELKB_PUBLIC_HOSTS": "a.ts.net"}
    for name, value in {**base, **env}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=message):
        public_port()


def test_a_bad_public_setting_stops_the_start_with_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELKB_PORT", str(free_port()))
    monkeypatch.setenv("RELKB_PUBLIC_PORT", "x")
    assert main(["serve"]) == 1
    assert capsys.readouterr().err == (
        "RELKB_PUBLIC_PORT は 0〜65535 の整数にする（受け取った値: x）\n"
    )


def test_a_loopback_last_forwarded_value_is_not_skipped(both: Both) -> None:
    # 最後の値だけを見る。uvicorn の書き換えのように、信じる相手（127.0.0.1）を飛ばして手前の値を使わない
    sent = headers(both, X_Forwarded_For=f"{INSIDE}, 127.0.0.1")
    assert post(both.public_url, sent)[0] == 403


def test_the_private_port_still_honors_forwarded_proto(home: Home, clock: FakeClock) -> None:
    # 公開口を開いても、今の口は uvicorn と同じく X-Forwarded-Proto を見る（tailscale serve は https で受けて
    # http で中継するので、ブラウザの https の Origin を、要求先と同じものとして受け付ける）
    handle = start_both(home, clock, ("kb.example.ts.net",))
    try:
        sent = {
            "Authorization": f"Bearer {handle.private.token}",
            "Host": "kb.example.ts.net",
            "Origin": "https://kb.example.ts.net",
        }
        assert post(handle.private.url, {**sent, "X-Forwarded-Proto": "https"})[0] == 400
        assert post(handle.private.url, sent)[0] == 403
    finally:
        handle.server.stop()
        handle.thread.join(WAIT)


def test_public_port_reads_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELKB_PUBLIC_PORT", " 8766 ")
    monkeypatch.setenv("RELKB_PUBLIC_HOSTS", " Relkb-Pub.example.ts.net , ,b.example ")
    monkeypatch.delenv("RELKB_PUBLIC_NETWORKS", raising=False)
    monkeypatch.delenv("RELKB_ALLOWED_HOSTS", raising=False)
    found = public_port()
    assert found is not None
    assert found.port == 8766
    assert found.hosts == {"relkb-pub.example.ts.net", "b.example"}
    assert [str(n) for n in found.networks] == ["160.79.104.0/21", "153.61.208.0/20"]
    monkeypatch.setenv("RELKB_PUBLIC_NETWORKS", "10.0.0.0/8")
    found = public_port()
    assert found is not None
    assert [str(n) for n in found.networks] == ["10.0.0.0/8"]


def test_both_ports_reject_bad_input_and_record_it(both: Both, home: Home) -> None:
    # 2 本で開いても、どちらの口も入力の形の検査と記録を同じ作りで持つ（時計と保存先を渡している）
    bad = {"query": "relate", "limit": "3"}
    for error, text in (
        private_call(both.private, "search", bad),
        public_call(both, "search", bad),
    ):
        assert error is True
        assert text.splitlines()[0] == "rejected: bad_value"
    assert [(c.client, c.tool, c.outcome) for c in calls(home)] == [
        ("claude-code", "search", "bad_value"),
        ("public:claude-ai", "search", "bad_value"),
    ]


def test_fetch_doc_still_works_on_the_private_port(home: Home, clock: FakeClock) -> None:
    fake = FakeFetcher()
    fake.pages[URL] = Page(URL, "ページの題", f"{LINE}\n本文\n", "direct")
    handle = start_both(home, clock, fetcher=fake)
    try:
        error, text = private_call(handle.private, "fetch_doc", {"url": URL})
        assert error is False, text
        assert "doc:d1" in text
        assert fake.urls == [URL]
    finally:
        handle.server.stop()
        handle.thread.join(WAIT)


def test_serve_passes_the_public_setting_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passed: list[dict[str, Any]] = []

    class FakeServer:
        def __init__(self, home: Home, port: int, **options: Any) -> None:
            passed.append(options)

        def run(self) -> None:
            pass

    monkeypatch.setattr(server_module, "Server", FakeServer)
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.delenv("RELKB_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("RELKB_PUBLIC_NETWORKS", raising=False)
    monkeypatch.setenv("RELKB_PUBLIC_PORT", "0")
    monkeypatch.setenv("RELKB_PUBLIC_HOSTS", "a.ts.net")
    assert main(["serve"]) == 0
    monkeypatch.delenv("RELKB_PUBLIC_PORT")
    assert main(["serve"]) == 0
    expected = PublicPort(0, frozenset({"a.ts.net"}), parse_networks(DEFAULT_NETWORKS))
    assert passed[0]["public"] == expected
    # 設定が無ければ、公開口を足す前と同じ引数で作る
    assert "public" not in passed[1]
