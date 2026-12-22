from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from relkb.adapters.home import Home, KnowledgeBase

from .conftest import CALLER, FakeClock, fact, git, ids, last_outcome, reason


def test_retire_closes_the_claim_without_a_replacement(
    kb: KnowledgeBase, clock: FakeClock, home: Home
) -> None:
    kb.remember(CALLER, fact("担当は佐藤さん", valid_from="2026-11-01"))
    clock.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    reply = kb.retire(CALLER, "c1", " 異動した ")

    assert reply.ok
    assert reply.text == "c1 を閉じた（2026-12-01 から正しくない）"
    (claim,) = kb.store.claims([1])
    assert (claim.valid_to, claim.closed_at, claim.close_reason) == (
        "2026-12-01",
        "2026-12-01T12:00:00Z",
        "異動した",
    )
    assert kb.store.current_version(1) is None
    assert kb.search(CALLER, "担当").text == "当たる主張は無い"
    assert ids(kb.search(CALLER, "担当", include_closed=True).text) == ["c1"]
    call = kb.store.snapshot(with_calls=True).calls[1]
    assert (call.tool, call.query, call.outcome, call.wrote) == ("retire", "c1", "ok", (1,))
    assert git(home.kb, "log", "-1", "--format=%s") == "retire c1"
    assert '"close_reason":"異動した"' in (home.kb / "claims.jsonl").read_text(encoding="utf-8")


def test_retire_takes_the_day_the_claim_stopped_being_true(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("担当は佐藤さん", valid_from="2026-11-01"))

    kb.retire(CALLER, "c1", "異動した", valid_to="2026-11-01")

    assert kb.store.claims([1])[0].valid_to == "2026-11-01"


def test_was_wrong_empties_the_period_and_ignores_valid_to(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("担当は佐藤さん", valid_from="2026-11-10"))

    # valid_to は使わないので、未来の日付でも読めない値でも断らない
    reply = kb.retire(CALLER, "c1", "聞き違い", valid_to="明日", was_wrong=True)

    assert reply.text == "c1 を閉じた（最初から誤り。正しかった期間は無い）"
    assert kb.store.claims([1])[0].valid_to == "2026-11-10"


def test_retire_reports_claims_based_on_the_retired_one(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )

    reply = kb.retire(CALLER, "c1", "提供が終わった")

    assert reply.text.splitlines()[1] == (
        "c1 を根拠にしていた主張がある: c2（中身を確かめて見直す）"
    )


@pytest.mark.parametrize(
    ("claim_id", "options", "expected"),
    [
        ("c9", {}, "not_found"),
        ("c2", {}, "already_closed"),
        ("c1", {"reason": "  "}, "no_reason"),
        ("c1", {"valid_to": "2026-11-26"}, "bad_date"),
        ("c1", {"valid_to": "11/25"}, "bad_date"),
        ("c1", {"valid_to": "2026-11-09"}, "bad_date"),
        ("C 1", {}, "bad_value"),
        ("c2", {"reason": ""}, "no_reason"),
        ("x", {"reason": "", "valid_to": "明日"}, "bad_value,bad_date,no_reason"),
    ],
)
def test_retire_rejections(
    kb: KnowledgeBase, claim_id: str, options: dict[str, Any], expected: str
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円", valid_from="2026-11-10"))
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.retire(CALLER, "c2", "異動した")
    before = kb.store.snapshot(with_calls=False)

    reply = kb.retire(CALLER, claim_id, **{"reason": "やめた", **options})

    assert reason(reply) == f"rejected: {expected}"
    assert last_outcome(kb) == expected
    # どの主張を閉じようとしたかは、断ったときも記録に残る
    assert kb.store.snapshot(with_calls=True).calls[-1].query == claim_id
    assert kb.store.snapshot(with_calls=False) == before


def test_rejections_explain_how_to_fix(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円", valid_from="2026-11-10"))
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.retire(CALLER, "c2", "異動した")

    assert "置き換え先は無い（やめた主張）" in kb.retire(CALLER, "c2", "もう一度").text
    too_early = kb.retire(CALLER, "c1", "やめた", valid_to="2026-11-09").text
    assert "2026-11-10" in too_early
    assert "was_wrong" in too_early


def test_retiring_a_wrong_replacement_says_the_replaced_claim_stays_closed(
    kb: KnowledgeBase,
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    replacing = {"replaces": "c1", "replace_reason": "値上げ", "valid_from": "2026-11-25"}
    kb.remember(CALLER, fact("料金は月 9,800 円に上がった", **replacing))

    reply = kb.retire(CALLER, "c2", "誤報だった", was_wrong=True)

    assert reply.text.splitlines() == [
        "c2 を閉じた（最初から誤り。正しかった期間は無い）",
        "c2 が置き換えていた c1 は閉じたまま。そちらが今も正しいなら、覚え直す",
    ]
    # 置き換えられた主張は、連なりの先がやめられていても「やめた主張」とは案内しない
    closed = kb.retire(CALLER, "c1", "もう一度").text
    assert "置き換えた先も閉じていて、今の有効な主張は無い（history c1 で経緯を見る）" in closed


def test_retiring_a_replacement_that_was_true_does_not_mention_the_replaced_claim(
    kb: KnowledgeBase,
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    replacing = {"replaces": "c1", "replace_reason": "値上げ", "valid_from": "2026-11-25"}
    kb.remember(CALLER, fact("料金は月 9,800 円に上がった", **replacing))

    reply = kb.retire(CALLER, "c2", "提供が終わった")

    assert reply.text == "c2 を閉じた（2026-11-25 から正しくない）"


def test_failed_retire_leaves_nothing_behind(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb.remember(CALLER, fact("担当は佐藤さん"))
    before = kb.store.snapshot(with_calls=True)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("記録の途中で落ちた")

    monkeypatch.setattr(kb.store, "_write_call", fail)
    with pytest.raises(RuntimeError):
        kb.retire(CALLER, "c1", "異動した")

    # 主張だけが閉じて、呼び出しの記録が無い、という状態にならない
    assert kb.store.snapshot(with_calls=True) == before


def test_retire_succeeds_even_when_the_export_cannot_be_written(
    kb: KnowledgeBase, home: Home
) -> None:
    kb.remember(CALLER, fact("担当は佐藤さん"))
    (home.kb / "claims.jsonl.tmp").mkdir()

    reply = kb.retire(CALLER, "c1", "異動した")

    assert reply.ok
    assert reply.text.splitlines()[1].startswith("書き出しに失敗した")
    assert kb.store.claims([1])[0].closed_at is not None


def test_closed_dependents_are_not_reported(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )
    kb.retire(CALLER, "c2", "契約をやめた")

    reply = kb.retire(CALLER, "c1", "提供が終わった")

    # 見直す相手は有効な主張だけ。閉じた主張は並べない
    assert len(reply.text.splitlines()) == 1


def test_today_is_the_date_on_the_machine_not_in_utc(kb: KnowledgeBase, clock: FakeClock) -> None:
    # 日本の朝 8 時は、UTC ではまだ前の日
    clock.now = datetime(2026, 11, 26, 8, 0, tzinfo=timezone(timedelta(hours=9)))

    assert kb.remember(CALLER, fact("担当は佐藤さん", valid_from="2026-11-26")).ok
    assert kb.retire(CALLER, "c1", "異動した").ok

    (claim,) = kb.store.claims([1])
    assert (claim.valid_to, claim.cites[0].at) == ("2026-11-26", "2026-11-26")
    assert (claim.recorded_at, claim.closed_at) == ("2026-11-25T23:00:00Z", "2026-11-25T23:00:00Z")


def test_a_claim_from_a_zone_that_is_already_tomorrow_can_be_closed(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    # 日付が先に変わる場所で覚えた主張を、まだ前の日の場所で閉じる
    clock.now = datetime(2026, 11, 26, 8, 0, tzinfo=timezone(timedelta(hours=14)))
    assert kb.remember(CALLER, fact("担当は佐藤さん")).ok
    clock.now = clock.now.astimezone(timezone(timedelta(hours=-8)))

    assert kb.retire(CALLER, "c1", "異動した").ok

    (claim,) = kb.store.claims([1])
    assert (claim.valid_from, claim.valid_to) == ("2026-11-26", "2026-11-26")
