"""コマンド `relkb`。"""

import argparse
import errno
import filecmp
import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unicodedata import category

import relate
from pydantic_core import from_json

from relkb.adapters.home import (
    AlreadyRunningError,
    BackupError,
    BadTokenFileError,
    Home,
    StoreBehindError,
    open_knowledge_base,
    setting,
)
from relkb.adapters.inbound.handover import ServerCallError, hand_over, sandbox_guide
from relkb.adapters.outbound.doc_folder import DocFiles, place_copy
from relkb.adapters.outbound.fastembed_embedder import EmbedderError, FastEmbedder
from relkb.adapters.outbound.kb_folder import (
    KbFolder,
    SnapshotFormatError,
    read_snapshot,
    write_snapshot,
)
from relkb.adapters.outbound.relate_store import QueryError, RelateStore
from relkb.application.services.replies import headline, local_now
from relkb.application.use_cases.read import reading
from relkb.application.use_cases.transfer import (
    ImportRefusedError,
    UnknownEntityError,
    cited_docs,
    import_snapshot,
    left_out,
    select,
    without_purged,
)
from relkb.domain.entities.records import Snapshot
from relkb.domain.services.documents import doc_number
from relkb.domain.services.rules import shown
from relkb.domain.value_objects.names import is_url
from relkb.i18n import set_language, tr
from relkb.ports.outbound.store import StoreLockedError

if TYPE_CHECKING:
    from relkb.adapters.inbound.admin import AdminPort
    from relkb.adapters.inbound.public import PublicPort

# serve が、ほかの relkb にロックを持たれていて起動できなかったときの終了コード（EX_TEMPFAIL）。
# 待っても空かなかっただけで、起動し直せば通りうるので、起動できない設定の誤り（1）と分け、常駐の設定で
# 起動し直させる（`relkb call` の最中にサーバーが再起動したとき、止まったままにしない。ADR 0027）
LOCK_BUSY = 75
# 保存先を書き込み用に開くときの、理由の文を 1 行出して終わる失敗（serve と tools・call で共通）
OPEN_ERRORS = (AlreadyRunningError, BackupError, EmbedderError, StoreLockedError, StoreBehindError)
# ツールの名前と、そのツールがファイルのパスとして読む引数の欄。`relkb call` が絶対パスにする（_anchored）
_READ_PATHS = {"ingest_run": "source", "share_procedure": "path"}
# エージェントの sandbox がデータの置き場への書き込みを止めたときの errno（読み取り専用のマウントか、権限）
_BLOCKED = (errno.EROFS, errno.EACCES, errno.EPERM)


class _Version(argparse.Action):
    """`--version`。版の番号だけでは、リリースのあとにマージした変更で動いているかが分からないので、コミットも出す。"""

    def __init__(self, option_strings: Sequence[str], dest: str, help: str) -> None:
        super().__init__(option_strings, dest, nargs=0, help=help)

    def __call__(self, parser: argparse.ArgumentParser, *_: object) -> None:
        commit = _commit(Path(__file__))
        print(
            f"relkb {version('relkb')}"
            + (f" ({commit})" if commit else "")
            + f" / relate {relate.__version__}"
        )
        parser.exit()


def _commit(file: Path) -> str:
    """このファイルを追っている git のリポジトリの、今のコミットの短い名前を返す。

    よそのリポジトリの中の .venv に入れると、git の作業ツリーの中でも relkb のコミットではないので、
    file が追跡されているかを先に見る。

    Args:
        file: このモジュールのファイル。

    Returns:
        コミットの短い名前。git が無い・追跡されていないなら空。
    """
    commit = ""
    for args in (["ls-files", "--error-unmatch", file.name], ["rev-parse", "--short", "HEAD"]):
        try:
            done = subprocess.run(  # noqa: S603  引数はこのモジュールが決めた値だけ
                ["git", "-C", str(file.parent), *args],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return ""
        if done.returncode:
            return ""
        commit = done.stdout.strip()
    return commit


def main(argv: Sequence[str] | None = None) -> int:
    """コマンドを 1 つ実行する。

    Args:
        argv: 引数。None ならコマンドラインの引数。

    Returns:
        終了コード。0 が成功、1 が断ったとき。成果物（読み物と問いの結果）は標準出力に、
        断った文と知らせは標準エラーに出す（`relkb read > kb.md` に断った文が混ざらないように）。
    """
    try:
        set_language(setting("RELKB_LANG") or "ja")
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(
        prog="relkb", description=tr("エージェントと人が使う、グラフ構造のナレッジベース")
    )
    parser.add_argument(
        "--version", action=_Version, help=tr("relkb の版・コミット・relate の版を出して終わる")
    )
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help=tr("テキストを別の場所へ書き出す"))
    export.add_argument("folder", type=Path, help=tr("書き出す先のフォルダ"))
    extra = export.add_mutually_exclusive_group()
    extra.add_argument("--calls", action="store_true", help=tr("呼び出しの記録も書く"))
    extra.add_argument(
        "--about",
        action="append",
        metavar=tr("対象"),
        help=tr(
            "この対象（名前・別名・e3）についての主張だけを、出所の文書と一緒に書く（繰り返せる）"
        ),
    )
    import_ = commands.add_parser("import", help=tr("テキストから保存先を作る"))
    import_.add_argument(
        "folder", type=Path, nargs="?", help=tr("テキストのフォルダ（省くと RELKB_HOME/kb）")
    )
    merge = commands.add_parser(
        "merge", help=tr("export --about で書き出した主張を、中身のある保存先に足す")
    )
    merge.add_argument("folder", type=Path, help=tr("export --about で書き出したフォルダ"))
    commands.add_parser(
        "serve", help=tr("エージェントがつなぐサーバーを起動する（RELKB_PORT。既定 8765）")
    )
    commands.add_parser(
        "mcp",
        help=tr(
            "MCP クライアントが起動して、標準入出力でつなぐ（サーバーが動いていなければ裏で起動する）"
        ),
    )
    setup = commands.add_parser(
        "setup", help=tr("初めて使う人のために、常駐とエージェントへの接続を、確かめてから済ませる")
    )
    setup.add_argument(
        "--undo", action="store_true", help=tr("前の setup が足した設定だけを外す（記録は残す）")
    )
    read = commands.add_parser("read", help=tr("人が読む読み物 1 枚（Markdown）を標準出力に出す"))
    read.add_argument("--scope", help=tr("この範囲の主張だけを出す（省くと全部）"))
    query = commands.add_parser(
        "query",
        help=tr("Cypher を 1 本流し、結果を 1 行 1 件の JSON で出す（保存先は読み取り専用で開く）"),
    )
    query.add_argument("cypher", help=tr("流す Cypher の文"))
    commands.add_parser(
        "tools", help=tr("MCP でつながずに使うための、案内文とツールの一覧を出す（最初に読む）")
    )
    call = commands.add_parser("call", help=tr("ツールを MCP でつながずに 1 回呼び、返事を出す"))
    call.add_argument("tool", help=tr("ツールの名前（search・remember など）"))
    call.add_argument(
        "arguments",
        nargs="?",
        default="{}",
        help=tr("引数の JSON のオブジェクト。- なら標準入力から読む。省くと {}"),
    )
    skills = commands.add_parser(
        "skills", help=tr("サーバーが配るスキルをフォルダにコピーする（~/.claude/skills など）")
    )
    skills.add_argument("folder", type=Path, help=tr("コピーする先のフォルダ"))
    args = parser.parse_args(argv)
    home = Home.from_env()
    try:
        code = _run(args, home)
        sys.stdout.flush()
    except KeyboardInterrupt:
        # Ctrl-C。途中のことは保存先とロックの側で片付くので、traceback は出さない
        return 130
    except BrokenPipeError:
        # 読む側（`| head` など）が先に閉じた。残りは捨て、終わるときの書き出しでも落ちないようにする
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1
    except (OSError, relate.OperationalError) as error:
        # 置き場に書けない・空きが無いなど。置き場は使う人が決めるので、traceback ではなく直す場所を出す
        reason = str(error).split("\n")[0]
        print(
            tr(
                t"ファイルを読み書きできない（{reason}）。",
                t"データの置き場（RELKB_HOME: {home.root}）と渡したフォルダの、場所・権限・空きを確かめる",
            ),
            file=sys.stderr,
        )
        return 1
    return code


def _run(args: argparse.Namespace, home: Home) -> int:
    """解釈した引数のコマンドを実行する。

    Args:
        args: 解釈した引数。
        home: データの置き場。

    Returns:
        終了コード。
    """
    if args.command == "serve":
        return _serve(home, setting("RELKB_PORT") or str(home.PORT))
    if args.command == "mcp":
        from relkb.adapters.inbound.stdio import bridge

        return bridge(home, sys.stdin.buffer, sys.stdout.buffer)
    if args.command == "setup":
        from relkb.adapters.inbound.setup import setup

        return setup(undo=args.undo)
    if args.command == "export":
        return _export(home, args.folder, with_calls=args.calls, about=args.about)
    if args.command == "merge":
        return _merge(home, args.folder)
    if args.command == "read":
        return _read(home, args.scope)
    if args.command == "query":
        return _query(home, args.cypher)
    if args.command in ("tools", "call"):
        return _local(home, args)
    if args.command == "skills":
        return _skills(args.folder)
    return _import(home, args.folder or home.kb)


def parse_port(value: str) -> int | None:
    """環境変数 RELKB_PORT の値を、ポートの番号にする。

    Args:
        value: 環境変数の文字列。

    Returns:
        0〜65535 の整数。半角の数字だけでできていないか、範囲の外なら None。
    """
    if not (value.isascii() and value.isdigit()) or int(value) > 65535:
        return None
    return int(value)


def allowed_hosts() -> list[str]:
    """環境変数 RELKB_ALLOWED_HOSTS の値を、Host で受け付ける名前のリストにする。

    Returns:
        カンマで区切った名前（前後の空白を落とし、空のものは捨てる）。変数が無ければ空。
    """
    return _listed("RELKB_ALLOWED_HOSTS")


def _listed(name: str) -> list[str]:
    """カンマ区切りの環境変数を、値のリストにする。

    Args:
        name: 環境変数の名前。

    Returns:
        カンマで区切った値（前後の空白を落とし、空のものは捨てる）。変数が無ければ空。
    """
    values = setting(name).split(",")
    return [value.strip() for value in values if value.strip()]


def public_port() -> PublicPort | None:
    """公開口（ADR 0031）の設定を、環境変数 RELKB_PUBLIC_PORT・RELKB_PUBLIC_HOSTS・RELKB_PUBLIC_NETWORKS から読む。

    Returns:
        設定。RELKB_PUBLIC_PORT が無いか空なら None（公開口を開かない）。送信元の範囲は、
        RELKB_PUBLIC_NETWORKS が無ければ Anthropic の 2 つ。

    Raises:
        ValueError: 設定の形が違うとき（理由と直し方の文を持つ）。ポートが 0〜65535 の整数でない・公開の名前が
            無い・名前にパターンの字（`*` など）やポートが入っている・名前を RELKB_ALLOWED_HOSTS にも書いた・範囲の形が違う。
    """
    from relkb.adapters.inbound.public import DEFAULT_NETWORKS, PublicPort, parse_networks

    value = setting("RELKB_PUBLIC_PORT")
    if not value:
        return None
    port = parse_port(value)
    if port is None:
        raise ValueError(
            tr(t"RELKB_PUBLIC_PORT は 0〜65535 の整数にする（受け取った値: {shown(value)}）")
        )
    hosts = [host.lower() for host in _listed("RELKB_PUBLIC_HOSTS")]
    if not hosts:
        raise ValueError(
            tr("公開口（RELKB_PUBLIC_PORT）を開くときは、RELKB_PUBLIC_HOSTS に公開の名前を書く")
        )
    if any(mark in host for host in hosts for mark in "*?[]:/"):
        raise ValueError(
            tr(
                "RELKB_PUBLIC_HOSTS には名前だけを書く（* などのパターンの字・ポート・https:// は使えない）"
            )
        )
    if set(hosts) & {host.lower() for host in allowed_hosts()}:
        raise ValueError(
            tr("公開の名前は RELKB_ALLOWED_HOSTS に書かない（今の口に公開の名前で届かせない）")
        )
    try:
        networks = parse_networks(_listed("RELKB_PUBLIC_NETWORKS") or DEFAULT_NETWORKS)
    except ValueError:
        raise ValueError(
            tr(
                "RELKB_PUBLIC_NETWORKS は 160.79.104.0/21 の形の範囲をカンマで区切る（ホストの部分は 0 にする）"
            )
        ) from None
    return PublicPort(port, frozenset(hosts), networks)


def admin_port() -> AdminPort | None:
    """承認画面（ADR 0038）の設定を、環境変数 RELKB_ADMIN_PORT・RELKB_ADMIN_ORIGIN から読む。

    Returns:
        設定。どちらも無いか空なら None（承認画面を開かない）。

    Raises:
        ValueError: 設定の形が違うとき（理由と直し方の文を持つ）。片方だけ・ポートが 0〜65535 の整数でない・
            RELKB_PORT か RELKB_PUBLIC_PORT と同じポート・origin の形が違う（`parse_origin` を参照）。
    """
    from relkb.adapters.inbound.admin import AdminPort, parse_origin

    value = setting("RELKB_ADMIN_PORT")
    origin = setting("RELKB_ADMIN_ORIGIN")
    if not value and not origin:
        return None
    if not value or not origin:
        raise ValueError(
            tr("承認画面を開くときは、RELKB_ADMIN_PORT と RELKB_ADMIN_ORIGIN を両方設定する")
        )
    port = parse_port(value)
    if port is None:
        raise ValueError(
            tr(t"RELKB_ADMIN_PORT は 0〜65535 の整数にする（受け取った値: {shown(value)}）")
        )
    others = {
        parse_port(setting("RELKB_PORT") or str(Home.PORT)),
        parse_port(setting("RELKB_PUBLIC_PORT")),
    }
    # 0 は空いているポートを取るので、重ならない
    if port and port in others:
        raise ValueError(
            tr("RELKB_ADMIN_PORT は、RELKB_PORT・RELKB_PUBLIC_PORT と別のポートにする")
        )
    return AdminPort(port, parse_origin(origin))


def serve_clients() -> int:
    """`relkb mcp` が裏で起動するサーバーを、使うクライアントが居なくなるまで動かす（ADR 0044）。

    ポートは空いているものを使う（RELKB_PORT は見ない）。ほかの設定は `relkb serve` と同じ。

    Returns:
        終了コード（`_serve` を参照）。
    """
    # 起動した relkb mcp が、同じ環境変数の値を確かめている
    set_language(setting("RELKB_LANG") or "ja")
    return _serve(Home.from_env(), "0", for_clients=True)


def _serve(home: Home, port: str, *, for_clients: bool = False) -> int:
    """サーバーを、止められるまで動かす。

    Args:
        home: データの置き場。
        port: 待ち受けるポート（環境変数 RELKB_PORT の文字列）。0 なら空いているポート。
        for_clients: 真なら、`relkb mcp` が裏で起動したサーバーとして動かす（Server を参照）。

    Returns:
        終了コード。0 が止められて終わったとき、LOCK_BUSY がほかの relkb にロックを持たれていたとき、1 が
        そのほかの理由で起動できなかったとき（理由は標準エラーに 1 行で出す）。
    """
    number = parse_port(port)
    if number is None:
        print(
            tr(t"RELKB_PORT は 0〜65535 の整数にする（受け取った値: {shown(port)}）"),
            file=sys.stderr,
        )
        return 1
    events = setting("RELKB_EVENTS")
    if events not in ("", "0", "1"):
        print(
            tr(t"RELKB_EVENTS は 1（使う）か 0 にする（受け取った値: {shown(events)}）"),
            file=sys.stderr,
        )
        return 1
    # サーバーの部品（fastmcp）は読み込みが重いので、serve のときだけ読み込む（export と import を遅くしない）
    from relkb.adapters.inbound.server import ServeError, Server

    try:
        public = public_port()
        admin = admin_port()
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    try:
        # 公開口と承認画面の設定が無ければ、今までと同じ引数で作る（足す前と同じ起動にする）
        options: dict[str, Any] = {"public": public} if public is not None else {}
        if admin is not None:
            options["admin"] = admin
        # MCP Events は試しの機能で、RELKB_EVENTS=1 のときだけ今の口に載せる（ADR 0037）
        if events == "1":
            options["events"] = True
        if for_clients:
            options["for_clients"] = True
        Server(
            home, number, embed_model=_embed_model(), allowed_hosts=allowed_hosts(), **options
        ).run()
    except AlreadyRunningError as error:
        print(error, file=sys.stderr)
        return LOCK_BUSY
    except (*OPEN_ERRORS, BadTokenFileError, ServeError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def _embed_model() -> str | None:
    """環境変数 RELKB_EMBED_MODEL の値を、埋め込みモデルの名前にする。

    Returns:
        前後の空白を落とした名前。無いか空白だけなら None（設定が無いのと同じに扱う）。
    """
    return setting("RELKB_EMBED_MODEL") or None


def _local(home: Home, args: argparse.Namespace) -> int:
    """ツールの一覧を出すか、ツールを 1 回呼ぶ（MCP でつながない）。

    置き場が空いていれば保存先を手元で開き、同じ置き場を relkb serve が開いていれば serve に委ねる（ADR 0040）。

    Args:
        home: データの置き場。
        args: 解釈した引数（tools か call）。

    Returns:
        終了コード。0 が成功、1 が開けない・serve から返事を受け取れない・引数が JSON のオブジェクトでない・
        ツールに断られたとき（断った文は標準エラーに出す。開けない理由の文では、データの置き場のパスを
        RELKB_HOME と書く）。
    """
    arguments: dict[str, object] = {}
    if args.command == "call":
        # バイト列のまま読む（標準入力や引数の不正な UTF-8 も、JSON の誤りとして断る）
        text = sys.stdin.buffer.read() if args.arguments == "-" else os.fsencode(args.arguments)
        parsed = _arguments(text)
        if parsed is None:
            return 1
        arguments = _anchored(args.tool, parsed)
    tool = args.tool if args.command == "call" else None
    try:
        replied = hand_over(home, tool, arguments)
        if replied is None:
            # fastmcp は読み込みが重いので、手元で開くときだけ読み込む（serve に委ねる call や、export を遅くしない）
            from relkb.adapters.inbound.local import run

            replied = run(home, _embed_model(), tool, arguments)
    except (*OPEN_ERRORS, OSError, relate.OperationalError, ServerCallError) as error:
        # 置き場のパスは出さない（エージェントにファイルを直接読みに行かせない。ADR 0027）
        print(str(error).replace(str(home.root), "RELKB_HOME"), file=sys.stderr)
        if isinstance(error, OSError) and error.errno in _BLOCKED:
            print(
                tr(
                    "データの置き場（RELKB_HOME）に書き込めない。エージェントの sandbox が止めているなら、",
                    "RELKB_HOME を別の場所に変えない（記録が分かれ、ほかのセッションから探せなくなる）。",
                    t"sandbox から書けるようにする設定を、人に頼む: {sandbox_guide()}",
                ),
                file=sys.stderr,
            )
        return 1
    rejected, reply = replied
    if tool is None:
        sys.stdout.write(reply)
        return 0
    print(reply, file=sys.stderr if rejected else sys.stdout)
    return 1 if rejected else 0


def _anchored(tool: str, arguments: dict[str, object]) -> dict[str, object]:
    """ツールが読むファイルの相対パスを、コマンドを叩いたフォルダからの絶対パスにする。

    当てるのは ingest_run の source（記録のファイル）と share_procedure の path（in で読むファイル）。serve に
    委ねると、ファイルは serve の作業フォルダで読まれる（ADR 0040）。手元で開いたときも同じ値にそろえ、
    どちらで呼んでも同じファイルを読む。`~` で始まるパスは、読む側がホームに直すので（同じ利用者の serve
    なら同じホーム）そのまま渡す。

    Args:
        tool: ツールの名前。
        arguments: 読んだ引数。

    Returns:
        当てる欄が `~` で始まらない空でない文字列なら、それを絶対パスにした引数。ほかはそのまま。
    """
    key = _READ_PATHS.get(tool)
    value = arguments.get(key) if key else None
    if key is None or not isinstance(value, str) or not value.strip() or value.startswith("~"):
        return arguments
    return {**arguments, key: str(Path(value).absolute())}


def _arguments(text: bytes) -> dict[str, object] | None:
    """`relkb call` の引数を、JSON のオブジェクトとして読む。

    サーバーと同じ系統の JSON の読み手（pydantic_core）で読み、NaN と Infinity は受け付けない（JSON に無い値で、
    メモリ上の通信で null に変わり、HTTP でつないだときと違う断り方になる）。

    Args:
        text: 引数のバイト列。

    Returns:
        読んだオブジェクト。JSON でない（不正な UTF-8・深すぎる入れ子・長すぎる数を含む）か、オブジェクトで
        なければ、標準エラーにそう出して None。
    """
    try:
        value = from_json(text, allow_inf_nan=False)
    except ValueError as error:
        print(tr(t"引数は JSON のオブジェクト（{{...}}）にする（{error}）"), file=sys.stderr)
        return None
    if not isinstance(value, dict):
        print(tr("引数は JSON のオブジェクト（{...}）にする"), file=sys.stderr)
        return None
    if not _finite(value):
        print(
            tr("引数の数は有限にする（1e400 のように float に収まらない数は渡さない）"),
            file=sys.stderr,
        )
        return None
    return value


def _finite(value: object) -> bool:
    """読んだ JSON の値に、float に収まらない数（inf になったもの）が無いかを見る。

    `1e400` は JSON の数として正しいが inf に読まれ、メモリ上の通信で null に変わって「省いた」扱いで
    黙って通る（HTTP では型の誤りで断られる）。

    Args:
        value: 読んだ値。

    Returns:
        入れ子の中まで、inf も NaN も無ければ真。
    """
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite(item) for item in value.values())
    if isinstance(value, list):
        return all(_finite(item) for item in value)
    return True


def _skills(folder: Path) -> int:
    """サーバーが配るスキルを、フォルダにスキルごとのフォルダとしてコピーする。

    同じ名前のスキルが既にあれば（シンボリックリンクも）、消してから入れ直す。古い版にしか無いファイルを残さない。

    Args:
        folder: コピーする先。無ければ作る。

    Returns:
        終了コード。0 が成功、1 がコピーできなかったとき（理由を標準エラーに 1 行で出す）。
    """
    from relkb.adapters.inbound.server import SKILLS, skills_folder

    source = skills_folder()
    if SKILLS.resolve() in (folder.resolve(), folder.resolve().parent):
        # フォルダごと配布元へのリンクだと、消してから入れ直すときに配布元を消す
        print(tr(t"{folder} は配布元そのもの。別のフォルダを指定する"), file=sys.stderr)
        return 1
    names = sorted(path.name for path in source.iterdir() if path.is_dir())
    try:
        for name in names:
            target = folder / name
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            shutil.copytree(source / name, target)
    except OSError as error:
        print(tr(t"{folder} にコピーできない（{error}）"), file=sys.stderr)
        return 1
    print(tr(t"{folder} に {tr('・').join(names)} をコピーした"), file=sys.stderr)
    return 0


def _export(home: Home, folder: Path, *, with_calls: bool, about: Sequence[str] | None) -> int:
    """保存先を読み取り専用で開き、テキストを書き出す。サーバーが動いていても使える。

    Args:
        home: データの置き場。
        folder: 書き出す先。
        with_calls: 真なら呼び出しの記録も書く。
        about: 絞る対象。None なら全部を書く（文書は書かない）。

    Returns:
        終了コード。
    """
    if (reason := _unusable(folder, about=about is not None, with_calls=with_calls)) is not None:
        print(tr(t"{folder} に書き出せない（{reason}）"), file=sys.stderr)
        return 1
    # RELKB_HOME/kb は、書き込むプロセスが書き直す場所。同じファイルを 2 つのプロセスが書くのを避ける
    if folder.resolve() == home.kb.resolve():
        print(
            tr(t"{home.kb} には書き出せない（relkb が自分で書き直す場所）。別のフォルダを指定する"),
            file=sys.stderr,
        )
        return 1
    store = _open_read_only(home)
    if store is None:
        return 1
    try:
        snapshot = store.snapshot(with_calls=with_calls)
    finally:
        store.close()
    # 絞ると痕跡が落ちるので、消した文書の番号は絞る前に取る
    gone = _gone_docs(snapshot)
    if about is not None:
        try:
            snapshot = _selected(snapshot, about)
        except UnknownEntityError as error:
            print(error, file=sys.stderr)
            return 1
    try:
        write_snapshot(folder, snapshot, with_calls=with_calls)
        if about is not None:
            _export_docs(home, folder, snapshot, gone)
    except OSError as error:
        print(tr(t"{folder} に書き出せない（{error.strerror}）"), file=sys.stderr)
        return 1
    print(tr(t"{folder} に書き出した"), file=sys.stderr)
    if about is None and any(home.docs.glob("d*.md")):
        print(
            tr(
                t"文書（{home.docs}）は入れていない。丸ごと移すか控えを取るなら、サーバーを止めて ",
                t"{home.root} をコピーする",
            ),
            file=sys.stderr,
        )
    return 0


def _unusable(folder: Path, *, about: bool, with_calls: bool) -> str | None:
    """書き出しの先に使えない理由を返す。

    絞った書き出しは、空のフォルダにだけ書く（前に書いたものが残ると、選んでいない話題の文書まで人に渡してしまう）。
    呼び出しの記録を書かないときは、前に書いた calls.jsonl のあるフォルダに書かない（消した主張を指す古い記録が
    残り、取り込めない組になる。ファイルは消さない）。

    Args:
        folder: 書き出す先。
        about: 対象で絞って書き出すなら真。
        with_calls: 呼び出しの記録も書くなら真。

    Returns:
        理由。使えるなら None。
    """
    if not folder.exists():
        return None
    if not folder.is_dir():
        return tr("フォルダでない")
    if about and any(folder.iterdir()):
        return tr("空でない。空のフォルダを指定する")
    if not with_calls and (folder / "calls.jsonl").exists():
        return tr(
            "前に --calls で書いた calls.jsonl が残っていて、今の主張と合わない。空のフォルダを指定する"
        )
    return None


def _gone_docs(snapshot: Snapshot) -> frozenset[int]:
    """消した文書の番号を返す（ADR 0038。ファイルが残っていても読まない）。

    Args:
        snapshot: 保存先の中身（痕跡を含む）。

    Returns:
        痕跡のある文書の番号。
    """
    return frozenset(t.id for t in snapshot.tombstones if t.kind == "doc")


def _selected(snapshot: Snapshot, about: Sequence[str]) -> Snapshot:
    """対象で絞り、選ばなかった主張を指す根拠が外れた数を標準エラーに出す。

    Args:
        snapshot: 保存先の中身の全部。
        about: 対象の名前・別名・id。

    Returns:
        絞った中身。

    Raises:
        UnknownEntityError: 一致する対象の無い名前があるとき。
    """
    chosen = select(snapshot, about)
    ids = {claim.id for claim in chosen.claims}
    left = sum(b.claim not in ids for c in snapshot.claims if c.id in ids for b in c.based_on)
    if left:
        print(tr(t"選ばなかった主張を指す根拠 {left} 件は外した"), file=sys.stderr)
    out = left_out(snapshot, about)
    if out:
        names = {entity.id: entity.name for entity in snapshot.entities}
        print(
            tr(
                "根拠が書き出しに入らない推論は外した（足す先で、根拠の無い推論として断られるため）:"
            ),
            file=sys.stderr,
        )
        for claim, bases in out:
            where = tr("、").join(
                tr(t"c{b.id}（対象: {tr('・').join(names[i] for i in b.about) or tr('なし')}）")
                for b in bases
            )
            print(_plain(tr(t"  {headline(claim)}\n    根拠: {where}")), file=sys.stderr)
        print(tr("根拠の対象も --about に足すと、一緒に書き出せる"), file=sys.stderr)
    return chosen


def _export_docs(home: Home, folder: Path, snapshot: Snapshot, gone: frozenset[int]) -> None:
    """主張が指す文書（まとめと原文）を写し、渡す前に人が見るものを標準エラーに出す。

    Args:
        home: データの置き場。
        folder: 書き出す先。
        snapshot: 絞った中身。
        gone: 消した文書の番号（ファイルが残っていても写さない）。
    """
    docs = DocFiles(home.docs, gone)
    numbers = cited_docs(snapshot, docs)
    (folder / "docs").mkdir()
    for number in numbers:
        shutil.copyfile(home.docs / f"d{number}.md", folder / "docs" / f"d{number}.md")
    opened = sum(claim.closed_at is None for claim in snapshot.claims)
    print(
        tr(
            t"主張 {opened} 件（ほかに閉じたもの {len(snapshot.claims) - opened} 件）・文書 {len(numbers)} 本"
        ),
        file=sys.stderr,
    )
    metas = [meta for number in numbers if (meta := docs.meta(number)) is not None]
    # 取得元が公開の URL で、サーバーが自分で取ったもの以外は、人の手元の資料かもしれない
    given = [
        tr(t"{m.title}（{m.origin or tr('まとめ')}）") for m in metas if m.via in ("", "given")
    ]
    locators = [source.locator for source in snapshot.sources]
    private = [x for x in locators if not is_url(x) and doc_number(x) is None]
    for label, values in ((tr("まとめと渡された資料"), given), (tr("URL でない出所"), private)):
        if values:
            print(tr(t"渡す前に見る（{label}）:"), file=sys.stderr)
            print(_plain("\n".join(f"  {shown(value)}" for value in values)), file=sys.stderr)


def _merge(home: Home, folder: Path) -> int:
    """対象で絞って書き出した主張を、中身のある保存先に足す。サーバーは止めておく。

    Args:
        home: データの置き場。
        folder: 書き出したフォルダ。

    Returns:
        終了コード。0 が全部足せた（もともとあったものを含む）、1 が開けない・人が決めるものが残ったとき。
    """
    try:
        snapshot = read_snapshot(folder)
        # 保存先に書けない文字（対の無いサロゲート）があれば、書き始める前に断る
        json.dumps(asdict(snapshot), ensure_ascii=False).encode()
        model = _embed_model()
        with home.lock():
            embedder = FastEmbedder(model, home.root / "models") if model else None
            kb = open_knowledge_base(home, local_now, embedder)
            try:
                result = kb.merge(snapshot, DocFiles(folder / "docs"))
            finally:
                kb.close()
    except ImportRefusedError as error:
        print(tr("足すのをやめた。決まりに外れている:"), file=sys.stderr)
        print("\n".join(f"  {problem}" for problem in error.problems), file=sys.stderr)
        return 1
    except SnapshotFormatError as error:
        print(tr(t"足すのをやめた: {error}"), file=sys.stderr)
        return 1
    except (*OPEN_ERRORS, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    except (ValueError, RecursionError) as error:
        # 途中で切れた・文字コードの違う書き出し。足せた分は入っているが、もう一度流せば続きから足される
        print(tr(t"足すのをやめた: 書き出しを読めない（{error}）"), file=sys.stderr)
        return 1
    print(
        tr(
            t"足した {result.added} 件・もともとあった {result.same} 件・",
            t"元と違う {len(result.changed)} 件・足せなかった {len(result.refused)} 件",
        ),
        file=sys.stderr,
    )
    for label, texts in (
        (tr("新しく作った対象"), result.entities),
        (tr("引用か根拠を外した"), result.dropped),
        (tr("元と違う（足す先は変えていない）"), result.changed),
        (tr("足せなかった"), result.refused),
    ):
        if texts:
            print(f"\n{label}:", file=sys.stderr)
            print(_plain("\n".join(texts)), file=sys.stderr)
    for warning in result.warnings:
        print(f"\n{warning}", file=sys.stderr)
    return 1 if result.refused else 0


def _plain(text: str) -> str:
    """端末の表示を変える制御文字（ESC など）を落とす。主張と文書には、Web から引いた文が入る。

    Args:
        text: 端末に出す文。

    Returns:
        改行とタブのほかの制御文字を除いた文。
    """
    return "".join(c for c in text if c in "\n\t" or category(c) != "Cc")


def _read(home: Home, scope: str | None) -> int:
    """保存先を読み取り専用で開き、読み物を標準出力に出す。サーバーが動いていても使える。

    Args:
        home: データの置き場。
        scope: 範囲。None なら全部。

    Returns:
        終了コード。保存先が無ければ 1。
    """
    store = _open_read_only(home)
    if store is None:
        return 1
    try:
        snapshot = store.snapshot(with_calls=False)
    finally:
        store.close()
    # 記録した日時は機械のタイムゾーン（夏時間を含む）で日付にする（ADR 0036）
    docs = DocFiles(home.docs, _gone_docs(snapshot))
    sys.stdout.write(_plain(reading(snapshot, scope, local_now().date(), docs, None)))
    return 0


def _query(home: Home, cypher: str) -> int:
    """保存先を読み取り専用で開き、Cypher を 1 本流して、結果を 1 行 1 件の JSON で標準出力に出す。

    保存先は読み取り専用で開くので変わらない。ノード・関係・経路は relate の to_dict の形
    （id・labels・properties など）、日付などの JSON に無い値は文字列にする。それ以外は加工しない。

    Args:
        home: データの置き場。
        cypher: 流す Cypher の文。

    Returns:
        終了コード。保存先が無い・開けない・文の誤り・書き込もうとした文なら 1（relate のエラーの文を
        標準エラーに出す）。
    """
    store = _open_read_only(home)
    if store is None:
        return 1
    try:
        rows = store.query(cypher)
    except QueryError as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        store.close()
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, default=str))
    return 0


def _open_read_only(home: Home) -> RelateStore | None:
    """保存先を読み取り専用で開く。書き込むプロセス（サーバー）が動いている横でも開ける。

    Args:
        home: データの置き場。

    Returns:
        開いた保存先。無いか、開けない（壊れている・relate の保存先でない）ときは、標準エラーに 1 行で
        そう出して None。
    """
    if not home.has_store:
        print(tr(t"保存先（{home.store}）が無い"), file=sys.stderr)
        return None
    try:
        return RelateStore(home.store, read_only=True)
    except relate.OperationalError as error:
        reason = str(error).split("\n")[0]
        print(tr(t"保存先（{home.store}）を開けない（{reason}）"), file=sys.stderr)
        return None


def _import(home: Home, folder: Path) -> int:
    """テキストから保存先を作る。決まりに外れていたら、保存先を残さない。

    最初にデータの置き場のロックを取る。取り込みの最中に起動したサーバーが、作りかけの保存先を
    「書き出しより古い」と見て、退避を案内しないようにする。

    Args:
        home: データの置き場。
        folder: テキストのフォルダ。

    Returns:
        終了コード。
    """
    try:
        with home.lock():
            return _import_locked(home, folder)
    except AlreadyRunningError as error:
        print(error, file=sys.stderr)
        return 1


def _import_locked(home: Home, folder: Path) -> int:
    """ロックを持った状態で、テキストから保存先を作る。

    Args:
        home: データの置き場。
        folder: テキストのフォルダ。

    Returns:
        終了コード。
    """
    if home.has_store:
        print(
            tr(t"保存先（{home.store}）が既にある。作り直すなら、先に別の場所へ退避する"),
            file=sys.stderr,
        )
        return 1
    try:
        snapshot, dropped = without_purged(read_snapshot(folder))
    except SnapshotFormatError as error:
        print(tr(t"取り込みをやめた: {error}"), file=sys.stderr)
        return 1
    except (ValueError, RecursionError) as error:
        # 文字コードの違う・途中で切れた書き出し
        print(tr(t"取り込みをやめた: 書き出しを読めない（{error}）"), file=sys.stderr)
        return 1
    if dropped:
        print(
            tr(
                t"痕跡のある主張 {tr('・').join(f'c{i}' for i in dropped)} は、消したものとして入れない",
                "（書き出しの途中で落ちた残り）",
            ),
            file=sys.stderr,
        )
    # 何回かに分けて確定するので、一時の名前で作り、入れ終わってから本来の名前にする（途中で落ちても、
    # 半端な保存先が本来の名前で残らない）。保存先が別の場所へのリンクなら、その先の隣に作る
    target = home.store.resolve()
    building = target.with_name(f"{target.name}.import.tmp")
    try:
        if building.exists():
            # 前回、入れる途中で落ちた残り
            shutil.rmtree(building)
        import_snapshot(snapshot, lambda: RelateStore(building), local_now().date()).close()
        # 保存先ができていると取り込みは断るので、文書を先に写す（途中で落ちても、もう一度流せば残りも写る）
        _import_docs(home, folder, snapshot)
        building.rename(target)
    except ImportRefusedError as error:
        print(tr("取り込みをやめた。決まりに外れている:"), file=sys.stderr)
        print("\n".join(f"  {problem}" for problem in error.problems), file=sys.stderr)
        return 1
    except BaseException:
        # 入れている途中で失敗したら、中途半端な保存先を残さない
        shutil.rmtree(building, ignore_errors=True)
        raise
    print(tr(t"{folder} から {home.store} を作った"), file=sys.stderr)
    return 0


def _import_docs(home: Home, folder: Path, snapshot: Snapshot) -> None:
    """書き出しに入っている文書を、主張から引かれていないものも含めて全部写す。写さないものは番号と理由を知らせる。

    自分の `kb/` から作り直すときは写さず、置き場に無いまとめを知らせるだけにする（人が置き場から消したまとめを、
    写しから戻してしまう）。

    Args:
        home: データの置き場。
        folder: テキストのフォルダ。
        snapshot: 取り込んだ中身。

    Raises:
        OSError: 写せないとき。
    """
    own = folder.resolve() == home.kb.resolve()
    gone = _gone_docs(snapshot)
    copied = 0
    left: dict[str, list[str]] = {}
    for number in KbFolder(folder).doc_numbers():
        source, target = folder / "docs" / f"d{number}.md", home.docs / f"d{number}.md"
        if number in gone:
            why = tr("消した文書なので、戻さない")
        elif own:
            if target.exists():
                continue
            why = tr(
                "置き場に無い。人が消したものかもしれないので、自分の書き出しからは戻さない",
                t"（戻すなら {source.parent} から {home.docs} に写す）",
            )
        # DocFiles は読んだ本文を溜めるので、番号ごとに作る（文書が全部入ったフォルダは数百 MB になる）
        elif not (source.is_file() and DocFiles(source.parent).meta(number)):
            why = tr("relkb の文書として読めない")
        elif not target.exists():
            home.docs.mkdir(mode=0o700, parents=True, exist_ok=True)
            place_copy(source, target)
            copied += 1
            continue
        elif filecmp.cmp(source, target, shallow=False):
            continue
        else:
            why = tr("置き場に、中身の違う同じ番号の文書がある（置き場のほうを残した）")
        left.setdefault(why, []).append(f"d{number}")
    if copied:
        print(tr(t"文書 {copied} 本を {home.docs} に写した"), file=sys.stderr)
    for why, numbers in left.items():
        print(tr(t"写さなかった文書 {tr('・').join(numbers)}: {why}"), file=sys.stderr)
