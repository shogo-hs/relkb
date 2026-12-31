"""保存先を手元で開いて、ツールをコマンドから呼ぶ（`relkb tools` と `relkb call`）。

MCP のサーバーを置けない・つなげない機械で、エージェントがシェルのコマンドとして relkb を使うための口。
サーバーと同じ MCP のサーバー（build_mcp）を作り、fastmcp の Client でメモリ上につないで呼ぶ（ADR 0027）。
同じ置き場を relkb serve が開いていれば、その serve に委ねる（handover、ADR 0040）。どちらでも、入力の検査・断る文・
返事・呼び出しの記録は、HTTP でつないだときと同じになる。
"""

import asyncio
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, redirect_stderr
from typing import Any

from fastmcp import Client, FastMCP
from mcp.types import Implementation, TextContent

from relkb.adapters.home import Home, open_knowledge_base
from relkb.adapters.inbound.handover import CLIENT, describe, hand_over
from relkb.adapters.inbound.server import Fetches, build_mcp
from relkb.adapters.outbound.fastembed_embedder import FastEmbedder
from relkb.application.services.replies import Clock, local_now

# 保存先を開くときの知らせを書く、データの置き場の中のファイル
LOG = "call.log"


def run(
    home: Home,
    embed_model: str | None,
    tool: str | None,
    arguments: Mapping[str, Any],
    clock: Clock = local_now,
) -> tuple[bool, str]:
    """置き場のロックを取って手元で開き、ツールを 1 回呼ぶ。

    ほかの relkb が置き場を使っていれば、空くのを待つ。待つあいだに serve が受け付けを始めれば、その serve に委ねる
    （serve は止まるまでロックを放さないので、起動の途中に呼ばれると、空くのだけを待っても通らない）。

    Args:
        home: データの置き場。
        embed_model: 埋め込みモデルの名前。None なら埋め込みを使わない（サーバーと同じ設定にする）。
            serve に委ねたときは、serve の設定が効く。
        tool: ツールの名前。None なら、案内文とツールの一覧を求める。
        arguments: ツールの引数。
        clock: 今の日時を返す関数。

    Returns:
        （断られたか、返事の文）。無いツールの名前も、断られたものとして返す。

    Raises:
        ServerCallError: serve に委ねて、断られたか、返事を受け取れなかったとき（手元では開き直さない）。
        AlreadyRunningError: 待っても、ほかの relkb が置き場を使っているとき（Home.lock）。
        OSError: データの置き場や記録のファイルを作れない・書けないとき。
        StoreBehindError: 保存先が書き出しより古いか、書き出しの行が読めないとき。
        BackupError: relate の版が変わったのに、保存先の控えを取れないとき。
        StoreLockedError: ほかのプロセスが保存先を書き込み用に開いているとき。
        EmbedderError: 埋め込みモデルを読み込めないか、そろえる途中で計算に失敗したとき。
    """
    replies: list[tuple[bool, str]] = []

    def served() -> bool:
        reply = hand_over(home, tool, arguments)
        if reply is not None:
            replies.append(reply)
        return reply is not None

    with home.lock(served=served) as locked:
        if not locked:
            return replies[0]
        with _opened(home, embed_model, clock) as mcp:
            return asyncio.run(_call(mcp, tool, arguments))


async def _call(mcp: FastMCP, tool: str | None, arguments: Mapping[str, Any]) -> tuple[bool, str]:
    """メモリ上でつないで、ツールを 1 回呼ぶ。

    Args:
        mcp: 手元で開いた MCP のサーバー。
        tool: ツールの名前。None なら、案内文とツールの一覧を求める。
        arguments: ツールの引数。

    Returns:
        （断られたか、返事の文）。
    """
    async with Client(mcp, client_info=Implementation(name=CLIENT, version="1")) as client:
        if tool is None:
            tools = await client.list_tools()
            return False, describe(
                (each.name, each.description, each.input_schema) for each in tools
            )
        result = await client.call_tool_mcp(tool, dict(arguments))
    text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
    return result.is_error, text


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
