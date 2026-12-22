from collections.abc import Sequence, Set
from dataclasses import replace
from datetime import date

import pytest

from relkb.domain.entities.records import Basis, Citation, Claim
from relkb.domain.services.freshness import (
    StaleBases,
    all_dependents,
    confirmed_on,
    is_overdue,
    lacks_person,
    recheck_due,
    stale_bases,
    stale_claims,
)

from .test_rules import CLAIM


def test_confirmed_day_is_the_latest_citation() -> None:
    claim = replace(
        CLAIM,
        cites=(Citation(1, "v1.2.0", "2026-11-25"), Citation(1, "v1.2.0", "2026-12-20")),
    )

    assert confirmed_on(claim, set()) == "2026-12-20"
    assert recheck_due(claim, set()) == "2027-01-19"


def test_quotes_from_notes_do_not_count_unless_the_claim_has_only_notes() -> None:
    # 出所 1 は URL、2 はまとめ。まとめの新しい引用では確かめた日が進まない
    claim = replace(
        CLAIM,
        cites=(Citation(1, "原文の行", "2026-11-25"), Citation(2, "まとめの行", "2026-12-20")),
    )

    assert confirmed_on(claim, {2}) == "2026-11-25"
    assert recheck_due(claim, {2}) == "2026-12-25"
    assert is_overdue(claim, date(2026, 12, 26), {2})
    # 出所がまとめだけなら、まとめごとに最初に引いた日の中で最も新しい日で数える
    assert confirmed_on(claim, {1, 2}) == "2026-12-20"
    assert confirmed_on(claim, set()) == "2026-12-20"


def test_claim_is_overdue_only_after_the_due_day() -> None:
    # 確かめた日 2026-11-25 ＋ 30 日 = 2026-12-25
    assert recheck_due(CLAIM, set()) == "2026-12-25"
    assert not is_overdue(CLAIM, date(2026, 12, 25), set())
    assert is_overdue(CLAIM, date(2026, 12, 26), set())


def test_claim_without_an_interval_is_never_overdue() -> None:
    claim = replace(CLAIM, recheck_days=None)

    assert recheck_due(claim, set()) is None
    assert not is_overdue(claim, date(2099, 1, 1), set())


@pytest.mark.parametrize(
    ("kind", "locators", "expected"),
    [
        ("decision", ["https://example.com/doc"], True),
        ("lesson", ["notes/memo.md"], True),
        ("decision", ["https://example.com/doc", "person:山田"], False),
        ("lesson", ["Person:山田"], False),
        # 名前の無い person: は、人の確認に数えない
        ("decision", ["person: "], True),
        # 場所の途中に person: があっても、人の出所ではない
        ("decision", ["https://example.com/person:山田"], True),
        ("fact", ["https://example.com/doc"], False),
        ("procedure", ["https://example.com/doc"], False),
    ],
)
def test_only_decisions_and_lessons_need_a_person(
    kind: str, locators: list[str], expected: bool
) -> None:
    assert lacks_person(kind, locators) is expected


def _graph(*edges: tuple[int, int], closed: Set[int] = frozenset()) -> dict[int, Claim]:
    """主張 1〜6 を作り、(a, b) で a が b を根拠にする。"""
    claims = {}
    for i in range(1, 7):
        bases = tuple(Basis(b, "前提") for a, b in edges if a == i)
        claims[i] = replace(
            CLAIM, id=i, based_on=bases, closed_at="2026-11-26T00:00:00Z" if i in closed else None
        )
    return claims


def test_stale_bases_walk_open_claims_and_stop_at_closed_ones() -> None:
    # 1 → 2 → 3(閉) → 4(閉)、1 → 5(閉)、2 → 6 → 3(閉)
    claims = _graph((1, 2), (2, 3), (3, 4), (1, 5), (2, 6), (6, 3), closed={3, 4, 5})
    calls: list[list[int]] = []

    def fetch(ids: Sequence[int]) -> list[Claim]:
        calls.append(list(ids))
        return [claims[i] for i in ids if i in claims]

    # 近い段から。3 は 2 から先に見つかり、4 は閉じた 3 の先なので出さない
    assert stale_bases(claims[1], fetch, _never).closed == [(5, None), (3, 2)]
    # 1 段ずつまとめて読み、読んだ主張は読み直さない
    assert calls == [[2, 5], [3, 6]]


def test_stale_bases_skip_unknown_ids_and_survive_cycles() -> None:
    claims = _graph((1, 2), (2, 1), (2, 9), (2, 3), closed={3})

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    assert stale_bases(claims[1], fetch, _never).closed == [(3, 2)]
    assert stale_bases(claims[4], fetch, _never) == StaleBases([], [])


def test_all_dependents_lists_every_step_with_the_first_step() -> None:
    # 2 と 5 が 1 を、3 が 2 を、4 が 3 と 5 を根拠にしている。1 を根拠にする輪（1 → 4 → 1）も含む
    direct = {1: [2, 5], 2: [3], 3: [4], 5: [4], 4: [1]}

    # 4 は 2 段目（5 経由）で先に見つかる。3 経由の 3 段目では並べ直さない
    assert all_dependents(1, lambda i: direct.get(i, [])) == [(2, None), (5, None), (3, 2), (4, 5)]
    assert all_dependents(6, lambda i: direct.get(i, [])) == []


def test_stale_bases_name_the_first_step_and_keep_every_open_branch() -> None:
    # 1 → 2 → 3 → 4(閉)、1 → 6 → 5(閉)。同じ段に開いた主張が 2 つあり、4 は 3 段先
    claims = _graph((1, 2), (1, 6), (2, 3), (3, 4), (6, 5), closed={4, 5})

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    assert stale_bases(claims[1], fetch, _never).closed == [(5, 6), (4, 2)]


def test_all_dependents_go_past_ones_already_found() -> None:
    # 2 と 3 が 1 を、3 と 4 が 2 を、5 が 4 を根拠にしている。3 は 2 段目でもう一度出てくる
    direct = {1: [2, 3], 2: [3, 4], 4: [5]}

    assert all_dependents(1, lambda i: direct.get(i, [])) == [(2, None), (3, None), (4, 2), (5, 2)]


def test_a_note_only_claim_counts_the_first_quote_of_each_note() -> None:
    # まとめ 1 を 10-01 と 11-20 に、まとめ 2 を 11-05 に引いた。まとめ 1 の引き直しでは進まない
    claim = replace(
        CLAIM,
        cites=(
            Citation(1, "行", "2026-11-20"),
            Citation(1, "行", "2026-10-01"),
            Citation(2, "行", "2026-11-05"),
        ),
    )

    assert confirmed_on(claim, {1, 2}) == "2026-11-05"
    assert confirmed_on(claim, {1}) == "2026-11-05"
    # 引用の並びが日付の順でも、同じまとめの新しい引用では進まない
    ordered = replace(claim, cites=tuple(sorted(claim.cites, key=lambda cite: cite.at)))
    assert confirmed_on(ordered, {1, 2}) == "2026-11-05"


def _never(_: Claim) -> bool:
    return False


def test_stale_bases_go_past_overdue_bases_and_name_the_first_step() -> None:
    # 1 → 2(期限切れ) → 3(期限切れ) → 4(閉)、1 → 5。期限切れの先もたどる
    claims = _graph((1, 2), (2, 3), (3, 4), (1, 5), closed={4})

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    found = stale_bases(claims[1], fetch, lambda claim: claim.id in {2, 3, 4})

    assert found == StaleBases(closed=[(4, 2)], overdue=[(2, None), (3, 2)])


def test_closed_bases_are_not_asked_whether_they_are_overdue() -> None:
    claims = _graph((1, 2), (2, 3), closed={2})
    asked: list[int] = []

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    def overdue(claim: Claim) -> bool:
        asked.append(claim.id)
        return True

    # 閉じた 2 は要再確認に数えず、その先の 3 もたどらない
    assert stale_bases(claims[1], fetch, overdue) == StaleBases(closed=[(2, None)], overdue=[])
    assert asked == []


def test_stale_bases_never_list_the_start_even_when_a_cycle_leads_back() -> None:
    # 1 → 2 → 1。1 も 2 も期限切れでも、起点の 1 は自分の根拠として並べず、読み直しもしない
    claims = _graph((1, 2), (2, 1))
    calls: list[list[int]] = []

    def fetch(ids: Sequence[int]) -> list[Claim]:
        calls.append(list(ids))
        return [claims[i] for i in ids if i in claims]

    found = stale_bases(claims[1], fetch, lambda claim: claim.id in {1, 2})

    assert found == StaleBases(closed=[], overdue=[(2, None)])
    assert calls == [[2]]


def test_stale_bases_read_a_shared_basis_once_and_keep_the_first_path() -> None:
    # 1 → 2 → 4、1 → 3 → 4。4 だけ期限切れ。同じ段に 2 つの経路から届く
    claims = _graph((1, 2), (1, 3), (2, 4), (3, 4))
    calls: list[list[int]] = []
    asked: list[int] = []

    def fetch(ids: Sequence[int]) -> list[Claim]:
        calls.append(list(ids))
        return [claims[i] for i in ids if i in claims]

    def overdue(claim: Claim) -> bool:
        asked.append(claim.id)
        return claim.id == 4

    assert stale_bases(claims[1], fetch, overdue) == StaleBases(closed=[], overdue=[(4, 2)])
    assert calls == [[2, 3], [4]]
    assert asked == [2, 3, 4]


def test_a_basis_reached_through_a_closed_claim_is_still_found_on_an_open_path() -> None:
    # 1 → 2(閉) → 4、1 → 3 → 4(期限切れ)。閉じた 2 の先はたどらないが、開いた 3 の先の 4 は見つける
    claims = _graph((1, 2), (1, 3), (2, 4), (3, 4), closed={2})

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    found = stale_bases(claims[1], fetch, lambda claim: claim.id == 4)

    assert found == StaleBases(closed=[(2, None)], overdue=[(4, 3)])


def test_stale_bases_keep_going_after_a_basis_already_seen_in_the_same_step() -> None:
    # 1 → 2 → 4、1 → 3 → 4、1 → 3 → 5(期限切れ)。2 段目は 4・4・5 の順に並び、重なった 4 の後ろの 5 も見る
    claims = _graph((1, 2), (1, 3), (2, 4), (3, 4), (3, 5))

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    found = stale_bases(claims[1], fetch, lambda claim: claim.id == 5)

    assert found == StaleBases(closed=[], overdue=[(5, 3)])


def test_stale_claims_judge_the_listed_claims_and_walk_past_them() -> None:
    # 列は 3・2・9。3 → 2 → 4(閉)、3 → 5(期限切れ)、5 → 3（輪）。2 は列にもあるので経由なし。9 は無い
    claims = _graph((3, 2), (2, 4), (3, 5), (5, 3), closed={4})

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    found = stale_claims([3, 2, 9], fetch, lambda claim: claim.id in {3, 5})

    assert found == StaleBases(closed=[(4, 2)], overdue=[(3, None), (5, 3)])
    assert stale_claims([], fetch, lambda claim: True) == StaleBases([], [])


def test_stale_claims_stop_at_a_closed_listed_claim() -> None:
    claims = _graph((3, 2), closed={3})

    def fetch(ids: Sequence[int]) -> list[Claim]:
        return [claims[i] for i in ids if i in claims]

    assert stale_claims([3], fetch, lambda claim: True) == StaleBases(
        closed=[(3, None)], overdue=[]
    )
