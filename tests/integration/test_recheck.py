from datetime import UTC, datetime
from typing import Any

import pytest

from relkb.adapters.home import Home, KnowledgeBase
from relkb.domain.entities.records import Citation

from .conftest import CALLER, SOURCE, FakeClock, fact, git, last_outcome, original, reason

PAGE = {"locator": "https://example.com/price/", "quote": "料金は月額 100 円（税込み）"}


def page(kb: KnowledgeBase) -> None:
    """PAGE の原文を置く（確かめた日は、どのテストの引用の日付よりもあと）。"""
    original(kb, "https://example.com/price", f"{PAGE['quote']}\n", "2026-12-31T00:00:00Z")


def test_recheck_adds_a_source_and_moves_the_confirmed_day(
    kb: KnowledgeBase, clock: FakeClock, home: Home
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    page(kb)
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

    reply = kb.recheck(CALLER, "c1", PAGE)

    assert reply.ok
    assert reply.text == "c1 を再確認した（確かめた日 2026-12-20。次の期限 2027-01-19）"
    (claim,) = kb.store.claims([1])
    assert claim.cites == (
        Citation(1, "原文のままの引用", "2026-11-25"),
        Citation(2, "料金は月額 100 円（税込み）", "2026-12-20"),
    )
    assert (claim.text, claim.closed_at) == ("料金は月 100 円", None)
    # 場所は、覚えるときと同じ形にそろえる
    assert kb.store.locators([2]) == {2: "https://example.com/price"}
    call = kb.store.snapshot(with_calls=True).calls[-1]
    assert (call.tool, call.query, call.outcome, call.wrote, call.at) == (
        "recheck",
        "c1",
        "ok",
        (1,),
        "2026-12-20T12:00:00Z",
    )
    assert git(home.kb, "log", "-1", "--format=%s") == "recheck c1"
    assert '"at":"2026-12-20"' in (home.kb / "claims.jsonl").read_text(encoding="utf-8")


def test_recheck_with_an_earlier_day_does_not_move_the_confirmed_day_back(
    kb: KnowledgeBase,
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    page(kb)

    reply = kb.recheck(CALLER, "c1", {**PAGE, "at": "2026-11-01"})

    assert reply.text == "c1 を再確認した（確かめた日 2026-11-25。次の期限 2026-12-25）"


def test_recheck_with_an_old_day_says_the_claim_is_still_overdue(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    page(kb)
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    reply = kb.recheck(CALLER, "c1", {**PAGE, "at": "2026-11-26"})

    assert reply.text.splitlines() == [
        "c1 を再確認した（確かめた日 2026-11-26。次の期限 2026-12-26）",
    ]
    late = kb.recheck(CALLER, "c1", {**PAGE, "at": "2026-11-25"})
    assert late.text.splitlines()[1:] == []
    clock.now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    still = kb.recheck(CALLER, "c1", {**PAGE, "at": "2026-11-20"})
    assert still.text.splitlines()[1:] == [
        "期限を過ぎたままなので、要再確認の印は消えない。at に、確かめ直した日を渡す"
    ]


def test_recheck_of_a_claim_without_an_interval_says_so(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", kind="decision", recheck_days=None))

    reply = kb.recheck(CALLER, "c1", {"locator": "person:山田", "quote": "そのままで"})

    assert reply.text == "c1 を再確認した（確かめた日 2026-11-25。再確認の期限は無い）"


def test_same_source_quote_and_day_are_stored_once(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))

    assert kb.recheck(CALLER, "c1", SOURCE).ok
    assert len(kb.store.claims([1])[0].cites) == 1


@pytest.mark.parametrize(
    ("claim_id", "source", "expected"),
    [
        ("c9", PAGE, "not_found"),
        ("c2", PAGE, "already_closed"),
        ("c1", {"locator": "https://example.com/price", "quote": " "}, "no_source"),
        ("c1", {"quote": "場所が無い"}, "no_source"),
        ("c1", {"locator": "https://example.com/price"}, "no_source"),
        ("c1", {**PAGE, "at": "2026-11-26"}, "bad_date"),
        ("c1", {**PAGE, "at": "11/25"}, "bad_date"),
        ("1", PAGE, "bad_value"),
        ("c2", {"quote": ""}, "no_source"),
        ("x", {"at": "明日"}, "bad_value,bad_date,no_source"),
    ],
)
def test_recheck_rejections(
    kb: KnowledgeBase, claim_id: str, source: dict[str, Any], expected: str
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.retire(CALLER, "c2", "異動した")
    before = kb.store.snapshot(with_calls=False)

    reply = kb.recheck(CALLER, claim_id, source)

    assert reason(reply) == f"rejected: {expected}"
    assert last_outcome(kb) == expected
    # どの主張を確かめようとしたかは、断ったときも記録に残る
    assert kb.store.snapshot(with_calls=True).calls[-1].query == claim_id
    assert kb.store.snapshot(with_calls=False) == before


def test_already_closed_points_to_the_current_claim(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "料金は月 9,800 円に上がった",
            replaces="c1",
            replace_reason="値上げ",
            valid_from="2026-11-25",
        ),
    )

    assert "今の有効な主張は c2" in kb.recheck(CALLER, "c1", PAGE).text


def test_failed_recheck_leaves_nothing_behind(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    before = kb.store.snapshot(with_calls=True)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("記録の途中で落ちた")

    monkeypatch.setattr(kb.store, "_write_call", fail)
    with pytest.raises(RuntimeError):
        kb.recheck(CALLER, "c1", PAGE)

    # 出所だけが足されて、呼び出しの記録が無い、という状態にならない
    assert kb.store.snapshot(with_calls=True) == before


def test_recheck_succeeds_even_when_the_export_cannot_be_written(
    kb: KnowledgeBase, home: Home
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    page(kb)
    (home.kb / "claims.jsonl.tmp").mkdir()

    reply = kb.recheck(CALLER, "c1", PAGE)

    assert reply.ok
    assert reply.text.splitlines()[1].startswith("書き出しに失敗した")
    assert len(kb.store.claims([1])[0].cites) == 2
