"""MCP でつながずに、ツールをコマンドから呼ぶ（`relkb tools` と `relkb call`）。

MCP のサーバーを置けない・つなげない機械で、エージェントがシェルのコマンドとして relkb を使うための口。
置き場が空いていれば、サーバーと同じ MCP のサーバー（build_mcp）を作り、fastmcp の Client でメモリ上につないで
呼ぶ（ADR 0027）。同じ置き場を relkb serve が開いていれば、その serve の今の口に HTTP でつないで呼ぶ（ADR 0040）。
どちらでも、入力の検査・断る文・返事・呼び出しの記録は、HTTP でつないだときと同じになる。
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import dataclass, field
from typing import Any

import httpx2
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from mcp.types import Implementation, TextContent, Tool

from relkb.adapters.home import AlreadyRunningError, Home, open_knowledge_base
from relkb.adapters.inbound.server import INSTRUCTIONS, MAX_BODY, Fetches, build_mcp
from relkb.adapters.outbound.fastembed_embedder import FastEmbedder
from relkb.application.services.replies import Clock, local_now
from relkb.i18n import tr

# 呼び出しの記録に残すエージェントの名前。シェルから呼ぶので、どのエージェントかは分からない
CLIENT = "relkb-cli"
# 保存先を開くときの知らせを書く、データの置き場の中のファイル
LOG = "call.log"
# `relkb tools` で案内文のあとに足す、CLI での使い方
USAGE = """\
この機械では MCP でつながず、コマンドで使う。
- ツールは `relkb call <ツール名> '<引数の JSON>'` で呼ぶ（引数が長いときは `-` を渡して標準入力から）。\
返事は標準出力、断られたら標準エラーに出て、終了コードが 1 になる。
- 案内文やツールの説明が指す skill://<名前>/SKILL.md は、`relkb skills <フォルダ>` でコピーした同じ名前のスキル。"""
# serve につなぐまでの締め切り（秒）。つないだあとの返事は待ち切る（fetch_doc は取得だけで 30 秒まで使う）
CONNECT_SECONDS = 30.0
# serve とつなぐ MCP の版。版を決めてつなぐと、server/discover で探らず、古い形の初期化（initialize）にも
# 切り替えない。古い形はセッションを作り、ツールの返事のあとに後始末の DELETE を送る（ADR 0040）。
# serve は同じ relkb の同じ依存なので、この版で答える
PROTOCOL = "2026-07-28"


class ServerCallError(Exception):
    """置き場を開いている serve に委ねたのに、返事を受け取れなかったときに送出する（文は人に見せる）。"""


class _NotSent(Exception):
    """serve につながらず、要求を何も送っていないとき（serve が止まる途中）。手元で開き直してよい。"""


def run[T](
    home: Home,
    embed_model: str | None,
    work: Callable[[Client[Any]], Awaitable[T]],
    clock: Clock = local_now,
) -> T:
    """置き場が空いていれば手元で開いて、serve が開いていればその serve につないで、work を流す。

    順は、ロックを待たずに取る → 取れれば手元で開く → 取れず serve のポートが書かれていれば serve につなぐ →
    書かれていない（import・merge・ほかの call が持っている）か、serve が止まる途中でつながらなければ、今までどおり
    ロックが空くのを待って手元で開く。serve が居なければ HTTP には触れず、合言葉も読まない。

    Args:
        home: データの置き場。
        embed_model: 埋め込みモデルの名前。None なら埋め込みを使わない（サーバーと同じ設定にする）。
            serve に委ねたときは、serve の設定が効く。
        work: つないだ Client を受け取って、ツールを呼ぶ処理。
        clock: 今の日時を返す関数。

    Returns:
        work の戻り値。

    Raises:
        ServerCallError: serve に断られたか、要求を送ったあとで返事を受け取れなかったとき（手元では開き直さない）。
        AlreadyRunningError: 待っても、ほかの relkb が置き場を使っているとき（Home.lock）。
        OSError: データの置き場や記録のファイルを作れない・書けないとき。
        StoreBehindError: 保存先が書き出しより古いか、書き出しの行が読めないとき。
        BackupError: relate の版が変わったのに、保存先の控えを取れないとき。
        StoreLockedError: ほかのプロセスが保存先を書き込み用に開いているとき。
        EmbedderError: 埋め込みモデルを読み込めないか、そろえる途中で計算に失敗したとき。
    """
    with ExitStack() as stack:
        try:
            stack.enter_context(home.lock(wait=False))
        except AlreadyRunningError:
            port = home.serving()
            if port is not None:
                try:
                    return asyncio.run(_through(home, port, work))
                except _NotSent:
                    pass
            stack.enter_context(home.lock())
        mcp = stack.enter_context(_opened(home, embed_model, clock))
        return asyncio.run(_with(Client(mcp, client_info=_INFO), work))


_INFO = Implementation(name=CLIENT, version="1")


async def _with[T](client: Client[Any], work: Callable[[Client[Any]], Awaitable[T]]) -> T:
    """Client をつないで work を流し、抜けるときに閉じる。

    Args:
        client: つなぐ前の Client。
        work: つないだ Client を受け取って、ツールを呼ぶ処理。

    Returns:
        work の戻り値。
    """
    async with client:
        return await work(client)


@dataclass
class _Exchange:
    """serve とのやり取りの控え。失敗したときに、どこまで進んで何を受けたかを見分ける（_failure）。"""

    # 受けた返事の HTTP の状態。mcp は 401 や 413 を同じ例外に包むので、断られた理由はここで見分ける
    statuses: list[int] = field(default_factory=list)
    # 送り出そうとした要求の JSON-RPC のメソッド。送る直前に足すので、つなげずに終わった要求も入る。
    # 読めなかったものは空の文字で足し、ツールの要求だったかもしれないものとして扱う（_failure）
    methods: list[str] = field(default_factory=list)


def _direct(exchange: _Exchange) -> Callable[..., httpx2.AsyncClient]:
    """置き場を開いている serve に直につなぐ httpx のクライアントの作り方を返す（StreamableHttpTransport に渡す）。

    環境変数のプロキシ（HTTP_PROXY など）を見ない。見ると 127.0.0.1 宛ての要求と合言葉がプロキシへ行く。
    締め切りはつなぐまでだけにし、返事は待ち切る（fastmcp の既定と同じ）。fastmcp が渡す follow_redirects は
    使わない（転送は mcp が同じ origin の中だけで追う）。

    Args:
        exchange: 送り出す要求のメソッドと、受けた返事の HTTP の状態を足していく控え。

    Returns:
        httpx のクライアントを作る関数。
    """

    async def sending(request: httpx2.Request) -> None:
        try:
            method = json.loads(request.content).get("method", "")
        except ValueError, AttributeError:
            method = ""
        exchange.methods.append(str(method))

    async def received(response: httpx2.Response) -> None:
        exchange.statuses.append(response.status_code)

    def create(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **_: object,
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            headers=headers,
            timeout=timeout or httpx2.Timeout(CONNECT_SECONDS, read=None),
            auth=auth,
            trust_env=False,
            event_hooks={"request": [sending], "response": [received]},
        )

    return create


async def _through[T](home: Home, port: int, work: Callable[[Client[Any]], Awaitable[T]]) -> T:
    """置き場を開いている serve の今の口に、合言葉を付けて HTTP でつなぎ、work を流す。

    Args:
        home: データの置き場（合言葉を読む）。
        port: serve がロックのファイルに書いた、今の口のポート。
        work: つないだ Client を受け取って、ツールを呼ぶ処理（describe か call）。

    Returns:
        work の戻り値。

    Raises:
        _NotSent: ツールの要求を送り出す前に TCP でつながらなかったとき（serve が止まる途中）。ツールは走っていない。
        ServerCallError: 合言葉が無いか、serve に断られたか（合言葉が違う・要求が大きすぎる）、ツールの一覧を
            取れなかったか、ツールの要求を送ったあとで返事を受け取れなかったとき。
    """
    token = home.existing_token()
    if token is None:
        raise ServerCallError(
            tr(
                "置き場を開いている relkb serve につなげない（合言葉のファイルが、serve の起動のあとで消されたか",
                "書き換えられた）。serve を起動し直す",
            )
        )
    exchange = _Exchange()
    transport = StreamableHttpTransport(
        f"http://127.0.0.1:{port}/mcp", auth=token, httpx_client_factory=_direct(exchange)
    )
    try:
        async with Client(transport, client_info=_INFO, mode=PROTOCOL) as client:
            return await work(client)
    except Exception as error:
        raise _failure(error, exchange) from None


def _failure(error: Exception, exchange: _Exchange) -> Exception:
    """置き場を開いている serve に委ねて失敗したときに送出する例外を、どこまで進んで何を受けたかで選ぶ。

    Args:
        error: 送出された例外。
        exchange: serve とのやり取りの控え。

    Returns:
        ツールの要求（tools/call）を送り出す前に TCP でつながらなかったなら _NotSent（手元で開き直して
        よい）。ほかは ServerCallError。ツールの要求を送り出そうとしたあとは、つながらなかったように見えても
        手元に戻らない（届いたかを CLI からは確かめられず、mcp は返事のあとにも一覧を取り直しうる）。
    """
    # 413 と 401 は、serve が本体を読む前に断る（_guard）ので、その要求は走っていない
    if 413 in exchange.statuses:
        return ServerCallError(
            tr(
                t"rejected: too_long\ntoo_long: serve に委ねたときの要求の本体は {MAX_BODY} バイトまで。値を分けて渡す"
            )
        )
    if 401 in exchange.statuses:
        return ServerCallError(
            tr("置き場を開いている relkb serve に、合言葉が違うと断られた。serve を起動し直す")
        )
    # 一覧（tools/list）のほかに送り出そうとしたものがあれば、ツールの要求が出たかもしれない
    if any(method != "tools/list" for method in exchange.methods):
        return ServerCallError(
            tr(
                "置き場を開いている relkb serve に要求を送ったあとで、返事を受け取れなかった。",
                "書き込むツールなら、通ったかを search や history で確かめてから呼び直す",
            )
        )
    if _caused_by(error, httpx2.ConnectError):
        return _NotSent()
    return ServerCallError(
        tr("置き場を開いている relkb serve につなげなかった。serve を起動し直す")
    )


def _caused_by(error: BaseException, kind: type[BaseException]) -> bool:
    """失敗の原因の鎖（__cause__ と __context__）に、kind の例外があるかを見る。

    Args:
        error: 送出された例外。
        kind: 探す例外の型。

    Returns:
        鎖のどこかに kind があれば真。
    """
    seen: BaseException | None = error
    while seen is not None:
        if isinstance(seen, kind):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


async def _listed(client: Client[Any]) -> list[Tool]:
    """ツールの一覧を、締め切りを付けて取る。

    serve に委ねたときは、これが serve に送る最初の要求になる。受け付けたまま答えない相手で止まり続けない
    ように、締め切りを付ける。

    Args:
        client: つないだ Client。

    Returns:
        ツールの一覧。

    Raises:
        TimeoutError: CONNECT_SECONDS 秒のうちに一覧が返らなかったとき。
    """
    async with asyncio.timeout(CONNECT_SECONDS):
        tools: list[Tool] = await client.list_tools()
    return tools


@contextmanager
def _opened(home: Home, embed_model: str | None, clock: Clock) -> Iterator[FastMCP]:
    """保存先を開いて、ツールを載せた MCP のサーバーを作る。データの置き場のロックは、呼ぶ側が持つ。

    Args:
        home: データの置き場。
        embed_model: 埋め込みモデルの名前。None なら埋め込みを使わない（サーバーと同じ設定にする）。
        clock: 今の日時を返す関数。

    保存先を開くときの知らせ（書き出し・控え・文書の数。データの置き場のパスを含む）は、標準エラーではなく
    置き場の LOG に、日時の行に続けて書く。エージェントに置き場の場所を教えて、ファイルを直接読みに行かせない。

    Yields:
        MCP のサーバー。抜けると保存先を閉じる。

    Raises:
        OSError: データの置き場や記録のファイルを作れない・書けないとき。
        StoreBehindError: 保存先が書き出しより古いか、書き出しの行が読めないとき。
        BackupError: relate の版が変わったのに、保存先の控えを取れないとき。
        StoreLockedError: ほかのプロセスが保存先を書き込み用に開いているとき。
        EmbedderError: 埋め込みモデルを読み込めないか、そろえる途中で計算に失敗したとき。
    """
    # 断った入力を fastmcp が WARNING で標準エラーに出す。断った文は返事として出すので、二重に出さない
    logging.getLogger("fastmcp").setLevel(logging.ERROR)
    with (home.root / LOG).open("a") as log, redirect_stderr(log):
        # ponytail: 1 回に 2 行ずつ伸び続ける。大きさが困るようになったら、開くたびに古い行を落とす
        print(f"--- {clock().isoformat(timespec='seconds')}", file=log)
        embedder = FastEmbedder(embed_model, home.root / "models") if embed_model else None
        kb = open_knowledge_base(home, clock, embedder)
    fetches = Fetches()
    try:
        yield build_mcp(kb, clock, fetches)
    finally:
        fetches.close()
        kb.close()


async def describe(client: Client[Any]) -> str:
    """案内文・CLI での使い方・ツールの一覧（名前・説明・引数の JSON Schema）を 1 枚の文にする。

    Args:
        client: つないだ Client。

    Returns:
        エージェントが最初に読む文。案内文はサーバーと同じ定数を使う（メモリ上でつないだ Client の初期化の
        返事にも、版を決めて serve につないだ Client にも載らない）。
    """
    parts = [tr(INSTRUCTIONS), tr(USAGE)]
    for tool in await _listed(client):
        schema = json.dumps(tool.input_schema, ensure_ascii=False)
        parts.append(tr(t"## {tool.name}\n{tool.description}\n引数の形: {schema}"))
    return "\n\n".join(parts) + "\n"


async def call(client: Client[Any], tool: str, arguments: Mapping[str, Any]) -> tuple[bool, str]:
    """ツールを 1 回呼ぶ。

    呼ぶ前にツールの一覧を取る。mcp は返事を出力の形で確かめるとき、呼んだ名前が一覧に無ければ返事のあとで
    取りに行く。serve が止まり始めていると、その要求は待ち受けを閉じたあとのポートへ合言葉を付けて出る
    （ADR 0040）。先に取れば、一覧にある名前を呼んだときは、返事のあとには何も送らない。

    Args:
        client: つないだ Client。
        tool: ツールの名前。
        arguments: 引数。

    Returns:
        （断られたか、返事の文）。無いツールの名前も、断られたものとして返す。
    """
    await _listed(client)
    result = await client.call_tool_mcp(tool, dict(arguments))
    text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
    return result.is_error, text
