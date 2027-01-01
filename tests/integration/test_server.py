import asyncio
import hashlib
import http.client
import importlib.metadata
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import relate
from fastmcp import Client
from fastmcp.resources import ResourceContent, ResourceResult
from fastmcp.skills import SkillsClientExtension
from mcp.shared.exceptions import MCPError
from mcp.types import Implementation
from starlette.applications import Starlette

from relkb.adapters.home import Home
from relkb.adapters.inbound.cli import allowed_hosts, main, parse_port
from relkb.adapters.inbound.server import (
    DRAIN_BYTES,
    INSTRUCTIONS,
    SHUTDOWN_SECONDS,
    SKILLS,
    Server,
    _drain,
    _guard,
    _refuse_too_long,
    by_port,
    client_name,
    input_problems,
    version,
)
from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.adapters.outbound.relate_store import VERSION, RelateStore
from relkb.application.use_cases.search import SearchClaims
from relkb.domain.entities.operations import NewOp, NewRun
from relkb.domain.entities.records import Call
from relkb.domain.services.rules import Problem
from relkb.ports.outbound.page_fetcher import PageFetcher

from .conftest import SOURCE, FakeClock, content
from .test_claude_code_record import result as record_result
from .test_claude_code_record import use as record_use
from .test_claude_code_record import write as write_record

# サーバーが止まらなくなる変異でも、テストが終わるように
WAIT = 30
# 入力から欄を外す印（None は null として渡す）
DROP = object()


def free_port() -> int:
    # 決まったポートを使うと、同じ機械で常駐している本物のサーバーと当たる
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(condition: Any) -> None:
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, "時間内にそうならなかった"
        time.sleep(0.05)


@dataclass
class Running:
    url: str
    token: str
    port: int
    server: Server | None = None
    thread: threading.Thread | None = None

    def stop(self) -> float:
        """止めて、止まるまでの秒数を返す。"""
        assert self.server is not None
        assert self.thread is not None
        begun = time.monotonic()
        self.server.stop()
        self.thread.join(WAIT)
        assert not self.thread.is_alive()
        return time.monotonic() - begun


def start(
    home: Home, clock: FakeClock, hosts: tuple[str, ...] = (), fetcher: PageFetcher | None = None
) -> Running:
    # ポート 0 で、空いているポートを取らせる（決まったポートだと、常駐している本物と当たる）
    server = Server(home, 0, clock, allowed_hosts=hosts, fetcher=fetcher)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_until(lambda: server.started or not thread.is_alive())
    assert server.started
    assert server.address is not None
    port = server.address[1]
    return Running(f"http://127.0.0.1:{port}/mcp", home.token(), port, server, thread)


@pytest.fixture
def running(home: Home, clock: FakeClock) -> Iterator[Running]:
    handle = start(home, clock)
    yield handle
    if handle.thread is not None and handle.thread.is_alive():
        handle.stop()


def call(
    running: Running, tool: str, arguments: dict[str, Any], name: str = "claude-code"
) -> tuple[bool, str]:
    async def run() -> tuple[bool, str]:
        info = Implementation(name=name, version="1")
        async with Client(running.url, auth=running.token, client_info=info) as client:
            result = await client.call_tool_mcp(tool, arguments)
        # 返事は文だけ。同じ中身の structuredContent を付けて、読む量を倍にしない
        assert result.structured_content is None
        (text,) = [block.text for block in result.content]
        return result.is_error, text

    return asyncio.run(run())


def schema(running: Running, tool: str) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        async with Client(running.url, auth=running.token) as client:
            found: dict[str, Any] = {t.name: t.inputSchema for t in await client.list_tools()}[tool]
            return found

    return asyncio.run(run())


def calls(home: Home) -> list[Call]:
    # サーバーが動いている横でも、読み取り専用なら開ける
    store = RelateStore(home.store, read_only=True)
    try:
        return list(store.snapshot(with_calls=True).calls)
    finally:
        store.close()


def post(running: Running, headers: dict[str, str], body: bytes = b"{}") -> tuple[int, str]:
    base = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    request = urllib.request.Request(  # noqa: S310
        running.url, data=body, headers={**base, **headers}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=WAIT) as response:  # noqa: S310
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_the_flow_goes_through_the_server(running: Running) -> None:
    fact = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30}
    first = call(
        running,
        "remember",
        {
            **fact,
            "text": "relate の最新の安定版は 1.0.1",
            "valid_from": "2026-11-12",
            "about": [{"name": "relate", "definition": "プロセスの中で動くグラフ DB"}],
        },
    )
    assert first == (False, "c1 を覚えた")
    error, found = call(running, "search", {"query": "relate の版"})
    assert error is False
    assert content(found)[0] == "c1 [事実] relate の最新の安定版は 1.0.1"
    rechecked = call(running, "recheck", {"id": "c1", "source": SOURCE})
    assert rechecked == (False, "c1 を再確認した（確かめた日 2026-11-25。次の期限 2026-12-25）")
    replaced = call(
        running,
        "remember",
        {
            **fact,
            "text": "relate の最新の安定版は 1.2.0",
            "about": ["relate"],
            "replaces": "c1",
            "replace_reason": "1.2.0 が出た",
            "valid_from": "2026-11-20",
        },
    )
    assert replaced == (False, "c2 を覚えた\nc1 を閉じて置き換えた")
    error, history = call(running, "history", {"id": "c2"})
    assert error is False
    assert content(history)[-2:] == [
        "     c2 2026-11-20〜 relate の最新の安定版は 1.2.0",
        "     c1 2026-11-12〜2026-11-20 relate の最新の安定版は 1.0.1"
        "（閉じた 2026-11-25T12:00:00Z。理由: 1.2.0 が出た）",
    ]
    retired = call(running, "retire", {"id": "c2", "reason": "版を追うのをやめた"})
    assert retired == (False, "c2 を閉じた（2026-11-25 から正しくない）")
    rejected = call(running, "retire", {"id": "c2", "reason": "もう一度"})
    assert rejected[0] is True
    assert rejected[1].splitlines()[0] == "rejected: already_closed"


def test_the_server_reports_the_relkb_version(running: Running) -> None:
    async def run() -> str:
        async with Client(running.url, auth=running.token) as client:
            # 新しい接続の形（server/discover）では initialize_result が無いので、server_info を読む
            info = client.server_info
            assert info is not None
            return str(info.version)

    assert asyncio.run(run()) == importlib.metadata.version("relkb") != ""


def test_alias_goes_through_the_server(running: Running) -> None:
    fact = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30}
    relate = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}
    call(running, "remember", {**fact, "text": "保存先はフォルダの形にする", "about": [relate]})

    error, unknown = call(running, "remember", {**fact, "text": "版の話", "about": ["Relate DB"]})
    assert error is True
    assert content(unknown) == ["対象: relate（e1）= プロセスの中で動くグラフ DB"]
    alias = {"name": "Relate DB", "alias_of": "e1"}
    error, added = call(running, "remember", {**fact, "text": "版の話", "about": [alias]})
    assert error is False
    assert content(added) == ["e1（relate）に別名 Relate DB を足した"]
    error, found = call(running, "search", {"query": "Relate DB"})
    assert content(found)[-1] == "対象: relate（e1）= プロセスの中で動くグラフ DB。別名: Relate DB"


def test_every_input_reaches_the_tool(running: Running) -> None:
    # サーバーの入口は、受け取った入力をそのまま渡し、省いた入力には説明文の既定を入れる
    fact = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30}
    call(running, "remember", {**fact, "text": "担当は佐藤さん"})
    call(running, "remember", {**fact, "text": "締めは月末にする", "valid_from": "2026-11-20"})
    based = {"claim": "c1", "effect": "担当を決めた"}
    decided = {**fact, "kind": "decision", "text": "佐藤さんに頼む", "based_on": [based]}
    assert call(running, "remember", decided)[1].startswith("c3 を覚えた")
    # 似た主張（c1）を distinct_from で通し、c2 を最初から誤りだったとして置き換える
    similar = {**fact, "text": "担当は佐藤さんと鈴木さん", "distinct_from": ["c1"]}
    assert call(running, "remember", similar)[1].startswith("c4 を覚えた")
    replaced = {
        **fact,
        "text": "締めは 20 日",
        "replaces": "c2",
        "replace_reason": "誤りだった",
        "valid_from": "2026-11-25",
        "was_wrong": True,
    }
    assert call(running, "remember", replaced)[1].startswith("c5 を覚えた")

    def found(arguments: dict[str, Any]) -> list[str]:
        error, text = call(running, "search", arguments)
        assert error is False
        return [line.split()[0] for line in content(text) if re.match(r"c\d+ ", line)]

    assert found({"query": "佐藤", "kind": "decision"}) == ["c3"]
    assert len(found({"query": "佐藤 締め", "limit": 1})) == 1
    assert found({"query": "佐藤", "offset": 2}) == [found({"query": "佐藤"})[2]]
    assert "c2" not in found({"query": "締め"})
    assert "c2" in found({"query": "締め", "include_closed": True})
    _, history = call(running, "history", {"id": "c3"})
    assert "範囲 common" in history
    assert "c1" in history
    _, old = call(running, "history", {"id": "c2"})
    # 最初から誤りなら、正しかった期間が空になる（valid_to が valid_from と同じ日）
    assert "2026-11-20〜2026-11-20" in old


def test_every_doc_input_reaches_the_tool(running: Running, home: Home) -> None:
    error, text = call(running, "write_doc", {"title": "まとめ", "body": "一\n二\n三"})
    assert error is False
    assert text.startswith("doc:d1 を置いた（まとめ・3 行・版 1）")
    given = {"title": "資料", "body": "原文の本文", "origin": "渡された資料"}
    assert call(running, "write_doc", given)[1].startswith("doc:d2 を置いた（原文・1 行）")

    _, first = call(running, "read_doc", {"doc": "doc:d1"})
    assert [line for line in content(first) if "\t" in line] == ["1\t一", "2\t二", "3\t三"]
    _, rest = call(running, "read_doc", {"doc": "d1", "from_line": 3})
    assert [line for line in content(rest) if "\t" in line] == ["3\t三"]
    long = "\n".join(f"行{n}" for n in range(1, 41))
    call(running, "write_doc", {"title": "長い", "body": long})
    _, found = call(running, "read_doc", {"doc": "d3", "find": "行40"})
    numbers = [line.split("\t")[0] for line in content(found) if "\t" in line]
    assert (numbers[0], numbers[-1]) == ("20", "40")
    _, middle = call(running, "read_doc", {"doc": "d3", "from_line": 40, "from_char": 2})
    assert [line for line in content(middle) if "\t" in line] == ["40\t…40（2〜3 字目。全 3 字）"]
    _, source = call(running, "read_doc", {"doc": "渡された資料"})
    assert content(source)[0] == "doc:d2 [原文] 資料"
    # edit_doc の old・new・append は、そのまま届く
    edit = {"doc": "doc:d1", "old": "二", "new": "弐", "rev": 1}
    error, edited = call(running, "edit_doc", edit)
    assert error is False
    assert edited.startswith("doc:d1 を書き換えた（版 2。2〜2 行目。全 3 行）")
    assert call(running, "edit_doc", edit)[1].startswith("rejected: rev_mismatch")
    error, _ = call(running, "edit_doc", {"doc": "d1", "new": "四", "append": True})
    assert error is False
    assert (home.docs / "d1.md").read_text(encoding="utf-8").endswith("\n一\n弐\n三\n四")
    quote = {"locator": "doc:d2", "quote": "原文の本文"}
    remembered = {"kind": "fact", "sources": [quote], "recheck_days": 30, "text": "担当は佐藤さん"}
    assert call(running, "remember", remembered)[0] is True
    long_quote = {"title": "資料2", "body": "担当は東京の佐藤さんだ", "origin": "資料 2"}
    call(running, "write_doc", long_quote)
    remembered["sources"] = [{"locator": "doc:d4", "quote": "担当は東京の佐藤さん"}]
    assert call(running, "remember", remembered) == (False, "c1 を覚えた")
    _, by_claim = call(running, "read_doc", {"claim": "c1"})
    assert content(by_claim)[-1] == "1\t担当は東京の佐藤さんだ"
    assert [(c.client, c.tool, c.query, c.outcome) for c in calls(home)] == [
        ("claude-code", "write_doc", "まとめ", "ok"),
        ("claude-code", "write_doc", "資料", "ok"),
        ("claude-code", "read_doc", "doc:d1", "ok"),
        ("claude-code", "read_doc", "d1", "ok"),
        ("claude-code", "write_doc", "長い", "ok"),
        ("claude-code", "read_doc", "d3", "ok"),
        ("claude-code", "read_doc", "d3", "ok"),
        ("claude-code", "read_doc", "渡された資料", "ok"),
        ("claude-code", "edit_doc", "doc:d1", "ok"),
        ("claude-code", "edit_doc", "doc:d1", "rev_mismatch"),
        ("claude-code", "edit_doc", "d1", "ok"),
        ("claude-code", "remember", "担当は佐藤さん", "quote_not_found"),
        ("claude-code", "write_doc", "資料2", "ok"),
        ("claude-code", "remember", None, "ok"),
        ("claude-code", "read_doc", "c1", "ok"),
    ]
    assert calls(home)[-1].returned == (1,)


def test_bad_doc_input_records_the_title_and_the_doc(running: Running, home: Home) -> None:
    call(running, "write_doc", {"title": "題", "body": 1})
    call(running, "read_doc", {"doc": "d1", "find": 2})
    call(running, "read_doc", {"claim": "c4", "find": 2})
    call(running, "edit_doc", {"doc": "d1", "new": 3})

    assert [(c.tool, c.query, c.outcome) for c in calls(home)] == [
        ("write_doc", "題", "bad_value"),
        ("read_doc", "d1", "bad_value"),
        ("read_doc", "c4", "bad_value"),
        ("edit_doc", "d1", "bad_value"),
    ]


def test_read_and_query_work_beside_the_running_server(
    utc_machine: None, running: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    remembered = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30, "text": "担当は佐藤さん"}
    assert call(running, "remember", remembered) == (False, "c1 を覚えた")
    capsys.readouterr()

    assert main(["read"]) == 0
    assert (
        "- c1 [事実] 担当は佐藤さん（2026-11-25〜（記録した日と同じ。実際の開始日とは限らない） / 出所: docs/handbook.md）"
        in (capsys.readouterr().out)
    )
    assert main(["query", "MATCH (c:Claim) RETURN c.id AS id"]) == 0
    assert capsys.readouterr().out == '{"id": 1}\n'
    assert main(["query", "MATCH (c:Claim) SET c.text = '書き換えた'"]) == 1
    assert "WriteOnReadOnlyAccessDatabase" in capsys.readouterr().err
    # サーバーは、読むコマンドのあとも書ける
    assert call(running, "retire", {"id": "c1", "reason": "異動した"})[0] is False


def test_the_agent_name_goes_into_the_call_log(running: Running, home: Home) -> None:
    call(running, "search", {"query": "relate"}, name="claude-code")
    call(running, "search", {"query": "relate"}, name="")
    # 改行を空白にし、前後の空白を落とす。空になったら unknown
    call(running, "search", {"query": "relate"}, name=" claude\ncode ")
    call(running, "search", {"query": "relate"}, name=" \n ")
    assert [(c.client, c.tool, c.query) for c in calls(home)] == [
        ("claude-code", "search", "relate"),
        ("unknown", "search", "relate"),
        ("claude code", "search", "relate"),
        ("unknown", "search", "relate"),
    ]


def test_every_tool_records_the_agent_and_retire_gets_its_inputs(
    running: Running, home: Home
) -> None:
    fact = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30, "valid_from": "2026-11-20"}
    for arguments in [
        {**fact, "text": "担当は佐藤さん"},
        {**fact, "text": "締めは月末にする"},
    ]:
        assert call(running, "remember", arguments, name="kb-test")[0] is False
    steps: list[tuple[str, dict[str, Any]]] = [
        ("search", {"query": "佐藤"}),
        ("recheck", {"id": "c1", "source": {**SOURCE, "at": "2026-11-24"}}),
        # 正しくなくなった日と、最初から誤りだったことは、そのまま retire に届く
        ("retire", {"id": "c1", "reason": "担当が替わった", "valid_to": "2026-11-24"}),
        ("retire", {"id": "c2", "reason": "誤りだった", "was_wrong": True}),
        ("propose_disposal", {"claims": ["c2"], "reason": "誤登録"}),
    ]
    for tool, arguments in steps:
        assert call(running, tool, arguments, name="kb-test")[0] is False, tool
    _, first = call(running, "history", {"id": "c1"}, name="kb-test")
    _, second = call(running, "history", {"id": "c2"}, name="kb-test")
    assert "2026-11-20〜2026-11-24" in first
    # 最初から誤りなら、正しかった期間が空になる（valid_to が valid_from と同じ日）
    assert "2026-11-20〜2026-11-20" in second
    # どのツールも、つないできたエージェントの名前を記録に残す
    logged = [(c.client, c.tool) for c in calls(home)]
    assert logged == [
        ("kb-test", tool)
        for tool in [
            "remember",
            "remember",
            "search",
            "recheck",
            "retire",
            "retire",
            "propose_disposal",
            "history",
            "history",
        ]
    ]


class _NoSession:
    @property
    def session(self) -> object:
        raise RuntimeError("no session")


def test_the_server_tells_the_agent_to_search_first(running: Running) -> None:
    async def run() -> tuple[str | None, list[str]]:
        async with Client(running.url, auth=running.token) as client:
            return client.instructions, sorted(tool.name for tool in await client.list_tools())

    instructions, tools = asyncio.run(run())
    assert (instructions or "").startswith(INSTRUCTIONS)
    assert tools == [
        "decide_procedure",
        "edit_doc",
        "fetch_doc",
        "history",
        "ingest_run",
        "propose_disposal",
        "read_doc",
        "read_ops",
        "recheck",
        "remember",
        "retire",
        "search",
        "share_procedure",
        "write_doc",
        "write_procedure",
    ]
    # 保存を促す文は書かない（どこに覚えさせるかは利用者が決める）
    assert [word for word in ("覚える", "保存", "remember") if word in INSTRUCTIONS] == []


def test_the_server_offers_the_skills_and_points_to_them(running: Running, home: Home) -> None:
    async def run() -> tuple[list[Any], dict[str, str]]:
        info = Implementation(name="claude-code", version="1")
        client = Client(
            running.url, auth=running.token, extensions=[SkillsClientExtension()], client_info=info
        )
        async with client:
            skills = await client.list_skills()
            texts = {}
            for skill in skills:
                (block,) = await client.read_resource(skill.uri)
                texts[skill.frontmatter.name] = getattr(block, "text", "")
            # ファイルの一覧（目録）を読んでも残らない。% で書き換えた場所で読んでも同じ
            await client.read_resource("skill://writing-claims/_manifest")
            await client.read_resource("skill://writing-claims/%5Fmanifest")
            return skills, texts

    skills, texts = asyncio.run(run())
    names = ["keeping-documents", "migrating-documents", "recording-operations", "writing-claims"]
    assert sorted((str(skill.uri), skill.frontmatter.name) for skill in skills) == [
        (f"skill://{name}/SKILL.md", name) for name in names
    ]
    for skill in skills:
        main = SKILLS / "ja" / skill.frontmatter.name / "SKILL.md"
        # 配るのは SKILL.md だけで、読んだ中身はフォルダの中身と同じ
        assert [(str(file.uri), file.size) for file in skill.resources] == [
            (str(skill.uri), len(main.read_bytes()))
        ]
        assert texts[skill.frontmatter.name] == main.read_text()
        # 案内文が、配っているスキルの場所を指す（場所を変えたら案内文も直す）
        assert str(skill.uri) in INSTRUCTIONS
    # 読み出しは、読んだ順に、場所と中身の版（ファイルの sha256 の先頭 12 桁）で記録に残る。
    # 目録を取る（list_skills）だけでは残らない
    assert [(c.client, c.tool, c.query, c.outcome) for c in calls(home)] == [
        (
            "claude-code",
            "read_resource",
            f"{skill.uri}@sha256:{_sha(SKILLS / 'ja' / skill.frontmatter.name / 'SKILL.md')}",
            "ok",
        )
        for skill in skills
    ]


def test_the_server_says_how_to_open_its_skills(
    running: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    async def run() -> str:
        async with Client(running.url, auth=running.token) as client:
            return client.instructions or ""

    # 場所だけを書くと、エージェントは自分のスキルとして呼び、「無い」と返って読まずに書く
    instructions = asyncio.run(run())
    lines = [line for line in instructions.splitlines() if "MCP のリソース" in line]
    assert [line.split("。")[0] for line in lines] == [
        "- skill:// で始まる場所は、このサーバーが MCP のリソースとして配る手引き"
    ]
    assert "ReadMcpResourceTool" in lines[0]
    # コマンドで使う相手は MCP のリソースを読めないので、コピーしたスキルだけを案内する
    assert main(["tools"]) == 0
    out = capsys.readouterr().out
    assert "ReadMcpResourceTool" not in out
    assert "あなたのスキルの置き場（.claude/skills など）にある" in out


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def test_reading_what_is_not_served_is_logged(running: Running, home: Home) -> None:
    async def run() -> None:
        info = Implementation(name="claude-code", version="1")
        async with Client(running.url, auth=running.token, client_info=info) as client:
            for uri in ("skill://writing-claim/SKILL.md", "skill://writing-claim/_manifest"):
                with pytest.raises(MCPError):
                    await client.read_resource(uri)

    asyncio.run(run())
    # 名前を間違えて読めなかった読み出しも、版を付けずに残す（目録でも同じ）
    assert [(c.client, c.tool, c.query, c.outcome) for c in calls(home)] == [
        ("claude-code", "read_resource", "skill://writing-claim/SKILL.md", "not_found"),
        ("claude-code", "read_resource", "skill://writing-claim/_manifest", "not_found"),
    ]


def test_version_covers_every_part_of_what_was_read() -> None:
    text, data = "本文", bytes([0, 255])
    result = ResourceResult([ResourceContent(text), ResourceContent(data)])
    expected = hashlib.sha256(text.encode() + data).hexdigest()[:12]
    assert version(result) == f"sha256:{expected}"


def test_client_name_is_unknown_without_a_context() -> None:
    assert client_name(None) == "unknown"
    assert client_name(_NoSession()) == "unknown"  # type: ignore[arg-type]


class _GoneServer:
    """名乗りは取れるが、サーバー（ctx.fastmcp）がもう無い文脈。"""

    session = SimpleNamespace(
        client_params=SimpleNamespace(client_info=SimpleNamespace(name="claude-code"))
    )

    @property
    def fastmcp(self) -> object:
        raise RuntimeError("gone")


def test_client_name_without_the_server_is_not_public() -> None:
    assert client_name(_GoneServer()) == "claude-code"  # type: ignore[arg-type]


def test_by_port_starts_and_stops_every_lifespan_in_order() -> None:
    seen: list[str] = []

    def app(name: str) -> Starlette:
        @asynccontextmanager
        async def lifespan(_: Starlette) -> AsyncIterator[None]:
            seen.append(f"start {name}")
            yield
            seen.append(f"stop {name}")

        return Starlette(lifespan=lifespan)

    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return next(messages)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(by_port({}, [app("a"), app("b")])({"type": "lifespan"}, receive, send))
    assert seen == ["start a", "start b", "stop b", "stop a"]
    assert sent == [{"type": "lifespan.startup.complete"}, {"type": "lifespan.shutdown.complete"}]


def test_by_port_reports_a_failed_start() -> None:
    @asynccontextmanager
    async def broken(_: Starlette) -> AsyncIterator[None]:
        raise RuntimeError("boom")
        yield

    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "lifespan.startup"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    dispatch = by_port({}, [Starlette(lifespan=broken)])
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(dispatch({"type": "lifespan"}, receive, send))
    # uvicorn は startup.failed を受けて止まる（違う形だと、止まらずに受け付けを始める）
    assert sent == [{"type": "lifespan.startup.failed", "message": "boom"}]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            {"type": "missing_argument", "loc": ("sources",)},
            Problem("no_source", "sources を渡す（省けない）"),
        ),
        (
            {"type": "missing_argument", "loc": ("source",)},
            Problem("no_source", "source を渡す（省けない）"),
        ),
        (
            {"type": "missing_argument", "loc": ("reason",)},
            Problem("no_reason", "reason を渡す（省けない）"),
        ),
        (
            {"type": "missing_argument", "loc": ("query",)},
            Problem("empty_query", "query を渡す（省けない）"),
        ),
        (
            {"type": "missing_argument", "loc": ("id",)},
            Problem("bad_value", "id を渡す（省けない）"),
        ),
        (
            {"type": "unexpected_keyword_argument", "loc": ("limt",)},
            Problem("bad_value", "limt という入力は無い。名前を確かめる"),
        ),
        ({"type": "int_type", "loc": ("limit",)}, Problem("bad_value", "limit の形が違う（整数）")),
        (
            {"type": "extra_forbidden", "loc": ("sources", 0, "qoute"), "msg": "Extra inputs"},
            Problem("bad_value", "sources.0.qoute という入力は無い。名前を確かめる"),
        ),
        (
            {"type": "literal_error", "loc": ("limit",), "msg": "Input should be"},
            Problem("bad_value", "limit の形が違う（ツールの入力の説明にある形）"),
        ),
        # 省けない入力の null は、渡さなかったのと同じ
        (
            {"type": "string_type", "loc": ("query",), "input": None},
            Problem("empty_query", "query を渡す（省けない）"),
        ),
        (
            {"type": "string_type", "loc": ("text",), "input": None},
            Problem("bad_value", "text を渡す（省けない）"),
        ),
        # 省ける入力の null は、省くか値を渡すよう求める
        (
            {"type": "int_type", "loc": ("limit",), "input": None},
            Problem("bad_value", "limit に null は渡さない。省くか、値を渡す"),
        ),
        (
            {"type": "string_type", "loc": ("sources", 0, "quote"), "input": None},
            Problem("bad_value", "sources.0.quote の形が違う（文字列）"),
        ),
        # about の要素は、候補（文字列・対象）ごとのエラーを 1 件にまとめる
        (
            {"type": "string_type", "loc": ("about", 2, "str")},
            Problem(
                "bad_value", "about.2 の形が違う（文字列か {name, definition} か {name, alias_of}）"
            ),
        ),
        (
            {"type": "extra_forbidden", "loc": ("about", 2, "NewEntity", "nmae")},
            Problem(
                "bad_value", "about.2 の形が違う（文字列か {name, definition} か {name, alias_of}）"
            ),
        ),
        (
            {"type": "string_type", "loc": ("about", 0)},
            Problem("bad_value", "about.0 の形が違う（文字列）"),
        ),
        (
            {"type": "list_type", "loc": ("about",)},
            Problem("bad_value", "about の形が違う（リスト）"),
        ),
        # 受け取った名前は、改行を空白にして 100 字に切る
        (
            {"type": "unexpected_keyword_argument", "loc": ("a\nb" + "x" * 200,)},
            Problem("bad_value", "a b" + "x" * 97 + "… という入力は無い。名前を確かめる"),
        ),
    ],
)
def test_input_problems_name_the_reason_and_the_field(
    error: dict[str, Any], expected: Problem
) -> None:
    assert input_problems([{"msg": "", **error}]) == [expected]


def test_input_problems_merge_the_same_problem() -> None:
    errors: list[dict[str, Any]] = [
        {"type": "string_type", "loc": ("about", 0, "str"), "msg": ""},
        {"type": "extra_forbidden", "loc": ("about", 0, "NewEntity", "x"), "msg": ""},
        {"type": "int_type", "loc": ("limit",), "msg": ""},
    ]
    assert input_problems(errors) == [
        Problem(
            "bad_value", "about.0 の形が違う（文字列か {name, definition} か {name, alias_of}）"
        ),
        Problem("bad_value", "limit の形が違う（整数）"),
    ]


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        # 緩い変換（"30" を 30 に、true を 1 に）はしない
        ("remember", {"recheck_days": "30"}, "bad_value"),
        ("remember", {"recheck_days": True}, "bad_value"),
        ("search", {"query": "relate", "limit": "8"}, "bad_value"),
        ("search", {"query": 5}, "bad_value"),
        # 知らない名前の入力は、捨てずに断る（捨てると、根拠なしの主張として成功してしまう）
        ("remember", {"basedon": [{"claim": "c1", "effect": "効いた"}]}, "bad_value"),
        ("remember", {"sources": [{**SOURCE, "qoute": "綴りの誤り"}]}, "bad_value"),
        ("search", {"query": "relate", "limt": 3}, "bad_value"),
        ("remember", {"about": [5]}, "bad_value"),
        ("remember", {"about": [{"name": "x", "definition": "y", "alias_of": "e1"}]}, "bad_value"),
        ("remember", {"about": [{"name": "x", "alias_of": 1}]}, "bad_value"),
        ("remember", {"about": [{"name": "x", "alias_of": "e1", "extra": "z"}]}, "bad_value"),
        # 必須の入力が無いときは、今ある理由の名前で断る。null も、無いのと同じ
        ("remember", {"sources": DROP}, "no_source"),
        ("remember", {"sources": None}, "no_source"),
        ("remember", {"text": DROP}, "bad_value"),
        ("remember", {"kind": None}, "bad_value"),
        ("recheck", {"id": "c1"}, "no_source"),
        ("recheck", {"id": "c1", "source": None}, "no_source"),
        ("retire", {"id": "c1"}, "no_reason"),
        ("retire", {"id": "c1", "reason": None}, "no_reason"),
        ("search", {}, "empty_query"),
        ("search", {"query": None}, "empty_query"),
        ("history", {}, "bad_value"),
        ("search", {"query": "relate", "limit": None}, "bad_value"),
        ("search", {"query": "relate", "include_closed": None}, "bad_value"),
        ("remember", {"scope": None}, "bad_value"),
        ("retire", {"id": "c1", "reason": "r", "was_wrong": None}, "bad_value"),
        ("write_doc", {"body": "本文"}, "bad_value"),
        ("write_doc", {"title": None, "body": "本文"}, "bad_value"),
        ("write_doc", {"title": "題", "body": "本文", "origin": 3}, "bad_value"),
        ("read_doc", {"doc": None}, "bad_value"),
        ("read_doc", {"doc": "d1", "from_line": "1"}, "bad_value"),
        ("read_doc", {"doc": "d1", "from_char": "1"}, "bad_value"),
        ("edit_doc", {"doc": "d1"}, "bad_value"),
        ("edit_doc", {"doc": "d1", "new": None, "append": True}, "bad_value"),
        ("edit_doc", {"doc": "d1", "new": "x", "append": "yes"}, "bad_value"),
        ("edit_doc", {"doc": "d1", "new": "x", "old": "y", "rev": "1"}, "bad_value"),
    ],
)
def test_malformed_input_is_rejected_and_logged(
    running: Running, home: Home, tool: str, arguments: dict[str, Any], expected: str
) -> None:
    if tool == "remember":
        base = {"text": "本文", "kind": "fact", "sources": [SOURCE], "recheck_days": 30}
        arguments = {k: v for k, v in {**base, **arguments}.items() if v is not DROP}
    error, text = call(running, tool, arguments)
    assert error is True
    lines = text.splitlines()
    assert lines[0] == f"rejected: {expected}"
    # 理由ごとに、どの欄をどう直すかを書く
    assert lines[1].startswith(f"{expected}: ")
    assert len(lines[1]) > len(expected) + 2
    (logged,) = calls(home)
    assert (logged.client, logged.tool, logged.outcome) == ("claude-code", tool, expected)
    assert logged.wrote == ()
    assert calls(home)[0].at == "2026-11-25T12:00:00Z"


def test_several_bad_inputs_are_returned_together(running: Running) -> None:
    error, text = call(running, "recheck", {"id": 12})
    assert error is True
    lines = text.splitlines()
    assert lines[0] == "rejected: bad_value,no_source"
    assert lines[1].startswith("bad_value: id の形が違う")
    assert lines[2].startswith("no_source: source を渡す")


def test_a_rejected_remember_logs_the_text_it_tried(running: Running, home: Home) -> None:
    base = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30}
    # 枠組みの検査で断ったとき・ユースケースが断ったとき・覚えたとき
    call(running, "remember", {**base, "text": "型が違う", "recheck_days": "30"})
    call(running, "remember", {**base, "text": "出所が無い", "sources": []})
    call(running, "remember", {**base, "text": "覚える"})
    call(running, "search", {"query": "x", "limit": "8"})
    call(running, "history", {"id": 3})
    assert [(c.tool, c.query, c.outcome) for c in calls(home)] == [
        ("remember", "型が違う", "bad_value"),
        ("remember", "出所が無い", "no_source"),
        ("remember", None, "ok"),
        ("search", "x", "bad_value"),
        # 文字列でない値は残さない
        ("history", None, "bad_value"),
    ]


def test_a_connection_without_the_right_token_is_refused(running: Running) -> None:
    assert post(running, {})[0] == 401
    assert post(running, {"Authorization": "Bearer wrong"})[0] == 401
    assert post(running, {"Authorization": f"Bearer {running.token}x"})[0] == 401
    wrong = Running(running.url, "wrong", running.port)
    # どの入口も、合言葉が無ければ通らない
    assert post(Running(f"http://127.0.0.1:{running.port}/other", "", 0), {})[0] == 401
    with pytest.raises(MCPError):
        call(wrong, "search", {"query": "relate"})


def test_a_wrong_host_or_origin_is_refused(running: Running) -> None:
    auth = {"Authorization": f"Bearer {running.token}"}
    assert post(running, {**auth, "Host": "evil.example"})[0] == 421
    assert post(running, {**auth, "Origin": "http://evil.example"})[0] == 403
    # 合言葉と Host・Origin が合っていれば、MCP の層まで届く（中身が空なので JSON-RPC として断る）
    assert post(running, {**auth, "Origin": "http://127.0.0.1"})[0] == 400


def test_an_added_host_name_is_accepted(home: Home, clock: FakeClock) -> None:
    # tailscale serve は、ほかの機械が使った名前（とポート）を Host にして渡してくる
    handle = start(home, clock, ("kb.example.ts.net",))
    try:
        auth = {"Authorization": f"Bearer {handle.token}"}
        # 足した名前は、ポートが何でも MCP の層まで届く（中身が空なので JSON-RPC として断る）
        assert post(handle, {**auth, "Host": "kb.example.ts.net:8765"})[0] == 400
        assert post(handle, {**auth, "Host": "KB.example.ts.net"})[0] == 400
        # 自分の機械の名前は、名前を足しても今までどおり届く
        assert post(handle, auth)[0] == 400
        # 足していない名前は断る。名前が合っても、合言葉が無ければ断る
        assert post(handle, {**auth, "Host": "other.example.ts.net"})[0] == 421
        assert post(handle, {"Host": "kb.example.ts.net"})[0] == 401
    finally:
        handle.stop()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, []),
        ("", []),
        ("kb.example.ts.net", ["kb.example.ts.net"]),
        (" a.example , ,b.example ", ["a.example", "b.example"]),
    ],
)
def test_allowed_hosts_reads_the_setting(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: list[str]
) -> None:
    if value is None:
        monkeypatch.delenv("RELKB_ALLOWED_HOSTS", raising=False)
    else:
        monkeypatch.setenv("RELKB_ALLOWED_HOSTS", value)
    assert allowed_hosts() == expected


def test_tools_carry_annotations(running: Running) -> None:
    async def run() -> dict[str, Any]:
        async with Client(running.url, auth=running.token) as client:
            return {tool.name: tool.annotations for tool in await client.list_tools()}

    annotations = asyncio.run(run())
    shown = {
        name: (a.readOnlyHint, a.destructiveHint, a.openWorldHint)
        for name, a in annotations.items()
    }
    # 読むだけ: search・history・read_doc。戻せない: remember（replaces）・retire・edit_doc。足すだけ: recheck・write_doc
    assert shown == {
        "search": (True, None, False),
        "history": (True, None, False),
        "read_ops": (True, None, False),
        "share_procedure": (False, False, False),
        "remember": (False, True, False),
        "recheck": (False, False, False),
        "retire": (False, True, False),
        "ingest_run": (False, False, False),
        "write_procedure": (False, False, False),
        "decide_procedure": (False, True, False),
        "read_doc": (True, None, False),
        "write_doc": (False, False, False),
        "edit_doc": (False, True, False),
        # 足すだけだが、サーバーの外（Web）へ取りに行く
        "fetch_doc": (False, False, True),
        # 提案を足すだけで、何も消さない（消すのは人が承認画面で承認したとき）
        "propose_disposal": (False, False, False),
    }


def test_a_body_over_one_megabyte_is_refused(running: Running) -> None:
    auth = {"Authorization": f"Bearer {running.token}"}
    status, text = post(running, auth, b"[" + b" " * (1024 * 1024) + b"]")
    assert status == 413
    assert text.splitlines() == [
        "rejected: too_long",
        "too_long: 要求の本体は 1048576 バイトまで。値を分けて渡す",
    ]
    # 上限ちょうどの本体は、MCP の層まで届く
    assert post(running, auth, b" " * (1024 * 1024 - 2) + b"{}")[0] == 400


def test_a_second_server_says_it_is_already_running(
    running: Running,
    home: Home,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELKB_PORT", str(free_port()))
    assert main(["serve"]) == 75
    assert (
        "ほかの relkb（serve・import・merge・tools・call）がこの置き場" in capsys.readouterr().err
    )
    # 1 つ目は動いたまま
    assert call(running, "search", {"query": "relate"})[0] is False


def test_the_token_and_the_data_folder_are_private(home: Home) -> None:
    home.root.mkdir(mode=0o755, parents=True)
    home.root.chmod(0o755)
    with home.lock():
        token = home.token()
    assert stat.S_IMODE(home.root.stat().st_mode) == 0o700
    assert stat.S_IMODE((home.root / "token").stat().st_mode) == 0o600
    assert len(bytes.fromhex(token)) == 32
    # 作ったあとは、同じ合言葉を返す
    assert home.token() == token


def raw_request(port: int, head: str, body: bytes = b"") -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
    sock.sendall(head.encode() + b"\r\n" + body)
    return sock


def http_head(port: int, token: str | None, extra: str) -> str:
    auth = f"Authorization: Bearer {token}\r\n" if token else ""
    return (
        f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
        f"Accept: application/json, text/event-stream\r\n{auth}{extra}"
    )


def test_it_listens_only_on_the_loopback_address(running: Running) -> None:
    assert running.server is not None
    assert running.server.address == ("127.0.0.1", running.port)


def test_port_zero_announces_the_real_port_and_the_new_token(
    capsys: pytest.CaptureFixture[str], home: Home, clock: FakeClock
) -> None:
    handle = start(home, clock)
    handle.stop()
    err = capsys.readouterr().err.splitlines()
    assert err == [
        f"合言葉を作った（{home.token_file}）",
        "書き出しを作ってコミットした（startup）",
        f"{home.root} のナレッジベースを http://127.0.0.1:{handle.port}/mcp で受け付ける",
        "Claude Code からつなぐには、別の端末で次を打つ（ほかのクライアントは README）:",
        "  claude mcp add --transport http --scope user relkb "
        f'http://127.0.0.1:{handle.port}/mcp --header "Authorization: Bearer '
        f'$(cat {home.token_file})"',
        f"{home.store} を閉じた",
    ]
    # 2 回目は、合言葉を作らない。書き出しも変わらない
    again = start(home, clock)
    again.stop()
    assert capsys.readouterr().err.splitlines() == [
        "書き出しは保存先と同じ",
        f"{home.root} のナレッジベースを http://127.0.0.1:{again.port}/mcp で受け付ける",
        f"{home.store} を閉じた",
    ]


def test_a_busy_port_is_one_line_and_exit_code_one(
    running: Running,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELKB_HOME", str(tmp_path / "other"))
    monkeypatch.setenv("RELKB_PORT", str(running.port))
    capsys.readouterr()
    assert main(["serve"]) == 1
    err = capsys.readouterr().err.splitlines()
    assert err[-1].startswith(f"127.0.0.1:{running.port} で待ち受けられない（")
    # 待ち受ける前に「受け付ける」と知らせない
    assert not [line for line in err if "受け付ける" in line]


@pytest.mark.parametrize("value", ["abc", "65536", "-1", "８７６５"])
def test_a_bad_port_setting_is_one_line(
    value: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELKB_PORT", value)
    assert main(["serve"]) == 1
    assert (
        capsys.readouterr().err == f"RELKB_PORT は 0〜65535 の整数にする（受け取った値: {value}）\n"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0", 0), ("8765", 8765), ("65535", 65535), ("65536", None), ("1.5", None)],
)
def test_parse_port(value: str, expected: int | None) -> None:
    assert parse_port(value) == expected


def test_a_store_opened_by_another_writer_is_one_line(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELKB_PORT", "0")
    home.root.mkdir(parents=True)
    # relkb import の最中のように、ほかの書き手が保存先を開いている
    other = RelateStore(home.store)
    try:
        assert main(["serve"]) == 1
    finally:
        other.close()
    assert capsys.readouterr().err.splitlines()[-1].endswith("（書き込めるのは 1 プロセスだけ）")


@pytest.mark.parametrize("kind", ["folder", "dangling"])
def test_a_token_path_that_is_not_a_file_stops_the_start(
    kind: str,
    home: Home,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELKB_PORT", "0")
    home.root.mkdir(parents=True)
    if kind == "folder":
        home.token_file.mkdir()
    else:
        home.token_file.symlink_to(home.root / "missing")
    assert main(["serve"]) == 1
    assert capsys.readouterr().err == (
        f"合言葉のファイル（{home.token_file}）が普通のファイルでない。消して起動し直す"
        "（作り直したら、接続の設定も足し直す）\n"
    )


@pytest.mark.parametrize("written", [b"", b"abc\n", b"\xff" * 64, b"A" * 64])
def test_a_broken_token_file_stops_the_start(
    written: bytes,
    home: Home,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELKB_PORT", "0")
    home.root.mkdir(parents=True)
    home.token_file.write_bytes(written)
    assert main(["serve"]) == 1
    assert capsys.readouterr().err == (
        f"合言葉のファイル（{home.token_file}）の形が違う（16 進の 64 字でない）。"
        "消して起動し直す（作り直したら、接続の設定も足し直す）\n"
    )
    assert not home.store.exists()


def test_a_loose_token_file_is_made_private(home: Home) -> None:
    home.root.mkdir(parents=True)
    home.token_file.write_text("ab" * 32 + "\n")
    home.token_file.chmod(0o644)
    assert home.token() == "ab" * 32
    assert stat.S_IMODE(home.token_file.stat().st_mode) == 0o600


def test_a_half_sent_request_does_not_keep_the_server_running(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    handle = start(home, clock)
    # 本体を 1000 バイトと書いて 1 バイトだけ送り、開いたままにする
    held = raw_request(
        handle.port, http_head(handle.port, handle.token, "Content-Length: 1000\r\n"), b"{"
    )
    try:
        time.sleep(0.5)
        took = handle.stop()
    finally:
        held.close()
    assert SHUTDOWN_SECONDS - 0.5 < took < SHUTDOWN_SECONDS + 5
    assert capsys.readouterr().err.splitlines()[-1] == f"{home.store} を閉じた"


def test_a_refusal_closes_the_connection(running: Running) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=WAIT)
    connection.request("POST", "/mcp", body=b"{}")
    unauthorized = connection.getresponse()
    assert unauthorized.status == 401
    assert unauthorized.getheader("WWW-Authenticate") == "Bearer"
    assert unauthorized.getheader("Connection") == "close"
    assert unauthorized.getheader("Content-Type") == "text/plain; charset=utf-8"
    connection.close()
    connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=WAIT)
    auth = {"Authorization": f"Bearer {running.token}"}
    connection.request("POST", "/mcp", body=b" " * (1024 * 1024 + 1), headers=auth)
    too_large = connection.getresponse()
    assert too_large.status == 413
    assert too_large.getheader("WWW-Authenticate") is None
    assert too_large.getheader("Connection") == "close"
    connection.close()


def test_without_the_token_the_server_does_not_wait_for_the_whole_body(running: Running) -> None:
    # 本体が届かなくても、少し待つだけで 401 を返す（合言葉の無い相手に、本体を待たされない）
    sock = raw_request(
        running.port, http_head(running.port, None, "Transfer-Encoding: chunked\r\n")
    )
    with sock:
        assert sock.recv(100).startswith(b"HTTP/1.1 401 ")


def test_a_chunked_body_over_one_megabyte_is_refused(running: Running) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=WAIT)

    def chunks() -> Iterator[bytes]:
        # 上限を超えたところで少し止まってから残りを送る。サーバーが残りを読まずに閉じると、
        # 送っている途中で接続がリセットされ、413 が読めない
        yield from [b" " * 65536] * 16
        yield b" " * 100
        time.sleep(0.1)
        yield b" " * 65436

    connection.request(
        "POST",
        "/mcp",
        body=chunks(),
        headers={
            "Authorization": f"Bearer {running.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        encode_chunked=True,
    )
    response = connection.getresponse()
    assert response.status == 413
    assert response.read().decode().splitlines()[0] == "rejected: too_long"
    connection.close()


def test_idle_connections_do_not_lock_out_the_agent(running: Running) -> None:
    # 合言葉の無い相手が、何も送らない接続を置いても、正しい合言葉の要求は通る
    idle = [socket.create_connection(("127.0.0.1", running.port)) for _ in range(40)]
    try:
        assert post(running, {"Authorization": f"Bearer {running.token}"})[0] == 400
        assert call(running, "search", {"query": "relate"})[0] is False
    finally:
        for sock in idle:
            sock.close()


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_the_auth_scheme_ignores_case(running: Running, scheme: str) -> None:
    assert post(running, {"Authorization": f"{scheme} {running.token}"})[0] == 400


@pytest.mark.parametrize("value", ["Basic {}", "Bearer{}", "Bearer  {}", "{}"])
def test_other_auth_forms_are_refused(running: Running, value: str) -> None:
    assert post(running, {"Authorization": value.format(running.token)})[0] == 401


def test_a_websocket_request_is_closed(running: Running) -> None:
    head = (
        f"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1:{running.port}\r\nUpgrade: websocket\r\n"
        "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        f"Sec-WebSocket-Version: 13\r\nAuthorization: Bearer {running.token}\r\n"
    )
    with raw_request(running.port, head) as sock:
        assert sock.recv(100).startswith(b"HTTP/1.1 403 ")


def test_an_unexpected_error_is_not_shown_to_the_agent(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("内部の詳しいこと")

    monkeypatch.setattr(SearchClaims, "__call__", broken)
    error, text = call(running, "search", {"query": "relate"})
    assert error is True
    assert "内部の詳しいこと" not in text


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_closes_the_store(number: signal.Signals, home: Home) -> None:
    port = free_port()
    env = {**os.environ, "RELKB_HOME": str(home.root), "RELKB_PORT": str(port)}
    code = (
        "from relkb.adapters.inbound.cli import main, parse_port; raise SystemExit(main(['serve']))"
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code], env=env, stderr=subprocess.PIPE, text=True
    )
    try:

        def listening() -> bool:
            assert process.poll() is None
            with socket.socket() as sock:
                return sock.connect_ex(("127.0.0.1", port)) == 0

        wait_until(listening)
        process.send_signal(number)
        assert process.wait(WAIT) == 0
        assert process.stderr is not None
        assert process.stderr.read().splitlines()[-1] == f"{home.store} を閉じた"
    finally:
        process.kill()
        process.wait(WAIT)
    # 保存先を閉じて終わったので、書き込み用に開ける
    store = RelateStore(home.store)
    store.close()
    with home.lock():
        pass


def test_a_stop_during_the_start_ends_the_run(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    # 保存先を開いているあいだに届いたシグナルのように、受け付けを始める前に止める
    server = Server(home, 0, clock)
    server.stop()
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    thread.join(WAIT)
    assert not thread.is_alive()
    assert capsys.readouterr().err.splitlines()[-1] == f"{home.store} を閉じた"


def test_scope_and_limit_go_through_the_server(running: Running) -> None:
    fact = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30}
    # 同じ範囲の中で「似た主張」にならないように、中身の違う文にする
    texts = [
        "案件の料金は月 100 円",
        "案件の担当は佐藤さん",
        "案件のサーバーは 3 台ある",
        "案件の納期は来月の末",
        "案件の会議は毎週火曜",
        "案件の言語は Python",
        "案件の保存先はフォルダ",
        "案件の窓口は営業部",
        "案件の予算は未定",
    ]
    for number, text in enumerate(texts, start=1):
        scope = "p2" if number == 9 else "p1"
        assert call(running, "remember", {**fact, "text": text, "scope": scope}) == (
            False,
            f"c{number} を覚えた",
        )

    def found(arguments: dict[str, Any]) -> list[str]:
        text = call(running, "search", {"query": "案件", **arguments})[1]
        return [line.split()[0] for line in content(text) if line.startswith("c")]

    # 範囲は、覚えるときも探すときも、渡した値がそのまま使われる
    assert found({"scope": "p2"}) == ["c9"]
    assert len(found({"scope": "p1"})) == 8
    # 件数を省くと 8 件
    assert len(found({})) == 8


def test_a_body_sent_in_pieces_reaches_the_app_whole() -> None:
    received: list[dict[str, Any]] = []

    async def app(_scope: Any, receive: Any, _send: Any) -> None:
        received.append(await receive())

    pieces = iter(
        [
            {"type": "http.request", "body": b'{"a":', "more_body": True},
            {"type": "http.request", "body": b"1}", "more_body": False},
        ]
    )

    async def receive() -> dict[str, Any]:
        return next(pieces)

    async def send(message: dict[str, Any]) -> None:
        raise AssertionError(message)

    scope = {"type": "http", "headers": [(b"authorization", b"Bearer token")]}
    asyncio.run(_guard(app, "token")(scope, receive, send))

    # 分けて届いた本体は、つないで 1 つにして渡す
    assert received == [{"type": "http.request", "body": b'{"a":1}', "more_body": False}]


def serve_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int = 1
) -> list[str]:
    """`relkb serve` を起動して、起動できずに終わることを確かめ、標準エラーの行を返す。"""
    monkeypatch.setenv("RELKB_PORT", "0")
    capsys.readouterr()
    assert main(["serve"]) == code
    return capsys.readouterr().err.splitlines()


def test_a_store_older_than_the_export_stops_the_server(
    home: Home,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start(home, clock).stop()
    (home.kb / "claims.jsonl").write_text(
        '{"id":1,"closed_at":null,"cites":[{"source":1}]}\n', encoding="utf-8"
    )

    (line,) = serve_once(monkeypatch, capsys)

    assert line.startswith(
        f"保存先（{home.store}）が書き出し（{home.kb / 'claims.jsonl'}）より古い"
    )
    assert "主張 0 と 1・閉じた主張 0 と 0・出所の引用 0 と 1" in line
    assert "`relkb import` で作り直す" in line


def mark(home: Home, version: str) -> None:
    conn = relate.connect(str(home.store))
    conn.execute("MATCH (m:Meta) SET m.relate_version = $v", {"v": version})
    conn.close()


def test_the_server_backs_up_a_store_from_another_relate_version(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    start(home, clock).stop()
    mark(home, "0.9.0")
    capsys.readouterr()

    handle = start(home, clock)
    handle.stop()

    (backup,) = home.root.glob("store.bak-0.9.0-*")
    assert capsys.readouterr().err.splitlines()[:2] == [
        f"relate の版が 0.9.0 から {VERSION} に変わったので、保存先を {backup} に写した",
        "書き出しは保存先と同じ",
    ]


def test_a_version_of_the_wrong_form_stops_the_server(
    home: Home,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start(home, clock).stop()
    mark(home, "/../../victim")

    (line,) = serve_once(monkeypatch, capsys)

    assert line.startswith("保存先の Meta にある relate の版（/../../victim）の形が違うので")
    assert list(home.root.glob("store.bak-*")) == []


def test_a_backup_that_cannot_be_written_stops_the_server(
    home: Home,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start(home, clock).stop()
    mark(home, "0.9.0")

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", full)

    (line,) = serve_once(monkeypatch, capsys)

    assert line.startswith(
        f"relate の版が 0.9.0 から {VERSION} に変わったが、保存先の控えを写せない"
    )


def test_the_server_does_not_start_while_an_import_holds_the_folder(
    home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # relkb import の最中のように、ほかの relkb が置き場のロックを持っている
    with home.lock():
        # 待っても空かなかっただけなので、起動できない設定の誤り（1）と分け、常駐に起動し直させる
        (line,) = serve_once(monkeypatch, capsys, code=75)

    assert line == (
        f"ほかの relkb（serve・import・merge・tools・call）がこの置き場（{home.root}）を"
        "使っていて、0 秒待っても空かなかった。少し待ってからやり直す（起動や取り込みの途中かもしれないので、止めない）。"
        "import・merge・serve を流すなら、動いている serve を止めてからやり直す"
    )
    # 保存先には触っていない
    assert not home.store.exists()


def test_a_wrong_token_with_a_large_body_is_still_refused(running: Running) -> None:
    # 読み捨てる上限（8 KB）を超える本体でも、全部は読まずに 401 で断る
    connection = http.client.HTTPConnection("127.0.0.1", running.port, timeout=WAIT)
    try:
        connection.request(
            "POST",
            "/mcp",
            body=iter([b" " * 4096] * 64),
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            encode_chunked=True,
        )
        status = connection.getresponse().status
    except BrokenPipeError, ConnectionResetError:
        # 上限を超えた分を送っている途中で、サーバーが接続を閉じることがある
        status = 401
    finally:
        connection.close()
    assert status == 401
    assert call(running, "search", {"query": "relate"})[0] is False


@pytest.mark.parametrize(
    ("messages", "read"),
    [
        # 1 回で届いた本体は、1 回読んで終わる
        ([{"type": "http.request", "body": b"{}", "more_body": False}], 1),
        # 続きがあるあいだは読む
        (
            [
                {"type": "http.request", "body": b"a", "more_body": True},
                {"type": "http.request", "body": b"b", "more_body": False},
            ],
            2,
        ),
        # 相手が切ったら、そこでやめる
        ([{"type": "http.disconnect"}], 1),
        # more_body の無い本体は、続きが無い（ASGI の既定）
        ([{"type": "http.request", "body": b"{}"}], 1),
        # 上限ちょうどまでは、続きを読む。上限を超えたら、残りは読まない
        ([{"type": "http.request", "body": b" " * DRAIN_BYTES, "more_body": True}] * 5, 2),
        ([{"type": "http.request", "body": b" " * (DRAIN_BYTES + 1), "more_body": True}] * 5, 1),
        # 小さな切れ端が続いても、読むのは合わせて上限まで
        ([{"type": "http.request", "body": b" " * 4096, "more_body": True}] * 9, 3),
    ],
)
def test_draining_stops_at_the_end_or_at_the_limit(
    messages: list[dict[str, Any]], read: int
) -> None:
    left = iter(messages)
    count = 0

    async def receive() -> dict[str, Any]:
        nonlocal count
        count += 1
        return next(left)

    asyncio.run(_drain(receive))

    assert count == read


@pytest.mark.parametrize(("more", "read"), [(True, 7), (False, 0)])
def test_a_too_long_body_is_drained_up_to_its_own_limit_before_413(more: bool, read: int) -> None:
    # 続きがあれば 64 KB まで読み捨てる（合言葉の違う相手の 8 KB より多い）。届き終わっていれば読まない
    piece = {"type": "http.request", "body": b" " * 10_000, "more_body": True}
    left = iter([piece] * 10)
    sent: list[dict[str, Any]] = []
    count = 0

    async def receive() -> dict[str, Any]:
        nonlocal count
        count += 1
        return next(left)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(_refuse_too_long(receive, send, more))

    assert count == read
    assert sent[0]["status"] == 413


def test_ingest_run_takes_from_and_to(running: Running, home: Home, tmp_path: Path) -> None:
    source = write_record(
        tmp_path / "s.jsonl",
        [
            record_use("a", "Write", "2026-11-25T10:00:00Z", file_path="a.md"),
            record_result("a", "ok"),
            record_use("b", "Write", "2026-11-25T10:01:00Z", file_path="b.md"),
            record_result("b", "ok"),
            # 3 つ目があるので、to が落ちると 2 件になる
            record_use("c", "Write", "2026-11-25T10:02:00Z", file_path="c.md"),
            record_result("c", "ok"),
        ],
    )
    arguments = {
        "task": "書く",
        "env": "pi",
        "env_kind": "Linux",
        "who": "山田",
        "source": source,
        "from": 2,
        "to": 2,
        "vocab": [
            {"name": "書く", "kind": "task"},
            {"name": "pi", "kind": "env"},
            {"name": "ファイルを書く", "kind": "action", "raw": "^Write$"},
        ],
    }

    error, text = call(running, "ingest_run", arguments)
    bad, refused = call(running, "ingest_run", {**arguments, "to": "2"})

    assert not error, text
    assert (
        text.splitlines()[0] == "r1 を作った: 操作 1 件を入れた（既に入っていたので飛ばした 0 件）"
    )
    assert (bad, refused.splitlines()[0]) == (True, "rejected: bad_value")
    last = calls(home)[-1]
    assert (last.tool, last.query, last.outcome) == ("ingest_run", source, "bad_value")


def test_read_ops_gets_every_input_through_the_server(home: Home, clock: FakeClock) -> None:
    seeded = RelateOpsStore(home.ops)
    run = NewRun(
        "見積",
        "pi",
        "linux",
        "me",
        "2026-11-24T10:00:00Z",
        "/a.jsonl",
        "2026-11-24T09:00:00Z",
        True,
    )
    ops = [
        NewOp(
            i,
            name,
            "",
            f"cmd {i}",
            None,
            ok,
            "落ちた" if not ok else "",
            f"2026-11-24T09:0{i}:00Z",
            True,
            f"t{i}",
            "record",
        )
        for i, name, ok in [(1, "grep", True), (2, "grep", False), (3, "ls", True)]
    ]
    seeded.add_run(run, ops)
    # 業務か環境だけが違う、より新しい実行（task か env が届かないと、こちらが返る）
    for task, env in [("請求", "pi"), ("見積", "mac")]:
        newer = NewOp(
            1, "cat", "", "cmd", None, True, "", "2026-11-25T09:00:00Z", True, "t", "record"
        )
        seeded.add_run(
            NewRun(task, env, "linux", "me", run.at, "/b.jsonl", "2026-11-25T09:00:00Z", True),
            [newer],
        )
    seeded.close()
    running = start(home, clock)
    try:
        error, text = call(
            running, "read_ops", {"task": "見積", "env": "pi", "q": "grep", "limit": 1, "offset": 1}
        )
        assert error is False
        assert content(text)[1:] == ["o2 #2 ✗ grep: cmd 2", "   理由: 落ちた"]
        text = call(running, "read_ops", {"task": "見積", "env": "pi", "q": "ls"})[1]
        assert content(text) == [
            "r1 見積 / pi（linux） / me / 2026-11-24T09:00:00Z から / ゴールに着いた / 操作 1 件",
            "o3 #3 ✓ ls: cmd 3",
        ]
        text = call(running, "read_ops", {"task": "見積", "env": "pi", "limit": 1})[1]
        assert content(text)[1:] == ["o1 #1 ✓ grep: cmd 1"]
        assert text.splitlines()[-1] == "続きがある（残り 2 件。offset=1 で次を読む）"
        assert content(call(running, "read_ops", {"view": "failed"})[1])[0].startswith(
            "pi grep: ✓1 回・✗1 回"
        )
        assert content(call(running, "read_ops", {"op": "o3"})[1])[-1] == "cmd 3"
        checked = call(running, "read_ops", {"check": [{"name": "ls", "env": "mac"}]})[1]
        assert content(checked) == ["ls @ mac: 分からない（この環境でのこの操作の記録が無い）"]
        error, text = call(running, "read_ops", {"q": "見積", "limit": "多め"})
        assert (error, text.splitlines()[0]) == (True, "rejected: bad_value")
        error, text = call(running, "read_ops", {"check": [{"name": "ls", "host": "mac"}]})
        assert (error, text.splitlines()[0]) == (True, "rejected: bad_value")
        # limit を省いたときの件数は、説明のとおり 20
        assert schema(running, "read_ops")["properties"]["limit"]["default"] == 20
    finally:
        running.stop()
    # 入口で断った呼び出しは、ほかのツールと同じく記録に残る（read_ops は絞る言葉を残す）
    assert [(c.tool, c.query, c.outcome) for c in calls(home)] == [
        ("read_ops", "見積", "bad_value"),
        ("read_ops", None, "bad_value"),
    ]


def test_write_and_decide_procedure_through_the_server(
    running: Running, home: Home, tmp_path: Path
) -> None:
    source = write_record(
        tmp_path / "s.jsonl",
        [
            record_use("a", "Bash", "2026-11-25T10:00:00Z", command="scripts/ws task done"),
            record_result("a", "ok"),
        ],
    )
    vocab = [
        {"name": "書く", "kind": "task", "raw": "task done"},
        {"name": "pi", "kind": "env"},
        {"name": "完了にする", "kind": "action", "raw": "task done"},
    ]
    base = {"task": "書く", "env": "pi", "env_kind": "Linux", "who": "山田", "source": source}
    call(running, "ingest_run", {**base, "vocab": vocab})
    steps = [{"name": "完了にする", "body": "task done を打つ", "ops": ["o1"]}]

    wrote = call(running, "write_procedure", {"task": "書く", "run": "r1", "steps": steps})
    decided = call(
        running,
        "decide_procedure",
        {"id": "p1", "state": "adopted", "claims": [], "recheck_days": 30},
    )
    bad = call(running, "decide_procedure", {"id": "p1", "state": "adopted", "recheck_days": "30"})

    assert wrote[0] is False and wrote[1].startswith("p1 を下書きとして作った"), wrote
    assert decided == (
        False,
        "p1 を「採用」にした\n根拠: 無し / 再確認の間隔 30 日（期限 2026-12-25）",
    )
    assert (bad[0], bad[1].splitlines()[0]) == (True, "rejected: bad_value")
    last = calls(home)[-1]
    assert (last.tool, last.query, last.outcome) == ("decide_procedure", "p1", "bad_value")


def test_share_procedure_gets_its_inputs_through_the_server(
    running: Running, home: Home, tmp_path: Path
) -> None:
    error, text = call(running, "share_procedure", {"direction": "out", "id": "p1"})
    assert (error, text.splitlines()[0]) == (True, "rejected: not_found")
    error, text = call(
        running, "share_procedure", {"direction": "in", "path": str(tmp_path / "none.json")}
    )
    assert (error, text.splitlines()[0]) == (True, "rejected: read_failed")
    error, text = call(
        running, "share_procedure", {"direction": "in", "path": "/x.json", "state": "adopted"}
    )
    assert (error, text.splitlines()[0]) == (True, "rejected: bad_value")
    assert [(c.tool, c.query, c.outcome) for c in calls(home)] == [
        ("share_procedure", "/x.json", "bad_value")
    ]


def test_ingest_run_passes_every_input_through_the_server(running: Running, tmp_path: Path) -> None:
    source = write_record(
        tmp_path / "s.jsonl",
        [
            record_use("a", "Write", "2026-11-25T10:00:00Z", file_path="a.md"),
            record_result("a", "ok"),
            record_use("b", "Write", "2026-11-25T10:01:00Z", file_path="b.md"),
            record_result("b", "ok"),
        ],
    )
    arguments = {
        "task": "書く",
        "env": "pi",
        "env_kind": "Linux",
        "who": "山田",
        "source": source,
        "vocab": [
            {"name": "書く", "kind": "task"},
            {"name": "pi", "kind": "env"},
            {"name": "ファイルを書く", "kind": "action", "raw": "^Write$"},
        ],
    }

    def first_line(**overrides: Any) -> str:
        return call(running, "ingest_run", {**arguments, **overrides})[1].splitlines()[0]

    # dry_run は見るだけで、実行を作らない（作ると次が r2 になる）
    assert content(call(running, "ingest_run", {**arguments, "dry_run": True})[1]) == [
        "1 Write [ファイルを書く] a.md",
        "2 Write [ファイルを書く] b.md",
    ]
    assert first_line(to=1) == "r1 を作った: 操作 1 件を入れた（既に入っていたので飛ばした 0 件）"
    assert (
        first_line(**{"from": 2}, run="r1", vocab=[])
        == "r1 に続きを足した: 操作 1 件を入れた（既に入っていたので飛ばした 0 件）"
    )
    assert first_line(used_ok=True) == "rejected: bad_value"
    assert first_line(used="p9") == "rejected: not_found"
    assert first_line(names={"一": "x"}) == "rejected: bad_value"
