"""relate-db 1.2.0 で書いた保存先を、今の版で開く（ADR 0003・ADR 0006）。

材料は tests/fixtures/relate_1_2_0（make.py で 1.2.0 を使って作った、主張 2 件と手順 2 件の保存先）。
"""

import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import relate

from relkb.adapters.home import Home, KnowledgeBase, _probe, open_knowledge_base
from relkb.adapters.outbound import relate_store
from relkb.adapters.outbound.kb_folder import read_snapshot
from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.adapters.outbound.relate_store import (
    TERMS_VERSION,
    QueryError,
    RelateStore,
    StoreNotAdoptedError,
    relate_terms,
)
from relkb.application.use_cases.transfer import import_snapshot
from relkb.domain.entities.operations import NewProcedure, NewStep
from relkb.domain.services.tokenize import search_terms

from .conftest import CALLER, FakeClock, fact

OLD = Path(__file__).parents[1] / "fixtures" / "relate_1_2_0"


@pytest.fixture
def old_home(home: Home) -> Home:
    home.root.mkdir(parents=True)
    shutil.copytree(OLD / "store", home.store)
    shutil.copytree(OLD / "ops", home.ops)
    return home


def test_an_old_store_cannot_be_opened_read_only(old_home: Home) -> None:
    with pytest.raises(StoreNotAdoptedError, match="relkb serve を一度起動すると"):
        RelateStore(old_home.store, read_only=True)


def test_opening_backs_up_old_stores_before_adopting_them(
    old_home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    open_knowledge_base(old_home, clock).close()

    (store_backup,) = old_home.root.glob("store.bak-1.4-or-older-*")
    (ops_backup,) = old_home.root.glob("ops.bak-1.4-or-older-*")
    # 控えは付け替える前の形のまま（前の版で開ける）
    assert (store_backup / ".cypherlite.lock").exists()
    assert (ops_backup / ".cypherlite.lock").exists()
    assert (old_home.store / ".relate.lock").exists()
    err = capsys.readouterr().err
    assert f"保存先を {store_backup} に写した" in err
    assert f"保存先を {ops_backup} に写した" in err

    # 2 回目は付け替え済みで、Meta の版も今の版なので、控えを増やさない
    open_knowledge_base(old_home, clock).close()
    assert len(list(old_home.root.glob("*.bak-*"))) == 2


def test_old_index_copies_are_searched_by_two_character_words(
    old_home: Home, clock: FakeClock
) -> None:
    kb = open_knowledge_base(old_home, clock)
    try:
        # 「安定」は、その 2 文字が並んだ主張にだけ当たる（1 字ずつに割られると「安い定食」にも当たる）
        assert kb.store.search_text(["安定"], 10) == [1]
        assert sorted(kb.store.search_text(["安"], 10)) == [1, 2]
        assert kb.ops.search_procedures(["請求", "求書"], 10) == [2]
    finally:
        kb.close()


def test_the_old_full_text_index_is_dropped(old_home: Home, clock: FakeClock) -> None:
    open_knowledge_base(old_home, clock).close()

    conn = relate.connect(str(old_home.store), read_only=True)
    names = {row["name"] for row in conn.execute("SHOW INDEXES").data()}
    conn.close()
    assert "claim_terms" in names
    assert "claim_text" not in names


def test_probe_reopens_the_adopted_store_read_only(old_home: Home) -> None:
    store, backed_up = _probe(old_home, old_home.store, "store", RelateStore)
    try:
        assert backed_up
        assert store.counts() == (2, 0, 0, 0)
        with pytest.raises(QueryError):
            store.query("CREATE (:Claim {id: 99})")
    finally:
        store.close()


def index_copies(kb: KnowledgeBase) -> dict[int, str]:
    """主張ごとの、全文検索用のコピー（語をそろえる前の並び）を返す。"""
    rows = kb.store.query("MATCH (c:Claim) RETURN c.id AS id, c.text_index AS text")
    return {row["id"]: row["text"] for row in rows}


def test_relate_terms_keeps_ascii_words_and_turns_the_others_into_hex() -> None:
    assert relate_terms("relate 1qdq5qdq0 安定 é") == "relate 1qdq5qdq0 qu005b89005b9a qu0000e9"


def test_adding_an_alias_rewrites_the_index_copy_of_earlier_claims(kb: KnowledgeBase) -> None:
    about = [{"name": "ポチ", "definition": "うちの犬"}]
    assert kb.remember(CALLER, fact("犬の散歩は朝に行く", about=about)).ok
    assert kb.remember(
        CALLER, fact("猫とは仲が悪い", about=[{"name": "ぽち", "alias_of": "e1"}])
    ).ok

    assert "ぽち" in index_copies(kb)[1].split()
    assert sorted(kb.store.search_text(["ぽち"], 10)) == [1, 2]


def test_a_loaded_store_is_searchable_before_reopening(
    kb: KnowledgeBase, home: Home, tmp_path: Path
) -> None:
    assert kb.remember(CALLER, fact("安定版を出した")).ok
    store = import_snapshot(
        read_snapshot(home.kb), lambda: RelateStore(tmp_path / "loaded"), date(2026, 11, 25)
    )
    try:
        assert store.search_text(["安定"], 10) == [1]
    finally:
        store.close()


def test_a_store_written_before_word_forms_is_reindexed_once(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    assert kb.remember(CALLER, fact("Redis evicts keys when memory is full")).ok
    kb.close()
    # relkb 0.4 までの形に戻す（作り方の印が無く、語形をそろえていない欄）
    conn = relate.connect(str(home.store))
    conn.execute("MATCH (c:Claim) SET c.terms = c.text_index")
    conn.execute("MATCH (m:Meta) REMOVE m.terms_version")
    conn.close()

    kb = open_knowledge_base(home, clock)
    try:
        assert kb.store.search_text(["evict"], 10) == [1]
        # 主張のコピー（text_index）は元の語のまま持つ
        assert "evicts" in index_copies(kb)[1].split()
        assert kb.store.query("MATCH (m:Meta) RETURN m.terms_version AS v") == [
            {"v": TERMS_VERSION}
        ]
    finally:
        kb.close()


# 区切り方の印が無い保存先（relkb 0.4 まで）と、前の区切り方の印がある保存先（relkb 0.5.3 まで）
old_marks = pytest.mark.parametrize("mark", ["REMOVE m.terms_version", "SET m.terms_version = 2"])


@old_marks
def test_words_split_by_an_old_rule_are_split_again(
    home: Home, clock: FakeClock, mark: str
) -> None:
    about = [
        {"name": "Müller", "definition": "A person"},
        {"name": "Rollout", "definition": "A rollout"},
    ]
    kb = open_knowledge_base(home, clock)
    assert kb.remember(CALLER, fact("The café opens at noon", about=about)).ok
    assert kb.remember(CALLER, fact("対象の無い主張")).ok
    before = index_copies(kb)
    kb.close()
    # relkb 0.4 は、アクセント付きの字で語を切っていた
    conn = relate.connect(str(home.store))
    conn.execute("MATCH (c:Claim {id: 1}) SET c.text_index = 'the caf é opens at noon m ü ller'")
    conn.execute(f"MATCH (m:Meta) {mark}")
    conn.close()

    kb = open_knowledge_base(home, clock)
    try:
        after = index_copies(kb)
        assert {i: sorted(text.split()) for i, text in after.items()} == {
            i: sorted(text.split()) for i, text in before.items()
        }
        assert kb.store.search_text(search_terms("café"), 10) == [1]
        assert kb.store.search_text(search_terms("Muller"), 10) == [1]
    finally:
        kb.close()


@pytest.mark.parametrize("column", ["text_index", "terms"])
def test_a_reindex_stopped_between_batches_is_done_over(
    home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, column: str
) -> None:
    kb = open_knowledge_base(home, clock)
    for number in range(1, 6):
        assert kb.remember(CALLER, fact(f"Shelf{number} holds café{number} cups")).ok
    before = index_copies(kb)
    kb.close()
    conn = relate.connect(str(home.store))
    conn.execute("MATCH (c:Claim) SET c.text_index = 'old', c.terms = 'old'")
    conn.execute("MATCH (m:Meta) REMOVE m.terms_version")
    conn.close()
    # 1 件ずつ確定させ、2 件目まで入れたところで落とす
    monkeypatch.setattr(relate_store, "_BATCH", 1)
    rows = RelateStore._rows
    written: list[str] = []

    def stop(self: RelateStore, query: str, **params: object) -> list[dict[str, Any]]:
        if f"SET {'c' if column == 'text_index' else 'n'}.{column} = row." in query:
            if len(written) == 2:
                self.close()
                raise RuntimeError
            written.append(query)
        return rows(self, query, **params)

    with monkeypatch.context() as patch:
        patch.setattr(RelateStore, "_rows", stop)
        with pytest.raises(RuntimeError):
            RelateStore(home.store)
    half = RelateStore(home.store, read_only=True)
    assert half.query(f"MATCH (c:Claim) WHERE c.{column} = 'old' RETURN count(c) AS n") == [
        {"n": 3}
    ]
    half.close()

    kb = open_knowledge_base(home, clock)
    try:
        assert index_copies(kb) == before
        for number in range(1, 6):
            assert kb.store.search_text(search_terms(f"café{number}"), 10) == [number]
    finally:
        kb.close()


@old_marks
def test_procedures_split_by_an_old_rule_are_split_again(tmp_path: Path, mark: str) -> None:
    step = NewStep(name="Отчёт", skill="", body="Send the résumé", result="ok", ops=())
    draft = NewProcedure(
        task="Москва",
        made_at="2026-11-25T11:00:00Z",
        claims=(),
        recheck_days=None,
        # relkb 0.4 は、a〜z でない字を 1 字と 2 字ずつに切っていた
        search_index="м о мо send the r é sum é",
    )
    store = RelateOpsStore(tmp_path / "ops")
    store.add_procedure(draft, [step])
    store.close()
    conn = relate.connect(str(tmp_path / "ops"))
    conn.execute(f"MATCH (m:Meta) {mark}")
    conn.close()

    store = RelateOpsStore(tmp_path / "ops")
    try:
        for query in ("Москва", "отчет", "resume"):
            assert store.search_procedures(search_terms(query), 10) == [1], query
    finally:
        store.close()
