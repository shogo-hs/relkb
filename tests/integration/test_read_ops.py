from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.outbound.doc_folder import DocFolder
from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.application.use_cases.read_ops import ReadOps, ReadOpsRequest
from relkb.domain.entities.operations import NewOp, NewProcedure, NewRun, NewStep, Vocab
from relkb.domain.services.procedures import procedure_index

from .conftest import FakeClock, content

# 時計は 2026-11-25 の正午（UTC）
RUN = NewRun(
    task="見積",
    env="pi",
    env_kind="linux",
    who="me",
    at="2026-11-24T10:00:00Z",
    source="/logs/a.jsonl",
    started_at="2026-11-24T09:00:00Z",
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
        "at": f"2026-11-24T09:{seq:02d}:00Z",
        "changes": True,
        "trace": f"t{seq}",
        "origin": "record",
    }
    return NewOp(**{**values, **change})  # type: ignore[arg-type]


def step(name: str, *ops: int, **change: object) -> NewStep:
    values: dict[str, object] = {"name": name, "skill": "", "body": "", "result": "ok", "ops": ops}
    return NewStep(**{**values, **change})  # type: ignore[arg-type]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[RelateOpsStore]:
    opened = RelateOpsStore(tmp_path / "ops")
    yield opened
    opened.close()


@pytest.fixture
def claims(tmp_path: Path) -> Iterator[RelateStore]:
    opened = RelateStore(tmp_path / "store")
    yield opened
    opened.close()


@pytest.fixture
def read(store: RelateOpsStore, claims: RelateStore, tmp_path: Path, clock: FakeClock) -> Any:
    use_case = ReadOps(store, claims, DocFolder(tmp_path / "docs"), clock)

    def run(**arguments: Any) -> list[str]:
        reply = use_case(ReadOpsRequest(**arguments))
        assert reply.ok is True, reply.text
        return reply.text.splitlines()

    return run


def procedure(
    store: RelateOpsStore,
    steps: list[NewStep],
    *,
    task: str = "見積",
    made_at: str = "2026-11-20T00:00:00Z",
    **options: Any,
) -> int:
    days = options.pop("recheck_days", None)
    draft = NewProcedure(task, made_at, (), days, procedure_index(task, steps))
    return store.add_procedure(draft, steps, **options)


def adopt(store: RelateOpsStore, steps: list[NewStep], **options: Any) -> int:
    return procedure(store, steps, state="adopted", decided_at="2026-11-21T00:00:00Z", **options)


def test_all_lists_the_newest_run_in_order_with_short_commands(
    store: RelateOpsStore, read: Any
) -> None:
    store.add_run(replace(RUN, started_at="2026-11-01T00:00:00Z"), [op(9, trace="old")])
    long = "python3 - <<'PY'\n" + "x" * 300 + "\nPY"
    store.add_run(
        RUN, [op(1, ok=False, reason="Exit code 1\n続き"), op(2, command=long, target="")]
    )

    lines = content("\n".join(read()))

    assert (
        lines[0]
        == "r2 見積 / pi（linux） / me / 2026-11-24T09:00:00Z から / ゴールに着いた / 操作 2 件"
    )
    assert lines[1] == "o2 #1 ✗ ファイルを書く a1.txt: echo 1 > a1.txt"
    assert lines[2] == "   理由: Exit code 1 続き"
    assert lines[3] == "o3 #2 ✓ ファイルを書く: " + " ".join(long.splitlines())[:120] + "…"
    assert len(lines) == 4


def test_all_keeps_a_command_of_exactly_the_preview_length(
    store: RelateOpsStore, read: Any
) -> None:
    store.add_run(RUN, [op(1, command="y" * 120, target="")])

    assert content("\n".join(read()))[1] == "o1 #1 ✓ ファイルを書く: " + "y" * 120


def test_all_filters_runs_and_ops(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(1), op(2, name="grep", command="grep -n 見積 a.md")])
    store.add_run(replace(RUN, env="mac", task="請求", started_at="2026-11-25T00:00:00Z"), [op(3)])

    assert content("\n".join(read()))[0].startswith("r2 請求 / mac")
    assert content("\n".join(read(task="見積")))[0].startswith("r1 見積")
    assert content("\n".join(read(env="pi")))[0].startswith("r1 見積")
    found = content("\n".join(read(task="見積", q="見積")))
    assert found[0].endswith("操作 1 件")
    assert [line.split()[0] for line in found[1:]] == ["o2"]
    assert read(task="無い業務") == ["当たる実行は無い"]


@pytest.fixture
def three_runs(store: RelateOpsStore) -> None:
    """実行 3 本を入れる。deploy に当たる操作は、いちばん新しい r3 と、前の r1 に在る。"""
    store.add_run(RUN, [op(1), op(2, command="ls deploy/app", ok=False, reason="r")])
    second = replace(RUN, started_at="2026-11-24T10:00:00Z")
    store.add_run(second, [op(3, command="ls docs")])
    third = replace(RUN, env="mac", started_at="2026-11-24T11:00:00Z")
    store.add_run(third, [op(4, name="Deploy する"), op(5), op(6, target="DEPLOY.md")])


def test_all_with_q_finds_ops_in_every_run_newest_first(three_runs: None, read: Any) -> None:
    r3 = "r3 見積 / mac（linux） / me / 2026-11-24T11:00:00Z から / ゴールに着いた / 操作 2 件"
    r1 = "r1 見積 / pi（linux） / me / 2026-11-24T09:00:00Z から / ゴールに着いた / 操作 1 件"
    o4 = "o4 #4 ✓ Deploy する a4.txt: echo 4 > a4.txt"
    o6 = "o6 #6 ✓ ファイルを書く DEPLOY.md: echo 6 > a6.txt"
    o2 = "o2 #2 ✗ ファイルを書く a2.txt: ls deploy/app"

    assert content("\n".join(read(q="deploy"))) == [r3, o4, o6, r1, o2, "   理由: r"]
    assert content("\n".join(read(q="deploy", env="pi"))) == [r1, o2, "   理由: r"]
    # limit と offset は、実行ではなく当たった操作に効く。見出しの件数は、その実行で当たった全部
    first = read(q="deploy", limit=1)
    assert content("\n".join(first)) == [r3, o4]
    assert first[-1] == "続きがある（残り 2 件。offset=1 で次を読む）"
    rest = read(q="deploy", limit=2, offset=1)
    assert content("\n".join(rest)) == [r3, o6, r1, o2, "   理由: r"]
    assert not rest[-1].startswith("続き")


def test_all_with_q_that_misses_tells_how_many_runs_were_read(three_runs: None, read: Any) -> None:
    assert read(q="無い語") == ["当たる操作は無い（実行 3 本を見た）"]
    assert read(q="無い語", env="mac") == ["当たる操作は無い（実行 1 本を見た）"]
    assert read(q="deploy", task="無い業務") == ["当たる実行は無い"]


@pytest.mark.parametrize("q", [None, "", " "])
def test_all_without_a_word_reads_only_the_newest_run(
    three_runs: None, read: Any, q: str | None
) -> None:
    assert [line.split()[0] for line in content("\n".join(read(q=q)))] == ["r3", "o4", "o5", "o6"]


def test_days_are_shown_in_the_zone_of_the_clock(
    store: RelateOpsStore, read: Any, clock: FakeClock
) -> None:
    # 日本時間 11/26 の朝 7 時台に済ませた業務。UTC では、まだ前の日の 22 時台
    clock.now = datetime(2026, 11, 26, 7, 30, tzinfo=timezone(timedelta(hours=9)))
    ops = [
        op(1, at="2026-11-25T22:00:00Z", ok=False, reason="r"),
        op(2, at="2026-11-25T22:10:00Z"),
    ]
    at = "2026-11-25T22:20:00Z"
    adopted = procedure(
        store, [step("書く")], made_at=at, recheck_days=1, state="adopted", decided_at=at
    )
    run = replace(RUN, started_at="2026-11-25T22:00:00Z")
    store.add_run(run, ops, used=adopted, used_ok=True)
    procedure(store, [step("書く")], task="請求", made_at=at)

    fresh = "✓1 回・✗1 回 / 最後に通った 2026-11-26 / 最後にダメ 2026-11-26 / 通ってから 0 日"
    head = "p1 [採用] 見積 / 作った 2026-11-26 / 決めた 2026-11-26 / 最後に通った 2026-11-26 / 期限 2026-11-27"
    checked = read(check=[{"name": "ファイルを書く", "env": "pi"}])
    assert content("\n".join(checked)) == [f"ファイルを書く @ pi: {fresh}"]
    assert content("\n".join(read(view="failed")))[0] == f"pi ファイルを書く: {fresh}"
    assert content("\n".join(read(view="steps")))[0] == (
        "p2 [未] 請求 / 作った 2026-11-26 / 決めた なし / 最後に通った なし"
    )
    # 期限も同じ日付から数える。当日は印を付けず、次の日の 0 時から付ける
    clock.now += timedelta(days=1)
    assert content("\n".join(read(view="adopted"))) == [head, "   1. 書く"]
    clock.now = clock.now.replace(day=28, hour=0, minute=0)
    assert content("\n".join(read(view="adopted")))[1].startswith(
        "   ⚠ 要再確認（期限 2026-11-27 を過ぎた"
    )


def test_lists_are_paged(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(i) for i in range(1, 6)])

    first = read(limit=2)
    assert [line.split()[0] for line in content("\n".join(first))[1:]] == ["o1", "o2"]
    assert first[-1] == "続きがある（残り 3 件。offset=2 で次を読む）"
    last = read(limit=2, offset=4)
    assert [line.split()[0] for line in content("\n".join(last))[1:]] == ["o5"]
    assert not last[-1].startswith("続き")
    assert [line.split()[0] for line in content("\n".join(read(limit=0, offset=-3)))[1:]] == ["o1"]
    assert len(content("\n".join(read(limit=500)))) == 6


def test_page_has_no_more_when_it_ends_exactly(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(i) for i in range(1, 5)])

    assert not read(limit=2, offset=2)[-1].startswith("続き")
    assert read(limit=2, offset=1)[-1] == "続きがある（残り 1 件。offset=3 で次を読む）"


def test_op_returns_one_op_with_the_whole_command(store: RelateOpsStore, read: Any) -> None:
    command = "python3 - <<'PY'\nprint(1)\nPY"
    store.add_run(
        RUN, [op(1, command=command, ok=False, reason="落ちた", cut_from=60000, changes=False)]
    )

    assert content("\n".join(read(op="o1", view="vocab"))) == [
        "o1 #1 ✗ ファイルを書く a1.txt: python3 - <<'PY' print(1) PY",
        "   日時 2026-11-24T09:01:00Z / 記録から / 状態を変えない / trace t1",
        "   理由: 落ちた",
        "   コマンドは元の 60000 字を上限で切ってある（そのままでは実行できない）",
        "   コマンド（全文）:",
        "python3 - <<'PY'",
        "print(1)",
        "PY",
    ]


def test_op_without_command_or_reason_is_two_lines(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(1, command="", origin="fix")])

    assert content("\n".join(read(op="o1"))) == [
        "o1 #1 ✓ ファイルを書く a1.txt",
        "   日時 2026-11-24T09:01:00Z / 人が足した / 状態を変える / trace t1",
    ]


def test_failed_counts_per_env_with_freshness(store: RelateOpsStore, read: Any) -> None:
    store.add_run(
        RUN,
        [
            op(1, at="2026-11-20T00:00:00Z"),
            op(2, ok=False, reason="古い", at="2026-11-22T00:00:00Z"),
            op(3, ok=False, reason="新しい", at="2026-11-23T00:00:00Z"),
            op(4, name="ls", ok=False, reason="無い", at="2026-11-24T00:00:00Z"),
        ],
    )
    store.add_run(replace(RUN, env="mac", task="請求"), [op(5, name="ls", ok=False, reason="m")])

    assert content("\n".join(read(view="failed"))) == [
        "pi ファイルを書く: ✓1 回・✗2 回 / 最後に通った 2026-11-20 / 最後にダメ 2026-11-23 / 通ってから 5 日",
        "   理由: 新しい",
        "mac ls: ✓0 回・✗1 回 / 最後に通った なし / 最後にダメ 2026-11-24 / 通ってから なし",
        "   理由: m",
        "pi ls: ✓0 回・✗1 回 / 最後に通った なし / 最後にダメ 2026-11-24 / 通ってから なし",
        "   理由: 無い",
    ]
    assert content("\n".join(read(view="failed", env="mac")))[0].startswith("mac ls")
    assert len(content("\n".join(read(view="failed", task="見積")))) == 4
    assert [line.split(":")[0] for line in content("\n".join(read(view="failed", q="LS")))][
        ::2
    ] == [
        "mac ls",
        "pi ls",
    ]
    assert read(view="failed", task="無い") == ["当たる、ダメだった操作は無い（絞らなければ 3 件）"]
    assert read(view="failed", env="無い") == ["当たる、ダメだった操作は無い（絞らなければ 3 件）"]


def test_check_tells_per_env_and_says_unknown_without_records(
    store: RelateOpsStore, read: Any
) -> None:
    store.add_run(
        RUN,
        [
            op(1, at="2026-11-20T00:00:00Z"),
            op(2, ok=False, reason="落ちた", at="2026-11-22T00:00:00Z"),
            op(3, name="ls", ok=False, reason="前", at="2026-11-21T00:00:00Z"),
            op(4, name="ls", at="2026-11-23T00:00:00Z"),
        ],
    )
    check = [
        {"name": "ファイルを書く", "env": "pi"},
        {"name": "ls", "env": "pi"},
        {"name": "ファイルを書く", "env": "mac"},
    ]

    assert content("\n".join(read(check=check, view="steps"))) == [
        "ファイルを書く @ pi: ✓1 回・✗1 回 / 最後に通った 2026-11-20 / 最後にダメ 2026-11-22 / 通ってから 5 日",
        "   ⚠ この環境では最後にダメだった: 落ちた",
        "ls @ pi: ✓1 回・✗1 回 / 最後に通った 2026-11-23 / 最後にダメ 2026-11-21 / 通ってから 2 日",
        "ファイルを書く @ mac: 分からない（この環境でのこの操作の記録が無い）",
    ]


def test_check_counts_a_never_passed_op_as_failing(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(1, ok=False, reason="r")])

    assert content("\n".join(read(check=[{"name": "ファイルを書く", "env": "pi"}])))[1] == (
        "   ⚠ この環境では最後にダメだった: r"
    )


def test_steps_lists_pending_drafts_newest_first(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(1), op(2)])
    procedure(store, [step("古い")], made_at="2026-11-01T00:00:00Z")
    body = "## やること\n見積書を作る"
    procedure(
        store,
        [
            step("調べる", 2, 1),
            step("書く", skill="ref-add", result="failed"),
            step("考える", body=body),
        ],
        task="請求",
    )
    dropped = procedure(store, [step("捨てる")])
    store.decide(dropped, state="dropped", at="2026-11-22T00:00:00Z")

    assert content("\n".join(read(view="steps"))) == [
        "p2 [未] 請求 / 作った 2026-11-20 / 決めた なし / 最後に通った なし",
        "   1. 調べる / 元の操作 o1、o2",
        "   2. 書く → スキル ref-add（ダメだった）",
        "   3. 考える",
        "      ## やること",
        "      見積書を作る",
        "p1 [未] 見積 / 作った 2026-11-01 / 決めた なし / 最後に通った なし",
        "   1. 古い",
    ]
    assert [line.split()[0] for line in content("\n".join(read(view="steps", task="見積")))] == [
        "p1",
        "1.",
    ]


def test_steps_hides_drafts_like_the_adopted_and_marks_different_ones(
    store: RelateOpsStore, read: Any
) -> None:
    names = [
        "調べる",
        "書く",
        "確かめる",
        "出す",
        "直す",
        "残す",
        "閉じる",
        "片付ける",
        "送る",
        "終える",
    ]
    adopt(store, [step(n) for n in names])
    adopt(store, [step("全然"), step("別")])
    # 10 件のうち 7 件が同じ（7 割ちょうど）なら出さない、6 件なら出す
    procedure(store, [step(n) for n in names[:7]] + [step("x"), step("y"), step("z")])
    procedure(store, [step(n) for n in names[:6]] + [step("x"), step("y"), step("z"), step("w")])
    replaced = procedure(store, [step("別のもの")])
    adopt(store, [step("別のもの")], replaces=replaced)

    lines = content("\n".join(read(view="steps")))

    assert [line.split()[0] for line in lines if line.startswith("p")] == ["p4"]
    assert lines[1] == (
        "   ⚠ 採用済みと大きく違う下書き: いちばん近い p1 とも一致は 60%"
        "（やり方が変わったなら、この下書きを採って p1 を捨てるか、p1 を直して採るかを人に聞く）"
    )


def named(letters: str) -> list[NewStep]:
    """1 字を 1 つのステップの名前にした列を作る。"""
    return [step(letter) for letter in letters]


def drafts(read: Any) -> list[str]:
    """view=steps に出る手順の id を返す。"""
    return [line.split()[0] for line in read(view="steps") if line.startswith("p")]


def test_steps_hides_a_draft_that_only_lags_behind_the_fixes(
    store: RelateOpsStore, read: Any
) -> None:
    first = adopt(store, named("abcd"))
    procedure(store, named("abcd"))
    # 採用済みを 2 回直すと、下書きとの一致は 4/6、4/8 と下がる。変わったのは採用済みの側
    second = adopt(store, named("abcdef"), replaces=first)
    adopt(store, named("abcdefgh"), replaces=second)

    assert read(view="steps") == ["採否を決めていない手順は無い"]


def test_steps_hides_a_draft_seventy_percent_like_a_replaced_one(
    store: RelateOpsStore, read: Any
) -> None:
    first = adopt(store, named("abcdefghij"))
    procedure(store, named("abcdefgxyz"))
    adopt(store, named("klmnopqrst"), replaces=first)

    # ちょうど 7 割は、今の採用済みと比べるときと同じく「ほぼ同じ」
    assert drafts(read) == []


def test_steps_still_marks_a_draft_that_differed_from_the_start(
    store: RelateOpsStore, read: Any
) -> None:
    first = adopt(store, named("abcd"))
    procedure(store, named("abxy"))
    adopt(store, named("abcdef"), replaces=first)

    lines = content("\n".join(read(view="steps")))

    assert lines[0].startswith("p2 [未] ")
    # 印に出すのは、今の採用済みの番号と、今の一致の割合
    assert lines[1] == (
        "   ⚠ 採用済みと大きく違う下書き: いちばん近い p3 とも一致は 33%"
        "（やり方が変わったなら、この下書きを採って p3 を捨てるか、p3 を直して採るかを人に聞く）"
    )


def test_steps_compares_a_draft_with_every_version_since_it_was_made(
    store: RelateOpsStore, read: Any
) -> None:
    first = adopt(store, named("abcd"))
    # 直した先が下書きのやり方に追いついて、さらに直された
    procedure(store, named("wxyz"))
    second = adopt(store, named("wxyz"), replaces=first)
    third = adopt(store, named("wxyzpqrs"), replaces=second)
    assert drafts(read) == []

    # 直したあとで前のやり方に戻った下書きは、本当の変化なので出す
    procedure(store, named("abcd"))
    # ほかの業務の版とは比べない
    other = adopt(store, named("abcd"), task="請求")
    adopt(store, named("mnop"), task="請求", replaces=other)
    assert drafts(read) == ["p5"]

    adopt(store, named("wxyzpqrstu"), replaces=third)
    assert drafts(read) == ["p5"]


def test_steps_hides_a_draft_like_the_way_that_was_dropped_later(
    store: RelateOpsStore, read: Any
) -> None:
    old = adopt(store, named("abcd"), recheck_days=180)
    procedure(store, named("abcd"))
    # 新しいやり方の下書きを採って、前の採用済みを捨てる（印の案内のとおり）
    new = procedure(store, named("wxyz"))
    store.decide(new, state="adopted", at="2026-11-22T00:00:00Z", recheck_days=180)
    store.decide(old, state="dropped", at="2026-11-22T00:00:00Z")
    assert drafts(read) == []

    # 捨てたあとで前のやり方に戻った下書きは出す
    back = procedure(store, named("abcd"), made_at="2026-11-23T00:00:00Z")
    assert drafts(read) == [f"p{back}"]


def test_steps_still_marks_a_draft_whose_twin_was_dropped_undecided(
    store: RelateOpsStore, read: Any
) -> None:
    adopt(store, named("abcd"))
    twin = procedure(store, named("wxyz"))
    procedure(store, named("wxyz"))
    # 一度も採っていない下書きを捨てても、同じやり方のもう 1 本は出したままにする
    store.decide(twin, state="dropped", at="2026-11-22T00:00:00Z")

    assert drafts(read) == ["p3"]


def test_steps_says_when_nothing_is_pending(store: RelateOpsStore, read: Any) -> None:
    adopt(store, [step("a")])
    procedure(store, [step("a")])

    assert read(view="steps") == ["採否を決めていない手順は無い"]


def test_steps_and_adopted_filter_by_full_text(store: RelateOpsStore, read: Any) -> None:
    procedure(store, [step("見積書を作る")])
    procedure(store, [step("請求書を送る")], task="請求")
    adopt(store, [step("請求書を送る")], task="経理")

    assert content("\n".join(read(view="steps", q="見積書")))[0].startswith("p1 ")
    assert content("\n".join(read(view="adopted", q="請求書")))[0].startswith("p3 ")
    # 絞ったせいで空のときは、1 件も無いときと違う文にする（まだ無いと読んで作り直さないように）
    assert read(view="adopted", q="見積書") == ["当たる採用済みの手順は無い（絞らなければ 1 件）"]
    assert read(view="steps", task="経理") == [
        "当たる、採否を決めていない手順は無い（絞らなければ 2 件）"
    ]


@pytest.mark.parametrize("view", ["steps", "adopted"])
def test_an_empty_q_does_not_filter_and_a_q_without_words_finds_nothing(
    store: RelateOpsStore, read: Any, view: str
) -> None:
    procedure(store, [step("見積書を作る")])
    adopt(store, [step("請求書を送る")], task="経理")
    everything = content("\n".join(read(view=view)))

    for blank in ("", " \u3000"):
        assert content("\n".join(read(view=view, q=blank))) == everything
    (line,) = read(view=view, q="?")
    assert line.startswith("当たる")
    assert line.endswith("（絞らなければ 1 件）")


def test_steps_with_q_hides_and_marks_the_same_drafts_as_without_it(
    store: RelateOpsStore, read: Any
) -> None:
    adopt(store, [step("書く", body="仕様を書く")])
    # q の語があるのは下書きだけ。採用済みが q で当たらなくても、比べる相手から落とさない
    procedure(store, [step("書く", body="仕様を raspberry で書く")])
    procedure(store, [step("測る", body="raspberry で測る")])

    narrowed = content("\n".join(read(view="steps", q="raspberry")))

    assert narrowed == content("\n".join(read(view="steps")))
    assert [line.split()[0] for line in narrowed if line.startswith("p")] == ["p3"]
    assert any("いちばん近い p1 とも一致は 0%" in line for line in narrowed)


def test_adopted_is_newest_passed_first_and_marks_overdue(store: RelateOpsStore, read: Any) -> None:
    never = adopt(store, [step("a")], made_at="2026-11-23T00:00:00Z")
    older = adopt(store, [step("b")], recheck_days=3)
    newer = adopt(store, [step("c")], recheck_days=30)
    store.add_run(replace(RUN, started_at="2026-11-10T00:00:00Z"), [], used=older, used_ok=True)
    store.add_run(replace(RUN, started_at="2026-11-12T00:00:00Z"), [], used=newer, used_ok=True)
    store.add_run(RUN, [], used=never)
    replaced = adopt(store, [step("d")])
    adopt(store, [step("e")], replaces=replaced, made_at="2026-11-01T00:00:00Z")
    procedure(store, [step("未")])

    lines = content("\n".join(read(view="adopted")))

    heads = [line for line in lines if line.startswith("p")]
    assert heads == [
        f"p{newer} [採用] 見積 / 作った 2026-11-20 / 決めた 2026-11-21 / 最後に通った 2026-11-12 / 期限 2026-12-12",
        f"p{older} [採用] 見積 / 作った 2026-11-20 / 決めた 2026-11-21 / 最後に通った 2026-11-10 / 期限 2026-11-13",
        f"p{never} [採用] 見積 / 作った 2026-11-23 / 決めた 2026-11-21 / 最後に通った なし",
        "p5 [採用] 見積 / 作った 2026-11-01 / 決めた 2026-11-21 / 最後に通った なし",
    ]
    marks = [line for line in lines if "⚠" in line]
    assert marks == [
        "   ⚠ 要再確認（期限 2026-11-13 を過ぎた。確かめながら進め、通ったら引いて通ったことを取り込む）"
    ]
    assert lines[lines.index(heads[1]) + 1] == marks[0]


def test_adopted_is_not_overdue_on_the_due_day(store: RelateOpsStore, read: Any) -> None:
    adopt(store, [step("a")], recheck_days=4)

    assert not any("⚠" in line for line in read(view="adopted"))


def test_vocab_lists_entries(store: RelateOpsStore, read: Any) -> None:
    store.add_vocab(
        [
            Vocab("ファイルを書く", "action", r"cat >|sed -i", ""),
            Vocab("git status", "check", "", "確かめる"),
        ]
    )

    assert content("\n".join(read(view="vocab"))) == [
        "[状態を変える操作] ファイルを書く / 当てる形: cat >|sed -i",
        "[確かめる操作] git status / 確かめる",
    ]
    assert content("\n".join(read(view="vocab", q="GIT"))) == [
        "[確かめる操作] git status / 確かめる"
    ]
    assert read(view="vocab", q="無い") == ["当たる語彙は無い（絞らなければ 2 件）"]


def test_repeats_lists_steps_seen_five_times_or_more(store: RelateOpsStore, read: Any) -> None:
    for _ in range(5):
        adopt(store, [step("調べる"), step("書く", skill="ref-add")])
    adopt(store, [step("調べる"), step("一度だけ")], task="請求")
    adopt(store, [step("四回")])
    for _ in range(3):
        adopt(store, [step("四回")])

    lines = read(view="repeats")
    assert content("\n".join(lines)) == [
        "調べる（p1・p2・p3・p4・p5・p6）: 6 回",
        "書く（p1・p2・p3・p4・p5）: 5 回（スキル ref-add を指している）",
    ]
    assert lines[-1].startswith("スキルやフックにするかは人が決める。")
    # スキルを指していないステップが見えていなければ、聞き方は出さない
    assert read(view="repeats", offset=1)[-1].startswith("</kb_content")
    assert content("\n".join(read(view="repeats", task="見積"))) == [
        "書く（p1・p2・p3・p4・p5）: 5 回（スキル ref-add を指している）",
        "調べる（p1・p2・p3・p4・p5）: 5 回",
    ]
    assert read(view="repeats", task="請求") == [
        "当たる、5 回以上出ているステップは無い（絞らなければ 2 件）"
    ]


@pytest.mark.parametrize(
    ("view", "nothing"),
    [
        ("failed", "ダメだった操作は無い"),
        ("steps", "採否を決めていない手順は無い"),
        ("adopted", "採用済みの手順は無い"),
        ("vocab", "登録済みの語彙は無い"),
        ("repeats", "5 回以上出ているステップは無い"),
    ],
)
def test_empty_store_says_the_same_with_and_without_filters(
    store: RelateOpsStore, read: Any, view: str, nothing: str
) -> None:
    store.add_run(RUN, [op(1)])

    assert read(view=view) == [nothing]
    assert read(view=view, task="見積", q="見積", env="pi") == [nothing]


def test_filters_that_miss_are_told_in_english(
    store: RelateOpsStore, read: Any, english: None
) -> None:
    store.add_run(RUN, [op(1, ok=False, reason="r")])
    store.add_vocab([Vocab("grep", "read", "", "")])

    assert read(q="deploy") == ["No matching operations (searched 1 run(s))"]
    assert read(view="vocab", q="deploy") == ["No matching vocabulary (1 without the filters)"]
    assert read(view="failed", q="deploy") == [
        "No matching failed operations (1 without the filters)"
    ]


@pytest.mark.parametrize(
    ("arguments", "first"),
    [
        ({"view": "everything"}, "rejected: bad_value"),
        ({"op": "c1"}, "rejected: bad_value"),
        ({"op": "o1", "check": [{"name": "a", "env": "b"}]}, "rejected: bad_value"),
        ({"q": "あ" * 2001}, "rejected: too_long"),
        ({"check": [{"name": "", "env": "pi"}]}, "rejected: bad_value"),
        ({"op": "o2"}, "rejected: not_found"),
        ({"op": "o02"}, "rejected: bad_value"),
    ],
)
def test_bad_requests_are_rejected(
    store: RelateOpsStore,
    claims: RelateStore,
    tmp_path: Path,
    clock: FakeClock,
    arguments: dict[str, Any],
    first: str,
) -> None:
    reply = ReadOps(store, claims, DocFolder(tmp_path / "docs"), clock)(ReadOpsRequest(**arguments))

    assert reply.ok is False
    assert reply.text.splitlines()[0] == first


def test_q_at_the_limit_is_accepted(store: RelateOpsStore, read: Any) -> None:
    assert read(q="あ" * 2000) == ["当たる実行は無い"]


def test_failed_counts_passes_only_within_the_task(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(1, ok=False, reason="r")])
    store.add_run(replace(RUN, task="請求"), [op(2), op(3)])

    assert content("\n".join(read(view="failed", task="見積")))[0].startswith(
        "pi ファイルを書く: ✓0 回・✗1 回"
    )
    assert content("\n".join(read(view="failed", env="pi")))[0].startswith(
        "pi ファイルを書く: ✓2 回・✗1 回"
    )


def test_check_goes_on_after_an_unknown_pair(store: RelateOpsStore, read: Any) -> None:
    store.add_run(RUN, [op(1), op(2, name="ls", ok=False, reason="r", at=op(1).at)])
    check = [
        {"name": "grep", "env": "pi"},
        {"name": "ファイルを書く", "env": "pi"},
        {"name": "ls", "env": "pi"},
    ]

    assert content("\n".join(read(check=check))) == [
        "grep @ pi: 分からない（この環境でのこの操作の記録が無い）",
        "ファイルを書く @ pi: ✓1 回・✗0 回 / 最後に通った 2026-11-24 / 最後にダメ なし / 通ってから 1 日",
        "ls @ pi: ✓0 回・✗1 回 / 最後に通った なし / 最後にダメ 2026-11-24 / 通ってから なし",
        "   ⚠ この環境では最後にダメだった: r",
    ]


def test_check_does_not_warn_when_pass_and_fail_are_at_the_same_time(
    store: RelateOpsStore, read: Any
) -> None:
    store.add_run(RUN, [op(1), op(2, ok=False, reason="r", at=op(1).at)])

    assert len(content("\n".join(read(check=[{"name": "ファイルを書く", "env": "pi"}])))) == 1


def test_all_says_when_the_run_has_not_reached_the_goal(store: RelateOpsStore, read: Any) -> None:
    store.add_run(replace(RUN, reached=False), [])

    assert content("\n".join(read()))[0].endswith("/ ゴールに着いていない / 操作 0 件")


def test_steps_compares_with_the_closest_adopted_and_ties_go_to_the_older(
    store: RelateOpsStore, read: Any
) -> None:
    adopt(store, [step("a"), step("b"), step("c"), step("d")])
    adopt(store, [step("a"), step("x"), step("y"), step("z")])
    adopt(store, [step("b"), step("a"), step("r"), step("s")])
    procedure(store, [step("a"), step("b"), step("m"), step("n")], recheck_days=1)

    lines = content("\n".join(read(view="steps")))

    assert (
        lines[0]
        == "p4 [未] 見積 / 作った 2026-11-20 / 決めた なし / 最後に通った なし / 期限 2026-11-21"
    )
    assert (
        lines[1]
        == "   ⚠ 要再確認（期限 2026-11-21 を過ぎた。確かめながら進め、通ったら引いて通ったことを取り込む）"
    )
    assert lines[2].startswith("   ⚠ 採用済みと大きく違う下書き: いちばん近い p1 とも一致は 50%")


def test_adopted_shows_steps_with_notes(store: RelateOpsStore, read: Any) -> None:
    pid = adopt(store, [step("調べる"), step("書く")])
    store.query("MATCH (s:Step {id: 2}) SET s.note = '月末は\n部長に聞く'")

    assert content("\n".join(read(view="adopted"))) == [
        f"p{pid} [採用] 見積 / 作った 2026-11-20 / 決めた 2026-11-21 / 最後に通った なし",
        "   1. 調べる",
        "   2. 書く",
        "      注: 月末は 部長に聞く",
    ]
