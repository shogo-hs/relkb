import json
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import relate

from relkb.adapters.home import (
    BackupError,
    Home,
    KnowledgeBase,
    StoreBehindError,
    _digest,
    _exported_counts,
    open_knowledge_base,
)
from relkb.adapters.inbound.cli import main
from relkb.adapters.outbound.kb_folder import KbFolder, write_snapshot
from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.adapters.outbound.relate_store import VERSION, RelateStore
from relkb.application.use_cases.read_ops import ReadOpsRequest
from relkb.domain.entities.operations import NewOp, NewRun
from relkb.domain.entities.records import Snapshot
from relkb.ports.outbound.store import StoreLockedError

from .conftest import CALLER, FakeClock, fact, git, original

FILES = ("claims.jsonl", "entities.jsonl", "sources.jsonl", "tombstones.jsonl")


def fill(kb: KnowledgeBase) -> None:
    """5 つのツールと、置き換え・対象・根拠・拒否を 1 回ずつ含む中身を作る。"""
    relate = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}
    kb.remember(CALLER, fact("relate の最新の安定版は 1.0.1", about=[relate]))
    kb.remember(
        CALLER,
        fact(
            "relate の最新の安定版は 1.2.0",
            about=["relate"],
            replaces="c1",
            replace_reason="1.2.0 が出た",
            valid_from="2026-11-25",
        ),
    )
    kb.remember(
        CALLER,
        fact(
            "保存先はフォルダの形にする",
            kind="decision",
            recheck_days=None,
            about=["relate"],
            sources=[{"locator": "person:山田", "quote": "フォルダの形で"}],
            based_on=[{"claim": "c2", "effect": "読み取り専用で開けると分かった"}],
        ),
    )
    kb.remember(CALLER, fact("出所の無い主張", sources=[]))
    kb.search(CALLER, "relate の版")
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.retire(CALLER, "c4", "異動した")
    kb.recheck(CALLER, "c2", {"locator": "https://example.com/releases", "quote": "v1.2.0"})
    kb.history(CALLER, "c3")


def read_all(folder: Path, names: tuple[str, ...] = FILES) -> dict[str, bytes]:
    return {name: (folder / name).read_bytes() for name in names}


def test_claim_is_one_readable_line(kb: KnowledgeBase, home: Home) -> None:
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))

    line = (home.kb / "claims.jsonl").read_text(encoding="utf-8")
    assert line == (
        '{"id":1,"kind":"fact","text":"東京都の顧客データを移行する","scope":"common",'
        '"valid_from":"2026-11-25","valid_to":null,"recorded_at":"2026-11-25T12:00:00Z",'
        '"closed_at":null,"close_reason":null,"recheck_days":30,"about":[],'
        '"cites":[{"source":1,"quote":"原文のままの引用","at":"2026-11-25"}],'
        '"based_on":[],"supersedes":null}\n'
    )
    assert "text_index" not in line


def test_kb_files_match_a_fresh_export_after_every_tool_call(
    kb: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    fill(kb)

    write_snapshot(tmp_path / "fresh", kb.store.snapshot(with_calls=False), with_calls=False)

    assert read_all(home.kb) == read_all(tmp_path / "fresh")
    assert not (home.kb / "calls.jsonl").exists()


def test_kb_files_follow_changed_removed_and_undone_claims(
    kb: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    fill(kb)
    before = kb.store.snapshot(with_calls=False).claims
    # 途中で失敗して取り消した書き込みは、次の書き出しに残らない
    with pytest.raises(relate.Error), kb.store._transaction():
        kb.store._close(3, at="2026-11-26T00:00:00Z", reason="取り消す", valid_to="2026-11-26")
        kb.store._rows("この文は断られる")
    # 番号の途中の主張が消えて、後ろの行がずれる
    kb.store.purge([4], [], at="2026-11-26T00:00:00Z", proposal=None, reason="誤登録")
    # 手で直した書き出しは、変わっていない行も含めて元に戻す
    (home.kb / "claims.jsonl").write_text("手で直した\n", encoding="utf-8")
    assert kb.remember(CALLER, fact("会場は横浜の本社", based_on=[])).ok

    kb.close()
    fresh = RelateStore(home.store, read_only=True)
    write_snapshot(tmp_path / "fresh", fresh.snapshot(with_calls=False), with_calls=False)
    ids = [claim.id for claim in fresh.snapshot(with_calls=False).claims]
    fresh.close()

    assert [claim.id for claim in before] == [1, 2, 3, 4]
    assert ids == [1, 2, 3, 5]
    assert read_all(home.kb) == read_all(tmp_path / "fresh")


def test_snapshot_reads_again_only_what_was_written(kb: KnowledgeBase) -> None:
    fill(kb)
    first = kb.store.snapshot(with_calls=False).claims
    assert kb.recheck(CALLER, "c3", {"locator": "person:山田", "quote": "今もフォルダ"}).ok

    second = kb.store.snapshot(with_calls=False).claims

    # 確かめ直した c3 だけが読み直され、ほかは前に読んだものを使う
    assert [new is old for new, old in zip(second, first, strict=True)] == [True, True, False, True]
    assert [len(claim.cites) for claim in second] == [1, 1, 2, 1]


def test_export_import_export_gives_the_same_bytes(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    fill(kb)
    kb.close()
    with_calls = (*FILES, "calls.jsonl")

    capsys.readouterr()
    assert main(["export", str(tmp_path / "out"), "--calls"]) == 0
    # 成功の知らせも標準エラーに出し、標準出力には何も出さない
    assert capsys.readouterr() == ("", f"{tmp_path / 'out'} に書き出した\n")
    exported = read_all(tmp_path / "out", with_calls)
    home.store.rename(home.root / "store.old")
    assert main(["import", str(tmp_path / "out")]) == 0
    assert main(["export", str(tmp_path / "again"), "--calls"]) == 0

    assert read_all(tmp_path / "again", with_calls) == exported
    assert len(exported["calls.jsonl"].splitlines()) == 9
    assert "を作った" in capsys.readouterr().err


def test_export_without_calls_refuses_a_folder_holding_calls(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    fill(kb)
    kb.close()
    out = tmp_path / "out"
    assert main(["export", str(out), "--calls"]) == 0
    written = read_all(out, (*FILES, "calls.jsonl"))
    capsys.readouterr()

    # 残った calls.jsonl は、新しい主張と合わず（消した主張を指しうる）、取り込めない組になる
    assert main(["export", str(out)]) == 1

    assert "空のフォルダを指定する" in capsys.readouterr().err
    assert read_all(out, (*FILES, "calls.jsonl")) == written
    assert main(["export", str(out), "--calls"]) == 0


def test_imported_store_is_searchable_by_text_and_entity_name(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    fill(kb)
    kb.close()
    home.store.rename(home.root / "store.old")

    # フォルダを省くと RELKB_HOME/kb から作り直す
    assert main(["import"]) == 0

    kb = open_knowledge_base(home, clock)
    try:
        assert "c2 [事実] relate の最新の安定版は 1.2.0" in kb.search(CALLER, "安定版").text
        assert "c3 [決定] 保存先はフォルダの形にする" in kb.search(CALLER, "relate").text
        assert kb.remember(CALLER, fact("取り込んだあとに覚えた主張")).text == "c5 を覚えた"
    finally:
        kb.close()


def test_each_change_adds_one_commit_and_search_adds_none(kb: KnowledgeBase, home: Home) -> None:
    assert git(home.kb, "status", "--porcelain", "--", *FILES) == ""
    before = int(git(home.kb, "rev-list", "--count", "HEAD"))

    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.search(CALLER, "東京")
    kb.remember(CALLER, fact("出所の無い主張", sources=[]))

    assert int(git(home.kb, "rev-list", "--count", "HEAD")) == before + 1
    assert git(home.kb, "log", "-1", "--format=%s %an") == "remember c1 relkb"
    # README は置くが、コミットに入れるのは relkb が書く 4 つのファイルだけ
    assert sorted(git(home.kb, "ls-files").splitlines()) == sorted(FILES)
    assert (home.kb / "README.md").is_file()


def test_remember_succeeds_even_when_git_is_unavailable(
    kb: KnowledgeBase, home: Home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    reply = kb.remember(CALLER, fact("git が無くても覚える主張"))

    assert reply.ok
    assert reply.text.splitlines() == [
        "c1 を覚えた",
        reply.text.splitlines()[1],
    ]
    assert reply.text.splitlines()[1].startswith("データ用の git へのコミットに失敗した")
    assert (
        b"git \xe3\x81\x8c\xe7\x84\xa1\xe3\x81\x8f\xe3\x81\xa6\xe3\x82\x82"
        in (home.kb / "claims.jsonl").read_bytes()
    )


def test_remember_succeeds_even_when_the_export_cannot_be_written(
    kb: KnowledgeBase, home: Home
) -> None:
    (home.kb / "claims.jsonl.tmp").mkdir()

    reply = kb.remember(CALLER, fact("書き出せなくても覚える主張"))

    assert reply.ok
    assert reply.text.splitlines()[1].startswith("書き出しに失敗した")
    assert len(kb.store.snapshot(with_calls=False).claims) == 1


def test_opening_heals_an_export_that_fell_behind(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    blocker = home.kb / "claims.jsonl.tmp"
    blocker.mkdir()
    # 書き出しに失敗したまま終わった状態を作る（主張は保存先にだけ入っている）
    assert "書き出しに失敗した" in kb.remember(CALLER, fact("東京都の顧客データを移行する")).text
    kb.close()
    blocker.rmdir()
    capsys.readouterr()

    # 保存先のほうが多い（書き出しが遅れている）ときは、止めずに開いて書き出しを直す
    open_knowledge_base(home, clock).close()

    assert "東京都" in (home.kb / "claims.jsonl").read_text(encoding="utf-8")
    assert git(home.kb, "log", "-1", "--format=%s") == "startup"
    assert (
        capsys.readouterr().err
        == "書き出しが保存先より遅れていたので、書き出し直してコミットした（startup）\n"
    )
    assert git(home.kb, "status", "--porcelain", "--", *FILES) == ""


def test_missing_store_with_exported_claims_is_not_opened(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    home.store.rename(home.root / "store.lost")

    with pytest.raises(StoreBehindError, match="relkb import"):
        open_knowledge_base(home, clock)

    assert not home.store.exists()
    assert "東京都" in (home.kb / "claims.jsonl").read_text(encoding="utf-8")


def test_export_refuses_the_kb_folder_however_it_is_spelled(
    kb: KnowledgeBase, home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    link = tmp_path / "link"
    link.symlink_to(home.kb)

    assert main(["export", str(home.kb)]) == 1
    assert main(["export", str(home.root / "store" / ".." / "kb")]) == 1
    assert main(["export", str(link)]) == 1
    assert "別のフォルダを指定する" in capsys.readouterr().err


def test_export_without_a_store_and_import_over_a_store_are_refused(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["export", str(tmp_path / "out")]) == 1
    # 断った文は標準エラーに出す（`relkb read > kb.md` のように使ったとき、成果物に混ざらないように）
    printed = capsys.readouterr()
    assert (printed.out, f"保存先（{home.store}）が無い" in printed.err) == ("", True)
    open_knowledge_base(home, clock).close()
    capsys.readouterr()

    assert main(["import", str(home.kb)]) == 1
    printed = capsys.readouterr()
    assert (printed.out, "既にある" in printed.err) == ("", True)


def exported(tmp_path: Path, home: Home, clock: FakeClock) -> tuple[Path, list[dict[str, object]]]:
    """取り込みの検査を試すために、書き出したフォルダと、主張の行を返す。保存先は退避する。"""
    kb = open_knowledge_base(home, clock)
    fill(kb)
    folder = tmp_path / "out"
    write_snapshot(folder, kb.store.snapshot(with_calls=False), with_calls=False)
    kb.close()
    home.store.rename(home.root / "store.old")
    lines = (folder / "claims.jsonl").read_text(encoding="utf-8").splitlines()
    return folder, [json.loads(line) for line in lines]


def rewrite(folder: Path, rows: list[dict[str, object]]) -> None:
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    (folder / "claims.jsonl").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({0: {"supersedes": 2}}, "置き換えが輪になっている"),
        ({2: {"id": 2}}, "主張の番号が重なっている: 2"),
        ({2: {"about": [9]}}, "c3: 参照の先が無い（e9）"),
        ({2: {"cites": []}}, "c3: no_source"),
        ({0: {"closed_at": None}}, "c1: 閉じた主張には"),
        ({1: {"valid_from": "2026/11/25"}}, "c2: bad_date"),
        ({1: {"id": "2"}}, "2 行目に、型の違う欄がある"),
        ({1: {"extra": 1}}, "2 行目が読めない"),
    ],
)
def test_import_checks_the_rules_and_leaves_no_store(
    change: dict[int, dict[str, object]],
    message: str,
    home: Home,
    clock: FakeClock,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, rows = exported(tmp_path, home, clock)
    for index, values in change.items():
        rows[index].update(values)
    rewrite(folder, rows)
    capsys.readouterr()

    assert main(["import", str(folder)]) == 1

    printed = capsys.readouterr()
    # 取り込みをやめたことから、標準エラーにだけ出す
    assert (printed.out, printed.err.startswith("取り込みをやめた")) == ("", True)
    assert message in printed.err
    assert not home.store.exists()


@pytest.mark.parametrize("locator", ["https://example.com/doc", "www.example.com/x"])
def test_claims_citing_urls_without_an_original_keep_working_after_import(
    home: Home, clock: FakeClock, tmp_path: Path, locator: str
) -> None:
    # 前からある出所（原文の無い URL・スキームの無い URL）は、取り込みでも、そのあとのツールでも断らない
    folder, _ = exported(tmp_path, home, clock)
    sources = folder / "sources.jsonl"
    text = sources.read_text(encoding="utf-8")
    assert "docs/handbook.md" in text
    sources.write_text(text.replace("docs/handbook.md", locator), "utf-8")
    before = read_all(folder, FILES)

    assert main(["import", str(folder)]) == 0
    kb = open_knowledge_base(home, clock)
    try:
        assert kb.store.locators([1]) == {1: locator}
        assert "c2 [事実] relate の最新の安定版は 1.2.0" in kb.search(CALLER, locator).text
        assert f"出所: {locator} 「原文のままの引用」" in kb.history(CALLER, "c2").text
        assert (
            f"{locator} の引用「原文のままの引用」: サーバーに本文が無い"
            in kb.read_doc(CALLER, claim="c2").text
        )
        # 新しい出所を足す recheck は、既にある引用を確かめ直さない
        assert kb.recheck(CALLER, "c2", {"locator": "person:山田", "quote": "1.2.0 だ"}).ok
        assert kb.retire(CALLER, "c2", "使わなくなった").ok
    finally:
        kb.close()
    assert main(["read"]) == 0
    home.store.rename(home.root / "store.new")
    assert main(["import", str(folder)]) == 0
    assert main(["export", str(tmp_path / "again")]) == 0
    assert read_all(tmp_path / "again", FILES) == before


def test_import_refuses_text_with_a_value_over_the_length_limit(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder, rows = exported(tmp_path, home, clock)
    rows[2]["cites"][0]["quote"] = "あ" * 2001  # type: ignore[index]
    rewrite(folder, rows)

    assert main(["import", str(folder)]) == 1

    assert "c3: too_long: 引用（quote）は 2,000 字までにする" in capsys.readouterr().err
    assert not home.store.exists()


def test_import_keeps_the_order_of_the_entities(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("料金は月 100 円", about=[{"name": "料金", "definition": "払う額"}]))
    kb.remember(
        CALLER, fact("担当は佐藤さん", about=[{"name": "担当", "definition": "受け持つ人"}])
    )
    # 対象の id の大きい順に渡す。取り込んだあとも、渡した順のまま
    kb.remember(CALLER, fact("料金の担当は佐藤さん", about=["担当", "料金"], scope="別"))
    folder = tmp_path / "out"
    write_snapshot(folder, kb.store.snapshot(with_calls=False), with_calls=False)
    kb.close()
    home.store.rename(home.root / "store.old")

    assert main(["import", str(folder)]) == 0

    store = RelateStore(home.store)
    about = store.claims([3])[0].about
    store.close()
    assert about == (2, 1)


def test_import_cuts_long_values_in_the_call_records(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.search(CALLER, "移行")
    folder = tmp_path / "out"
    write_snapshot(folder, kb.store.snapshot(with_calls=True), with_calls=True)
    kb.close()
    home.store.rename(home.root / "store.old")
    (row,) = [json.loads(line) for line in (folder / "calls.jsonl").read_text("utf-8").splitlines()]
    row.update(client="名" * 121, query="あ" * 2001)
    (folder / "calls.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", "utf-8")

    assert main(["import", str(folder)]) == 0

    store = RelateStore(home.store)
    (call,) = store.snapshot(with_calls=True).calls
    store.close()
    assert (call.client, call.query) == ("名" * 120, "あ" * 2000)


def test_import_refuses_a_folder_without_claims_and_a_broken_line(
    home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "broken").mkdir()
    assert main(["import", str(tmp_path / "broken")]) == 1
    (tmp_path / "broken" / "claims.jsonl").write_text("{これは JSON ではない\n", encoding="utf-8")
    assert main(["import", str(tmp_path / "broken")]) == 1

    out = capsys.readouterr().err
    assert "claims.jsonl が無い" in out
    assert "1 行目が読めない" in out
    assert not home.store.exists()


def test_line_separator_characters_in_text_survive_the_round_trip(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("行の区切りに見える文字\u2028を含む\u0085主張\u2029です"))
    kb.close()
    home.store.rename(home.root / "store.old")

    assert main(["import"]) == 0
    assert main(["export", str(tmp_path / "again")]) == 0

    assert read_all(tmp_path / "again") == read_all(home.kb)


def test_boolean_in_an_integer_field_is_refused(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder, rows = exported(tmp_path, home, clock)
    rows[1]["recheck_days"] = True
    rewrite(folder, rows)

    assert main(["import", str(folder)]) == 1

    assert "2 行目に、型の違う欄がある" in capsys.readouterr().err
    assert not home.store.exists()


def test_import_that_fails_while_loading_leaves_no_store(
    home: Home, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _rows = exported(tmp_path, home, clock)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("入れている途中で落ちた")

    with monkeypatch.context() as patched:
        patched.setattr(RelateStore, "load", fail)
        with pytest.raises(RuntimeError):
            main(["import", str(folder)])

    assert not home.store.exists()
    assert main(["import", str(folder)]) == 0


def run_import(home: Home, folder: Path, before: str = "") -> subprocess.CompletedProcess[str]:
    """別のプロセスで `relkb import` を流す。before は、その前に同じプロセスで流す Python の文。"""
    code = f"import sys\n{before}\nfrom relkb.adapters.inbound.cli import main\nsys.exit(main())"
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, "import", str(folder)],
        env={**os.environ, "RELKB_HOME": str(home.root)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_takes_more_than_relate_commits_at_once(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    folder, rows = exported(tmp_path, home, clock)
    # relate が 1 回の確定で受け付けるのは 256 MB まで。4 バイトの字の引用で、それを超える量を作る
    many = 1800
    open_row = {**rows[0], "closed_at": None, "close_reason": None, "valid_to": None}
    with (folder / "claims.jsonl").open("a", encoding="utf-8") as file:
        for number in range(5, 5 + many):
            cites = [
                {"source": 1, "quote": f"{number}-{i}" + "𠮷" * 1950, "at": "2026-11-25"}
                for i in range(20)
            ]
            row = {**open_row, "id": number, "text": f"倉庫 {number} の棚", "cites": cites}
            file.write(json.dumps(row, ensure_ascii=False) + "\n")

    result = run_import(home, folder)
    # 約 270 MB あるので、pytest が残すフォルダに置いていかない
    (folder / "claims.jsonl").unlink()

    assert (result.returncode, result.stderr) == (0, f"{folder} から {home.store} を作った\n")
    store = RelateStore(home.store, read_only=True)
    counts, last = store.counts(), store.claims([4 + many])[0]
    store.close()
    assert counts == (4 + many, 2, 4 + 20 * many, 0)
    assert (last.text, len(last.cites)) == (f"倉庫 {4 + many} の棚", 20)


def test_import_killed_halfway_starts_over(home: Home, clock: FakeClock, tmp_path: Path) -> None:
    folder, _rows = exported(tmp_path, home, clock)
    # 主張を入れ終わり、引用を入れる前に、強制終了する
    killed = run_import(
        home,
        folder,
        "import os\n"
        "from relkb.adapters.outbound.relate_store import RelateStore\n"
        "create = RelateStore._create\n"
        "def stop(self, what, rows):\n"
        "    if what == 'CITES':\n"
        "        os.kill(os.getpid(), 9)\n"
        "    create(self, what, rows)\n"
        "RelateStore._create = stop",
    )
    assert killed.returncode == -9
    assert not home.store.exists()

    again = run_import(home, folder)

    assert (again.returncode, again.stderr) == (0, f"{folder} から {home.store} を作った\n")
    assert sorted(path.name for path in home.root.glob("store*")) == ["store", "store.old"]
    store = RelateStore(home.store, read_only=True)
    write_snapshot(tmp_path / "again", store.snapshot(with_calls=False), with_calls=False)
    store.close()
    assert read_all(tmp_path / "again") == read_all(folder)


def test_import_builds_behind_a_link_to_another_folder(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    folder, _rows = exported(tmp_path, home, clock)
    (tmp_path / "disk" / "store").mkdir(parents=True)
    home.store.symlink_to(tmp_path / "disk" / "store")

    assert main(["import", str(folder)]) == 0

    assert home.store.is_symlink()
    assert [path.name for path in (tmp_path / "disk").iterdir()] == ["store"]
    store = RelateStore(home.store, read_only=True)
    assert len(store.snapshot(with_calls=False).claims) == 4
    store.close()


def test_git_ignores_the_git_environment_of_the_caller(
    home: Home, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "--quiet")
    # git のフックの中から動かされたときのように、別のリポジトリを指す変数がある
    with monkeypatch.context() as inside_a_hook:
        inside_a_hook.setenv("GIT_DIR", str(other / ".git"))
        inside_a_hook.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
        inside_a_hook.setenv("GIT_AUTHOR_NAME", "someone")
        kb = open_knowledge_base(home, clock)
        reply = kb.remember(CALLER, fact("東京都の顧客データを移行する"))
        kb.close()

    assert reply.text == "c1 を覚えた"
    assert git(home.kb, "log", "-1", "--format=%s %an") == "remember c1 relkb"
    assert git(other, "status", "--porcelain") == ""
    assert git(other, "rev-list", "--all", "--count") == "0"


def test_empty_store_folder_counts_as_no_store(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    home.store.rename(home.root / "store.lost")
    home.store.mkdir()

    with pytest.raises(StoreBehindError):
        open_knowledge_base(home, clock)

    assert "東京都" in (home.kb / "claims.jsonl").read_text(encoding="utf-8")
    assert main(["import"]) == 0


def test_home_from_env_is_absolute_wherever_the_command_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RELKB_HOME", "data")
    assert Home.from_env().root == (tmp_path / "data").resolve()

    monkeypatch.setenv("RELKB_HOME", "~/data")
    assert Home.from_env().root == (Path.home() / "data").resolve()

    monkeypatch.delenv("RELKB_HOME")
    assert Home.from_env().root == (Path.home() / ".local/share/relkb").resolve()
    # 空白だけの値も、どの環境変数とも同じく、設定していないとみなす
    monkeypatch.setenv("RELKB_HOME", " ")
    assert Home.from_env().root == (Path.home() / ".local/share/relkb").resolve()


def test_remember_succeeds_even_when_git_times_out(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_slow(*_args: object, **_kwargs: object) -> str:
        # 時間切れのときの stderr は、text=True でも bytes で入る
        raise subprocess.TimeoutExpired(["git"], 10, stderr=b"still packing\n")

    monkeypatch.setattr(KbFolder, "_git", too_slow)

    reply = kb.remember(CALLER, fact("git が遅くても覚える主張"))

    assert reply.text.splitlines() == [
        "c1 を覚えた",
        "データ用の git へのコミットに失敗した（書き出しは済んでいる）: still packing",
    ]


def test_store_without_claims_does_not_overwrite_exported_claims(
    home: Home, clock: FakeClock
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    home.store.rename(home.root / "store.lost")
    RelateStore(home.store).close()

    with pytest.raises(StoreBehindError):
        open_knowledge_base(home, clock)

    assert "東京都" in (home.kb / "claims.jsonl").read_text(encoding="utf-8")
    # 断ったあと、保存先を開いたままにしていない
    RelateStore(home.store).close()


def files(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def commits(home: Home) -> str:
    return git(home.kb, "rev-list", "--count", "HEAD")


def saved(home: Home) -> Path:
    """保存先を今の中身のままコピーして、そのパスを返す（あとで「古い控え」として戻す）。"""
    copy = home.root / f"store.saved{len(list(home.root.glob('store.saved*')))}"
    shutil.copytree(home.store, copy)
    return copy


def restore(home: Home, copy: Path) -> None:
    """保存先を、前に取ったコピーに入れ替える（古い控えから戻したように）。"""
    shutil.rmtree(home.store)
    shutil.copytree(copy, home.store)


def behind_message(home: Home, counts: str) -> str:
    return (
        f"保存先（{home.store}）が書き出し（{home.kb / 'claims.jsonl'}）より古い"
        f"（保存先と書き出しの順に、{counts}。主張・閉じた主張・出所の引用は、消した主張の痕跡の分を"
        "足した数）。保存先があれば別の場所へ退避し、"
        "`relkb import` で作り直す（件数の少ないフォルダを `relkb import` に渡したせいなら、"
        f"{home.kb} を別の場所へ退避してから起動し直す）"
    )


def test_a_store_older_than_the_export_is_not_opened(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.close()
    copy = saved(home)
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("保存先はフォルダの形にする"))
    kb.close()
    restore(home, copy)
    exported, before = read_all(home.kb), commits(home)

    with pytest.raises(StoreBehindError) as raised:
        open_knowledge_base(home, clock)

    assert str(raised.value) == behind_message(
        home, "主張 2 と 3・閉じた主張 0 と 0・出所の引用 2 と 3・痕跡 0 と 0"
    )
    assert read_all(home.kb) == exported
    assert commits(home) == before
    # 断ったあと、保存先を開いたままにしていない
    RelateStore(home.store).close()


@pytest.mark.parametrize(
    ("step", "counts"),
    [
        ("retire", "主張 2 と 2・閉じた主張 0 と 1・出所の引用 2 と 2・痕跡 0 と 0"),
        ("recheck", "主張 2 と 2・閉じた主張 0 と 0・出所の引用 2 と 3・痕跡 0 と 0"),
    ],
)
def test_a_store_from_before_a_retire_or_a_recheck_is_not_opened(
    step: str, counts: str, home: Home, clock: FakeClock
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.close()
    copy = saved(home)
    kb = open_knowledge_base(home, clock)
    if step == "retire":
        assert kb.retire(CALLER, "c1", "異動した").ok
    else:
        assert kb.recheck(CALLER, "c1", {"locator": "docs/new.md", "quote": "今も"}).ok
    kb.close()
    # 主張の数は同じだが、閉じた・確かめ直した、を知らない保存先に戻す
    restore(home, copy)
    exported = read_all(home.kb)

    with pytest.raises(StoreBehindError) as raised:
        open_knowledge_base(home, clock)

    assert str(raised.value) == behind_message(home, counts)
    assert read_all(home.kb) == exported


def test_a_store_with_the_same_claims_as_the_export_opens(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.retire(CALLER, "c1", "異動した")
    kb.close()
    before = commits(home)
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    assert capsys.readouterr().err == "書き出しは保存先と同じ\n"
    assert commits(home) == before


def test_blank_lines_and_line_separators_in_the_export_do_not_stop_the_start(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    # U+2028 と U+2029 は、str の splitlines では行の区切りになる
    kb.remember(CALLER, fact("区切り の入った 主張"))
    kb.close()
    claims = home.kb / "claims.jsonl"
    claims.write_bytes(claims.read_bytes() + b"\n")
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    assert " " in claims.read_text(encoding="utf-8")
    assert capsys.readouterr().err == "書き出しは保存先と同じ\n"


def test_an_unreadable_export_line_stops_the_start(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    claims = home.kb / "claims.jsonl"
    claims.write_bytes(claims.read_bytes() + b'{"id": 2}\n')

    with pytest.raises(StoreBehindError, match=r"の 2 行目が読めず、保存先と比べられない"):
        open_knowledge_base(home, clock)


def test_a_rewritten_export_with_the_same_counts_is_told(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    claims = home.kb / "claims.jsonl"
    # 数は同じで中身だけが違う書き出し（3 つの数では拾えない）
    claims.write_text(
        claims.read_text(encoding="utf-8").replace("東京都", "大阪府"), encoding="utf-8"
    )
    git(home.kb, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "hand edit")
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    assert capsys.readouterr().err == (
        "書き出しが保存先と違っていたので、保存先に合わせて書き直した（startup）。"
        f"前の中身は {home.kb} の git の履歴にある\n"
    )
    assert "東京都" in claims.read_text(encoding="utf-8")
    assert "大阪府" in git(home.kb, "show", "HEAD~1:claims.jsonl")


def test_the_first_start_tells_that_the_export_was_made(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    open_knowledge_base(home, clock).close()

    assert capsys.readouterr().err == "書き出しを作ってコミットした（startup）\n"


def test_a_failed_startup_export_is_told(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    home.kb.mkdir(parents=True)
    (home.kb / "claims.jsonl.tmp").mkdir()

    open_knowledge_base(home, clock).close()

    assert capsys.readouterr().err.startswith("書き出しに失敗した（次の書き込みか次の起動で")


def mark_written_by(home: Home, version: str) -> None:
    """保存先の Meta を、別の版の relate が最後に書いたように書き換える。"""
    conn = relate.connect(str(home.store))
    conn.execute("MATCH (m:Meta) SET m.relate_version = $v", {"v": version})
    conn.close()


@pytest.fixture
def old_store(home: Home, clock: FakeClock) -> Path:
    """主張が 1 件あり、Meta の版が 0.9.0 の保存先を作り、その中身のコピーを返す。"""
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    mark_written_by(home, "0.9.0")
    return saved(home)


def written_by(home: Home) -> str | None:
    store = RelateStore(home.store, read_only=True)
    try:
        return store.written_by()
    finally:
        store.close()


def backups(home: Home) -> list[Path]:
    return sorted(home.root.glob("store.bak-*"))


def test_a_new_relate_version_backs_up_the_store_first(
    old_store: Path, home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    (backup,) = backups(home)
    assert re.fullmatch(r"store\.bak-0\.9\.0-[0-9a-f]{12}", backup.name)
    assert backup.parent == home.root
    assert files(backup) == files(old_store)
    assert written_by(home) == VERSION
    assert capsys.readouterr().err.splitlines()[0] == (
        f"relate の版が 0.9.0 から {VERSION} に変わったので、保存先を {backup} に写した"
    )
    # 版がそろったので、次の起動では控えを取らない
    open_knowledge_base(home, clock).close()
    assert backups(home) == [backup]


def test_the_same_contents_are_not_backed_up_twice_and_new_contents_are(
    old_store: Path, home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    open_knowledge_base(home, clock).close()
    (first,) = backups(home)
    (first / "marker").write_bytes(b"first backup")
    # 同じ中身の古い保存先から、もう一度版を上げる（起動のやり直し）
    restore(home, old_store)
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    assert backups(home) == [first]
    assert (first / "marker").read_bytes() == b"first backup"
    assert capsys.readouterr().err.splitlines()[0] == (
        f"relate の版が 0.9.0 から {VERSION} に変わった。同じ中身の控え（{first}）が既にあるので写し直さない"
    )
    # 古い版に戻して主張を足してから、また版を上げる（中身が変わったので別の控えになる）
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.close()
    mark_written_by(home, "0.9.0")
    grown = files(home.store)

    open_knowledge_base(home, clock).close()

    (second,) = [path for path in backups(home) if path != first]
    assert files(second) == grown


def test_a_half_written_backup_is_removed_and_copied_again(
    old_store: Path, home: Home, clock: FakeClock
) -> None:
    temporary = home.root / "store.bak-0.9.0-000000000000.tmp"
    temporary.mkdir()
    (temporary / "half").write_bytes(b"left over")

    open_knowledge_base(home, clock).close()

    (backup,) = backups(home)
    assert files(backup) == files(old_store)
    assert not temporary.exists()


def test_a_backup_that_fails_while_renaming_is_copied_again_on_the_next_start(
    old_store: Path, home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename = Path.rename

    def fail_on_backup(self: Path, target: Path) -> Path:
        if self.name.startswith("store.bak-"):
            raise OSError("名前を変える途中で落ちた")
        return rename(self, target)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "rename", fail_on_backup)
        with pytest.raises(BackupError, match="名前を変える途中で落ちた"):
            open_knowledge_base(home, clock)

    # 自分が残した一時の控えを次の起動で消せる（作る名前と消す名前がそろっている）
    open_knowledge_base(home, clock).close()

    (backup,) = backups(home)
    assert files(backup) == files(old_store)
    assert list(home.root.glob("*.tmp")) == []
    assert list(home.root.glob("*.TMP")) == []


@pytest.mark.parametrize("version", ["/../../victim", "../victim", "1.0/x", "-1", "1" * 65, ""])
def test_a_version_of_the_wrong_form_stops_the_start_and_touches_nothing_outside(
    version: str, home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    mark_written_by(home, version)
    victim = tmp_path / "victim.tmp"
    victim.mkdir()
    (victim / "keep").write_bytes(b"keep")
    outside = sorted(path.name for path in tmp_path.iterdir())

    with pytest.raises(BackupError, match=r"の形が違うので、控えを取れず、開かない"):
        open_knowledge_base(home, clock)

    assert sorted(path.name for path in tmp_path.iterdir()) == outside
    assert (victim / "keep").read_bytes() == b"keep"
    assert backups(home) == []
    assert written_by(home) == version


@pytest.mark.parametrize("version", ["1.0.1", "2.0.0rc1+local-3", "a" + "1" * 63])
def test_a_version_of_the_right_form_is_backed_up(
    version: str, home: Home, clock: FakeClock
) -> None:
    open_knowledge_base(home, clock).close()
    mark_written_by(home, version)

    open_knowledge_base(home, clock).close()

    (backup,) = backups(home)
    assert backup.name.startswith(f"store.bak-{version}-")


def test_a_backup_that_cannot_be_written_stops_the_start(
    old_store: Path, home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copytree", full)

    with pytest.raises(BackupError) as raised:
        open_knowledge_base(home, clock)

    assert str(raised.value) == (
        f"relate の版が 0.9.0 から {VERSION} に変わったが、保存先の控えを写せないので開かない"
        f"（[Errno 28] No space left on device）。{home.root} の空きと書き込みの権限を確かめて起動し直す"
    )
    # 開かずに止まったので、保存先は古い版のまま
    assert written_by(home) == "0.9.0"


def test_the_same_relate_version_takes_no_backup(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    assert sorted(path.name for path in home.root.iterdir()) == ["docs", "kb", "ops", "store"]
    assert capsys.readouterr().err == "書き出しは保存先と同じ\n"


def test_a_store_without_a_version_mark_takes_no_backup(home: Home, clock: FakeClock) -> None:
    home.root.mkdir(parents=True)
    # relkb 以外が作った保存先には Meta が無い（どの版が書いたか分からない）
    conn = relate.connect(str(home.store))
    conn.execute("CREATE (:Other {id: 1})")
    conn.close()

    open_knowledge_base(home, clock).close()

    assert sorted(path.name for path in home.root.iterdir()) == ["docs", "kb", "ops", "store"]
    assert written_by(home) == VERSION


def test_import_takes_the_lock_of_the_data_folder(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    home.store.rename(home.root / "store.lost")
    capsys.readouterr()

    with home.lock():
        assert main(["import"]) == 1

    assert capsys.readouterr().err == (
        f"ほかの relkb（serve・import・merge・tools・call）がこの置き場（{home.root}）を"
        "使っていて、0 秒待っても空かなかった。終わってからやり直すか、動いている方を止める\n"
    )
    assert not home.store.exists()
    # ロックを放せば取り込める
    assert main(["import"]) == 0


def test_backup_name_depends_on_file_names_and_contents(tmp_path: Path) -> None:
    for name, file, data in (
        ("a", "x", b"1"),
        ("b", "y", b"1"),
        ("c", "x", b"2"),
        ("d", "x", b"1"),
    ):
        (tmp_path / name).mkdir()
        (tmp_path / name / file).write_bytes(data)

    digests = [_digest(tmp_path / name) for name in "abcd"]

    # 中身が同じでもファイルの名前が違えば別の値、名前が同じでも中身が違えば別の値
    assert len(set(digests[:3])) == 3
    # 名前も中身も同じなら同じ値（12 字）
    assert digests[0] == digests[3]
    assert len(digests[0]) == 12


def test_export_is_counted_past_a_blank_line(kb: KnowledgeBase, home: Home) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("担当は佐藤さん"))
    kb.retire(CALLER, "c2", "異動した")
    kb.recheck(CALLER, "c1", {"locator": "docs/price.md", "quote": "月額 100 円"})
    claims = home.kb / "claims.jsonl"
    first, second = claims.read_bytes().split(b"\n")[:2]

    # 途中に空行があっても、そのあとの行まで数える（主張 2・閉じた主張 1・出所の引用 3）
    claims.write_bytes(first + b"\n\n" + second + b"\n")

    assert _exported_counts(home) == (2, 1, 3, 0)


def test_aliases_survive_export_and_import(home: Home, clock: FakeClock, tmp_path: Path) -> None:
    kb = open_knowledge_base(home, clock)
    relate = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[relate]))
    kb.remember(
        CALLER, fact("読み取り専用で開ける", about=[{"name": "リレート", "alias_of": "e1"}])
    )
    kb.close()
    exported = read_all(home.kb)
    home.store.rename(home.root / "store.old")

    assert main(["import"]) == 0
    assert main(["export", str(tmp_path / "again")]) == 0

    assert read_all(tmp_path / "again") == exported
    assert json.loads(exported["entities.jsonl"])["aliases"] == ["リレート"]
    kb = open_knowledge_base(home, clock)
    try:
        # 全文検索用のコピーは取り込みで作り直す。別名も入る
        assert "c1 [事実] 保存先はフォルダの形にする" in kb.search(CALLER, "リレート").text
    finally:
        kb.close()


@pytest.mark.parametrize(
    ("aliases", "why"),
    [
        # 見えない書式文字を混ぜた別名は、見た目が同じで名前の一意を破る
        (["pgvector\u200b"], "e1: bad_value"),
        # 文字列を、1 文字ずつの別名として読まない
        ("RA", "entities.jsonl の 1 行目が読めない: リストの欄に str が入っている"),
    ],
)
def test_import_refuses_a_bad_alias(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str], aliases: object, why: str
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(
        CALLER, fact("保存先はフォルダの形にする", about=[{"name": "relate", "definition": "DB"}])
    )
    kb.close()
    entity = {"id": 1, "name": "relate", "aliases": aliases, "definition": "DB"}
    (home.kb / "entities.jsonl").write_text(json.dumps(entity) + "\n", encoding="utf-8")
    home.store.rename(home.root / "store.old")

    assert main(["import"]) == 1
    assert why in capsys.readouterr().err
    assert not home.store.exists()


def test_the_operations_store_keeps_no_claim_constraints(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    try:
        kb.ops.query("CREATE (c:Claim {id: 1})")
        kb.ops.query("CREATE (c:Claim {id: 1})")

        # 主張用の制約を張っていないので、同じ番号で 2 つ作れる
        assert kb.ops.query("MATCH (c:Claim) RETURN count(c) AS n")[0]["n"] == 2
    finally:
        kb.close()


def test_the_operations_store_records_the_relate_version(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    try:
        assert kb.ops.written_by() == kb.store.written_by()
    finally:
        kb.close()


def test_a_store_with_claims_opens_the_operations_store_too(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    capsys.readouterr()

    reopened = open_knowledge_base(home, clock)
    try:
        # 主張が入っていても、操作の記録の保存先があるだけでは「書き出しより古い」と言われない
        assert capsys.readouterr().err == "書き出しは保存先と同じ\n"
        assert len(reopened.store.snapshot(with_calls=False).claims) == 1
    finally:
        reopened.close()


def test_only_the_outdated_store_is_backed_up(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    kb.close()
    capsys.readouterr()
    # 操作の記録の保存先だけが古い版で書かれたことにする
    stale = RelateOpsStore(home.ops)
    stale.query("MATCH (m:Meta) SET m.relate_version = '0.9.0'")
    stale.close()

    open_knowledge_base(home, clock).close()

    backups = sorted(path.name.split("-")[0] for path in home.root.glob("*.bak-*"))
    assert backups == ["ops.bak"]
    assert "0.9.0" in capsys.readouterr().err


def test_the_claims_store_closes_when_the_operations_store_cannot_open(
    home: Home, clock: FakeClock
) -> None:
    open_knowledge_base(home, clock).close()
    # ほかのプロセスが操作の記録の保存先を書き込み用に開いている状態を作る
    holder = RelateOpsStore(home.ops)
    try:
        with pytest.raises(StoreLockedError):
            open_knowledge_base(home, clock)

        # 主張の保存先が閉じていれば、もう一度開ける（閉じていなければ storage locked になる）
        holder.close()
        open_knowledge_base(home, clock).close()
    finally:
        pass


def test_history_records_the_call_at_the_injected_time(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("東京都の顧客データを移行する"))
    clock.now = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)

    kb.history(CALLER, "c1")

    (call,) = [call for call in kb.store.snapshot(with_calls=True).calls if call.tool == "history"]
    kb.close()
    assert call.at == "2020-01-02T03:04:05Z"


def test_read_ops_counts_days_from_the_injected_time(home: Home, clock: FakeClock) -> None:
    # 実際の今日から遠い日にして、時計が届かないと日数が変わるようにする
    clock.now = datetime(2020, 1, 10, 12, 0, tzinfo=UTC)
    kb = open_knowledge_base(home, clock)
    run = NewRun("見積", "pi", "linux", "me", "2020-01-06T10:00:00Z", "/a.jsonl", "", True)
    op = NewOp(1, "ls", "", "ls", None, True, "", "2020-01-06T09:00:00Z", False, "t1", "record")
    kb.ops.add_run(run, [op])

    reply = kb.read_ops(ReadOpsRequest(check=[{"name": "ls", "env": "pi"}]))
    kb.close()

    assert "最後に通った 2020-01-06 / 最後にダメ なし / 通ってから 4 日" in reply.text


@pytest.mark.parametrize(
    ("name", "advice"), [("store", "relkb import"), ("ops", "操作の記録と手順は無くなる")]
)
def test_a_store_that_cannot_be_read_is_told_in_one_line(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str], name: str, advice: str
) -> None:
    open_knowledge_base(home, clock).close()
    for path in (home.root / name).rglob("*"):
        if path.is_file():
            path.write_bytes(b"\x00broken" * 64)
    capsys.readouterr()

    assert main(["call", "search", '{"query": "x"}']) == 1

    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"保存先（RELKB_HOME/{name}）を開けない（")
    assert advice in line


def test_a_store_error_of_several_lines_stops_the_start_with_its_first_line(
    home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise relate.OperationalError("storage error: 1 行目\n2 行目の詳しい中身")

    open_knowledge_base(home, clock).close()
    monkeypatch.setattr("relkb.adapters.home.RelateStore", broken)

    with pytest.raises(StoreBehindError) as refused:
        open_knowledge_base(home, clock)

    assert str(refused.value).startswith(
        f"保存先（{home.store}）を開けない（storage error: 1 行目）。"
    )


@pytest.mark.parametrize("left", [b"", b"abc"])
@pytest.mark.parametrize("name", ["store", "ops"])
def test_a_log_left_empty_by_a_full_disk_is_named_and_can_be_moved_away(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str], name: str, left: bytes
) -> None:
    # ディスクの空きが無いまま止まると、relate は中身の無い記録のファイルを残し、次に開くのを断る
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("空きが無くなる前に覚えた"))
    kb.close()
    log = home.root / name / "wal" / "00000099.log"
    log.write_bytes(left)

    with pytest.raises(StoreBehindError) as refused:
        open_knowledge_base(home, clock)

    text = str(refused.value)
    assert text.startswith(f"保存先（{home.root / name}）を開けない（")
    assert f"空きを作り、{log} を別の場所へ移して起動し直す" in text
    # 中身は失われていないので、作り直しや、控えからの戻しは勧めない
    assert "relkb import" not in text and "ops.bak" not in text
    # 案内のとおりにすれば開き、中身もある
    log.rename(home.root / "moved.log")
    kb = open_knowledge_base(home, clock)
    assert [claim.text for claim in kb.store.snapshot(with_calls=False).claims] == [
        "空きが無くなる前に覚えた"
    ]
    kb.close()


@pytest.mark.parametrize("command", [["serve"], ["import", "{folder}"], ["read"]])
@pytest.mark.parametrize("place", ["file", "locked/home"])
def test_a_home_that_cannot_be_used_is_told_in_one_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    place: str,
) -> None:
    write_snapshot(tmp_path / "in", Snapshot((), (), ()), with_calls=False)
    (tmp_path / "file").write_text("フォルダでない", encoding="utf-8")
    (tmp_path / "locked").mkdir(mode=0o500)
    monkeypatch.setenv("RELKB_HOME", str(tmp_path / place))
    monkeypatch.setenv("RELKB_PORT", "0")

    assert main([part.format(folder=tmp_path / "in") for part in command]) == 1

    (line,) = capsys.readouterr().err.splitlines()
    if command == ["read"]:
        assert line == f"保存先（{tmp_path / place / 'store'}）が無い"
    else:
        assert line.startswith("ファイルを読み書きできない（[Errno ")
        assert f"データの置き場（RELKB_HOME: {tmp_path / place}）" in line


def test_a_disk_that_fills_up_while_making_the_store_is_told_in_one_line(
    home: Home,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def full(*_args: object, **_kwargs: object) -> None:
        raise relate.OperationalError("io error: No space left on device (os error 28)\n詳しい中身")

    write_snapshot(tmp_path / "in", Snapshot((), (), ()), with_calls=False)
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setattr("relkb.adapters.home.RelateStore", full)
    monkeypatch.setattr("relkb.adapters.inbound.cli.RelateStore", full)

    for command in (["serve"], ["import", str(tmp_path / "in")]):
        assert main(command) == 1
        assert capsys.readouterr().err.splitlines()[-1] == (
            "ファイルを読み書きできない（io error: No space left on device (os error 28)）。"
            f"データの置き場（RELKB_HOME: {home.root}）と渡したフォルダの、場所・権限・空きを確かめる"
        )
    # エージェントが呼ぶ口では、置き場のパスを出さない
    assert main(["call", "search", '{"query": "x"}']) == 1
    err = capsys.readouterr().err
    assert "No space left on device" in err and str(home.root) not in err


def test_import_refuses_a_file_that_is_not_utf8_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], home: Home
) -> None:
    (tmp_path / "claims.jsonl").write_bytes("主張".encode("cp932") + b"\n")

    assert main(["import", str(tmp_path)]) == 1

    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("取り込みをやめた: 書き出しを読めない（")
    assert not home.store.exists()


def test_the_documents_of_an_export_come_back_with_import(
    kb: KnowledgeBase,
    home: Home,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original(kb, "https://example.com/a", "料金は月 100 円です。")
    source = {"locator": "https://example.com/a", "quote": "料金は月 100 円です。"}
    about = [{"name": "Acme", "definition": "例の会社"}]
    assert kb.remember(CALLER, fact("料金は月 100 円", sources=[source], about=about)).ok
    kb.close()
    # 全部の書き出しは、文書が入っていないことと、丸ごと移す方法を知らせる
    assert main(["export", str(tmp_path / "all")]) == 0
    assert f"文書（{home.docs}）は入れていない" in capsys.readouterr().err
    assert main(["export", str(tmp_path / "some"), "--about", "Acme"]) == 0
    new = Home(tmp_path / "new")
    monkeypatch.setenv("RELKB_HOME", str(new.root))
    capsys.readouterr()

    assert main(["import", str(tmp_path / "some")]) == 0

    assert f"文書 1 本を {new.docs} に写した" in capsys.readouterr().err
    assert (new.docs / "d1.md").read_bytes() == (home.docs / "d1.md").read_bytes()
    assert stat.S_IMODE(new.docs.stat().st_mode) == 0o700
    # サーバーが作る文書と同じく、ほかの利用者には読ませない
    assert stat.S_IMODE((new.docs / "d1.md").stat().st_mode) == 0o600


def test_a_document_cut_short_while_importing_is_not_left_behind(
    kb: KnowledgeBase, home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original(kb, "https://example.com/a", "料金は月 100 円です。")
    source = {"locator": "https://example.com/a", "quote": "料金は月 100 円です。"}
    about = [{"name": "Acme", "definition": "例の会社"}]
    assert kb.remember(CALLER, fact("料金は月 100 円", sources=[source], about=about)).ok
    kb.close()
    assert main(["export", str(tmp_path / "some"), "--about", "Acme"]) == 0
    new = Home(tmp_path / "new")
    monkeypatch.setenv("RELKB_HOME", str(new.root))

    sync = os.fsync
    written: list[str] = []

    def full(descriptor: int) -> None:
        # 文書の一時ファイルを書いたところで、空きが無くなる
        if new.docs.exists() and any(new.docs.iterdir()):
            written.extend(path.name for path in new.docs.iterdir())
            raise OSError(28, "No space left on device")
        sync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full)
        assert main(["import", str(tmp_path / "some")]) == 1

    # 電源が落ちて残っても、置き場を開くときに片付く名前にする
    assert [name.startswith(".relkb-tmp-") for name in written] == [True]
    # 切れた文書が残ると、やり直しても「既にある」とみなして写し直さない
    assert list(new.docs.iterdir()) == []
    # 保存先はまだ無いので、もう一度流すだけで文書まで入る
    assert [path.name for path in new.root.glob("store*")] == []
    assert main(["import", str(tmp_path / "some")]) == 0
    assert (new.docs / "d1.md").read_bytes() == (home.docs / "d1.md").read_bytes()


def test_import_keeps_the_documents_at_hand_and_does_not_bring_back_purged_ones(
    kb: KnowledgeBase,
    home: Home,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for number, text in enumerate(
        ["料金は月 100 円です。", "会場は横浜の本社です。", "窓口は佐藤さんです。"], start=1
    ):
        url = f"https://example.com/{number}"
        original(kb, url, text)
        assert kb.remember(CALLER, fact(text, sources=[{"locator": url, "quote": text}])).ok
    assert kb.retire(CALLER, "c2", "誤登録").ok
    purged = kb.docs.meta(2)
    assert purged is not None
    kb.store.purge([2], [purged], at="2026-12-20T07:00:00Z", proposal=None, reason="誤登録")
    # 消した文書（d2）のファイルが、片付ける前の置き場から写されて残っている
    folder = tmp_path / "out"
    write_snapshot(folder, kb.store.snapshot(with_calls=False), with_calls=False)
    shutil.copytree(home.docs, folder / "docs")
    assert (folder / "docs" / "d2.md").is_file()
    new = Home(tmp_path / "new")
    new.docs.mkdir(parents=True)
    # 手元で直した d1。大きさも更新日時も書き出しと同じで、中身だけが違う
    mine = (home.docs / "d1.md").read_text(encoding="utf-8").replace("100 円", "200 円")
    (new.docs / "d1.md").write_text(mine, encoding="utf-8")
    shutil.copystat(folder / "docs" / "d1.md", new.docs / "d1.md")
    monkeypatch.setenv("RELKB_HOME", str(new.root))
    capsys.readouterr()

    assert main(["import", str(folder)]) == 0

    assert {path.name: path.read_text(encoding="utf-8") for path in new.docs.iterdir()} == {
        "d1.md": mine,
        "d3.md": (home.docs / "d3.md").read_text(encoding="utf-8"),
    }
    assert capsys.readouterr().err.splitlines()[:-1] == [
        f"文書 1 本を {new.docs} に写した",
        "写さなかった文書 d1: 置き場に、中身の違う同じ番号の文書がある（置き場のほうを残した）",
        "写さなかった文書 d2: 消した文書なので、戻さない",
    ]


def moved(home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Home]:
    """書き出しのフォルダ（kb/）を別のマシンに写し、そこに空の置き場を用意した形にする。"""
    folder = tmp_path / "moved"
    shutil.copytree(home.kb, folder)
    new = Home(tmp_path / "new")
    monkeypatch.setenv("RELKB_HOME", str(new.root))
    return folder, new


def test_import_also_copies_the_documents_no_claim_cites(
    kb: KnowledgeBase,
    home: Home,
    clock: FakeClock,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "料金は月 100 円です。"
    assert kb.write_doc(CALLER, "引かれているまとめ", f"{line}\n").ok
    assert kb.write_doc(CALLER, "引かれていないまとめ", "まだ主張にしていない記録\n").ok
    assert kb.remember(CALLER, fact(line, sources=[{"locator": "doc:d1", "quote": line}])).ok
    kb.close()
    folder, new = moved(home, tmp_path, monkeypatch)
    capsys.readouterr()

    assert main(["import", str(folder)]) == 0

    assert capsys.readouterr().err.splitlines()[:-1] == [f"文書 2 本を {new.docs} に写した"]
    assert {path.name: path.read_bytes() for path in new.docs.iterdir()} == {
        name: (home.docs / name).read_bytes() for name in ("d1.md", "d2.md")
    }
    kb = open_knowledge_base(new, clock)
    try:
        # 引かれていないまとめも読め、次の文書は写した番号の先に置く
        assert "まだ主張にしていない記録" in kb.read_doc(CALLER, "d2").text
        assert kb.write_doc(CALLER, "次のまとめ", "本文\n").text.startswith("doc:d3 を置いた")
    finally:
        kb.close()


def test_import_copies_only_what_reads_as_a_document(
    kb: KnowledgeBase,
    home: Home,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for number in range(1, 7):
        assert kb.write_doc(CALLER, f"まとめ {number}", "本文\n").ok
    kb.close()
    folder, new = moved(home, tmp_path, monkeypatch)
    # 人から受け取ったフォルダには、壊れたものや、開くと終わらないものが混ざりうる
    (folder / "docs" / "d1.md").write_text("1 行目に欄が無い\n", encoding="utf-8")
    with (folder / "docs" / "d2.md").open("ab") as file:
        file.write("文字コードの違う続き".encode("cp932"))
    (folder / "docs" / "d3.md").write_text(f"<!-- relkb {'[' * 200_000} -->\n", encoding="utf-8")
    (folder / "docs" / "d4.md").unlink()
    os.mkfifo(folder / "docs" / "d4.md")
    # d5 は、もう置き場に同じものがある
    new.docs.mkdir(parents=True)
    shutil.copyfile(folder / "docs" / "d5.md", new.docs / "d5.md")
    capsys.readouterr()

    assert main(["import", str(folder)]) == 0

    assert sorted(path.name for path in new.docs.iterdir()) == ["d5.md", "d6.md"]
    assert capsys.readouterr().err.splitlines()[:-1] == [
        f"文書 1 本を {new.docs} に写した",
        "写さなかった文書 d1・d2・d3・d4: relkb の文書として読めない",
    ]


def test_import_from_the_own_export_tells_which_notes_are_missing(
    kb: KnowledgeBase, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    for number in range(1, 4):
        assert kb.write_doc(CALLER, f"まとめ {number}", "本文\n").ok
    kb.close()
    # 人が置き場から消したまとめは、写しがあっても戻さない。写しが古いだけの d3 は、次の起動でそろう
    (home.docs / "d2.md").unlink()
    (home.kb / "docs" / "d3.md").write_text("書き直す前の写し", encoding="utf-8")
    home.store.rename(home.root / "store.old")
    capsys.readouterr()

    assert main(["import"]) == 0

    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md", "d3.md"]
    assert capsys.readouterr().err.splitlines()[:-1] == [
        "写さなかった文書 d2: 置き場に無い。人が消したものかもしれないので、自分の書き出しからは戻さない"
        f"（戻すなら {home.kb / 'docs'} から {home.docs} に写す）"
    ]
