from datetime import date

import pytest

from relkb.application.services.op_inputs import OpReader
from relkb.domain.entities.operations import NewStep


@pytest.mark.parametrize(
    ("value", "prefix", "number"),
    [("r12", "r", 12), ("Ｏ５", "o", 5), (" p3 ", "p", 3), ("p" + "9" * 15, "p", int("9" * 15))],
)
def test_ref_reads_prefixed_ids(value: str, prefix: str, number: int) -> None:
    reader = OpReader(date(2026, 11, 28))
    assert reader.ref(value, prefix) == number
    assert reader.problems == []


@pytest.mark.parametrize(
    ("value", "prefix"),
    [("c12", "r"), ("o5", "p"), ("12", "o"), ("r", "r"), ("r1a", "r"), ("p" + "9" * 16, "p")],
)
def test_ref_rejects_other_forms(value: str, prefix: str) -> None:
    reader = OpReader(date(2026, 11, 28))
    assert reader.ref(value, prefix) == 0
    assert [p.reason for p in reader.problems] == ["bad_value"]
    assert reader.problems[0].advice.endswith(f"の形で渡す（受け取った値: {value}）")


def test_refs_keep_order_and_drop_repeats_and_bad_ones() -> None:
    reader = OpReader(date(2026, 11, 28))
    assert reader.refs(["o3", "o1", "o3", "x"], "o") == (3, 1)
    assert len(reader.problems) == 1


def test_steps_fill_defaults() -> None:
    reader = OpReader(date(2026, 11, 28))
    steps = reader.steps(
        [
            {"name": "書く", "body": "spec.md に書く", "ops": ["o2", "o1"]},
            {"name": "コミット", "skill": "git-commit", "result": "failed"},
        ]
    )
    assert steps == [
        NewStep(name="書く", skill="", body="spec.md に書く", result="ok", ops=(2, 1)),
        NewStep(name="コミット", skill="git-commit", body="", result="failed", ops=()),
    ]
    assert reader.problems == []


def test_pairs_read_name_and_env() -> None:
    reader = OpReader(date(2026, 11, 28))
    pairs = reader.pairs(
        [
            {"name": "ファイルを書く", "env": "mac"},
            {"name": "ファイルを書く", "env": "mac"},
            {"name": "ファイルを書く", "env": "pi"},
        ]
    )
    assert pairs == [("ファイルを書く", "mac"), ("ファイルを書く", "pi")]
    assert reader.problems == []


def test_pairs_need_both_parts_and_a_limit() -> None:
    reader = OpReader(date(2026, 11, 28))
    reader.pairs([{"name": "書く"}, {"env": "mac"}])
    assert [p.reason for p in reader.problems] == ["bad_value", "bad_value"]
    many = OpReader(date(2026, 11, 28))
    many.pairs([{"name": f"n{i}", "env": "e"} for i in range(21)])
    assert [p.reason for p in many.problems] == ["too_long"]
    edge = OpReader(date(2026, 11, 28))
    edge.pairs([{"name": f"n{i}", "env": "e"} for i in range(20)])
    assert edge.problems == []


def test_missing_name_stays_empty_so_the_rules_reject_it() -> None:
    step = OpReader(date(2026, 11, 28)).steps([{"body": "やる"}])[0]
    assert step.name == ""
