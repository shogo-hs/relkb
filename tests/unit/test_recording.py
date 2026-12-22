from dataclasses import replace

import pytest

from relkb.domain.entities.operations import RawCall, Vocab
from relkb.domain.services.ops_rules import MAX_PATTERN, vocab_problems
from relkb.domain.services.recording import (
    MAX_MATCHED,
    cut,
    match_vocab,
    raw_text,
    reached,
    to_ops,
)

CALL = RawCall(
    position=1,
    tool="Bash",
    command="git commit -m 'x'",
    target="",
    ok=True,
    reason="",
    at="2026-11-28T01:00:00Z",
    trace="toolu_1",
)
COMMIT = Vocab("コミットする", "action", r"\bgit commit\b", "")
STATUS = Vocab("状態を見る", "check", r"\bgit (status|commit)\b", "")
READ = Vocab("探す", "read", r"\bgit\b", "")
WRITE = Vocab("ファイルを書く", "action", r"^Write$", "")


def test_raw_text_joins_tool_and_first_line_of_command() -> None:
    assert raw_text(CALL) == "Bash git commit -m 'x'"
    assert raw_text(replace(CALL, tool="Write", command="")) == "Write"
    assert raw_text(replace(CALL, command="cat <<'EOF'\ngit commit\nEOF")) == "Bash cat <<'EOF'"
    long = raw_text(replace(CALL, command="x" * 2000))
    assert long == ("Bash " + "x" * 2000)[:MAX_MATCHED]


def test_pattern_sees_only_the_first_line() -> None:
    body = replace(CALL, command="python3 - <<'PY'\n# git commit\nPY")
    assert match_vocab(body, {COMMIT}) is None


def test_changing_vocab_wins_over_checks_and_reads() -> None:
    assert match_vocab(CALL, {READ, STATUS, COMMIT}) == COMMIT
    assert match_vocab(replace(CALL, command="git status"), {READ, STATUS, COMMIT}) == STATUS
    assert match_vocab(replace(CALL, command="git log"), {READ, STATUS, COMMIT}) == READ


def test_longer_pattern_then_name_breaks_ties() -> None:
    short = Vocab("短い", "action", r"git", "")
    assert match_vocab(CALL, {short, COMMIT}) == COMMIT
    twin = Vocab("あ", "action", COMMIT.raw, "")
    assert match_vocab(CALL, {twin, COMMIT}) == twin


def test_vocab_without_pattern_or_of_other_kinds_is_not_matched() -> None:
    assert match_vocab(CALL, {Vocab("手で", "action", "", "")}) is None
    assert match_vocab(CALL, {Vocab("dev-box", "env", "git", "")}) is None
    assert match_vocab(CALL, {Vocab("業務", "task", "git", "")}) is None


def test_cut_keeps_both_ends() -> None:
    calls = [replace(CALL, position=i) for i in range(1, 6)]
    assert [c.position for c in cut(calls, 2, 4)] == [2, 3, 4]
    assert [c.position for c in cut(calls, None, 2)] == [1, 2]
    assert [c.position for c in cut(calls, 4, None)] == [4, 5]
    assert cut(calls, None, None) == calls


def test_to_ops_numbers_from_one_and_reports_unknowns() -> None:
    calls = [
        replace(CALL, position=7, trace="a"),
        replace(CALL, position=8, tool="Agent", command="", trace="b"),
        replace(CALL, position=9, tool="Write", command="", target="a.md", ok=False, trace="c"),
    ]

    ops, unknown = to_ops(calls, {COMMIT, WRITE}, {})

    assert [(op.seq, op.name, op.changes) for op in ops] == [
        (1, "コミットする", True),
        (2, "", False),
        (3, "ファイルを書く", True),
    ]
    assert unknown == [8]
    assert (ops[2].target, ops[2].ok, ops[2].trace, ops[2].origin) == ("a.md", False, "c", "record")
    assert (ops[0].command, ops[0].at, ops[0].cut_from) == (CALL.command, CALL.at, None)


def test_to_ops_keeps_the_reason() -> None:
    ops, _ = to_ops([replace(CALL, ok=False, reason="止められた")], {COMMIT}, {})
    assert (ops[0].ok, ops[0].reason) == (False, "止められた")


def test_names_come_before_patterns() -> None:
    calls = [replace(CALL, position=3)]

    ops, unknown = to_ops(calls, {COMMIT, READ}, {3: "探す"})

    assert (ops[0].name, ops[0].changes, unknown) == ("探す", False, [])


def test_reached_needs_a_passing_call_matching_the_task_pattern() -> None:
    task = Vocab("仕様を書く", "task", r"task done", "")
    done = replace(CALL, command="scripts/ws task done")
    assert reached([CALL, done], task)
    assert not reached([CALL, replace(done, ok=False)], task)
    assert not reached([CALL], task)
    assert not reached([done], replace(task, raw=""))
    assert not reached([done], None)


@pytest.mark.parametrize(
    "pattern",
    [
        "(",
        "(a+)+$",
        "(a*)*",
        "(x{2,})+",
        "(?:ab+)*",
        "(a+?)+",
        # 繰り返しがかっこの終わりに無くても、中にあれば固まりうる
        r"^Bash (\w+ ?)+$",
        r"(\w+\s*)*x",
        "(a|a)+$",
        "(a|ab){2,}$",
    ],
)
def test_broken_or_exploding_pattern_is_rejected(pattern: str) -> None:
    found = vocab_problems([Vocab("壊れた", "read", pattern, "")])
    assert [p.reason for p in found] == ["bad_value"]
    assert found[0].advice.startswith("語彙 壊れた の raw が正規表現として読めないか")


@pytest.mark.parametrize(
    "pattern",
    [r"^git (add|commit)\b", r"(ab)+", r"a+b*", r"(\d{4})-", r"^Bash (git|gh) .*(push|merge)$"],
)
def test_ordinary_patterns_are_accepted(pattern: str) -> None:
    assert vocab_problems([Vocab("ふつう", "read", pattern, "")]) == []


def test_a_pattern_of_the_longest_length_is_still_looked_into() -> None:
    pattern = "(" + "a|" * 248 + "a)+"

    assert len(pattern) == MAX_PATTERN
    assert [p.reason for p in vocab_problems([Vocab("ぴったり", "read", pattern, "")])] == [
        "bad_value"
    ]


def test_a_pattern_that_is_too_long_is_refused_without_looking_into_it() -> None:
    # 形を調べる時間は長さの 2 乗で延びるので、長さだけで断る
    found = vocab_problems([Vocab("長い", "read", "(" + "a|" * 250 + "a)+", "")])

    assert [p.reason for p in found] == ["too_long"]
