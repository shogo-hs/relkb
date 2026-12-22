import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.outbound.shared_folder import SharedFolder
from relkb.application.use_cases.read_ops import ReadOpsRequest
from relkb.application.use_cases.share import ShareRequest
from relkb.domain.entities.operations import NewOp, NewProcedure, NewRun, NewStep, Vocab
from relkb.domain.services.procedures import procedure_index
from relkb.ports.outbound.shared_files import SharedFileError

from .conftest import CALLER, SOURCE, FakeClock, content, fact

RUN = NewRun(
    "見積", "pi", "linux", "me", "2026-11-24T10:00:00Z", "/a.jsonl", "2026-11-24T09:00:00Z", True
)
VOCAB = [
    Vocab("grep", "read", "", ""),
    Vocab("ファイルを書く", "action", "", ""),
    Vocab("ls", "read", "", ""),
]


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
    values: dict[str, object] = {
        "name": name,
        "skill": "",
        "body": "やる",
        "result": "ok",
        "ops": ops,
    }
    return NewStep(**{**values, **change})  # type: ignore[arg-type]


def make(
    kb: KnowledgeBase, steps: list[NewStep], claims: tuple[int, ...] = (), **options: Any
) -> int:
    draft = NewProcedure("見積", "2026-11-20T00:00:00Z", claims, 30, procedure_index("見積", steps))
    return kb.ops.add_procedure(draft, steps, **options)


def share(kb: KnowledgeBase, **arguments: Any) -> tuple[bool, list[str]]:
    reply = kb.share(ShareRequest(**arguments))
    return reply.ok, reply.text.splitlines()


@pytest.fixture
def other(tmp_path: Path, clock: FakeClock) -> Iterator[KnowledgeBase]:
    opened = open_knowledge_base(Home(tmp_path / "other"), clock)
    yield opened
    opened.close()


@pytest.fixture
def adopted(kb: KnowledgeBase) -> int:
    kb.remember(CALLER, fact("見積の決裁は部長"))
    kb.remember(CALLER, fact("古い決まり"))
    kb.retire(CALLER, "c2", "変わった")
    kb.ops.add_vocab(VOCAB)
    # 別の実行の操作を先に入れて、操作の id とファイルの中の順番をずらす
    kb.ops.add_run(replace(RUN, task="請求"), [op(9, trace="before")])
    long = "python3 - <<'PY'\n" + "print(1)\n" * 3000 + "PY"
    kb.ops.add_run(
        RUN,
        [
            op(1, name="grep", ok=False, reason="無い", changes=False),
            op(2, name="grep", changes=False),
            op(3, command=long),
            op(4, name="ls", ok=False, reason="Permission denied"),
        ],
    )
    steps = [
        step("調べる", 3, 2),
        step("書く", 4, skill="ref-add", body=""),
        step("考える", body="## やること\n比べる"),
    ]
    return make(kb, steps, (1, 2, 99), state="adopted", decided_at="2026-11-21T00:00:00Z")


def test_out_writes_steps_ops_vocab_claims_and_failures(
    kb: KnowledgeBase, home: Home, adopted: int
) -> None:
    ok, lines = share(kb, direction="out", id=f"p{adopted}")

    path = home.shared / "p1.json"
    assert (ok, lines[0]) == (True, f"p1 を書き出した: {path}")
    assert (
        lines[1]
        == "ステップ 3 件・操作 3 件・根拠の主張 1 件（閉じた・無い主張 2 件は入れていない）"
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert [document[k] for k in ("format", "task", "who", "env", "env_kind")] == [
        "relkb-procedure/1",
        "見積",
        "me",
        "pi",
        "linux",
    ]
    # 保存先の id（ステップ・操作・主張）は入れない
    assert document["steps"] == [
        {"name": "調べる", "skill": "", "body": "やる", "result": "ok", "ops": [1, 2]},
        {"name": "書く", "skill": "ref-add", "body": "", "result": "ok", "ops": [3]},
        {"name": "考える", "skill": "", "body": "## やること\n比べる", "result": "ok", "ops": []},
    ]
    assert [(o["name"], o["trace"], o["ok"]) for o in document["ops"]] == [
        ("grep", "t1", False),
        ("grep", "t2", True),
        ("ファイルを書く", "t3", True),
    ]
    assert document["ops"][2]["command"].count("print(1)") == 3000
    # 語彙とダメだった記録は、手順の操作の名前のものだけ（ls は手順に入っていない）
    assert [v["name"] for v in document["vocab"]] == ["ファイルを書く", "grep"]
    assert document["claims"] == [{"text": "見積の決裁は部長", "sources": ["docs/handbook.md"]}]
    assert document["failures"] == [{"env": "pi", "name": "grep", "times": 1, "reason": "無い"}]


def test_out_masks_what_was_stored_before(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase
) -> None:
    # 伏せずに取り込んだ版の記録。保存先に値が残っている
    value = "Zq7" + "xK2" * 5
    kb.remember(CALLER, fact("鍵を作り直した", sources=[{**SOURCE, "locator": f"docs/{value}.md"}]))
    kb.ops.add_vocab([Vocab("grep", "read", "", f"API_KEY={value}")])
    kb.ops.add_run(
        RUN,
        [
            op(1, name="grep", command=f"SERVICE_KEY={value} run", target=f"https://u:{value}@h"),
            op(2, name="grep", ok=False, reason=f"{'x' * 482}{value}"),
        ],
    )
    steps = [step("調べる", 1, 2, body=f"値 {value} を使う")]
    pid = make(kb, steps, (1,), state="adopted", decided_at="x")

    ok, lines = share(kb, direction="out", id=f"p{pid}")

    text = (home.shared / "p1.json").read_text(encoding="utf-8")
    assert ok, lines
    assert value not in text
    document = json.loads(text)
    assert [o["command"] for o in document["ops"]] == ["SERVICE_KEY=*** run", "echo 2 > a2.txt"]
    assert document["ops"][0]["target"] == "https://u:***@h"
    assert document["failures"][0]["reason"] == document["ops"][1]["reason"] == "x" * 482 + "***"
    assert document["steps"][0]["body"] == "値 *** を使う"
    assert document["claims"][0]["sources"] == ["docs/***.md"]
    # 保存先の記録は変えない。伏せても漏れはありうるので、渡す前に見るように言う
    stored = kb.ops.op(1)
    assert stored is not None and value in stored.command
    assert lines[2].startswith("渡す前に、ファイルの中を人が目で確かめる")
    assert share(other, direction="in", path=str(home.shared / "p1.json"))[0]


def test_out_leaves_out_failures_of_other_tasks(kb: KnowledgeBase, home: Home) -> None:
    kb.ops.add_vocab(VOCAB)
    kb.ops.add_run(RUN, [op(1), op(2, ok=False, reason="この業務の理由")])
    kb.ops.add_run(replace(RUN, task="請求"), [op(3, ok=False, reason="よその業務の理由")])
    pid = make(kb, [step("書く", 1)], state="adopted", decided_at="x")

    share(kb, direction="out", id=f"p{pid}")

    document = json.loads((home.shared / "p1.json").read_text(encoding="utf-8"))
    assert [(f["times"], f["reason"]) for f in document["failures"]] == [(1, "この業務の理由")]


def test_only_the_owner_can_read_what_was_written(tmp_path: Path) -> None:
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(0o755)
    # 前の版が途中で止まって残した、誰でも読める書きかけ
    (folder / "p1.json.tmp").write_text("x")
    (folder / "p1.json.tmp").chmod(0o644)

    written = Path(SharedFolder(folder).write("p1.json", "中身"))

    assert folder.stat().st_mode & 0o777 == 0o700
    assert written.stat().st_mode & 0o777 == 0o600
    assert written.read_text(encoding="utf-8") == "中身"


def test_out_without_ops_or_claims(kb: KnowledgeBase, home: Home) -> None:
    pid = make(kb, [step("a")], state="adopted", decided_at="x")

    assert (
        share(kb, direction="out", id=f"p{pid}")[1][1]
        == "ステップ 1 件・操作 0 件・根拠の主張 0 件"
    )
    document = json.loads((home.shared / "p1.json").read_text(encoding="utf-8"))
    assert (document["who"], document["env"], document["env_kind"], document["ops"]) == (
        "",
        "",
        "",
        [],
    )


@pytest.mark.parametrize(
    ("arguments", "first"),
    [
        ({"direction": "out"}, "rejected: bad_value"),
        ({"direction": "in"}, "rejected: bad_value"),
        ({"direction": "sideways", "id": "p1"}, "rejected: bad_value"),
        ({"direction": "sideways", "path": "x"}, "rejected: bad_value"),
        ({"direction": "out", "id": "c1"}, "rejected: bad_value"),
        ({"direction": "out", "id": "p9"}, "rejected: not_found"),
        ({"direction": "out", "id": "p2"}, "rejected: not_adopted"),
        ({"direction": "out", "id": "p3"}, "rejected: not_found"),
        ({"direction": "in", "path": "/no/such/file.json"}, "rejected: read_failed"),
    ],
)
def test_bad_requests_are_rejected(
    kb: KnowledgeBase, arguments: dict[str, Any], first: str
) -> None:
    make(kb, [step("a")], state="adopted", decided_at="x")
    make(kb, [step("a")])
    replaced = make(kb, [step("a")], state="adopted", decided_at="x")
    make(kb, [step("a")], state="adopted", decided_at="x", replaces=replaced)

    ok, lines = share(kb, **arguments)

    assert (ok, lines[0]) == (False, first)


def test_in_makes_shared_ops_and_a_pending_procedure_without_a_run(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase, adopted: int
) -> None:
    share(kb, direction="out", id=f"p{adopted}")
    path = str(home.shared / "p1.json")
    other.ops.add_vocab([Vocab("grep", "read", "^grep", "こちらの注")])
    other.ops.add_run(
        replace(RUN, env="mac"),
        [
            op(1, name="grep", ok=False, reason="BSD", trace="x"),
            # 同じ時刻に通った・ダメだった操作は、最後にダメだったとは言わない
            op(2, ok=False, reason="r", trace="y"),
            op(3, at=op(2).at, trace="z"),
        ],
    )

    ok, lines = share(other, direction="in", path=path)

    assert ok is True
    assert lines[:2] == [
        "p1 を未の手順として作った（配られた手順。操作 3 件）",
        "採るかは人が決める（read_ops の view=steps で読む）",
    ]
    assert content("\n".join(lines)) == [
        "突き合わせ（この保存先の記録で、ステップの元の操作が通るか）:",
        "   1. 調べる: ⚠ grep は mac で最後にダメだった（BSD）",
        "渡された根拠（こちらの主張ではない。使うなら出所を確かめて remember で覚える）:",
        "   見積の決裁は部長（出所: docs/handbook.md）",
        "作った人の記録でダメだった操作:",
        "   pi grep: ✗1 回 / 無い",
    ]
    [procedure] = other.ops.procedures(state="pending")
    assert (procedure.task, procedure.made_at, procedure.claims) == (
        "見積",
        "2026-11-25T12:00:00Z",
        (),
    )
    assert [(s.name, s.skill, s.body, s.ops) for s in other.ops.steps(procedure.id)] == [
        ("調べる", "", "やる", (4, 5)),
        ("書く", "ref-add", "", (6,)),
        ("考える", "", "## やること\n比べる", ()),
    ]
    shared = [other.ops.op(i) for i in (4, 5, 6)]
    assert [(o.origin, o.trace, o.seq) for o in shared if o] == [
        ("shared", "shared:t1", 1),
        ("shared", "shared:t2", 2),
        ("shared", "shared:t3", 3),
    ]
    assert shared[2] is not None and shared[2].command.count("print(1)") == 3000
    # 実行は作らない。配られた操作は、いちばん新しい実行にも、回数にも出ない
    assert [r.env for r in other.ops.runs()] == ["mac"]
    assert other.ops.run_of(4) is None
    assert other.ops.run_of(1) is not None
    assert [(s.env, s.name) for s in other.ops.seen()] == [
        ("mac", "grep"),
        ("mac", "ファイルを書く"),
    ]
    rows = other.ops.query("MATCH (a:Op)-[:NEXT]->(b:Op) RETURN a.id AS a, b.id AS b ORDER BY a")
    assert [(r["a"], r["b"]) for r in rows] == [(1, 2), (2, 3), (4, 5), (5, 6)]
    # 足りない語彙だけを足し、こちらにある語彙はそのまま
    assert {(v.name, v.note) for v in other.ops.vocab()} == {
        ("grep", "こちらの注"),
        ("ファイルを書く", ""),
    }
    assert content(other.read_ops(ReadOpsRequest(op="o4")).text)[0].startswith("o4 #1 － grep")
    # 取り込んだ手順も全文索引に入り、ステップの名前の語で引ける
    found = other.read_ops(ReadOpsRequest(view="steps", q="調べる")).text
    assert content(found)[0].startswith(f"p{procedure.id} [未] 見積 / ")


def test_in_says_when_every_step_passes_here(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase
) -> None:
    kb.ops.add_vocab(VOCAB)
    kb.ops.add_run(RUN, [op(1)])
    share(
        kb, direction="out", id=f"p{make(kb, [step('書く', 1)], state='adopted', decided_at='x')}"
    )
    other.ops.add_run(RUN, [op(1, ok=False, at="2026-11-01T00:00:00Z"), op(2)])

    lines = content("\n".join(share(other, direction="in", path=str(home.shared / "p1.json"))[1]))

    assert lines == [
        "突き合わせ（この保存先の記録で、ステップの元の操作が通るか）:",
        "   どのステップの元の操作も、この保存先の記録では最後に通っている",
    ]


def test_a_procedure_shared_to_its_own_store_does_not_clash(
    kb: KnowledgeBase, home: Home, adopted: int
) -> None:
    share(kb, direction="out", id=f"p{adopted}")

    ok, lines = share(kb, direction="in", path=str(home.shared / "p1.json"))

    assert (ok, lines[0]) == (True, "p2 を未の手順として作った（配られた手順。操作 3 件）")
    assert "   どのステップの元の操作も、この保存先の記録では最後に通っている" in lines


def test_the_same_file_is_taken_in_once(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase, adopted: int
) -> None:
    share(kb, direction="out", id=f"p{adopted}")
    path = str(home.shared / "p1.json")
    share(other, direction="in", path=path)

    ok, lines = share(other, direction="in", path=path)

    assert (ok, lines[0]) == (False, "rejected: already_shared")
    assert len(other.ops.procedures()) == 1


def test_shared_vocab_comes_without_patterns(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase
) -> None:
    kb.ops.add_vocab([Vocab("調べる", "read", "^Bash rg", "")])
    kb.ops.add_run(RUN, [op(1, name="調べる", changes=False)])
    pid = make(kb, [step("調べる", 1)], state="adopted", decided_at="x")
    share(kb, direction="out", id=f"p{pid}")
    path = home.shared / "p1.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert [v["raw"] for v in document["vocab"]] == [""]
    # 外の人が書き換えたファイル。このパターンを当てると、取り込みが固まる
    document["vocab"][0]["raw"] = r"^Bash (\w+ ?)+$"
    path.write_text(json.dumps(document), encoding="utf-8")

    ok, lines = share(other, direction="in", path=str(path))

    assert ok, lines
    assert other.ops.vocab() == [Vocab("調べる", "read", "", "")]
    assert lines[2].startswith("相手の語彙は名前だけを足した")


def test_a_vocab_conflict_writes_nothing(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase, adopted: int
) -> None:
    share(kb, direction="out", id=f"p{adopted}")
    other.ops.add_vocab([Vocab("grep", "action", "", "")])

    ok, lines = share(other, direction="in", path=str(home.shared / "p1.json"))

    assert (ok, lines[0]) == (False, "rejected: vocab_conflict")
    assert other.ops.procedures() == []
    assert [v.name for v in other.ops.vocab()] == ["grep"]


@pytest.mark.parametrize(
    "data", ["これは JSON ではない".encode(), "ふつうの文".encode("shift_jis")]
)
def test_unreadable_files_are_rejected(kb: KnowledgeBase, tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "bad.json"
    path.write_bytes(data)

    assert share(kb, direction="in", path=str(path))[1][0] == "rejected: bad_file"
    assert kb.ops.procedures() == []


def test_folder_reads_up_to_the_limit(tmp_path: Path) -> None:
    folder = SharedFolder(tmp_path / "shared")
    written = folder.write("p1.json", "1234")

    assert written == str(tmp_path / "shared" / "p1.json")
    assert folder.read(written, 4) == b"1234"
    with pytest.raises(SharedFileError, match="3 バイトより大きい"):
        folder.read(written, 3)
    with pytest.raises(SharedFileError, match="というファイルは無い"):
        folder.read(str(tmp_path / "shared"), 10)
    assert folder.write("p1.json", "5") == written
    assert folder.read(written, 10) == b"5"
    assert sorted(p.name for p in (tmp_path / "shared").iterdir()) == ["p1.json"]


def test_folder_that_cannot_be_written_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")

    with pytest.raises(SharedFileError, match="に書けない"):
        SharedFolder(tmp_path / "file").write("p1.json", "x")


def test_a_file_without_permission_cannot_be_read(kb: KnowledgeBase, tmp_path: Path) -> None:
    path = tmp_path / "p1.json"
    path.write_text("{}")
    path.chmod(0)

    ok, lines = share(kb, direction="in", path=str(path))

    assert (ok, lines[0]) == (False, "rejected: read_failed")
    assert str(path) in lines[1]


def test_out_says_when_the_file_cannot_be_written(kb: KnowledgeBase, home: Home) -> None:
    pid = make(kb, [step("a")], state="adopted", decided_at="x")
    home.shared.write_text("フォルダではない")

    ok, lines = share(kb, direction="out", id=f"p{pid}")

    assert (ok, lines[0]) == (False, "rejected: write_failed")
    assert lines[1].startswith(f"write_failed: {home.shared / 'p1.json'} に書けない")


def test_in_without_any_records_says_unknown(
    kb: KnowledgeBase, home: Home, other: KnowledgeBase, adopted: int
) -> None:
    share(kb, direction="out", id=f"p{adopted}")

    lines = content("\n".join(share(other, direction="in", path=str(home.shared / "p1.json"))[1]))

    assert lines[:3] == [
        "突き合わせ（この保存先の記録で、ステップの元の操作が通るか）:",
        "   1. 調べる: grep は分からない（記録が無い）",
        "   2. 書く: ファイルを書く は分からない（記録が無い）",
    ]
