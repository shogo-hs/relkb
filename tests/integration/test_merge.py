"""対象で絞って書き出し、中身のある別の relkb に足す（ADR 0030）。"""

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.inbound import cli
from relkb.adapters.inbound.cli import main
from relkb.adapters.outbound.doc_folder import DocFiles
from relkb.adapters.outbound.kb_folder import read_snapshot, write_snapshot
from relkb.application.use_cases import merge as merge_module
from relkb.application.use_cases.merge import MergeClaims, Merged
from relkb.application.use_cases.transfer import (
    ImportRefusedError,
    UnknownEntityError,
    left_out,
    select,
)
from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import Claim
from relkb.domain.services.rules import MAX_ITEMS

from .conftest import CALLER, ERROR_PAGE, FakeClock, claim_count, fact, git, original
from .test_embeddings import FakeEmbedder, read

TOWN = {"name": "自治体", "definition": "市区町村と都道府県"}
OTHER = {"name": "旅行", "definition": "旅行の計画"}
URL = "https://example.com/city"
NEWER = "https://example.com/new"
QUOTE = "市の窓口は平日の朝九時から開いている"
NINE = "市役所は平日の九時に開く"
HALF = "市役所は平日の八時半に開く"
EIGHT = "市役所は平日の八時に開く"


@pytest.fixture
def theirs(tmp_path: Path, clock: FakeClock) -> Iterator[KnowledgeBase]:
    """足す元の relkb。"""
    opened = open_knowledge_base(Home(tmp_path / "theirs"), clock)
    yield opened
    opened.close()


def put(kb: KnowledgeBase, text: str, **overrides: object) -> None:
    """主張を覚える。断られたらテストを落とす。"""
    reply = kb.remember(CALLER, fact(text, **overrides))
    assert reply.ok, reply.text


def seed(kb: KnowledgeBase) -> None:
    put(kb, NINE, about=[TOWN], valid_from="2026-11-01")


def replace(kb: KnowledgeBase, old: str, text: str, why: str, day: str, **more: object) -> None:
    changes = {"about": ["自治体"], "replaces": old, "replace_reason": why, "valid_from": day}
    put(kb, text, **{**changes, **more})


def pack(kb: KnowledgeBase, folder: Path, *names: str) -> Path:
    """書き出しのコマンドと同じものを、フォルダに書く（文書は全部入れる）。"""
    snapshot = select(kb.store.snapshot(with_calls=False), names or ("自治体",))
    write_snapshot(folder, snapshot, with_calls=False)
    (folder / "docs").mkdir()
    for path in kb.docs.path(1).parent.glob("d*.md"):
        (folder / "docs" / path.name).write_bytes(path.read_bytes())
    return folder


def merge(kb: KnowledgeBase, folder: Path) -> Merged:
    return kb.merge(read_snapshot(folder), DocFiles(folder / "docs"))


def counts(result: Merged) -> tuple[int, int, int, int]:
    """足した・もともとあった・元と違う・足せなかった件数。"""
    return (
        result.added,
        result.same,
        len(result.changed),
        len(result.refused),
    )


def note(kb: KnowledgeBase, title: str, body: str) -> None:
    assert kb.write_doc(CALLER, title, body).ok


def doc_files(home: Home) -> list[str]:
    return sorted(path.name for path in home.docs.iterdir())


def open_claims(kb: KnowledgeBase) -> dict[str, Claim]:
    return {c.text: c for c in kb.store.snapshot(with_calls=False).claims if c.closed_at is None}


def places(kb: KnowledgeBase, text: str) -> set[str]:
    return set(kb.store.locators([c.source for c in open_claims(kb)[text].cites]).values())


def test_added_claims_keep_their_content_and_get_new_numbers(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    put(kb, "京都は紅葉が有名", about=[OTHER])
    put(kb, "前からある主張")
    before = kb.store.snapshot(with_calls=False).claims
    original(theirs, URL, QUOTE)
    put(
        theirs,
        "窓口は朝九時から",
        about=[TOWN],
        valid_from="2026-11-01",
        recheck_days=90,
        sources=[{"locator": URL, "quote": QUOTE, "at": "2026-11-20"}],
    )

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (1, 0, 0, 0)
    claim = open_claims(kb)["窓口は朝九時から"]
    assert (claim.id, claim.kind, claim.scope) == (3, "fact", "common")
    assert (claim.valid_from, claim.recheck_days) == ("2026-11-01", 90)
    assert [(c.quote, c.at) for c in claim.cites] == [(QUOTE, "2026-11-20")]
    assert kb.docs.by_origin(URL) == [1]
    assert kb.docs.body(1) == QUOTE
    # 書き出しに写すのはまとめだけ。原文は写さない
    assert not (home.kb / "docs" / "d1.md").exists()
    # 前からあるものは 1 件も変わらない
    assert kb.store.snapshot(with_calls=False).claims[:2] == before


def test_merging_twice_changes_nothing(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    seed(theirs)
    original(theirs, URL, QUOTE)
    assert theirs.write_doc(CALLER, "まとめ", "まとめの本文の一行です").ok
    cite = {"locator": "doc:d2", "quote": "まとめの本文の一行です"}
    page = {"locator": URL, "quote": QUOTE}
    put(theirs, "窓口は朝から開いている", about=["自治体"], sources=[cite, page])
    folder = pack(theirs, tmp_path / "p")
    assert counts(merge(kb, folder)) == (2, 0, 0, 0)
    after = kb.store.snapshot(with_calls=False)
    files = doc_files(home)

    result = merge(kb, folder)

    assert counts(result) == (0, 2, 0, 0)
    assert kb.store.snapshot(with_calls=False) == after
    assert doc_files(home) == files


def test_work_per_claim_does_not_grow_with_the_export(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1 件足すごとに渡された主張を全部照らし直すと、数千件の書き出しが終わらない。"""

    def looks(size: int) -> int:
        """Size 件を空の relkb に足すあいだに、同じ本文かを見るために本文をそろえた回数。"""
        source = open_knowledge_base(Home(tmp_path / f"from{size}"), clock)
        target = open_knowledge_base(Home(tmp_path / f"to{size}"), clock)
        seen = Mock(wraps=merge_module.squash)
        try:
            for number in range(size):
                put(
                    source,
                    " ".join([f"w{number}x{i}" for i in range(6)]),
                    about=["自治体"] if number else [TOWN],
                )
            folder = pack(source, tmp_path / f"pack{size}")
            with monkeypatch.context() as patched:
                patched.setattr(merge_module, "squash", seen)
                assert merge(target, folder).added == size
        finally:
            source.close()
            target.close()
        return seen.call_count

    assert looks(20) == 2 * looks(10)


def test_similar_claim_is_refused_and_left_to_a_person(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    put(kb, "奈良市の仕様書では一次回答率は 40% 以上とする")
    put(theirs, "奈良市の仕様書では一次回答率は 45% 以上とする", about=[TOWN])

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (0, 0, 0, 1)
    assert result.refused[0].startswith(
        "元の c1 [事実] 奈良市の仕様書では一次回答率は 45% 以上とする\n  足す先の返事: rejected: similar_exists"
    )
    assert claim_count(kb) == 1


def test_similar_claims_of_the_source_do_not_block_each_other(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    put(theirs, "奈良市の仕様書では一次回答率は 40% 以上とする", about=[TOWN])
    put(
        theirs,
        "奈良市の仕様書では一次回答率は 45% 以上とする",
        about=["自治体"],
        distinct_from=["c1"],
    )

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (2, 0, 0, 0)


def test_only_the_newest_of_a_chain_is_added(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    replace(theirs, "c1", HALF, "変わった", "2026-11-10")
    folder = pack(theirs, tmp_path / "p")

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    (claim,) = kb.store.snapshot(with_calls=False).claims
    assert (claim.text, claim.supersedes) == (HALF, None)
    # 足す先に無い前の版は、変わったものとして挙げない
    assert counts(merge(kb, folder)) == (0, 1, 0, 0)


def test_closed_claims_are_not_added(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    assert theirs.retire(CALLER, "c1", "庁舎が閉じた").ok

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (0, 0, 0, 0)
    assert claim_count(kb) == 0


def test_entity_with_the_same_name_or_alias_is_reused(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    put(kb, "前からある", about=[{"name": "市区町村", "definition": "前の定義"}])
    put(kb, "別名を足すための主張", about=[{"name": "自治体", "alias_of": "e1"}])
    put(theirs, "窓口は朝から", about=[TOWN])
    put(theirs, "住民票は郵送でも取れる", about=["自治体"])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (2, 0, 0, 0)
    (entity,) = kb.store.entities()
    assert (entity.name, entity.definition) == ("市区町村", "前の定義")
    assert open_claims(kb)["窓口は朝から"].about == (entity.id,)


def test_new_entity_is_made_once(kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path) -> None:
    put(theirs, "窓口は朝から", about=[TOWN])
    put(theirs, "住民票は郵送でも取れる", about=["自治体"])

    merge(kb, pack(theirs, tmp_path / "p"))

    (entity,) = kb.store.entities()
    assert (entity.name, entity.definition) == (TOWN["name"], TOWN["definition"])


def test_note_numbers_are_rewritten(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    for title in ("先にある 1", "先にある 2"):
        assert kb.write_doc(CALLER, title, "足す先の本文の一行です").ok
    assert theirs.write_doc(CALLER, "調べたまとめ", "元のまとめの本文の一行").ok
    cite = {"locator": "doc:d1", "quote": "元のまとめの本文の一行"}
    put(theirs, "まとめの主張", about=[TOWN], sources=[cite])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert places(kb, "まとめの主張") == {"doc:d3"}
    assert kb.docs.body(3) == "元のまとめの本文の一行"
    # まとめの写しも書き出しに入る
    assert (home.kb / "docs" / "d3.md").is_file()


def test_citation_of_a_lost_note_never_points_at_another_note(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    assert kb.write_doc(CALLER, "足す先のまとめ", "足す先の本文の一行です").ok
    assert theirs.write_doc(CALLER, "元のまとめ", "元のまとめの本文の一行").ok
    cite = {"locator": "doc:d1", "quote": "元のまとめの本文の一行"}
    kept = {"locator": "person:山田", "quote": "山田さんから聞いた"}
    put(theirs, "まとめだけの主張", about=[TOWN], sources=[cite])
    put(theirs, "人にも聞いた別の内容", about=["自治体"], sources=[cite, kept])
    folder = pack(theirs, tmp_path / "p")
    (folder / "docs" / "d1.md").unlink()

    result = merge(kb, folder)

    assert counts(result) == (1, 0, 0, 1)
    assert "まとめだけの主張" in result.refused[0]
    assert places(kb, "人にも聞いた別の内容") == {"person:山田"}


def test_newer_original_is_added_and_an_older_one_is_not(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    original(kb, URL, "足す先にある古い本文の一行", "2026-11-10T00:00:00Z")
    original(theirs, URL, "元にある新しい本文の一行", "2026-11-20T00:00:00Z")
    original(kb, NEWER, "足す先にある新しい本文の一行", "2026-11-24T00:00:00Z")
    original(theirs, NEWER, "元にある古い本文の一行", "2026-11-01T00:00:00Z")
    new = {"locator": URL, "quote": "元にある新しい本文の一行", "at": "2026-11-20"}
    old = {"locator": NEWER, "quote": "元にある古い本文の一行", "at": "2026-11-01"}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[new])
    put(theirs, "住民票は郵送でも取れる", about=["自治体"], sources=[old])

    assert merge(kb, pack(theirs, tmp_path / "p")).refused == []
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == [
        "元にある新しい本文の一行",
        "足す先にある古い本文の一行",
    ]
    assert [kb.docs.body(n) for n in kb.docs.by_origin(NEWER)] == ["足す先にある新しい本文の一行"]


def test_claims_whose_original_is_gone_are_still_added(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """原文を置く決まりより前に覚えた主張も、取り込み（import）と同じように入る。"""
    original(theirs, URL, QUOTE)
    put(theirs, "窓口は朝から", about=[TOWN], sources=[{"locator": URL, "quote": QUOTE}])
    folder = pack(theirs, tmp_path / "p")
    (folder / "docs" / "d1.md").unlink()

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert places(kb, "窓口は朝から") == {URL}


def test_basis_is_kept_only_when_it_is_in_the_destination(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    put(theirs, "京都は紅葉が有名", about=[OTHER])
    put(
        theirs,
        "申請は九時より前に並ぶ",
        kind="decision",
        recheck_days=None,
        about=["自治体"],
        based_on=[
            {"claim": "c1", "effect": "開く時刻から"},
            {"claim": "c2", "effect": "旅の話"},
        ],
    )

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (2, 0, 0, 0)
    claims = open_claims(kb)
    assert "京都は紅葉が有名" not in claims
    (basis,) = claims["申請は九時より前に並ぶ"].based_on
    assert (basis.claim, basis.effect) == (claims[NINE].id, "開く時刻から")


def test_basis_replaced_in_the_source_is_dropped(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    put(
        theirs,
        "申請は九時より前に並ぶ",
        kind="decision",
        recheck_days=None,
        about=["自治体"],
        based_on=[{"claim": "c1", "effect": "開く時刻から"}],
    )
    replace(theirs, "c1", HALF, "変わった", "2026-11-20")

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (2, 0, 0, 0)
    assert open_claims(kb)["申請は九時より前に並ぶ"].based_on == ()


def test_calls_are_recorded_under_the_merge_name(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "p"))

    (call,) = kb.store.snapshot(with_calls=True).calls
    assert (call.client, call.tool, call.outcome) == ("relkb-merge", "remember", "ok")


def test_broken_pack_changes_nothing(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    row = json.loads((folder / "claims.jsonl").read_text(encoding="utf-8"))
    row["text"] = ""
    (folder / "claims.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    with pytest.raises(ImportRefusedError, match="c1: "):
        merge(kb, folder)
    assert claim_count(kb) == 0


def test_select_keeps_only_the_named_entities(theirs: KnowledgeBase) -> None:
    seed(theirs)
    put(theirs, "京都は紅葉が有名", about=[OTHER])
    put(theirs, "両方の話をしている", about=["自治体", "旅行"])
    snapshot = theirs.store.snapshot(with_calls=True)

    chosen = select(snapshot, ["ｅ1"])

    assert [c.id for c in chosen.claims] == [1, 3]
    assert [e.name for e in chosen.entities] == ["自治体", "旅行"]
    assert chosen.calls == ()
    with pytest.raises(UnknownEntityError, match="自治 という対象は無い。名前に含む対象: 自治体"):
        select(snapshot, ["旅行", "自治"])


def test_select_drops_replacements_outside_the_selection(theirs: KnowledgeBase) -> None:
    put(theirs, "京都は紅葉が有名", about=[OTHER], valid_from="2026-11-01")
    put(
        theirs,
        "奈良市の窓口は朝から開く",
        about=[TOWN],
        replaces="c1",
        replace_reason="話題を変えた",
        valid_from="2026-11-25",
    )

    (claim,) = select(theirs.store.snapshot(with_calls=False), ["自治体"]).claims
    assert (claim.id, claim.supersedes) == (2, None)


def test_commands_move_claims_between_two_homes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = Home(tmp_path / "source")
    kb = open_knowledge_base(source, clock)
    seed(kb)
    original(kb, URL, QUOTE)
    original(kb, NEWER, "ほかの話題の原文")
    put(kb, "窓口は朝から", about=["自治体"], sources=[{"locator": URL, "quote": QUOTE}])
    put(kb, "京都は紅葉が有名", about=[OTHER])
    kb.close()
    folder = tmp_path / "out"
    monkeypatch.setenv("RELKB_HOME", str(source.root))
    capsys.readouterr()
    assert main(["export", str(folder), "--about", "自治体"]) == 0
    err = capsys.readouterr().err
    assert "主張 2 件（ほかに閉じたもの 0 件）・文書 1 本" in err
    assert "URL でない出所" in err
    assert "docs/handbook.md" in err
    # URL は人の手元の資料ではないので、見るものに挙げない
    assert URL not in err
    assert [p.name for p in (folder / "docs").iterdir()] == ["d1.md"]
    assert "京都" not in (folder / "claims.jsonl").read_text(encoding="utf-8")

    monkeypatch.setenv("RELKB_HOME", str(tmp_path / "dest"))
    assert main(["merge", str(folder)]) == 0
    assert (
        "足した 2 件・もともとあった 0 件・元と違う 0 件・足せなかった 0 件"
        in capsys.readouterr().err
    )
    # 一緒に書き出した原文も置かれる
    placed = DocFiles(Home(tmp_path / "dest").docs)
    assert [placed.body(n) for n in placed.by_origin(URL)] == [QUOTE]
    assert main(["merge", str(folder)]) == 0
    assert "もともとあった 2 件" in capsys.readouterr().err


def noted_pack(theirs: KnowledgeBase, folder: Path) -> Path:
    """まとめを 1 本ずつ引く主張 3 件の書き出し。"""
    texts = ("窓口は朝から", "住民票は郵送でも取れる", "印鑑登録には本人が行く")
    for number, text in enumerate(texts, start=1):
        note(theirs, f"まとめ {number}", f"{text}ことの説明です")
        cite = {"locator": f"doc:d{number}", "quote": f"{text}ことの説明です"}
        put(theirs, text, about=[TOWN if number == 1 else "自治体"], sources=[cite])
    return pack(theirs, folder)


def exported(home: Home) -> tuple[list[str], list[str]]:
    """書き出しにある主張の本文と、まとめの写しの名前。"""
    copies = home.kb / "docs"
    return (
        [claim.text for claim in read_snapshot(home.kb).claims],
        sorted(path.name for path in copies.iterdir()) if copies.is_dir() else [],
    )


def test_merge_command_writes_the_export_once(
    theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    assert main(["merge", str(noted_pack(theirs, tmp_path / "p"))]) == 0

    assert exported(home) == (
        ["窓口は朝から", "住民票は郵送でも取れる", "印鑑登録には本人が行く"],
        ["d1.md", "d2.md", "d3.md"],
    )
    # 1 件ごとに書き出してコミットすると、件数だけ待たされる。まとめの写しで 1 回、主張で 1 回だけにする
    assert git(home.kb, "log", "--format=%s").splitlines() == [
        "merge 3 claims",
        "merge 3 claims",
        "startup",
    ]
    assert git(home.kb, "status", "--porcelain", "--untracked-files=no") == ""


def test_merge_command_tells_that_the_export_was_not_committed(
    theirs: KnowledgeBase, home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = noted_pack(theirs, tmp_path / "p")
    open_knowledge_base(home).close()
    (home.kb / ".git" / "index.lock").touch()
    capsys.readouterr()

    # 足したことは変わらないので、終了コードは 0 のまま
    assert main(["merge", str(folder)]) == 0

    err = capsys.readouterr().err
    assert "足した 3 件" in err
    assert err.splitlines()[-1].startswith("データ用の git へのコミットに失敗した")
    assert len(exported(home)[0]) == 3


def test_claims_added_before_a_failure_are_exported(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    folder = noted_pack(theirs, tmp_path / "p")

    class Broken(DocFiles):
        def body(self, number: int) -> str | None:
            if number == 3:
                raise OSError("読めない")
            return super().body(number)

    with pytest.raises(OSError, match="読めない"):
        kb.merge(read_snapshot(folder), Broken(folder / "docs"))

    assert exported(home) == (["窓口は朝から", "住民票は郵送でも取れる"], ["d1.md", "d2.md"])
    assert counts(merge(kb, folder)) == (1, 2, 0, 0)
    assert len(exported(home)[0]) == 3


def test_export_catches_up_after_a_merge_was_killed(
    theirs: KnowledgeBase, home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = noted_pack(theirs, tmp_path / "p")
    with monkeypatch.context() as killed:
        # 書き出す前に強制終了したのと同じ状態にする
        killed.setattr(MergeClaims, "_publish", lambda *_: None)
        assert main(["merge", str(folder)]) == 0
    assert exported(home) == ([], [])

    open_knowledge_base(home).close()

    assert len(exported(home)[0]) == 3
    assert exported(home)[1] == ["d1.md", "d2.md", "d3.md"]
    assert git(home.kb, "status", "--porcelain", "--untracked-files=no") == ""


def test_command_reports_what_a_person_must_decide(
    kb: KnowledgeBase,
    theirs: KnowledgeBase,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    put(kb, "奈良市の仕様書では一次回答率は 40% 以上とする")
    kb.close()
    put(theirs, "奈良市の仕様書では一次回答率は 45% 以上とする", about=[TOWN])
    folder = pack(theirs, tmp_path / "p")

    assert main(["merge", str(folder)]) == 1
    err = capsys.readouterr().err
    assert "足せなかった 1 件" in err
    assert "similar_exists" in err


def test_filtered_export_refuses_a_folder_with_files_and_unknown_names(
    kb: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(kb)
    (tmp_path / "used").mkdir()
    (tmp_path / "used" / "old.txt").write_text("前の書き出し", encoding="utf-8")

    assert main(["export", str(tmp_path / "used"), "--about", "自治体"]) == 1
    assert "空でない" in capsys.readouterr().err
    assert main(["export", str(tmp_path / "none"), "--about", "自治"]) == 1
    assert "名前に含む対象: 自治体" in capsys.readouterr().err
    assert not (tmp_path / "none").exists()


def test_merge_refuses_a_folder_that_is_not_an_export(
    tmp_path: Path, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "x").mkdir()

    assert main(["merge", str(tmp_path / "x")]) == 1
    assert "claims.jsonl が無い" in capsys.readouterr().err
    assert not home.store.exists()


def test_merge_command_reports_a_broken_pack(
    theirs: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    (folder / "sources.jsonl").write_text("", encoding="utf-8")

    assert main(["merge", str(folder)]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "足すのをやめた" in printed.err and "参照の先が無い" in printed.err


def test_merge_does_not_run_while_a_server_holds_the_folder(
    home: Home, theirs: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    with home.lock():
        assert main(["merge", str(folder)]) == 1
    assert "使っていて" in capsys.readouterr().err


def test_notes_are_not_placed_for_claims_that_are_not_added(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    put(kb, "奈良市の仕様書では一次回答率は 40% 以上とする")
    note(theirs, "まとめ", "奈良市の仕様書を読んだまとめ")
    cite = {"locator": "doc:d1", "quote": "奈良市の仕様書を読んだまとめ"}
    put(theirs, "奈良市の仕様書では一次回答率は 45% 以上とする", about=[TOWN], sources=[cite])

    assert len(merge(kb, pack(theirs, tmp_path / "p")).refused) == 1
    files = doc_files(home)
    assert merge(kb, tmp_path / "p").refused
    assert doc_files(home) == files


def test_edited_notes_do_not_pile_up(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    note(theirs, "まとめ", "まとめの本文の一行です")
    cite = {"locator": "doc:d1", "quote": "まとめの本文の一行です"}
    put(theirs, "まとめの主張", about=[TOWN], sources=[cite])
    merge(kb, pack(theirs, tmp_path / "first"))
    body = kb.docs.body(1)
    meta = kb.docs.meta(1)
    assert meta is not None
    assert body is not None
    kb.docs.replace(meta, body + "\n足す先で書き足した")
    meta = theirs.docs.meta(1)
    assert meta is not None
    theirs.docs.replace(meta, "まとめの本文の一行です\n元で書き足した")

    result = merge(kb, pack(theirs, tmp_path / "second"))

    assert counts(result) == (0, 1, 0, 0)
    assert doc_files(home) == ["d1.md"]
    assert kb.docs.body(1) == "まとめの本文の一行です\n足す先で書き足した"


def test_alias_in_the_source_is_not_matched_with_another_entity(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """元の別名が、足す先では別のものの名前かもしれない。合わせると戻せないので、別の対象として作る。"""
    put(kb, "前からある", about=[{"name": "RA", "definition": "リサーチアシスタント"}])
    put(theirs, "規制の話", about=[{"name": "規制当局", "definition": "監督する官庁"}])
    put(theirs, "別名を足すための主張", about=[{"name": "RA", "alias_of": "e1"}])
    put(theirs, "届出の話", about=["規制当局"])

    result = merge(kb, pack(theirs, tmp_path / "p", "規制当局"))

    assert (result.added, result.entities, result.refused) == (3, ["規制当局"], [])
    assert [e.name for e in kb.store.entities()] == ["RA", "規制当局"]


def test_distinct_claim_is_added_after_its_partner_was_merged_and_replaced(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """前に足した主張と似ているが別物の主張を、あとで元が覚えた（似ているほうも置き換わった）。"""
    put(theirs, "奈良市の仕様書では一次回答率は 40% 以上とする", about=[TOWN], valid_from="2026-11-01")  # fmt: skip
    merge(kb, pack(theirs, tmp_path / "first"))
    put(
        theirs,
        "奈良市の仕様書では一次回答率は 45% 以上とする",
        about=["自治体"],
        distinct_from=["c1"],
    )

    assert counts(merge(kb, pack(theirs, tmp_path / "second"))) == (1, 1, 0, 0)


def test_similar_claim_of_the_destination_stops_a_merge_even_among_many(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """元の中に似た主張が上限より多くても、足す先だけにある似た主張に当たれば足さない（ADR 0030）。"""

    def text(number: int) -> str:
        return f"project{number} の本番は acme 9 に据え置き、更新は 2030 年まで待つ"

    count = MAX_ITEMS + 2
    for n in range(1, count + 1):
        put(
            theirs,
            text(n),
            about=[TOWN if n == 1 else "自治体"],
            distinct_from=[f"c{i}" for i in range(max(1, n - MAX_ITEMS), n)],
        )
    put(kb, "無関係な主張")
    first = merge(kb, pack(theirs, tmp_path / "first"))
    put(kb, text(90), distinct_from=[f"c{i}" for i in range(2, MAX_ITEMS + 2)])
    put(
        theirs,
        text(count + 1),
        about=["自治体"],
        distinct_from=[f"c{i}" for i in range(1, MAX_ITEMS + 1)],
    )

    second = merge(kb, pack(theirs, tmp_path / "second"))

    assert counts(first) == (count, 0, 0, 0)
    assert counts(second) == (0, count, 0, 1)
    assert "similar_exists" in second.refused[0]
    # 並ぶのは、足せない原因になった、足す先だけにある主張だけ
    shown = re.findall(r"^c\d+ .*", second.refused[0], re.MULTILINE)
    assert shown == [f"c{count + 2} [事実] {text(90)}"]


def test_new_entities_and_lost_citations_and_bases_are_told(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    note(theirs, "まとめ", "まとめの本文の一行です")
    cite = {"locator": "doc:d1", "quote": "まとめの本文の一行です"}
    kept = {"locator": "person:山田", "quote": "山田さんから聞いた"}
    put(theirs, "京都は紅葉が有名", about=[OTHER])
    put(
        theirs,
        "人にも聞いた内容",
        about=[TOWN],
        sources=[cite, kept],
        based_on=[{"claim": "c1", "effect": "旅の話"}],
    )
    put(theirs, "住民票は郵送でも取れる", about=["自治体"], sources=[cite, kept])
    folder = pack(theirs, tmp_path / "p")
    (folder / "docs" / "d1.md").unlink()

    result = merge(kb, folder)

    assert result.entities == ["自治体"]
    assert result.dropped == [
        "元の c2 [事実] 人にも聞いた内容\n  引用: doc:d1",
        "元の c3 [事実] 住民票は郵送でも取れる\n  引用: doc:d1",
    ]


def test_same_text_in_another_scope_is_another_claim(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    put(kb, NINE, scope="work")
    seed(theirs)

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)


def test_given_original_does_not_cover_a_fetched_one(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    original(kb, URL, "足す先でサーバーが取った本文", "2026-11-10T00:00:00Z")
    theirs.docs.create(
        kind="source",
        title="ページ",
        origin=URL,
        via="given",
        at="2026-11-20T00:00:00Z",
        body=QUOTE,
    )
    put(
        theirs,
        "窓口は朝から",
        about=[TOWN],
        sources=[{"locator": URL, "quote": QUOTE, "at": "2026-11-20"}],
    )

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == ["足す先でサーバーが取った本文"]


def test_error_pages_from_a_reader_are_neither_placed_nor_counted(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """変換サービスが返したエラーページは、足す先でも足す元でも、取れた原文に数えない（ADR 0026）。"""
    original(kb, URL, ERROR_PAGE, "2026-11-10T00:00:00Z", via="reader")
    original(theirs, URL, QUOTE, "2026-11-20T00:00:00Z", via="given")
    original(theirs, URL, ERROR_PAGE, "2026-11-21T00:00:00Z", via="reader")
    put(
        theirs,
        "窓口は朝から",
        about=[TOWN],
        sources=[{"locator": URL, "quote": QUOTE, "at": "2026-11-20"}],
    )

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == [QUOTE, ERROR_PAGE]


def test_given_original_is_not_placed_where_a_fetched_one_was_purged(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    gone = DocMeta(
        5, "source", "ページ", URL, "direct", "2026-11-10T00:00:00Z", "2026-11-10T00:00:00Z"
    )
    kb.store.purge([], [gone], at="2026-11-15T00:00:00Z", proposal=None, reason="引かれていない")
    theirs.docs.create(
        kind="source",
        title="ページ",
        origin=URL,
        via="given",
        at="2026-11-20T00:00:00Z",
        body=QUOTE,
    )
    put(
        theirs,
        "窓口は朝から",
        about=[TOWN],
        sources=[{"locator": URL, "quote": QUOTE, "at": "2026-11-20"}],
    )

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert kb.docs.by_origin(URL) == []


@pytest.mark.parametrize("purged", [False, True], ids=["placed", "purged"])
def test_given_original_cited_by_number_is_matched_by_its_cleaned_origin(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path, purged: bool
) -> None:
    """前の版の番号での引用でも、手で直してそろっていない取得元を、そろえて照らす。"""
    if purged:
        gone = DocMeta(
            5, "source", "ページ", URL, "direct", "2026-11-10T00:00:00Z", "2026-11-10T00:00:00Z"
        )
        kb.store.purge(
            [], [gone], at="2026-11-15T00:00:00Z", proposal=None, reason="引かれていない"
        )
    theirs.docs.create(
        kind="source",
        title="ページ",
        origin="https://EXAMPLE.com/city/",
        via="given",
        at="2026-11-20T00:00:00Z",
        body=QUOTE,
    )
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    rows = (folder / "sources.jsonl").read_text(encoding="utf-8")
    (folder / "sources.jsonl").write_text(rows.replace("docs/handbook.md", "doc:d1"), "utf-8")

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert places(kb, NINE) == {URL}
    if purged:
        # サーバーが取れた原文を消した URL には、渡された原文を置かない
        assert doc_files(home) == []
    else:
        # 置く原文の取得元も、出所と同じ形にそろえる
        (number,) = kb.docs.by_origin(URL)
        assert (doc_files(home), kb.docs.body(number)) == ([f"d{number}.md"], QUOTE)


def test_given_documents_are_listed_before_sharing(
    kb: KnowledgeBase, home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert kb.write_doc(
        CALLER, "会議の文字起こし", "会議で決まった内容の一行", "会議 2026-11-20"
    ).ok
    cite = {"locator": "doc:d1", "quote": "会議で決まった内容の一行"}
    put(kb, "会議で決まった", about=[TOWN], sources=[cite])
    note(kb, "調べたまとめ", "まとめの本文の一行です")
    put(kb, "まとめの主張", about=["自治体"], sources=[{"locator": "doc:d2", "quote": "まとめの本文の一行です"}])  # fmt: skip
    kb.close()

    assert main(["export", str(tmp_path / "out"), "--about", "自治体"]) == 0
    err = capsys.readouterr().err
    assert "会議の文字起こし（会議 2026-11-20）" in err
    assert "調べたまとめ（まとめ）" in err
    assert home.docs.is_dir()


def test_export_about_cannot_be_combined_with_calls(
    home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main(["export", str(tmp_path / "x"), "--calls", "--about", "自治体"])
    assert "not allowed" in capsys.readouterr().err


def test_refused_claim_leaves_no_document(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    put(kb, "奈良市の仕様書では一次回答率は 40% 以上とする")
    original(theirs, URL, QUOTE)
    page = {"locator": URL, "quote": QUOTE}
    put(theirs, "奈良市の仕様書では一次回答率は 45% 以上とする", about=[TOWN], sources=[page])

    assert len(merge(kb, pack(theirs, tmp_path / "p")).refused) == 1
    assert doc_files(home) == []


def test_locators_of_old_versions_are_added(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """前の版は、スキームの無い URL も出所に書けた。"""
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    rows = (folder / "sources.jsonl").read_text(encoding="utf-8")
    (folder / "sources.jsonl").write_text(rows.replace("docs/handbook.md", "example.com/park"), "utf-8")  # fmt: skip

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert places(kb, NINE) == {"example.com/park"}


@pytest.mark.parametrize(
    "content",
    [b'{"id": 1, "text": "\xe5\xb8', b"[" * 100_000, b'{"id":1,"kind":"fact","text":"\\ud800"}'],
    ids=["cut", "deep", "surrogate"],
)
def test_unreadable_pack_is_refused_without_a_traceback(
    content: bytes,
    theirs: KnowledgeBase,
    home: Home,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    (folder / "claims.jsonl").write_bytes(content)

    assert main(["merge", str(folder)]) == 1
    assert "足すのをやめた" in capsys.readouterr().err
    assert not home.store.exists()


def test_lone_surrogate_changes_nothing(
    theirs: KnowledgeBase, home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    text = (folder / "claims.jsonl").read_text(encoding="utf-8")
    (folder / "claims.jsonl").write_text(text.replace("九時", "\\ud800"), encoding="utf-8")

    assert main(["merge", str(folder)]) == 1
    assert "書き出しを読めない" in capsys.readouterr().err
    assert not home.store.exists()


def test_filtered_export_to_a_file_is_refused(
    kb: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(kb)
    (tmp_path / "file").write_text("ファイル", encoding="utf-8")

    assert main(["export", str(tmp_path / "file"), "--about", "自治体"]) == 1
    assert "に書き出せない" in capsys.readouterr().err


def test_note_cited_by_two_claims_is_placed_once(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    note(theirs, "まとめ", "まとめの本文の一行です")
    cite = {"locator": "doc:d1", "quote": "まとめの本文の一行です"}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[cite])
    put(theirs, "住民票は郵送でも取れる", about=["自治体"], sources=[cite])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (2, 0, 0, 0)
    assert doc_files(home) == ["d1.md"]
    assert places(kb, "窓口は朝から") == places(kb, "住民票は郵送でも取れる") == {"doc:d1"}


def test_unreadable_original_is_skipped(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    original(theirs, URL, QUOTE)
    put(theirs, "窓口は朝から", about=[TOWN], sources=[{"locator": URL, "quote": QUOTE}])
    folder = pack(theirs, tmp_path / "p")
    head = (folder / "docs" / "d1.md").read_bytes().split(b"\n")[0]
    (folder / "docs" / "d1.md").write_bytes(head + b"\n\xff\xfe")

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert doc_files(home) == []


def test_url_original_cited_by_number_becomes_the_url(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """前の版では、URL の原文を番号（doc:d1）でも引けた。"""
    original(theirs, URL, QUOTE)
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    rows = (folder / "sources.jsonl").read_text(encoding="utf-8")
    (folder / "sources.jsonl").write_text(rows.replace("docs/handbook.md", "doc:d1"), "utf-8")

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert places(kb, NINE) == {URL}
    assert kb.docs.by_origin(URL) == [1]


def everything(kb: KnowledgeBase) -> list[object]:
    """足す先に前からあるものを全部並べる。"""
    snapshot = kb.store.snapshot(with_calls=False)
    return [*snapshot.claims, *snapshot.entities, *snapshot.sources]


@pytest.mark.parametrize(
    ("change", "word"),
    [
        (
            lambda kb: replace(kb, "c1", HALF, "変わった", "2026-11-20"),
            "新しい版になった（変わった）",
        ),
        (lambda kb: kb.retire(CALLER, "c1", "庁舎が閉じた", valid_to="2026-11-20"), "元では閉じた"),
    ],
    ids=["replaced", "retired"],
)
def test_changes_in_the_source_are_told_but_the_destination_is_left_alone(
    change: Callable[[KnowledgeBase], object],
    word: str,
    kb: KnowledgeBase,
    theirs: KnowledgeBase,
    tmp_path: Path,
) -> None:
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    before = everything(kb)
    change(theirs)
    folder = pack(theirs, tmp_path / "second")

    result = merge(kb, folder)

    assert counts(result) == (0, 0, 1, 0)
    assert word in result.changed[0]
    assert "足す先の c1" in result.changed[0]
    assert everything(kb) == before
    # もう一度流しても、同じものを挙げるだけ
    assert counts(merge(kb, folder)) == (0, 0, 1, 0)
    assert everything(kb) == before


def test_claim_with_a_changed_ancestor_is_not_added_beside_it(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """前の版が足す先にあるのに新しい版を足すと、新旧が両方有効になる。"""
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    replace(theirs, "c1", HALF, "1 回目", "2026-11-10")
    replace(theirs, "c2", EIGHT, "2 回目", "2026-11-20")

    result = merge(kb, pack(theirs, tmp_path / "second"))

    assert (result.added, list(open_claims(kb))) == (0, [NINE])
    assert "前の版のまま" in result.changed[0]


def test_claim_closed_in_the_destination_is_not_brought_back(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    merge(kb, folder)
    assert kb.retire(CALLER, "c1", "うちでは使わない").ok
    before = everything(kb)

    assert counts(merge(kb, folder)) == (0, 0, 1, 0)
    assert "足す先で閉じてある" in merge(kb, folder).changed[0]
    replace(theirs, "c1", HALF, "変わった", "2026-11-20")
    result = merge(kb, pack(theirs, tmp_path / "second"))

    assert counts(result) == (0, 0, 1, 0)
    assert everything(kb) == before


def test_claims_closed_on_both_sides_are_not_mentioned(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    assert theirs.retire(CALLER, "c1", "庁舎が閉じた", valid_to="2026-11-20").ok
    assert kb.retire(CALLER, "c1", "うちでも閉じた", valid_to="2026-11-20").ok

    assert counts(merge(kb, pack(theirs, tmp_path / "second"))) == (0, 0, 0, 0)


def test_claim_remembered_again_in_the_source_is_the_same(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    assert theirs.retire(CALLER, "c1", "まちがえてやめた", valid_to="2026-11-20").ok
    put(theirs, NINE, about=["自治体"], valid_from="2026-11-21")

    assert counts(merge(kb, pack(theirs, tmp_path / "second"))) == (0, 1, 0, 0)


def test_replacement_is_added_when_the_old_text_is_open_again_elsewhere(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """元で A を B に置き換え、あとで別に A を覚え直した。足す先には A がある。"""
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    replace(theirs, "c1", "市役所は平日だけ開いている", "言い換え", "2026-11-10")
    put(theirs, NINE, about=["自治体"], valid_from="2026-11-20")

    result = merge(kb, pack(theirs, tmp_path / "second"))

    assert counts(result) == (1, 1, 0, 0)
    assert sorted(open_claims(kb)) == sorted([NINE, "市役所は平日だけ開いている"])


def test_merging_back_and_forth_settles(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """2 台の間を行き来しても、2 回目からは増えない。"""
    seed(theirs)
    put(kb, "窓口は朝から", about=[TOWN])
    merge(kb, pack(theirs, tmp_path / "a"))
    merge(theirs, pack(kb, tmp_path / "b"))
    both = {NINE, "窓口は朝から"}
    assert set(open_claims(kb)) == set(open_claims(theirs)) == both

    assert counts(merge(kb, pack(theirs, tmp_path / "c"))) == (0, 2, 0, 0)
    assert counts(merge(theirs, pack(kb, tmp_path / "d"))) == (0, 2, 0, 0)


def test_two_sources_merged_in_turn_do_not_add_anything(
    kb: KnowledgeBase, theirs: KnowledgeBase, clock: FakeClock, tmp_path: Path
) -> None:
    """片方では閉じた主張が、もう片方では有効。交互に足しても増えない。"""
    third = open_knowledge_base(Home(tmp_path / "third"), clock)
    try:
        seed(theirs)
        seed(third)
        one = pack(theirs, tmp_path / "one")
        merge(kb, one)
        assert third.retire(CALLER, "c1", "うちではやめた").ok
        two = pack(third, tmp_path / "two")
        before = everything(kb)
        for folder in (two, one, two, one):
            merge(kb, folder)
        assert everything(kb) == before
    finally:
        third.close()


def test_basis_is_not_tied_to_an_older_version(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """足す先にある前の版に、元の新しい版を根拠にした主張の根拠をつながない。"""
    put(kb, NINE, valid_from="2026-11-01")
    seed(theirs)
    replace(theirs, "c1", "受付は午前だけ", "変わった", "2026-11-20")
    put(
        theirs,
        "申請は朝のうちに行く",
        kind="decision",
        recheck_days=None,
        about=["自治体"],
        based_on=[{"claim": "c2", "effect": "受付の時間から"}],
    )

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (1, 0, 1, 0)
    assert "根拠: 元の c2" in result.dropped[0]
    assert open_claims(kb)["申請は朝のうちに行く"].based_on == ()


def test_more_than_twenty_citations_are_refused_not_half_added(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    for number in range(20):
        source = {"locator": f"person:聞いた人{number}", "quote": f"{number} 人目から聞いた内容"}
        assert theirs.recheck(CALLER, "c1", source).ok

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (0, 0, 0, 1)
    assert "too_long" in result.refused[0]
    assert claim_count(kb) == 0


def test_export_to_an_unwritable_place_is_refused(
    kb: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(kb)
    (tmp_path / "locked").write_text("ファイル", encoding="utf-8")

    assert main(["export", str(tmp_path / "locked" / "out")]) == 1
    assert "に書き出せない" in capsys.readouterr().err


def test_refused_claim_with_many_citations_leaves_no_document(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    original(theirs, URL, QUOTE)
    put(theirs, NINE, about=[TOWN], sources=[{"locator": URL, "quote": QUOTE}])
    for number in range(20):
        source = {"locator": f"person:聞いた人{number}", "quote": f"{number} 人目から聞いた内容"}
        assert theirs.recheck(CALLER, "c1", source).ok

    assert len(merge(kb, pack(theirs, tmp_path / "p")).refused) == 1
    assert doc_files(home) == []


def test_older_fetched_original_is_not_placed_over_a_newer_given_one(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    kb.docs.create(
        kind="source",
        title="ページ",
        origin=URL,
        via="given",
        at="2026-11-24T00:00:00Z",
        body="渡された本文の一行です",
    )
    original(theirs, URL, QUOTE, "2026-11-20T00:00:00Z")
    page = {"locator": URL, "quote": QUOTE, "at": "2026-11-20"}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[page])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == ["渡された本文の一行です"]


def test_claim_similar_to_one_closed_in_the_source_is_refused(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    put(kb, "奈良市の仕様書では一次回答率は 40% 以上とする")
    put(theirs, "奈良市の仕様書では一次回答率は 40% 以上とする", about=[TOWN])
    assert theirs.retire(CALLER, "c1", "やめた").ok
    put(theirs, "奈良市の仕様書では一次回答率は 45% 以上とする", about=["自治体"])

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (0, 0, 1, 1)
    assert "similar_exists" in result.refused[0]


def test_both_versions_open_in_the_destination_are_told(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    put(kb, HALF, distinct_from=["c1"])
    replace(theirs, "c1", HALF, "変わった", "2026-11-20")

    result = merge(kb, pack(theirs, tmp_path / "second"))

    assert counts(result) == (0, 1, 1, 0)
    assert "足す先の c1 は前の版のまま" in result.changed[0]


def test_changes_say_why(kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path) -> None:
    seed(theirs)
    merge(kb, pack(theirs, tmp_path / "first"))
    assert theirs.retire(CALLER, "c1", "庁舎が閉じた", valid_to="2026-11-20").ok

    (line,) = merge(kb, pack(theirs, tmp_path / "second")).changed
    assert "庁舎が閉じた、2026-11-20" in line
    assert NINE in line


def test_claim_moved_to_another_topic_is_not_told_as_closed(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """元で、本文は同じまま対象だけを付け替えた。元の話題の書き出しで「閉じた」と言わない。"""
    put(theirs, NINE, about=[OTHER], valid_from="2026-11-01")
    put(kb, "別の主張", about=[OTHER])
    put(kb, NINE, valid_from="2026-11-01")
    replace(theirs, "c1", NINE, "話題を付け替えた", "2026-11-20", about=[TOWN])

    assert counts(merge(kb, pack(theirs, tmp_path / "p", "旅行"))) == (0, 0, 0, 0)


def test_reasons_left_out_by_the_selection_are_counted(
    kb: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(kb, "京都は紅葉が有名", about=[OTHER])
    put(
        kb,
        "申請は朝のうちに行く",
        kind="decision",
        recheck_days=None,
        about=[TOWN],
        based_on=[{"claim": "c1", "effect": "旅の話"}],
    )
    kb.close()

    assert main(["export", str(tmp_path / "out"), "--about", "自治体"]) == 0
    assert "選ばなかった主張を指す根拠 1 件は外した" in capsys.readouterr().err


def test_control_characters_are_removed_from_the_report(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(kb, "奈良市の仕様書では一次回答率は 40% 以上とする")
    kb.close()
    put(theirs, "奈良市の仕様書では\x1b[2J一次回答率は 45% 以上とする", about=[TOWN])
    folder = pack(theirs, tmp_path / "p")

    main(["merge", str(folder)])
    err = capsys.readouterr().err
    assert "similar_exists" in err
    assert "\x1b" not in err


def test_claim_in_another_scope_is_added_to_that_scope(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    put(theirs, NINE, about=[TOWN], scope="work")
    folder = pack(theirs, tmp_path / "p")

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert open_claims(kb)[NINE].scope == "work"
    assert counts(merge(kb, folder)) == (0, 1, 0, 0)


def test_claim_with_an_empty_scope_is_the_same_as_a_common_one(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """範囲の空の行は、足す先では common の主張と同じものとして見る（remember と同じ見方）。"""
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    merge(kb, folder)
    rows = (folder / "claims.jsonl").read_text(encoding="utf-8")
    (folder / "claims.jsonl").write_text(rows.replace('"scope":"common"', '"scope":""'), "utf-8")

    assert counts(merge(kb, folder)) == (0, 1, 0, 0)


def test_note_is_placed_for_a_claim_with_twenty_citations(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """1 回に渡せる上限ちょうどの出所なら、まとめを置いて番号を書き換える。"""
    for title in ("先にある 1", "先にある 2"):
        note(kb, title, "足す先の本文の一行です")
    note(theirs, "調べたまとめ", "元のまとめの本文の一行")
    put(theirs, NINE, about=[TOWN], sources=[{"locator": "doc:d1", "quote": "元のまとめの本文の一行"}])  # fmt: skip
    for number in range(19):
        source = {"locator": f"person:聞いた人{number}", "quote": f"{number} 人目から聞いた内容"}
        assert theirs.recheck(CALLER, "c1", source).ok

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert len(open_claims(kb)[NINE].cites) == 20
    assert "doc:d3" in places(kb, NINE)
    assert kb.docs.body(3) == "元のまとめの本文の一行"


def test_claim_exactly_as_similar_as_the_limit_leaves_no_document(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    """似ている度合いがちょうど境（0.6）の主張も断られるので、文書を置かない。"""
    put(kb, "奈良市の窓口は朝に開く")
    note(theirs, "まとめ", "窓口の時刻を調べたまとめ")
    cite = {"locator": "doc:d1", "quote": "窓口の時刻を調べたまとめ"}
    put(theirs, "奈良市の窓口は夜も閉鎖", about=[TOWN], sources=[cite])

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (0, 0, 0, 1)
    assert "similar_exists" in result.refused[0]
    assert doc_files(home) == []


def test_note_with_the_same_title_or_the_same_body_is_not_reused(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """使い回すのは、種類・題・本文がそろった文書だけ。"""
    note(kb, "まとめ", "足す先のまとめの本文の一行")
    note(kb, "別の題", "元のまとめの本文の一行")
    note(theirs, "まとめ", "元のまとめの本文の一行")
    cite = {"locator": "doc:d1", "quote": "元のまとめの本文の一行"}
    put(theirs, "まとめの主張", about=[TOWN], sources=[cite])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert places(kb, "まとめの主張") == {"doc:d3"}
    assert kb.docs.body(3) == "元のまとめの本文の一行"


def test_given_document_that_is_not_a_url_is_placed_once(
    kb: KnowledgeBase, theirs: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    assert theirs.write_doc(CALLER, "会議の文字起こし", "会議で決まった内容の一行", "会議 2026-11-20").ok  # fmt: skip
    cite = {"locator": "doc:d1", "quote": "会議で決まった内容の一行"}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[cite])
    folder = pack(theirs, tmp_path / "p")
    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    put(theirs, "住民票は郵送でも取れる", about=["自治体"], sources=[cite])

    assert counts(merge(kb, pack(theirs, tmp_path / "q"))) == (1, 1, 0, 0)
    assert doc_files(home) == ["d1.md"]
    assert places(kb, "住民票は郵送でも取れる") == {"doc:d1"}


@pytest.mark.parametrize(
    ("checked", "body"),
    [
        ("2026-11-10T00:00:00Z", "元にある別の本文の一行"),
        ("2026-11-20T00:00:00Z", "足す先にある本文の一行"),
    ],
    ids=["same-time-other-body", "newer-same-body"],
)
def test_original_that_is_not_newer_and_different_is_not_placed(
    checked: str, body: str, kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """足す先の最新の原文と同じ日時か、本文が同じなら置かない（置くと前からの引用に印が付く）。"""
    original(kb, URL, "足す先にある本文の一行", "2026-11-10T00:00:00Z")
    put(kb, NINE, sources=[{"locator": URL, "quote": "足す先にある本文の一行", "at": "2026-11-10"}])
    original(theirs, URL, body, checked)
    page = {"locator": URL, "quote": body, "at": checked[:10]}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[page])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == ["足す先にある本文の一行"]


def test_newer_original_is_placed_after_ones_that_are_skipped(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """古い順に見て、読めない・渡された・足す先より古い原文を飛ばしても、そのあとの新しい原文は置く。"""
    original(kb, URL, "足す先にある本文の一行", "2026-11-10T00:00:00Z")
    original(theirs, URL, "読めなくなる本文の一行", "2026-11-05T00:00:00Z")
    theirs.docs.create(
        kind="source",
        title="ページ",
        origin=URL,
        via="given",
        at="2026-11-06T00:00:00Z",
        body="渡された本文の一行",
    )
    original(theirs, URL, "足す先より古い本文の一行", "2026-11-08T00:00:00Z")
    original(theirs, URL, "元にある新しい本文の一行", "2026-11-20T00:00:00Z")
    page = {"locator": URL, "quote": "元にある新しい本文の一行", "at": "2026-11-20"}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[page])
    folder = pack(theirs, tmp_path / "p")
    head = (folder / "docs" / "d1.md").read_bytes().split(b"\n")[0]
    (folder / "docs" / "d1.md").write_bytes(head + b"\n\xff\xfe")

    assert counts(merge(kb, folder)) == (1, 0, 0, 0)
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == [
        "元にある新しい本文の一行",
        "足す先にある本文の一行",
    ]


def test_newer_given_original_is_placed_over_an_older_given_one(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    """足す先にもサーバーが取った原文が無ければ、渡された原文どうしは新しいほうを置く。"""
    for side, at, body in (
        (kb, "2026-11-10", "足す先に渡された本文"),
        (theirs, "2026-11-20", QUOTE),
    ):
        side.docs.create(
            kind="source", title="ページ", origin=URL, via="given", at=f"{at}T00:00:00Z", body=body
        )
    page = {"locator": URL, "quote": QUOTE, "at": "2026-11-20"}
    put(theirs, "窓口は朝から", about=[TOWN], sources=[page])

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (1, 0, 0, 0)
    assert [kb.docs.body(n) for n in kb.docs.by_origin(URL)] == [QUOTE, "足す先に渡された本文"]


def test_filtered_export_accepts_an_empty_folder(
    kb: KnowledgeBase, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(kb)
    kb.close()
    (tmp_path / "empty").mkdir()

    assert main(["export", str(tmp_path / "empty"), "--about", "自治体"]) == 0
    assert [c.text for c in read_snapshot(tmp_path / "empty").claims] == [NINE]


def test_filtered_export_skips_a_note_whose_file_is_gone(
    kb: KnowledgeBase, home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    note(kb, "まとめ", "まとめの本文の一行です")
    put(kb, "まとめの主張", about=[TOWN], sources=[{"locator": "doc:d1", "quote": "まとめの本文の一行です"}])  # fmt: skip
    kb.close()
    (home.docs / "d1.md").unlink()

    assert main(["export", str(tmp_path / "out"), "--about", "自治体"]) == 0
    assert list((tmp_path / "out" / "docs").iterdir()) == []
    assert "文書 0 本" in capsys.readouterr().err


def test_merge_command_embeds_with_the_configured_model(
    theirs: KnowledgeBase, home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(theirs)
    folder = pack(theirs, tmp_path / "p")
    loaded: list[tuple[str, Path]] = []

    def load(name: str, cache: Path) -> FakeEmbedder:
        loaded.append((name, cache))
        return FakeEmbedder(name)

    monkeypatch.setattr(cli, "FastEmbedder", load)
    monkeypatch.setenv("RELKB_EMBED_MODEL", "fake-a")

    assert main(["merge", str(folder)]) == 0
    assert loaded == [("fake-a", home.root / "models")]
    # 足した主張は、設定したモデルで埋め込んである
    assert read(home) == ("fake-a", {})


def test_every_changed_claim_in_the_source_is_told(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    put(theirs, "図書館は月曜日が休館日になっている", about=["自治体"], valid_from="2026-11-01")
    merge(kb, pack(theirs, tmp_path / "first"))
    replace(theirs, "c1", HALF, "変わった", "2026-11-20")
    replace(theirs, "c2", "図書館は火曜日が休館日になっている", "変わった", "2026-11-20")

    result = merge(kb, pack(theirs, tmp_path / "second"))

    assert counts(result) == (0, 0, 2, 0)
    assert [("足す先の c1" in line, "足す先の c2" in line) for line in result.changed] == [
        (True, False),
        (False, True),
    ]


def test_dates_are_checked_against_the_destination_clock(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path, clock: FakeClock
) -> None:
    """未来の日付かどうかは、足す先の時計の今日で決める（本物の今日ではない）。"""
    clock.now = datetime(2099, 1, 10, 12, 0, tzinfo=UTC)
    put(theirs, NINE, about=[TOWN], valid_from="2099-01-05")

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert (counts(result), list(open_claims(kb))) == ((1, 0, 0, 0), [NINE])


def infer(kb: KnowledgeBase, text: str, basis: str, about: object) -> None:
    """推論を覚える（根拠は 1 件）。"""
    put(kb, text, kind="inference", about=[about], based_on=[{"claim": basis, "effect": "前提"}])


def test_inference_whose_basis_is_closed_in_the_source_is_told_in_merge_words(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)  # c1
    infer(theirs, "九時に着けば間に合う", "c1", "自治体")  # c2
    infer(theirs, "朝の会議は十時からにする", "c2", "自治体")  # c3
    replace(theirs, "c1", HALF, "変わった", "2026-11-20")  # c4

    result = merge(kb, pack(theirs, tmp_path / "p"))

    assert counts(result) == (1, 0, 0, 2)
    assert "元の c1 は元で閉じている（元の c4 に置き換え）" in result.refused[0]
    assert "元の c2 を足す先に足せていない" in result.refused[1]
    assert "remember" not in "".join(result.refused)
    assert list(open_claims(kb)) == [HALF]


def test_inference_is_added_with_its_basis_renumbered(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    infer(theirs, "九時に着けば間に合う", "c1", "自治体")
    infer(theirs, "朝の会議は十時からにする", "c2", "自治体")

    assert counts(merge(kb, pack(theirs, tmp_path / "p"))) == (3, 0, 0, 0)
    claims = open_claims(kb)
    assert [b.claim for b in claims["九時に着けば間に合う"].based_on] == [claims[NINE].id]
    assert [b.claim for b in claims["朝の会議は十時からにする"].based_on] == [
        claims["九時に着けば間に合う"].id
    ]


def test_select_leaves_out_inferences_whose_bases_are_not_selected(theirs: KnowledgeBase) -> None:
    put(theirs, "京都は紅葉が有名", about=[OTHER])  # c1
    seed(theirs)  # c2
    infer(theirs, "紅葉の時期は窓口が混む", "c1", "自治体")  # c3（根拠はほかの話題だけ）
    infer(theirs, "混む日は九時前に並ぶ", "c3", "自治体")  # c4（根拠の推論が外れる）
    put(
        theirs,
        "九時に着けば紅葉の前に用が済む",
        kind="inference",
        about=["自治体"],
        based_on=[{"claim": "c1", "effect": "紅葉"}, {"claim": "c2", "effect": "時刻"}],
    )  # c5（根拠のひとつは選んだ話題）
    snapshot = theirs.store.snapshot(with_calls=False)

    chosen = select(snapshot, ["自治体"])

    assert [c.id for c in chosen.claims] == [2, 5]
    assert [b.claim for b in chosen.claims[1].based_on] == [2]
    assert [(c.id, [b.id for b in bases]) for c, bases in left_out(snapshot, ["自治体"])] == [
        (3, [1]),
        (4, [3]),
    ]


def test_export_tells_which_inferences_were_left_out_and_merge_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = Home(tmp_path / "source")
    kb = open_knowledge_base(source, clock)
    put(kb, "京都は紅葉が有名", about=[OTHER])
    seed(kb)
    infer(kb, "紅葉の時期は窓口が混む", "c1", "自治体")
    put(kb, "十二月は雪が降る")  # c4（対象が無い）
    infer(kb, "雪の日は電話で済ませる", "c4", "自治体")
    kb.close()
    folder = tmp_path / "out"
    monkeypatch.setenv("RELKB_HOME", str(source.root))
    capsys.readouterr()

    assert main(["export", str(folder), "--about", "自治体"]) == 0
    err = capsys.readouterr().err
    assert "根拠が書き出しに入らない推論は外した" in err
    assert "c3 [推論] 紅葉の時期は窓口が混む" in err
    assert "根拠: c1（対象: 旅行）" in err
    assert "c5 [推論] 雪の日は電話で済ませる" in err
    assert "根拠: c4（対象: なし）" in err
    assert "根拠の対象も --about に足すと、一緒に書き出せる" in err

    monkeypatch.setenv("RELKB_HOME", str(tmp_path / "dest"))
    assert main(["merge", str(folder)]) == 0
    assert "足した 1 件" in capsys.readouterr().err


def test_inference_whose_basis_was_retired_names_no_replacement(
    kb: KnowledgeBase, theirs: KnowledgeBase, tmp_path: Path
) -> None:
    seed(theirs)
    infer(theirs, "九時に着けば間に合う", "c1", "自治体")
    theirs.retire(CALLER, "c1", "窓口がなくなった")

    (refused,) = merge(kb, pack(theirs, tmp_path / "p")).refused

    assert "（元の c1 は元で閉じている）。" in refused


def test_unknown_name_without_a_near_entity_says_only_that(theirs: KnowledgeBase) -> None:
    seed(theirs)

    with pytest.raises(UnknownEntityError) as error:
        select(theirs.store.snapshot(with_calls=False), ["宇宙"])

    assert str(error.value) == "宇宙 という対象は無い"
