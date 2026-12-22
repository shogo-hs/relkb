import json
from dataclasses import replace
from typing import Any

import pytest

from relkb.application.services.sharing import (
    FORMAT,
    Shared,
    SharedClaim,
    dump,
    load,
    vocab_conflicts,
)
from relkb.domain.entities.operations import Failure, NewOp, NewStep, Vocab
from relkb.domain.services.rules import Rejected

OP = NewOp(
    seq=1,
    name="ファイルを書く",
    target="spec.md",
    command="cat > spec.md <<'EOF'\n中身\nEOF",
    cut_from=None,
    ok=True,
    reason="",
    at="2026-11-28T01:00:00Z",
    changes=True,
    trace="toolu_1",
    origin="shared",
)
SHARED = Shared(
    task="仕様を書く",
    who="山田",
    env="mac",
    env_kind="macOS",
    steps=(
        NewStep(name="仕様を書く", skill="", body="狙いを書く", result="ok", ops=(1, 2)),
        NewStep(name="コミットする", skill="git-commit", body="", result="ok", ops=()),
    ),
    ops=(OP, replace(OP, seq=2, trace="toolu_2", cut_from=60000, ok=False, reason="止められた")),
    vocab=(
        Vocab("ファイルを書く", "action", "^Write$", ""),
        Vocab("mac", "env", "", "手元の Mac"),
    ),
    claims=(SharedClaim("決裁は部長", ("person:佐藤",)),),
    failures=(Failure("mac", "ファイルを書く", 2, "止められた"),),
)


def body() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(dump(SHARED))
    return data


def test_round_trip_keeps_everything_but_the_patterns() -> None:
    names = tuple(replace(entry, raw="") for entry in SHARED.vocab)

    assert load(dump(SHARED)) == replace(SHARED, vocab=names)


def test_a_pattern_from_someone_else_is_never_read() -> None:
    data = body()
    # 正規表現として読めないもの・固まるもの・長すぎるものも、当てないので断らずに捨てる
    for raw in ("(", r"^Bash (\w+ ?)+$", "x" * 501):
        data["vocab"][0]["raw"] = raw
        assert [entry.raw for entry in load(json.dumps(data)).vocab] == ["", ""]


def test_dump_is_stable_and_has_no_store_ids() -> None:
    text = dump(SHARED)
    assert text == dump(SHARED)
    data = json.loads(text)
    assert data["format"] == FORMAT
    assert list(data) == [
        "format",
        "task",
        "who",
        "env",
        "env_kind",
        "steps",
        "ops",
        "vocab",
        "claims",
        "failures",
    ]
    # 操作は保存先の id も origin も持たない。読む側で seq を振り直し、origin を shared にする
    assert set(data["ops"][0]) == {
        "name",
        "target",
        "command",
        "cut_from",
        "ok",
        "reason",
        "at",
        "changes",
        "trace",
    }


def test_loaded_ops_are_shared_and_renumbered() -> None:
    data = body()
    data["ops"].reverse()
    data["steps"][0]["ops"] = [1]
    loaded = load(json.dumps(data))
    assert [(op.seq, op.trace, op.origin) for op in loaded.ops] == [
        (1, "toolu_2", "shared"),
        (2, "toolu_1", "shared"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "{書きかけ",
        "[]",
        json.dumps({"format": "other/1"}),
        json.dumps({"format": FORMAT}),
        "[" * 200_000,
    ],
)
def test_unreadable_files_are_bad_file(text: str) -> None:
    with pytest.raises(Rejected) as caught:
        load(text)
    assert caught.value.reasons == ["bad_file"]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("task",), 1),
        (("ops", 0, "ok"), 1),
        (("ops", 0, "changes"), "true"),
        (("ops", 0, "cut_from"), "60000"),
        (("ops", 0, "cut_from"), True),
        (("steps", 0, "ops"), ["1"]),
        (("steps", 0, "name"), None),
        (("failures", 0, "times"), 2.0),
        (("claims", 0, "sources"), [1]),
        (("vocab", 0, "note"), None),
        (("ops", 0, "command"), "echo \ud83d"),
    ],
)
def test_wrong_types_are_bad_file(path: tuple[Any, ...], value: Any) -> None:
    data = body()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(Rejected) as caught:
        load(json.dumps(data))
    assert caught.value.reasons == ["bad_file"]


def test_contents_must_follow_the_rules() -> None:
    data = body()
    data["vocab"] = data["vocab"][1:]
    data["steps"][0]["ops"] = [9]
    with pytest.raises(Rejected) as caught:
        load(json.dumps(data))
    assert caught.value.reasons == ["unknown_name", "not_found"]


def test_vocab_conflicts_only_when_kinds_differ() -> None:
    mine = [Vocab("mac", "env", "", ""), Vocab("書く", "action", "", "")]
    theirs = [
        Vocab("mac", "env", "x", "別の注"),
        Vocab("書く", "read", "", ""),
        Vocab("新", "read", "", ""),
    ]
    found = vocab_conflicts(mine, theirs)
    assert [(p.reason, p.advice) for p in found] == [
        (
            "vocab_conflict",
            "語彙 書く は、こちらでは action、配られた側では read。どちらかの名前を変えてから取り込む",
        )
    ]


@pytest.mark.parametrize(
    "path",
    [(), ("ops", 0), ("steps", 0), ("vocab", 0), ("claims", 0), ("failures", 0)],
)
def test_unknown_keys_are_bad_file(path: tuple[Any, ...]) -> None:
    body = json.loads(dump(SHARED))
    target = body
    for key in path:
        target = target[key]
    target["extra"] = 1

    with pytest.raises(Rejected) as caught:
        load(json.dumps(body))
    assert caught.value.reasons == ["bad_file"]


@pytest.mark.parametrize(
    ("path", "value", "advice"),
    [
        (("ops", 0, "target"), "x" * 2001, "操作の対象（target）は 2000 字まで"),
        (("ops", 0, "command"), "x" * 50001, "操作のコマンド（command）は 50000 字まで"),
        (("ops", 0, "reason"), "x" * 501, "操作の理由（reason）は 500 字まで"),
        (
            ("claims", 0, "text"),
            "x" * 1001,
            "根拠の本文（claims.text。半角は 0.5 字と数える）は 500 字まで",
        ),
        (("claims", 0, "sources"), ["x" * 2001], "根拠の出所（claims.sources）は 2000 字まで"),
        (("claims", 0, "sources"), ["x"] * 21, "claims.sources は 20 件まで"),
        (
            ("failures", 0, "reason"),
            "x" * 501,
            "ダメだった記録の理由（failures.reason）は 500 字まで",
        ),
    ],
)
def test_long_values_are_refused_not_cut(path: tuple[Any, ...], value: Any, advice: str) -> None:
    body = json.loads(dump(SHARED))
    target = body
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    with pytest.raises(Rejected) as caught:
        load(json.dumps(body))
    assert [(p.reason, p.advice) for p in caught.value.problems] == [("too_long", advice)]


def test_values_at_the_limits_are_accepted() -> None:
    body = json.loads(dump(SHARED))
    body["ops"][0]["command"] = "x" * 50000
    body["claims"][0]["sources"] = ["x" * 2000] * 20

    assert len(load(json.dumps(body)).ops[0].command) == 50000


def test_too_many_claims_or_failures_are_refused() -> None:
    body = json.loads(dump(SHARED))
    body["claims"] = body["claims"] * 21
    body["failures"] = body["failures"] * 2001

    with pytest.raises(Rejected) as caught:
        load(json.dumps(body))
    assert [p.advice for p in caught.value.problems] == [
        "claims は 20 件まで",
        "failures は 2000 件まで",
    ]


def test_a_file_without_claims_or_failures_is_accepted() -> None:
    body = json.loads(dump(SHARED))
    body["claims"], body["failures"] = [], []

    assert load(json.dumps(body)).claims == ()


@pytest.mark.parametrize("task", ["", " ", "1 行目\n2 行目", "x" * 121])
def test_the_task_must_be_a_name(task: str) -> None:
    data = body()
    data["task"] = task

    with pytest.raises(Rejected) as caught:
        load(json.dumps(data))
    assert caught.value.reasons == ["bad_value"]
