"""見直しの一覧（search の needs_review。ADR 0045）を、ツールとコマンドを通して確かめる。"""

import asyncio
import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import product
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


def left_out(text: str) -> tuple[int, int]:
    """確かめ済みなので外した件数（前提が閉じた主張・理由のつながっていない決定）。"""
    linked = re.search(r"閉じたあとに recheck した主張が、全体で (\d+) 件", text)
    unlinked = re.search(r"書いたあとに recheck した決定が、全体で (\d+) 件", text)
    return int(linked[1]) if linked else 0, int(unlinked[1]) if unlinked else 0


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
    # 外した物は、件数で残す
    assert left_out(reply) == (1, 1)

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


def test_rechecking_only_the_inference_keeps_the_decision_above_it(
    tool: Tool, clock: FakeClock
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    claim(tool, "待ち行列を作らない", "c2")
    change(tool, "c1", "Acme の無料枠は 1 分 90 回まで")
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c2", source=PAGE)

    reply = review(tool)
    assert listed(reply) == ["c3"]
    assert left_out(reply) == (1, 0)


def test_the_decision_that_replaced_its_own_basis_stays_until_rechecked(
    tool: Tool, clock: FakeClock
) -> None:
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

    reply = review(tool)
    assert listed(reply) == ["c3", "c2"]
    assert "   今は: この主張。自分が置き換えた版を、根拠の先に持つ\nc2 [事実]" in reply
    clock.now += timedelta(minutes=5)
    tool("recheck", id="c3", source=DANA)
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


def test_without_the_call_log_a_rechecked_claim_is_listed_again(
    kb: KnowledgeBase, clock: FakeClock, changed: Tool
) -> None:
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    changed("recheck", id="c3", source=DANA)
    changed("recheck", id="c5", source=DANA)
    assert counts(review(changed)) == (0, 0)
    # 書き出しから作り直した置き場には、呼び出しの記録が無い
    with kb.store._transaction():
        kb.store._rows("MATCH (k:Call) DETACH DELETE k")

    assert counts(review(changed)) == (1, 1)


def test_what_was_left_out_is_counted_on_every_page_and_when_narrowed(
    changed: Tool, clock: FakeClock
) -> None:
    claim(changed, "書き出しは週に 1 回にする")
    clock.now += timedelta(minutes=5)
    for number in ("c3", "c5"):
        changed("recheck", id=number, source=DANA)

    for more in ({}, {"offset": 1}, {"query": "書き出し"}, {"kind": "inference"}):
        assert left_out(review(changed, **more)) == (1, 1), more


def orders() -> list[tuple[bool, tuple[str, ...]]]:
    """前提の変化（0〜2 回）・決定を書く時・recheck の時（無し・変化の前・間・後）の、ありうる順番を全部並べる。

    決定は変化の前・間・後のどこでも書き、recheck は書いたあとのどこにも置く。1 回目の点検で見つかった場面は
    書く→変わる→確かめる→また変わる、2 回目の場面は、間接で、変わる→書く。
    """
    found = []
    for indirect, changes in product((False, True), range(3)):
        for written in range(changes + 1):
            steps = ["変わる"] * changes
            steps.insert(written, "書く")
            found.append((indirect, tuple(steps)))
            found += [
                (indirect, (*steps[:at], "確かめる", *steps[at:]))
                for at in range(written + 1, len(steps) + 1)
            ]
    return found


@pytest.mark.parametrize("days", [0, 5], ids=["same_day", "days_apart"])
@pytest.mark.parametrize(("indirect", "steps"), orders())
def test_a_decision_marked_by_search_is_listed_or_counted_as_left_out(
    tool: Tool, clock: FakeClock, indirect: bool, steps: tuple[str, ...], days: int
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    latest = 1
    if indirect:
        claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    made = 1 + indirect
    decision = ""
    for number, step in enumerate(steps):
        clock.now += timedelta(days=days, minutes=5)
        if step == "変わる":
            change(tool, f"c{latest}", f"Acme の無料枠は 1 分 {60 - number} 回まで")
            latest = made = made + 1
        elif step == "書く":
            claim(tool, "待ち行列を作らない", "c2" if indirect else f"c{latest}")
            made += 1
            decision = f"c{made}"
        else:
            tool("recheck", id=decision, source=DANA | {"quote": "今のままでよい"})

    found = tool("search", query="待ち行列を作らない", kind="decision")
    marked = "根拠が閉じている" in found
    # kind で絞っても、外した件数は全体で数える。確かめたのは決定だけなので、あれば決定の分
    reply = review(tool, kind="decision")
    shown, left = listed(reply) == [decision], left_out(reply) == (1, 0)

    assert counts(reply) == (shown, 0)
    assert shown + left == marked
    # 間接なら、書く前の変化も、まだ見直していない推論の下に残っている
    unseen = steps if indirect else steps[steps.index("書く") :]
    after = unseen[unseen.index("確かめる") :] if "確かめる" in steps else unseen
    assert shown == ("変わる" in after)


def test_a_missing_query_is_named_beside_other_bad_input(tool: Tool) -> None:
    missing = "\nempty_query: query を渡す（省けない）\n"

    assert missing in tool("search", q="待ち行列")
    assert missing in tool("search", query=None, limit="3")
    assert "empty_query" not in tool("search", needs_review=True, limit="3")
    assert "empty_query" not in tool("search", query="待ち行列", limit="3")


def test_asking_for_closed_claims_in_the_list_is_refused(changed: Tool) -> None:
    assert review(changed, include_closed=True) == (
        "rejected: bad_value\n"
        "bad_value: needs_review の一覧に、閉じた主張は出ない。"
        "閉じた主張も見るなら、needs_review を省いて、query か since・until と一緒に include_closed を渡す"
    )
    assert "c1 [" in changed("search", query="無料枠", include_closed=True)
    assert "（閉じた）" in changed("search", since="2000-01-01", include_closed=True)


def test_a_recheck_from_a_note_takes_the_decision_off_too(changed: Tool, clock: FakeClock) -> None:
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    written = changed("write_doc", title="同期の見直し", body="60 回でも待ち行列は要らない。")
    number = re.search(r"d\d+", written)
    assert number is not None, written
    note = {"locator": f"doc:{number[0]}", "quote": "60 回でも待ち行列は要らない。"}
    # まとめへの引用は確かめた日には数えないが、今のままでよいと確かめた記録にはなる
    reply = changed("recheck", id="c3", source=note)
    assert "まとめへの引用は確かめた日に数えない" in reply
    found = review(changed)
    assert listed(found) == ["c5"]
    assert left_out(found) == (1, 0)


def test_an_old_source_counts_when_the_decision_was_written_after_the_change(
    tool: Tool, clock: FakeClock
) -> None:
    fact(tool, "Acme の無料枠は 1 分 100 回まで")
    claim(tool, "夜の同期は無料枠に収まる", "c1", kind="inference")
    change(tool, "c1", "Acme の無料枠は 1 分 60 回まで")
    clock.now += timedelta(days=5)
    claim(tool, "待ち行列を作らない", "c2")
    assert listed(review(tool, kind="decision")) == ["c4"]

    clock.now += timedelta(days=5)
    tool("recheck", id="c4", source=DANA | {"quote": "前に聞いた話", "at": "2026-11-01"})

    # 決定を書いたときの出所が変化より新しいので、足した出所が古くても見分けられない。件数には残る
    found = review(tool, kind="decision")
    assert listed(found) == []
    assert left_out(found) == (1, 0)
