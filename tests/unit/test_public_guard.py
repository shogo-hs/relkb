"""公開口（ADR 0031）の守りの判定を、サーバーを立てずに確かめる。"""

import asyncio
from ipaddress import ip_address
from typing import Any

import pytest

from relkb.adapters.inbound.public import (
    DEFAULT_NETWORKS,
    FAILURES,
    PER_DAY,
    PER_MINUTE,
    Counter,
    Limits,
    PublicPort,
    Window,
    guard_public,
    host_of,
    parse_networks,
    source_of,
)

TOKEN = "a" * 64
HOST = "relkb-pub.example.ts.net"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def scope(peer: str = "127.0.0.1", *headers: tuple[bytes, bytes]) -> dict[str, Any]:
    return {"type": "http", "client": (peer, 5000), "headers": list(headers), "path": "/mcp"}


def test_the_limits_are_the_decided_values() -> None:
    # 2026-12-05 に決めた値（1 分 60 回・1 日 2,000 回、照合の失敗は送信元ごとに 10 分 10 回）
    assert Window(60, 60) == PER_MINUTE
    assert Window(2000, 86400) == PER_DAY
    assert Window(10, 600) == FAILURES
    assert DEFAULT_NETWORKS == ("160.79.104.0/21", "153.61.208.0/20")


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        # ループバックからは、X-Forwarded-For の最後の値
        ("127.0.0.1", [b"160.79.104.1"], "160.79.104.1"),
        ("127.0.0.1", [b"1.2.3.4, 160.79.104.1"], "160.79.104.1"),
        ("127.0.0.1", [b"1.2.3.4,160.79.104.1 "], "160.79.104.1"),
        ("127.0.0.1", [b"1.2.3.4, 5.6.7.8, 160.79.104.1"], "160.79.104.1"),
        # 同じヘッダーが 2 つあれば、つないで最後
        ("127.0.0.1", [b"160.79.104.1", b"9.9.9.9"], "9.9.9.9"),
        ("127.0.0.2", [b"160.79.104.1"], "160.79.104.1"),
        ("::1", [b"160.79.104.1"], "160.79.104.1"),
        # IPv4 を写した IPv6 は IPv4 にする
        ("127.0.0.1", [b"::ffff:160.79.104.1"], "160.79.104.1"),
        ("::ffff:127.0.0.1", [b"160.79.104.1"], "160.79.104.1"),
        # 無い・空・壊れている・最後が空
        ("127.0.0.1", [], None),
        ("127.0.0.1", [b""], None),
        ("127.0.0.1", [b"nope"], None),
        ("127.0.0.1", [b"160.79.104.1,"], None),
        ("127.0.0.1", [b"\xff"], None),
        # ループバックでない相手の X-Forwarded-For は信じない
        ("203.0.113.5", [b"160.79.104.1"], "203.0.113.5"),
        ("160.79.104.1", [b"203.0.113.5"], "160.79.104.1"),
        ("nope", [b"160.79.104.1"], None),
    ],
)
def test_source_of(peer: str, forwarded: list[bytes], expected: str | None) -> None:
    found = source_of(scope(peer, *((b"x-forwarded-for", value) for value in forwarded)))
    assert found == (ip_address(expected) if expected else None)


def test_source_of_without_a_client_is_none() -> None:
    assert source_of({"type": "http", "client": None, "headers": []}) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (b"relkb-pub.example.ts.net", "relkb-pub.example.ts.net"),
        (b"Relkb-Pub.Example.ts.net:443", "relkb-pub.example.ts.net"),
        (None, ""),
    ],
)
def test_host_of(value: bytes | None, expected: str) -> None:
    headers = [(b"host", value)] if value is not None else []
    assert host_of(scope("127.0.0.1", *headers)) == expected


@pytest.mark.parametrize(
    ("address", "inside"),
    [
        ("160.79.104.0", True),
        ("160.79.111.255", True),
        ("160.79.112.0", False),
        ("160.79.103.255", False),
        ("153.61.208.0", True),
        ("153.61.223.255", True),
        ("153.61.224.0", False),
        ("153.61.207.255", False),
    ],
)
def test_the_default_networks_have_exact_edges(address: str, inside: bool) -> None:
    networks = parse_networks(DEFAULT_NETWORKS)
    assert any(ip_address(address) in network for network in networks) is inside


def test_a_counter_allows_count_in_the_window_and_tells_how_long_to_wait() -> None:
    clock = Clock()
    counter = Counter(Window(3, 60), clock)
    key = ip_address("160.79.104.1")
    assert counter.wait(key) == 0
    for step in range(3):
        assert counter.wait(key) == 0
        counter.add(key)
        clock.now += 10 * (step + 1)
    # 1000・1010・1030 に数えて今は 1060。最も古い 1000 が窓を出る 1060 ちょうどで空く
    assert counter.wait(key) == 0
    counter.add(key)
    # 1010・1030・1060。1010 が出る 1070 まで 10 秒
    assert counter.wait(key) == 10
    clock.now += 9.5
    assert counter.wait(key) == 1
    clock.now += 0.5
    assert counter.wait(key) == 0
    # 送信元ごとに別に数える
    assert counter.wait(ip_address("160.79.104.2")) == 0


def test_limits_take_the_longest_wait_and_count_only_admitted() -> None:
    clock = Clock()
    limits = Limits(clock)
    for _ in range(60):
        assert limits.admit() == 0
    assert limits.admit() == 60
    # あと 1 秒（切り上げ）待つ間も断る
    clock.now += 59.5
    assert limits.admit() == 1
    # 断った要求は数えないので、1 分たてば 60 回通る
    clock.now += 0.5
    for _ in range(60):
        assert limits.admit() == 0
    assert limits.admit() > 0


def test_the_day_limit_holds_across_minutes() -> None:
    clock = Clock()
    limits = Limits(clock)
    for _ in range(2000):
        assert limits.admit() == 0
        clock.now += 1.5
    # 1 分の窓には 40 回しかないが、1 日の窓は 2,000 回で埋まっている
    wait = limits.admit()
    assert wait == 86400 - 3000
    clock.now = 1000 + 86400
    assert limits.admit() == 0


def test_failures_lock_only_failures_of_the_source_for_ten_minutes() -> None:
    clock = Clock()
    limits = Limits(clock)
    key = ip_address("160.79.104.1")
    for _ in range(10):
        assert limits.fail(key) == 0
    assert limits.fail(key) == 600
    # 締め出し中の失敗は数えないので、10 分で空く
    clock.now += 599.5
    assert limits.fail(key) == 1
    # トークンが合った要求の枠と、別の送信元の失敗は締め出さない
    assert limits.admit() == 0
    assert limits.fail(ip_address("160.79.104.2")) == 0
    clock.now += 0.5
    assert limits.fail(key) == 0


def run_guard(
    request: dict[str, Any], limits: Limits | None = None
) -> tuple[int, dict[bytes, bytes], bool]:
    """守りに要求を 1 つ通し、返事の状態・ヘッダー・中のアプリまで届いたかを返す。"""
    reached = False

    async def app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal reached
        reached = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    public = PublicPort(0, frozenset({HOST}), parse_networks(DEFAULT_NETWORKS))
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(guard_public(app, TOKEN, public, limits)(request, receive, send))
    return sent[0]["status"], dict(sent[0]["headers"]), reached


def good(**changes: bytes | None) -> dict[str, Any]:
    headers = {
        b"authorization": b"Bearer " + TOKEN.encode(),
        b"host": HOST.encode(),
        b"x-forwarded-for": b"160.79.104.1",
    }
    for name, value in changes.items():
        key = name.replace("_", "-").encode()
        if value is None:
            headers.pop(key)
        else:
            headers[key] = value
    return scope("127.0.0.1", *headers.items())


def test_the_guard_lets_a_good_request_through() -> None:
    assert run_guard(good()) == (200, {}, True)


def test_the_guard_checks_the_source_first(capsys: pytest.CaptureFixture[str]) -> None:
    status, _, reached = run_guard(
        good(x_forwarded_for=b"203.0.113.5", host=b"x", authorization=None)
    )
    assert (status, reached) == (403, False)
    assert capsys.readouterr().err == "公開口: 403 203.0.113.5 /mcp\n"
    run_guard(good(x_forwarded_for=None))
    assert capsys.readouterr().err == "公開口: 403 送信元不明 /mcp\n"


def test_a_refused_path_cannot_control_the_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    # 認証の前の相手が、題の書き換え・行の消去・文字の向きの反転を、ログに入れられないように
    request = good(x_forwarded_for=b"203.0.113.9")
    run_guard({**request, "path": "/\x1b]0;pwned\x07\x1b[2K\n公開口: 200\u202ex"})

    assert capsys.readouterr().err == "公開口: 403 203.0.113.9 /?]0;pwned??[2K 公開口: 200?x\n"


def test_the_guard_checks_the_host_before_the_token() -> None:
    assert run_guard(good(host=b"localhost", authorization=None))[:1] == (421,)
    assert run_guard(good(host=None))[:1] == (421,)


def test_the_guard_refuses_a_wrong_token_and_counts_it(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()
    limits = Limits(clock)
    wrong = good(authorization=b"Bearer " + b"b" * 64)
    for _ in range(10):
        status, headers, reached = run_guard(wrong, limits)
        assert (status, reached) == (401, False)
        assert headers[b"www-authenticate"] == b"Bearer"
    assert capsys.readouterr().err.splitlines()[-1] == "公開口: 401 160.79.104.1 /mcp"
    status, headers, reached = run_guard(wrong, limits)
    assert (status, reached) == (429, False)
    assert headers[b"retry-after"] == b"600"
    assert run_guard(good(authorization=None), limits)[0] == 429
    # 正しいトークンの要求は、同じ送信元からでも締め出さない（claude.ai は誰のコネクタでも同じ範囲から来る）
    for _ in range(10):
        assert run_guard(good(), limits) == (200, {}, True)
    # 別の送信元の失敗は別に数える
    assert (
        run_guard(good(authorization=b"Bearer x", x_forwarded_for=b"160.79.104.2"), limits)[0]
        == 401
    )


@pytest.mark.parametrize(
    ("value", "status"),
    [
        (b"Bearer ", 401),
        (b"Bearer " + TOKEN[:-1].encode(), 401),
        (b"Basic " + TOKEN.encode(), 401),
        (TOKEN.encode(), 401),
        # 方式名は大文字小文字を区別しない（RFC 7235）
        (b"bearer " + TOKEN.encode(), 200),
    ],
)
def test_the_guard_matches_the_whole_bearer_token(value: bytes, status: int) -> None:
    assert run_guard(good(authorization=value))[0] == status


def test_failures_while_locked_out_do_not_extend_the_lock() -> None:
    clock = Clock()
    limits = Limits(clock)
    key = ip_address("160.79.104.1")
    for _ in range(10):
        limits.fail(key)
    clock.now += 300
    for _ in range(10):
        assert limits.fail(key) == 300
    clock.now += 300
    assert limits.fail(key) == 0


def test_the_guard_counts_good_requests_in_one_window_across_sources() -> None:
    limits = Limits(Clock())
    # トークンの合わない要求は、回数の枠を使わない
    for _ in range(9):
        assert run_guard(good(authorization=b"Bearer x"), limits)[0] == 401
    for index in range(60):
        source = f"160.79.104.{index % 3 + 1}".encode()
        assert run_guard(good(x_forwarded_for=source), limits)[0] == 200
    status, headers, reached = run_guard(good(x_forwarded_for=b"153.61.208.9"), limits)
    assert (status, reached) == (429, False)
    assert headers[b"retry-after"] == b"60"
    # 枠が埋まっていても、トークンの合わない要求は失敗として 401
    assert (
        run_guard(good(authorization=b"Bearer x", x_forwarded_for=b"153.61.208.9"), limits)[0]
        == 401
    )


def test_the_guard_does_not_count_refused_sources_or_hosts() -> None:
    limits = Limits(Clock())
    for _ in range(70):
        run_guard(good(host=b"other"), limits)
    assert run_guard(good(), limits)[0] == 200


def test_the_guard_passes_lifespan_through() -> None:
    seen: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    public = PublicPort(0, frozenset({HOST}), ())

    async def nothing() -> Any:
        return {}

    asyncio.run(guard_public(app, TOKEN, public)({"type": "lifespan"}, nothing, nothing))
    assert seen == ["lifespan"]


def test_the_guard_closes_a_websocket_without_accepting_it() -> None:
    reached = False

    async def app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal reached
        reached = True

    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    public = PublicPort(0, frozenset({HOST}), parse_networks(DEFAULT_NETWORKS))
    request = {**good(), "type": "websocket"}
    asyncio.run(guard_public(app, TOKEN, public)(request, receive, send))
    assert sent == [{"type": "websocket.close"}]
    assert reached is False
