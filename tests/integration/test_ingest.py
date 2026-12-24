from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.home import KnowledgeBase
from relkb.application.use_cases.ingest import IngestRequest
from relkb.domain.entities.operations import NewProcedure, NewStep, Vocab

from .conftest import content, reason, response
from .test_claude_code_record import result, use, write

VOCAB = [
    {"name": "仕様を書く", "kind": "task", "raw": r"task done"},
    {"name": "pi", "kind": "env"},
    {"name": "ファイルを書く", "kind": "action", "raw": r"^Write$"},
    {"name": "コミットする", "kind": "action", "raw": r"\bgit commit\b"},
    {"name": "探す", "kind": "read", "raw": r"^Bash (grep|ls)\b"},
    {"name": "完了にする", "kind": "action", "raw": r"task done"},
]


@pytest.fixture
def record(tmp_path: Path) -> str:
    return write(
        tmp_path / "s.jsonl",
        [
            use("t1", "Bash", "2026-11-25T10:00:00Z", command="grep -n x notes/a.md"),
            result("t1", "1:x"),
            use("t2", "Write", "2026-11-25T10:01:00Z", file_path="spec.md", content="中身"),
            result("t2", "書いた"),
            use("t3", "Bash", "2026-11-25T10:02:00Z", command="git commit -m 'spec'"),
            result("t3", "Exit code 1\nnothing to commit", error=True),
            use("t4", "Bash", "2026-11-25T10:03:00Z", command="scripts/ws task done"),
            result("t4", "完了"),
            use("t5", "Agent", "2026-11-25T10:04:00Z", description="調べる"),
            result("t5", "結果"),
        ],
    )


def request(source: str, /, **overrides: Any) -> IngestRequest:
    values: dict[str, Any] = {
        "task": "仕様を書く",
        "env": "pi",
        "env_kind": "Linux / arm64",
        "who": "山田",
        "source": source,
        "vocab": VOCAB,
        "end": 4,
    }
    return IngestRequest(**{**values, **overrides})


def test_dry_run_lists_calls_without_writing(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record, end=None, dry_run=True))

    assert reply.ok
    assert content(reply.text) == [
        "1 Bash [探す] notes/a.md | grep -n x notes/a.md",
        "2 Write [ファイルを書く] spec.md",
        "3 Bash [コミットする]（ダメだった） | git commit -m 'spec'",
        "4 Bash [完了にする] | scripts/ws task done",
        "5 Agent [未知]",
    ]
    assert reply.text.splitlines()[-2] == "5 件（未知 1 件・既に入っている 0 件）。ゴールに着いた"
    assert kb.ops.runs() == []
    assert kb.ops.vocab() == []
    # 操作の記録の側のツールは、通った呼び出しを主張の保存先の記録に残さない
    assert kb.store.snapshot(with_calls=True).calls == ()


def test_ingest_makes_a_run_with_named_ops(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record))

    assert reply.ok, reply.text
    assert (
        reply.text.splitlines()[0]
        == "r1 を作った: 操作 4 件を入れた（既に入っていたので飛ばした 0 件）"
    )
    assert "ゴールに着いた" in reply.text
    (run,) = kb.ops.runs()
    assert (run.task, run.env, run.who, run.source, run.reached) == (
        "仕様を書く",
        "pi",
        "山田",
        record,
        True,
    )
    assert (run.started_at, run.at) == ("2026-11-25T10:00:00Z", "2026-11-25T12:00:00Z")
    ops = kb.ops.ops(run.id)
    assert [(o.seq, o.name, o.changes, o.ok) for o in ops] == [
        (1, "探す", False, True),
        (2, "ファイルを書く", True, True),
        (3, "コミットする", True, False),
        (4, "完了にする", True, True),
    ]
    assert ops[2].reason == "nothing to commit（Exit code 1）"
    assert {v.name for v in kb.ops.vocab()} == {v["name"] for v in VOCAB}


def test_unknown_calls_are_refused_with_their_positions(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record, end=None))

    assert reason(reply) == "rejected: unknown_name"
    assert "記録の中の順番 5）" in reply.text
    assert kb.ops.runs() == []
    assert kb.ops.vocab() == []


def test_names_settle_unknown_calls(kb: KnowledgeBase, record: str) -> None:
    vocab = [*VOCAB, {"name": "調査係に渡す", "kind": "action"}]

    reply = kb.ingest(request(record, end=None, vocab=vocab, names={"5": "調査係に渡す"}))

    assert reply.ok, reply.text
    assert kb.ops.ops(1)[-1].name == "調査係に渡す"


def test_task_and_env_must_be_registered(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record, vocab=VOCAB[2:]))

    assert reason(reply) == "rejected: unknown_name"
    assert "task の 仕様を書く" in reply.text
    assert "env の pi" in reply.text


def test_ranges_split_one_record_into_two_runs(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, end=2))
    reply = kb.ingest(request(record, start=3, end=4, vocab=[]))

    assert reply.ok, reply.text
    first, second = sorted(kb.ops.runs(), key=lambda r: r.id)
    assert [o.trace for o in kb.ops.ops(first.id)] == ["t1", "t2"]
    assert [(o.seq, o.trace) for o in kb.ops.ops(second.id)] == [(1, "t3"), (2, "t4")]
    assert (first.reached, second.reached) == (False, True)
    assert second.started_at == "2026-11-25T10:02:00Z"


def test_same_range_twice_is_refused(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record))

    again = kb.ingest(request(record, vocab=[]))

    assert reason(again) == "rejected: already_ingested"
    assert len(kb.ops.runs()) == 1


def test_api_request_blob_lines_do_not_count_calls_twice(kb: KnowledgeBase, tmp_path: Path) -> None:
    rows: list[Any] = [
        use("t1", "Bash", "2026-11-25T10:00:00Z", command="grep -n x notes/a.md"),
        result("t1", "1:x"),
    ]
    blob = {
        "type": "api-request-blob",
        "message": {"role": "user", "content": [r["message"]["content"][0] for r in rows]},
    }
    source = write(tmp_path / "b.jsonl", [*rows, blob])

    reply = kb.ingest(request(source, end=None))

    assert reply.ok, reply.text
    assert [(op.trace, op.name) for op in kb.ops.ops(1)] == [("t1", "探す")]


def test_overlapping_range_skips_what_is_in(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, end=2))

    reply = kb.ingest(request(record, start=2, end=3, vocab=[]))

    assert (
        reply.text.splitlines()[0]
        == "r2 を作った: 操作 1 件を入れた（既に入っていたので飛ばした 1 件）"
    )
    dry = kb.ingest(request(record, start=1, end=3, vocab=[], dry_run=True))
    assert (
        content(dry.text)[0] == "1 Bash [探す]（既に入っている） notes/a.md | grep -n x notes/a.md"
    )


def test_unfinished_run_says_no_procedure_can_be_made(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record, end=3))

    assert reply.ok
    assert reply.text.splitlines()[-1].startswith(
        "ゴールに着いていない（業務 仕様を書く の語彙のパターン"
    )
    assert kb.ops.runs()[0].reached is False


def test_run_extends_an_existing_run(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, end=2))

    reply = kb.ingest(request(record, start=3, end=4, vocab=[], run="r1"))

    assert reply.ok, reply.text
    assert (
        reply.text.splitlines()[0]
        == "r1 に続きを足した: 操作 2 件を入れた（既に入っていたので飛ばした 0 件）"
    )
    (run,) = kb.ops.runs()
    assert [(o.seq, o.trace) for o in kb.ops.ops(run.id)] == [
        (1, "t1"),
        (2, "t2"),
        (3, "t3"),
        (4, "t4"),
    ]
    assert run.reached is True


def test_an_earlier_part_added_later_comes_first(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, start=3, end=4))
    kb.ingest(request(record, start=1, end=2, vocab=[], run="r1"))

    # 1 回で取り込んだときと同じ番号と、始まりの日時になる
    assert [(o.seq, o.trace) for o in kb.ops.ops(1)] == [
        (1, "t1"),
        (2, "t2"),
        (3, "t3"),
        (4, "t4"),
    ]
    assert kb.ops.runs()[0].started_at == "2026-11-25T10:00:00Z"


def test_overlapping_extensions_keep_the_order(kb: KnowledgeBase, tmp_path: Path) -> None:
    def session(name: str, count: int) -> str:
        rows: list[Any] = []
        for i in range(1, count + 1):
            rows += [
                use(f"{name}{i}", "Bash", "2026-11-25T10:00:00Z", command=f"ls {name}{i}"),
                result(f"{name}{i}", "ok"),
            ]
        return write(tmp_path / f"{name}.jsonl", rows)

    kb.ingest(request(session("a", 2), end=None))
    # 同じセッションが伸びた記録（はじめの 2 件は飛ばす）のあとに、別のセッションを足す
    kb.ingest(request(session("a", 4), end=None, vocab=[], run="r1"))
    kb.ingest(request(session("b", 3), end=None, vocab=[], run="r1"))

    ops = kb.ops.ops(1)
    assert [o.trace for o in ops] == ["a1", "a2", "a3", "a4", "b1", "b2", "b3"]
    assert len({o.seq for o in ops}) == 7


def test_calls_still_waiting_for_a_result_are_left_out_and_told(
    kb: KnowledgeBase, tmp_path: Path
) -> None:
    rows = [
        use("t1", "Bash", "2026-11-25T10:00:00Z", command="ls a.md"),
        *response(
            "m2",
            use("t2", "Bash", "2026-11-25T10:01:00Z", command="ls b.md"),
            use("t3", "mcp__relkb__ingest_run", "2026-11-25T10:01:01Z"),
        ),
        result("t2", "ok"),
    ]
    source = write(tmp_path / "s.jsonl", rows)
    waiting = (
        "結果を待っている呼び出し 1 件は入れなかった（この取り込みの呼び出し自身なら、そのままでよい。"
        "ほかの呼び出しは、終わってから run で足すと入る）"
    )

    dry = kb.ingest(request(source, end=None, dry_run=True))
    reply = kb.ingest(request(source, end=None))

    # t1 は、後ろに別の応答があるので、途中で止めたものとして入れる
    assert content(dry.text) == [
        "1 Bash [探す]（ダメだった） a.md | ls a.md",
        "2 Bash [探す] b.md | ls b.md",
    ]
    assert dry.text.splitlines()[-1] == reply.text.splitlines()[-1] == waiting
    assert [(o.trace, o.ok, o.reason) for o in kb.ops.ops(1)] == [
        ("t1", False, "結果が記録に無い（途中で止めた）"),
        ("t2", True, ""),
    ]

    # 終わってから同じ記録を足すと、入れなかった 1 件だけが入る
    write(tmp_path / "s.jsonl", [*rows, result("t3", "r1 を作った")])
    vocab = [{"name": "記録を取り込む", "kind": "action", "raw": "ingest_run"}]
    again = kb.ingest(request(source, end=None, vocab=vocab, run="r1"))

    assert again.text.splitlines()[0] == (
        "r1 に続きを足した: 操作 1 件を入れた（既に入っていたので飛ばした 2 件）"
    )
    assert "結果を待っている" not in again.text
    assert [(o.trace, o.ok) for o in kb.ops.ops(1)][2:] == [("t3", True)]


def test_a_range_with_only_waiting_calls_is_refused(
    kb: KnowledgeBase, tmp_path: Path, english: None
) -> None:
    source = write(tmp_path / "s.jsonl", [use("t1", "Bash", "2026-11-25T10:00:00Z", command="ls")])

    reply = kb.ingest(request(source, end=None))
    dry = kb.ingest(request(source, end=None, dry_run=True))

    assert reply.text.splitlines() == [
        "rejected: empty_run",
        "empty_run: The range has only 1 call(s) still waiting for a result. "
        "Ingest it after they finish",
    ]
    assert kb.ops.runs() == []
    assert dry.text.splitlines()[0].startswith("0 operation(s)")
    assert dry.text.splitlines()[-1] == (
        "1 call(s) still waiting for a result were not ingested "
        "(if it is this ingest_run call itself, leave it out; "
        "once any others finish, ingest them into this run with run)"
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"run": "r9"}, "rejected: not_found"),
        ({"run": "r1", "env": "mac"}, "rejected: bad_value"),
        ({"run": "r1", "who": "佐藤"}, "rejected: bad_value"),
    ],
)
def test_extending_needs_the_same_run(
    kb: KnowledgeBase, record: str, overrides: dict[str, Any], expected: str
) -> None:
    vocab = [*VOCAB, {"name": "mac", "kind": "env"}]
    kb.ingest(request(record, end=2, vocab=vocab))

    reply = kb.ingest(request(record, start=3, vocab=[], **overrides))

    assert reason(reply) == expected
    assert len(kb.ops.ops(1)) == 2


def test_used_marks_the_procedure(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, end=2))
    step = NewStep(name="書く", skill="", body="書く", result="ok", ops=(1,))
    kb.ops.add_procedure(
        NewProcedure(
            task="仕様を書く",
            made_at="2026-11-25T11:00:00Z",
            claims=(),
            recheck_days=None,
            search_index="",
        ),
        [step],
    )

    reply = kb.ingest(request(record, start=3, vocab=[], used="p1", used_ok=True))

    assert reply.ok, reply.text
    (procedure,) = kb.ops.procedures([1])
    assert (procedure.used_at, procedure.used_ok_at) == (
        "2026-11-25T10:02:00Z",
        "2026-11-25T10:02:00Z",
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"used": "p9"}, "rejected: not_found"),
        ({"used_ok": True}, "rejected: bad_value"),
        ({"used": "p1", "run": "r1"}, "rejected: bad_value"),
        ({"used": "c1"}, "rejected: bad_value"),
        ({"run": "x"}, "rejected: bad_value"),
        ({"start": 3, "end": 2}, "rejected: bad_value"),
        ({"start": 0}, "rejected: bad_value"),
        ({"end": 0}, "rejected: bad_value"),
        ({"names": {"一": "探す"}}, "rejected: bad_value"),
        ({"names": {"0": "探す"}}, "rejected: bad_value"),
        ({"task": ""}, "rejected: bad_value"),
        ({"who": "2\n行"}, "rejected: bad_value"),
        ({"env_kind": " "}, "rejected: bad_value"),
        ({"source": " "}, "rejected: bad_value"),
        ({"vocab": [{"name": "x", "kind": "verb"}]}, "rejected: bad_value"),
        ({"vocab": [{"kind": "read"}]}, "rejected: bad_value"),
        ({"vocab": [{"name": "x"}]}, "rejected: bad_value"),
    ],
)
def test_bad_inputs_are_refused_before_reading(
    kb: KnowledgeBase, record: str, overrides: dict[str, Any], expected: str
) -> None:
    reply = kb.ingest(request(record, **overrides))

    assert reason(reply) == expected
    assert kb.ops.runs() == []
    assert kb.ops.vocab() == []


def test_every_bad_name_key_is_returned(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record, names={"一": "探す", "0": "探す"}))

    assert reason(reply) == "rejected: bad_value"
    # 形の違うキーは、1 つ目で止めずに全部返す
    assert [line for line in reply.text.splitlines() if "names のキーは" in line] == [
        'bad_value: names のキーは記録の中の順番（"12" の形）にする（受け取った値: 一）',
        'bad_value: names のキーは記録の中の順番（"12" の形）にする（受け取った値: 0）',
    ]


def test_changed_vocab_is_a_conflict_but_the_same_one_is_fine(
    kb: KnowledgeBase, record: str
) -> None:
    kb.ingest(request(record, end=1))

    same = kb.ingest(request(record, start=2, end=2))
    changed = [{**VOCAB[2], "raw": "^Edit$"}]
    clash = kb.ingest(request(record, start=3, end=3, vocab=changed))

    assert same.ok, same.text
    assert "語彙を足した" not in same.text
    assert reason(clash) == "rejected: vocab_conflict"


def test_an_empty_pattern_can_be_filled_in_once(kb: KnowledgeBase, record: str) -> None:
    kb.ops.add_vocab([Vocab("探す", "read", "", "配られた名前")])

    other_kind = kb.ingest(
        request(record, end=1, vocab=[VOCAB[0], VOCAB[1], {**VOCAB[4], "kind": "check"}])
    )
    filled = kb.ingest(request(record, end=1))
    again = kb.ingest(request(record, start=2, end=2, vocab=[{**VOCAB[4], "raw": "^Bash ls"}]))

    assert reason(other_kind) == "rejected: vocab_conflict"
    assert filled.ok, filled.text
    assert kb.ops.ops(1)[0].name == "探す"
    assert [v.raw for v in kb.ops.vocab() if v.name == "探す"] == [VOCAB[4]["raw"]]
    assert reason(again) == "rejected: vocab_conflict"


def test_missing_record_is_bad_source(kb: KnowledgeBase, tmp_path: Path) -> None:
    reply = kb.ingest(request(str(tmp_path / "none.jsonl")))

    assert reason(reply) == "rejected: bad_source"
    assert kb.ops.vocab() == []


def test_empty_range_is_refused(kb: KnowledgeBase, record: str) -> None:
    assert reason(kb.ingest(request(record, start=9, end=None))) == "rejected: empty_run"
    assert kb.ops.runs() == []


def test_long_command_is_cut_and_marked(kb: KnowledgeBase, tmp_path: Path) -> None:
    long = "git commit -m '" + "x" * 60000 + "'"
    source = write(
        tmp_path / "l.jsonl",
        [use("a", "Bash", "2026-11-25T10:00:00Z", command=long), result("a", "ok")],
    )

    assert kb.ingest(replace(request(source), end=None)).ok

    (op,) = kb.ops.ops(1)
    assert (len(op.command), op.cut_from) == (50000, len(long))


def test_secret_values_do_not_reach_the_store(kb: KnowledgeBase, tmp_path: Path) -> None:
    values = [f"Zq{n}" + "xK2" * 5 for n in range(4)]
    a, b, c, d = values
    at = "2026-11-25T10:00:00Z"
    source = write(
        tmp_path / "s.jsonl",
        [
            use("t1", "Bash", at, command=f"ls && curl -H 'Authorization: Bearer {a}' u"),
            result("t1", "ok"),
            use("t2", "Bash", at, command=f"ls && export SERVICE_KEY={b}"),
            result("t2", "ok"),
            # 理由の文には形が無い。前の操作のコマンドで見つけた値で伏せる
            use("t3", "Bash", at, command=f"ls && psql postgresql://app:{c}@h.example/x"),
            result("t3", f"auth failed for key {b}", error=True),
            use("t4", "Write", at, url=f"https://a.example/f?se=1&sig={d}"),
            result("t4", "ok"),
        ],
    )

    dry = kb.ingest(request(source, end=None, dry_run=True, names={"4": "ファイルを書く"}))
    reply = kb.ingest(request(source, end=None, names={"4": "ファイルを書く"}))

    assert reply.ok, reply.text
    ops = kb.ops.ops(1)
    assert [(o.command, o.target, o.reason) for o in ops] == [
        ("ls && curl -H 'Authorization: Bearer ***' u", "", ""),
        ("ls && export SERVICE_KEY=***", "", ""),
        (
            "ls && psql postgresql://app:***@h.example/x",
            "postgresql://app:***@h.example/x",
            "auth failed for key ***",
        ),
        ("", "https://a.example/f?se=1&sig=***", ""),
    ]
    # 初めに見る一覧も、入れるものと同じ
    assert "SERVICE_KEY=***" in dry.text
    assert not [value for value in values if value in dry.text]


def test_a_value_across_the_limit_is_masked_before_the_cut(
    kb: KnowledgeBase, tmp_path: Path
) -> None:
    value = "Zq7" + "xK2" * 5
    command = "ls " + "x" * 49980 + f" SERVICE_KEY={value}"
    source = write(
        tmp_path / "l.jsonl",
        [use("a", "Bash", "2026-11-25T10:00:00Z", command=command), result("a", "ok")],
    )

    kb.ingest(request(source, end=None))

    assert kb.ops.ops(1)[0].command.endswith(" SERVICE_KEY=***")


def test_vocab_keeps_note_and_empty_pattern(kb: KnowledgeBase, record: str) -> None:
    vocab = [{**entry, "note": "手元"} if entry["name"] == "pi" else entry for entry in VOCAB]

    kb.ingest(request(record, vocab=vocab))

    stored = {entry.name: entry for entry in kb.ops.vocab()}
    assert (stored["pi"].raw, stored["pi"].note) == ("", "手元")
    assert stored["探す"].note == ""


def test_extending_needs_a_run_of_the_same_task(kb: KnowledgeBase, record: str) -> None:
    vocab = [*VOCAB, {"name": "別の業務", "kind": "task"}]
    kb.ingest(request(record, end=2, vocab=vocab))

    reply = kb.ingest(request(record, start=3, vocab=[], task="別の業務", run="r1"))

    assert reason(reply) == "rejected: not_found"


def test_used_procedure_must_exist_among_others(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, end=2))
    step = NewStep(name="書く", skill="", body="書く", result="ok", ops=(1,))
    kb.ops.add_procedure(
        NewProcedure(
            task="仕様を書く",
            made_at="2026-11-25T11:00:00Z",
            claims=(),
            recheck_days=None,
            search_index="",
        ),
        [step],
    )

    assert reason(kb.ingest(request(record, start=3, vocab=[], used="p2"))) == "rejected: not_found"


def test_used_procedure_must_be_of_the_same_task(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, end=2))
    step = NewStep(name="書く", skill="", body="書く", result="ok", ops=(1,))
    kb.ops.add_procedure(
        NewProcedure(
            task="別の業務",
            made_at="2026-11-25T11:00:00Z",
            claims=(),
            recheck_days=None,
            search_index="",
        ),
        [step],
    )

    reply = kb.ingest(request(record, start=3, vocab=[], used="p1", used_ok=True))

    assert reason(reply) == "rejected: bad_value"
    assert "p1 は業務 別の業務 の手順" in reply.text
    assert kb.ops.procedures([1])[0].used_ok_at is None
    assert len(kb.ops.runs()) == 1


@pytest.mark.parametrize(
    ("overrides", "warned"),
    [
        ({"end": 3, "used_ok": True}, True),
        ({"end": 3, "used_ok": False}, False),
        ({"end": 4, "used_ok": True}, False),
    ],
)
def test_used_ok_on_an_unfinished_run_is_pointed_out(
    kb: KnowledgeBase, record: str, overrides: dict[str, Any], warned: bool
) -> None:
    kb.ops.add_procedure(
        NewProcedure(
            task="仕様を書く",
            made_at="2026-11-25T11:00:00Z",
            claims=(),
            recheck_days=None,
            search_index="",
        ),
        [NewStep(name="書く", skill="", body="書く", result="ok", ops=())],
    )

    reply = kb.ingest(request(record, used="p1", **overrides))

    assert reply.ok, reply.text
    assert ("p1 に「最後に通った日」を付けたが" in reply.text) is warned


def replaced_twice(kb: KnowledgeBase, last: str) -> None:
    """p1 を直した p2 と、p2 を直した p3 を作る。p3 の状態は last にする。"""
    at = "2026-11-25T11:00:00Z"
    for replaces, state in ((None, "adopted"), (1, "adopted"), (2, last)):
        kb.ops.add_procedure(
            NewProcedure("仕様を書く", at, claims=(), recheck_days=None, search_index=""),
            [NewStep(name="書く", skill="", body="書く", result="ok", ops=())],
            state=state,
            decided_at=at,
            replaces=replaces,
        )


def test_a_replaced_procedure_is_taken_and_the_newest_one_is_told(
    kb: KnowledgeBase, record: str
) -> None:
    replaced_twice(kb, "adopted")
    told = "⚠ p1 は p3 に置き換わっている。次からは p3 を渡す"

    dry = kb.ingest(request(record, used="p1", used_ok=True, dry_run=True))
    reply = kb.ingest(request(record, used="p1", used_ok=True))
    newest = kb.ingest(request(record, start=5, end=5, names={"5": "探す"}, vocab=[], used="p3"))

    assert dry.text.splitlines()[-1] == reply.text.splitlines()[-1] == told
    # 日付は、実際に引いた版に付ける
    marked = {p.id: (p.used_at, p.used_ok_at) for p in kb.ops.procedures([1, 2])}
    assert marked == {1: ("2026-11-25T10:00:00Z", "2026-11-25T10:00:00Z"), 2: (None, None)}
    assert newest.ok, newest.text
    assert "置き換わ" not in newest.text


def test_a_procedure_whose_replacement_was_dropped_is_told_so(
    kb: KnowledgeBase, record: str
) -> None:
    replaced_twice(kb, "dropped")

    reply = kb.ingest(request(record, used="p1"))

    assert reply.text.splitlines()[-1] == (
        "⚠ p1 を置き換えた p3 は捨てられている。read_ops(view=adopted) で今の手順を引き直す"
    )


def test_a_replaced_procedure_is_told_in_english(
    kb: KnowledgeBase, record: str, english: None
) -> None:
    replaced_twice(kb, "adopted")

    reply = kb.ingest(request(record, used="p2"))

    assert reply.text.splitlines()[-1] == "⚠ p2 was replaced by p3. Pass p3 next time"


def test_reached_uses_only_this_tasks_pattern(kb: KnowledgeBase, record: str) -> None:
    vocab = [
        {**VOCAB[0], "raw": "never"},
        {"name": "別の業務", "kind": "task", "raw": "task done"},
        *VOCAB[1:],
    ]

    reply = kb.ingest(request(record, vocab=vocab))

    assert kb.ops.runs()[0].reached is False
    assert "ゴールに着いていない" in reply.text


def test_extending_a_finished_run_stays_finished(kb: KnowledgeBase, record: str) -> None:
    kb.ingest(request(record, start=3, end=4))

    reply = kb.ingest(request(record, start=1, end=2, vocab=[], run="r1"))

    assert "ゴールに着いた" in reply.text
    assert kb.ops.runs()[0].reached is True


@pytest.mark.parametrize(("count", "rest"), [(20, ""), (21, " ほか 1 件"), (22, " ほか 2 件")])
def test_only_unknown_calls_give_one_reason(
    kb: KnowledgeBase, tmp_path: Path, count: int, rest: str
) -> None:
    rows: list[Any] = []
    for i in range(1, count + 1):
        rows += [use(f"a{i}", "Agent", "2026-11-25T10:00:00Z"), result(f"a{i}", "ok")]
    source = write(tmp_path / "a.jsonl", rows)

    reply = kb.ingest(request(source, end=None))

    assert reason(reply) == "rejected: unknown_name"
    positions = "、".join(str(i) for i in range(1, 21))
    assert f"記録の中の順番 {positions}{rest}）" in reply.text


def test_first_position_can_be_named(kb: KnowledgeBase, record: str) -> None:
    reply = kb.ingest(request(record, end=1, names={"1": "ファイルを書く"}))

    assert reply.ok, reply.text
    assert kb.ops.ops(1)[0].name == "ファイルを書く"


def test_dry_run_of_unfinished_or_empty_range(kb: KnowledgeBase, record: str) -> None:
    unfinished = kb.ingest(request(record, end=2, dry_run=True))
    empty = kb.ingest(request(record, start=9, end=None, dry_run=True))

    assert "ゴールに着いていない（業務の語彙のパターンに当たる通った操作が無い）" in unfinished.text
    assert empty.ok
    assert "<kb_content" not in empty.text
    assert empty.text.splitlines()[0].startswith("0 件（未知 0 件・既に入っている 0 件）")
