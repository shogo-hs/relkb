from dataclasses import replace
from datetime import UTC, date, timedelta, timezone
from typing import Any

import pytest

from relkb.domain.entities.operations import NewStep, Procedure
from relkb.domain.services.procedures import (
    confirmed_on,
    is_overdue,
    procedure_index,
    recheck_due,
    retired_since,
    step_overlap,
)

PROCEDURE = Procedure(
    id=1,
    task="仕様を書く",
    state="adopted",
    made_at="2026-11-01T09:00:00Z",
    decided_at="2026-11-05T09:00:00Z",
    used_at="2026-11-20T09:00:00Z",
    used_ok_at="2026-11-10T09:00:00Z",
    claims=(),
    recheck_days=30,
    replaced_by=None,
)


def test_overlap_counts_matching_names_over_the_longer_list() -> None:
    # 同じ記録から独立に書かせた 2 本（11 件と 12 件）のうち 9 件の名前が合えば 9/12
    left = [f"段階{i}" for i in range(11)]
    right = [f"段階{i}" for i in range(9)] + ["別A", "別B", "別C"]
    assert step_overlap(left, right) == 9 / 12
    assert step_overlap(right, left) == 9 / 12


def test_overlap_ignores_order_and_width_but_counts_repeats() -> None:
    assert step_overlap(["A", "B"], ["ｂ", "a"]) == 1.0
    # 同じ名前が 2 回と 1 回なら、1 回分だけ合う
    assert step_overlap(["A", "A"], ["A", "B"]) == 0.5


def test_overlap_of_empty_lists() -> None:
    assert step_overlap([], []) == 1.0
    assert step_overlap(["A"], []) == 0.0


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"replaced_by": 3}, False),
        ({"replaced_by": 5}, True),
        ({"state": "pending", "recheck_days": None, "replaced_by": 5}, True),
        ({"state": "dropped", "decided_at": "2026-11-15T00:00:00Z"}, False),
        ({"state": "dropped", "decided_at": "2026-11-15T00:00:01Z"}, True),
        ({"state": "dropped", "decided_at": "2026-11-16T00:00:00Z", "recheck_days": None}, False),
        ({"decided_at": "2026-11-16T00:00:00Z"}, False),
    ],
    ids=[
        "fixed-before",
        "fixed-after",
        "draft-fixed-after",
        "dropped-in-the-same-second",
        "dropped-after",
        "dropped-undecided",
        "adopted",
    ],
)
def test_retired_since_the_draft_was_made(change: dict[str, Any], expected: bool) -> None:
    draft = replace(PROCEDURE, id=4, state="pending", made_at="2026-11-15T00:00:00Z")

    assert retired_since(replace(PROCEDURE, **change), draft) is expected


def test_due_starts_from_last_pass_then_decision_then_creation() -> None:
    assert confirmed_on(PROCEDURE, UTC) == "2026-11-10"
    assert confirmed_on(replace(PROCEDURE, used_ok_at=None), UTC) == "2026-11-05"
    assert confirmed_on(replace(PROCEDURE, used_ok_at=None, decided_at=None), UTC) == "2026-11-01"
    assert recheck_due(PROCEDURE, UTC) == "2026-12-10"


def test_procedure_is_overdue_only_after_the_due_day() -> None:
    assert not is_overdue(PROCEDURE, date(2026, 12, 10), UTC)
    assert is_overdue(PROCEDURE, date(2026, 12, 11), UTC)
    endless = replace(PROCEDURE, recheck_days=None)
    assert recheck_due(endless, UTC) is None
    assert not is_overdue(endless, date(2099, 1, 1), UTC)


def test_due_is_counted_from_the_day_in_the_given_zone() -> None:
    tokyo = timezone(timedelta(hours=9))
    # 日本時間では 11/11 の 0 時（UTC では前の日の 15 時）に通った
    passed = replace(PROCEDURE, used_ok_at="2026-11-10T15:00:00Z")

    assert confirmed_on(passed, tokyo) == "2026-11-11"
    assert recheck_due(passed, tokyo) == "2026-12-11"
    assert not is_overdue(passed, date(2026, 12, 11), tokyo)
    assert is_overdue(passed, date(2026, 12, 12), tokyo)


def test_index_holds_task_and_every_part_of_the_steps() -> None:
    steps = [
        NewStep(name="仕様", skill="", body="狙いを", result="ok", ops=()),
        NewStep(name="commit", skill="git-commit", body="", result="ok", ops=()),
    ]
    tokens = procedure_index("業務", steps).split()
    assert {"業務", "仕様", "狙い", "commit", "gitqhqcommit"} <= set(tokens)
