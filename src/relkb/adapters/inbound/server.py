"""エージェントがつなぐサーバー（MCP を HTTP で出す。ADR 0010）。

待ち受けは 127.0.0.1 だけで、合言葉の無い接続・Host と Origin の違う要求は断る。保存先を開いたスレッドで
受け付けのループを回し、ツールはそのスレッドで 1 件ずつ順に処理する（relate の接続は、開いたスレッドでしか使えない）。
"""

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import hmac
import importlib.metadata
import shlex
import signal
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence, Set
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, TypedDict, cast
from urllib.parse import unquote

import uvicorn
from fastmcp import Context, FastMCP
from fastmcp.exceptions import NotFoundError, ValidationError
from fastmcp.resources import ResourceResult
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.skills.provider import SkillsDirectoryProvider
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from mcp.types import ToolAnnotations
from pydantic import ConfigDict, Field, with_config
from pydantic import ValidationError as PydanticValidationError
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base, taken
from relkb.adapters.inbound.events import add_events
from relkb.adapters.inbound.handover import INSTRUCTIONS, MAX_BODY
from relkb.adapters.outbound.fastembed_embedder import FastEmbedder
from relkb.application.services.checks import record_bad_input, record_read
from relkb.application.services.replies import Caller, Clock, Reply, flat, local_now
from relkb.application.use_cases.decide_procedure import DecideRequest
from relkb.application.use_cases.ingest import IngestRequest
from relkb.application.use_cases.notices import Notices
from relkb.application.use_cases.read_ops import ReadOpsRequest
from relkb.application.use_cases.remember import RememberRequest
from relkb.application.use_cases.share import ShareRequest
from relkb.domain.services.rules import Problem, Rejected, shown
from relkb.i18n import language, tr
from relkb.ports.outbound.page_fetcher import PageFetcher

if TYPE_CHECKING:
    from relkb.adapters.inbound.admin import AdminPort
    from relkb.adapters.inbound.public import PublicPort

HOST = "127.0.0.1"
# 承認画面だけは、IPv6 のループバックでも同じポートで待ち受ける（Server.run）
HOST_V6 = "::1"
# MCP でつないだ相手にだけ、案内文のあとに足す。コマンドで使う相手には、handover.py の USAGE が読み方を示す
OPEN_SKILLS = """\
- skill:// で始まる場所は、このサーバーが MCP のリソースとして配る手引き。MCP のリソースを読むツール（Claude Code なら ReadMcpResourceTool）に、\
サーバーの名前と場所を渡して読む。スキルを呼ぶツールで「無い」と返っても、こちらで読める。"""
# サーバーが配る手順書（スキル）のフォルダ。中は言語ごと（en・ja）に分かれる。開発に使う .agents/skills とは別で、パッケージに入って配られる
SKILLS = Path(__file__).parent / "skills"
# 合言葉が違う要求を断る前に読み捨てる本体の上限と、待つ秒数。ふつうの大きさの要求には 401 がそのまま届き、
# 合言葉の無い相手が本体をゆっくり送っても、読む手間はここまでで止まる
DRAIN_BYTES = 8192
DRAIN_SECONDS = 1
# 本体が上限を超えた要求を断る前に読み捨てる本体の上限。送りかけの残り（chunked のひと切れほど）を読み切ってから閉じ、
# 相手に 413 を届ける（残りを読まずに閉じると、OS が接続をリセットし、相手には「接続が切られた」と見える）
TOO_LONG_DRAIN_BYTES = 64 * 1024
# 止めるときに、終わっていない接続を待つ秒数。過ぎたら切って保存先を閉じる（送りかけの接続で止まらなくならない）
SHUTDOWN_SECONDS = 3
# `relkb mcp` が裏で起動したサーバーが、使うクライアントが居るかを見る間隔（秒）
WATCH_SECONDS = 1
# 公開口（ADR 0031）の MCP のサーバーの名前と、そこからの呼び出しの記録で、相手の名前の頭に付ける印
PUBLIC_NAME = "relkb-public"
PUBLIC_PREFIX = "public:"
# 同時に Web のページを取りに行く数。ふさがっていれば並んで待つ（1 回の取得は 30 秒まで）。仮の値で、使って決める
MAX_FETCHES = 4


_SOURCE = (
    "出所。{locator, quote, at}。locator は URL・doc:d<番号>（まとめか、URL の無い資料の原文。"
    "URL から取った原文はその URL を書く）・ファイルのパス・person:<名前> など（URL は先に fetch_doc で原文を置く）、"
    "quote はそこからの原文のままの引用（どちらも必須）、at は読んだ日（YYYY-MM-DD。省くと今日）"
)

# 必須の入力が無い（null も含む）ときに使う理由の名前。ほかの必須の入力（text・kind・id）は bad_value
_MISSING = {
    "sources": "no_source",
    "source": "no_source",
    "reason": "no_reason",
    "query": "empty_query",
}
# 省けない入力。null を渡したら、渡さなかったのと同じに扱う（省ける入力の null は、省くか値を渡すよう求める）
_REQUIRED = {*_MISSING, "text", "kind", "id", "title", "body", "doc", "new", "url"}
_TYPES = {
    "string_type": "文字列",
    "int_type": "整数",
    "bool_type": "真偽値（true か false）",
    "list_type": "リスト",
    "dict_type": "オブジェクト",
}
# about の要素は「文字列か新しい対象か別名」のどれか。pydantic は、どの候補でも合わなかったことを、
# 位置に候補の名前（str・NewEntity・Alias）を入れて候補ごとに返すので、要素 1 つにつき 1 件にまとめる
_ABOUT_CHOICES = {"str", "NewEntity", "Alias"}

_FORBID = with_config(ConfigDict(extra="forbid"))


@_FORBID
class StepEntry(TypedDict, total=False):
    """手順のステップ 1 件。name（何をする段階か）と、skill（既存のスキル）か body（やること）のどちらか一方。"""

    name: str
    skill: str
    body: str
    result: str
    ops: list[str]


@_FORBID
class VocabEntry(TypedDict, total=False):
    """足す語彙 1 件。name と kind は必須。raw と note は省ける。"""

    name: str
    kind: str
    raw: str
    note: str


@_FORBID
class Source(TypedDict, total=False):
    """出所 1 件。locator（場所）と quote（原文のままの引用）は必須。at（読んだ日）は省ける。"""

    locator: str
    quote: str
    at: str


@_FORBID
class NewEntity(TypedDict, total=False):
    """新しく作る対象。name（名前）と definition（定義。120 字まで。半角は 0.5 字と数える）を渡す。"""

    name: str
    definition: str


@_FORBID
class Alias(TypedDict, total=False):
    """既にある対象に足す別名。name（別名）と alias_of（足す先の対象の id。例: e3）を渡す。"""

    name: str
    alias_of: str


@_FORBID
class OpCheck(TypedDict, total=False):
    """突き合わせる操作 1 つ。name（操作の名前）と env（環境の名前）を渡す。"""

    name: str
    env: str


@_FORBID
class Basis(TypedDict, total=False):
    """根拠にした主張 1 件。claim（主張の id）と effect（何に効いたか）を渡す。"""

    claim: str
    effect: str


def _guard(app: Any, token: str) -> Any:
    """合言葉を照合し、本体の大きさを確かめてから app に渡す ASGI のアプリを作る。

    合言葉は本体を読む前に照合する（合言葉の無い相手に、本体を読ませる手間を使わせない）。
    照合はここだけで行い、HTTP の入口はどれもここを通る。

    Args:
        app: 包む ASGI のアプリ。
        token: 接続に使う合言葉。

    Returns:
        合言葉が違えば 401、本体が上限（MAX_BODY）を超えれば 413 で断る ASGI のアプリ。
    """
    expected = token.encode()

    # クラスではなく関数の中の関数で書く。uvicorn は、渡されたアプリを引数なしで呼んでみて、
    # 呼べたら工場と見なす（引数なしで呼べるように包まれたメソッドだと、そう誤る）
    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await app(scope, receive, send)
            return
        if scope["type"] != "http":
            await _close(scope, receive, send)
            return
        if not authorized(scope, expected):
            await _drain(receive, DRAIN_BYTES)
            await _refuse(
                send, 401, tr("unauthorized: 合言葉（Authorization: Bearer）が無いか、違う")
            )
            return
        read = await _read_body(receive, MAX_BODY)
        if read is None:
            return
        body, more = read
        if len(body) > MAX_BODY:
            await _refuse_too_long(receive, send, more)
            return
        await _quietly_cut(app, scope, _replaying(body, receive), send)

    return guarded


async def _read_body(receive: Any, limit: int) -> tuple[bytes, bool] | None:
    """要求の本体を、届き終わるか、limit バイトを超えるまで読む。

    Args:
        receive: ASGI の receive。
        limit: 本体の上限のバイト数。

    Returns:
        読んだ本体と、続きがまだ届くか。本体が limit を超えたら、そこで読むのをやめて返す（呼んだ側が
        長さを見て断る）。読み終わる前に相手が切ったら None。
    """
    chunks: list[bytes] = []
    size, more = 0, True
    while more and size <= limit:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunks.append(message.get("body", b""))
        size += len(chunks[-1])
        more = message.get("more_body", False)
    return b"".join(chunks), more


def _replaying(body: bytes, receive: Any) -> Callable[[], Awaitable[Any]]:
    """読み終えた本体を、アプリにもう一度 1 回で渡す receive を作る。

    Args:
        body: 読み終えた本体。
        receive: ASGI の receive。2 回目からは、こちらの知らせ（切断など）を渡す。

    Returns:
        ASGI の receive。
    """
    replayed = False

    async def replay() -> Any:
        nonlocal replayed
        if replayed:
            return await receive()
        replayed = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


def authorized(scope: Any, expected: bytes) -> bool:
    """要求の `Authorization: Bearer` が expected と同じかを返す。

    方式名（Bearer）は大文字小文字を区別しない（RFC 7235）。値は、時間の差が出ない比べ方で丸ごと比べる。

    Args:
        scope: ASGI の scope（http）。
        expected: 合言葉か公開トークン（バイト列）。

    Returns:
        同じなら真。ヘッダーが無い・方式が違う・値が違うなら偽。
    """
    scheme, _, given = dict(scope["headers"]).get(b"authorization", b"").partition(b" ")
    return scheme.lower() == b"bearer" and hmac.compare_digest(given, expected)


async def _quietly_cut(app: Any, scope: Any, receive: Any, send: Any) -> None:
    """要求を app に渡す。打ち切られたら、長い traceback を出させずに戻る。

    uvicorn が要求を打ち切るのは、止めるときに待つ秒数を過ぎたときだけ。打ち切った数は uvicorn が、
    取得の途中だった数は Server が、それぞれ 1 行で出す。

    Args:
        app: 包む ASGI のアプリ。
        scope: ASGI の scope。
        receive: ASGI の receive。
        send: ASGI の send。
    """
    with contextlib.suppress(asyncio.CancelledError):
        await app(scope, receive, send)


async def _drain(receive: Any, limit: int = DRAIN_BYTES) -> None:
    """断る前に、届いている本体を少しだけ（limit バイトか DRAIN_SECONDS 秒まで）読み捨てる。

    読まずに接続を閉じると、相手が送った本体が残ったまま切ることになり、相手には 401・413 ではなく
    「接続が切られた」と見えることがある。全部は読まない（相手に、読む手間を長く使わせない）。

    Args:
        receive: ASGI の receive。
        limit: 読み捨てる本体の上限のバイト数。
    """
    size = 0
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(DRAIN_SECONDS):
            while size <= limit:
                message = await receive()
                if message["type"] != "http.request" or not message.get("more_body", False):
                    return
                size += len(message.get("body", b""))


async def _refuse_too_long(receive: Any, send: Any, more: bool, limit: int = MAX_BODY) -> None:
    """本体が上限を超えた要求を、送りかけの残りを読み捨ててから 413 で断る。

    Args:
        receive: ASGI の receive。
        send: ASGI の send。
        more: 本体の続きがまだ届くか（届き終わっていれば読み捨てない。待つと、相手が切るまで止まる）。
        limit: 本体の上限のバイト数（断る文に書く）。
    """
    if more:
        await _drain(receive, TOO_LONG_DRAIN_BYTES)
    await _refuse(
        send,
        413,
        tr(t"rejected: too_long\ntoo_long: 要求の本体は {limit} バイトまで。値を分けて渡す"),
    )


async def _close(scope: Any, receive: Any, send: Any) -> None:
    """HTTP 以外の種類の要求を、中に入れずに閉じる。

    Args:
        scope: ASGI の scope。
        receive: ASGI の receive。
        send: ASGI の send。
    """
    if scope["type"] == "websocket":
        # WebSocket は使わない。受け入れずに閉じる（uvicorn が 403 で返す）
        await receive()
        await send({"type": "websocket.close"})


async def _refuse(
    send: Any, status: int, text: str, extra: Sequence[tuple[bytes, bytes]] = ()
) -> None:
    """要求を、アプリに渡さずに断る。JSON-RPC を読む前なので、MCP のエラーの形にはできない。

    Args:
        send: ASGI の send。
        status: HTTP の状態の番号。
        text: 返す本文。
        extra: 足すヘッダー（429 の Retry-After など）。
    """
    # 接続を閉じる。開いたままだと、相手が送り続ける本体を、HTTP の層が読んで解き続ける
    headers = [(b"content-type", b"text/plain; charset=utf-8"), (b"connection", b"close"), *extra]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": (text + "\n").encode()})


def client_name(ctx: Context | None) -> str:
    """つないできたエージェントの名前を取る。

    Args:
        ctx: ツールの呼び出しの文脈。

    Returns:
        名前（Claude Code なら claude-code）。改行は空白にし、前後の空白を落とす。取れないか空なら `unknown`。
        公開口（ADR 0031）から呼ばれたときは、頭に `public:` を付ける（名前は相手が名乗るので、名前だけでは
        今の口からの呼び出しと分けられない）。120 字に切るのは記録に書くところ。
    """
    try:
        params = ctx.session.client_params if ctx is not None else None
    except RuntimeError:
        return "unknown"
    name = (flat(params.client_info.name).strip() if params is not None else "") or "unknown"
    return PUBLIC_PREFIX + name if ctx is not None and _is_public(ctx) else name


def _is_public(ctx: Context) -> bool:
    """呼び出しが公開口の MCP のサーバーに来たかを返す。

    Args:
        ctx: ツールの呼び出しの文脈。

    Returns:
        公開口のサーバー（名前が PUBLIC_NAME）なら真。サーバーがもう無ければ偽。
    """
    try:
        return ctx.fastmcp.name == PUBLIC_NAME
    except RuntimeError:
        return False


def input_problems(errors: Sequence[Mapping[str, Any]]) -> list[Problem]:
    """枠組みが入力の検査で見つけた不備を、理由の名前と直し方に直す。

    Args:
        errors: pydantic の `ValidationError.errors()`。

    Returns:
        不備（同じものは 1 つにまとめる）。必須の入力が無いか null なら、sources・source は no_source、
        reason は no_reason、query は empty_query、ほかは bad_value。型の違う入力と知らない名前の入力も bad_value。
    """
    return list(dict.fromkeys(_problem(error) for error in errors))


def _problem(error: Mapping[str, Any]) -> Problem:
    """不備 1 つを、理由の名前と直し方にする。

    Args:
        error: pydantic のエラー 1 件。

    Returns:
        理由の名前と直し方。受け取った名前は、改行を空白にして 100 字に切る。
    """
    loc = tuple(error["loc"])
    if loc[0] == "about" and len(loc) > 2 and loc[2] in _ABOUT_CHOICES:
        return Problem(
            "bad_value",
            tr(t"about.{loc[1]} の形が違う（文字列か {{name, definition}} か {{name, alias_of}}）"),
        )
    field = shown(flat(".".join(str(part) for part in loc)))
    kind = error["type"]
    null = len(loc) == 1 and error.get("input", 0) is None
    # 省けない入力に null を渡したのは、渡さなかったのと同じに扱う
    if kind == "missing_argument" or (null and field in _REQUIRED):
        return Problem(_MISSING.get(field, "bad_value"), tr(t"{field} を渡す（省けない）"))
    if null:
        return Problem("bad_value", tr(t"{field} に null は渡さない。省くか、値を渡す"))
    if kind in ("unexpected_keyword_argument", "extra_forbidden"):
        return Problem("bad_value", tr(t"{field} という入力は無い。名前を確かめる"))
    # 緩い変換（"30" を 30 に、1 を true に）はしない
    allowed = tr(_TYPES.get(kind, "ツールの入力の説明にある形"))
    return Problem("bad_value", tr(t"{field} の形が違う（{allowed}）"))


class _RejectBadInput(Middleware):
    """枠組みの入力の検査で落ちた呼び出しを、決まった理由の名前で断り、記録する。"""

    def __init__(self, kb: KnowledgeBase, clock: Clock) -> None:
        self._kb = kb
        self._clock = clock

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, ToolResult]
    ) -> ToolResult:
        """ツールを呼ぶ。入力の形が違えば、ツールの本体を呼ばずに断る。

        Args:
            context: 呼び出しの文脈。
            call_next: 次の処理（ツールの本体）。

        Returns:
            ツールの返事。入力の形が違えば、拒否の返事（isError）。
        """
        try:
            return await call_next(context)
        except ValidationError as error:
            # 入力の検査で落ちたときは、pydantic のエラーが元にある。それ以外の失敗は、そのまま上へ返す
            cause = error.__cause__
            if not isinstance(cause, PydanticValidationError):
                raise
            errors: list[Mapping[str, Any]] = list(cause.errors())
        name, arguments = context.message.name, context.message.arguments or {}
        if (
            name == "search"
            and arguments.get("query") is None
            and not any(arguments.get(k) for k in ("needs_review", "since", "until"))
        ):
            # query は一覧（needs_review・since・until）のときだけ省けるので、型の検査では足りないと分からない。ほかの不備と一度に伝える
            errors.insert(0, {"type": "missing_argument", "loc": ("query",)})
        rejected = Rejected(input_problems(errors))
        reply = record_bad_input(
            self._kb.store,
            Caller(client_name(context.fastmcp_context)),
            name,
            arguments,
            rejected,
            self._clock(),
        )
        return _result(reply)


class _RecordReads(Middleware):
    """スキル（MCP の resources）の読み出しを、ツールの呼び出しと同じ記録に残す（ADR 0028）。"""

    def __init__(self, kb: KnowledgeBase, clock: Clock) -> None:
        self._kb = kb
        self._clock = clock

    async def on_read_resource(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, ResourceResult]
    ) -> ResourceResult:
        """リソースを読み、読んだ場所と中身の版を記録する。

        読めた目録（`skill://<名前>/_manifest`。ファイルの一覧）は、スキルの中身を読んだのではないので
        残さない。目録かどうかは、`%` の書き換えを戻してから見る。

        Args:
            context: 読み出しの文脈。
            call_next: 次の処理（リソースを読む本体）。

        Returns:
            読んだ中身。

        Raises:
            NotFoundError: その場所に配っているものが無い。記録してから、そのまま上へ返す。
        """
        uri = str(context.message.uri)
        caller = Caller(client_name(context.fastmcp_context))
        try:
            result = await call_next(context)
        except NotFoundError:
            record_read(self._kb.store, caller, uri, "not_found", self._clock())
            raise
        if not unquote(uri).endswith("/_manifest"):
            record_read(self._kb.store, caller, f"{uri}@{version(result)}", "ok", self._clock())
        return result


def version(result: ResourceResult) -> str:
    """読んだ中身の版を、中身の sha256 の先頭 12 桁で表す。

    Skills の拡張の目録がファイルごとに持つ sha256 と同じ計算なので、git に残る過去の版の
    ファイルにも同じ値を当てられる。

    Args:
        result: 読んだ中身。

    Returns:
        `sha256:` と、16 進の先頭 12 桁。
    """
    digest = hashlib.sha256()
    for item in result.contents:
        digest.update(item.content.encode() if isinstance(item.content, str) else item.content)
    return f"sha256:{digest.hexdigest()[:12]}"


def _result(reply: Reply) -> ToolResult:
    """ユースケースの返事を、そのままツールの返事にする。

    Args:
        reply: ユースケースの返事。

    Returns:
        文だけの返事（structuredContent は付けない）。拒否なら isError。
    """
    return ToolResult(content=reply.text, is_error=not reply.ok)


class Fetches:
    """Web のページを取りに行くスレッドの入れ物（同時 MAX_FETCHES 本。ふさがっていれば並んで待つ）。"""

    def __init__(self) -> None:
        """入れ物を作る。"""
        self._pool = ThreadPoolExecutor(MAX_FETCHES, thread_name_prefix="relkb-fetch")
        self._cut = 0

    async def run[T, R](self, function: Callable[[T], R], argument: T) -> R:
        """関数を入れ物のスレッドで呼び、終わるのを待つ（その間、受け付けのループはほかの呼び出しを進める）。

        Args:
            function: 呼ぶ関数。保存先に触らないもの。
            argument: 渡す値。

        Returns:
            関数の返り値。

        Raises:
            CancelledError: 待っている途中で打ち切られたとき（止めるときに待つ秒数を過ぎた）。
        """
        try:
            return await asyncio.get_running_loop().run_in_executor(self._pool, function, argument)
        except asyncio.CancelledError:
            self._cut += 1
            raise

    def close(self) -> int:
        """入れ物を、取っている途中のものを待たずに閉じる（結果は使わない）。

        Returns:
            待っている途中で打ち切られた取得の数。
        """
        self._pool.shutdown(wait=False, cancel_futures=True)
        return self._cut


def build_app(
    kb: KnowledgeBase,
    token: str,
    clock: Clock = local_now,
    allowed_hosts: Sequence[str] = (),
    *,
    fetches: Fetches,
    events: bool = False,
) -> Any:
    """ツールを出す MCP のアプリを作る。

    Args:
        kb: 開いたナレッジベース。このアプリを回すスレッドで開いたもの。
        token: 接続に使う合言葉。
        clock: 今の日時を返す関数。
        allowed_hosts: 自分の機械の名前（localhost・127.0.0.1）のほかに、Host で受け付ける名前。
            tailscale serve などで、ほかの機械から名前でつながせるときに足す（ポートは見ない）。
        fetches: Web のページを取りに行くスレッドの入れ物。閉じるのは呼んだ側。
        events: 真なら、MCP Events（試し、ADR 0037）も載せる。

    Returns:
        ASGI のアプリ（`/mcp`）。
    """
    return _guard(http_app(private_mcp(kb, clock, fetches, events=events), allowed_hosts), token)


def private_mcp(kb: KnowledgeBase, clock: Clock, fetches: Fetches, *, events: bool) -> FastMCP:
    """常駐の非公開の口に出す MCP のサーバーを作る。公開口と CLI には Events を載せない（ADR 0037）。

    Args:
        kb: 開いたナレッジベース。このサーバーを回すスレッドで開いたもの。
        clock: 今の日時を返す関数。
        fetches: Web のページを取りに行くスレッドの入れ物。
        events: 真なら、MCP Events も載せる。

    Returns:
        MCP のサーバー。
    """
    mcp = build_mcp(kb, clock, fetches)
    if events:
        add_events(mcp, Notices(kb.store, kb.docs, clock))
    return mcp


def http_app(mcp: FastMCP, allowed_hosts: Sequence[str]) -> Any:
    """MCP のサーバーを、Host と Origin を確かめる HTTP のアプリ（`/mcp`）にする。

    Args:
        mcp: 出す MCP のサーバー。
        allowed_hosts: 自分の機械の名前のほかに、Host で受け付ける名前。

    Returns:
        Starlette のアプリ（lifespan を持つ）。
    """
    # 名前を足さないときは None（fastmcp の既定のまま。自分の機械の名前だけを受け付ける）
    return mcp.http_app(
        path="/mcp", host_origin_protection=True, allowed_hosts=list(allowed_hosts) or None
    )


def build_mcp(kb: KnowledgeBase, clock: Clock, fetches: Fetches) -> FastMCP:
    """ツールとスキルを載せた MCP のサーバーを作る。HTTP で出すのも、CLI からメモリ上で呼ぶのもこれ。

    Args:
        kb: 開いたナレッジベース。このサーバーを回すスレッドで開いたもの。
        clock: 今の日時を返す関数。
        fetches: Web のページを取りに行くスレッドの入れ物。閉じるのは呼んだ側。

    Returns:
        MCP のサーバー（まだ外には出していない）。
    """
    guide = f"{tr(INSTRUCTIONS)}\n{tr(OPEN_SKILLS)}"
    mcp = new_mcp("relkb", guide, kb, clock, _tools(kb, fetches))
    # 主張の書き方の手順書を、MCP の Skills の拡張（io.modelcontextprotocol/skills）で配る（ADR 0016）
    mcp.add_provider(SkillsDirectoryProvider(skills_folder()))
    return mcp


def skills_folder() -> Path:
    """配る手順書（スキル）のうち、今の言語のフォルダを返す。

    Returns:
        スキルごとのフォルダが入ったフォルダ。
    """
    return SKILLS / language()


def new_mcp(
    name: str,
    instructions: str,
    kb: KnowledgeBase,
    clock: Clock,
    tools: Sequence[tuple[_Tool, dict[str, Any]]],
) -> FastMCP:
    """ツールを載せた MCP のサーバーを作る。今の口と公開口で、入力の検査と記録の作りを同じにする。

    Args:
        name: サーバーの名前。
        instructions: エージェントへの案内文。
        kb: 開いたナレッジベース。このサーバーを回すスレッドで開いたもの。
        clock: 今の日時を返す関数。
        tools: 載せるツールの関数と注釈の組。

    Returns:
        MCP のサーバー（まだ外には出していない）。
    """
    mcp = FastMCP(
        name,
        # クライアントがつないだときに受け取るサーバー情報に、relkb の版を載せる
        version=importlib.metadata.version("relkb"),
        instructions=instructions,
        # 緩い変換（"30" を 30 に）をさせない。させると、recheck_days が真偽値を受け付けない決まりがすり抜ける
        strict_input_validation=True,
        # 思わぬ例外の文をエージェントに返さない（詳しいことは標準エラーのログに残る）
        mask_error_details=True,
        middleware=[_RejectBadInput(kb, clock), _RecordReads(kb, clock)],
    )
    # run_in_thread=False: 同期のツールを、受け付けのループのスレッド（保存先を開いたスレッド）で順に呼ぶ。
    # async のツール（fetch_doc）の本体も同じスレッドで動き、取得だけを Fetches のスレッドに渡す。
    # output_schema=None: 返事に、文と同じ中身の structuredContent を付けない（読む量が倍になる）
    for function, annotations in tools:
        tool = Tool.from_function(
            function,
            run_in_thread=False,
            output_schema=None,
            annotations=ToolAnnotations(**annotations),
        )
        mcp.add_tool(_translated(tool))
    return mcp


def _translated(tool: Tool) -> Tool:
    """ツールの説明文と、引数の説明文を、今の言語にする（ADR 0041）。

    説明文は関数の docstring と引数の型に書くので、コードを読み込んだときに日本語で決まる。載せるときに訳す。

    Args:
        tool: 関数から作ったツール。

    Returns:
        説明文だけを替えたツール。
    """

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        return {
            key: tr(value) if key == "description" and isinstance(value, str) else walk(value)
            for key, value in node.items()
        }

    return tool.model_copy(
        update={"description": tr(tool.description or ""), "parameters": walk(tool.parameters)}
    )


# ツールの注釈（クライアントへの目印で、守らせる仕組みではない）。どれもナレッジベースの外には触れない。
# search と history は呼び出しの記録を足すだけで、主張を変えない。remember は replaces で古い主張を閉じ、
# retire は主張を閉じる（閉じた主張は戻せない）。recheck は出所を足して確かめた日を進めるだけ。
# edit_doc はまとめの本文を書き換える（前の版は書き出しの git に残るが、ツールからは戻せない）。
# decide_procedure は、steps を渡すと元の手順を置き換える（元の手順は一覧に出なくなり、ツールからは戻せない）。
# fetch_doc は原文を足すだけだが、サーバーの外（Web）へ取りに行く。propose_disposal は提案を足すだけで、
# 何も消さない（消すのは人が承認画面で承認したとき。ADR 0038）
_READ = {"readOnlyHint": True, "openWorldHint": False}
_ADD = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_CLOSE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}
_OPEN = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}

type _Tool = Callable[..., ToolResult | Awaitable[ToolResult]]


def read_tools(
    kb: KnowledgeBase, fetches: Fetches, names: Set[str]
) -> list[tuple[_Tool, dict[str, Any]]]:
    """今のツールのうち、読むだけ（注釈が _READ）で、名前が names にあるものだけを選ぶ（ADR 0031）。

    関数は今の口と同じものを作り直して使う（同じ kb を閉じ込めるので、書き分けない）。読むだけの
    ツールを足しても、names に足すまでは選ばれない。

    Args:
        kb: 開いたナレッジベース。
        fetches: Web のページを取りに行くスレッドの入れ物。
        names: 選んでよいツールの名前。

    Returns:
        ツールの関数と注釈の組。
    """
    return [
        (function, annotations)
        for function, annotations in _tools(kb, fetches)
        if annotations is _READ and function.__name__ in names
    ]


def _tools(kb: KnowledgeBase, fetches: Fetches) -> list[tuple[_Tool, dict[str, Any]]]:
    """ツールを作る。説明文はエージェントが読む。保存を促す文は書かない（覚えるかは利用者が決める）。

    Args:
        kb: 開いたナレッジベース。
        fetches: Web のページを取りに行くスレッドの入れ物。

    Returns:
        ツールの関数と注釈の組。docstring がツールの説明文になる。
    """

    def search(
        ctx: Context,
        query: Annotated[
            str | None,
            Field(
                description="探す言葉。文でも単語でも URL でもよい。省けるのは needs_review・since・until のときだけ"
            ),
        ] = None,
        scope: Annotated[str | None, Field(description="範囲で絞る。省くと全部")] = None,
        kind: Annotated[
            str | None,
            Field(description="種類で絞る。fact・inference・decision・procedure・lesson のどれか"),
        ] = None,
        limit: Annotated[
            int | None,
            Field(
                description="返す件数の上限（整数。既定 8、最大 20。since・until の一覧は既定 50、最大 100）。当たりの続きに出す当たりでない主張は 3 件まで"
            ),
        ] = None,
        offset: Annotated[
            int, Field(description="上から何件を飛ばすか（整数）。続きを読むときに使う")
        ] = 0,
        include_closed: Annotated[bool, Field(description="真なら閉じた主張も返す")] = False,
        needs_review: Annotated[
            bool,
            Field(
                description="真なら、探す代わりに、前提の事実が変わって見直しが要る主張を、変わった中身と一緒に全部挙げる。"
                "理由の事実がつながっておらず、変わったか調べられない決定も続けて挙げる。query は省く（渡すと絞り込む）"
            ),
        ] = False,
        since: Annotated[
            str | None,
            Field(
                description="この日（2026-11-25 の形）から後に覚えた主張を、件数と、新しい順の 1 行ずつで全部挙げる。"
                "「最近の」「今週の」と頼まれたときと、覚えた物の概要を頼まれたときに使う（多いときは、話題ごとの件数が先に付く）。時期を問わず全部なら 2000-01-01 を渡す。kind・scope・query（話題の名前でもよい）で絞れる"
            ),
        ] = None,
        until: Annotated[str | None, Field(description="この日までに覚えた主張に絞る")] = None,
    ) -> ToolResult:
        """主張を探す。調べる前に呼ぶ。返す主張には、要再確認などの印と次に呼ぶツールが付く。"""
        return _result(
            kb.search(
                Caller(client_name(ctx)),
                query,
                scope=scope,
                kind=kind,
                limit=limit,
                offset=offset,
                include_closed=include_closed,
                needs_review=needs_review,
                since=since,
                until=until,
            )
        )

    def remember(
        ctx: Context,
        text: Annotated[
            str,
            Field(
                description="主張の本文。1 文〜1 段落"
                "（500 字まで。半角は 0.5 字と数える。空行を含めない）"
            ),
        ],
        kind: Annotated[
            str,
            Field(
                description="種類。fact（事実）・inference（推論。based_on が要る）・"
                "decision・procedure・lesson のどれか"
            ),
        ],
        sources: Annotated[list[Source], Field(description=_SOURCE + "のリスト。1 件以上")],
        about: Annotated[
            list[str | NewEntity | Alias] | None,
            Field(
                description='対象のリスト。既にある対象は名前・別名・id の文字列（例: "relate"、"e3"）。'
                '新しく作るなら {name, definition}（例: {"name": "relate", "definition": '
                '"プロセスの中で動くグラフ DB"}。definition は 120 字まで。半角は 0.5 字と数える）。'
                "既にある対象と同じものを別の名前で呼ぶなら、{name, alias_of} で別名として足す"
                '（例: {"name": "Relate by Neo4j", "alias_of": "e3"}）'
            ),
        ] = None,
        scope: Annotated[str, Field(description="範囲。省くと common")] = "common",
        valid_from: Annotated[
            str | None,
            Field(
                description="世界でいつから正しいか（YYYY-MM-DD）。出所に書いてあれば渡す。"
                "分からなければ省く（今日が入り、少なくとも今日には正しかった、の意味になる）。"
                "replaces があるときは必須"
            ),
        ] = None,
        recheck_days: Annotated[
            int | None,
            Field(
                description="再確認の間隔（日数の整数）。事実は必須。"
                "今の版・価格のように変わりやすいことは 30、ふつうは 180 が目安。"
                "決まった版の仕様・済んだ測定・過去の出来事のように、あとから変わらないことは 3650"
                "（迷ったら 180）。手順は省くと 180、決定と教訓は省くと期限なし"
            ),
        ] = None,
        based_on: Annotated[
            list[Basis] | None,
            Field(
                description='根拠にした主張のリスト。各要素は {claim, effect}（例: {"claim": "c5", '
                '"effect": "版の選び方に効いた"}）。推論は 1 件以上必須。'
                "決定は無くても覚えられるが、理由にした事実の主張があればつなぐ"
                "（事実と決定を続けて覚えるときは、事実の返事で id を受け取ってから決定を覚える）"
            ),
        ] = None,
        replaces: Annotated[str | None, Field(description="置き換える主張の id（例: c12）")] = None,
        replace_reason: Annotated[
            str | None, Field(description="置き換えの理由。replaces があれば必須")
        ] = None,
        was_wrong: Annotated[
            bool,
            Field(description="置き換える主張が最初から誤りだったなら真。replaces と一緒に使う"),
        ] = False,
        distinct_from: Annotated[
            list[str] | None, Field(description="似ているが別物だと確かめた主張の id のリスト")
        ] = None,
    ) -> ToolResult:
        """主張を 1 件覚える。出所と原文のままの引用が要る。古い主張を新しい中身に変えるときは replaces を使う。"""
        request = RememberRequest(
            text=text,
            kind=kind,
            sources=cast("list[Mapping[str, str]]", sources),
            about=cast("list[str | Mapping[str, str]]", about or []),
            scope=scope,
            valid_from=valid_from,
            recheck_days=recheck_days,
            based_on=cast("list[Mapping[str, str]]", based_on or []),
            replaces=replaces,
            replace_reason=replace_reason,
            was_wrong=was_wrong,
            distinct_from=distinct_from or (),
        )
        return _result(kb.remember(Caller(client_name(ctx)), request))

    def recheck(
        ctx: Context,
        id: Annotated[str, Field(description="確かめた主張の id（例: c12）")],
        source: Annotated[Source, Field(description=_SOURCE)],
    ) -> ToolResult:
        """主張が今も正しいと確かめたときに呼ぶ。出所を足し、確かめた日を進める（まとめへの引用と古い日付の引用では進まないことがある）。中身が変わっていたら remember の replaces を使う。"""
        return _result(kb.recheck(Caller(client_name(ctx)), id, cast("Mapping[str, str]", source)))

    def retire(
        ctx: Context,
        id: Annotated[str, Field(description="閉じる主張の id（例: c12）")],
        reason: Annotated[str, Field(description="閉じる理由（500 字まで）")],
        valid_to: Annotated[
            str | None,
            Field(
                description="正しくなくなった日（YYYY-MM-DD。その日は、もう正しくない）。省くと今日"
            ),
        ] = None,
        was_wrong: Annotated[
            bool,
            Field(
                description="最初から誤りだったなら真（valid_to は使わず、正しかった期間を空にする）"
            ),
        ] = False,
    ) -> ToolResult:
        """置き換え先なしで主張を閉じる（消さない）。新しい中身に変わったのなら、これではなく remember の replaces を使う。"""
        return _result(
            kb.retire(Caller(client_name(ctx)), id, reason, valid_to=valid_to, was_wrong=was_wrong)
        )

    def history(
        ctx: Context,
        id: Annotated[str, Field(description="主張の id（例: c12）か、対象の id（例: e3）")],
    ) -> ToolResult:
        """1 件の詳しい中身と経緯を読む。主張なら出所と引用・根拠・置き換えの経緯、対象なら定義とその対象についての主張。"""
        return _result(kb.history(Caller(client_name(ctx)), id))

    def propose_disposal(
        ctx: Context,
        reason: Annotated[
            str, Field(description="消す理由（500 字まで。例: 天気の主張を間違って登録した）")
        ],
        claims: Annotated[
            list[str] | None,
            Field(description="消す主張の id のリスト（例: c12）。どれも先に retire で閉じておく"),
        ] = None,
        docs: Annotated[
            list[str] | None,
            Field(description="消す文書のリスト（例: doc:d12）。束の主張だけが引くまとめと原文"),
        ] = None,
    ) -> ToolResult:
        """間違って登録した調べ物 1 回分の閉じた主張と、その束だけが引くまとめ・原文を、消すことを人に提案する。人が承認画面で承認するまで何も変わらない。返事は提案の番号・件数・大きさ・期限と、人に伝える承認画面の URL。claims と docs は合わせて 100 件まで。"""
        return _result(
            kb.propose_disposal(Caller(client_name(ctx)), claims or [], docs or [], reason)
        )

    return [
        (search, _READ),
        (remember, _CLOSE),
        (recheck, _ADD),
        (retire, _CLOSE),
        (history, _READ),
        (propose_disposal, _ADD),
        *_doc_tools(kb, fetches),
        *_ops_tools(kb),
    ]


def _doc_tools(kb: KnowledgeBase, fetches: Fetches) -> list[tuple[_Tool, dict[str, Any]]]:
    """文書を置く・読むツールを作る（ADR 0024・0026）。文書は主張の出所からたどり、一覧や検索のツールは作らない。

    Args:
        kb: 開いたナレッジベース。
        fetches: Web のページを取りに行くスレッドの入れ物。

    Returns:
        ツールの関数と注釈の組。docstring がツールの説明文になる。
    """

    def write_doc(
        ctx: Context,
        title: Annotated[
            str, Field(description="題（120 字まで。改行などの表示できない字は落とす）")
        ],
        body: Annotated[str, Field(description="本文（Markdown。行は改行で区切る）")],
        origin: Annotated[
            str | None,
            Field(
                description="原文として置くときの取得元（何の資料か。例: 渡された PDF の名前）。"
                "省くと、あとで書き換えられるまとめになる。URL は受けない"
            ),
        ] = None,
    ) -> ToolResult:
        """長い文書（調べ物のまとめ・経緯・実験の記録、URL の無い資料の原文）を置き、番号（doc:d12）を返す。主張の出所にその番号を書くと、主張からたどれる。"""
        return _result(kb.write_doc(Caller(client_name(ctx)), title, body, origin))

    def read_doc(
        ctx: Context,
        doc: Annotated[
            str | None,
            Field(
                description="文書。主張の出所に書いてあるものをそのまま渡す: doc:d12・d12・"
                "原文の URL（最も新しい原文）・取得元。claim と一緒には渡さない"
            ),
        ] = None,
        claim: Annotated[
            str | None,
            Field(
                description="主張の id（例: c40）。その主張が文書と URL に付けた引用の前後 20 行までを"
                "5 か所まで返す。doc の代わりに渡す"
            ),
        ] = None,
        find: Annotated[
            str | None,
            Field(
                description="探す文字列。当たる所を 5 か所まで、前後 20 行までと一緒に返す。"
                "from_line・from_char も渡すと、そこから先だけを探す"
            ),
        ] = None,
        from_line: Annotated[
            int | None,
            Field(description="読み始める行（整数。1 から）。省くと 1。200 行ずつ返す"),
        ] = None,
        from_char: Annotated[
            int | None,
            Field(
                description="from_line の行の何字目から読むか（整数。1 から）。省くと 1。"
                "長い行の続きを読むときに渡す"
            ),
        ] = None,
    ) -> ToolResult:
        """文書の一部を行番号つきで読む。主張の詳細は claim に主張の番号を渡すと、引用の前後が読める。返事は 10,000 字まで。続きがあれば、次に渡す from_line と from_char を書く。"""
        return _result(
            kb.read_doc(
                Caller(client_name(ctx)),
                doc,
                find=find,
                from_line=from_line,
                claim=claim,
                from_char=from_char,
            )
        )

    def edit_doc(
        ctx: Context,
        doc: Annotated[str, Field(description="書き換えるまとめ（doc:d12）")],
        new: Annotated[str, Field(description="替えたあとの文字列か、末尾に足す文字列")],
        old: Annotated[
            str | None,
            Field(
                description="替える文字列。今の本文にちょうど 1 か所あること（無ければ読み直す、"
                "2 か所以上なら前後を足して絞る）。append とは一緒に渡さない"
            ),
        ] = None,
        append: Annotated[
            bool, Field(description="真なら、old を渡さずに new を末尾に足す")
        ] = False,
        rev: Annotated[
            int | None,
            Field(
                description="read_doc で読んだ版（返事の「版 3」。整数）。old を替えるときは必須。"
                "今の版と違えば、ほかの誰かが書き換えたので断る。edit_doc の返事の新しい版は、続けて直すときに渡せる"
            ),
        ] = None,
    ) -> ToolResult:
        """まとめ（write_doc で置いた文書）の一部を書き換えるか、末尾に足す。原文は書き換えない。返事に、引用が今の本文に無くなった主張の番号を書く。"""
        return _result(
            kb.edit_doc(Caller(client_name(ctx)), doc, new, old=old, append=append, rev=rev)
        )

    async def fetch_doc(
        ctx: Context,
        url: Annotated[
            str,
            Field(
                description="取るページの URL（http か https。サーバーが取りに行くのはポート 80 か 443 だけ）"
            ),
        ],
        refresh: Annotated[
            bool,
            Field(
                description="真なら、その URL の原文が既にあっても取り直す（中身が同じなら確かめた日時だけ進む）"
            ),
        ] = False,
        given: Annotated[
            str | None,
            Field(
                description="サーバーが取れないページ（PDF・取りに行けない宛先など）の本文を、別の手段で手に入れて渡す。"
                "サーバーが取れたときと、その URL にサーバーが取れた原文があるとき（消したあとも）は使わない"
            ),
        ] = None,
    ) -> ToolResult:
        """URL のページをサーバーが取りに行き、原文として置く。返事は番号・題・行数・出所に書く URL・中身の先頭だけで、本文は read_doc で読む。"""
        # 保存先に触るのは受け付けのスレッドだけ。取りに行く間だけ入れ物のスレッドに渡し、その間もほかの呼び出しが進む
        started = kb.fetch_doc.start(Caller(client_name(ctx)), url, refresh=refresh, given=given)
        if isinstance(started, Reply):
            return _result(started)
        outcome = await fetches.run(kb.fetch_doc.fetch, started)
        return _result(kb.fetch_doc.finish(started, outcome))

    return [(write_doc, _ADD), (read_doc, _READ), (edit_doc, _CLOSE), (fetch_doc, _OPEN)]


def _ops_tools(kb: KnowledgeBase) -> list[tuple[Callable[..., ToolResult], dict[str, Any]]]:
    """操作の記録と手順のツール 5 つを作る。呼び出しは主張の保存先の記録に残さない（ADR 0022）。

    Args:
        kb: 開いたナレッジベース。

    Returns:
        ツールの関数と注釈の組。docstring がツールの説明文になる。
    """

    def ingest_run(
        task: Annotated[str, Field(description="業務の名前。語彙に task として登録した名前")],
        env: Annotated[str, Field(description="機械の名前。語彙に env として登録した名前")],
        env_kind: Annotated[str, Field(description="どんな機械か（例: macOS 15 / arm64）")],
        who: Annotated[str, Field(description="誰の実行か")],
        source: Annotated[
            str, Field(description="記録のファイルのパス（Claude Code のセッションの記録）")
        ],
        start: Annotated[
            int | None,
            Field(alias="from", description="記録の中の最初の順番（含む）。省くと最初から"),
        ] = None,
        to: Annotated[
            int | None, Field(description="記録の中の最後の順番（含む）。省くと最後まで")
        ] = None,
        names: Annotated[
            dict[str, str] | None,
            Field(
                description='記録の中の順番から操作の名前への対応（例: {"12": "ファイルを書く"}）。パターンより先に使う'
            ),
        ] = None,
        vocab: Annotated[
            list[VocabEntry] | None,
            Field(
                description="足す語彙のリスト。各要素は {name, kind, raw, note}。kind は action・check・read・env・task、"
                "raw は「ツール名 コマンドの 1 行目」に当てる正規表現（task の raw は業務が片付いたことを示す操作に当てる）"
            ),
        ] = None,
        used: Annotated[
            str | None, Field(description="この実行で引いた手順の id（例: p3）")
        ] = None,
        used_ok: Annotated[
            bool, Field(description="真なら、引いた手順で最後まで通った（used と一緒に使う）")
        ] = False,
        run: Annotated[
            str | None,
            Field(
                description="操作を足す実行の id（例: r12）。前の部分を足しても、時刻の順に並ぶ。省くと新しい実行を作る"
            ),
        ] = None,
        dry_run: Annotated[
            bool, Field(description="真なら入れずに、操作の一覧と当たった語彙を返す")
        ] = False,
    ) -> ToolResult:
        """業務が片付いたあとに、エージェントのセッションの記録を 1 回の実行として取り込む。秘密に見える値は *** に伏せて入れる。初めては dry_run で一覧を見る。"""
        request = IngestRequest(
            task=task,
            env=env,
            env_kind=env_kind,
            who=who,
            source=source,
            start=start,
            end=to,
            names=names,
            vocab=cast("list[Mapping[str, str]]", vocab or []),
            used=used,
            used_ok=used_ok,
            run=run,
            dry_run=dry_run,
        )
        return _result(kb.ingest(request))

    def read_ops(
        task: Annotated[str | None, Field(description="業務の名前で絞る。省くと全部")] = None,
        q: Annotated[
            str | None,
            Field(
                description="絞る言葉。all は名前・対象・コマンド（全部の実行から探す）、failed と vocab は"
                "名前に含まれる文字、steps と adopted は手順の全文検索"
            ),
        ] = None,
        env: Annotated[
            str | None, Field(description="環境の名前で絞る（all と failed）。省くと全部")
        ] = None,
        view: Annotated[
            str,
            Field(
                description="何を読むか。all（いちばん新しい実行の操作を順に。q を渡すと、全部の実行から"
                "当たる操作）・failed（ダメだった操作を環境ごとに回数つきで）・steps（採否を決めていない"
                "手順）・adopted（採用済みの手順）・vocab（登録済みの語彙）・repeats（何回も出ている"
                "ステップ。スキルにする候補）"
            ),
        ] = "all",
        limit: Annotated[int, Field(description="返す件数（整数。既定 20、最大 200）")] = 20,
        offset: Annotated[
            int, Field(description="上から何件を飛ばすか（整数）。続きを読むときに使う")
        ] = 0,
        op: Annotated[
            str | None,
            Field(description="操作の id（例: o12）。渡すと、その 1 件をコマンドの全文つきで返す"),
        ] = None,
        check: Annotated[
            list[OpCheck] | None,
            Field(
                description="配る前の突き合わせ。{name, env} のリスト（20 組まで）。渡すと、組ごとに"
                "その環境で通ったか・ダメだったかを返す（記録が無ければ「分からない」）"
            ),
        ] = None,
    ) -> ToolResult:
        """操作の記録と手順を読む。手順を書く前は view=all、業務を進める前は view=adopted で引く。一覧のコマンドは先頭 120 字までで、全文は op で引く。"""
        request = ReadOpsRequest(
            task=task,
            q=q,
            env=env,
            view=view,
            limit=limit,
            offset=offset,
            op=op,
            check=cast("list[Mapping[str, str]]", check or []),
        )
        return _result(kb.read_ops(request))

    _steps = (
        "ステップのリスト。各要素は {name, skill か body, result, ops}。name は何をする段階か、"
        "skill は既存のスキルの名前（あれば指すだけ）、body はやること（スキルが無いとき。SKILL.md のような形）、"
        'result は ok・failed・unneeded（省くと ok）、ops は元になった操作の id のリスト（例: ["o5", "o6"]）'
    )

    def write_procedure(
        task: Annotated[str, Field(description="業務の名前。run の業務と同じにする")],
        run: Annotated[str, Field(description="元にした実行の id（例: r12）。ゴールに着いた実行")],
        steps: Annotated[list[StepEntry], Field(description=_steps + "。業務の段階の粒度で書く")],
    ) -> ToolResult:
        """read_ops(view=all) で読んだ操作から書いたステップの列を、手順の下書きとして入れる。新しい手順の採否は人が決める。"""
        return _result(kb.write_procedure(task, run, cast("list[Mapping[str, object]]", steps)))

    def decide_procedure(
        id: Annotated[str, Field(description="手順の id（例: p3）")],
        state: Annotated[str, Field(description="adopted（採る）か dropped（捨てる）")],
        steps: Annotated[
            list[StepEntry] | None,
            Field(
                description="直して採るときの新しい"
                + _steps
                + "。渡すと新しい手順を作って置き換える"
            ),
        ] = None,
        claims: Annotated[
            list[str] | None,
            Field(
                description='根拠にした主張の id のリスト（例: ["c12"]）。渡すと今の根拠を丸ごと置き換えるので、'
                "1 件足すときも、残す根拠と一緒に全部渡す（今の根拠は read_ops の view=adopted に出る）。"
                "空のリストなら全部外す。省くと変えない"
            ),
        ] = None,
        recheck_days: Annotated[
            int | None,
            Field(
                description="再確認の間隔（日数の整数）。採るときだけ使い、省くと 180（既に持っていればそのまま）"
            ),
        ] = None,
    ) -> ToolResult:
        """手順の採否を書き戻す。誰が決めるかはスキル recording-operations の表に従う。採った手順だけが業務を進めるときに引かれ、配れる。"""
        request = DecideRequest(
            id=id,
            state=state,
            steps=cast("list[Mapping[str, object]] | None", steps),
            claims=claims,
            recheck_days=recheck_days,
        )
        return _result(kb.decide_procedure(request))

    def share_procedure(
        direction: Annotated[
            str,
            Field(
                description="out（採用済みの手順をファイルに書き出す）か in（相手がくれたファイルを"
                "未の手順として取り込む）"
            ),
        ],
        id: Annotated[str | None, Field(description="out で書き出す手順の id（例: p3）")] = None,
        path: Annotated[
            str | None, Field(description="in で読むファイルのパス（out で書き出したもの）")
        ] = None,
    ) -> ToolResult:
        """採った手順を配る。out は手順・ステップ・元の操作・根拠をファイルに書き出してパスを返す（渡す前に、中を人が目で確かめる）。in はそのファイルを未の手順として取り込み、この保存先の記録で通らないステップを返す。"""
        return _result(kb.share(ShareRequest(direction=direction, id=id, path=path)))

    return [
        (ingest_run, _ADD),
        (read_ops, _READ),
        (write_procedure, _ADD),
        (decide_procedure, _CLOSE),
        (share_procedure, _ADD),
    ]


@contextmanager
def _signals_stop(stop: Callable[[], None]) -> Iterator[None]:
    """SIGTERM と SIGINT で stop を呼ぶ（プロセスをそこで終わらせず、保存先を閉じてから戻る）。

    起動の途中（保存先を開いているあいだ）に届いたシグナルも、ここで受け止める。uvicorn は、受け付けのあいだは
    自分の扱いに替え、止めたあとに元の扱い（ここ）に戻して同じシグナルを送り直す。

    Args:
        stop: シグナルを受けたときに呼ぶ関数。

    Yields:
        シグナルを受け止めるあいだ。メインのスレッドでなければ何もしない（シグナルを受けるのはメインだけ）。
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handled = (signal.SIGTERM, signal.SIGINT)
    previous = {number: signal.signal(number, lambda *_: stop()) for number in handled}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _announced(path: Path, read: Callable[[], str], notice: str) -> str:
    """秘密の値を読む。無くて作ったときは、作ったことを標準エラーに 1 行出す（値は出さない）。

    Args:
        path: 値のファイル。
        read: 値を読む（無ければ作る）関数。
        notice: 作ったときに出す 1 行。`{}` にファイルのパスが入る。

    Returns:
        値。

    Raises:
        BadTokenFileError: ファイルの形が違うとき。
    """
    missing = not path.exists()
    value = read()
    if missing:
        print(notice.format(path), file=sys.stderr)
    return value


def by_port(apps: Mapping[int, Any], lifespans: Sequence[Any]) -> Any:
    """受けたポート（scope の server）で、要求をアプリに振り分ける（ADR 0031）。

    Args:
        apps: ポートから ASGI のアプリへの対応。
        lifespans: 始まりと終わりを回す Starlette のアプリ（振り分け先が包んでいる中身）。

    Returns:
        ASGI のアプリ。lifespan は lifespans の全部を、並べた順に始め、逆の順に止める。
    """

    async def dispatch(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await _lifespans(lifespans, receive, send)
            return
        await apps[scope["server"][1]](scope, receive, send)

    return dispatch


async def _lifespans(apps: Sequence[Any], receive: Any, send: Any) -> None:
    """複数の Starlette のアプリの始まりと終わりを、ASGI の lifespan の 1 本として回す。

    Args:
        apps: Starlette のアプリ。
        receive: ASGI の receive。
        send: ASGI の send。

    Raises:
        Exception: 始まりで失敗したとき。uvicorn に失敗を知らせてから、そのまま上へ返す。
    """
    await receive()  # lifespan.startup
    async with contextlib.AsyncExitStack() as stack:
        try:
            for app in apps:
                await stack.enter_async_context(app.router.lifespan_context(app))
        except Exception as error:
            await send({"type": "lifespan.startup.failed", "message": str(error)})
            raise
        await send({"type": "lifespan.startup.complete"})
        await receive()  # lifespan.shutdown
    await send({"type": "lifespan.shutdown.complete"})


class ServeError(Exception):
    """サーバーを起動できないとき（待ち受けられない）に送出する。"""


def _listen(port: int, setting: str = "RELKB_PORT", host: str = HOST) -> socket.socket:
    """ループバックのアドレスの port で待ち受けを始める。

    Args:
        port: ポート。0 なら空いているポート。
        setting: 断るときの文で、別のポートを指定する先として挙げる環境変数の名前。
        host: 待ち受けるアドレス（127.0.0.1 か ::1）。

    Returns:
        待ち受けを始めたソケット。

    Raises:
        ServeError: 使用中などで待ち受けられないとき。
    """
    listener = socket.socket(
        socket.AF_INET6 if host == HOST_V6 else socket.AF_INET, socket.SOCK_STREAM
    )
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((host, port))
        listener.listen()
    except OSError as error:
        listener.close()
        where = f"[{host}]" if host == HOST_V6 else host
        raise ServeError(
            tr(
                t"{where}:{port} で待ち受けられない（{error.strerror}）。{setting} で別のポートを指定する"
            )
        ) from None
    return listener


def _has_ipv6_loopback() -> bool:
    """この機械で ::1 に待ち受けられるかを返す。

    Returns:
        IPv6 を持たない・止めてある機械なら偽（ほかのプロセスも ::1 では待ち受けられない）。それ以外の失敗
        （空いているポートが無いなど）は真にして、待ち受けを始めるところで断らせる。
    """
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind((HOST_V6, 0))
    except OSError as error:
        return error.errno not in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL)
    return True


class _Uvicorn(uvicorn.Server):
    """止まり始めたときに、待ち受けを閉じる前に 1 回だけ呼ぶ処理を足した uvicorn のサーバー。

    シグナルは受け付けのあいだ uvicorn が先に受け、待ち受けを閉じて要求を待ち終えてから送り直す（_signals_stop）。
    Server.stop で消すと閉じたあとになるので、uvicorn の停止の頭で消す。
    """

    def __init__(self, config: uvicorn.Config, stopping: Callable[[], None]) -> None:
        """設定と、止まり始めたときに呼ぶ処理を受け取る。

        Args:
            config: uvicorn の設定。
            stopping: 止まり始めたときに呼ぶ処理（ロックのファイルのポートを消す）。
        """
        super().__init__(config)
        self._on_stopping = stopping

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """止まり始めたときの処理を呼んでから、uvicorn の停止（待ち受けを閉じる・要求を待つ）に進む。

        Args:
            sockets: uvicorn が受け取った待ち受けのソケット。
        """
        # 書けなくても止めることを優先する
        with contextlib.suppress(OSError):
            self._on_stopping()
        await super().shutdown(sockets)


class Server:
    """`relkb serve` のサーバー。ロック・合言葉・保存先を開く・待ち受け・閉じる、を 1 本のスレッドで行う。"""

    def __init__(
        self,
        home: Home,
        port: int,
        clock: Clock = local_now,
        embed_model: str | None = None,
        allowed_hosts: Sequence[str] = (),
        fetcher: PageFetcher | None = None,
        public: PublicPort | None = None,
        events: bool = False,
        admin: AdminPort | None = None,
        ticks: Callable[[], float] = time.monotonic,
        for_clients: bool = False,
    ) -> None:
        """データの置き場と待ち受けるポートを受け取る。

        Args:
            home: データの置き場。
            port: 待ち受けるポート（127.0.0.1 のみ）。0 なら空いているポート。
            clock: 今の日時を返す関数。
            embed_model: 埋め込みモデルの名前（fastembed が扱うもの）。None なら埋め込みを使わない。
            allowed_hosts: 自分の機械の名前のほかに、Host で受け付ける名前（build_app を参照）。
            fetcher: Web のページの取り方。None なら環境変数から作る（open_knowledge_base を参照）。
            public: 公開口（ADR 0031）の設定。None なら公開口を開かない（待ち受けは 1 本）。
            events: 真なら、今の口に MCP Events（試し、ADR 0037）を載せる。
            admin: 承認画面（ADR 0038）の設定。None なら承認画面を開かない。
            ticks: 秒を返す時計（増えるだけのもの）。承認画面の期限を測る。
            for_clients: 真なら、`relkb mcp` が裏で起動したサーバーとして動く。置き場が空くのを待たず、使う
                クライアントが居なくなるか、人かサービスが serve を起動したら止まる（ADR 0044）。
        """
        self._home = home
        self._port = port
        self._clock = clock
        self._embed_model = embed_model
        self._allowed_hosts = tuple(allowed_hosts)
        self._fetcher = fetcher
        self._public = public
        self._events = events
        self._admin = admin
        self._ticks = ticks
        self._for_clients = for_clients
        self._uvicorn: uvicorn.Server | None = None
        self._stopping = False
        self.address: tuple[str, int] | None = None
        self.public_address: tuple[str, int] | None = None
        self.admin_address: tuple[str, int] | None = None
        self._first_run = False

    @property
    def started(self) -> bool:
        """受け付けを始めていれば真。"""
        return self._uvicorn is not None and self._uvicorn.started

    def run(self) -> None:
        """止められるまで受け付ける。呼んだスレッドで保存先を開き、同じスレッドで閉じる。

        SIGTERM と SIGINT（メインのスレッドで動かしたとき）か、stop で止まる。止めるときは、終わっていない
        接続を SHUTDOWN_SECONDS 秒まで待ってから切る。

        Raises:
            AlreadyRunningError: 同じデータの置き場を、ほかの relkb（serve・import・merge・call）が使っているとき。
            BadTokenFileError: 合言葉か公開トークンのファイルの形が違うとき。
            ServeError: ポートで待ち受けられないとき。
            StoreBehindError: 保存先が書き出しより古いか、書き出しの行が読めないとき。
            BackupError: relate の版が変わったのに、保存先の控えを取れないとき。
            StoreLockedError: ほかのプロセス（`relkb import` など）が保存先を書き込み用に開いているとき。
            EmbedderError: 埋め込みモデルの名前があるのに、ライブラリが無いか、モデルを読み込めないか、
                起動時にそろえる途中で計算に失敗したとき。
        """
        # 裏で起動したサーバーが置き場を持っていれば、`serve` の印を見て譲る
        present = (
            self._while_used() if self._for_clients else self._home.held("serve", fcntl.LOCK_SH)
        )
        with _signals_stop(self.stop), present, self._home.lock(wait=not self._for_clients):
            self._first_run = not self._home.token_file.exists()
            token = _announced(
                self._home.token_file,
                self._home.token,
                tr("合言葉を作った（{}）"),
            )
            public_token = (
                _announced(
                    self._home.public_token_file,
                    self._home.public_token,
                    tr(
                        "公開トークンを作った（{}）。claude.ai のコネクタの設定に入れる（docs/operations.md）"
                    ),
                )
                if self._public is not None
                else None
            )
            with _listen(self._port) as listener, contextlib.ExitStack() as stack:
                self.address = listener.getsockname()
                listeners = [listener]
                if self._public is not None:
                    listeners.append(
                        stack.enter_context(_listen(self._public.port, "RELKB_PUBLIC_PORT"))
                    )
                    self.public_address = listeners[-1].getsockname()
                if self._admin is not None:
                    listeners.append(
                        stack.enter_context(_listen(self._admin.port, "RELKB_ADMIN_PORT"))
                    )
                    self.admin_address = listeners[-1].getsockname()
                    # ブラウザは http://localhost を ::1 から先に試す。同じポートを空けておくと、別のプロセスが
                    # そこで待ち受けて画面を書き換え、「却下」のつもりの人に承認の署名をさせられる（ADR 0038）
                    if _has_ipv6_loopback():
                        listeners.append(
                            stack.enter_context(
                                _listen(self.admin_address[1], "RELKB_ADMIN_PORT", HOST_V6)
                            )
                        )
                self._serve(listeners, token, public_token)

    @contextmanager
    def _while_used(self) -> Iterator[None]:
        """使うクライアントが居なくなるか、人かサービスが serve を起動したら、サーバーを止める。

        居なくなって止めるときは、`clients` のロックを、保存先を閉じて置き場のロックを放すまで持ち続ける。
        そのあいだに開いたクライアントは、止まりかけのサーバーに要求を送らず、止まり切るのを待つ。

        Yields:
            見張っているあいだ。
        """
        over = threading.Event()
        with (
            self._home.held("background", fcntl.LOCK_SH),
            self._home.flag("clients") as clients,
            self._home.flag("serve") as serve,
        ):

            def watch() -> None:
                while not over.wait(WATCH_SECONDS):
                    # 起動の途中でクライアントが待ち切れずに終わっても、起動は続ける（開き直した相手が、途中から使える）
                    if (self.started and taken(clients)) or not taken(serve):
                        self.stop()
                        return
                    fcntl.flock(serve, fcntl.LOCK_UN)

            thread = threading.Thread(target=watch, daemon=True)
            thread.start()
            try:
                yield
            finally:
                over.set()
                thread.join()

    def _serve(
        self, listeners: Sequence[socket.socket], token: str, public_token: str | None
    ) -> None:
        """保存先を開いて受け付け、止まったら同じスレッドで閉じる。

        Args:
            listeners: 待ち受けを始めたソケット。今の口・公開口（あれば）・承認画面（あれば。127.0.0.1、::1）の順。
            token: 接続に使う合言葉。
            public_token: 公開口のトークン。公開口を開かなければ None。
        """
        # モデルは置き場の中に置く（ライブラリの既定は一時フォルダで、立ち上げ直すたびに取り直すことになる）
        embedder = (
            FastEmbedder(self._embed_model, self._home.root / "models")
            if self._embed_model
            else None
        )
        kb = open_knowledge_base(
            self._home, self._clock, embedder, lambda: self._stopping, self._fetcher
        )
        fetches = Fetches()
        try:
            config = uvicorn.Config(
                build_app(
                    kb,
                    token,
                    self._clock,
                    self._allowed_hosts,
                    fetches=fetches,
                    events=self._events,
                ),
                # アプリの形を見て決めさせない（包んだ関数では見分けられないことがある）
                interface="asgi3",
                log_level="warning",
                timeout_graceful_shutdown=SHUTDOWN_SECONDS,
            )
            if len(listeners) > 1:
                config.app = self._ports(kb, fetches, listeners, token, public_token, config)
            self._uvicorn = _Uvicorn(config, lambda: self._home.serving_on(None))
            # 起動の途中で止められていたら、受け付けを始めてすぐに止まる
            self._uvicorn.should_exit = self._stopping
            for line in self._announcements(listeners):
                print(line, file=sys.stderr)
            # 裏で起動したサーバーのポートは起動のたびに変わるので、登録するコマンドを見せない
            if self._first_run and not self._for_clients:
                print(self._how_to_connect(listeners[0].getsockname()[1]), file=sys.stderr)
            # 保存先を開き終えてから書く（起動の途中の serve に、CLI の要求を待たせない）。消すのは
            # uvicorn の停止の頭（_Uvicorn.shutdown）で、止め方（シグナル・stop）によらず、待ち受けを閉じる前（ADR 0040）
            self._home.serving_on(listeners[0].getsockname()[1])
            self._uvicorn.run(sockets=list(listeners))
        finally:
            # 取りに行っている途中のものは待たない（結果は使わない）。保存先は先に閉じ、プロセスの終わりは
            # 途中のスレッドが取得の締め切りで終わるのを待つ
            cut = fetches.close()
            kb.close()
            print(tr(t"{self._home.store} を閉じた"), file=sys.stderr)
            if cut:
                print(
                    tr(
                        t"取得の途中だった {cut} 本は、結果を使わずに打ち切った",
                        "（プロセスは、取得の締め切りまでに終わる）",
                    ),
                    file=sys.stderr,
                )

    def _how_to_connect(self, port: int) -> str:
        """初めての起動で出す、エージェントからのつなぎ方を作る。

        合言葉の値は出さない。ファイルのパスを埋めたコマンドにし、パスとポートの写し間違いを防ぐ。

        Args:
            port: 今の口のポート。

        Returns:
            説明の行と、Claude Code に足すコマンドの行。
        """
        file = shlex.quote(str(self._home.token_file))
        command = (
            f"claude mcp add --transport http --scope user relkb http://127.0.0.1:{port}/mcp"
            f' --header "Authorization: Bearer $(cat {file})"'
        )
        return tr(
            "Claude Code からつなぐには、別の端末で次を打つ（ほかのクライアントは README）:"
        ) + (f"\n  {command}")

    def _announcements(self, listeners: Sequence[socket.socket]) -> list[str]:
        """起動したときに標準エラーに出す、待ち受けごとの 1 行を作る。

        Args:
            listeners: 今の口・公開口（あれば）・承認画面（あれば。127.0.0.1、::1）の順のソケット。

        Returns:
            待ち受けごとの 1 行。
        """
        names = [
            tr("ナレッジベース"),
            *([tr("公開口（読むだけ）")] if self._public is not None else []),
        ]
        lines = []
        for name, listener in zip(names, listeners, strict=False):
            host, port = listener.getsockname()
            lines.append(tr(t"{self._home.root} の{name}を http://{host}:{port}/mcp で受け付ける"))
        if self._admin is not None:
            host, port = listeners[len(names)].getsockname()
            lines.append(
                tr(
                    t"{self._home.root} の承認画面を http://{host}:{port}/ で受け付ける",
                    t"（ブラウザでは {self._admin.origin} を開く）",
                )
            )
        return lines

    def _ports(
        self,
        kb: KnowledgeBase,
        fetches: Fetches,
        listeners: Sequence[socket.socket],
        token: str,
        public_token: str | None,
        config: uvicorn.Config,
    ) -> Any:
        """今の口と、公開口・承認画面（設定したもの）を、受けたポートで振り分ける 1 つのアプリにする。

        uvicorn には送信元の書き換え（`X-Forwarded-For` を client にする）をさせない。公開口と承認画面は書き換える
        前の相手を見て送信元を決めるため。今の口には、uvicorn と同じ書き換えをここで被せ、動きを変えない。

        Args:
            kb: 開いたナレッジベース。
            fetches: Web のページを取りに行くスレッドの入れ物。
            listeners: 今の口・公開口（あれば）・承認画面（あれば。127.0.0.1、::1）の順のソケット。
            token: 合言葉。
            public_token: 公開トークン。公開口を開かなければ None。
            config: uvicorn の設定。送信元の書き換えを切る。

        Returns:
            ASGI のアプリ。
        """
        private = http_app(
            private_mcp(kb, self._clock, fetches, events=self._events), self._allowed_hosts
        )
        ports = iter(listener.getsockname()[1] for listener in listeners)
        trusted = config.forwarded_allow_ips
        config.proxy_headers = False
        apps = {next(ports): ProxyHeadersMiddleware(_guard(private, token), trusted)}
        lifespans = [private]
        if self._public is not None and public_token is not None:
            from relkb.adapters.inbound.public import guard_public, public_http_app

            exposed = public_http_app(kb, self._clock, fetches, self._public)
            apps[next(ports)] = guard_public(exposed, public_token, self._public)
            lifespans.append(exposed)
        if self._admin is not None:
            from relkb.adapters.inbound.admin import admin_app

            apps[next(ports)] = admin_app(
                kb, self._admin, self._home.passkeys_file, self._clock, self._ticks
            )
        return by_port(apps, lifespans)

    def stop(self) -> None:
        """受け付けを止める（run が保存先を閉じて戻る）。起動の途中で呼んでもよい。"""
        self._stopping = True
        if self._uvicorn is not None:
            self._uvicorn.should_exit = True
