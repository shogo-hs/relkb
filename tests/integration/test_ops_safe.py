"""操作の記録と手順の保存先（ops/）だけが壊れたときの動きと、採否を決めたときの控え（ADR 0017・0018）。"""

import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.inbound.cli import main
from relkb.application.services.replies import Caller
from relkb.domain.entities.operations import NewOp, NewProcedure, NewRun, NewStep

from .conftest import CALLER, SOURCE, FakeClock, fact, original, reason

AT = "2026-11-25T12:00:00Z"
RESTORE = "最後に採否を決めたときの控え ops.adopted を ops という名前でコピーして、起動し直す"
AGAIN = "relkb を起動し直す。それでも開けなければ、次のようにする: "
Call = Callable[..., tuple[int, str]]


@pytest.fixture
def call(capsys: pytest.CaptureFixture[str]) -> Call:
    """コマンドでツールを 1 回呼び、終了コードと、出た文の全部を返す。"""

    def run(tool: str, **arguments: object) -> tuple[int, str]:
        capsys.readouterr()
        code = main(["call", tool, json.dumps(arguments)])
        out = capsys.readouterr()
        return code, out.out + out.err

    return run


def draft(home: Home, clock: FakeClock, *tasks: str) -> None:
    """業務ごとに、採否を決めていない手順を 1 つ作る。"""
    kb = open_knowledge_base(home, clock)
    for task in tasks:
        run = NewRun(task, "pi", "linux", "me", AT, "/a.jsonl", "", True)
        op = NewOp(1, "ls", "", "ls", None, True, "", AT, False, task, "record")
        kb.ops.add_run(run, [op])
        made = NewProcedure(task, AT, (), None, task)
        kb.ops.add_procedure(made, [NewStep("見る", "", f"{task}の前に ls を打つ", "ok", (1,))])
    kb.close()


def garble(ops: Path) -> None:
    for path in ops.rglob("*"):
        if path.is_file():
            path.write_bytes(b"\x00broken" * 64)


def cut(ops: Path) -> None:
    manifest = ops / "manifest.json"
    manifest.write_bytes(manifest.read_bytes()[:20])


def fill_disk(ops: Path) -> None:
    (ops / "wal" / "00000099.log").write_bytes(b"")


def lose_log_folder(ops: Path) -> None:
    shutil.rmtree(ops / "wal")
    (ops / "wal").write_bytes(b"")


def lose_lock(ops: Path) -> None:
    # 読み取り専用では開けて、書き込み用に開くときに断られる形
    (ops / "wal" / ".relate.lock").write_bytes(b"")


@pytest.mark.parametrize("damage", [garble, cut, fill_disk, lose_lock])
def test_claims_work_while_the_procedures_are_broken(
    home: Home, clock: FakeClock, call: Call, damage: Callable[[Path], None]
) -> None:
    draft(home, clock, "見積を書く")
    damage(home.ops)

    remembered = {"kind": "fact", "text": "担当は佐藤さん", "sources": [SOURCE], "recheck_days": 30}
    assert call("remember", **remembered)[0] == 0
    code, text = call("search", query="担当")

    assert code == 0 and "担当は佐藤さん" in text
    code, text = call("read_ops", view="steps")
    assert code == 1 and text.startswith("rejected: ops_unavailable\n")


def test_claims_work_when_the_procedures_folder_cannot_be_read(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    home.ops.chmod(0)
    try:
        found = call("search", query="x")[0]
        code, text = call("read_ops", view="adopted")
    finally:
        home.ops.chmod(0o700)

    assert found == 0
    assert code == 1 and text.startswith("rejected: ops_unavailable\n")
    # 中身は壊れていないので、控えから戻す前に、権限を確かめてもらう
    assert f"読み書きの権限を確かめて、{AGAIN}relkb を止め" in text and RESTORE in text
    assert "見積を書く" in call("read_ops", view="adopted")[1]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("ingest_run", {"task": "a", "env": "b", "env_kind": "c", "who": "d", "source": "e"}),
        ("read_ops", {"view": "adopted"}),
        ("write_procedure", {"task": "a", "run": "r1", "steps": [{"name": "b", "body": "c"}]}),
        ("decide_procedure", {"id": "p1", "state": "dropped"}),
        ("share_procedure", {"direction": "out", "id": "p1"}),
    ],
)
def test_procedure_tools_say_why_and_how_to_restore(
    home: Home, clock: FakeClock, call: Call, tool: str, arguments: dict[str, object]
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    cut(home.ops)

    code, text = call(tool, **arguments)

    assert (code, text.splitlines()[0]) == (1, "rejected: ops_unavailable")
    assert "ops/）を開けない（storage error: " in text
    assert RESTORE in text and "利用者に伝える" in text
    # エージェントに、置き場の場所は教えない（ADR 0027）
    assert str(home.root) not in text


def test_the_backup_brings_back_every_adopted_procedure(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く", "請求を出す", "使わない業務")
    assert call("decide_procedure", id="p1", state="adopted")[0] == 0
    assert call("decide_procedure", id="p3", state="dropped")[0] == 0
    assert call("decide_procedure", id="p2", state="adopted", recheck_days=7)[0] == 0
    before = [call("read_ops", view=view) for view in ("adopted", "steps")]
    garble(home.ops)
    assert RESTORE in call("read_ops", view="adopted")[1]

    # 返事の直し方のとおりにする
    home.ops.rename(home.root / "ops.broken")
    shutil.copytree(home.root / "ops.adopted", home.ops)

    after = [call("read_ops", view=view) for view in ("adopted", "steps")]
    assert "見積を書く" in after[0][1] and "請求を出す" in after[0][1]
    # 中身を囲むタグの ID だけは、呼ぶたびに変わる
    assert [_untagged(text) for _, text in after] == [_untagged(text) for _, text in before]


def _untagged(text: str) -> list[str]:
    return [line for line in text.splitlines() if "kb_content id=" not in line]


def full_disk(_: Path, target: Path) -> None:
    """写しかけで、空きが無くなる。"""
    target.mkdir()
    (target / "manifest.json").write_bytes(b"{")
    raise OSError(28, "No space left on device", str(target))


def test_a_backup_cut_short_leaves_the_previous_one(
    home: Home, clock: FakeClock, call: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft(home, clock, "見積を書く", "請求を出す")
    call("decide_procedure", id="p1", state="adopted")
    backup = home.root / "ops.adopted"
    assert backup.is_dir()
    before = {p.name: p.read_bytes() for p in backup.rglob("*") if p.is_file()}

    with monkeypatch.context() as patched:
        patched.setattr("relkb.adapters.home.shutil.copytree", full_disk)
        code, text = call("decide_procedure", id="p2", state="adopted")

    # 採否は決まっていて、控えを取れなかったことだけを知らせる
    assert code == 0 and "p2 を「採用」にした" in text
    assert "⚠ 手順の控えを取れなかった（[Errno 28] No space left on device" in text
    assert str(home.root) not in text
    assert {p.name: p.read_bytes() for p in backup.rglob("*") if p.is_file()} == before
    assert "請求を出す" in call("read_ops", view="adopted")[1]
    # 写しかけは、空きを埋めたままにしない
    assert sorted(p.name for p in home.root.glob("ops*")) == ["ops", "ops.adopted"]
    # 次に決めたときに取り直す
    assert "⚠" not in call("decide_procedure", id="p2", state="adopted")[1]
    assert sorted(p.name for p in home.root.glob("ops*")) == ["ops", "ops.adopted"]
    shutil.move(home.ops, home.root / "moved")
    shutil.copytree(backup, home.ops)
    assert "請求を出す" in call("read_ops", view="adopted")[1]


def test_a_missed_backup_is_taken_at_the_next_start(
    home: Home, clock: FakeClock, call: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft(home, clock, "見積を書く", "請求を出す")
    call("decide_procedure", id="p1", state="adopted")
    backup = home.root / "ops.adopted"
    with monkeypatch.context() as patched:
        patched.setattr("relkb.adapters.home.shutil.copytree", full_disk)
        call("decide_procedure", id="p2", state="adopted")
    # 1 つ目を決めたのは 1 分前だったことにする
    os.utime(backup, (backup.stat().st_atime, backup.stat().st_mtime - 60))

    call("search", query="x")

    garble(home.ops)
    home.ops.rename(home.root / "moved")
    shutil.copytree(backup, home.ops)
    assert "請求を出す" in call("read_ops", view="adopted")[1]


def test_older_procedures_do_not_replace_the_backup_at_the_start(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く", "請求を出す")
    call("decide_procedure", id="p1", state="adopted")
    shutil.copytree(home.ops, home.root / "older")
    call("decide_procedure", id="p2", state="adopted")
    # 前に取ったコピーに戻した形。控えのほうが新しい
    home.ops.rename(home.root / "moved")
    (home.root / "older").rename(home.ops)

    assert "請求を出す" not in call("read_ops", view="adopted")[1]

    home.ops.rename(home.root / "moved.older")
    shutil.copytree(home.root / "ops.adopted", home.ops)
    assert "請求を出す" in call("read_ops", view="adopted")[1]


def test_an_io_error_leads_to_the_backup_when_checking_does_not_help(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    lose_log_folder(home.ops)

    text = call("read_ops", view="adopted")[1]

    assert "io error" in text
    assert f"{AGAIN}relkb を止め" in text and RESTORE in text
    home.ops.rename(home.root / "moved")
    shutil.copytree(home.root / "ops.adopted", home.ops)
    assert "見積を書く" in call("read_ops", view="adopted")[1]


def test_moving_the_procedures_and_the_backup_away_starts_empty(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    backup = home.root / "ops.adopted"
    # 新しい控えに名前を付けたあと、前の控えを消す前に落ちた形
    shutil.copytree(backup, home.root / "ops.adopted.old")
    garble(home.ops)
    assert "ops.adopted も別の場所へ移すと空から始まる" in call("read_ops", view="adopted")[1]
    assert sorted(p.name for p in home.root.glob("ops*")) == ["ops", "ops.adopted"]

    home.ops.rename(home.root / "moved")
    backup.rename(home.root / "moved.adopted")

    code, text = call("read_ops", view="adopted")
    assert code == 0 and "見積を書く" not in text


def test_a_backup_stopped_between_the_two_renames_is_put_back(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    backup = home.root / "ops.adopted"
    assert backup.is_dir()
    # 前の控えをよけたあと、新しい控えに名前を付ける前に落ちた形
    backup.rename(home.root / "ops.adopted.old")
    shutil.copytree(home.ops, home.root / "ops.adopted.tmp")
    garble(home.ops)

    assert RESTORE in call("read_ops", view="adopted")[1]

    shutil.move(home.ops, home.root / "moved")
    shutil.copytree(backup, home.ops)
    assert "見積を書く" in call("read_ops", view="adopted")[1]


def test_losing_the_procedures_does_not_start_empty_over_the_backup(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    home.ops.rename(home.root / "moved")

    code, text = call("read_ops", view="adopted")

    assert code == 1 and "ops/ が無いか空なのに、控えの ops.adopted がある" in text
    assert RESTORE in text
    assert not home.ops.exists()
    # 手順が要らなければ、控えもどけると空から始まる
    (home.root / "ops.adopted").rename(home.root / "moved.adopted")
    assert call("read_ops", view="adopted")[0] == 0


def test_procedures_adopted_before_the_update_are_backed_up_at_the_start(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("search", query="x")
    # まだ何も決めていなければ、控えは要らない
    assert not (home.root / "ops.adopted").exists()
    call("decide_procedure", id="p1", state="adopted")
    shutil.rmtree(home.root / "ops.adopted", ignore_errors=True)

    call("search", query="x")

    assert (home.root / "ops.adopted" / "manifest.json").is_file()


def closed_bundle(kb: KnowledgeBase) -> None:
    original(kb, "https://example.com/a", "料金は月 100 円です。")
    source = {"locator": "https://example.com/a", "quote": "料金は月 100 円です。"}
    assert kb.remember(CALLER, fact("料金は月 100 円", sources=[source])).ok
    assert kb.retire(CALLER, "c1", "誤登録", was_wrong=True).ok


def test_nothing_is_deleted_while_the_procedures_are_broken(
    home: Home, clock: FakeClock, call: Call
) -> None:
    kb = open_knowledge_base(home, clock)
    closed_bundle(kb)
    assert kb.propose_disposal(CALLER, ["c1"], ["d1"], "誤登録").ok
    kb.close()
    cut(home.ops)

    code, text = call("propose_disposal", claims=["c1"], docs=["d1"], reason="誤登録")

    assert code == 1 and text.startswith("rejected: ops_unavailable\n")
    # 壊れる前に出した提案も、承認しても消さない
    kb = open_knowledge_base(home, clock)
    view = kb.proposals.one(1)
    assert view is not None
    reply = kb.execute(Caller("admin"), 1, view.digest, "passkey:abc")
    assert reason(reply) == "rejected: ops_unavailable"
    assert len(kb.store.snapshot(with_calls=False).claims) == 1
    assert (home.docs / "d1.md").is_file()
    kb.close()


def test_an_empty_log_is_moved_away_instead_of_restoring(
    home: Home, clock: FakeClock, call: Call
) -> None:
    draft(home, clock, "見積を書く")
    call("decide_procedure", id="p1", state="adopted")
    fill_disk(home.ops)

    text = call("read_ops", view="adopted")[1]

    # 中身は失われていないので、控えからの戻しは勧めない
    assert "空きを作り、ops/wal/00000099.log を別の場所へ移して起動し直す" in text
    assert "ops.adopted" not in text
    (home.ops / "wal" / "00000099.log").rename(home.root / "moved.log")
    assert "見積を書く" in call("read_ops", view="adopted")[1]


@pytest.mark.usefixtures("english")
def test_the_advice_is_in_english_too(
    home: Home, clock: FakeClock, call: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELKB_LANG", "en")
    draft(home, clock, "write a quote")
    call("decide_procedure", id="p1", state="adopted")
    cut(home.ops)

    assert call("search", query="x")[0] == 0
    code, text = call("read_ops", view="adopted")

    assert code == 1
    assert "copy ops.adopted (the backup from the last time" in text
    assert "Tell the user how to fix it" in text

    # 読み書きの失敗なら、先に空きと権限を確かめてもらう
    lose_log_folder(home.ops)
    text = call("read_ops", view="adopted")[1]
    assert "then restart relkb. If it still cannot be opened, do this: Stop relkb" in text
