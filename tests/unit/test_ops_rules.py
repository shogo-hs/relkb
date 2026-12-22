from dataclasses import replace
from typing import Any

import pytest

from relkb.domain.entities.operations import NewOp, NewStep, Vocab
from relkb.domain.services.ops_rules import (
    MAX_BODY,
    MAX_COMMAND,
    MAX_NOTE,
    MAX_OPS,
    MAX_PATTERN,
    MAX_STEPS,
    MAX_TARGET,
    MAX_VOCAB,
    clip_op,
    decision_problems,
    name_problems,
    op_problems,
    step_problems,
    vocab_problems,
)
from relkb.domain.services.rules import MAX_NAME, MAX_REASON, Problem

VOCAB = {
    Vocab("ファイルを書く", "action", r"^Write$", ""),
    Vocab("コミットする", "action", r"git commit", ""),
    Vocab("dev-box", "env", "", ""),
}
OP = NewOp(
    seq=1,
    name="ファイルを書く",
    target="notes/a.md",
    command="",
    cut_from=None,
    ok=True,
    reason="",
    at="2026-11-28T01:00:00Z",
    changes=True,
    trace="toolu_1",
    origin="record",
)
STEP = NewStep(name="仕様を書く", skill="", body="spec.md に狙いを書く", result="ok", ops=(1,))


def reasons(problems: list[Problem]) -> list[str]:
    return [problem.reason for problem in problems]


def test_clip_op_cuts_only_values_over_the_limit() -> None:
    exact = replace(OP, command="x" * MAX_COMMAND, reason="e" * MAX_REASON)
    assert clip_op(exact) == exact

    long = replace(
        OP,
        target="t" * (MAX_TARGET + 1),
        command="x" * (MAX_COMMAND + 1),
        reason="e" * (MAX_REASON + 5),
    )
    clipped = clip_op(long)
    assert clipped.target == "t" * (MAX_TARGET - 1) + "…"
    assert clipped.command == "x" * (MAX_COMMAND - 1) + "…"
    assert clipped.cut_from == MAX_COMMAND + 1
    assert clipped.reason == "e" * (MAX_REASON - 1) + "…"


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("コミットする", True),
        ("x" * MAX_NAME, True),
        ("x" * (MAX_NAME + 1), False),
        ("", False),
        ("  ", False),
        (" 前に空白", False),
        ("2 行\nある", False),
    ],
)
def test_names_are_one_short_line(value: str, ok: bool) -> None:
    assert reasons(name_problems("name", value)) == ([] if ok else ["bad_value"])


def test_valid_ops_have_no_problems() -> None:
    assert op_problems([OP, replace(OP, seq=2, name="コミットする", trace="toolu_2")], VOCAB) == []


def test_op_name_must_be_an_operation_word() -> None:
    # 環境の語彙（env）は、操作の名前には使えない
    found = op_problems([replace(OP, name="dev-box")], VOCAB)
    assert reasons(found) == ["unknown_name"]
    assert found[0].advice.startswith("1 番目の操作: ")


def test_same_problem_on_many_ops_is_shown_once_with_the_count() -> None:
    ops = [replace(OP, seq=i, name="知らない", trace=f"t{i}") for i in range(3, 6)]

    found = op_problems(ops, VOCAB)

    assert reasons(found) == ["unknown_name"]
    assert found[0].advice.startswith("3 番目の操作ほか 2 件: ")
    two = op_problems(ops[:2], VOCAB)
    assert two[0].advice.startswith("3 番目の操作ほか 1 件: ")


def test_ops_need_known_origin_and_unique_trace() -> None:
    found = op_problems(
        [
            replace(OP, origin="guess"),
            replace(OP, seq=2, trace="toolu_1"),
            replace(OP, seq=3, trace=" "),
        ],
        VOCAB,
    )
    assert reasons(found) == ["bad_value"] * 3
    advices = [problem.advice for problem in found]
    assert any(a.startswith("1 番目の操作: origin") for a in advices)
    assert any(a.startswith("3 番目の操作: trace") for a in advices)
    assert "trace が重なっている: toolu_1" in advices


def test_ops_must_not_be_empty_or_too_many() -> None:
    assert reasons(op_problems([], VOCAB)) == ["empty_run"]
    many = [replace(OP, seq=i, trace=f"t{i}") for i in range(MAX_OPS + 1)]
    assert reasons(op_problems(many, VOCAB)) == ["too_long"]
    assert op_problems(many[:MAX_OPS], VOCAB) == []


def test_valid_steps_have_no_problems() -> None:
    skill = replace(STEP, name="コミットする", skill="git-commit", body="", ops=())
    assert step_problems([STEP, skill], {1, 2}) == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"skill": "git-commit"}, "bad_value"),
        ({"body": ""}, "bad_value"),
        ({"body": "  "}, "bad_value"),
        ({"result": "done"}, "bad_value"),
        ({"ops": (1, 9)}, "not_found"),
        ({"body": "x" * 4001}, "too_long"),
        ({"name": ""}, "bad_value"),
    ],
)
def test_step_problems(change: dict[str, Any], reason: str) -> None:
    found = step_problems([STEP, replace(STEP, **change)], {1, 2})
    assert reasons(found) == [reason]
    assert found[0].advice.startswith("2 番目のステップ: ")


def test_missing_ops_are_named() -> None:
    found = step_problems([replace(STEP, ops=(1, 9, 9, 8))], {1})
    assert (
        found[0].advice
        == "1 番目のステップ: ops の o9、o8 は、この run（直して採るときは、同じ業務の run）の操作に無い"
    )


def test_steps_must_not_be_empty_or_too_many() -> None:
    assert reasons(step_problems([], {1})) == ["bad_value"]
    assert reasons(step_problems([STEP] * (MAX_STEPS + 1), {1})) == ["too_long"]
    assert step_problems([STEP] * MAX_STEPS, {1}) == []
    assert step_problems([replace(STEP, body="x" * MAX_BODY)], {1}) == []


def test_vocab_problems() -> None:
    assert vocab_problems([Vocab("Web を検索する", "read", "^WebSearch$", "")]) == []
    found = vocab_problems(
        [
            Vocab("a", "verb", "", ""),
            Vocab("b", "read", "x" * 501, ""),
            Vocab("c", "read", "", ""),
            Vocab("c", "check", "", ""),
        ]
    )
    assert reasons(found) == ["bad_value", "too_long", "bad_value"]
    assert found[-1].advice == "語彙の name が重なっている: c"
    assert reasons(vocab_problems([Vocab("", "read", "", "")])) == ["bad_value"]


def test_vocab_limits() -> None:
    entries = [Vocab(f"v{i}", "read", "", "") for i in range(MAX_VOCAB + 1)]
    assert vocab_problems(entries[:MAX_VOCAB]) == []
    assert reasons(vocab_problems(entries)) == ["too_long"]
    edge = Vocab("v", "read", "x" * MAX_PATTERN, "n" * MAX_NOTE)
    assert vocab_problems([edge]) == []
    assert reasons(vocab_problems([replace(edge, note="n" * (MAX_NOTE + 1))])) == ["too_long"]


@pytest.mark.parametrize(
    ("state", "days", "ok"),
    [
        ("adopted", None, True),
        ("dropped", 30, True),
        ("adopted", 1, True),
        ("adopted", 36500, True),
        ("pending", None, False),
        ("done", None, False),
        ("adopted", 0, False),
        ("adopted", 36501, False),
        ("adopted", True, False),
    ],
)
def test_decision_problems(state: str, days: int | None, ok: bool) -> None:
    assert reasons(decision_problems(state, days)) == ([] if ok else ["bad_value"])
