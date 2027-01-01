"""`relkb mcp`（標準入出力でつなぐ口、ADR 0044）を、MCP クライアントと同じようにプロセスとして起動して確かめる。"""

import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.home import AlreadyRunningError, Home
from relkb.adapters.outbound.relate_store import RelateStore

from .conftest import SOURCE

DOCS = Path(__file__).parents[2] / "docs"
WAIT = 30
COMMAND = "import sys; from relkb.adapters.inbound.cli import main; sys.exit(main(sys.argv[1:]))"
FACT = {
    "kind": "fact",
    "text": "Acme API の無料枠は 1 分に 100 回まで",
    "recheck_days": 30,
    "sources": [{"locator": SOURCE["locator"], "quote": SOURCE["quote"]}],
}


def wait_until(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT
    while not (done := condition()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return done


class App:
    """`relkb mcp` を起動してつなぐ MCP クライアント。"""

    def __init__(
        self,
        home: Home,
        name: str = "app",
        *,
        given: str | None = None,
        cwd: Path | None = None,
        lang: str = "ja",
    ) -> None:
        self.name = name
        self.process = subprocess.Popen(  # noqa: S603  引数はこのテストが決めた値だけ
            [sys.executable, "-c", COMMAND, "mcp"],
            env={**os.environ, "RELKB_HOME": given or str(home.root), "RELKB_LANG": lang},
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.last = 0

    def write(self, line: bytes) -> None:
        assert self.process.stdin is not None
        # 起動できずに終わっていたら、返事が無いことで分かる
        with suppress(BrokenPipeError):
            self.process.stdin.write(line + b"\n")
            self.process.stdin.flush()

    def read(self) -> dict[str, Any]:
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        return json.loads(line) if line else {}

    def send(self, method: str, params: dict[str, Any], id_: int | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        self.write(json.dumps(message if id_ is None else {**message, "id": id_}).encode())

    def ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.last += 1
        self.send(method, params, self.last)
        reply = self.read()
        assert reply.get("id") in (None, self.last)
        return reply

    def open(self) -> dict[str, Any]:
        info = {"name": self.name, "version": "1"}
        reply = self.ask(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": info},
        )
        self.send("notifications/initialized", {})
        return reply

    def call(self, tool: str, arguments: dict[str, Any]) -> str:
        reply = self.ask("tools/call", {"name": tool, "arguments": arguments})
        if "result" not in reply:
            return str(reply.get("error", {}).get("message", ""))
        return str(reply["result"]["content"][0]["text"])

    def close(self) -> int:
        self.process.communicate(timeout=WAIT)
        return self.process.returncode


@pytest.fixture
def launch(home: Home) -> Iterator[Callable[..., App]]:
    apps: list[App] = []

    def start(name: str = "app", **options: Any) -> App:
        apps.append(App(home, name, **options))
        return apps[-1]

    yield start
    for app in apps:
        app.process.kill()
        app.process.communicate(timeout=WAIT)
    # 裏のサーバーは、使うクライアントが居なくなれば自分で止まる
    assert wait_until(lambda: free(home))


def free(home: Home) -> bool:
    try:
        with home.lock(wait=False):
            return True
    except AlreadyRunningError:
        return False


def log(home: Home) -> str:
    file = home.root / "mcp.log"
    return file.read_text() if file.exists() else ""


def starts(home: Home) -> int:
    return log(home).count("で受け付ける")


def server_pids(home: Home) -> list[int]:
    listed = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=,args="],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [
        int(line.split()[0])
        for line in listed.splitlines()
        if "serve_clients" in line and str(home.root) in line
    ]


def server_pid(home: Home) -> int:
    (pid,) = server_pids(home)
    return pid


def saved(home: Home) -> tuple[int, set[str]]:
    store = RelateStore(home.store, read_only=True)
    try:
        snapshot = store.snapshot(with_calls=True)
    finally:
        store.close()
    return len(snapshot.claims), {call.client for call in snapshot.calls}


def test_what_one_app_remembers_is_found_by_another(home: Home, launch: Callable[..., App]) -> None:
    # 置き場も合言葉も無い所から、同じ設定（relkb mcp）だけで始まる
    first = launch("claude-code")
    assert first.open().get("result", {}).get("serverInfo", {}).get("name") == "relkb"
    assert first.call("remember", FACT) == "c1 を覚えた"
    assert first.close() == 0

    second = launch("codex-mcp-client")
    second.open()
    assert "c1 [事実] Acme API の無料枠は 1 分に 100 回まで" in second.call(
        "search", {"query": "Acme API"}
    )
    assert second.close() == 0
    # 呼び出しの記録には、HTTP でつないだときと同じに、それぞれの名前が残る
    assert saved(home) == (1, {"claude-code", "codex-mcp-client"})


def test_apps_opened_together_share_one_server_within_ten_seconds(
    home: Home, launch: Callable[..., App]
) -> None:
    began = time.monotonic()
    apps = [launch() for _ in range(3)]
    assert ["result" in app.open() for app in apps] == [True, True, True]
    # Codex は、既定では 10 秒しか待たない
    assert time.monotonic() - began < 10
    assert starts(home) == 1


def test_the_server_stops_when_the_last_app_closes(home: Home, launch: Callable[..., App]) -> None:
    one, other = launch(), launch()
    assert "result" in one.open()
    assert "result" in other.open()
    one.close()
    # 見張りの間隔（1 秒）より長く待っても、使っているクライアントが居るあいだは止まらない
    time.sleep(2.5)
    assert not free(home)
    assert "result" in other.ask("ping", {})
    other.close()
    assert wait_until(lambda: free(home))
    assert starts(home) == 1
    assert log(home).splitlines()[-1] == f"{home.store} を閉じた"


def test_a_crash_does_not_write_twice(home: Home, launch: Callable[..., App]) -> None:
    app = launch()
    assert "result" in app.open()
    assert app.call("remember", FACT) == "c1 を覚えた"
    # 要求が届いたあと、返事の前に落ちる
    pid = server_pid(home)
    os.kill(pid, signal.SIGSTOP)
    app.send("tools/call", {"name": "remember", "arguments": {**FACT, "text": "別の事実"}}, 90)
    time.sleep(1)
    os.kill(pid, signal.SIGKILL)
    lost = app.read()
    assert lost["id"] == 90
    # 通ったか分からないので、送り直さずに、確かめるよう知らせる
    assert "search や history で確かめてから呼び直す" in lost["error"]["message"]
    # 次の要求からは、つなぎ直さなくても、起動し直したサーバーに届く
    assert "c1 [事実]" in app.call("search", {"query": "Acme API"})
    assert starts(home) == 2
    app.close()
    assert wait_until(lambda: free(home))
    assert saved(home)[0] == 1


def test_an_app_opened_while_the_server_goes_away_still_connects(
    home: Home, launch: Callable[..., App]
) -> None:
    first = launch()
    assert "result" in first.open()
    # 初期化の要求が届いたあと、返事の前にサーバーが居なくなる（常駐の serve に譲って止まるときなど）
    pid = server_pid(home)
    os.kill(pid, signal.SIGSTOP)
    other = launch()
    info = {"name": "app", "version": "1"}
    opening = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": info}
    other.send("initialize", opening, 1)
    first.send("tools/list", {}, 2)
    time.sleep(2)
    os.kill(pid, signal.SIGKILL)
    # 走ったツールは無いので、送り直してつなぐ
    assert "result" in other.read()
    assert "result" in first.read()
    other.send("notifications/initialized", {})
    assert other.call("remember", FACT) == "c1 を覚えた"


def test_a_server_started_by_a_person_takes_over(home: Home, launch: Callable[..., App]) -> None:
    app = launch()
    assert "result" in app.open()
    env = {**os.environ, "RELKB_HOME": str(home.root), "RELKB_PORT": "0", "RELKB_LANG": "ja"}
    served = subprocess.Popen(  # noqa: S603  引数はこのテストが決めた値だけ
        [sys.executable, "-c", COMMAND, "serve"], env=env, stderr=subprocess.PIPE, text=True
    )
    try:
        assert served.stderr is not None
        # 裏のサーバーは譲って止まる。譲らないと、常駐のサービスがいつまでも起動できない
        assert any("で受け付ける" in line for line in served.stderr)
        assert app.call("search", {"query": "Acme"}) == "当たる主張は無い"
        app.close()
        time.sleep(1.5)
        assert served.poll() is None
        assert starts(home) == 1
    finally:
        served.terminate()
        served.communicate(timeout=WAIT)


def test_the_reason_the_server_cannot_start_reaches_the_app(
    home: Home, launch: Callable[..., App]
) -> None:
    home.root.mkdir()
    home.token_file.write_text("broken\n")
    app = launch()
    message = app.open().get("error", {}).get("message", "")
    assert message.startswith(
        "relkb のサーバーを起動できない: 合言葉のファイル（RELKB_HOME/token）"
    )
    # 直せば、同じクライアントのまま使える
    home.token_file.unlink()
    assert "result" in app.open()


def test_a_server_killed_while_starting_is_reported(home: Home, launch: Callable[..., App]) -> None:
    app = launch()
    info = {"name": "app", "version": "1"}
    opening = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": info}
    app.send("initialize", opening, 1)
    assert wait_until(lambda: bool(server_pids(home)))
    os.kill(server_pid(home), signal.SIGKILL)
    # 「ほかの relkb が使っている」と、居ない相手を探させない
    message = app.read().get("error", {}).get("message", "")
    assert message.startswith("relkb のサーバーが、起動の途中でシグナル 9 によって終わった。")
    assert "result" in app.open()


def test_the_log_shows_no_address_that_will_change(home: Home, launch: Callable[..., App]) -> None:
    assert "result" in launch().open()
    # ポートは起動のたびに変わる。登録すると、次の起動からつながらない
    assert starts(home) == 1
    assert "claude mcp add" not in log(home)


def test_a_server_that_cannot_be_started_again_is_reported(
    home: Home, launch: Callable[..., App]
) -> None:
    app = launch()
    assert "result" in app.open()
    os.kill(server_pid(home), signal.SIGKILL)
    assert wait_until(lambda: free(home))
    # ログに書けない（ディスクの空きが無いときと同じく、プロセスを起動する前に OSError になる）
    (home.root / "mcp.log").unlink()
    (home.root / "mcp.log").mkdir()
    said = app.call("search", {"query": "Acme"})
    assert said.startswith("relkb のサーバーを起動できない: ")
    assert "RELKB_HOME/mcp.log" in said
    (home.root / "mcp.log").rmdir()
    assert app.call("search", {"query": "Acme"}) == "当たる主張は無い"


def test_a_relative_data_folder_is_the_same_for_the_server(
    home: Home, launch: Callable[..., App]
) -> None:
    app = launch(given=home.root.name, cwd=home.root.parent)
    assert "result" in app.open()
    assert app.call("remember", FACT) == "c1 を覚えた"
    app.close()
    assert wait_until(lambda: free(home))
    assert saved(home)[0] == 1
    assert not (home.root / home.root.name).exists()


def test_messages_that_cannot_be_passed_on_are_answered(launch: Callable[..., App]) -> None:
    app = launch()
    app.write(b"{")
    assert app.read().get("error", {}).get("code") == -32700
    app.write(b"[1]")
    assert app.read().get("error", {}).get("code") == -32600
    app.open()
    assert "too_long" in app.call("search", {"query": "x" * 1024 * 1024})
    assert "error" in app.ask("no/such", {})
    assert app.call("search", {"query": "Acme"}) == "当たる主張は無い"


def test_a_client_without_a_handshake_is_served(launch: Callable[..., App]) -> None:
    # MCP 2026-07-28 からは、初期化をせず、要求ごとに版と名前を付ける
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "new", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    app = launch()
    listed = app.ask("tools/list", {"_meta": meta})
    assert "search" in [tool["name"] for tool in listed.get("result", {}).get("tools", [])]
    found = app.ask("tools/call", {"name": "search", "arguments": {"query": "Acme"}, "_meta": meta})
    assert found["result"]["content"][0]["text"] == "当たる主張は無い"


@pytest.mark.parametrize("name", ["connect.md", "connect.ja.md"])
def test_the_settings_in_the_docs_run_relkb_mcp(name: str) -> None:
    page = DOCS / name
    text = page.read_text() if page.exists() else ""
    sections = {part.split("\n", 1)[0]: part for part in text.split("\n## ")[1:]}
    found = {}
    for app in ("Claude Code", "Codex", "Cursor", "VS Code", "Claude Desktop"):
        _, language, rest = sections.get(app, "").partition("```")
        kind, _, body = (language and rest).partition("\n")
        block = body.split("```")[0]
        if kind == "json":
            entry = json.loads(block)["mcpServers"]["relkb"]
            found[app] = [entry["command"].rsplit("/", 1)[-1], *entry["args"]]
        elif kind == "toml":
            entry = tomllib.loads(block)["mcp_servers"]["relkb"]
            found[app] = [entry["command"].rsplit("/", 1)[-1], *entry["args"]]
        elif kind == "bash":
            found[app] = block.split(" -- ")[-1].replace('"', "").split("/")[-1].split()
    apps = ("Claude Code", "Codex", "Cursor", "VS Code", "Claude Desktop")
    assert found == {app: ["relkb", "mcp"] for app in apps}


def test_an_app_without_the_language_setting_gets_english(
    launch: Callable[..., App], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # このマシンの setup の控えを読ませない
    monkeypatch.setenv("HOME", str(tmp_path))
    # 空の値は、設定していないのと同じ
    app = launch(lang="")

    guide = app.open()["result"]["instructions"]
    reply = app.call("search", {"query": "rate limit"})

    # 案内文と返事は、裏で起動したサーバーが作る
    assert "knowledge base" in guide
    assert not re.search("[ぁ-んァ-ヶ一-龠]", guide + reply)
