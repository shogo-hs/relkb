"""`relkb setup`（ADR 0043）を、空のホームと、台本の `claude`・`systemctl`・`loginctl`・`launchctl` で確かめる。

台本の `systemctl` と `launchctl` は、書かれたサービスのファイルを読んでサーバーを起動する。起動に数秒かかる本物の
`relkb serve` は、fake/real を置いたテストだけで使い、ほかは合言葉とポートの扱いだけを真似た代役にする。
"""

import contextlib
import io
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from relkb.adapters.inbound.cli import main
from relkb.i18n import set_language

REPO = Path(__file__).parents[2]
UNIT = ".config/systemd/user/relkb.service"
PLIST = "Library/LaunchAgents/relkb.plist"
JOB = f"gui/{os.getuid()}/relkb"
BOTH = pytest.mark.parametrize(("platform", "name"), [("linux", UNIT), ("darwin", PLIST)])
# どちらのサービスのファイルでも、RELKB_LANG の値そのものが en
ENGLISH = r"RELKB_LANG(=|</key>\s*<string>)en\b"
# 代役のサーバー。強制終了と同じく、止まってもロックのファイルにポートを残す
LIGHT = """
import http.server, os, pathlib, socketserver
data = pathlib.Path.home() / ".local/share/relkb"
data.mkdir(parents=True, exist_ok=True)
if not (data / "token").exists():
    (data / "token").write_text("a" * 64)
# 本物と同じく、起動したときの合言葉を使い続ける
token = (data / "token").read_text().strip()
int(token, 16)
class Answer(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(400 if self.headers["Authorization"] == "Bearer " + token else 401)
        self.end_headers()
socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer(("127.0.0.1", int(os.environ["RELKB_PORT"])), Answer) as server:
    (data / "lock").write_text(os.environ["RELKB_PORT"])
    server.serve_forever()
"""
# 台本。設定を変えるコマンドを、呼ばれた順に commands へ残し、本物と同じファイルを変える
FAKE = """#!{python}
import json, os, pathlib, plistlib, re, shlex, signal, subprocess, sys
home, fake = pathlib.Path(os.environ["HOME"]), pathlib.Path(__file__).parent
name, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
line = " ".join([name, *args])
if not {{"show-user", "show-environment", "is-enabled", "is-active", "print"}} & set(args):
    with (fake / "commands").open("a") as log:
        log.write(line + "\\n")
broken = (fake / "broken").read_text()
if broken and broken in line:
    sys.exit("broken: " + args[-1])
pid, linger, job, enabled = (fake / n for n in ("pid", "linger", "job", "enabled"))
def alive():
    asked = ["kill", "-0", pid.read_text() if pid.exists() else "none"]
    return subprocess.run(asked, capture_output=True).returncode == 0
def start(argv, env):
    log = (fake / "serve.log").open("a")
    # 本物と同じく、端末の RELKB_ の設定はサービスに渡らない。ポートだけは、テストどうしがぶつからないように変える
    kept = {{k: v for k, v in os.environ.items() if not k.startswith("RELKB_")}}
    kept["RELKB_PORT"] = (fake / "port").read_text()
    if not (fake / "real").exists():
        assert pathlib.Path(argv[0]).is_file()
        assert argv[1:] == ["serve"]
        argv = [sys.executable, "-c", {light!r}]
    pid.write_text(str(subprocess.Popen(argv, env={{**kept, **env}}, stdout=log, stderr=log).pid))
def stop():
    if alive():
        os.kill(int(pid.read_text()), signal.SIGTERM)
    pid.unlink(missing_ok=True)
if name == "claude":
    file = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or home) / ".claude.json"
    data = json.loads(file.read_text()) if file.exists() else {{}}
    servers = data.setdefault("mcpServers", {{}})
    if args[1] == "add":
        if "relkb" in servers:
            sys.exit("already exists")
        assert args[-2] == "--header"
        key, value = args[-1].split(": ", 1)
        servers["relkb"] = {{"type": "http", "url": args[7], "headers": {{key: value}}}}
    else:
        del servers["relkb"]
    file.write_text(json.dumps(data))
elif name == "loginctl":
    if args[0] == "show-user":
        assert args[2:] == ["--property=Linger", "--value"]
        print("yes" if linger.exists() else "no")
    else:
        linger.touch() if args[0] == "enable-linger" else linger.unlink()
elif name == "systemctl":
    # 本物は、知らない操作と、名前の無い・違うサービスを断る
    known = {{"show-environment": [], "daemon-reload": []}}
    assert [a for a in args[2:] if a != "--now"] == known.get(args[1], ["relkb"])
    assert args[1] in {{*known, "is-enabled", "is-active", "enable", "disable", "stop"}}
    if args[1] in ("is-enabled", "is-active"):
        yes = enabled.exists() if args[1] == "is-enabled" else alive()
        print("yes" if yes else "no")
        sys.exit(0 if yes else 3)
    if args[1] == "enable":
        enabled.touch()
        unit = (home / "{unit}").read_text()
        found = dict(x.split("=", 1) for x in re.findall("^Environment=(.*)", unit, re.M))
        if not alive():
            line = re.search("^ExecStart=(.*)", unit, re.M)[1]
            # systemd は %% を % に戻し、1 つだけの % を別の値に置き換える
            assert "%" not in line.replace("%%", "")
            start(shlex.split(line.replace("%%", "%")), found)
    if args[1] == "stop":
        stop()
    if args[1] == "disable":
        # ファイルの無いサービスにも disable が通ることは、当てにしない
        if not (home / "{unit}").exists():
            sys.exit("Unit file relkb.service does not exist.")
        enabled.unlink(missing_ok=True)
        if "--now" in args:
            stop()
elif args[0] == "print" and args[1].endswith("/relkb"):
    # 本物と同じく、サーバーが止まっていても、登録があれば成功する
    if not job.exists():
        sys.exit(113)
    print("\\tstate = running\\n\\tpid = " + pid.read_text() if alive() else "\\tstate = not running")
elif args[0] == "bootstrap":
    if job.exists():
        sys.exit("Bootstrap failed: 5: Input/output error")
    job.touch()
    plist = plistlib.loads(pathlib.Path(args[2]).read_bytes())
    assert plist["Label"] == "relkb"
    start(plist["ProgramArguments"], plist["EnvironmentVariables"])
elif args[0] == "bootout":
    assert args[1].endswith("/relkb")
    if not job.exists():
        sys.exit("Boot-out failed: 3: No such process")
    job.unlink()
    stop()
"""


def _read(file: Path) -> str:
    return file.read_text() if file.exists() else ""


class Machine:
    """空のホームと、台本のコマンドだけが見える PATH。"""

    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.root = root
        self.patch = monkeypatch
        self.capsys = capsys
        self.fake = root / "fake"
        self.data = root / ".local/share/relkb"
        self.guide = root / ".claude/CLAUDE.md"
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.fake.mkdir(parents=True)
        (self.fake / "port").write_text(str(self.port))
        self.script = FAKE.format(python=sys.executable, unit=UNIT, light=LIGHT)
        for name in ("claude", "systemctl", "loginctl", "launchctl"):
            (self.fake / name).write_text(self.script)
            (self.fake / name).chmod(0o755)
        self.break_("")
        for name in [n for n in os.environ if n.startswith(("RELKB_", "CLAUDE_CONFIG_DIR"))]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("RELKB_LANG", "ja")
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setenv("PATH", f"{self.fake}:/usr/bin:/bin")
        self.on("linux")
        # 既定のポートでは、このマシンで動いている relkb とぶつかる
        monkeypatch.setattr("relkb.adapters.home.Home.PORT", self.port, raising=False)

    def on(self, platform: str) -> None:
        """この OS のマシンにする。もう片方の OS のコマンドは、必ず失敗する。"""
        self.patch.setattr("sys.platform", platform)
        for name in ("systemctl", "loginctl", "launchctl"):
            found = (name == "launchctl") == (platform == "darwin")
            # 台本を消すと、このマシンの本物が呼ばれうる
            (self.fake / name).write_text(self.script if found else "#!/bin/sh\nexit 127\n")

    def break_(self, words: str) -> None:
        """この文字を含むコマンドを失敗させる（空なら、どれも失敗させない）。"""
        (self.fake / "broken").write_text(words)

    def run(self, *args: str, answer: str = "y\n") -> int:
        self.patch.setattr("sys.stdin", io.StringIO(answer))
        try:
            return main(["setup", *args])
        except SystemExit as stopped:
            # 引数の誤りは argparse が終了コードで返す
            return int(stopped.code or 0)

    def commands(self) -> list[str]:
        """設定を変えるコマンドを、呼ばれた順に返す。"""
        return _read(self.fake / "commands").splitlines()

    def files(self) -> dict[str, bytes]:
        """使う人の設定にあたるファイルの中身（台本の記録と relkb のデータは除く）。"""
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file() and path.relative_to(self.root).parts[0] not in ("fake", ".local")
        }

    def kill(self) -> None:
        """サーバーのプロセスだけを終わらせて、終わるまで待つ。"""
        pid = int((self.fake / "pid").read_text())
        with contextlib.suppress(ProcessLookupError):
            for _ in range(600):
                os.kill(pid, signal.SIGTERM)
                time.sleep(0.1)
            raise TimeoutError(pid)

    @property
    def server(self) -> Any:
        """Claude Code に登録してある relkb の接続。"""
        config = json.loads(_read(self.root / ".claude.json") or "{}")
        return config.get("mcpServers", {}).get("relkb")


@pytest.fixture
def machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[Machine]:
    made = Machine(tmp_path / "user", monkeypatch, capsys)
    yield made
    set_language("ja")
    if (made.fake / "pid").exists():
        made.kill()


def test_setup_connects_claude_code_from_an_empty_home(machine: Machine) -> None:
    (machine.fake / "real").touch()
    assert machine.run() == 0

    token = (machine.data / "token").read_text().strip()
    headers = {"Authorization": f"Bearer {token}"}
    assert machine.server == {"type": "http", "url": machine.url, "headers": headers}
    # 登録したとおりの URL と合言葉で、起動したサーバーが答える
    for sent, refused in ((headers, False), ({}, True)):
        reply = httpx2.post(machine.url, json={}, headers=sent, trust_env=False, timeout=60)
        assert (reply.status_code == 401) == refused
    assert "relkb の search で探す" in machine.guide.read_text()
    # 合言葉そのものは、画面に出さない
    out, err = machine.capsys.readouterr()
    assert out.count("✓ ") == 4
    assert out.endswith("Claude Code の新しいセッションから使える\n")
    assert token not in out + err


def test_setup_restarts_the_server_after_a_crash_and_a_reboot(machine: Machine) -> None:
    machine.patch.setenv("RELKB_LANG", "en")
    assert machine.run() == 0

    assert (machine.root / UNIT).read_text() == (
        "[Unit]\nDescription=relkb\n\n[Service]\n"
        f'ExecStart="{Path(sys.prefix).resolve() / "bin/relkb"}" serve\n'
        "Environment=RELKB_LANG=en\n"
        "Restart=on-failure\nRestartPreventExitStatus=1\nMemoryMax=768M\n\n"
        "[Install]\nWantedBy=default.target\n"
    )
    # enable で起動時に、enable-linger でログインしていなくても始まる
    assert "systemctl --user enable --now relkb" in machine.commands()
    assert "loginctl enable-linger" in machine.commands()


@pytest.mark.parametrize("answer", ["", "\n", "n\n"])
def test_setup_shows_every_change_and_changes_nothing_when_refused(
    answer: str, machine: Machine
) -> None:
    assert machine.run(answer=answer) == 1

    out = machine.capsys.readouterr().out
    for shown in (
        f"{machine.root / UNIT}:\n     [Unit]\n",
        "$ systemctl --user enable --now relkb",
        "$ loginctl enable-linger",
        f"$ claude mcp add --transport http --scope user relkb {machine.url}",
        str(machine.guide),
        "- 調べ物を始める前に",
        f"足した物は {machine.root / '.config/relkb-setup.json'} に控え",
    ):
        assert shown in out
    assert out.endswith("何も変えていない\n")
    assert (machine.files(), machine.commands()) == ({}, [])
    assert not machine.data.exists()


def test_setup_twice_changes_nothing_the_second_time(machine: Machine) -> None:
    assert machine.run() == 0
    files, commands = machine.files(), machine.commands()
    machine.capsys.readouterr()

    # 聞かれないので、答えが無くても済む
    assert machine.run(answer="") == 0

    assert machine.capsys.readouterr().out.startswith("変えるものは無い\n")
    assert (machine.files(), machine.commands()) == (files, commands)


@pytest.mark.parametrize("before", [None, b"", b"- my rule", b"- my rule\r\n\n"])
def test_undo_restores_the_settings_and_keeps_the_data(
    before: bytes | None, machine: Machine
) -> None:
    if before is not None:
        machine.guide.parent.mkdir()
        machine.guide.write_bytes(before)
    (machine.root / ".claude.json").write_text('{"mcpServers": {}, "theme": "dark"}')
    files = machine.files()
    assert machine.run() == 0

    assert machine.run("--undo", answer="n\n") == 1
    assert (machine.root / UNIT).exists()
    # 使う人があとで置き場や Claude Code の設定のフォルダを変えても、setup が足した所を外す
    machine.patch.setenv("RELKB_HOME", str(machine.root / "elsewhere"))
    machine.patch.setenv("CLAUDE_CONFIG_DIR", str(machine.root / "other"))
    assert machine.run("--undo") == 0

    assert machine.files() == files
    assert not (machine.fake / "pid").exists()
    assert (machine.data / "token").exists()
    assert not (machine.fake / "linger").exists()
    machine.capsys.readouterr()
    assert (machine.run("--undo"), machine.capsys.readouterr().out) == (0, "変えるものは無い\n")


@pytest.mark.parametrize("before", ["- my rule", "- my rule\n", ""])
@pytest.mark.parametrize("after", ["\n- added later\n", ""])
def test_undo_keeps_lines_apart_when_the_user_wrote_after_the_guide(
    before: str, after: str, machine: Machine
) -> None:
    kept = machine.root / "dotfiles.md"
    kept.write_text(before)
    kept.chmod(0o640)
    machine.guide.parent.mkdir()
    machine.guide.symlink_to(kept)
    assert machine.run() == 0
    # after が空なら、エディタがファイルの最後の改行を消した場合になる
    kept.write_text(kept.read_text().rstrip() + after)

    assert machine.run("--undo") == 0

    edge = "\n" if before == "- my rule" and after else ""
    assert kept.read_text() == before + edge + after.lstrip()
    # リンクも、元のファイルの権限も残す
    assert machine.guide.is_symlink()
    assert kept.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("step", ["claude mcp add", "loginctl enable-linger"])
def test_setup_continues_where_it_stopped(step: str, machine: Machine) -> None:
    machine.patch.setenv("RELKB_LANG", "en")
    machine.break_(step)
    assert machine.run() == 1
    out, err = machine.capsys.readouterr()
    assert f"{step} failed (broken: " in err
    # 失敗したコマンドが引数を出しても、合言葉は見せない
    assert (machine.data / "token").read_text().strip() not in out + err
    # つながっていないのに、Claude Code から使えるとは言わない
    assert ("  URL: " in out) == (step == "claude mcp add")
    # 権限が無くて最後の設定だけが失敗しても、接続と指示は済んでいる
    assert bool(machine.server) == (step != "claude mcp add")

    machine.break_("")
    # 画面の案内のとおりに続けて RELKB_LANG を付け忘れても、画面と指示は、前に選んだ言語のままにする
    machine.patch.delenv("RELKB_LANG")
    assert machine.run() == 0

    assert machine.server
    assert "Before researching something" in machine.guide.read_text()
    assert (machine.fake / "linger").exists()
    assert machine.commands().count("systemctl --user enable --now relkb") == 1
    assert machine.run("--undo") == 0
    out, err = machine.capsys.readouterr()
    assert out.count("Make these changes? [y/N]") == 2
    assert not re.search("[ぁ-んァ-ヶ一-龠]", out + err)


@BOTH
def test_setup_without_the_language_setting_is_in_english(
    platform: str, name: str, machine: Machine
) -> None:
    machine.on(platform)
    machine.patch.delenv("RELKB_LANG")

    assert machine.run() == 0

    out, err = machine.capsys.readouterr()
    guide = machine.guide.read_text()
    assert "Make these changes? [y/N]" in out
    assert "Before researching something" in guide
    assert not re.search("[ぁ-んァ-ヶ一-龠]", out + err + guide)
    assert re.search(ENGLISH, (machine.root / name).read_text())


@pytest.mark.parametrize(
    ("lang", "shown"),
    [("ja", "保存先（"), ("en", "There is no store")],
)
def test_other_commands_keep_the_language_setup_ran_with(
    lang: str, shown: str, machine: Machine
) -> None:
    machine.patch.setenv("RELKB_LANG", lang)
    assert machine.run() == 0
    machine.patch.delenv("RELKB_LANG")
    machine.capsys.readouterr()

    assert main(["read"]) == 1

    assert shown in machine.capsys.readouterr().err
    # 設定があれば、控えより優先する
    machine.patch.setenv("RELKB_LANG", "en" if lang == "ja" else "ja")
    assert main(["read"]) == 1
    assert shown not in machine.capsys.readouterr().err


@BOTH
def test_undo_then_setup_switches_to_english(platform: str, name: str, machine: Machine) -> None:
    # README.md の、前の版の setup で日本語になった人の手順
    machine.on(platform)
    assert machine.run() == 0
    assert "調べ物を始める前に" in machine.guide.read_text()
    assert "この内容で変える? [y/N]" in machine.capsys.readouterr().out

    machine.patch.setenv("RELKB_LANG", "en")
    assert machine.run("--undo") == 0
    assert "Make these changes? [y/N]" in machine.capsys.readouterr().out
    assert machine.run() == 0

    assert re.search(ENGLISH, (machine.root / name).read_text())
    assert "Before researching something" in machine.guide.read_text()
    assert "調べ物を始める前に" not in machine.guide.read_text()


@BOTH
@pytest.mark.parametrize("token", ["", "broken\n", "0" * 64 + "\n"])
def test_setup_stops_when_the_token_does_not_match_the_running_server(
    token: str, platform: str, name: str, machine: Machine
) -> None:
    machine.on(platform)
    assert machine.run() == 0
    file = machine.data / "token"
    file.write_text(token)
    if not token:
        file.unlink()
    files, commands = machine.files(), machine.commands()

    assert machine.run() == 1

    # 今の接続を外さず、サーバーの知らない合言葉も作らない
    err = machine.capsys.readouterr().err
    assert f"合言葉のファイル（{file}）が、動いているサーバーの合言葉と合わない" in err
    assert (machine.files(), machine.commands(), _read(file)) == (files, commands, token)
    restart = {UNIT: "systemctl --user restart relkb", PLIST: f"launchctl kickstart -k {JOB}"}
    assert err.endswith(f"$ {restart[name]}\n")


@pytest.mark.parametrize("installed", [False, True])
def test_setup_without_claude_code_shows_how_to_connect(installed: bool, machine: Machine) -> None:
    if installed:
        machine.patch.setenv("CLAUDE_CONFIG_DIR", str(machine.root))
    else:
        (machine.fake / "claude").unlink()
    # 最後の設定が失敗しても、つなぎ方は見せる
    machine.break_("enable-linger")
    assert machine.run() == 1
    machine.break_("")
    assert machine.run() == 0
    out, err = machine.capsys.readouterr()
    assert out.count(f"  URL: {machine.url}\n") == 2
    assert f"Authorization: Bearer <{machine.data / 'token'} の中身>" in out
    assert (machine.data / "token").read_text().strip() not in out + err
    assert machine.server is None
    assert not machine.guide.exists()
    # あとで使う人が自分で足した接続は、外さない
    machine.patch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    mine = json.dumps({"mcpServers": {"relkb": {"type": "http", "url": machine.url}}})
    (machine.root / ".claude.json").write_text(mine)
    assert machine.run("--undo") == 0
    assert machine.files() == {".claude.json": mine.encode()}


@pytest.mark.parametrize("step", ["daemon-reload", "disable-linger", "claude mcp remove"])
def test_undo_continues_where_it_stopped(step: str, machine: Machine) -> None:
    assert machine.run() == 0
    machine.break_(step)
    assert machine.run("--undo") == 1
    machine.break_("")
    assert machine.run("--undo") == 0

    assert machine.files().keys() == {".claude.json"}
    assert machine.server is None


@BOTH
def test_setup_rewrites_its_own_service_when_the_server_does_not_run(
    platform: str, name: str, machine: Machine
) -> None:
    machine.on(platform)
    machine.patch.setenv("RELKB_LANG", "en")
    # 合言葉のファイルが壊れていて、serve が起動できない
    machine.data.mkdir(parents=True)
    (machine.data / "token").write_text("broken\n")
    with machine.patch.context() as short:
        short.setattr("relkb.adapters.inbound.setup.WAIT_SECONDS", 0.5)
        assert machine.run() == 1
    log = {UNIT: "journalctl --user -u relkb -e", PLIST: "~/Library/Logs/relkb.log"}[name]
    assert f"({log}). Fix it, then run relkb setup again" in machine.capsys.readouterr().err
    assert machine.server is None
    machine.kill()

    (machine.data / "token").unlink()
    # 付け忘れても、前に選んだ言語のまま起動する
    machine.patch.delenv("RELKB_LANG")
    assert machine.run() == 0

    assert machine.server
    assert re.search(ENGLISH, (machine.root / name).read_text())
    # 合言葉が変わっていれば、つなぎ直す
    machine.kill()
    (machine.data / "token").write_text("0" * 64 + "\n")
    assert machine.run() == 0
    assert machine.server["headers"] == {"Authorization": f"Bearer {'0' * 64}"}
    assert machine.run("--undo") == 0
    assert machine.files().keys() == {".claude.json"}


OWN = '{"mcpServers": {"relkb": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}'


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        (UNIT, "[Service]\nExecStart=relkb serve\n", "サービスの設定"),
        (f"{UNIT}.d/override.conf", "[Service]\nMemoryMax=2G\n", "サービスの設定"),
        (".claude.json", OWN, "relkb の接続がある"),
        (".claude.json", f'{{"projects": {{"/work/acme": {OWN}}}}}', "relkb の接続がある"),
        (None, "", "環境変数 RELKB_PORT が設定してある"),
    ],
)
def test_setup_stops_without_changes_when_the_user_configured_relkb(
    name: str | None, text: str, reason: str, machine: Machine
) -> None:
    if name is None:
        machine.patch.setenv("RELKB_PORT", "8800")
    else:
        (machine.root / name).parent.mkdir(parents=True, exist_ok=True)
        (machine.root / name).write_text(text)
    files = machine.files()

    assert machine.run() == 1

    err = machine.capsys.readouterr().err
    assert reason in err
    assert "docs/operations.ja.md#手で設定する" in err
    assert (machine.files(), machine.commands()) == (files, [])


@BOTH
def test_setup_and_undo_leave_what_the_user_changed_after_setup(
    platform: str, name: str, machine: Machine
) -> None:
    machine.on(platform)
    assert machine.run() == 0
    commands = machine.commands()
    edits = {
        ".claude.json": ('"headers": {', '"headers": {"X-Team": "acme", '),
        ".claude/CLAUDE.md": ("<!-- relkb:end", "- 社内の資料は探さない\n<!-- relkb:end"),
        name: ("RELKB_LANG", "RELKB_EVENTS"),
    }
    for path, (old, new) in edits.items():
        file = machine.root / path
        file.write_text(file.read_text().replace(old, new))
        assert machine.run() == 1
    err = machine.capsys.readouterr().err
    assert "relkb の接続がある" in err
    assert "サービスの設定" in err
    kept = {path: (machine.root / path).read_bytes() for path in edits}

    assert machine.run("--undo") == 0

    # setup のままなのは、ログアウトしても止めない設定だけ
    linger = [] if name == PLIST else ["loginctl disable-linger"]
    record = ".config/relkb-setup.json"
    assert machine.files() == kept | {record: (machine.root / record).read_bytes()}
    assert machine.commands() == commands + linger
    out = machine.capsys.readouterr().out
    # 残すサーバーにも効くことを、答える前に見せる
    asked = out.split("✓")[0]
    assert ("残す relkb のサービスも、ログアウトすると止まる" in asked) == bool(linger)
    for left in (machine.root / name, machine.guide, "Claude Code に登録した relkb"):
        assert f"{left} は書き直してあるので残す" in out
    assert f"$ rm {machine.root / name}" in out
    assert "$ claude mcp remove --scope user relkb\n" in out
    assert "新しいセッションから使える" not in out
    # サーバーも、使う人のものとして動かしたままにする
    os.kill(int((machine.fake / "pid").read_text()), 0)
    # 控えの無いマシンでは、よそから持ってきた指示にも触らない
    (machine.root / ".config/relkb-setup.json").unlink()
    assert machine.run("--undo") == 0
    assert machine.files() == kept


def test_undo_tells_about_instructions_left_without_their_markers(machine: Machine) -> None:
    assert machine.run() == 0
    items = "".join(
        line for line in machine.guide.read_text().splitlines(True) if "relkb:" not in line
    )
    machine.guide.write_text(f"- my rule\n{items}")

    assert machine.run("--undo") == 0

    out = machine.capsys.readouterr().out
    assert (
        f"{machine.guide} は書き直してあるので残す。要らなければ、次を自分で外す:\n{items}" in out
    )
    assert machine.guide.read_text() == f"- my rule\n{items}"
    # 自分で外したあとは、もう何も言わず、控えも消す
    machine.guide.write_text("- my rule\n")
    assert machine.run("--undo") == 0
    assert machine.capsys.readouterr().out == "変えるものは無い\n"
    assert not (machine.root / ".config/relkb-setup.json").exists()
    # 3 項目も自分で消してあれば、何も言わない
    machine.guide.unlink()
    assert machine.run() == 0
    machine.guide.write_text("- my rule\n")
    assert machine.run("--undo") == 0
    assert "書き直してある" not in machine.capsys.readouterr().out


@BOTH
def test_undo_shows_how_to_remove_what_stays_every_time(
    platform: str, name: str, machine: Machine
) -> None:
    machine.on(platform)
    assert machine.run() == 0
    service = machine.root / name
    service.write_text(service.read_text().replace("RELKB_LANG", "RELKB_EVENTS"))
    how = f"$ rm {service}\n"
    assert machine.run("--undo") == 0
    assert how in machine.capsys.readouterr().out

    # 画面を閉じてしまっても、もう一度実行すれば外し方が分かる
    assert machine.run("--undo") == 0
    out = machine.capsys.readouterr().out
    assert how in out
    assert "relkb setup --undo をもう一度実行すると、また見られる" in out

    # 見せたとおりに外したあとは、控えも残らない
    machine.kill()
    (machine.fake / "job").unlink(missing_ok=True)
    service.unlink()
    assert machine.run("--undo") == 0
    assert machine.capsys.readouterr().out == "変えるものは無い\n"
    assert not (machine.root / ".config/relkb-setup.json").exists()


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_undo_tells_setup_lines_from_the_users_own(lang: str, machine: Machine) -> None:
    machine.patch.setenv("RELKB_LANG", lang)
    assert machine.run() == 0
    lines = [x for x in machine.guide.read_text().splitlines() if "relkb:" not in x]
    # 目印を消し、setup の文を少し直し、relkb に触れる自分の文も書いてある
    edited = [
        line.replace("まとめ", "メモ").replace("summary", "short note").replace("doc:d", "doc:D")
        for line in lines
    ]
    own = ["- 社内の relkb は触らない", "- Ask Dana before you change the relkb server"]
    machine.guide.write_text("\n".join([own[0], *edited, own[1]]) + "\n")
    machine.capsys.readouterr()

    assert machine.run("--undo") == 0

    out = machine.capsys.readouterr().out
    assert "\n".join(["", *edited, ""]) in out
    assert [line for line in own if line in out] == []


@BOTH
def test_undo_stops_the_server_whose_service_file_is_gone(
    platform: str, name: str, machine: Machine
) -> None:
    machine.on(platform)
    assert machine.run() == 0
    (machine.root / name).unlink()

    assert machine.run("--undo") == 0

    assert not (machine.fake / "pid").exists()
    stop = f"launchctl bootout {JOB}" if name == PLIST else "systemctl --user stop relkb"
    assert stop in machine.commands()


def test_an_empty_drop_in_folder_is_not_an_edit(machine: Machine) -> None:
    folder = machine.root / f"{UNIT}.d"
    folder.mkdir(parents=True)
    assert machine.run() == 0

    assert machine.run("--undo") == 0

    assert "書き直してある" not in machine.capsys.readouterr().out
    assert not (machine.root / UNIT).exists()
    assert not (machine.fake / "pid").exists()


def test_undo_tells_about_a_drop_in_left_without_its_service(machine: Machine) -> None:
    assert machine.run() == 0
    added = machine.root / f"{UNIT}.d/override.conf"
    added.parent.mkdir()
    added.write_text("[Service]\nMemoryMax=2G\n")
    machine.kill()
    (machine.root / UNIT).unlink()

    assert machine.run("--undo") == 0

    out = machine.capsys.readouterr().out
    how = f"$ rm -r {added.parent}\n$ systemctl --user daemon-reload\n"
    assert f"{added.parent} は書き直してあるので残す。要らなければ、次を自分で外す:\n{how}" in out
    assert added.exists()
    # 次の setup も、もう無いサービスのファイルではなく、残っている設定を指す
    assert machine.run() == 1
    assert f"サービスの設定（{added.parent}）がある" in machine.capsys.readouterr().err
    machine.patch.setenv("RELKB_LANG", "en")
    assert machine.run() == 1
    assert "service file" not in machine.capsys.readouterr().err


def test_undo_on_macos_stops_the_running_server(machine: Machine) -> None:
    machine.on("darwin")
    assert machine.run() == 0

    assert machine.run("--undo") == 0

    assert f"$ launchctl bootout {JOB}\n" in machine.capsys.readouterr().out
    assert machine.commands()[-2:] == [
        f"launchctl bootout {JOB}",
        "claude mcp remove --scope user relkb",
    ]
    assert not (machine.fake / "pid").exists()
    assert not (machine.root / PLIST).exists()


def test_the_service_starts_from_a_folder_with_special_characters(machine: Machine) -> None:
    prefix = machine.root / r'a "b" 100% c\\d'
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/relkb").touch()
    machine.patch.setattr("sys.prefix", str(prefix))

    assert machine.run() == 0


def test_a_missing_command_is_reported_as_a_failure(machine: Machine) -> None:
    # loginctl の無い Linux（systemd-logind を入れていないもの）
    (machine.fake / "loginctl").unlink()
    # このマシンの本物を呼ばないように、台本と、台本が使う kill だけを見せる
    (machine.fake / "kill").symlink_to(shutil.which("kill") or "/bin/kill")
    machine.patch.setenv("PATH", str(machine.fake))

    assert machine.run() == 1

    reason = "loginctl enable-linger が失敗した（No such file or directory）"
    assert reason in machine.capsys.readouterr().err


def test_undo_removes_a_connection_saved_in_another_key_order(machine: Machine) -> None:
    assert machine.run() == 0
    turned = dict(reversed(machine.server.items()))
    (machine.root / ".claude.json").write_text(json.dumps({"mcpServers": {"relkb": turned}}))

    assert machine.run("--undo") == 0

    assert machine.server is None


def test_undo_leaves_a_service_with_a_drop_in(machine: Machine) -> None:
    assert machine.run() == 0
    added = machine.root / f"{UNIT}.d/override.conf"
    added.parent.mkdir()
    added.write_text("[Service]\nMemoryMax=2G\n")

    assert machine.run("--undo") == 0

    # setup の再実行と同じく、書き直したサービスとみなして、動かしたまま残す
    assert (machine.root / UNIT).exists()
    os.kill(int((machine.fake / "pid").read_text()), 0)
    out = machine.capsys.readouterr().out
    assert f"$ rm -r {machine.root / UNIT} {added.parent}\n" in out


@pytest.mark.parametrize(
    ("lang", "shown"),
    [
        (
            "ja",
            "claude コマンドが無いので、Claude Code に登録した relkb は残す。"
            "claude を使えるようにしてから relkb setup --undo をもう一度実行すると外せる。",
        ),
        (
            "en",
            "The claude command was not found, so the relkb connection in Claude Code stays. "
            "To remove it, make claude available and run relkb setup --undo again.",
        ),
    ],
)
def test_undo_removes_the_connection_once_claude_is_back(
    lang: str, shown: str, machine: Machine
) -> None:
    machine.patch.setenv("RELKB_LANG", lang)
    assert machine.run() == 0
    connection = machine.server
    (machine.fake / "claude").rename(machine.fake / "hidden")

    # 控えた言語で続けるので、RELKB_LANG を付け忘れてもよい
    machine.patch.delenv("RELKB_LANG")
    # claude が見えないまま何度実行しても、接続のほかは外し終え、残した接続の外し方を見せる
    for _ in range(2):
        machine.capsys.readouterr()
        assert machine.run("--undo") == 0
        out = machine.capsys.readouterr().out
        assert shown in out
        assert str(machine.root / ".claude.json") in out
        assert machine.server == connection
        assert machine.files().keys() == {".claude.json", ".config/relkb-setup.json"}
    # そのあとで使う人が自分で有効にした設定は、続きの --undo で外さない
    (machine.fake / "linger").touch()

    (machine.fake / "hidden").rename(machine.fake / "claude")
    assert machine.run("--undo") == 0

    assert machine.server is None
    assert machine.files().keys() == {".claude.json"}
    assert (machine.fake / "linger").exists()


def test_undo_without_claude_does_not_promise_to_remove_an_edited_connection(
    machine: Machine,
) -> None:
    assert machine.run() == 0
    file = machine.root / ".claude.json"
    file.write_text(file.read_text().replace('"headers": {', '"headers": {"X-Team": "acme", '))
    (machine.fake / "claude").unlink()

    assert machine.run("--undo") == 0

    out = machine.capsys.readouterr().out
    assert "Claude Code に登録した relkb は書き直してあるので残す" in out
    assert "もう一度実行すると外せる" not in out


def test_undo_forgets_a_connection_removed_by_hand(machine: Machine) -> None:
    assert machine.run() == 0
    (machine.fake / "claude").unlink()
    assert machine.run("--undo") == 0
    (machine.root / ".claude.json").write_text("{}")

    assert machine.run("--undo") == 0

    assert machine.files() == {".claude.json": b"{}"}


def test_setup_works_again_after_an_undo_without_claude(machine: Machine) -> None:
    assert machine.run() == 0
    connection = machine.server
    (machine.fake / "claude").rename(machine.fake / "hidden")
    assert machine.run("--undo") == 0
    (machine.fake / "hidden").rename(machine.fake / "claude")

    # 残した接続を、使う人が自分で足した物と取り違えて断らない
    assert machine.run() == 0

    assert machine.server == connection
    assert (machine.root / UNIT).exists()
    assert "relkb の search で探す" in machine.guide.read_text()
    assert machine.run("--undo") == 0
    assert machine.files().keys() == {".claude.json"}
    assert machine.server is None


def test_setup_takes_over_from_the_server_of_an_open_app(machine: Machine) -> None:
    (machine.fake / "real").touch()
    command = "import sys; from relkb.adapters.inbound.cli import main; sys.exit(main(['mcp']))"
    info = {"name": "codex", "version": "1"}
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": info}
    with subprocess.Popen(  # noqa: S603  引数はこのテストが決めた値だけ
        [sys.executable, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as app:

        def ask(method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert app.stdin is not None
            assert app.stdout is not None
            message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            # 起動できずに終わっていたら、返事が無いことで分かる
            with contextlib.suppress(BrokenPipeError):
                app.stdin.write(json.dumps(message).encode() + b"\n")
                app.stdin.flush()
            return dict(json.loads(app.stdout.readline() or "{}"))

        assert "result" in ask("initialize", params)
        assert _read(machine.data / "lock").strip() not in ("", str(machine.port))
        # アプリを開いたままでも断らず、裏のサーバーが譲って、常駐のサーバーに替わる
        assert machine.run() == 0
        assert _read(machine.data / "lock").strip() == str(machine.port)
        assert ask("ping", {}).get("result") == {}


def test_setup_refuses_a_used_port_and_a_missing_service_manager(machine: Machine) -> None:
    with socket.create_server(("127.0.0.1", machine.port)):
        assert machine.run() == 1
    assert f"ポート {machine.port} を、ほかの" in machine.capsys.readouterr().err

    # 手で起動した relkb serve は譲らないので、止めてもらう
    machine.data.mkdir(parents=True)
    with socket.create_server(("127.0.0.1", 0)) as serve:
        port = serve.getsockname()[1]
        (machine.data / "lock").write_text(f"{port}\n")
        assert machine.run() == 1
    assert f"ポート {port} を、ほかの" in machine.capsys.readouterr().err

    machine.break_("systemctl")
    assert machine.run() == 1
    assert "サービスを登録できない" in machine.capsys.readouterr().err

    # uvx の一時の環境
    prefix = machine.fake / "uv/archive-v0/abc"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/relkb").touch()
    machine.patch.setattr("sys.prefix", str(prefix))
    assert machine.run() == 1
    assert "一時の環境" in machine.capsys.readouterr().err
    assert (machine.files(), machine.commands()) == ({}, [])


def test_setup_uses_launchd_on_macos_and_undoes_it(machine: Machine) -> None:
    machine.on("darwin")
    # 指示に relkb のことがもう書いてあれば、足さない
    machine.guide.parent.mkdir()
    machine.guide.write_text("- 調べる前に relkb で探す\n")
    assert machine.run() == 0
    assert machine.guide.read_text() == "- 調べる前に relkb で探す\n"

    file = machine.root / PLIST
    plist = plistlib.loads(file.read_bytes())
    assert plist["ProgramArguments"] == [str(Path(sys.prefix).resolve() / "bin/relkb"), "serve"]
    assert (plist["RunAtLoad"], plist["KeepAlive"]) == (True, {"Crashed": True})
    assert plist["StandardErrorPath"] == str(machine.root / "Library/Logs/relkb.log")
    # サーバーだけが終わり、launchd の登録は残っているところから、起動し直す
    machine.kill()
    done = len(machine.commands())
    assert machine.run() == 0
    start = f"launchctl bootstrap {JOB.removesuffix('/relkb')} {file}"
    assert machine.commands()[done:] == [f"launchctl bootout {JOB}", start]
    # 使う人が先に止めてあっても、元に戻せる
    subprocess.run([str(machine.fake / "launchctl"), "bootout", JOB], check=True)  # noqa: S603

    assert machine.run("--undo") == 0

    assert not file.exists()
    assert not [line for line in machine.commands() if "ctl --user" in line or "loginctl" in line]


@pytest.mark.parametrize(
    ("lang", "page"), [("ja", "docs/operations.ja.md"), ("en", "docs/operations.md")]
)
def test_the_guide_is_the_same_as_in_the_docs(lang: str, page: str, machine: Machine) -> None:
    machine.patch.setenv("RELKB_LANG", lang)

    machine.run(answer="")

    shown = re.sub(r"^     ", "", machine.capsys.readouterr().out, flags=re.MULTILINE)
    guide = (REPO / page).read_text().split("```markdown\n", 1)[1].split("```", 1)[0]
    assert guide in shown


@pytest.mark.parametrize(
    ("lang", "line"),
    [
        (
            "ja",
            "おすすめや自分の判断も答えたなら、最後にそれを、その事実を based_on でつないだ推論",
        ),
        (
            "en",
            "a recommendation or a judgment of your own, remember it last, as an inference with based_on",
        ),
    ],
)
def test_the_guide_asks_for_the_agents_own_judgment(lang: str, line: str, machine: Machine) -> None:
    # 事実だけを残すと、次の会話が「前に何と結論した?」に答えられない
    machine.patch.setenv("RELKB_LANG", lang)

    assert machine.run() == 0

    assert line in machine.guide.read_text()


# 0.5.9 と 0.5.10 の setup が足した文
OLDER = {
    "ja": "- 調べ物を始める前に、前に調べたことが無いかを relkb の search で探す。"
    "詳しく知りたい主張は read_doc に主張の番号を渡して読む。\n"
    "- Web ページは relkb の fetch_doc で取得してから read_doc で読む（引用を照合できるように）。\n"
    "- 調べて分かったことは、まとめを write_doc で書き、結論を 1 つずつ remember で入れる。\n"
    "  出所には、ページの URL と、まとめの番号（doc:d<番号>）の両方を書く。\n",
    "en": "- Before researching something, use relkb's search to see if it was researched before. "
    "To read a claim in detail, pass its id to read_doc.\n"
    "- Fetch web pages with relkb's fetch_doc and read them with read_doc, "
    "so that quotes can be checked.\n"
    "- After researching something, write a note with write_doc, "
    "then remember each conclusion as one claim.\n"
    "  Cite both the page's URL and the note (doc:d<number>).\n",
}


def _set_up_by_an_older_version(machine: Machine, lang: str) -> tuple[str, str]:
    """前の版の setup で始めた状態にする。

    Returns:
        今の版が足す文と、前の版の文が入った指示のファイルの中身。
    """
    machine.patch.setenv("RELKB_LANG", lang)
    machine.guide.parent.mkdir(parents=True, exist_ok=True)
    machine.guide.write_text("# mine\n")
    assert machine.run() == 0
    record = machine.root / ".config/relkb-setup.json"
    noted = json.loads(record.read_text())
    written = machine.guide.read_text().replace(noted["guide"], OLDER[lang])
    machine.guide.write_text(written)
    record.write_text(json.dumps(noted | {"guide": OLDER[lang]}))
    # 言語は、控えから引き継ぐ
    machine.patch.delenv("RELKB_LANG")
    return noted["guide"], written


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_a_guide_written_by_an_older_setup_is_kept_and_undone(lang: str, machine: Machine) -> None:
    _, written = _set_up_by_an_older_version(machine, lang)

    assert machine.run() == 0
    assert machine.guide.read_text() == written
    assert machine.run("--undo") == 0

    assert machine.guide.read_text() == "# mine\n"
    assert not (machine.root / ".config/relkb-setup.json").exists()


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_an_older_guide_is_renewed_by_deleting_it_and_running_setup(
    lang: str, machine: Machine
) -> None:
    # docs/operations の「更新する」の手順
    current, written = _set_up_by_an_older_version(machine, lang)
    block = f"<!-- relkb:start -->\n{OLDER[lang]}<!-- relkb:end -->\n"
    assert block in written
    machine.guide.write_text(written.replace(block, ""))
    done = machine.commands()

    assert machine.run() == 0

    assert machine.guide.read_text().endswith(block.replace(OLDER[lang], current))
    # サーバーも接続もそのまま
    assert machine.commands() == done
    assert machine.run("--undo") == 0
    assert machine.guide.read_text().strip() == "# mine"
    assert not (machine.root / ".config/relkb-setup.json").exists()
