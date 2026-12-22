from datetime import UTC, datetime, timedelta, timezone

import pytest

from relkb.adapters.home import KnowledgeBase

from .conftest import CALLER, SOURCE, FakeClock, content, fact, original

PERSON = {"locator": "person:山田", "quote": "それで進めて"}
PAGE = {"locator": "https://example.com/doc", "quote": "料金は月 100 円と書いてある"}
OTHER_LINE = "別の箇所にも料金が書いてある"
OVERDUE = (
    "   ⚠ 要再確認（期限 2026-12-25 を過ぎた。出所を読み直し、"
    "今も正しければ recheck、変わっていれば remember の replaces）"
)
NO_PERSON = (
    "   ⚠ 人の確認なし（出所に person: が無い。人に確かめたら、"
    "recheck で person:<名前> の出所を足す）"
)


def marks(kb: KnowledgeBase, query: str, *, include_closed: bool = False) -> list[str]:
    reply = kb.search(CALLER, query, include_closed=include_closed)
    return [line for line in content(reply.text) if "⚠" in line]


def test_fact_is_marked_only_after_its_recheck_day_has_passed(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))

    clock.now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    assert marks(kb, "料金") == []
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert marks(kb, "料金") == [OVERDUE]


def test_recheck_removes_the_mark(kb: KnowledgeBase, clock: FakeClock) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    kb.recheck(CALLER, "c1", {"locator": "docs/price.md", "quote": "月額 100 円"})

    assert marks(kb, "料金") == []
    assert "確かめた日 2026-12-26" in kb.search(CALLER, "料金").text


def test_claim_without_an_interval_is_not_marked_as_overdue(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(
        CALLER,
        fact("保存先はフォルダの形にする", kind="decision", recheck_days=None, sources=[PERSON]),
    )

    clock.now = datetime(2036, 1, 1, 12, 0, tzinfo=UTC)
    assert marks(kb, "保存先") == []


def test_claim_is_marked_when_its_basis_is_closed(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            sources=[PERSON],
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )
    assert marks(kb, "契約") == []

    kb.retire(CALLER, "c1", "提供が終わった")

    assert marks(kb, "契約") == ["   ⚠ 根拠が閉じている: c1（history で経緯を見て見直す）"]


@pytest.mark.parametrize(
    ("kind", "sources", "expected"),
    [
        ("decision", [SOURCE], [NO_PERSON]),
        ("lesson", [SOURCE], [NO_PERSON]),
        ("decision", [SOURCE, PERSON], []),
        ("procedure", [SOURCE], []),
        ("fact", [SOURCE], []),
    ],
)
def test_decision_or_lesson_without_a_person_is_marked(
    kb: KnowledgeBase, kind: str, sources: list[dict[str, str]], expected: list[str]
) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", kind=kind, sources=sources))

    assert marks(kb, "保存先") == expected


def test_marks_are_listed_in_a_fixed_order(kb: KnowledgeBase, clock: FakeClock) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )
    kb.retire(CALLER, "c1", "提供が終わった")
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    assert marks(kb, "契約") == [
        OVERDUE,
        "   ⚠ 根拠が閉じている: c1（history で経緯を見て見直す）",
        NO_PERSON,
    ]


def test_closed_claim_carries_only_the_closed_mark(kb: KnowledgeBase, clock: FakeClock) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", kind="decision"))
    kb.retire(CALLER, "c1", "やり方を変えた")
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    assert marks(kb, "保存先", include_closed=True) == ["   ⚠ 閉じた: やり方を変えた"]


def test_recheck_with_a_person_removes_the_no_person_mark(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", kind="decision", recheck_days=None))
    assert marks(kb, "保存先") == [NO_PERSON]

    kb.recheck(CALLER, "c1", PERSON)

    assert marks(kb, "保存先") == []


@pytest.mark.parametrize("locator", ["Person:山田", "ｐｅｒｓｏｎ：山田", " person : 山田 "])
def test_person_is_recognized_however_it_is_spelled(kb: KnowledgeBase, locator: str) -> None:
    kb.remember(
        CALLER,
        fact(
            "保存先はフォルダの形にする",
            kind="decision",
            recheck_days=None,
            sources=[{"locator": locator, "quote": "それで進めて"}],
        ),
    )

    assert marks(kb, "保存先") == []
    # 書き方が違っても同じ人の出所になり、その出所で探せる
    assert kb.store.locators([1]) == {1: "person:山田"}
    assert "c1 [決定]" in kb.search(CALLER, "person:山田").text


def test_same_basis_listed_twice_is_marked_once(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    basis = {"claim": "c1", "effect": "契約を決めた"}
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            sources=[PERSON],
            based_on=[basis, {**basis, "effect": "人数も決めた"}],
        ),
    )
    kb.retire(CALLER, "c1", "提供が終わった")

    assert marks(kb, "契約") == ["   ⚠ 根拠が閉じている: c1（history で経緯を見て見直す）"]


def test_each_hit_is_checked_against_its_own_basis(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("席は 30 ある"))
    for text, basis in (("契約は全員ぶんにする", "c1"), ("契約の席は増やさない", "c2")):
        kb.remember(
            CALLER,
            fact(
                text,
                kind="decision",
                sources=[PERSON],
                based_on=[{"claim": basis, "effect": "決め手になった"}],
            ),
        )
    kb.retire(CALLER, "c2", "席が減った")
    kb.retire(CALLER, "c1", "提供が終わった")

    lines = content(kb.search(CALLER, "契約", kind="decision").text)

    # 当たりが 2 件あっても、それぞれの根拠が閉じているかを見る
    assert [line for line in lines if "⚠" in line] == [
        "   ⚠ 根拠が閉じている: c1（history で経緯を見て見直す）",
        "   ⚠ 根拠が閉じている: c2（history で経緯を見て見直す）",
    ] or [line for line in lines if "⚠" in line] == [
        "   ⚠ 根拠が閉じている: c2（history で経緯を見て見直す）",
        "   ⚠ 根拠が閉じている: c1（history で経緯を見て見直す）",
    ]


def test_search_lists_a_source_once_and_shows_the_confirmed_day_only_with_an_interval(
    kb: KnowledgeBase,
) -> None:
    original(kb, PAGE["locator"], f"{PAGE['quote']}\n{OTHER_LINE}\n")
    kb.remember(CALLER, fact("料金は月 100 円", sources=[PAGE]))
    # 書き方の違う同じ URL は、1 つの出所にそろう
    assert kb.recheck(
        CALLER, "c1", {"locator": "HTTPS://Example.com/doc/#top", "quote": OTHER_LINE}
    ).ok
    kb.remember(
        CALLER,
        fact("保存先はフォルダの形にする", kind="decision", recheck_days=None, sources=[PERSON]),
    )

    assert content(kb.search(CALLER, "料金").text)[1] == (
        "   一致 100% / 2026-11-25〜（記録した日と同じ。実際の開始日とは限らない） / 確かめた日 2026-11-25 / 出所: https://example.com/doc"
    )
    assert (
        content(kb.search(CALLER, "保存先").text)[1]
        == "   一致 100% / 2026-11-25〜 / 出所: person:山田"
    )


def test_overdue_is_counted_by_the_date_on_the_machine(kb: KnowledgeBase, clock: FakeClock) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    # 期限は 2026-12-25。日本の 12-26 の朝 8 時は、UTC ではまだ 12-25
    clock.now = datetime(2026, 12, 26, 8, 0, tzinfo=timezone(timedelta(hours=9)))

    assert marks(kb, "料金") == [OVERDUE]
    late = kb.recheck(CALLER, "c1", {**SOURCE, "quote": "別の箇所", "at": "2026-11-25"})
    assert late.text.splitlines()[1].startswith("期限を過ぎたまま")


def test_several_closed_bases_entities_and_sources_are_listed_on_one_line(
    kb: KnowledgeBase,
) -> None:
    original(kb, PAGE["locator"], f"{PAGE['quote']}\n")
    kb.remember(CALLER, fact("料金は月 100 円", sources=[PAGE]))
    kb.remember(CALLER, fact("席は 30 ある", sources=[PAGE]))
    kb.remember(
        CALLER,
        fact(
            "契約は全員ぶんにする",
            kind="decision",
            recheck_days=None,
            sources=[PERSON, PAGE],
            about=[
                {"name": "契約", "definition": "サービスの契約"},
                {"name": "席", "definition": "利用者の数"},
            ],
            based_on=[
                {"claim": "c1", "effect": "安かった"},
                {"claim": "c2", "effect": "人数が決まった"},
            ],
        ),
    )
    kb.retire(CALLER, "c1", "提供が終わった")
    kb.retire(CALLER, "c2", "席が減った")

    assert content(kb.search(CALLER, "全員ぶん").text)[:3] == [
        "c3 [決定] 契約は全員ぶんにする",
        "   一致 100% / 2026-11-25〜 / 対象: 契約、席 / 出所: https://example.com/doc、person:山田",
        "   ⚠ 根拠が閉じている: c1、c2（history で経緯を見て見直す）",
    ]


def _chain(kb: KnowledgeBase) -> None:
    """c1 事実 ← c2 推論 ← c3 推論 の 2 段のつながりを作る。"""
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん使える",
            kind="inference",
            based_on=[{"claim": "c1", "effect": "安さの前提"}],
        ),
    )
    kb.remember(
        CALLER,
        fact(
            "研修は全員で組める",
            kind="inference",
            based_on=[{"claim": "c2", "effect": "人数の前提"}],
        ),
    )


def test_inference_is_marked_when_a_basis_two_steps_away_is_closed(kb: KnowledgeBase) -> None:
    _chain(kb)
    assert marks(kb, "研修") == []

    reply = kb.retire(CALLER, "c1", "提供が終わった")

    assert "c1 を根拠にしていた主張がある: c2、c3（c2 経由）（中身を確かめて見直す）" in reply.text
    assert marks(kb, "安い") == ["   ⚠ 根拠が閉じている: c1（history で経緯を見て見直す）"]
    assert marks(kb, "研修") == [
        "   ⚠ 根拠が閉じている: c1（c2 経由）（history で経緯を見て見直す）"
    ]


def test_mark_points_at_the_nearest_closed_basis(kb: KnowledgeBase) -> None:
    _chain(kb)
    kb.retire(CALLER, "c1", "提供が終わった")
    kb.retire(CALLER, "c2", "前提が崩れた")

    # 閉じた c2 から見直すので、その先の c1 は並べない
    assert marks(kb, "研修") == ["   ⚠ 根拠が閉じている: c2（history で経緯を見て見直す）"]


BASIS_OVERDUE = (
    "（根拠の出所を読み直し、今も正しければ recheck、変わっていれば remember の "
    "replaces をしてから、この主張を見直す）"
)


def _decision_on_c1(kb: KnowledgeBase) -> None:
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            recheck_days=None,
            sources=[PERSON],
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )


def test_claim_is_marked_when_its_basis_is_overdue(kb: KnowledgeBase, clock: FakeClock) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    _decision_on_c1(kb)

    clock.now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    assert marks(kb, "契約") == []
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert marks(kb, "契約") == [f"   ⚠ 根拠が要再確認: c1{BASIS_OVERDUE}"]

    kb.recheck(CALLER, "c1", {"locator": "docs/price.md", "quote": "月額 100 円"})

    assert marks(kb, "契約") == []


def test_overdue_basis_two_steps_away_names_the_first_step(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    for text, basis in [("安いので全員ぶん使える", "c1"), ("研修は全員で組める", "c2")]:
        kb.remember(
            CALLER,
            fact(
                text,
                kind="inference",
                recheck_days=None,
                based_on=[{"claim": basis, "effect": "前提"}],
            ),
        )
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    assert marks(kb, "研修") == [f"   ⚠ 根拠が要再確認: c1（c2 経由）{BASIS_OVERDUE}"]


def test_a_basis_rechecked_only_from_a_note_stays_overdue(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    _decision_on_c1(kb)
    reply = kb.write_doc(CALLER, "まとめ", "料金は月 100 円のまま\n")
    locator = reply.text.split(" を置いた")[0]
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    # 根拠の c1 にはまとめ以外の出所があるので、まとめの引用では確かめた日が進まない
    assert kb.recheck(CALLER, "c1", {"locator": locator, "quote": "料金は月 100 円のまま"}).ok

    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert marks(kb, "契約") == [f"   ⚠ 根拠が要再確認: c1{BASIS_OVERDUE}"]


def test_closed_and_overdue_bases_are_listed_in_a_fixed_order(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("席は 30 ある"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            recheck_days=None,
            sources=[PERSON],
            based_on=[{"claim": "c1", "effect": "料金"}, {"claim": "c2", "effect": "席"}],
        ),
    )
    kb.retire(CALLER, "c2", "席が減った")
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    assert marks(kb, "契約") == [
        "   ⚠ 根拠が閉じている: c2（history で経緯を見て見直す）",
        f"   ⚠ 根拠が要再確認: c1{BASIS_OVERDUE}",
    ]


def test_all_four_claim_and_basis_marks_come_in_a_fixed_order(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("席は 30 ある"))
    # 人の出所の無い決定で、自分も期限を持つ
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            based_on=[{"claim": "c1", "effect": "料金"}, {"claim": "c2", "effect": "席"}],
        ),
    )
    kb.retire(CALLER, "c2", "席が減った")
    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    assert marks(kb, "契約") == [
        OVERDUE,
        "   ⚠ 根拠が閉じている: c2（history で経緯を見て見直す）",
        f"   ⚠ 根拠が要再確認: c1{BASIS_OVERDUE}",
        NO_PERSON,
    ]
