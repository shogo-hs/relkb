"""消した主張と文書の痕跡（ADR 0038）。消す口はまだ無いので、保存先の purge を直に呼ぶ。"""

import json
import shutil
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.home import (
    Home,
    KnowledgeBase,
    StoreBehindError,
    _exported_counts,
    open_knowledge_base,
)
from relkb.adapters.inbound.cli import main
from relkb.adapters.outbound.kb_folder import read_snapshot, write_snapshot
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.application.use_cases.documents import fetched_gone
from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import Snapshot, Tombstone
from relkb.domain.services.rules import snapshot_problems
from relkb.ports.outbound.store import NotPurgeableError

from .conftest import CALLER, SOURCE, FakeClock, content, fact, ids, original, reason
from .test_embeddings import FakeEmbedder

URL = "https://example.com/page"
AT = "2026-12-20T07:00:00Z"
QUOTE = "天気は一日じゅう晴れて風も弱い"
BASIS = {"claim": "c1", "effect": "前提"}


def purge(kb: KnowledgeBase, claims: list[int], docs: list[DocMeta] = []) -> list[Tombstone]:  # noqa: B006
    return kb.store.purge(claims, docs, at=AT, proposal=3, reason="間違って登録した")


def seeded(kb: KnowledgeBase) -> None:
    """主張を 2 件覚え、番号の大きい c2 を閉じる。"""
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん")).ok
    assert kb.remember(CALLER, fact("天気は晴れ")).ok
    assert kb.retire(CALLER, "c2", "天気は覚えない").ok


def test_purging_the_newest_claim_keeps_its_number_and_the_counts(kb: KnowledgeBase) -> None:
    seeded(kb)
    before = kb.store.counts()

    made = purge(kb, [2])

    assert made == [
        Tombstone("claim", 2, AT, 3, "間違って登録した", "2026-11-25T12:00:00Z", 1, None, None)
    ]
    assert kb.store.tombstones() == made
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]
    # 減ることの無い 3 つの数は変わらず、痕跡の件数だけ増える
    assert kb.store.counts() == (*before[:3], before[3] + 1)
    assert kb.remember(CALLER, fact("大阪の担当は鈴木さん")).text.splitlines()[0] == "c3 を覚えた"


def test_a_purged_claim_is_found_by_no_search(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock, FakeEmbedder())
    try:
        assert kb.remember(CALLER, fact("犬の散歩は朝に行く")).ok
        assert kb.remember(CALLER, fact("犬の餌は夜にあげる")).ok
        assert kb.retire(CALLER, "c1", "もう飼っていない").ok
        assert set(kb.store.search_text(["散歩"], 10)) == {1}
        assert set(kb.store.search_vector([1.0, 0.0, 0.0, 0.0], 10)) == {1, 2}

        purge(kb, [1])

        assert kb.store.search_text(["散歩"], 10) == []
        assert kb.store.search_vector([1.0, 0.0, 0.0, 0.0], 10) == [2]
        assert ids(kb.search(CALLER, "犬").text) == ["c2"]
    finally:
        kb.close()


def test_history_of_a_purged_claim_tells_only_when_and_why(kb: KnowledgeBase) -> None:
    seeded(kb)
    purge(kb, [2])

    shown = kb.history(CALLER, "c2")

    assert shown.ok
    assert content(shown.text) == [f"c2 は {AT} に取り消した（理由: 間違って登録した、提案 x3）"]
    assert "天気" not in shown.text
    assert reason(kb.history(CALLER, "c9")) == "rejected: not_found"


def test_an_open_or_missing_claim_is_not_purged_and_nothing_changes(kb: KnowledgeBase) -> None:
    seeded(kb)
    before = kb.store.snapshot(with_calls=True)

    for claims in ([1], [2, 9]):
        with pytest.raises(NotPurgeableError, match=f"c{claims[-1]}"):
            purge(kb, claims, [DocMeta(1, "source", "ページ", URL, "direct", AT, AT)])

    assert kb.store.snapshot(with_calls=True) == before
    assert kb.store.tombstones() == []


def test_a_purged_document_number_is_not_reused_after_a_restart(
    home: Home, clock: FakeClock
) -> None:
    kb = open_knowledge_base(home, clock)
    original(kb, URL, "どの主張からも引かれていない原文")
    meta = kb.docs.meta(1)
    assert meta is not None
    assert purge(kb, [], [meta]) == [
        Tombstone("doc", 1, AT, 3, "間違って登録した", None, None, URL, "direct")
    ]
    kb.close()
    # ファイルを消すのは文書の置き場（後の PR）。原文は kb/docs/ に写しが無いので、痕跡だけが番号を守る
    (home.docs / "d1.md").unlink()

    kb = open_knowledge_base(home, clock)
    try:
        assert kb.write_doc(CALLER, "まとめ", "本文\n").ok
        assert kb.docs.meta(1) is None
        assert kb.docs.meta(2) is not None
    finally:
        kb.close()


def test_export_and_import_keep_the_tombstones(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    original(kb, URL, "どの主張からも引かれていない原文")
    meta = kb.docs.meta(1)
    assert meta is not None
    purge(kb, [2], [meta])
    kb.close()

    assert main(["export", str(tmp_path / "out")]) == 0
    lines = (tmp_path / "out" / "tombstones.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [
        {
            "kind": "claim",
            "id": 2,
            "at": AT,
            "proposal": 3,
            "reason": "間違って登録した",
            "closed_at": "2026-11-25T12:00:00Z",
            "cites": 1,
            "origin": None,
            "via": None,
        },
        {
            "kind": "doc",
            "id": 1,
            "at": AT,
            "proposal": 3,
            "reason": "間違って登録した",
            "closed_at": None,
            "cites": None,
            "origin": URL,
            "via": "direct",
        },
    ]
    # 日本語はそのまま、キーの順は固定
    assert lines[0].startswith('{"kind":"claim","id":2,"at":') and "間違って" in lines[0]
    # 起動時の書き出しにも同じものが入る
    open_knowledge_base(home, clock).close()
    assert (home.kb / "tombstones.jsonl").read_bytes() == (
        tmp_path / "out" / "tombstones.jsonl"
    ).read_bytes()

    home.store.rename(home.root / "store.old")
    # 残っていた原文のファイルは起動時に片付けた。原文は kb/docs/ に写しが無く、出所からも引かれていないので、
    # 作り直したあとは痕跡だけが d1 を守る
    assert not (home.docs / "d1.md").exists()
    assert main(["import", str(tmp_path / "out")]) == 0
    assert main(["export", str(tmp_path / "again")]) == 0
    assert (tmp_path / "again" / "tombstones.jsonl").read_bytes() == (
        tmp_path / "out" / "tombstones.jsonl"
    ).read_bytes()
    kb = open_knowledge_base(home, clock)
    try:
        assert kb.remember(CALLER, fact("大阪の担当は鈴木さん")).text.startswith("c3 を覚えた")
        assert kb.write_doc(CALLER, "まとめ", "本文\n").ok
        assert (kb.docs.meta(1), kb.docs.meta(2) is not None) == (None, True)
    finally:
        kb.close()


def test_an_export_from_before_tombstones_reads_as_none(
    kb: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    seeded(kb)
    write_snapshot(tmp_path / "out", kb.store.snapshot(with_calls=False), with_calls=False)
    (tmp_path / "out" / "tombstones.jsonl").unlink()
    (home.kb / "tombstones.jsonl").unlink()

    assert read_snapshot(tmp_path / "out") == kb.store.snapshot(with_calls=False)
    assert _exported_counts(home) == (2, 1, 2, 0)


def test_a_store_restored_from_before_a_purge_is_not_opened(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    kb.close()
    copy = home.root / "store.saved"
    shutil.copytree(home.store, copy)
    kb = open_knowledge_base(home, clock)
    purge(kb, [2])
    kb.close()
    # 保存先が書き出しより進んでいれば開き、起動時に書き出しを合わせる
    open_knowledge_base(home, clock).close()
    shutil.rmtree(home.store)
    shutil.copytree(copy, home.store)

    with pytest.raises(StoreBehindError) as raised:
        open_knowledge_base(home, clock)

    assert "主張 2 と 2・閉じた主張 1 と 1・出所の引用 2 と 2・痕跡 0 と 1。" in str(raised.value)
    RelateStore(home.store).close()


def test_an_unreadable_tombstone_line_stops_the_start(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    purge(kb, [2])
    kb.close()
    open_knowledge_base(home, clock).close()
    tombstones = home.kb / "tombstones.jsonl"
    tombstones.write_text(
        tombstones.read_text(encoding="utf-8").replace('"cites":1', '"cites":null'),
        encoding="utf-8",
    )

    with pytest.raises(StoreBehindError, match=r"tombstones.jsonl）の 1 行目が読めず"):
        open_knowledge_base(home, clock)


def test_a_lost_store_counts_as_nothing_and_is_not_opened(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    purge(kb, [2], [DocMeta(1, "note", "まとめ", "", "", AT, AT)])
    kb.close()
    open_knowledge_base(home, clock).close()
    shutil.rmtree(home.store)

    with pytest.raises(StoreBehindError) as raised:
        open_knowledge_base(home, clock)

    assert "主張 0 と 2・閉じた主張 0 と 1・出所の引用 0 と 2・痕跡 0 と 2。" in str(raised.value)
    # 書き出しに残るのが文書の痕跡 1 件だけでも、空の保存先を作って開かない（消した文書の番号を使い回さない）
    tombstones = home.kb / "tombstones.jsonl"
    lines = tombstones.read_text(encoding="utf-8").splitlines(keepends=True)
    tombstones.write_text(
        "".join(line for line in lines if json.loads(line)["kind"] == "doc"), encoding="utf-8"
    )
    (home.kb / "claims.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(StoreBehindError) as raised:
        open_knowledge_base(home, clock)

    assert "主張 0 と 0・閉じた主張 0 と 0・出所の引用 0 と 0・痕跡 0 と 1。" in str(raised.value)
    assert not home.has_store


def put_store(home: Home, saved: Path) -> None:
    """保存先を、取っておいた写しに差し替える。"""
    shutil.rmtree(home.store)
    shutil.copytree(saved, home.store)


def saved_store(home: Home, name: str) -> Path:
    """閉じた保存先を写して取っておく。"""
    copy = home.root / name
    shutil.copytree(home.store, copy)
    return copy


def test_a_purged_claim_keeps_all_its_citations_in_the_counts(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    other = {"locator": "docs/other.md", "quote": "別の資料の一文"}
    assert kb.remember(CALLER, fact("天気は晴れ", sources=[SOURCE, other])).ok
    assert kb.retire(CALLER, "c1", "天気は覚えない").ok
    assert kb.store.counts() == (1, 1, 2, 0)

    assert [t.cites for t in purge(kb, [1])] == [2]

    assert kb.store.counts() == (1, 1, 2, 1)
    kb.close()
    open_knowledge_base(home, clock).close()
    assert _exported_counts(home) == (1, 1, 2, 1)


@pytest.mark.parametrize(("kind", "claim", "doc"), [("claim", "c11", 1), ("doc", "c1", 11)])
def test_tombstones_of_one_kind_do_not_move_the_numbers_of_the_other(
    home: Home, clock: FakeClock, kind: str, claim: str, doc: int
) -> None:
    fields = (AT, 0, None, None) if kind == "claim" else (None, None, "", "")
    store = RelateStore(home.store)
    store.load(
        Snapshot((), (), (), tombstones=(Tombstone(kind, 10, AT, None, "理由", *fields),)), {}
    )
    # 引用が 0 件の主張の痕跡は、引用の数を増やさない。文書の痕跡は、痕跡の件数だけを増やす
    gone = int(kind == "claim")
    assert store.counts() == (gone, gone, 0, 1)
    store.close()

    kb = open_knowledge_base(home, clock)
    try:
        assert kb.remember(CALLER, fact("大阪の担当は鈴木さん")).text.startswith(
            f"{claim} を覚えた"
        )
        assert kb.write_doc(CALLER, "まとめ", "本文\n").ok
        assert kb.docs.meta(doc) is not None
    finally:
        kb.close()


def test_purge_and_tombstones_list_by_kind_and_number(kb: KnowledgeBase) -> None:
    seeded(kb)
    assert kb.remember(CALLER, fact("雨は午後から")).ok
    assert kb.retire(CALLER, "c3", "天気は覚えない").ok
    # 取得元はそろえて残す。そろえる前の形の原文の欄を渡しても、そろえた URL で given を断れる
    loud = DocMeta(3, "source", "ページ", "https://EXAMPLE.com/page/", "direct", AT, AT)
    docs = [DocMeta(7, "source", "ページ", URL, "direct", AT, AT), loud]

    made = purge(kb, [3, 2], docs)

    assert [(t.kind, t.id) for t in made] == [("claim", 2), ("claim", 3), ("doc", 3), ("doc", 7)]
    assert kb.store.tombstones() == made
    assert [t.origin for t in made if t.kind == "doc"] == [URL, URL]
    assert fetched_gone(kb.store, URL) == [7, 3]


def test_history_of_a_claim_purged_without_a_proposal(kb: KnowledgeBase) -> None:
    seeded(kb)
    kb.store.purge([2], [], at=AT, proposal=None, reason="間違って登録した")

    shown = kb.history(CALLER, "c2")

    assert content(shown.text) == [f"c2 は {AT} に取り消した（理由: 間違って登録した）"]
    last = kb.store.snapshot(with_calls=True).calls[-1]
    assert (last.tool, last.outcome, last.returned) == ("history", "ok", ())


def inference(kb: KnowledgeBase) -> list[int]:
    """事実 c1 だけを根拠にした推論 c2 を覚え、c1 を閉じる。"""
    assert kb.remember(CALLER, fact("料金は月 100 円")).ok
    assert kb.remember(
        CALLER, fact("安いので全員で使える", kind="inference", recheck_days=None, based_on=[BASIS])
    ).ok
    assert kb.retire(CALLER, "c1", "提供が終わった").ok
    return [1]


def closed_inference(kb: KnowledgeBase) -> list[int]:
    """Inference に加えて、推論 c2 も閉じる。"""
    inference(kb)
    assert kb.retire(CALLER, "c2", "使わなくなった").ok
    return [1]


def middle_of_a_chain(kb: KnowledgeBase) -> list[int]:
    """c1 を c2 で、c2 を c3 で置き換え、途中の c2 を消そうとする。"""
    assert kb.remember(CALLER, fact("料金は月 100 円")).ok
    for old, text in (("c1", "料金は月 110 円"), ("c2", "料金は月 120 円")):
        replaced = fact(text, replaces=old, replace_reason="値上げ", valid_from="2026-11-25")
        assert kb.remember(CALLER, replaced).ok
    return [2]


def shared_note(kb: KnowledgeBase) -> list[int]:
    """まとめ d1 を c1 と c2 が出所にしていて、c1 だけを消そうとする。"""
    assert kb.write_doc(CALLER, "天気のまとめ", f"{QUOTE}。\n").ok
    for text in ("天気は晴れ", "風は弱い"):
        cite = {"locator": "doc:d1", "quote": QUOTE}
        assert kb.remember(CALLER, fact(text, sources=[cite])).ok
        assert kb.retire(CALLER, f"c{kb.store.counts()[0]}", "天気は覚えない").ok
    return [1]


def shared_original(kb: KnowledgeBase) -> list[int]:
    """URL の原文を c1 と閉じた c2 が引いていて、c1 だけを消そうとする。"""
    original(kb, URL, f"{QUOTE}。")
    for text in ("天気は晴れ", "風は弱い"):
        assert kb.remember(CALLER, fact(text, sources=[{"locator": URL, "quote": QUOTE}])).ok
        assert kb.retire(CALLER, f"c{kb.store.counts()[0]}", "天気は覚えない").ok
    return [1]


@pytest.mark.parametrize(
    ("build", "why"),
    [
        (inference, "c2 が c1 を根拠か置き換えにしている"),
        (closed_inference, "c2 が c1 を根拠か置き換えにしている"),
        (middle_of_a_chain, "c3 が c2 を根拠か置き換えにしている"),
        (shared_note, "c2 が d1 を出所にしている"),
        (shared_original, "c2 が d1 を出所にしている"),
    ],
    ids=["inference", "closed-inference", "chain", "note", "original"],
)
def test_what_a_claim_outside_the_bundle_points_to_is_not_purged(
    kb: KnowledgeBase, build: Callable[[KnowledgeBase], list[int]], why: str
) -> None:
    claims = build(kb)
    # 原文は、取得元をそろえる前の形で渡しても、そろえた URL で引く主張を見つける
    doc = DocMeta(1, "source", "ページ", "https://EXAMPLE.com/page/", "direct", AT, AT)
    before = kb.store.snapshot(with_calls=True), kb.store.counts()
    found = kb.store.search_text(["天気"], 10), kb.store.search_text(["料金"], 10)

    with pytest.raises(NotPurgeableError) as raised:
        purge(kb, claims, [doc])

    assert str(raised.value) == f"束の外の主張から指されているものは消さない（{why}）"
    assert (kb.store.snapshot(with_calls=True), kb.store.counts()) == before
    assert (kb.store.search_text(["天気"], 10), kb.store.search_text(["料金"], 10)) == found
    assert kb.store.tombstones() == []


@pytest.mark.parametrize("build", [closed_inference, shared_note, shared_original])
def test_a_whole_bundle_is_purged_and_what_is_left_can_be_imported(
    kb: KnowledgeBase, build: Callable[[KnowledgeBase], list[int]]
) -> None:
    build(kb)
    doc = kb.docs.meta(1)

    purge(kb, [1, 2], [] if doc is None else [doc])

    assert kb.store.snapshot(with_calls=False).claims == ()
    assert snapshot_problems(kb.store.snapshot(with_calls=True), date(2026, 11, 25)) == []


def test_a_document_given_twice_or_purged_before_is_refused(kb: KnowledgeBase) -> None:
    seeded(kb)
    note = DocMeta(1, "note", "まとめ", "", "", AT, AT)

    with pytest.raises(NotPurgeableError, match="同じ文書を重ねて渡さない（d1）"):
        purge(kb, [], [note, note])
    purge(kb, [2], [note])
    with pytest.raises(NotPurgeableError) as raised:
        purge(kb, [2], [note])

    # 既に消した主張を、無い主張としては重ねて挙げない
    assert str(raised.value) == "既に消したものは消さない（c2、d1）"
    assert [(t.kind, t.id) for t in kb.store.tombstones()] == [("claim", 2), ("doc", 1)]


def test_a_failed_commit_is_rolled_back(kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded(kb)
    before = kb.store.snapshot(with_calls=True)
    conn = kb.store._conn
    rolled: list[bool] = []
    rollback = conn.rollback

    def fail() -> None:
        raise OSError("ディスクが一杯")

    def record() -> None:
        rolled.append(True)
        rollback()

    monkeypatch.setattr(conn, "commit", fail)
    monkeypatch.setattr(conn, "rollback", record)
    with pytest.raises(OSError, match="ディスクが一杯"):
        purge(kb, [2])
    monkeypatch.undo()

    assert rolled == [True]
    assert kb.store.snapshot(with_calls=True) == before
    assert kb.store.tombstones() == []


def test_an_export_stopped_between_files_opens_a_sound_store_but_not_an_old_one(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    kb.close()
    old = saved_store(home, "store.old")
    kb = open_knowledge_base(home, clock)
    purge(kb, [2])
    done = tmp_path / "done"
    write_snapshot(done, kb.store.snapshot(with_calls=False), with_calls=False)
    kb.close()
    sound = saved_store(home, "store.sound")

    # 痕跡だけ差し替えたところで落ちた書き出しと、主張まで差し替えたところで落ちた書き出し
    for names in (["tombstones.jsonl"], ["tombstones.jsonl", "claims.jsonl"]):
        for name in names:
            shutil.copy(done / name, home.kb / name)
        # c2 が主張と痕跡の両方にあっても 1 回だけ数える
        assert _exported_counts(home) == (2, 1, 2, 1)
        put_store(home, old)
        with pytest.raises(StoreBehindError, match="痕跡 0 と 1"):
            open_knowledge_base(home, clock)
        put_store(home, sound)
        open_knowledge_base(home, clock).close()


@pytest.mark.parametrize("left", ["tombstones.jsonl", "entities.jsonl", "sources.jsonl"])
def test_an_export_without_claims_jsonl_is_not_opened(
    home: Home, clock: FakeClock, left: str
) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    purge(kb, [2])
    kb.close()
    open_knowledge_base(home, clock).close()
    for name in ("claims.jsonl", "tombstones.jsonl", "entities.jsonl", "sources.jsonl"):
        if name != left:
            (home.kb / name).unlink()

    # 初めての起動ではなく、壊れた書き出し（主張 0 件として数えると、古い保存先でも開いてしまう）
    with pytest.raises(StoreBehindError, match=f"{left} があるのに claims.jsonl が無く") as raised:
        open_knowledge_base(home, clock)

    assert "退避して起動し直すと、保存先から書き出し直す" in str(raised.value)
    home.kb.rename(home.root / "kb.broken")
    open_knowledge_base(home, clock).close()
    assert _exported_counts(home) == (2, 1, 2, 1)
    # どれも無いのは、初めての起動
    for name in ("claims.jsonl", "tombstones.jsonl", "entities.jsonl", "sources.jsonl"):
        (home.kb / name).unlink()
    assert _exported_counts(home) is None


def test_a_purged_document_left_on_disk_is_not_read_and_is_cleaned_up(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    shared_note(kb)
    meta = kb.docs.meta(1)
    assert meta is not None
    purge(kb, [1, 2], [meta])
    kb.close()
    # 消す前の控えから文書だけ戻した
    path = home.docs / "d1.md"
    path.write_bytes(path.read_bytes() + "戻した本文\n".encode())
    capsys.readouterr()

    kb = open_knowledge_base(home, clock)
    try:
        assert kb.docs.meta(1) is None
        assert "その文書は無い" in kb.read_doc(CALLER, "doc:d1").text
        # 起動時に、ファイルも写しも片付ける（実行の途中で落ちたときと同じ）
        assert not path.exists() and not (home.kb / "docs" / "d1.md").exists()
        # 消したまとめを指していた出所は残るが、本文の無い文書・まとめとしては数えない
        err = capsys.readouterr().err
        assert ("本文の無い文書を指す" in err, "本文の無いまとめ" in err) == (False, False)
        assert kb.write_doc(CALLER, "まとめ", "本文\n").ok
        assert kb.docs.meta(2) is not None
    finally:
        kb.close()


def test_a_purged_original_left_on_disk_is_neither_exported_nor_read(
    home: Home, clock: FakeClock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    original(kb, URL, "料金は月 100 円だった")
    meta = kb.docs.meta(1)
    assert meta is not None
    purge(kb, [], [meta])
    kb.close()
    # d1.md は残ったまま（ファイルを消すのは文書の置き場。後の PR）。同じ URL を取り直した d2 を主張が引く
    kb = open_knowledge_base(home, clock)
    try:
        original(kb, URL, f"{QUOTE}。")
        weather = {"name": "天気", "definition": "空の様子"}
        cite = {"locator": URL, "quote": QUOTE}
        assert kb.remember(CALLER, fact("料金は月 100 円", about=[weather], sources=[cite])).ok
    finally:
        kb.close()
    capsys.readouterr()

    assert main(["export", str(tmp_path / "out"), "--about", "天気"]) == 0
    assert main(["read"]) == 0

    assert sorted(path.name for path in (tmp_path / "out" / "docs").iterdir()) == ["d2.md"]
    # 消した d1 を旧版の原文として照らさない（サーバーの search と同じ印になる）
    shown = capsys.readouterr().out
    assert ("数値が原文に無い" in shown, "旧版" in shown) == (True, False)


@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({"proposal": 0}, f"痕跡 claim 2: proposal は 1〜{2**53} の整数か null にする"),
        ({"reason": " "}, "痕跡 claim 2: reason に"),
        ({"at": "2026-12-20"}, "痕跡 claim 2: bad_date"),
    ],
)
def test_purge_refuses_a_tombstone_that_import_would_refuse(
    kb: KnowledgeBase, change: dict[str, object], found: str
) -> None:
    seeded(kb)
    before = kb.store.snapshot(with_calls=True)
    values: dict[str, Any] = {"at": AT, "proposal": 3, "reason": "間違って登録した", **change}

    with pytest.raises(NotPurgeableError, match=found):
        kb.store.purge([2], [], **values)

    assert kb.store.snapshot(with_calls=True) == before
    assert kb.store.tombstones() == []


@pytest.mark.parametrize(
    ("origin", "via"),
    [("   ", "given"), (URL, "Direct"), ("https://[", "direct")],
    ids=["blank-origin", "odd-via", "broken-url"],
)
def test_purge_refuses_a_document_whose_head_import_would_refuse(
    kb: KnowledgeBase, origin: str, via: str
) -> None:
    seeded(kb)
    # 手で直した 1 行目も、文書の置き場は欄として読む（parse_head は形と長さしか見ない）
    doc = DocMeta(1, "source", "ページ", origin, via, AT, AT)

    with pytest.raises(NotPurgeableError, match="痕跡 doc 1: "):
        purge(kb, [2], [doc])

    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1, 2]
    assert kb.store.tombstones() == []


def test_import_drops_a_claim_left_beside_its_tombstone(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    seeded(kb)
    kb.close()
    before = (home.kb / "claims.jsonl").read_bytes()
    kb = open_knowledge_base(home, clock)
    purge(kb, [2])
    kb.close()
    open_knowledge_base(home, clock).close()
    # 痕跡だけ差し替えたところで落ち（c2 が主張と痕跡の両方に残る）、保存先も失った
    (home.kb / "claims.jsonl").write_bytes(before)
    shutil.rmtree(home.store)
    with pytest.raises(StoreBehindError, match="relkb import"):
        open_knowledge_base(home, clock)
    capsys.readouterr()

    # 案内どおり import で作り直せる
    assert main(["import"]) == 0

    err = capsys.readouterr().err
    assert err.splitlines()[0] == (
        "痕跡のある主張 c2 は、消したものとして入れない（書き出しの途中で落ちた残り）"
    )
    kb = open_knowledge_base(home, clock)
    try:
        assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]
        assert [(t.kind, t.id) for t in kb.store.tombstones()] == [("claim", 2)]
        assert kb.remember(CALLER, fact("大阪の担当は鈴木さん")).text.startswith("c3 を覚えた")
    finally:
        kb.close()


@pytest.mark.parametrize(
    "doc_origin", [URL, "https://example.com/pa​ge"], ids=["clean-head", "same-as-source"]
)
def test_an_original_cited_under_a_differently_written_url_is_not_purged(
    kb: KnowledgeBase, doc_origin: str
) -> None:
    shared_original(kb)
    # 取り込んだ旧データの出所は、ゼロ幅の空白が入ったままでありうる（取り込みの出所の検査は normalize_locator
    # だけで、clean_line をかけない）
    kb.store._rows(
        "MATCH (s:Source {locator: $old}) SET s.locator = $new",
        old=URL,
        new="https://example.com/pa​ge",
    )
    doc = DocMeta(1, "source", "ページ", doc_origin, "direct", AT, AT)

    with pytest.raises(NotPurgeableError, match="c1 が d1 を出所にしている"):
        purge(kb, [], [doc])

    assert kb.store.tombstones() == []


def test_an_original_from_no_url_is_purged_though_a_claim_cites_the_same_words(
    kb: KnowledgeBase,
) -> None:
    seeded(kb)
    # 取得元で引く主張を見るのは URL の原文だけ。URL でない取得元は、同じ文字の出所があっても別のもの
    doc = DocMeta(5, "source", "手引き", SOURCE["locator"], "given", AT, AT)

    made = purge(kb, [], [doc])

    assert made == [
        Tombstone("doc", 5, AT, 3, "間違って登録した", None, None, SOURCE["locator"], "given")
    ]
    assert kb.store.tombstones() == made
