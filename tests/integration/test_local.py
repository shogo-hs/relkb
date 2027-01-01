import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
import relate

from relkb.adapters.home import AlreadyRunningError, Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.inbound import local
from relkb.adapters.inbound.cli import main
from relkb.adapters.inbound.server import INSTRUCTIONS, Server
from relkb.adapters.inbound.server import SKILLS as ALL_SKILLS
from relkb.adapters.outbound.fastembed_embedder import EmbedderError
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.domain.services.documents import MAX_BODY_BYTES

from .conftest import SOURCE, git

# テストは日本語で動かすので、配られるのは日本語のスキル
SKILLS = ALL_SKILLS / "ja"
REMEMBERED = (
    '{"kind": "fact", "text": "担当は佐藤さん", "recheck_days": 30,'
    f' "sources": [{{"locator": "{SOURCE["locator"]}", "quote": "{SOURCE["quote"]}"}}]}}'
)
TOOLS = [
    "search",
    "remember",
    "recheck",
    "retire",
    "history",
    "propose_disposal",
    "write_doc",
    "read_doc",
    "edit_doc",
    "fetch_doc",
    "ingest_run",
    "read_ops",
    "write_procedure",
    "decide_procedure",
    "share_procedure",
]


def logged(home: Home) -> list[tuple[str, str, str]]:
    store = RelateStore(home.store, read_only=True)
    try:
        calls = store.snapshot(with_calls=True).calls
    finally:
        store.close()
    return [(call.client, call.tool, call.outcome) for call in calls]


def test_call_remembers_and_finds_like_the_server(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["call", "remember", REMEMBERED]) == 0
    assert capsys.readouterr() == ("c1 を覚えた\n", "")

    assert main(["call", "search", '{"query": "佐藤"}']) == 0
    out, err = capsys.readouterr()
    assert "c1 [事実] 担当は佐藤さん" in out
    # 開くときの知らせ（置き場のパスを含みうる）は標準エラーに出さず、置き場の記録に日時つきで残す
    assert err == ""
    log = (home.root / "call.log").read_text()
    stamp = r"--- \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d"
    assert re.fullmatch(
        rf"{stamp}\n書き出しを作ってコミットした（startup）\n{stamp}\n書き出しは保存先と同じ\n", log
    )
    # 呼び出しの記録は、サーバーを通したときと同じに残り、名前で CLI から呼んだと分かる
    assert logged(home) == [("relkb-cli", "remember", "ok"), ("relkb-cli", "search", "ok")]


def test_a_rejected_call_goes_to_stderr_and_is_logged(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["call", "search", '{"query": 3}']) == 1
    out, err = capsys.readouterr()
    assert "rejected: bad_value" not in out
    assert "rejected: bad_value\n" in err
    # fastmcp の WARNING は出さない（断った文は返事として 1 回だけ出る）
    assert "Invalid arguments" not in err
    assert logged(home) == [("relkb-cli", "search", "bad_value")]


def test_an_unknown_tool_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["call", "nosuch"]) == 1
    assert "nosuch" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[1]",
        '"search"',
        # JSON に無い値。メモリ上の通信で null に変わり、HTTP と違う断り方になるので、入口で断る
        '{"query": NaN}',
        '{"query": "x", "limit": Infinity}',
        # 対の無いサロゲート・長すぎる数・深すぎる入れ子は、traceback にせず JSON の誤りとして断る
        '{"query": "\\ud800"}',
        '{"query": "x", "limit": 1' + "0" * 5000 + "}",
        '{"query": ' + "[" * 100_000 + "]" * 100_000 + "}",
        # 引数の不正な UTF-8（シェルからは surrogateescape で届く）
        os.fsdecode(b'{"query": "a\xff"}'),
    ],
)
def test_arguments_must_be_a_json_object(
    text: str, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["call", "search", text]) == 1
    assert "引数は JSON のオブジェクト（{...}）にする" in capsys.readouterr().err
    # 保存先を開く前に断る
    assert not home.store.exists()


@pytest.mark.parametrize(
    "text",
    [
        '{"query": "x", "limit": 1e400}',
        '{"title": "t", "body": "b", "origin": -1e400}',
        '{"names": [{"a": [1.5, 1e999]}]}',
    ],
)
def test_numbers_must_be_finite(text: str, home: Home, capsys: pytest.CaptureFixture[str]) -> None:
    # JSON の数として正しいが inf に読まれ、メモリ上の通信で null に変わって「省いた」扱いで通ってしまう
    assert main(["call", "write_doc", text]) == 1
    assert capsys.readouterr().err == (
        "引数の数は有限にする（1e400 のように float に収まらない数は渡さない）\n"
    )
    assert not home.store.exists()


def test_ctrl_c_ends_quietly(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("relkb.adapters.inbound.cli._run", interrupted)
    assert main(["call", "search", '{"query": "x"}']) == 130
    assert capsys.readouterr() == ("", "")


def stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))


def test_arguments_can_come_from_stdin(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    stdin(monkeypatch, REMEMBERED.encode())
    assert main(["call", "remember", "-"]) == 0
    assert capsys.readouterr().out == "c1 を覚えた\n"

    stdin(monkeypatch, b'{"query": "a\xff"}')
    assert main(["call", "search", "-"]) == 1
    assert "引数は JSON のオブジェクト（{...}）にする" in capsys.readouterr().err


def test_a_body_over_the_limit_is_refused_like_the_server(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # HTTP なら要求の大きさで断られる本文を、CLI でも同じ理由の名前で断る
    body = "x" * (MAX_BODY_BYTES + 1)
    stdin(monkeypatch, json.dumps({"title": "大きい", "body": body}).encode())
    assert main(["call", "write_doc", "-"]) == 1
    assert "rejected: too_long" in capsys.readouterr().err
    assert not list(home.docs.glob("d*.md"))


def test_fetch_doc_runs_from_the_command(capsys: pytest.CaptureFixture[str]) -> None:
    # 取れない宛先（自分の機械のポート 1）に本文を渡す。取得はスレッドで走り、渡した本文が原文になる
    arguments = '{"url": "http://127.0.0.1:1/page", "given": "渡した本文の行"}'
    assert main(["call", "fetch_doc", arguments]) == 0
    out = capsys.readouterr().out
    assert "渡された本文を新しい原文として置いた" in out
    assert "1\t渡した本文の行" in out


def test_call_uses_the_embedding_setting(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    names = []

    def refuse(name: str, folder: object) -> None:
        names.append(name)
        raise EmbedderError("モデルを読み込めない")

    monkeypatch.setattr(local, "FastEmbedder", refuse)
    monkeypatch.setenv("RELKB_EMBED_MODEL", " some/model ")
    assert main(["call", "search", '{"query": "x"}']) == 1
    assert names == ["some/model"]
    assert capsys.readouterr().err == "モデルを読み込めない\n"


def test_an_unwritable_home_is_reported_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("RELKB_HOME", str(tmp_path / "file"))
    assert main(["call", "search", '{"query": "x"}']) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert str(tmp_path) not in err
    assert "RELKB_HOME" in err


def test_a_home_the_sandbox_keeps_read_only_is_not_replaced(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 断られたエージェントが、書ける所に別の置き場を作って記録しないように、変えずに人に頼むよう伝える
    monkeypatch.setenv("RELKB_HOME", str(tmp_path / "home"))
    tmp_path.chmod(0o500)
    try:
        codes = [main(["tools"]), main(["call", "search", '{"query": "x"}'])]
    finally:
        tmp_path.chmod(0o700)
    out, err = capsys.readouterr()
    assert (codes, out) == ([1, 1], "")
    assert err.count("RELKB_HOME を別の場所に変えない") == 2
    assert err.count("docs/cli.ja.md#エージェントの-sandbox-の中で使う\n") == 2
    assert str(tmp_path) not in err


def test_tools_lists_the_guide_and_every_tool(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["tools"]) == 0
    out = capsys.readouterr().out

    assert out.startswith(INSTRUCTIONS + "\n\nこの機械では MCP でつながず、コマンドで使う。\n")
    assert "見つからなければ人に伝える。\n\n## search\n" in out
    # Claude Code の権限の確認で止まらない渡し方を教える
    assert "値の中の ' は \\u0027、改行は \\n と書く。" in out
    assert re.findall(r"^## (\S+)$", out, re.MULTILINE) == TOOLS
    search = out.split("## search\n")[1].split("\n## ")[0]
    assert search.startswith("主張を探す。")
    # 探す言葉は、見直しの一覧（needs_review）のときだけ省ける
    assert '"required"' not in search
    assert '"required": ["text", "kind", "sources"]}' in out
    # 引数の説明は \uXXXX に崩さず、日本語のまま出す（読む量が増えず、読める）
    assert '"description": "探す言葉。' in search


def test_call_waits_for_another_relkb_to_finish(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 5)
    held = threading.Event()

    def hold() -> None:
        with home.lock():
            held.set()
            time.sleep(0.5)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait()
    begun = time.monotonic()
    assert main(["call", "remember", REMEMBERED]) == 0
    assert time.monotonic() - begun >= 0.4
    thread.join()
    assert capsys.readouterr() == (
        "c1 を覚えた\n",
        "ほかの relkb がこの置き場を使っているので、済むか、起動し終わるのを待つ（5 秒のあいだ進まなければやめる）\n",
    )


def test_calls_made_at_once_all_get_through_while_the_line_moves(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1 つずつは短くても、合わせると待つ秒数を超える。列が進んでいるあいだは、どれも断らない
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 3)
    done: list[str] = []

    def hold() -> None:
        try:
            with home.lock():
                time.sleep(0.5)
            done.append("ok")
        except AlreadyRunningError:
            done.append("refused")

    threads = [threading.Thread(target=hold) for _ in range(10)]
    for thread in threads:
        thread.start()
    code = main(["call", "remember", REMEMBERED])
    for thread in threads:
        thread.join()
    assert (done, code) == (["ok"] * 10, 0)
    assert capsys.readouterr().out == "c1 を覚えた\n"


def test_call_gives_up_while_another_relkb_holds_the_home(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # serve でない relkb（import・merge・ほかの call）はポートを書かないので、委ねずに待つ
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 0.3)
    with home.lock():
        begun = time.monotonic()
        assert main(["call", "search", '{"query": "佐藤"}']) == 1
        assert time.monotonic() - begun >= 0.3
    err = capsys.readouterr().err
    assert err.endswith(
        "この置き場（RELKB_HOME）を使っていて、0.3 秒待っても空かなかった。"
        "少し待ってからやり直す（起動や取り込みの途中かもしれないので、止めない）。"
        "import・merge・serve を流すなら、動いている serve を止めてからやり直す\n"
    )
    assert str(home.root) not in err
    assert not home.store.exists()


@contextmanager
def serving(home: Home) -> Iterator[Server]:
    # ポート 0 で、空いているポートを取らせる（決まったポートだと、常駐している本物と当たる）
    server = Server(home, 0)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while home.serving() is None:
            assert thread.is_alive()
            assert time.monotonic() < deadline
            time.sleep(0.05)
        yield server
    finally:
        server.stop()
        thread.join(30)


def port_after_closing(home: Home, port: int) -> int | None:
    # 先につないでみて、断られた（閉じた）あとにロックのファイルを読む。閉じる前に消していれば None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except ConnectionRefusedError:
            return home.serving()
        except ConnectionResetError:
            pass  # macOS では、閉じている途中の待ち受けにつなぐと切られることがある
        time.sleep(0.01)
    raise AssertionError("待ち受けが閉じなかった")


def test_a_signal_clears_the_port_before_the_server_closes(home: Home) -> None:
    # シグナルは uvicorn が先に受けて待ち受けを閉じるので、Server.stop ではなく uvicorn の停止の頭で消す
    server = Server(home, 0)
    seen: list[int | None] = []

    def watch() -> None:
        try:
            deadline = time.monotonic() + 30
            while (port := home.serving()) is None:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            # ポートを書くのはシグナルを受け止めたあと（_signals_stop の中）なので、pytest ごとは落ちない
            os.kill(os.getpid(), signal.SIGTERM)
            seen.append(port_after_closing(home, port))
        finally:
            # 見張りが途中で落ちても、メインのスレッドの serve を止める
            server.stop()

    thread = threading.Thread(target=watch)
    thread.start()
    # シグナルの扱いは、メインのスレッドで動かしたときだけ入る
    server.run()
    thread.join(30)
    assert seen == [None]


def test_nothing_is_sent_after_the_tool_replies(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 返事のあとに要求を送ると、止まり始めた serve の閉じたポートへ合言葉が出うる。一覧は先に取る
    sent: list[str] = []
    request = HTTPConnection.request

    def noting(self: HTTPConnection, method: str, url: str, body: bytes, headers: Any) -> None:
        sent.append(json.loads(body)["method"])
        request(self, method, url, body, headers)

    monkeypatch.setattr(HTTPConnection, "request", noting)
    with serving(home):
        assert main(["call", "search", '{"query": "佐藤"}']) == 0
    # 版を決めてつなぐので、探り（server/discover）も古い形の初期化も送らない
    assert sent == ["tools/list", "tools/call"]


def test_call_during_a_server_start_is_answered_once_it_is_ready(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # serve は止まるまで置き場を放さない。起動の途中に呼ばれたら、空くのではなく、受け付けが始まるのを待つ
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 15)
    opening = threading.Event()

    def slowly(*args: Any) -> KnowledgeBase:
        opening.set()
        time.sleep(1)
        return open_knowledge_base(*args)

    monkeypatch.setattr("relkb.adapters.inbound.server.open_knowledge_base", slowly)
    server = Server(home, 0)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        assert opening.wait(30)
        assert home.serving() is None
        code = main(["call", "remember", REMEMBERED])
        out, err = capsys.readouterr()
        # 手元で開いたのではなく、動き続けている serve が答えた
        assert (code, out, home.serving() is None) == (0, "c1 を覚えた\n", False)
        assert (
            "ほかの relkb がこの置き場を使っているので、済むか、起動し終わるのを待つ（15 秒のあいだ進まなければやめる）\n"
            in err
        )
    finally:
        server.stop()
        thread.join(30)
    # 待つあいだに何度も見に行っても、書き込みは 1 回だけ
    assert logged(home) == [("relkb-cli", "remember", "ok")]


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_call_and_tools_go_through_a_running_server(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 待つ設定でも待たずに委ねる。プロキシの設定があっても、127.0.0.1 の serve に直につなぐ
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 30)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{closed_port()}")
    monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{closed_port()}")
    with serving(home) as server:
        assert server.address is not None
        assert home.serving() == server.address[1]
        capsys.readouterr()
        begun = time.monotonic()
        assert main(["call", "remember", REMEMBERED]) == 0
        assert main(["call", "search", '{"query": "佐藤"}']) == 0
        assert main(["tools"]) == 0
        assert time.monotonic() - begun < 20
        out, err = capsys.readouterr()
        assert out.startswith("c1 を覚えた\n")
        assert "担当は佐藤さん" in out.split(INSTRUCTIONS)[0]
        assert re.findall(r"^## (\S+)$", out, re.MULTILINE) == TOOLS
        assert err == ""
        # 断られたことも、標準エラーと終了コードで分かる
        assert main(["call", "search", '{"query": 3}']) == 1
        nothing, refused = capsys.readouterr()
        assert nothing == ""
        # 止め始めたら、待ち受けを閉じる前にポートを消す（空いたポートを別のプロセスが取りうる）
        server.stop()
        assert port_after_closing(home, server.address[1]) is None
    # serve が居ないときと、同じ文を返す
    capsys.readouterr()
    assert main(["call", "search", '{"query": 3}']) == 1
    reply = capsys.readouterr().err
    assert reply.startswith("rejected: bad_value\n")
    assert refused.endswith(reply)
    assert main(["tools"]) == 0
    assert out.endswith(capsys.readouterr().out)
    assert main(["call", "search", '{"query": "佐藤"}']) == 0
    assert "担当は佐藤さん" in capsys.readouterr().out
    assert logged(home) == [
        ("relkb-cli", "remember", "ok"),
        ("relkb-cli", "search", "ok"),
        ("relkb-cli", "search", "bad_value"),
        ("relkb-cli", "search", "bad_value"),
        ("relkb-cli", "search", "ok"),
    ]


def test_a_port_left_by_a_crashed_server_is_not_read(home: Home) -> None:
    # 落ちた serve が残したポートは、次にロックを取った者がすぐ消す（その者の分として読ませない）
    home.root.mkdir(parents=True)
    (home.root / "lock").write_text("1234\n")
    assert home.serving() == 1234
    with home.lock():
        assert home.serving() is None


@pytest.mark.parametrize("text", ["0", "65536", "²", "12a", "\xff"])
def test_only_a_port_number_is_read_from_the_lock_file(home: Home, text: str) -> None:
    home.root.mkdir(parents=True)
    (home.root / "lock").write_bytes(text.encode("latin-1"))
    assert home.serving() is None


@pytest.mark.parametrize("port", [1, 65535])
def test_every_port_number_is_read_from_the_lock_file(home: Home, port: int) -> None:
    home.root.mkdir(parents=True)
    home.serving_on(port)
    assert home.serving() == port


@pytest.mark.parametrize("content", [b"abc\n", b"\xff" * 64, b"A" * 64])
def test_a_malformed_token_file_is_not_read(home: Home, content: bytes) -> None:
    home.root.mkdir(parents=True)
    home.token_file.write_bytes(content)
    assert home.existing_token() is None


def test_a_server_that_never_answers_is_given_up_on(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 受け付けたまま初期化に答えない相手には、締め切りで見切りを付ける（止まり続けない）
    monkeypatch.setattr("relkb.adapters.inbound.handover.CONNECT_SECONDS", 0.5)
    held = threading.Event()
    done = threading.Event()
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()

        def hold() -> None:
            with home.lock():
                home.token()
                home.serving_on(silent.getsockname()[1])
                held.set()
                done.wait(30)

        thread = threading.Thread(target=hold)
        thread.start()
        held.wait()
        codes: list[int] = []
        # 止まり続けてもテストが終わるように、別のスレッドで呼んで待つ時間を限る
        caller = threading.Thread(
            target=lambda: codes.append(main(["call", "search", '{"query": "佐藤"}'])), daemon=True
        )
        caller.start()
        caller.join(10)
        done.set()
        thread.join()
        assert codes == [1]
    assert capsys.readouterr().err.endswith(
        "置き場を開いている relkb serve につなげなかった。serve を起動し直す\n"
    )


def test_a_server_that_has_stopped_listening_is_waited_for(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # serve が止まる途中（ポートは書いてあるが、もう受け付けない）なら、要求は送らずに空くのを待って手元で開く
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 5)
    held = threading.Event()

    def hold() -> None:
        with home.lock():
            home.token()
            home.serving_on(closed_port())
            held.set()
            time.sleep(0.5)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait()
    assert main(["call", "remember", REMEMBERED]) == 0
    thread.join()
    assert capsys.readouterr() == (
        "c1 を覚えた\n",
        "ほかの relkb がこの置き場を使っているので、済むか、起動し終わるのを待つ（5 秒のあいだ進まなければやめる）\n",
    )


def test_a_connection_the_sandbox_blocks_is_reported_without_waiting(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # sandbox は、通信を PermissionError で断る。待っても通らないので、空くのを待たない
    def blocked(self: HTTPConnection) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 0.3)
    with serving(home):
        capsys.readouterr()
        with monkeypatch.context() as patched:
            patched.setattr(HTTPConnection, "connect", blocked)
            assert main(["call", "remember", REMEMBERED]) == 1
        assert capsys.readouterr() == (
            "",
            "置き場を開いている relkb serve への接続を、エージェントの sandbox に止められた。"
            "sandbox から通信できるようにする設定を、人に頼む: "
            "https://github.com/shogo-hs/relkb/blob/main/docs/cli.ja.md#エージェントの-sandbox-の中で使う\n",
        )
    assert logged(home) == []


def test_a_server_that_refuses_the_token_is_reported(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    with serving(home):
        home.token_file.write_text("0" * 64 + "\n")
        capsys.readouterr()
        assert main(["call", "remember", REMEMBERED]) == 1
        assert capsys.readouterr() == (
            "",
            "置き場を開いている relkb serve に、合言葉が違うと断られた。serve を起動し直す\n",
        )
    assert logged(home) == []


def test_a_missing_token_file_is_reported_without_making_one(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    with serving(home):
        home.token_file.unlink()
        capsys.readouterr()
        assert main(["call", "search", '{"query": "佐藤"}']) == 1
        assert "合言葉のファイルが、serve の起動のあとで消されたか" in capsys.readouterr().err
        assert not home.token_file.exists()


def test_a_body_too_long_for_the_server_is_refused_as_too_long(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 本文は上限の内でも、JSON に書くと 1 MiB を超える。serve は本体を読む前に 413 で断るので、走っていない
    body = "\\" * (MAX_BODY_BYTES // 2 + 1)
    stdin(monkeypatch, json.dumps({"title": "大きい", "body": body}).encode())
    with serving(home):
        capsys.readouterr()
        assert main(["call", "write_doc", "-"]) == 1
        err = capsys.readouterr().err
        assert err.startswith("rejected: too_long\n")
        assert "返事を受け取れなかった" not in err
    assert not list(home.docs.glob("d*.md"))


@contextmanager
def answering(home: Home, *replies: bytes | None) -> Iterator[list[str]]:
    """要求 1 つごとに決めた本体を返す相手を、serve の代わりに立てる。None なら、返事をせずに切る。"""
    left = list(replies)
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(json.loads(body)["method"])
            reply = left.pop(0)
            if reply is None:
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *_: object) -> None:
            pass

    with home.lock(), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as stand_in:
        home.token()
        home.serving_on(stand_in.server_port)
        thread = threading.Thread(target=stand_in.serve_forever)
        thread.start()
        try:
            yield seen
        finally:
            stand_in.shutdown()
            thread.join()


LISTED = b'{"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}'


@pytest.mark.parametrize("reply", [None, b"", b'{"jsonrpc": "2.0", "id": 1, "error": {"code": 1}}'])
def test_a_lost_reply_is_not_run_again_locally(
    reply: bytes | None, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    # 要求を送ったあとで返事を受け取れなければ、書き込みが通ったかもしれないので、送り直さず、手元でも呼び直さない
    with answering(home, LISTED, reply) as seen:
        assert main(["call", "remember", REMEMBERED]) == 1
    assert seen == ["tools/list", "tools/call"]
    assert capsys.readouterr() == (
        "",
        "置き場を開いている relkb serve に要求を送ったあとで、返事を受け取れなかった。"
        "書き込むツールなら、通ったかを search や history で確かめてから呼び直す\n",
    )
    assert not home.store.exists()


def test_a_server_that_drops_the_first_request_is_reported(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    # ツールの要求はまだ送っていないので、通ったかもしれないとは言わない
    with answering(home, None) as seen:
        assert main(["call", "remember", REMEMBERED]) == 1
    assert seen == ["tools/list"]
    assert (
        capsys.readouterr().err
        == "置き場を開いている relkb serve につなげなかった。serve を起動し直す\n"
    )


def test_a_slow_tool_is_waited_for(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 締め切りは一覧が返るまで。ツールの返事は、それより長くかかっても待ち切る。途中の知らせは読み飛ばす
    monkeypatch.setattr("relkb.adapters.inbound.handover.CONNECT_SECONDS", 0.5)
    notice = b'data: {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}'
    result = b'data: {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "ok"}]}}'

    class Slow(bytes):
        def __len__(self) -> int:
            time.sleep(1)
            return super().__len__()

    reply = Slow(
        b"event: message\r\n" + notice + b"\r\n\r\nevent: message\r\n" + result + b"\r\n\r\n"
    )
    with answering(home, LISTED, reply):
        assert main(["call", "search", '{"query": "佐藤"}']) == 0
    assert capsys.readouterr() == ("ok\n", "")


def test_a_running_server_is_used_without_loading_the_mcp_libraries(home: Home) -> None:
    # fastmcp と mcp は読み込むだけで数秒かかることがある。serve に委ねるときは、読み込まずに要求を送る
    script = (
        "import sys; from relkb.adapters.inbound.cli import main;"
        " code = main(sys.argv[1:]);"
        " print(*sorted({'fastmcp', 'mcp', 'uvicorn'} & set(sys.modules)), file=sys.stderr);"
        " sys.exit(code)"
    )
    with serving(home):
        for arguments in (["call", "remember", REMEMBERED], ["call", "search", "{}"], ["tools"]):
            done = subprocess.run(  # noqa: S603  引数はこのテストが決めた値だけ
                [sys.executable, "-c", script, *arguments],
                env={**os.environ, "RELKB_HOME": str(home.root), "RELKB_LANG": "ja"},
                capture_output=True,
                text=True,
                check=False,
            )
            assert done.stderr.splitlines()[-1] == "", arguments


@pytest.mark.parametrize(
    ("tool", "arguments", "refusal"),
    [
        (
            "ingest_run",
            {
                "task": "業務",
                "env": "pc",
                "env_kind": "Linux",
                "who": "人",
                "source": "records/run.jsonl",
                "vocab": [{"name": "業務", "kind": "task"}, {"name": "pc", "kind": "env"}],
            },
            "（{}）を読めない",
        ),
        (
            "share_procedure",
            {"direction": "in", "path": "records/run.jsonl"},
            "{} というファイルは無い",
        ),
    ],
)
def test_a_relative_path_is_read_from_where_the_command_runs(
    tool: str,
    arguments: dict[str, object],
    refusal: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # serve に委ねても serve の作業フォルダで読まないように、相対パスは叩いたフォルダからの絶対パスにする
    monkeypatch.chdir(tmp_path)
    assert main(["call", tool, json.dumps(arguments)]) == 1
    assert refusal.format(tmp_path / "records/run.jsonl") in capsys.readouterr().err


def test_a_path_from_home_is_passed_as_it_is(capsys: pytest.CaptureFixture[str]) -> None:
    # ~ は読む側がホームに直す。叩いたフォルダからの絶対パスにすると、ホームではなくなる
    arguments = {"direction": "in", "path": "~/relkb-no-such-dir/run.json"}
    assert main(["call", "share_procedure", json.dumps(arguments)]) == 1
    assert (
        "read_failed: ~/relkb-no-such-dir/run.json というファイルは無い" in capsys.readouterr().err
    )


@pytest.mark.parametrize("source", [{}, {"source": 3}, {"source": " "}])
def test_a_missing_or_odd_path_is_left_to_the_tool(
    source: dict[str, object], capsys: pytest.CaptureFixture[str]
) -> None:
    # 絶対パスにできない値は手を付けず、ツールの入力の検査に断らせる（traceback を出さない）
    arguments = {"task": "業務", "env": "pc", "env_kind": "Linux", "who": "人", **source}
    assert main(["call", "ingest_run", json.dumps(arguments)]) == 1
    assert capsys.readouterr().err.startswith("rejected: ")


def test_skills_copies_every_served_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "skills"
    names = sorted(path.name for path in SKILLS.iterdir() if path.is_dir())
    assert len(names) == 4

    assert main(["skills", str(folder)]) == 0
    (folder / names[0] / "SKILL.md").write_text("古い版")
    # もう一度流すと、配る版で上書きする
    assert main(["skills", str(folder)]) == 0

    for name in names:
        copied = (folder / name / "SKILL.md").read_text()
        assert copied == (SKILLS / name / "SKILL.md").read_text()
    assert sorted(path.name for path in folder.iterdir()) == names
    assert f"{folder} に {'・'.join(names)} をコピーした" in capsys.readouterr().err


def test_skills_replaces_old_copies_and_links(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "skills"
    first, second, *_ = sorted(path.name for path in SKILLS.iterdir() if path.is_dir())
    (folder / first).mkdir(parents=True)
    (folder / first / "old.md").write_text("前の版にだけあったファイル")
    # 配布元そのものへのリンク（開発中のフォルダからリンクを張っていた場合）
    (folder / second).symlink_to(SKILLS / second)

    assert main(["skills", str(folder)]) == 0

    assert not (folder / first / "old.md").exists()
    assert not (folder / second).is_symlink()
    assert (folder / second / "SKILL.md").read_text() == (SKILLS / second / "SKILL.md").read_text()
    # 配布元は消えていない
    assert (SKILLS / second / "SKILL.md").exists()


def test_skills_refuses_to_write_into_the_served_skills(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # フォルダごと配布元へのリンク。入れ直すと、配布元のスキルを消してしまう
    (tmp_path / "linked").symlink_to(SKILLS)
    before = {path: path.read_bytes() for path in SKILLS.rglob("*") if path.is_file()}

    assert main(["skills", str(tmp_path / "linked")]) == 1

    assert (
        capsys.readouterr().err
        == f"{tmp_path / 'linked'} は配布元そのもの。別のフォルダを指定する\n"
    )
    assert {path: path.read_bytes() for path in SKILLS.rglob("*") if path.is_file()} == before


def test_skills_reports_a_folder_it_cannot_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "file").write_text("")
    assert main(["skills", str(tmp_path / "file")]) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"{tmp_path / 'file'} にコピーできない（")
    assert "Traceback" not in err


def committed(folder: Path, file: str) -> str:
    """1 ファイルだけの git のリポジトリを folder に作り、コミットの短い名前を返す。"""
    (folder / file).parent.mkdir(parents=True, exist_ok=True)
    (folder / file).write_text("", encoding="utf-8")
    git(folder, "init", "--quiet")
    git(folder, "add", file)
    git(folder, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "t")
    return git(folder, "rev-parse", "--short", "HEAD")


def test_version_names_relkb_its_commit_and_relate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = committed(tmp_path, "src/relkb/cli.py")
    monkeypatch.setattr(
        "relkb.adapters.inbound.cli.__file__", str(tmp_path / "src" / "relkb" / "cli.py")
    )
    with pytest.raises(SystemExit) as exit_:
        main(["--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out == (
        f"relkb {version('relkb')} ({commit}) / relate {relate.__version__}\n"
    )


def test_version_leaves_out_the_commit_of_the_project_relkb_is_installed_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 自分のプロジェクトの .venv に入れると、git の作業ツリーの中だが、relkb のコミットではない
    committed(tmp_path, "main.py")
    installed = tmp_path / ".venv" / "relkb"
    installed.mkdir(parents=True)
    (installed / "cli.py").write_text("", encoding="utf-8")
    monkeypatch.setattr("relkb.adapters.inbound.cli.__file__", str(installed / "cli.py"))
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out == f"relkb {version('relkb')} / relate {relate.__version__}\n"


def test_version_leaves_out_the_commit_outside_git(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_git(*_: object, **__: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr("relkb.adapters.inbound.cli.subprocess.run", no_git)
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out == f"relkb {version('relkb')} / relate {relate.__version__}\n"


def test_version_leaves_out_the_commit_outside_a_work_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # git はあるが、relkb を git の作業ツリーの外に入れたとき（git rev-parse が失敗で終わる）
    monkeypatch.setattr("relkb.adapters.inbound.cli.__file__", str(tmp_path / "cli.py"))
    with pytest.raises(SystemExit) as exit_:
        main(["--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out == f"relkb {version('relkb')} / relate {relate.__version__}\n"
