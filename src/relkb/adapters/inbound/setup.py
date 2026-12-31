"""初めて使う人のために、サーバーの常駐とエージェントへの接続を 1 回で済ませる（`relkb setup`。ADR 0043）。

扱うのは、既定のポートと置き場で使う場合だけにする。自分で設定した物が 1 つでも見つかれば、何も変えずに、手で設定する
手順を案内して止まる。変える中身は先に全部見せる。足した物は `_record_file` に控え、`--undo` はそれだけを外す。
"""

import contextlib
import difflib
import hashlib
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import httpx2

from relkb.adapters.home import Home, setting
from relkb.i18n import language, set_language, tr

# 起動したサーバーが受け付けを始めるまで待つ秒数
WAIT_SECONDS = 60
_START, _END = "<!-- relkb:start -->", "<!-- relkb:end -->"
# 前の文との境に足した改行も、一緒に外す
_BLOCK = re.compile(rf"(?:\r?\n)?{_START}.*?{_END}(?:\r?\n)?".encode(), re.DOTALL)
# uvx の一時の環境は uv のキャッシュの中にあり、掃除で消える
_UV_CACHE = re.compile(r"(archive|environments|builds)-v\d+")
_MCP = ("claude", "mcp")
_MCP_REMOVE = (*_MCP, "remove", "--scope", "user", "relkb")


class SetupError(Exception):
    """設定を進められないときに送出する（文は人に見せる）。"""


class _Step(NamedTuple):
    """変更 1 つ。title と detail を先に見せ、了解のあとで act を呼ぶ。"""

    title: str
    detail: str
    act: Callable[[], None]


def setup(*, undo: bool) -> int:
    """変える中身を見せ、了解を得てから、設定を足すか元に戻す。

    Args:
        undo: 真なら、前の setup が足した物を外す。relkb の記録には触らない。

    Returns:
        終了コード。0 が全部済んだとき（変える物が無いときを含む）、1 が断られたか、途中で止まったとき。
    """
    code, planned = 0, False
    try:
        # RELKB_LANG を付け忘れても、前に選んだ言語で聞き、同じ言語の指示とサービスを書く
        if not setting("RELKB_LANG"):
            set_language(_json(_record_file()).get("lang") or language())
        steps = _undo_steps() if undo else _setup_steps()
        if steps and not _agreed(steps):
            print(tr("何も変えていない"))
            return 1
        planned = True
        for step in steps:
            step.act()
            print(f"✓ {step.title}", flush=True)
        left = undo and _forget()
        if not steps:
            print(tr("変えるものは無い"))
        elif undo:
            print(tr("元に戻した。relkb に覚えさせた記録は残っている"))
        else:
            print(tr("済んだ。元に戻すには relkb setup --undo"))
        if left:
            print(
                tr(
                    "残した物の外し方は、relkb setup --undo をもう一度実行すると、また見られる",
                    "（relkb を消したあとは見られない）",
                )
            )
    except (SetupError, OSError) as error:
        print(error, file=sys.stderr)
        code = 1
    # 最後の変更だけが失敗したときも、サーバーが動いていれば、つなぎ方を見せる
    if planned and not undo and Home.from_env().serving() == Home.PORT:
        print(_how_to_connect())
    return code


def _agreed(steps: list[_Step]) -> bool:
    """変える中身を全部見せて、進めてよいかを聞く。

    Args:
        steps: これからする変更。

    Returns:
        y か yes と答えたら真。ほかの答えと、答えを読めないとき（入力が閉じている・Ctrl-C）は偽。
    """
    print(tr("次のとおりに変える:"))
    for number, step in enumerate(steps, 1):
        print(f"\n{number}. {step.title}")
        print("".join(f"     {line}\n" for line in step.detail.splitlines()), end="")
    print("\n" + tr(t"足した物は {_record_file()} に控え、元に戻し終えたら消す"))
    try:
        return input("\n" + tr("この内容で変える? [y/N] ")).strip().lower() in ("y", "yes")
    except EOFError, KeyboardInterrupt:
        print()
        return False


def _how_to_connect() -> str:
    """サーバーが動いたあとに、使い始め方を見せる文を返す。合言葉は見せず、ファイルの場所を書く。

    Returns:
        Claude Code につないだなら、その 1 行。つないでいなければ、MCP クライアントに設定する値。
    """
    if _claude() and _registered():
        return tr("Claude Code の新しいセッションから使える")
    return tr(
        "MCP クライアントには、次を設定する:\n",
        t"  URL: {_url()}\n",
        t"  ヘッダー: Authorization: Bearer <{Home.from_env().token_file} の中身>\n",
        t"いつ relkb を使うかも、エージェントへの指示に足す（文の例: {_manual()}）",
    )


def _manual() -> str:
    """手で設定する手順の URL を返す（uv で入れた人の手元に docs/ は無い）。"""
    return tr("https://github.com/shogo-hs/relkb/blob/main/docs/operations.ja.md#手で設定する")


def _by_hand(reason: str) -> SetupError:
    """自分で設定した物が見つかったときの、止まる理由と案内を作る。

    Args:
        reason: 見つけた物。

    Returns:
        送出する例外。
    """
    return SetupError(
        tr(
            t"{reason}。relkb setup は初めて使う人のためのコマンドなので、何も変えずに止めた。",
            t"手で設定する手順: {_manual()}",
        )
    )


def _setup_steps() -> list[_Step]:
    """今の状態を見て、まだ済んでいない変更だけを並べる。何も変えない。

    Returns:
        する順に並べた変更。

    Raises:
        SetupError: 自分で設定した物があるか、このまま進めると動かない設定になるとき。
    """
    entry = _check_untouched()
    steps = []
    active = _active()
    if active:
        _wait()
    enabled = _mac() or _output(*_systemctl("is-enabled", "relkb"))
    if not (active and enabled and _service_file().exists()):
        steps.append(_start(active=active))
    if _claude():
        token = Home.from_env().existing_token()
        sent = ((entry or {}).get("headers") or {}).get("Authorization")
        if entry is None or sent != f"Bearer {token}":
            steps.append(_connect(again=entry is not None))
        guide = _guide_file()
        if not guide.exists() or b"relkb" not in guide.read_bytes():
            steps.append(_add_guide())
        elif not _BLOCK.search(guide.read_bytes()):
            print(tr(t"{guide} には relkb のことがもう書いてあるので、指示は足さない"))
    # 権限が要って失敗しうるので、最後にする
    if not _mac() and not _lingers():
        command = ("loginctl", "enable-linger")

        def keep() -> None:
            _do(*command)
            _note(linger=True)

        title = tr("ログアウトしても止めず、マシンの起動と一緒に始める")
        steps.append(_Step(title, _shell(command), keep))
    return steps


def _check_untouched() -> dict[str, Any] | None:
    """自分で設定した物が無いことを確かめる。前の setup が書いたままの物は、あってもよい。

    Returns:
        前の setup がした、Claude Code の登録。無いか、Claude Code につながないなら None。

    Raises:
        SetupError: ポートや置き場などの設定・サービスのファイル・relkb の接続の、どれかを自分で設定してあるとき。
    """
    ours = {n for n in os.environ if n.startswith("RELKB_") and setting(n)} - {"RELKB_LANG"}
    if ours:
        raise _by_hand(tr(t"環境変数 {', '.join(sorted(ours))} が設定してある"))
    record, file = _json(_record_file()), _service_file()
    changed = file.exists() and file.read_bytes() != record.get("service", "").encode()
    if changed or _extended():
        found = file if changed else _drop_ins()
        raise _by_hand(tr(t"自分で書いたか書き直したサービスの設定（{found}）がある"))
    entry = _registered() if _claude() else None
    others = [entry] if entry and record.get("mcp") != _digest(entry) else []
    if _claude():
        # フォルダごとの登録（claude mcp add の既定）は、setup はしない
        folders = (_json(_claude_config()).get("projects") or {}).values()
        others += [f for f in folders if "relkb" in (f.get("mcpServers") or {})]
    if others:
        raise _by_hand(tr("Claude Code に、自分で登録したか変えた relkb の接続がある"))
    return entry


def _undo_steps() -> list[_Step]:
    """前の setup が足して、今もそのまま残っている物を外す変更を並べる。何も変えない。

    Returns:
        する順に並べた変更。どれも今の状態から決めるので、途中で止まっても、もう一度実行すれば残りだけになる。
    """
    steps = []
    record, guide = _json(_record_file()), _guide_file()
    if "service" in record:
        steps += _undo_service(record["service"])
    if record.get("linger") and _lingers():
        command = ("loginctl", "disable-linger")
        title = tr("ログアウトすると、この利用者のサービスが止まる設定に戻す")
        detail = _shell(command)
        if _service_file().exists() and not steps:
            detail += "\n" + tr("（残す relkb のサービスも、ログアウトすると止まる）")
        steps.append(_Step(title, detail, lambda: _do(*command)))
    if lines := _left_guide(record):
        # エディタが変えうる改行と空白の違いは、書き直したとみなさない
        if lines.split() == f"{_START}\n{record['guide']}{_END}".split():
            title = tr(t"{guide} から relkb の指示を外す")
            steps.append(_Step(title, lines, _remove_guide))
        else:
            print(_kept(str(guide), lines))
    entry = _registered()
    if entry and "mcp" in record and record["mcp"] != _digest(entry):
        print(_kept(tr("Claude Code に登録した relkb"), _shell(_MCP_REMOVE)))
    elif entry and "mcp" in record and shutil.which("claude") is None:
        print(
            tr(
                "claude コマンドが無いので、Claude Code に登録した relkb は残す。",
                "claude を使えるようにしてから relkb setup --undo をもう一度実行すると外せる。",
                t"Claude Code をもう使わないなら、{_claude_config()} の mcpServers から relkb を消す",
            )
        )
    elif entry and "mcp" in record:
        title = tr("Claude Code の接続を外す")
        steps.append(_Step(title, _shell(_MCP_REMOVE), lambda: _do(*_MCP_REMOVE)))
    return steps


def _left_guide(record: dict[str, Any]) -> str:
    """指示のファイルに残っている、前の setup が足した行を返す。使う人が直した行も含む。

    Args:
        record: 控え。

    Returns:
        目印の行で囲んだ所。目印だけが消してあれば、足した行と、それを少し直した行。残っていなければ空。
    """
    file = _guide_file()
    if "guide" not in record or not file.exists():
        return ""
    text = file.read_bytes()
    if block := _BLOCK.search(text):
        return block[0].decode(errors="replace").strip()
    # どこまでが足した所か決められないので、似ている行を拾う。使う人が自分で書いた、relkb に触れる文は拾わない
    ours = record["guide"].splitlines()
    found = text.decode(errors="replace").splitlines()
    return "\n".join(line for line in found if difflib.get_close_matches(line, ours, n=1))


def _undo_service(text: str) -> list[_Step]:
    """サービスを外す変更を作る。使う人が書き直してあれば、外すコマンドを見せて残す。

    Args:
        text: 前の setup が書いた、サービスのファイルの中身。

    Returns:
        変更 1 つ。残すか、もう無いなら空。
    """
    file = _service_file()
    stop = [_systemctl("disable", "--now", "relkb")]
    if _mac():
        # 止めてあると、登録を外すコマンドは失敗する
        stop = [("launchctl", "bootout", _job())] if _output(*_print_job()) else []
    elif not file.exists():
        # ファイルを先に消しても、動いているサーバーは止まらない。起動の元が無いので、止めるだけで済む
        stop = [_systemctl("stop", "relkb")] if _active() else []
    after = [] if _mac() else [_systemctl("daemon-reload")]
    found = [str(file)] if file.exists() else []
    if _extended():
        found.append(str(_drop_ins()))
    if not found and not stop:
        return []
    delete = [f"$ rm {'-r ' if _extended() else ''}{' '.join(found)}"] if found else []
    shown = "\n".join([*map(_shell, stop), *delete, *map(_shell, after)])

    def remove() -> None:
        for command in stop:
            _do(*command)
        file.unlink(missing_ok=True)
        for command in after:
            _do(*command)

    if not _extended() and not (file.exists() and file.read_bytes() != text.encode()):
        return [_Step(tr("サーバーを止め、自動の起動をやめる"), shown, remove)]
    print(_kept(found[0], shown))
    return []


def _kept(what: str, how: str) -> str:
    """Setup のあとに使う人が書き直した物を、残すと知らせる文を返す。

    Args:
        what: 書き直してある物。
        how: 外すコマンドか、消す行。
    """
    return tr(t"{what} は書き直してあるので残す。要らなければ、次を自分で外す:\n{how}\n")


def _mac() -> bool:
    """このマシンが macOS なら真（ほかは systemd のある Linux とみなす）。"""
    return sys.platform == "darwin"


def _claude() -> bool:
    """Claude Code につなぐなら真。設定のフォルダを変えてある人は、ほかのクライアントと同じ扱いにする。"""
    return shutil.which("claude") is not None and not setting("CLAUDE_CONFIG_DIR")


def _url() -> str:
    """サーバーにつなぐ URL を返す。"""
    return f"http://127.0.0.1:{Home.PORT}/mcp"


def _guide_file() -> Path:
    """Claude Code が読む、利用者の指示のファイルを返す。"""
    return Path.home() / ".claude/CLAUDE.md"


def _claude_config() -> Path:
    """Claude Code が、MCP サーバーの登録を書くファイルを返す。"""
    return Path.home() / ".claude.json"


def _service_file() -> Path:
    """サービスのファイルを返す（docs/operations.md の手で書く手順と同じ場所）。"""
    unit = "Library/LaunchAgents/relkb.plist" if _mac() else ".config/systemd/user/relkb.service"
    return Path.home() / unit


def _drop_ins() -> Path:
    """`systemctl --user edit relkb` が、使う人の足した設定を置くフォルダを返す。"""
    return _service_file().with_name(f"{_service_file().name}.d")


def _extended() -> bool:
    """使う人の足した設定があれば真。空のフォルダは、systemd が何も読まないので数えない。"""
    return any(_drop_ins().glob("*.conf"))


def _systemctl(*args: str) -> tuple[str, ...]:
    """利用者の systemd に渡すコマンドを返す。

    Args:
        *args: systemctl の引数。
    """
    return ("systemctl", "--user", *args)


def _job() -> str:
    """Launchd での、relkb のサービスの名前を返す。"""
    return f"gui/{os.getuid()}/relkb"


def _print_job() -> tuple[str, ...]:
    """Launchd に relkb の状態を尋ねるコマンドを返す。登録が無ければ失敗する。"""
    return ("launchctl", "print", _job())


def _active() -> bool:
    """サービスとして起動したサーバーが、今動いていれば真。"""
    if _mac():
        # 止まっていても登録は残る。プロセスの番号は、動いているあいだだけ出る
        return re.search(r"^\s*pid = \d", _output(*_print_job()) or "", re.MULTILINE) is not None
    return _output(*_systemctl("is-active", "relkb")) is not None


def _lingers() -> bool:
    """ログアウトしても、この利用者のサービスを止めない設定なら真。"""
    ask = ("loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value")
    return not _mac() and _output(*ask) == "yes"


def _start(*, active: bool) -> _Step:
    """サービスのファイルを置いて、サーバーを起動する変更を作る。

    Args:
        active: サービスとして、もう動いているか。

    Returns:
        変更。

    Raises:
        SetupError: この relkb かこのマシンではサービスにできないか、ポートか置き場が使われているとき。
    """
    program = Path(sys.prefix).resolve() / "bin/relkb"
    if not program.is_file() or any(_UV_CACHE.fullmatch(part) for part in program.parts):
        raise SetupError(
            tr(
                "この relkb は一時の環境で動いていて、サービスにできない。",
                "uv tool install で入れてからやり直す",
            )
        )
    domain = f"gui/{os.getuid()}"
    probe = ("launchctl", "print", domain) if _mac() else _systemctl("show-environment")
    if _output(*probe) is None:
        raise SetupError(
            tr(
                t"サービスを登録できない（{' '.join(probe)} が失敗する）。",
                t"手で起動する手順: {_manual()}",
            )
        )
    home = Home.from_env()
    serving = home.serving()
    # `relkb mcp` が裏で起動したサーバーは、サービスが起動すれば譲って止まる（ADR 0044）
    yielding = serving is not None and home.in_background()
    for port in (Home.PORT, None if yielding else serving):
        if port and not active and _listening(port):
            raise SetupError(
                tr(
                    t"ポート {port} を、ほかのプログラムが使っている。手で起動した relkb serve なら、",
                    t"止めてからやり直す。別のポートで使うなら、手で設定する: {_manual()}",
                )
            )
    file = _service_file()
    commands: list[tuple[str, ...]]
    if _mac():
        text = _plist(program)
        commands = [("launchctl", "bootstrap", domain, str(file))]
        if _output(*_print_job()):
            commands.insert(0, ("launchctl", "bootout", _job()))
    else:
        text = _unit(program)
        commands = [_systemctl("daemon-reload"), _systemctl("enable", "--now", "relkb")]

    def start() -> None:
        # 途中で落ちても、控えと違うファイル（自分で書き直したとみなす）が残らない順にする
        file.unlink(missing_ok=True)
        _note(service=text, lang=language())
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        for command in commands:
            _do(*command)
        _wait()

    detail = "\n".join([f"{file}:", text.strip(), "", *map(_shell, commands)])
    return _Step(tr("サーバーを起動し、落ちたときとログインしたときも起動させる"), detail, start)


def _unit(program: Path) -> str:
    """Systemd のサービスのファイルの中身を作る（終了コードとメモリの扱いは docs/operations.md）。

    Args:
        program: 起動する relkb のパス。

    Returns:
        ファイルの中身。
    """
    # 空白を 1 語にまとめ、systemd が置き換える % を文字のまま渡す
    quoted = str(program).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return (
        f'[Unit]\nDescription=relkb\n\n[Service]\nExecStart="{quoted}" serve\n'
        f"Environment=RELKB_LANG={language()}\n"
        "Restart=on-failure\nRestartPreventExitStatus=1\nMemoryMax=768M\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _plist(program: Path) -> str:
    """Launchd のサービスのファイルの中身を作る。

    Args:
        program: 起動する relkb のパス。

    Returns:
        ファイルの中身。
    """
    return plistlib.dumps(
        {
            "Label": "relkb",
            "ProgramArguments": [str(program), "serve"],
            "EnvironmentVariables": {"RELKB_LANG": language()},
            "RunAtLoad": True,
            "KeepAlive": {"Crashed": True},
            "StandardErrorPath": str(Path.home() / "Library/Logs/relkb.log"),
        }
    ).decode()


def _listening(port: int) -> bool:
    """このマシンのポートで、何かが待ち受けていれば真。

    Args:
        port: ポート。
    """
    with socket.socket() as asked:
        asked.settimeout(1)
        return asked.connect_ex(("127.0.0.1", port)) == 0


def _wait() -> str:
    """サーバーが受け付けを始めるまで待ち、サーバーが使っている合言葉を返す。

    サーバーは、起動したときの合言葉を使い続ける。あとでファイルが消えたり変わったりすると、ファイルの中身ではつながらない。

    Returns:
        合言葉。

    Raises:
        SetupError: WAIT_SECONDS 秒待っても受け付けないか、合言葉のファイルの中身をサーバーが断ったとき。
    """
    home, deadline = Home.from_env(), time.monotonic() + WAIT_SECONDS
    # ポートだけでなく、この置き場を開いた relkb かどうかも見る
    while time.monotonic() < deadline:
        if home.serving() == Home.PORT:
            token = home.existing_token() or "none"
            sent = {"Authorization": f"Bearer {token}"}
            with contextlib.suppress(httpx2.HTTPError):
                if httpx2.post(_url(), json={}, headers=sent, trust_env=False).status_code != 401:
                    return token
                restart = _systemctl("restart", "relkb")
                if _mac():
                    restart = ("launchctl", "kickstart", "-k", _job())
                raise SetupError(
                    tr(
                        t"合言葉のファイル（{home.token_file}）が、動いているサーバーの合言葉と合わない。",
                        "ファイルを前の中身に戻すか、消してからサーバーを起動し直す。",
                        t"そのあとで、もう一度 relkb setup を実行する\n{_shell(restart)}",
                    )
                )
        time.sleep(0.2)
    log = "~/Library/Logs/relkb.log" if _mac() else "journalctl --user -u relkb -e"
    raise SetupError(
        tr(
            t"サーバーが {WAIT_SECONDS} 秒たっても受け付けない。理由はログに出る（{log}）。",
            "直してから、もう一度 relkb setup を実行する",
        )
    )


def _registered() -> dict[str, Any] | None:
    """Claude Code の設定にある、relkb という名前の MCP サーバーの登録を読む。

    `claude mcp get` は、つないで確かめるので遅く、出力の形も決まっていない。書くのは必ず `claude mcp` に任せる。

    Returns:
        どのフォルダでも使う登録（`--scope user`）。無ければ None。
    """
    entry = (_json(_claude_config()).get("mcpServers") or {}).get("relkb")
    return dict(entry) if entry else None


def _digest(entry: dict[str, Any] | None) -> str:
    """登録の中身を控えるためのハッシュを作る。合言葉が入っているので、中身のままでは控えない。

    Args:
        entry: 登録。
    """
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


def _connect(*, again: bool) -> _Step:
    """Claude Code にサーバーを登録する変更を作る。

    Args:
        again: 前の setup の登録が、今の合言葉と合わないので、外してから登録し直すか。

    Returns:
        変更。見せる文には、合言葉の代わりに、合言葉のファイルの場所を書く。
    """
    add = (*_MCP, "add", "--transport", "http", "--scope", "user", "relkb", _url(), "--header")

    def connect() -> None:
        # サービスが前から動いていたときは、まだ受け付けを始めていないことがある
        token = _wait()
        if again:
            _do(*_MCP_REMOVE)
        _do(*add, f"Authorization: Bearer {token}")
        _note(mcp=_digest(_registered()))

    detail = f'{_shell(add)} "Authorization: Bearer $(cat {Home.from_env().token_file})"'
    if again:
        detail = f"{_shell(_MCP_REMOVE)}\n{detail}"
    return _Step(tr("Claude Code につなぐ"), detail, connect)


def _add_guide() -> _Step:
    """指示のファイルの末尾に、relkb の使い方（docs/operations.md と同じ 3 項目）を足す変更を作る。

    Returns:
        変更。前からある文には触らない。
    """
    file = _guide_file()
    lines = tr(
        "- 調べ物を始める前に、前に調べたことが無いかを relkb の search で探す。"
        "詳しく知りたい主張は read_doc に主張の番号を渡して読む。\n"
        "- Web ページは relkb の fetch_doc で取得してから read_doc で読む（引用を照合できるように）。\n"
        "- 調べて分かったことは、まとめを write_doc で書き、結論を 1 つずつ remember で入れる。\n"
        "  出所には、ページの URL と、まとめの番号（doc:d<番号>）の両方を書く。\n"
    )

    def add() -> None:
        # 前からあるファイルには、必ず改行を 1 つ挟む（外すときに、足した改行だと分かるように）
        edge = "\n" if file.exists() else ""
        _note(guide=lines)
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("ab") as end:
            end.write(f"{edge}{_START}\n{lines}{_END}\n".encode())

    return _Step(tr(t"{file} の末尾に、いつ relkb を使うかの指示を足す"), lines, add)


def _remove_guide() -> None:
    """指示のファイルから、setup が足した所だけを外す。setup が作ったファイルで、ほかに何も無ければ消す。"""
    file = _guide_file()
    text = file.read_bytes()
    before, after = _BLOCK.split(text, maxsplit=1)
    if not before and not after and text.startswith(_START.encode()):
        file.unlink()
        return
    # 足した改行を外すと、使う人があとから後ろに足した行が、前の行につながることがある
    edge = b"\n" if before and after and not before.endswith(b"\n") else b""
    # 必ず短くなるので、開いたまま上書きして切り詰める（リンクと権限が残り、空き容量も要らない）
    with file.open("r+b") as kept:
        kept.write(before + edge + after)
        kept.truncate()


def _record_file() -> Path:
    """Setup が足した物の控えのファイルを返す。データの置き場を移しても外せるように、置き場の外に置く。"""
    return Path.home() / ".config/relkb-setup.json"


def _note(**added: bool | str) -> None:
    """足した物を控える。

    Args:
        **added: 足した物。service と guide は書いた文、lang はその言語、mcp は登録のハッシュ、linger は真。
    """
    file = _record_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(_json(file) | added) + "\n")


def _forget() -> bool:
    """外し終えた物を控えから消す。残した物の控えは、もう一度実行して外し方を見たり、続きから外したりするために残す。

    Returns:
        残した物があれば真。無ければ偽で、控えのファイルも消す。
    """
    file = _record_file()
    record = _json(file)
    left = {
        "service": _service_file().exists() or _extended(),
        "guide": bool(_left_guide(record)),
        "mcp": _registered() is not None,
    }
    kept = {name: record[name] for name, stays in left.items() if stays and name in record}
    if not kept:
        file.unlink(missing_ok=True)
        return False
    # 続きも、前に選んだ言語で見せる
    kept |= {name: record[name] for name in ("lang",) if name in record}
    file.write_text(json.dumps(kept) + "\n")
    return True


def _json(file: Path) -> dict[str, Any]:
    """JSON のオブジェクトをファイルから読む。

    Args:
        file: 読むファイル。

    Returns:
        中身。ファイルが無ければ空。

    Raises:
        SetupError: 中身が JSON のオブジェクトでないとき（今の設定が分からないまま進めない）。
    """
    if not file.exists():
        return {}
    try:
        return dict(json.loads(file.read_bytes()))
    except (ValueError, TypeError) as error:
        raise SetupError(tr(t"{file} を読めない（{error}）")) from None


def _shell(command: tuple[str, ...]) -> str:
    """コマンドを、人に見せる 1 行にする。

    Args:
        command: コマンドと引数。
    """
    return "$ " + " ".join(command)


def _output(*command: str) -> str | None:
    """状態を尋ねるコマンドを実行する。

    Args:
        *command: コマンドと引数。

    Returns:
        標準出力（前後の空白を落とす）。コマンドが無いか、失敗したら None。
    """
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603
    except OSError, subprocess.CalledProcessError:
        return None
    return done.stdout.strip()


def _do(*command: str) -> None:
    """設定を変えるコマンドを実行する。

    Args:
        *command: コマンドと引数。

    Raises:
        SetupError: コマンドが無いか、失敗したとき。文に合言葉を出さない。
    """
    # 接続は、CLAUDE_CONFIG_DIR を設定していない Claude Code にだけ足す。外すときも同じ設定を見る
    env = {name: value for name, value in os.environ.items() if name != "CLAUDE_CONFIG_DIR"}
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False, env=env)  # noqa: S603
        reason = (done.stderr or done.stdout).strip() if done.returncode else None
    except OSError as error:
        reason = error.strerror
    if reason is not None:
        reason = re.sub(r"[0-9a-f]{64}", "…", reason)
        raise SetupError(
            tr(
                t"{' '.join(command[:3])} が失敗した（{reason}）。ここまでに済んだものは残っている。",
                "直してから同じコマンドをもう一度実行すると、続きから進む",
            )
        )
