"""覚えた日の一覧（search の since・until。ADR 0048）を、ツールとコマンドを通して確かめる。"""

import asyncio
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from fastmcp import Client

from relkb.adapters.home import KnowledgeBase
from relkb.adapters.inbound.cli import main
from relkb.adapters.inbound.server import Fetches, build_mcp

from .conftest import FakeClock

type Tool = Callable[..., str]
SOURCE = {"locator": "docs/plans.md", "quote": "上限の表"}
DANA = {"locator": "person:Dana", "quote": "それで進めて"}
SYNC = {"name": "夜の同期", "definition": "毎晩、注文を倉庫に写す処理"}
ACME = {"name": "Acme API", "definition": "店で使っている決済の API"}


@pytest.fixture
def tool(kb: KnowledgeBase, clock: FakeClock) -> Iterator[Tool]:
    """MCP のツールを 1 回呼んで、返事の文を返す。断られたかは見ない。"""
    fetches = Fetches()
    mcp = build_mcp(kb, clock, fetches)

    def call(name: str, /, **arguments: Any) -> str:
        async def run() -> str:
            async with Client(mcp) as client:
                result = await client.call_tool(name, arguments, raise_on_error=False)
            return "\n".join(getattr(block, "text", "") for block in result.content)

        return asyncio.run(run())

    yield call
    fetches.close()


def remember(tool: Tool, text: str, kind: str = "fact", **more: Any) -> None:
    given: dict[str, Any] = {"sources": [SOURCE if kind == "fact" else DANA], **more}
    if kind == "fact":
        given.setdefault("recheck_days", 180)
    reply = tool("remember", text=text, kind=kind, **given)
    assert reply.startswith("c"), reply


def listed(text: str) -> list[int]:
    """一覧の行の id を、並んだ順に返す。"""
    return [int(i) for i in re.findall(r"^c(\d+) \d{4}-\d\d-\d\d \[", text, re.MULTILINE)]


def total(text: str) -> int:
    found = re.search(r"全部で (\d+) 件", text.splitlines()[0])
    assert found is not None, text
    return int(found[1])


def topics(text: str) -> dict[str, int]:
    """話題の行の、名前と件数。"""
    return {
        name: int(n) for name, n in re.findall(r"^- (.+?): (\d+) 件(?: — .*)?$", text, re.MULTILINE)
    }


def plain(text: str) -> str:
    """呼び出しごとに変わる目印の番号をそろえる。"""
    return re.sub(r"id=[0-9a-f]{8}", "id=X", text)


@pytest.fixture
def week(tool: Tool, clock: FakeClock) -> Tool:
    """11/25 の c1、11/28 の c2〜c5、11/30 の c6 がある記録。"""
    remember(tool, "Birch の保存期間は 30 日")
    clock.now += timedelta(days=3)
    remember(tool, "Acme の無料枠は 1 分 100 回まで", about=[ACME])
    remember(tool, "注文はためずに 1 件ずつ送る", "decision", about=[SYNC, "Acme API"])
    remember(tool, "先月、夜の同期は 2 回失敗した", valid_from="2026-11-01")
    remember(tool, "倉庫の担当は 3 人いる", about=[{"name": "nightly sync", "alias_of": "e2"}])
    clock.now += timedelta(days=2)
    remember(tool, "監査には画面をそのまま見せる", "decision")
    return tool


def test_every_claim_in_the_period_is_listed_newest_first(week: Tool) -> None:
    assert listed(week("search", since="2026-11-28")) == [6, 5, 4, 3, 2]
    assert listed(week("search", since="2026-11-28", until="2026-11-28")) == [5, 4, 3, 2]
    assert listed(week("search", until="2026-11-27")) == [1]
    assert listed(week("search", since="2000-01-01")) == [6, 5, 4, 3, 2, 1]
    nothing = week("search", since="2026-12-01")
    assert total(nothing) == 0
    assert listed(nothing) == []


def test_the_first_line_tells_the_period_the_total_and_the_kinds(week: Tool) -> None:
    assert week("search", since="2026-11-28").splitlines()[0] == (
        "2026-11-28 から 今日（2026-11-30） までに覚えた有効な主張: 全部で 5 件（事実 3・決定 2）"
    )
    assert week("search", until="2026-11-25").splitlines()[0] == (
        "最初 から 2026-11-25 までに覚えた有効な主張: 全部で 1 件（事実 1）"
    )


def test_a_row_shows_when_the_claim_became_true_only_if_it_differs(week: Tool) -> None:
    rows = week("search", since="2026-11-28").splitlines()

    assert "c4 2026-11-28 [事実] 先月、夜の同期は 2 回失敗した（2026-11-01 から正しい）" in rows
    assert "c2 2026-11-28 [事実] Acme の無料枠は 1 分 100 回まで" in rows


def test_a_long_text_is_cut_with_a_way_to_read_it_all(tool: Tool) -> None:
    remember(tool, "あ" * 120 + "い")
    remember(tool, "う" * 120)

    reply = tool("search", since="2026-11-25")

    assert f"c1 2026-11-25 [事実] {'あ' * 120}…" in reply.splitlines()
    assert f"c2 2026-11-25 [事実] {'う' * 120}" in reply.splitlines()
    assert "全文は history で読む" in reply
    assert "印は、この一覧には付かない" in reply


def test_the_day_is_counted_in_the_time_zone_of_the_person(tool: Tool, clock: FakeClock) -> None:
    # 日本時間の 11/26 1:00 は、UTC では前の日
    clock.now = datetime(2026, 11, 26, 1, 0, tzinfo=timezone(timedelta(hours=9)))
    assert clock.now.astimezone(UTC).date().isoformat() == "2026-11-25"
    remember(tool, "Birch の保存期間は 30 日")

    assert listed(tool("search", since="2026-11-26")) == [1]
    assert listed(tool("search", until="2026-11-25")) == []


def test_every_claim_is_read_once_by_following_the_pages(week: Tool) -> None:
    seen: list[int] = []
    for _ in range(3):
        reply = week("search", since="2026-11-25", limit=2, offset=len(seen))
        assert total(reply) == 6
        seen += listed(reply)
        rest = 6 - len(seen)
        assert (f"まだ {rest} 件ある。全部を答えるなら、offset={len(seen)} で" in reply) == (
            rest > 0
        )

    assert seen == [6, 5, 4, 3, 2, 1]
    after = week("search", since="2026-11-25", offset=6)
    assert listed(after) == []
    assert "これより後は無い" in after


def many(tool: Tool, count: int) -> dict[str, set[int]]:
    """主張を count 件書き、話題の名前から、その話題に入る主張の id への対応を返す。

    話題の数は概要に並べる 20 個より多く、2 つの話題に入る主張と、話題の無い主張が混ざる。
    """
    expected: dict[str, set[int]] = {}
    for number in range(1, count + 1):
        names = set()
        if number % 5:
            names = {f"製品{number % 23}", *(["全体の基盤"] if number % 3 == 0 else [])}
        about = [
            name if name in expected else {"name": name, "definition": f"{name} の説明"}
            for name in sorted(names)
        ]
        # 似た主張は同じ範囲の中だけで断られるので、範囲を分ける
        remember(tool, f"上限は {number} 件", scope=f"s{number}", about=about)
        for name in names:
            expected.setdefault(name, set()).add(number)
    return expected


def test_topic_counts_match_a_separate_count_when_the_list_is_long(tool: Tool) -> None:
    expected = many(tool, 60)
    assert len(expected) > 20

    reply = tool("search", since="2026-11-25")

    shown = topics(reply)
    assert len(shown) == 20
    assert shown == {name: len(expected[name]) for name in shown}
    assert list(shown.values()) == sorted(map(len, expected.values()), reverse=True)[:20]
    assert next(iter(shown)) == "全体の基盤"
    covered = set().union(*(expected[name] for name in shown))
    tagged = set().union(*expected.values())
    lines = reply.splitlines()
    assert f"上の話題のどれかに入る主張: {len(covered)} 件" in lines
    assert (
        f"ほかの {len(expected) - 20} 個の話題だけに入る主張: {len(tagged - covered)} 件" in lines
    )
    assert f"話題の無い主張: {60 - len(tagged)} 件" in lines
    assert total(reply) == 60
    assert listed(reply) == list(range(60, 10, -1))
    # 続きのページには、件数だけを書く
    rest = tool("search", since="2026-11-25", offset=50)
    assert topics(rest) == {}
    assert listed(rest) == list(range(10, 0, -1))


def test_the_overview_comes_only_when_the_list_does_not_fit(week: Tool) -> None:
    assert topics(week("search", since="2026-11-25", limit=6)) == {}

    reply = week("search", since="2026-11-25", limit=5)

    assert topics(reply) == {"Acme API": 2, "夜の同期": 2}
    assert "- 夜の同期: 2 件 — 毎晩、注文を倉庫に写す処理" in reply.splitlines()
    assert "話題の無い主張: 3 件" in reply.splitlines()
    # 全部の話題を並べたので、ほかの話題は無い
    assert "個の話題だけに入る" not in reply


def test_claims_without_any_topic_are_told_instead_of_an_empty_overview(tool: Tool) -> None:
    for name in ("Birch", "Cedar"):
        remember(tool, f"{name} の担当は決まっていない", scope=name)

    reply = tool("search", since="2026-11-25", limit=1)

    assert "話題ごとの件数は出せない" in reply
    assert "多い順に" not in reply


@pytest.mark.parametrize("name", ["夜の同期", "Nightly Sync"])
def test_a_topic_opens_with_the_claims_that_only_name_it(week: Tool, name: str) -> None:
    reply = week("search", since="2026-11-25", query=name)

    # c4 には対象が付いていないが、本文に名前が出る。c5 は、対象が付いているだけで名前は出ない
    assert listed(reply) == [5, 4, 3]
    assert "この話題の対象が付いた 2 件と、付いていないが本文に名前が出る 1 件" in reply
    assert "この期間のほかの 3 件は、query に当たらない" in reply


def test_words_kind_and_scope_narrow_the_list(week: Tool) -> None:
    by_words = week("search", since="2026-11-28", query="無料枠")
    assert listed(by_words) == [2]
    assert "この期間のほかの 4 件は、query に当たらない" in by_words
    assert listed(week("search", since="2026-11-28", kind="decision")) == [6, 3]
    assert total(week("search", since="2026-11-28", scope="どこか")) == 0
    # 期間の外の主張は、言葉が当たっても出さない
    assert listed(week("search", since="2026-11-28", query="Birch の保存期間")) == []


def test_a_query_cut_in_a_list_is_announced(week: Tool) -> None:
    # 期間の主張に当たる語は、漢字 900 字から切り出す 256 語より後ろにしか無い
    pasted = "".join(chr(0x4E00 + i) for i in range(900)) + " 無料枠"
    cut = "問いが長いので、先頭の 256 語だけで探した。問いを短くして探し直す"

    recent = week("search", since="2026-11-28", query=pasted).splitlines()
    assert "この期間のほかの 5 件は、query に当たらない（省くと全部出る）" in recent
    assert recent[-1] == cut
    assert week("search", needs_review=True, query=pasted).splitlines()[-1] == cut
    assert cut not in week("search", since="2026-11-28", query="無料枠")
    assert cut not in week("search", needs_review=True, query="無料枠")


def test_closed_claims_are_listed_only_when_asked(week: Tool) -> None:
    remember(
        week,
        "Acme の無料枠は 1 分 60 回まで",
        replaces="c2",
        replace_reason="提供元が変えた",
        valid_from="2026-11-30",
    )

    assert listed(week("search", since="2026-11-28")) == [7, 6, 5, 4, 3]
    with_closed = week("search", since="2026-11-28", include_closed=True)
    assert listed(with_closed) == [7, 6, 5, 4, 3, 2]
    assert "覚えた主張（閉じた物も含む）: 全部で 6 件" in with_closed
    assert "c2 2026-11-28 [事実] Acme の無料枠は 1 分 100 回まで（閉じた）" in with_closed


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"since": "11/25"}, "bad_date: since と until は 2026-11-25 の形の日付にする"),
        ({"until": "20261125"}, "bad_date: since と until は 2026-11-25 の形の日付にする"),
        (
            {"since": "2026-11-26", "until": "2026-11-25"},
            "bad_date: since は、until と同じ日か、それより前にする",
        ),
        (
            {"since": "2026-11-25", "needs_review": True},
            "bad_value: needs_review と since・until は、一緒に渡せない。どちらかにする",
        ),
    ],
)
def test_a_period_that_cannot_be_used_is_refused_with_the_fix(
    week: Tool, given: dict[str, Any], why: str
) -> None:
    reply = week("search", **given)

    assert reply.startswith("rejected: ")
    assert why in reply.splitlines()


def test_a_missing_query_is_not_blamed_when_dates_are_given(week: Tool) -> None:
    assert "empty_query" not in week("search", since="2026-11-25", limit="3")
    assert "empty_query" in week("search", since="", limit="3")
    assert week("search", since="").startswith("rejected: empty_query")


def test_the_command_returns_the_same_list(
    kb: KnowledgeBase, week: Tool, capsys: pytest.CaptureFixture[str], utc_machine: None
) -> None:
    given = {"since": "2026-11-25", "until": "2026-11-30", "limit": 5}
    by_tool = plain(week("search", **given))
    kb.close()
    capsys.readouterr()

    assert main(["call", "search", json.dumps(given)]) == 0

    assert plain(capsys.readouterr().out).strip() == by_tool


def test_the_list_is_the_same_in_english(week: Tool, english: None) -> None:
    reply = week("search", since="2026-11-25", limit=5)
    lines = reply.splitlines()

    assert lines[0].startswith(
        "Active claims remembered from 2026-11-25 to today (2026-11-30): 6 in total"
    )
    assert "- Acme API: 2 — 店で使っている決済の API" in lines
    assert "Claims under the topics above: 3" in lines
    assert "Claims with no topic: 3" in lines
    assert listed(reply) == [6, 5, 4, 3, 2]
    # 文の中に、訳していない日本語が残っていない（括りの中は、書いたままの主張）
    outside = re.sub(r"<kb_content id=(\w+)>\n.*?</kb_content id=\1>", "", reply, flags=re.DOTALL)
    assert re.findall(r"[ぁ-んァ-ン一-龥]", outside) == []


def test_empty_dates_and_a_null_limit_mean_an_ordinary_search(week: Tool) -> None:
    reply = plain(week("search", query="無料枠"))

    assert reply == plain(week("search", query="無料枠", limit=8))
    # limit の既定は一覧とで違うので、null は省いたのと同じに扱う
    assert reply == plain(week("search", query="無料枠", limit=None))
    assert reply == plain(week("search", query="無料枠", since="", until=""))
    assert "確かめた日 2026-11-28" in reply
    assert "までに覚えた" not in reply
    assert Counter(re.findall(r"^c(\d+) \[", reply, re.MULTILINE))["2"] == 1
