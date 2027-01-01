"""見直しの一覧（search の needs_review。ADR 0045）を、ツールとコマンドを通して確かめる。"""

import asyncio
import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp import Client

from relkb.adapters.home import KnowledgeBase
from relkb.adapters.inbound.cli import main
from relkb.adapters.inbound.server import Fetches, build_mcp

from .conftest import FakeClock

type Tool = Callable[..., str]
DANA = {"locator": "person:Dana", "quote": "それで進めて"}
PAGE = {"locator": "docs/plans.md", "quote": "上限の表"}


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


def fact(tool: Tool, text: str, **more: Any) -> None:
    reply = tool("remember", text=text, kind="fact", sources=[PAGE], recheck_days=180, **more)
    assert reply.startswith("c"), reply


def claim(tool: Tool, text: str, *bases: str, kind: str = "decision", **more: Any) -> None:
    based_on = [{"claim": base, "effect": "理由"} for base in bases]
    reply = tool("remember", text=text, kind=kind, sources=[DANA], based_on=based_on, **more)
    assert reply.startswith("c"), reply


def change(tool: Tool, old: str, text: str, scope: str = "common") -> None:
    more = {"replaces": old, "replace_reason": "提供元が変えた", "valid_from": "2026-11-25"}
    fact(tool, text, scope=scope, **more)


def review(tool: Tool, **more: Any) -> str:
    return tool("search", needs_review=True, **more)


def listed(text: str) -> list[str]:
    """一覧の行の先頭にある主張の id。前提と今の主張の行は字下げしてあるので入らない。"""
    return re.findall(r"^(c\d+) \[", text, re.MULTILINE)


def counts(text: str) -> tuple[int, int]:
    """1 行目と 2 行目の件数（見直しが要る主張・要確認の決定）。"""
    first, second = (re.search(r"全部で (\d+) 件", line) for line in text.splitlines()[:2])
    assert first is not None and second is not None, text
    return int(first[1]), int(second[1])


@pytest.fixture
def changed(tool: Tool) -> Tool:
    """前提が変わった決定 c3・変わらない決定 c4・理由のつながっていない決定 c5 がある記録。"""
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    fact(tool, "Birch の保存期間は 30 日")
    claim(tool, "夜の同期は待ち行列を作らない", "c1")
    claim(tool, "控えは取らない", "c2")
    claim(tool, "監査には画面をそのまま見せる")
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")
    return tool


def test_every_decision_resting_on_a_changed_fact_is_listed_across_pages(tool: Tool) -> None:
    # 似た主張は同じ範囲の中だけで断られるので、範囲を分けて、同じ形の文を並べる
    services = [
        "Alder",
        "Birch",
        "Cedar",
        "Elm",
        "Fern",
        "Heath",
        "Ibis",
        "Larch",
        "Osprey",
        "Rowan",
    ]
    for number, name in enumerate(services):
        fact(tool, f"{name} の上限は {number + 10} 件", scope=name)
        claim(tool, f"{name} をそのまま使うと決めた", f"c{2 * number + 1}", scope=name)
    for number, name in enumerate(services[:9]):
        change(tool, f"c{2 * number + 1}", f"{name} の上限は {number + 500} 件", scope=name)

    first, second = review(tool), review(tool, offset=8)

    assert counts(first) == counts(second) == (9, 0)
    assert listed(first) + listed(second) == [f"c{2 * number + 2}" for number in range(9)]
    assert "続きがある（offset=8 で次を読む）" in first
    assert "続きがある" not in second
    assert "これより後は無い" in review(tool, offset=9)


def test_what_changed_is_shown_with_each_decision(changed: Tool) -> None:
    assert (
        "c3 [決定] 夜の同期は待ち行列を作らない\n"
        "   前提だった: c1 [事実] Acme の無料枠は 1 分 100 回まで\n"
        "   今は: c6 [事実] Acme の無料枠は 1 分 60 回まで\n"
    ) in review(changed)


def test_a_basis_closed_without_a_replacement_shows_why(changed: Tool) -> None:
    changed("retire", id="c2", reason="提供が終わった")

    assert "   今は: 有効な主張は無い（閉じた理由: 提供が終わった）" in review(changed)


def test_decisions_without_a_linked_reason_are_named_after_the_changed_ones(changed: Tool) -> None:
    reply = review(changed)

    assert counts(reply) == (1, 1)
    assert listed(reply) == ["c3", "c5"]
    assert "挙げて要確認と伝える" in reply


def test_both_counts_are_on_every_page_and_the_rest_is_announced(changed: Tool) -> None:
    reply = review(changed, limit=1)

    assert counts(reply) == (1, 1)
    assert listed(reply) == ["c3"]
    assert "残りは要確認の決定だけ（offset=1" in reply
    assert listed(review(changed, limit=1, offset=1)) == ["c5"]


def test_a_decision_comes_before_other_claims(tool: Tool) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    claim(tool, "待ち行列を作らない", "c2")
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")

    reply = review(tool)

    assert listed(reply) == ["c3", "c2"]
    # 間接の根拠には、通った主張を添える
    assert "   前提だった（c2 経由）: c1 [事実]" in reply


def test_revising_a_decision_takes_it_off_the_list(changed: Tool) -> None:
    for old, text in (("c3", "夜の同期に待ち行列を作る"), ("c5", "監査には書き出しを渡す")):
        claim(
            changed,
            text,
            "c6",
            replaces=old,
            replace_reason="前提が変わった",
            valid_from="2026-11-25",
        )

    assert counts(review(changed)) == (0, 0)


def test_rechecking_takes_a_decision_off_until_another_basis_changes(
    changed: Tool, clock: FakeClock
) -> None:
    clock.now += timedelta(minutes=5)
    for number in ("c3", "c5"):
        changed("recheck", id=number, source=DANA | {"quote": "今のままでよい"})

    reply = review(changed)
    assert counts(reply) == (0, 0)
    # つながっていない決定は、確かめたあとの変化が分からないので、件数だけは残す
    assert "書いたあとに recheck した決定が 1 件ある" in reply

    clock.now += timedelta(minutes=5)
    changed("retire", id="c2", reason="提供が終わった")
    assert listed(review(changed)) == ["c4"]


def test_a_rechecked_decision_comes_back_when_the_same_fact_changes_again(
    changed: Tool, clock: FakeClock
) -> None:
    clock.now += timedelta(minutes=5)
    changed("recheck", id="c3", source=DANA | {"quote": "今のままでよい"})
    assert counts(review(changed)) == (0, 1)

    clock.now += timedelta(minutes=5)
    change(changed, "c6", "Acme の無料枠は 1 分 5 回まで")

    reply = review(changed)
    assert listed(reply) == ["c3", "c5"]
    # 確かめたのは 60 回の版なので、そこからの変化を見せる
    assert (
        "c3 [決定] 夜の同期は待ち行列を作らない\n"
        "   前提だった: c6 [事実] Acme の無料枠は 1 分 60 回まで\n"
        "   今は: c7 [事実] Acme の無料枠は 1 分 5 回まで\n"
    ) in reply


def test_a_rechecked_decision_comes_back_when_another_basis_closes(
    tool: Tool, clock: FakeClock
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    fact(tool, "Birch の保存期間は 30 日")
    claim(tool, "待ち行列を作らない", "c1", "c2")
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c3", source=DANA | {"quote": "今のままでよい"})
    assert counts(review(tool)) == (0, 0)

    clock.now += timedelta(minutes=5)
    tool("retire", id="c2", reason="提供が終わった")

    reply = review(tool)
    assert listed(reply) == ["c3"]
    assert "前提だった: c2" in reply
    assert "前提だった: c1" not in reply


def test_a_rechecked_decision_comes_back_through_an_inference_left_unchecked(
    tool: Tool, clock: FakeClock
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    claim(tool, "待ち行列を作らない", "c2")
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c3", source=DANA | {"quote": "今のままでよい"})
    assert listed(review(tool)) == ["c2"]

    clock.now += timedelta(minutes=5)
    change(tool, "c4", "Acme の無料枠は 1 分 5 回まで")

    reply = review(tool)
    assert listed(reply) == ["c3", "c2"]
    assert "   前提だった（c2 経由）: c4 [事実]" in reply
    # 確かめていない推論には、書いたときの版からの変化を 1 組だけ見せる
    assert "   前提だった: c1 [事実]" in reply
    assert "   前提だった: c4 [事実]" not in reply


def test_a_rechecked_decision_comes_back_when_what_the_current_fact_rests_on_closes(
    tool: Tool, clock: FakeClock
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "待ち行列を作らない", "c1")
    fact(tool, "Acme の料金表は 2026 年版が最新")
    basis = [{"claim": "c3", "effect": "料金表に載っている"}]
    change_to = {"replaces": "c1", "replace_reason": "変わった", "valid_from": "2026-11-25"}
    fact(tool, "Acme の無料枠は 1 分 60 回まで", based_on=basis, **change_to)
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c2", source=DANA | {"quote": "今のままでよい"})
    assert counts(review(tool)) == (0, 0)

    clock.now += timedelta(minutes=5)
    tool("retire", id="c3", reason="料金表が無くなった")

    reply = review(tool)
    assert listed(reply) == ["c2", "c4"]
    assert "   前提だった（c4 経由）: c3 [事実]" in reply


def test_the_version_a_decision_rests_on_directly_is_shown_beside_an_older_one(tool: Tool) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")
    claim(tool, "待ち行列を作らない", "c2", "c3")
    change(tool, "c3", "Acme の無料枠は 1 分 5 回まで")

    reply = review(tool)

    assert "   前提だった（c2 経由）: c1 [事実]" in reply
    assert "   前提だった: c3 [事実]" in reply


def test_a_replacement_that_was_closed_later_shows_its_own_reason(changed: Tool) -> None:
    changed("retire", id="c6", reason="無料枠が無くなった")

    assert (
        "   前提だった: c1 [事実] Acme の無料枠は 1 分 100 回まで\n"
        "   今は: 有効な主張は無い（閉じた理由: 無料枠が無くなった）\n"
    ) in review(changed)


def test_a_recheck_before_the_change_does_not_hide_the_decision(
    tool: Tool, clock: FakeClock
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "待ち行列を作らない", "c1")
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c2", source=DANA | {"quote": "今のままでよい"})
    clock.now += timedelta(minutes=5)
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")

    assert listed(review(tool)) == ["c2"]


def test_a_recheck_with_an_old_source_does_not_hide_the_decision(
    changed: Tool, clock: FakeClock
) -> None:
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    changed("retire", id="c2", reason="提供が終わった")
    clock.now += timedelta(minutes=5)
    changed("recheck", id="c4", source=DANA | {"quote": "前に聞いた話", "at": "2026-12-01"})

    assert "c4" in listed(review(changed))


def test_a_rechecked_inference_holds_the_decision_above_it(tool: Tool, clock: FakeClock) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    claim(tool, "待ち行列を作らない", "c2")
    change(tool, "c1", "Acme の無料枠は 1 分 90 回まで")
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c2", source=PAGE)

    assert counts(review(tool)) == (0, 0)


def test_the_decision_that_replaced_its_own_basis_is_not_listed(tool: Tool) -> None:
    claim(tool, "音量は 200 にそろえる")
    fact(tool, "音量 200 では文字起こしが崩れた", based_on=[{"claim": "c1", "effect": "試した"}])
    claim(
        tool,
        "音量は 130 に下げる",
        "c2",
        replaces="c1",
        replace_reason="崩れたため",
        valid_from="2026-11-25",
    )

    # 根拠をたどると閉じた c1 に行き着くが、c3 は c1 が変わったことを知って書いたもの
    assert listed(review(tool)) == ["c2"]


def test_narrowing_tells_how_many_were_left_out(changed: Tool) -> None:
    by_word = review(changed, query="監査")
    by_kind = review(changed, kind="inference")

    assert listed(by_word) == ["c5"]
    assert "ほかに 1 件が、query・scope・kind に合わずに外れた" in by_word
    assert listed(by_kind) == []
    assert "ほかに 2 件が、" in by_kind
    assert "外れた" not in review(changed, query="  ")
    assert review(changed, query="？").startswith("rejected: empty_query")


def test_the_list_is_returned_by_the_command_too(
    kb: KnowledgeBase, changed: Tool, capsys: pytest.CaptureFixture[str]
) -> None:
    kb.close()
    capsys.readouterr()

    assert main(["call", "search", json.dumps({"needs_review": True})]) == 0

    reply = capsys.readouterr().out
    assert counts(reply) == (1, 1)
    assert listed(reply) == ["c3", "c5"]


def test_the_list_is_in_english(changed: Tool, english: None) -> None:
    reply = review(changed)

    assert reply.splitlines()[:2] == [
        "Claims that need review (a claim they rest on was closed): 1 in total",
        "Decisions to check by hand (no reason is linked, so relkb cannot tell whether one changed): 1 in total",
    ]
    assert listed(reply) == ["c3", "c5"]


def test_an_ordinary_search_keeps_its_mark_after_the_recheck(
    changed: Tool, clock: FakeClock
) -> None:
    before = changed("search", query="待ち行列")
    clock.now += timedelta(minutes=5)
    changed("recheck", id="c3", source=DANA)
    after = changed("search", query="待ち行列")

    def text(reply: str) -> str:
        return re.sub(r"id=\w+", "", reply)

    assert text(before) == text(after)
    assert (
        changed("search")
        == changed("search", query=None)
        == "rejected: empty_query\nempty_query: query を渡す（省けない）"
    )
    assert "⚠ 根拠が閉じている: c1" in after


def test_without_the_call_log_a_recheck_on_a_later_day_still_counts(
    kb: KnowledgeBase, clock: FakeClock, changed: Tool
) -> None:
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    changed("recheck", id="c3", source=DANA)
    # 書き出しから作り直した置き場には、呼び出しの記録が無い
    with kb.store._transaction():
        kb.store._rows("MATCH (k:Call) DETACH DELETE k")

    assert counts(review(changed)) == (0, 1)
