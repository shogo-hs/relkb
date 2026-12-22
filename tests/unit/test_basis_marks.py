from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast

from relkb.application.use_cases.read_ops import _basis_marks
from relkb.domain.entities.operations import Procedure
from relkb.domain.entities.records import Claim

from .test_rules import CLAIM


class _Claims:
    """c1 と、閉じた c2 がある主張の保存先。読んだ id を覚える。"""

    def __init__(self) -> None:
        self.asked: list[list[int]] = []

    def claims(self, ids: Sequence[int]) -> list[Claim]:
        self.asked.append(list(ids))
        known = {1: replace(CLAIM, id=1), 2: replace(CLAIM, id=2, closed_at="2026-12-01T00:00:00Z")}
        return [known[i] for i in ids if i in known]


def _procedure(claims: tuple[int, ...]) -> Procedure:
    return cast(Procedure, type("P", (), {"claims": claims})())


def test_a_basis_missing_from_the_claim_store_is_named() -> None:
    marks = _basis_marks(_procedure((1, 9)), cast(Any, _Claims()), lambda claim: False)

    assert marks == [
        "   ⚠ 根拠の主張が見つからない: c9（主張の保存先に無い。根拠を直すなら、decide_procedure の claims に"
        "残す根拠と置き換え先を全部渡し直す。今の根拠は c1、c9）"
    ]


def test_a_procedure_without_bases_reads_no_claims() -> None:
    assert _basis_marks(_procedure(()), cast(Any, None), lambda claim: True) == []


def test_three_basis_marks_come_in_a_fixed_order_and_bases_are_read_once() -> None:
    store = _Claims()

    marks = _basis_marks(_procedure((2, 9, 1, 9)), cast(Any, store), lambda claim: claim.id == 1)

    assert [line.split("（")[0] for line in marks] == [
        "   ⚠ 根拠の主張が閉じている: c2",
        "   ⚠ 根拠の主張が見つからない: c9",
        "   ⚠ 根拠の主張が要再確認: c1",
    ]
    # 重なった c9 は 1 回だけ数え、直接の根拠は 1 回だけ読む
    assert marks[1].endswith("今の根拠は c2、c9、c1）")
    assert store.asked == [[2, 9, 1]]
