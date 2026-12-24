from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.home import KnowledgeBase
from relkb.application.use_cases.decide_procedure import DecideRequest
from relkb.application.use_cases.ingest import IngestRequest
from relkb.application.use_cases.read_ops import ReadOpsRequest

from .conftest import CALLER, FakeClock, content, fact, reason
from .test_claude_code_record import result, use, write
from .test_ingest import VOCAB

STEPS: list[dict[str, Any]] = [
    {"name": "探す", "body": "notes を grep で探す", "ops": ["o1"]},
    {"name": "仕様を書く", "body": "spec.md に狙いを書く", "ops": ["o2"]},
    {"name": "コミットする", "skill": "git-commit", "result": "failed", "ops": ["o3"]},
    {"name": "完了にする", "body": "task done を打つ", "ops": ["o4"]},
]


@pytest.fixture
def ran(kb: KnowledgeBase, tmp_path: Path) -> KnowledgeBase:
    source = write(
        tmp_path / "s.jsonl",
        [
            use("t1", "Bash", "2026-11-25T10:00:00Z", command="grep -n x notes/a.md"),
            result("t1", "1:x"),
            use("t2", "Write", "2026-11-25T10:01:00Z", file_path="spec.md"),
            result("t2", "書いた"),
            use("t3", "Bash", "2026-11-25T10:02:00Z", command="git commit -m x"),
            result("t3", "Exit code 1\nnothing", error=True),
            use("t4", "Bash", "2026-11-25T10:03:00Z", command="scripts/ws task done"),
            result("t4", "完了"),
            use("t5", "Write", "2026-11-25T10:04:00Z", file_path="b.md"),
            result("t5", "書いた"),
        ],
    )
    base: dict[str, Any] = {
        "task": "仕様を書く",
        "env": "pi",
        "env_kind": "Linux",
        "who": "山田",
        "source": source,
    }
    assert kb.ingest(IngestRequest(**base, vocab=VOCAB, end=4)).ok
    # ゴールに着いていない 2 本目
    assert kb.ingest(IngestRequest(**base, start=5)).ok
    return kb


def write_one(kb: KnowledgeBase, steps: list[dict[str, Any]] | None = None) -> str:
    reply = kb.write_procedure("仕様を書く", "r1", steps or STEPS)
    assert reply.ok, reply.text
    return reply.text


def test_write_makes_a_pending_draft(ran: KnowledgeBase) -> None:
    text = write_one(ran)

    assert text.splitlines() == [
        "p1 を下書きとして作った（ステップ 4 件。r1 から）",
        "同じ業務の採用済みの手順は無い（比べる相手が無い）",
    ]
    (procedure,) = ran.ops.procedures([1])
    assert (procedure.state, procedure.task, procedure.made_at, procedure.decided_at) == (
        "pending",
        "仕様を書く",
        "2026-11-25T12:00:00Z",
        None,
    )
    steps = ran.ops.steps(1)
    assert [(s.name, s.skill, s.result, s.ops) for s in steps] == [
        ("探す", "", "ok", (1,)),
        ("仕様を書く", "", "ok", (2,)),
        ("コミットする", "git-commit", "failed", (3,)),
        ("完了にする", "", "ok", (4,)),
    ]
    assert ran.ops.search_procedures(["狙い"], 5) == [1]


def test_write_compares_with_adopted_ones(ran: KnowledgeBase) -> None:
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))

    near = write_one(ran, [*STEPS[:3], {"name": "別のこと", "body": "x"}])
    far = write_one(ran, [{"name": "全然ちがう", "body": "x"}, STEPS[0]])

    assert near.splitlines()[1:] == [
        "採用済みとのステップの一致: p1 と 75%",
        "採用済みとほぼ同じなので、read_ops(view=steps) には出ない。採るなら decide_procedure で決める",
    ]
    assert far.splitlines()[1:] == [
        "採用済みとのステップの一致: p1 と 25%",
        "どの採用済みとも 70% 未満しか一致しない（やり方が変わったかもしれない）。"
        "read_ops(view=steps) に出るので、採るかを人に聞く",
    ]


def test_write_lists_the_closest_three(ran: KnowledgeBase) -> None:
    for steps in (STEPS[:1], STEPS[:2], STEPS[:3], STEPS):
        write_one(ran, steps)
    for i in range(1, 5):
        ran.decide_procedure(DecideRequest(id=f"p{i}", state="adopted"))

    text = write_one(ran)

    assert text.splitlines()[1] == "採用済みとのステップの一致: p4 と 100%、p3 と 75%、p2 と 50%"


@pytest.mark.parametrize(
    ("task", "run", "steps", "expected"),
    [
        ("仕様を書く", "r9", STEPS, "rejected: not_found"),
        ("別の業務", "r1", STEPS, "rejected: not_found"),
        (
            "仕様を書く",
            "r2",
            [{"name": "書く", "body": "x", "ops": ["o5"]}],
            "rejected: not_reached",
        ),
        ("仕様を書く", "r1", [{"name": "書く", "body": "x", "ops": ["o5"]}], "rejected: not_found"),
        ("仕様を書く", "r1", [], "rejected: bad_value"),
        ("仕様を書く", "r1", [{"name": "書く", "skill": "a", "body": "b"}], "rejected: bad_value"),
        ("仕様を書く", "r1", [{"name": "書く", "body": "x", "ops": ["c1"]}], "rejected: bad_value"),
        ("仕様を書く", "p1", STEPS, "rejected: bad_value"),
        ("", "r1", STEPS, "rejected: bad_value"),
    ],
)
def test_write_refuses(
    ran: KnowledgeBase, task: str, run: str, steps: list[dict[str, Any]], expected: str
) -> None:
    assert reason(ran.write_procedure(task, run, steps)) == expected
    assert ran.ops.procedures() == []


def test_adopt_sets_the_default_interval_and_due(ran: KnowledgeBase, clock: FakeClock) -> None:
    write_one(ran)
    clock.now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)

    reply = ran.decide_procedure(DecideRequest(id="p1", state="adopted"))

    assert reply.text.splitlines() == [
        "p1 を「採用」にした",
        "根拠: 無し / 再確認の間隔 180 日（期限 2027-05-25）",
    ]
    (procedure,) = ran.ops.procedures([1])
    assert (procedure.state, procedure.decided_at, procedure.recheck_days) == (
        "adopted",
        "2026-11-26T12:00:00Z",
        180,
    )


def test_the_due_day_is_counted_in_the_zone_of_the_clock(
    ran: KnowledgeBase, clock: FakeClock
) -> None:
    write_one(ran)
    # 日本時間 11/26 の 7 時半。UTC では、まだ 11/25
    clock.now = datetime(2026, 11, 26, 7, 30, tzinfo=timezone(timedelta(hours=9)))

    reply = ran.decide_procedure(DecideRequest(id="p1", state="adopted", recheck_days=30))

    assert reply.text.splitlines()[1] == "根拠: 無し / 再確認の間隔 30 日（期限 2026-12-26）"


def test_adopt_keeps_given_interval_and_claims(ran: KnowledgeBase) -> None:
    ran.remember(CALLER, fact("決裁は部長"))
    ran.remember(CALLER, fact("締めは月末"))
    write_one(ran)

    reply = ran.decide_procedure(
        DecideRequest(id="p1", state="adopted", claims=["c2", "c1", "c2"], recheck_days=30)
    )

    assert reply.text.splitlines()[1] == "根拠: c2、c1 / 再確認の間隔 30 日（期限 2026-12-25）"
    # 間隔を持っている手順は、省いても既定に戻さない
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))
    (procedure,) = ran.ops.procedures([1])
    assert (procedure.recheck_days, procedure.claims) == (30, (2, 1))


@pytest.mark.parametrize("days", [None, 30])
def test_drop_does_not_set_an_interval(ran: KnowledgeBase, days: int | None) -> None:
    write_one(ran)

    reply = ran.decide_procedure(DecideRequest(id="p1", state="dropped", recheck_days=days))

    assert reply.text == "p1 を「捨てた」にした"
    (procedure,) = ran.ops.procedures([1])
    # 間隔があるのは、一度は採った手順だけ（view=steps が、下書きと比べる版をこれで選ぶ）
    assert (procedure.state, procedure.recheck_days) == ("dropped", None)


def test_dropping_again_keeps_the_time_it_was_dropped(ran: KnowledgeBase, clock: FakeClock) -> None:
    write_one(ran)

    def decided(day: int, state: str) -> str | None:
        clock.now = datetime(2026, 11, day, 12, 0, tzinfo=UTC)
        assert ran.decide_procedure(DecideRequest(id="p1", state=state, claims=[])).ok
        return ran.ops.procedures([1])[0].decided_at

    assert decided(26, "adopted") == "2026-11-26T12:00:00Z"
    assert decided(27, "adopted") == "2026-11-27T12:00:00Z"
    assert decided(28, "dropped") == "2026-11-28T12:00:00Z"
    # 根拠を外すなどで捨て直しても、退いた時は変わらない（view=steps が、下書きとの前後をこれで見る）
    assert decided(29, "dropped") == "2026-11-28T12:00:00Z"
    assert decided(30, "adopted") == "2026-11-30T12:00:00Z"


def test_fix_makes_an_adopted_replacement(ran: KnowledgeBase) -> None:
    write_one(ran)
    fixed = [
        *STEPS[1:],
        {"name": "確かめる", "body": "git show で中身を見る（記録に残らない判断）"},
    ]

    reply = ran.decide_procedure(DecideRequest(id="p1", state="adopted", steps=fixed))

    assert reply.ok, reply.text
    assert reply.text.splitlines() == [
        "p1 を直して p2 として採用した（p1 は p2 に置き換えた。ステップの一致 75%）",
        "根拠: 無し / 再確認の間隔 180 日（期限 2027-05-24）",
    ]
    old, new = sorted(ran.ops.procedures([1, 2]), key=lambda p: p.id)
    # 古い手順は状態を変えずに置き換え先を持つ
    assert (old.state, old.replaced_by) == ("pending", 2)
    assert (new.state, new.decided_at, new.recheck_days, new.task) == (
        "adopted",
        "2026-11-25T12:00:00Z",
        180,
        "仕様を書く",
    )
    assert [s.name for s in ran.ops.steps(2)] == [
        "仕様を書く",
        "コミットする",
        "完了にする",
        "確かめる",
    ]


def test_fix_can_cite_ops_of_other_runs_of_the_task(ran: KnowledgeBase) -> None:
    write_one(ran)

    reply = ran.decide_procedure(
        DecideRequest(
            id="p1", state="adopted", steps=[{"name": "書く", "body": "x", "ops": ["o5"]}]
        )
    )

    assert reply.ok, reply.text
    assert ran.ops.steps(2)[0].ops == (5,)


def test_fix_compares_with_other_adopted_ones(ran: KnowledgeBase) -> None:
    write_one(ran)
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))

    reply = ran.decide_procedure(DecideRequest(id="p2", state="adopted", steps=STEPS[:2]))

    assert reply.text.splitlines()[2] == "採用済みとのステップの一致: p1 と 50%"


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (DecideRequest(id="p9", state="adopted"), "rejected: not_found"),
        (DecideRequest(id="r1", state="adopted"), "rejected: bad_value"),
        (DecideRequest(id="p1", state="pending"), "rejected: bad_value"),
        (DecideRequest(id="p1", state="adopted", recheck_days=0), "rejected: bad_value"),
        (DecideRequest(id="p1", state="dropped", steps=STEPS), "rejected: bad_value"),
        (DecideRequest(id="p1", state="adopted", steps=[]), "rejected: bad_value"),
        (
            DecideRequest(
                id="p1", state="adopted", steps=[{"name": "x", "body": "y", "ops": ["o99"]}]
            ),
            "rejected: not_found",
        ),
        (DecideRequest(id="p1", state="adopted", claims=["c9"]), "rejected: not_found"),
        (DecideRequest(id="p1", state="adopted", claims=["e1"]), "rejected: bad_value"),
    ],
)
def test_decide_refuses(ran: KnowledgeBase, request_: DecideRequest, expected: str) -> None:
    write_one(ran)

    assert reason(ran.decide_procedure(request_)) == expected
    (procedure,) = ran.ops.procedures()
    assert procedure.state == "pending"


def test_closed_claims_cannot_be_the_basis(ran: KnowledgeBase) -> None:
    ran.remember(CALLER, fact("決裁は部長"))
    ran.retire(CALLER, "c1", "変わった")
    write_one(ran)

    reply = ran.decide_procedure(DecideRequest(id="p1", state="adopted", claims=["c1"]))

    assert reason(reply) == "rejected: already_closed"


def test_replaced_procedure_cannot_be_decided(ran: KnowledgeBase) -> None:
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted", steps=STEPS[:2]))

    reply = ran.decide_procedure(DecideRequest(id="p1", state="dropped"))

    assert reason(reply) == "rejected: already_replaced"
    assert "p2 について決める" in reply.text


def test_tools_through_the_server(ran: KnowledgeBase) -> None:
    # サーバーを通した形は test_server.py の入力の検査に任せ、ここでは記録に残らないことだけを見る
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))
    tools = {call.tool for call in ran.store.snapshot(with_calls=True).calls}
    assert not tools & {"write_procedure", "decide_procedure"}


def other_task(kb: KnowledgeBase, tmp_path: Path) -> None:
    source = write(
        tmp_path / "o.jsonl",
        [
            use("x1", "Bash", "2026-11-25T11:00:00Z", command="scripts/ws task done"),
            result("x1", "完了"),
        ],
    )
    vocab = [{"name": "別の業務", "kind": "task", "raw": "task done"}]
    request = IngestRequest(
        task="別の業務", env="pi", env_kind="Linux", who="山田", source=source, vocab=vocab
    )
    assert kb.ingest(request).ok
    assert kb.write_procedure("別の業務", "r3", [{"name": "探す", "body": "x", "ops": ["o6"]}]).ok


def test_only_the_same_task_is_compared_or_cited(ran: KnowledgeBase, tmp_path: Path) -> None:
    other_task(ran, tmp_path)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))

    text = write_one(ran, STEPS[:1])
    cited = ran.decide_procedure(
        DecideRequest(
            id="p2", state="adopted", steps=[{"name": "探す", "body": "x", "ops": ["o6"]}]
        )
    )

    assert text.splitlines()[1] == "同じ業務の採用済みの手順は無い（比べる相手が無い）"
    assert reason(cited) == "rejected: not_found"


def test_equal_matches_are_listed_by_id(ran: KnowledgeBase) -> None:
    write_one(ran, STEPS[:2])
    write_one(ran, STEPS[:2])
    for i in (1, 2):
        ran.decide_procedure(DecideRequest(id=f"p{i}", state="adopted"))

    assert (
        write_one(ran, STEPS[:2]).splitlines()[1]
        == "採用済みとのステップの一致: p1 と 100%、p2 と 100%"
    )


def test_seventy_percent_counts_as_the_same_way(ran: KnowledgeBase) -> None:
    ten = [{"name": f"段階{i}", "body": "x"} for i in range(10)]
    write_one(ran, ten)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))

    text = write_one(ran, [*ten[:7], *({"name": f"別{i}", "body": "x"} for i in range(3))])

    assert text.splitlines()[1:] == [
        "採用済みとのステップの一致: p1 と 70%",
        "採用済みとほぼ同じなので、read_ops(view=steps) には出ない。採るなら decide_procedure で決める",
    ]


def test_fix_carries_over_claims_and_interval_unless_given(ran: KnowledgeBase) -> None:
    ran.remember(CALLER, fact("決裁は部長"))
    ran.remember(CALLER, fact("締めは月末"))
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted", claims=["c1"], recheck_days=30))

    ran.decide_procedure(
        DecideRequest(
            id="p1", state="adopted", steps=[{"name": "新しい段階", "body": "見積を出す"}]
        )
    )
    ran.decide_procedure(
        DecideRequest(id="p2", state="adopted", steps=STEPS[:1], claims=["c2"], recheck_days=7)
    )

    second, third = sorted(ran.ops.procedures([2, 3]), key=lambda p: p.id)
    assert (second.claims, second.recheck_days) == ((1,), 30)
    assert (third.claims, third.recheck_days) == ((2,), 7)
    assert 2 in ran.ops.search_procedures(["見積"], 5)


@pytest.mark.parametrize(
    ("change", "removed"),
    [
        # 1 件足すつもりで新しい根拠だけを渡すと、前の根拠が外れる
        ({"claims": ["c3"]}, ["外した根拠: c1、c2"]),
        ({"claims": ["c3", "c2"]}, ["外した根拠: c1"]),
        ({"claims": ["c3", "c2"], "steps": STEPS[:1]}, ["外した根拠: c1"]),
        ({"claims": [], "state": "dropped"}, ["外した根拠: c1、c2"]),
        ({"claims": ["c3", "c2", "c1"]}, []),
        ({}, []),
        ({"steps": STEPS[:1]}, []),
    ],
)
def test_the_reply_names_the_bases_that_were_removed(
    ran: KnowledgeBase, change: dict[str, Any], removed: list[str]
) -> None:
    for text in ("決裁は部長", "締めは月末", "窓口は総務"):
        ran.remember(CALLER, fact(text))
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted", claims=["c1", "c2"]))

    reply = ran.decide_procedure(DecideRequest(**{"id": "p1", "state": "adopted", **change}))

    assert reply.ok, reply.text
    # 状態の行（と、採ったときは今の根拠の行）のすぐ下に出す
    above = 1 if change.get("state") == "dropped" else 2
    assert reply.text.splitlines()[above:] == removed


def test_adopted_shows_the_current_bases(ran: KnowledgeBase) -> None:
    ran.remember(CALLER, fact("決裁は部長"))
    ran.remember(CALLER, fact("締めは月末"))
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted", claims=["c2", "c1"]))

    lines = content(ran.read_ops(ReadOpsRequest(view="adopted")).text)

    assert lines[0].startswith("p1 [採用] ")
    assert lines[1:3] == ["   根拠: c2、c1", "   1. 探す / 元の操作 o1"]


@pytest.fixture
def adopted_on_closed(ran: KnowledgeBase) -> KnowledgeBase:
    """c1・c2 を根拠にして p1 を採り、そのあと c1 を c3 に置き換えた状態（c2 は有効なまま）。"""
    ran.remember(CALLER, fact("決裁は部長"))
    ran.remember(CALLER, fact("締めは月末"))
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted", claims=["c1", "c2"]))
    replaced = ran.remember(
        CALLER,
        fact("決裁は課長", replaces="c1", valid_from="2026-11-25", replace_reason="変わった"),
    )
    assert replaced.ok, replaced.text
    return ran


@pytest.mark.parametrize(
    "request_",
    [
        DecideRequest(id="p1", state="adopted", steps=[{"name": "新しい段階", "body": "見積"}]),
        DecideRequest(id="p1", state="adopted", recheck_days=30),
    ],
)
def test_adopting_refuses_an_inherited_closed_claim(
    adopted_on_closed: KnowledgeBase, request_: DecideRequest
) -> None:
    reply = adopted_on_closed.decide_procedure(request_)

    assert reply.text.splitlines() == [
        "rejected: already_closed",
        "already_closed: p1 が根拠にしている c1 は既に閉じている。今の有効な主張は c3。"
        "p1 の今の根拠は c1、c2。claims に、残す根拠と置き換え先を全部渡し直す"
        "（根拠を外すなら claims に空のリストを渡す）",
    ]
    (procedure,) = adopted_on_closed.ops.procedures()
    assert (procedure.id, procedure.claims, procedure.recheck_days) == (1, (1, 2), 180)


def test_every_closed_inherited_claim_is_named(adopted_on_closed: KnowledgeBase) -> None:
    assert adopted_on_closed.retire(CALLER, "c2", "締めが無くなった").ok

    reply = adopted_on_closed.decide_procedure(DecideRequest(id="p1", state="adopted"))

    first, second, third = reply.text.splitlines()
    assert first == "rejected: already_closed"
    assert second == (
        "already_closed: p1 が根拠にしている c1 は既に閉じている。今の有効な主張は c3"
    )
    assert third.startswith("already_closed: p1 が根拠にしている c2 は既に閉じている。")
    assert "p1 の今の根拠は c1、c2。" in third


@pytest.mark.parametrize(
    ("request_", "claims"),
    [
        (DecideRequest(id="p1", state="adopted", recheck_days=30, claims=["c3", "c2"]), (3, 2)),
        (DecideRequest(id="p1", state="adopted", recheck_days=30, claims=[]), ()),
        (DecideRequest(id="p1", state="dropped"), (1, 2)),
    ],
)
def test_given_claims_or_dropping_pass_over_an_inherited_closed_claim(
    adopted_on_closed: KnowledgeBase, request_: DecideRequest, claims: tuple[int, ...]
) -> None:
    reply = adopted_on_closed.decide_procedure(request_)

    assert reply.ok, reply.text
    (procedure,) = adopted_on_closed.ops.procedures()
    assert (procedure.state, procedure.claims) == (request_.state, claims)


def test_fixing_with_empty_claims_drops_the_inherited_ones(
    adopted_on_closed: KnowledgeBase,
) -> None:
    reply = adopted_on_closed.decide_procedure(
        DecideRequest(id="p1", state="adopted", steps=STEPS[:1], claims=[])
    )

    assert reply.ok, reply.text
    (fixed,) = adopted_on_closed.ops.procedures([2])
    assert (fixed.state, fixed.claims) == ("adopted", ())


def test_fix_reply_has_one_comparison_line(ran: KnowledgeBase) -> None:
    write_one(ran)
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))

    reply = ran.decide_procedure(DecideRequest(id="p2", state="adopted", steps=STEPS[:2]))

    assert len(reply.text.splitlines()) == 3


def test_fix_compares_only_within_the_task(ran: KnowledgeBase, tmp_path: Path) -> None:
    other_task(ran, tmp_path)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted"))
    write_one(ran)

    reply = ran.decide_procedure(DecideRequest(id="p2", state="adopted", steps=STEPS[:1]))

    assert len(reply.text.splitlines()) == 2


def _basis_marks(kb: KnowledgeBase) -> list[str]:
    reply = kb.read_ops(ReadOpsRequest(view="adopted"))
    return [line for line in reply.text.splitlines() if "⚠ 根拠の主張" in line]


def test_adopted_marks_bases_that_are_overdue_or_closed(
    ran: KnowledgeBase, clock: FakeClock
) -> None:
    ran.remember(CALLER, fact("決裁は部長"))
    ran.remember(CALLER, fact("締めは月末"))
    # 手順の根拠の c3 は期限を持たない推論で、c2 に頼っている
    ran.remember(
        CALLER,
        fact(
            "月末に部長の決裁が要る",
            kind="inference",
            recheck_days=None,
            based_on=[{"claim": "c2", "effect": "締め"}],
        ),
    )
    write_one(ran)
    ran.decide_procedure(
        DecideRequest(id="p1", state="adopted", claims=["c1", "c3"], recheck_days=365)
    )
    assert _basis_marks(ran) == []
    # 期限の当日は付けない
    clock.now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    assert _basis_marks(ran) == []

    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert _basis_marks(ran) == [
        "   ⚠ 根拠の主張が要再確認: c1、c2（c3 経由）（主張の出所を読み直し、今も正しければ recheck、"
        "変わっていれば remember の replaces をしてから進める）"
    ]

    ran.retire(CALLER, "c1", "決裁の担当が変わった")
    assert _basis_marks(ran) == [
        "   ⚠ 根拠の主張が閉じている: c1（history で経緯を見て手順を見直す。根拠を直すなら、"
        "decide_procedure の claims に残す根拠と置き換え先を全部渡し直す。今の根拠は c1、c3）",
        "   ⚠ 根拠の主張が要再確認: c2（c3 経由）（主張の出所を読み直し、今も正しければ recheck、"
        "変わっていれば remember の replaces をしてから進める）",
    ]


def test_a_basis_rechecked_only_from_a_note_keeps_the_procedure_mark(
    ran: KnowledgeBase, clock: FakeClock
) -> None:
    ran.remember(CALLER, fact("決裁は部長"))
    write_one(ran)
    ran.decide_procedure(DecideRequest(id="p1", state="adopted", claims=["c1"], recheck_days=365))
    locator = ran.write_doc(CALLER, "まとめ", "決裁は部長のままで変わらない\n").text.split(
        " を置いた"
    )[0]
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    # c1 にはまとめ以外の出所があるので、まとめの引用では確かめた日が進まない
    assert ran.recheck(
        CALLER, "c1", {"locator": locator, "quote": "決裁は部長のままで変わらない"}
    ).ok

    clock.now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert [line.split("（")[0] for line in _basis_marks(ran)] == ["   ⚠ 根拠の主張が要再確認: c1"]
