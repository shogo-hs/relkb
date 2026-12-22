from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from typing import Any, cast

from relkb.application.services.quotes import Texts
from relkb.application.services.replies import overdue_check
from relkb.application.use_cases.search import _cached, _cached_locators
from relkb.domain.entities.records import Citation, Claim

from .test_rules import CLAIM


def _claim(claim_id: int) -> Claim:
    return replace(CLAIM, id=claim_id)


def test_cached_claims_ask_the_store_once_per_id_and_remember_missing_ones() -> None:
    asked: list[list[int]] = []

    def read(ids: Sequence[int]) -> list[Claim]:
        asked.append(list(ids))
        return [_claim(i) for i in ids if i != 9]

    known = {1: _claim(1)}
    fetch = _cached(read, known)

    assert [c.id for c in fetch([3, 1, 2, 3, 9])] == [3, 1, 2, 3]
    assert [c.id for c in fetch([2, 9, 4])] == [2, 4]
    # 渡した 1 は聞かず、見つからない 9 も聞き直さない。渡した known は書き換えない
    assert asked == [[3, 2, 9], [4]]
    assert list(known) == [1]


def test_cached_locators_ask_the_store_once_per_id_and_remember_missing_ones() -> None:
    asked: list[list[int]] = []

    def read(ids: Sequence[int]) -> dict[int, str]:
        asked.append(list(ids))
        return {i: f"https://example.com/{i}" for i in ids if i != 9}

    known = {1: "person:山田"}
    locate = _cached_locators(read, known)

    assert locate([1, 2, 9]) == {1: "person:山田", 2: "https://example.com/2"}
    assert locate([9, 2, 3]) == {2: "https://example.com/2", 3: "https://example.com/3"}
    assert asked == [[2, 9], [3]]
    assert known == {1: "person:山田"}


def test_overdue_check_reads_sources_only_for_claims_with_an_interval() -> None:
    asked: list[list[int]] = []

    def locate(ids: Sequence[int]) -> dict[int, str]:
        asked.append(list(ids))
        return dict.fromkeys(ids, "person:山田")

    overdue = overdue_check(date(2026, 12, 26), Texts(cast(Any, None)), locate)
    old = (Citation(7, "引用", "2026-11-25"),)

    assert overdue(replace(CLAIM, recheck_days=None, cites=old)) is False
    assert asked == []
    assert overdue(replace(CLAIM, recheck_days=30, cites=old)) is True
    assert asked == [[7]]
