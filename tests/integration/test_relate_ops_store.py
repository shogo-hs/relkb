from collections.abc import Iterator
from dataclasses import asdict, replace
from itertools import count
from pathlib import Path

import pytest
import relate

from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.domain.entities.operations import (
    Failure,
    NewOp,
    NewProcedure,
    NewRun,
    NewStep,
    Op,
    Run,
    Seen,
    StepTally,
    Vocab,
)
from relkb.domain.services.procedures import procedure_index
from relkb.domain.services.tokenize import query_tokens

RUN = NewRun(
    task="見積",
    env="pi",
    env_kind="linux",
    who="me",
    at="2026-11-28T10:00:00+00:00",
    source="/logs/a.jsonl",
    started_at="2026-11-28T09:00:00+00:00",
    reached=True,
)


def op(seq: int, **change: object) -> NewOp:
    values: dict[str, object] = {
        "seq": seq,
        "name": "ファイルを書く",
        "target": f"a{seq}.txt",
        "command": f"echo {seq} > a{seq}.txt",
        "cut_from": None,
        "ok": True,
        "reason": "",
        "at": f"2026-11-28T09:{seq:02d}:00+00:00",
        "changes": True,
        "trace": f"t{seq}",
        "origin": "record",
    }
    return NewOp(**{**values, **change})  # type: ignore[arg-type]


def step(name: str, *ops: int, **change: object) -> NewStep:
    values: dict[str, object] = {
        "name": name,
        "skill": "",
        "body": "やる",
        "result": "ok",
        "ops": ops,
    }
    return NewStep(**{**values, **change})  # type: ignore[arg-type]


def draft(
    task: str = "見積", made_at: str = "2026-11-28T11:00:00+00:00", *steps: NewStep
) -> NewProcedure:
    return NewProcedure(
        task=task,
        made_at=made_at,
        claims=(),
        recheck_days=None,
        search_index=procedure_index(task, steps),
    )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[RelateOpsStore]:
    opened = RelateOpsStore(tmp_path / "ops")
    yield opened
    opened.close()


def next_pairs(store: RelateOpsStore) -> list[tuple[int, int]]:
    rows = store.query("MATCH (a:Op)-[:NEXT]->(b:Op) RETURN a.id AS a, b.id AS b ORDER BY a")
    return [(row["a"], row["b"]) for row in rows]


def test_new_store_gets_its_own_schema(tmp_path: Path) -> None:
    RelateOpsStore(tmp_path / "ops").close()

    conn = relate.connect(str(tmp_path / "ops"), read_only=True)
    constraints = {row["name"] for row in conn.execute("SHOW CONSTRAINTS").data()}
    indexes = {row["name"] for row in conn.execute("SHOW INDEXES").data()}
    conn.close()
    assert constraints == {"run_id", "op_id", "op_trace", "step_id", "procedure_id", "vocab_name"}
    assert "procedure_terms" in indexes
    assert "claim_terms" not in indexes
    assert "procedure_text" not in indexes


def test_vocab_is_sorted_by_kind_then_name(store: RelateOpsStore) -> None:
    entries = [
        Vocab("確かめる", "check", r"^git status", ""),
        Vocab("ファイルを書く", "action", "", "注"),
        Vocab("コミットする", "action", r"git commit", ""),
    ]
    store.add_vocab(entries)

    assert store.vocab() == [entries[2], entries[1], entries[0]]


def test_vocab_with_a_known_name_writes_nothing(store: RelateOpsStore) -> None:
    store.add_vocab([Vocab("a", "action", "", "")])

    with pytest.raises(relate.Error):
        store.add_vocab([Vocab("b", "action", "", ""), Vocab("a", "check", "", "")])
    assert [entry.name for entry in store.vocab()] == ["a"]


def test_run_and_ops_are_stored_in_order_and_chained(store: RelateOpsStore) -> None:
    long_command = "python3 - <<'PY'\n" + "x = 1\n" * 8000 + "PY"
    ops = [
        op(1),
        op(2, command=long_command, ok=False, reason="Exit code 1"),
        op(3, cut_from=60000),
    ]

    run_id, added = store.add_run(RUN, ops)

    assert (run_id, added) == (1, 3)
    assert store.ops(run_id) == [Op(**asdict(o), id=i) for i, o in enumerate(ops, 1)]
    stored = store.ops(run_id)
    assert [(o.id, o.seq, o.trace) for o in stored] == [(1, 1, "t1"), (2, 2, "t2"), (3, 3, "t3")]
    assert stored[1].command == long_command
    assert (stored[1].ok, stored[1].reason) == (False, "Exit code 1")
    assert (stored[0].cut_from, stored[2].cut_from) == (None, 60000)
    assert next_pairs(store) == [(1, 2), (2, 3)]
    assert store.runs() == [Run(**asdict(RUN), id=1)]


def test_known_and_repeated_traces_are_skipped(store: RelateOpsStore) -> None:
    store.add_run(RUN, [op(1), op(2)])

    run_id, added = store.add_run(RUN, [op(1), op(3), op(4, trace="t3"), op(5)])

    assert (run_id, added) == (2, 2)
    assert [(o.id, o.seq) for o in store.ops(run_id)] == [(3, 3), (4, 5)]
    assert next_pairs(store) == [(1, 2), (3, 4)]


def test_run_with_no_new_ops_is_still_made(store: RelateOpsStore) -> None:
    store.add_run(RUN, [op(1)])

    assert store.add_run(RUN, [op(1)]) == (2, 0)
    assert store.ops(2) == []


def test_extend_run_chains_from_the_last_op(store: RelateOpsStore) -> None:
    store.add_run(RUN, [op(1), op(2)])
    store.add_run(RUN, [op(10, trace="other")])

    assert store.extend_run(1, [op(2), op(3), op(4)], reached=False) == 2

    assert [o.seq for o in store.ops(1)] == [1, 2, 3, 4]
    assert next_pairs(store) == [(1, 2), (2, 4), (4, 5)]


def test_extend_run_puts_an_earlier_part_in_time_order(store: RelateOpsStore) -> None:
    # 後ろの 2 件（3 分と 4 分）を先に入れ、前の部分（1 分と、2 件目と同じ 3 分）を後から足す
    three, four = op(3).at, op(4).at
    later = [op(1, trace="t3", at=three), op(2, trace="t4", at=four)]
    store.add_run(replace(RUN, started_at=three), later)
    other = replace(RUN, started_at=op(9).at)
    store.add_run(other, [op(8, trace="o8"), op(9, trace="o9", at=op(1).at)])

    earlier = [op(3, trace="t1", at=op(1).at), op(4, trace="t2", at=three)]
    assert store.extend_run(1, earlier, reached=False) == 2

    # 同じ時刻なら、先に入れたほう（t3）が前。操作の id は変えない（手順のステップが指している）
    assert [(o.id, o.seq, o.trace) for o in store.ops(1)] == [
        (5, 1, "t1"),
        (1, 2, "t3"),
        (6, 3, "t2"),
        (2, 4, "t4"),
    ]
    # ほかの実行は、時刻の順でなくても触らない
    assert [(o.id, o.seq) for o in store.ops(2)] == [(3, 8), (4, 9)]
    assert next_pairs(store) == [(1, 6), (3, 4), (5, 1), (6, 2)]
    assert {r.id: r.started_at for r in store.runs()} == {1: op(1).at, 2: op(9).at}


def test_extend_run_at_the_end_keeps_the_numbers_as_they_are(store: RelateOpsStore) -> None:
    # 飛ばした操作の分、番号は空いている。日時の読めなかった操作は、前の操作のすぐ後ろのまま
    store.add_run(RUN, [op(1), op(4)])

    store.extend_run(1, [op(7, at=""), op(9)], reached=False)

    assert [(o.id, o.seq) for o in store.ops(1)] == [(1, 1), (2, 4), (3, 7), (4, 9)]
    assert next_pairs(store) == [(1, 2), (2, 3), (3, 4)]
    assert store.runs()[0].started_at == RUN.started_at


def test_ops_without_a_time_stay_behind_the_one_before(store: RelateOpsStore) -> None:
    store.add_run(replace(RUN, started_at=op(3).at), [op(3), op(4, at="")])

    store.extend_run(1, [op(5, trace="t1", at=op(1).at), op(6, trace="t2", at="")], reached=False)

    assert [(o.seq, o.trace) for o in store.ops(1)] == [(1, "t1"), (2, "t2"), (3, "t3"), (4, "t4")]
    assert store.runs()[0].started_at == op(1).at

    # 先頭の操作に日時が無ければ、始まりの日時は、日時のある最初の操作に合わせる
    store.add_run(RUN, [op(1, trace="u1", at=""), op(2, trace="u2", at=op(4).at)])
    store.extend_run(2, [op(3, trace="u3", at=op(2).at)], reached=False)
    assert [(o.seq, o.trace) for o in store.ops(2)] == [(1, "u1"), (2, "u3"), (3, "u2")]
    assert store.runs()[0].started_at == op(2).at


def test_extend_empty_run_has_nothing_to_chain_from(store: RelateOpsStore) -> None:
    store.add_run(RUN, [])

    assert store.extend_run(1, [op(1), op(2)], reached=False) == 2
    assert next_pairs(store) == [(1, 2)]


def test_extend_run_marks_the_goal_but_never_takes_it_back(store: RelateOpsStore) -> None:
    store.add_run(replace(RUN, reached=False), [op(1)])
    store.add_run(replace(RUN, reached=False), [op(2)])

    store.extend_run(1, [op(3)], reached=False)
    assert [r.reached for r in store.runs()] == [False, False]
    store.extend_run(1, [op(4)], reached=True)
    assert {r.id: r.reached for r in store.runs()} == {1: True, 2: False}
    store.extend_run(1, [op(5)], reached=False)
    assert {r.id: r.reached for r in store.runs()} == {1: True, 2: False}


def test_known_traces_are_the_stored_ones(store: RelateOpsStore) -> None:
    store.add_run(RUN, [op(1), op(2)])

    assert store.known_traces(["t2", "t9", "t1", "t2"]) == {"t1", "t2"}
    assert store.known_traces([]) == set()


def test_op_reads_one_by_id(store: RelateOpsStore) -> None:
    store.add_run(RUN, [op(1), op(2, target="b")])

    found = store.op(2)
    assert found is not None
    assert (found.id, found.target) == (2, "b")
    assert store.op(3) is None


def test_runs_are_newest_first_and_filtered(store: RelateOpsStore) -> None:
    store.add_run(RUN, [])
    store.add_run(replace(RUN, env="mac", started_at="2026-11-29T00:00:00+00:00"), [])
    store.add_run(replace(RUN, task="請求"), [])
    store.add_run(RUN, [])

    assert [r.id for r in store.runs()] == [2, 4, 3, 1]
    assert [r.id for r in store.runs(task="見積")] == [2, 4, 1]
    assert [r.id for r in store.runs(env="pi")] == [4, 3, 1]
    assert [r.id for r in store.runs(task="見積", env="pi", limit=1)] == [4]
    assert [(r.env, r.task) for r in store.runs(limit=2)] == [("mac", "見積"), ("pi", "見積")]


def test_used_procedure_gets_the_run_start(store: RelateOpsStore) -> None:
    pid = store.add_procedure(draft(), [step("書く")], state="adopted", decided_at="2026-11-28")
    other = store.add_procedure(draft(), [step("書く")])

    store.add_run(RUN, [], used=pid)
    [used] = store.procedures([pid])
    assert (used.used_at, used.used_ok_at) == (RUN.started_at, None)

    later = replace(RUN, started_at="2026-12-01T00:00:00+00:00")
    store.add_run(later, [], used=pid, used_ok=True)
    store.add_run(RUN, [], used=pid, used_ok=True)
    [used] = store.procedures([pid])
    assert (used.used_at, used.used_ok_at) == (later.started_at, later.started_at)
    [untouched] = store.procedures([other])
    assert (untouched.used_at, untouched.used_ok_at) == (None, None)


def test_failures_are_counted_per_env_and_name(store: RelateOpsStore) -> None:
    store.add_run(
        RUN,
        [
            op(1, ok=False, reason="古い"),
            op(2, ok=False, reason="新しい"),
            op(3, name="grep", ok=False, reason="なし"),
            op(4, name="grep"),
            op(5, name="ls", ok=False, reason="配られた", origin="shared"),
        ],
    )
    store.add_run(replace(RUN, env="mac", task="請求"), [op(6, name="grep", ok=False, reason="m")])

    assert store.failures() == [
        Failure(env="pi", name="ファイルを書く", times=2, reason="新しい"),
        Failure(env="mac", name="grep", times=1, reason="m"),
        Failure(env="pi", name="grep", times=1, reason="なし"),
    ]
    assert [f.env for f in store.failures(env="mac")] == ["mac"]
    assert [f.name for f in store.failures(task="見積")] == ["ファイルを書く", "grep"]


def test_latest_reason_breaks_same_time_by_id(store: RelateOpsStore) -> None:
    at = "2026-11-28T09:00:00+00:00"
    store.add_run(RUN, [op(1, ok=False, reason="先", at=at), op(2, ok=False, reason="後", at=at)])

    assert store.failures()[0].reason == "後"


def test_procedure_keeps_steps_in_order_with_their_ops(store: RelateOpsStore) -> None:
    store.add_run(RUN, [op(1), op(2), op(3)])
    steps = [
        step("調べる", 3, 1, 3),
        step("書く", skill="ref-add", body="", result="failed"),
        step("確かめる", 2),
    ]

    pid = store.add_procedure(draft("見積", "2026-11-28T11:00:00+00:00", *steps), steps)

    assert pid == 1
    found = store.steps(pid)
    assert [(s.id, s.name, s.ops) for s in found] == [
        (1, "調べる", (1, 3)),
        (2, "書く", ()),
        (3, "確かめる", (2,)),
    ]
    assert (found[1].skill, found[1].body, found[1].result, found[1].note) == (
        "ref-add",
        "",
        "failed",
        "",
    )
    [made] = store.procedures([pid])
    assert (made.task, made.made_at) == ("見積", "2026-11-28T11:00:00+00:00")
    assert (made.state, made.decided_at, made.replaced_by, made.claims) == (
        "pending",
        None,
        None,
        (),
    )
    assert store.steps(99) == []


def test_second_procedure_numbers_its_steps_after_the_first(store: RelateOpsStore) -> None:
    store.add_procedure(draft(), [step("a"), step("b")])
    pid = store.add_procedure(draft(), [step("c")])

    assert [(s.id, s.name) for s in store.steps(pid)] == [(3, "c")]


def test_replacing_marks_the_old_procedure(store: RelateOpsStore) -> None:
    old = store.add_procedure(draft(), [step("a")])
    new = store.add_procedure(
        replace(draft(), claims=(4, 5), recheck_days=30),
        [step("a")],
        state="adopted",
        decided_at="2026-11-29T00:00:00+00:00",
        replaces=old,
    )

    by_id = {p.id: p for p in store.procedures()}
    assert by_id[old].replaced_by == new
    assert (by_id[new].state, by_id[new].decided_at) == ("adopted", "2026-11-29T00:00:00+00:00")
    assert (by_id[new].claims, by_id[new].recheck_days, by_id[new].replaced_by) == (
        (4, 5),
        30,
        None,
    )


def test_procedures_are_newest_first_and_filtered(store: RelateOpsStore) -> None:
    store.add_procedure(draft("見積", "2026-11-01"), [step("a")])
    store.add_procedure(draft("請求", "2026-11-03"), [step("a")])
    store.add_procedure(draft("見積", "2026-11-02"), [step("a")], state="adopted", decided_at="x")
    store.add_procedure(draft("見積", "2026-11-02"), [step("a")])

    assert [p.id for p in store.procedures()] == [2, 4, 3, 1]
    assert [p.id for p in store.procedures(task="見積")] == [4, 3, 1]
    assert [p.id for p in store.procedures(state="pending")] == [2, 4, 1]
    assert [p.id for p in store.procedures([1, 3, 9], task="見積", state="adopted")] == [3]


def test_decide_sets_state_and_keeps_what_is_not_given(store: RelateOpsStore) -> None:
    pid = store.add_procedure(replace(draft(), claims=(1,), recheck_days=7), [step("a")])

    store.decide(pid, state="adopted", at="2026-11-29")
    [kept] = store.procedures([pid])
    assert (kept.state, kept.decided_at, kept.claims, kept.recheck_days) == (
        "adopted",
        "2026-11-29",
        (1,),
        7,
    )

    store.decide(pid, state="dropped", at="2026-11-30", claims=[2, 3], recheck_days=14)
    [changed] = store.procedures([pid])
    assert (changed.state, changed.decided_at, changed.claims, changed.recheck_days) == (
        "dropped",
        "2026-11-30",
        (2, 3),
        14,
    )


def test_step_tallies_count_adopted_procedures(store: RelateOpsStore) -> None:
    def adopted(steps: list[NewStep], task: str = "見積", **options: int) -> int:
        return store.add_procedure(draft(task), steps, state="adopted", decided_at="x", **options)

    adopted([step("ＰＲを出す"), step("調べる", skill="ref-add")])
    adopted([step("prを出す"), step("prを出す", skill="a")])
    adopted([step("PRを出す"), step("調べる", skill="ref-add")])
    old = adopted([step("調べる", skill="b")])
    adopted([step("調べる", skill="b")], replaces=old)
    store.decide(adopted([step("調べる")]), state="dropped", at="x")
    store.add_procedure(draft(), [step("調べる")])
    adopted([step("請求する")], "請求")

    assert store.step_tallies(task="見積") == [
        StepTally(name="prを出す", times=4, skill="a", procedures=(1, 2, 3)),
        StepTally(name="調べる", times=3, skill="ref-add", procedures=(1, 3, 5)),
    ]
    assert store.step_tallies()[-1] == StepTally(
        name="請求する", times=1, skill="", procedures=(8,)
    )


def test_step_tallies_count_the_runs_that_went_through_a_step(store: RelateOpsStore) -> None:
    def run(task: str, *names: str) -> None:
        ops = [op(n, name=name, trace=f"{task}{next(trace)}") for n, name in enumerate(names, 1)]
        store.add_run(replace(RUN, task=task), ops)

    trace = count()
    run("見積", "調べる操作", "書く操作", "書く操作", "失敗する操作")
    run("見積", "書く操作")
    run("見積", "調べる操作")
    run("請求", "書く操作")
    steps = [step("調べて書く", 1, 2), step("書く", 2), step("判断する"), step("止まった", 4)]
    steps[3] = replace(steps[3], result="failed")
    store.add_procedure(draft(), steps, state="adopted", decided_at="x")
    store.add_procedure(draft("請求"), [step("書く", 7)], state="adopted", decided_at="x")
    # 配られた手順は、同じ業務の実行に同じ名前の操作が無いので、書いた 1 回と数える
    shared = store.add_shared(
        draft("監査"), [step("書く", 1)], [op(1, name="書く操作", trace="s", origin="shared")]
    )
    store.decide(shared, state="adopted", at="x")

    assert store.step_tallies() == [
        StepTally(name="書く", times=4, skill="", procedures=(1, 2, 3)),
        StepTally(name="調べて書く", times=3, skill="", procedures=(1,)),
        StepTally(name="判断する", times=1, skill="", procedures=(1,)),
    ]
    assert store.step_tallies(task="見積")[1] == StepTally(
        name="書く", times=2, skill="", procedures=(1,)
    )


def test_search_procedures_finds_japanese_words(store: RelateOpsStore) -> None:
    first = [step("見積書を作る"), step("部長に確認する")]
    second = [step("請求書を送る")]
    store.add_procedure(draft("見積", "2026-11-01", *first), first)
    store.add_procedure(draft("請求", "2026-11-02", *second), second)

    assert store.search_procedures(query_tokens("請求書"), 10) == [2]
    assert store.search_procedures(query_tokens("見積書を作る"), 10) == [1, 2]
    assert store.search_procedures(query_tokens("確認"), 10) == [1]
    assert store.search_procedures(query_tokens("存在しない語"), 10) == []
    assert store.search_procedures([], 10) == []


def test_failed_run_writes_nothing(store: RelateOpsStore, monkeypatch: pytest.MonkeyPatch) -> None:
    create = store._create

    def broken(what: str, rows: object) -> None:
        if what == "NEXT":
            raise RuntimeError("途中で落ちた")
        create(what, rows)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "_create", broken)
    with pytest.raises(RuntimeError):
        store.add_run(RUN, [op(1), op(2)])

    assert store.query("MATCH (n) WHERE n:Run OR n:Op RETURN count(n) AS n") == [{"n": 0}]


def test_one_session_of_ops_goes_in_quickly(store: RelateOpsStore) -> None:
    import time

    started = time.perf_counter()
    store.add_run(RUN, [op(i, trace=f"t{i}") for i in range(1, 117)])

    assert len(store.ops(1)) == 116
    assert len(next_pairs(store)) == 115
    assert time.perf_counter() - started < 2


def test_search_breaks_ties_by_id(store: RelateOpsStore) -> None:
    same = [step("請求書を送る")]
    for _ in range(3):
        store.add_procedure(draft("請求", "2026-11-02", *same), same)

    assert store.search_procedures(query_tokens("請求"), 10) == [1, 2, 3]


def test_seen_counts_both_results_and_keeps_the_last_times(store: RelateOpsStore) -> None:
    store.add_run(
        RUN,
        [
            op(3, ok=False, at="2026-11-28T09:03:00Z"),
            op(1, at="2026-11-28T09:05:00Z"),
            op(2, at="2026-11-28T09:01:00Z"),
            op(4, name="ls", ok=False, at="2026-11-28T09:04:00Z"),
            op(5, name="ls", origin="shared"),
        ],
    )
    store.add_run(replace(RUN, env="mac", task="請求"), [op(6, at="2026-11-29T00:00:00Z")])

    assert store.seen() == [
        Seen("mac", "ファイルを書く", 1, 0, "2026-11-29T00:00:00Z", None),
        Seen("pi", "ls", 0, 1, None, "2026-11-28T09:04:00Z"),
        Seen("pi", "ファイルを書く", 2, 1, "2026-11-28T09:05:00Z", "2026-11-28T09:03:00Z"),
    ]
    assert [x.env for x in store.seen(env="mac")] == ["mac"]
    assert [x.name for x in store.seen(task="見積")] == ["ls", "ファイルを書く"]
