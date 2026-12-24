import sys
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

import pytest

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.inbound import server
from relkb.adapters.inbound.cli import main
from relkb.adapters.outbound.fastembed_embedder import EmbedderError, FastEmbedder
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.application.services.embeddings import BATCH
from tests.integration.conftest import CALLER, FakeClock, fact, ids, original

# 偽のモデル: 決まった語を含む文に、決まったベクトルを返す（どれも含まなければ最後の軸）
_AXES = ("犬", "猫", "鳥")


class FakeEmbedder:
    def __init__(self, name: str = "fake-a", dimensions: int = 4) -> None:
        self.name = name
        self.dimensions = dimensions
        self.seen: list[str] = []
        self.broken = False
        # この回数だけ呼ばれたあとは壊れる（そろえる途中で落ちるのをまねる）
        self.breaks_after: int | None = None

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self.broken or (self.breaks_after is not None and self.breaks_after <= 0):
            raise RuntimeError("壊れた モデル\n2 行目")
        if self.breaks_after is not None:
            self.breaks_after -= 1
        self.seen += texts
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        # 「わんこ」は本文と文字を共有しないが、犬と同じ向きにする
        text = text.replace("わんこ", "犬")
        hit = next((i for i, word in enumerate(_AXES) if word in text), self.dimensions - 1)
        vector[hit] = 1.0
        return vector


def opened(home: Home, clock: FakeClock, embedder: FakeEmbedder | None) -> KnowledgeBase:
    return open_knowledge_base(home, clock, embedder)


def read(home: Home) -> tuple[str | None, dict[int, str]]:
    store = RelateStore(home.store, read_only=True)
    try:
        return store.embedding_model(), store.unembedded()
    finally:
        store.close()


def seed(home: Home, clock: FakeClock) -> None:
    """埋め込みの設定が無いまま、主張を 3 件覚えて 1 件やめる。"""
    kb = opened(home, clock, None)
    for text in ("犬の散歩は朝に行く", "猫の餌は夜にあげる", "鳥かごは週に一度洗う"):
        assert kb.remember(CALLER, fact(text)).ok
    assert kb.retire(CALLER, "c3", reason="もう飼っていない", valid_to="2026-11-25").ok
    kb.close()


def seed_many(home: Home, clock: FakeClock, count: int) -> None:
    """埋め込みの設定が無いまま、互いに似ていない主張を count 件覚える（範囲を 1 件ずつ分ける）。"""
    kb = opened(home, clock, None)
    for i in range(count):
        assert kb.remember(CALLER, fact(f"猫の記録 {i}", scope=f"s{i}")).ok
    kb.close()


def test_first_start_with_a_model_embeds_every_claim(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(home, clock)
    model = FakeEmbedder()
    opened(home, clock, model).store.close()
    # 閉じた c3 も計算する（閉じた主張も含めて探すとき、閉じたのが設定の前か後かで揺れないように）
    assert model.seen == ["犬の散歩は朝に行く", "猫の餌は夜にあげる", "鳥かごは週に一度洗う"]
    assert read(home) == ("fake-a", {})
    err = capsys.readouterr().err
    assert "埋め込みモデルを fake-a にした" in err
    assert "埋め込みを計算した（3/3 件）" in err


def test_progress_is_reported_at_each_batch(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_many(home, clock, 2 * BATCH + 1)
    capsys.readouterr()
    opened(home, clock, FakeEmbedder()).store.close()
    lines = [line for line in capsys.readouterr().err.splitlines() if "計算した" in line]
    total = 2 * BATCH + 1
    assert lines == [
        f"埋め込みを計算した（{BATCH}/{total} 件）",
        f"埋め込みを計算した（{2 * BATCH}/{total} 件）",
        f"埋め込みを計算した（{total}/{total} 件）",
    ]


def test_a_failure_while_aligning_stops_and_the_next_start_resumes(
    home: Home, clock: FakeClock
) -> None:
    seed_many(home, clock, 2 * BATCH + 1)
    broken = FakeEmbedder()
    broken.breaks_after = 1
    with pytest.raises(EmbedderError, match=r"起動時に埋め込みを計算できない（壊れた モデル）。"):
        opened(home, clock, broken)
    # 保存先は閉じてあるので、続けて開ける。最初の区切りの分は残っている
    model = FakeEmbedder()
    opened(home, clock, model).store.close()
    assert len(model.seen) == BATCH + 1
    assert read(home) == ("fake-a", {})


def test_a_stop_signal_ends_aligning_at_the_next_batch(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_many(home, clock, 2 * BATCH + 1)
    model = FakeEmbedder()
    # 最初の区切りを計算したあとで、止める合図を受けた
    open_knowledge_base(home, clock, model, lambda: bool(model.seen)).store.close()
    assert len(model.seen) == BATCH
    assert "止める合図を受けたので、埋め込みの計算をやめた（8/17 件）" in capsys.readouterr().err
    assert len(read(home)[1]) == BATCH + 1


def test_a_restart_with_the_same_model_embeds_only_the_missing_claims(
    home: Home, clock: FakeClock
) -> None:
    seed(home, clock)
    opened(home, clock, FakeEmbedder()).store.close()
    # 設定を外していたあいだに覚えた主張
    kb = opened(home, clock, None)
    assert kb.remember(CALLER, fact("鳥の羽が抜けた")).ok
    kb.close()
    model = FakeEmbedder()
    opened(home, clock, model).store.close()
    assert model.seen == ["鳥の羽が抜けた"]
    assert read(home) == ("fake-a", {})


def test_another_model_recomputes_every_embedding(home: Home, clock: FakeClock) -> None:
    seed(home, clock)
    opened(home, clock, FakeEmbedder()).store.close()
    model = FakeEmbedder("fake-b", dimensions=3)
    kb = opened(home, clock, model)
    assert model.seen == ["犬の散歩は朝に行く", "猫の餌は夜にあげる", "鳥かごは週に一度洗う"]
    # 次元が変わっても、前のモデルの埋め込みが残らないので引ける
    assert kb.store.search_vector([1.0, 0.0, 0.0], 5) == [1, 2, 3]
    assert ids(kb.search(CALLER, "わんこ").text)[0] == "c1"
    kb.close()
    assert read(home)[0] == "fake-b"


def test_a_meaning_only_match_is_found_with_a_model(home: Home, clock: FakeClock) -> None:
    seed(home, clock)
    kb = opened(home, clock, FakeEmbedder())
    # 「わんこ」は本文と文字 2 つの組を共有しないので、全文検索だけでは当たらない
    assert ids(kb.search(CALLER, "わんこ").text)[0] == "c1"
    kb.close()


def test_retired_and_other_scope_claims_are_not_returned_from_the_vector_side(
    home: Home, clock: FakeClock
) -> None:
    kb = opened(home, clock, FakeEmbedder())
    assert kb.remember(CALLER, fact("犬の散歩は朝に行く")).ok
    assert kb.remember(CALLER, fact("犬小屋を建てる", scope="garden")).ok
    assert kb.remember(CALLER, fact("猫の餌は夜にあげる")).ok
    # 埋め込みを持ったあとでやめる
    assert kb.store.unembedded() == {}
    assert kb.retire(CALLER, "c1", reason="もう飼っていない", valid_to="2026-11-25").ok
    assert ids(kb.search(CALLER, "わんこ", scope="common").text) == ["c3"]
    assert ids(kb.search(CALLER, "わんこ", include_closed=True, scope="common").text)[0] == "c1"
    kb.close()


def test_fused_ranking_lifts_a_claim_found_by_both(home: Home, clock: FakeClock) -> None:
    kb = opened(home, clock, None)
    for text in ("猫の毛が抜ける", "散歩の時間は長い", "犬の散歩は朝"):
        assert kb.remember(CALLER, fact(text)).ok
    # 全文検索だけでは、問いと 4 つの組を共有する c2 が 1 位、2 つの c3 が 2 位
    assert ids(kb.search(CALLER, "わんこの散歩の時間").text) == ["c2", "c3"]
    kb.close()
    kb = opened(home, clock, FakeEmbedder())
    # c3 はベクトルでも 1 位なので上がる（1/62 ＋ 1/61 ＞ c2 の 1/61 ＋ 1/63）。
    # 全文検索の後ろにベクトルの結果をつなぐだけなら c2・c3・c1 になる
    assert ids(kb.search(CALLER, "わんこの散歩の時間").text) == ["c3", "c2", "c1"]
    kb.close()


def test_url_query_returns_claims_citing_that_page_first_with_a_model_too(
    home: Home, clock: FakeClock
) -> None:
    kb = opened(home, clock, FakeEmbedder())
    page = {"locator": "https://example.com/releases", "quote": "Release v1.2.0"}
    original(kb, page["locator"], "Release v1.2.0 (Latest)\n")
    # ベクトルでは、動物の名前の無い c1 のほうが、問いの URL に近い
    assert kb.remember(CALLER, fact("庭の水やりは朝に行う")).ok
    assert kb.remember(CALLER, fact("犬の散歩は朝に行く", sources=[page])).ok
    assert ids(kb.search(CALLER, page["locator"]).text) == ["c2", "c1"]
    kb.close()


def test_a_narrow_scope_is_found_after_fetching_again(home: Home, clock: FakeClock) -> None:
    kb = opened(home, clock, FakeEmbedder())
    # ベクトルでは上位 50 件が全部ほかの範囲になる
    for i in range(55):
        assert kb.remember(CALLER, fact(f"犬の記録 {i}", scope=f"other{i}")).ok
    assert kb.remember(CALLER, fact("庭の記録", scope="mine")).ok
    # 全文検索のリストは尽きても、ベクトルのリストが尽きていなければ取り直す
    assert ids(kb.search(CALLER, "わんこ", scope="mine").text) == ["c56"]
    kb.close()


def test_an_empty_scope_is_told_with_a_model_too(home: Home, clock: FakeClock) -> None:
    seed(home, clock)
    model = FakeEmbedder()
    kb = opened(home, clock, model)
    # 問いの埋め込みを計算できず、全文検索だけで探したときも同じ
    for model.broken in (False, True):
        assert kb.search(CALLER, "犬の散歩", scope="garden").text.splitlines() == [
            "当たる主張は無い",
            "範囲「garden」に有効な主張は 1 件も無い",
            "範囲「garden」を外すと 1 件当たる（scope を省いて探し直す）",
        ]
        # 語が重ならなくても、範囲や種類を外せば意味の近い主張が返るので、「外しても無い」とは言わない
        assert kb.search(CALLER, "わんこ", scope="garden").text.splitlines() == [
            "当たる主張は無い",
            "範囲「garden」に有効な主張は 1 件も無い",
        ]
        assert kb.search(CALLER, "わんこ", kind="decision").text == "当たる主張は無い"
    kb.close()


def test_without_the_setting_the_kept_embeddings_are_not_used(home: Home, clock: FakeClock) -> None:
    seed(home, clock)
    opened(home, clock, FakeEmbedder()).store.close()
    kb = opened(home, clock, None)
    assert kb.search(CALLER, "わんこ").text == "当たる主張は無い"
    kb.close()
    # 残っている埋め込みは消さない
    assert read(home) == ("fake-a", {})


def test_remember_stores_the_embedding_with_the_claim(home: Home, clock: FakeClock) -> None:
    model = FakeEmbedder()
    kb = opened(home, clock, model)
    assert kb.remember(CALLER, fact("猫が窓辺で寝ている")).ok
    assert model.seen[-1] == "猫が窓辺で寝ている"
    assert kb.store.unembedded() == {}
    assert kb.store.search_vector([0.0, 1.0, 0.0, 0.0], 5) == [1]
    kb.close()


def test_a_failed_embedding_still_remembers_the_claim(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    model = FakeEmbedder()
    kb = opened(home, clock, model)
    model.broken = True
    reply = kb.remember(CALLER, fact("猫が窓辺で寝ている"))
    assert reply.ok
    assert reply.text.splitlines() == [
        "c1 を覚えた",
        "埋め込みを計算できなかったので、埋め込み無しで覚えた（次の起動でそろう）",
    ]
    assert kb.store.unembedded() == {1: "猫が窓辺で寝ている"}
    assert "埋め込みを計算できなかった（壊れた モデル）。" in capsys.readouterr().err
    kb.close()


def test_a_failed_query_embedding_falls_back_to_full_text(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    model = FakeEmbedder()
    kb = opened(home, clock, model)
    assert kb.remember(CALLER, fact("猫が窓辺で寝ている")).ok
    model.broken = True
    capsys.readouterr()
    assert ids(kb.search(CALLER, "窓辺").text) == ["c1"]
    assert kb.search(CALLER, "わんこ").text == "当たる主張は無い"
    # モデルが壊れたままでも気づけるように、標準エラーに出す
    assert capsys.readouterr().err.count("探すときは全文検索だけで探した") == 2
    kb.close()


def test_the_export_has_no_embeddings(home: Home, clock: FakeClock) -> None:
    kb = opened(home, clock, FakeEmbedder())
    assert kb.remember(CALLER, fact("猫が窓辺で寝ている")).ok
    kb.close()
    exported = (home.kb / "claims.jsonl").read_text()
    assert "猫が窓辺で寝ている" in exported
    assert "embedding" not in exported


def test_serve_says_how_to_install_the_library_in_one_line(
    home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setenv("RELKB_EMBED_MODEL", "some/model")
    # ライブラリが入っていないのと同じにする（入っている手元でも、入っていない CI でも同じ結果）
    monkeypatch.setitem(sys.modules, "fastembed", None)
    assert main(["serve"]) == 1
    assert capsys.readouterr().err.splitlines()[-1] == (
        "RELKB_EMBED_MODEL を使うには、埋め込みのライブラリ（fastembed）を入れる"
        "（入れ方は docs/operations.ja.md の「埋め込みを使う」）。使わないなら設定を外す"
    )
    # 保存先を開く前に止まる
    assert not home.has_store


def test_adding_an_alias_keeps_the_embeddings_of_reindexed_claims(
    home: Home, clock: FakeClock
) -> None:
    model = FakeEmbedder()
    kb = opened(home, clock, model)
    about = [{"name": "ポチ", "definition": "うちの犬"}]
    assert kb.remember(CALLER, fact("犬の散歩は朝に行く", about=about)).ok
    # 別名を足すと、c1 の検索用の文が作り直される（本文は変わらない）
    alias = [{"name": "ぽち", "alias_of": "e1"}]
    assert kb.remember(CALLER, fact("猫とは仲が悪い", about=alias)).ok
    assert model.seen == ["犬の散歩は朝に行く", "猫とは仲が悪い"]
    assert ids(kb.search(CALLER, "ぽち").text) == ["c1", "c2"]
    assert kb.store.unembedded() == {}
    assert kb.store.search_vector([1.0, 0.0, 0.0, 0.0], 1) == [1]
    kb.close()


class _Vector:
    def __init__(self, values: list[float]) -> None:
        self.values = values

    def tolist(self) -> list[float]:
        return self.values


class _TextEmbedding:
    """fastembed の TextEmbedding の代わり。受け取った引数を覚える。"""

    made: ClassVar[list[dict[str, object]]] = []

    def __init__(self, model_name: str, **options: object) -> None:
        if model_name == "bad/model":
            raise ValueError("Model bad/model is not supported.\n2 行目")
        self.made.append({"model_name": model_name, **options})

    def embed(self, texts: list[str]) -> list[_Vector]:
        return [_Vector([float(len(text)), 1.0]) for text in texts]


@pytest.fixture
def fake_fastembed(monkeypatch: pytest.MonkeyPatch) -> type[_TextEmbedding]:
    module = type(sys)("fastembed")
    module.TextEmbedding = _TextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", module)
    _TextEmbedding.made = []
    return _TextEmbedding


def test_fast_embedder_passes_the_name_the_folder_and_no_arena(
    fake_fastembed: type[_TextEmbedding], tmp_path: Path
) -> None:
    embedder = FastEmbedder("some/model", tmp_path / "models")
    assert fake_fastembed.made == [
        {
            "model_name": "some/model",
            "cache_dir": str(tmp_path / "models"),
            "enable_cpu_mem_arena": False,
        }
    ]
    assert embedder.name == "some/model"
    assert embedder.embed(["ab", "abc"]) == [[2.0, 1.0], [3.0, 1.0]]


def test_fast_embedder_says_why_the_model_cannot_be_loaded_in_one_line(
    fake_fastembed: type[_TextEmbedding], tmp_path: Path
) -> None:
    with pytest.raises(EmbedderError) as raised:
        FastEmbedder("bad/model", tmp_path)
    assert str(raised.value) == (
        "埋め込みモデル bad/model を読み込めない（Model bad/model is not supported.）。"
        "RELKB_EMBED_MODEL の名前（fastembed が扱うもの）と、ネットワークを確かめる"
    )


def test_the_server_loads_the_model_into_the_home(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[tuple[str, Path]] = []

    def fake(name: str, cache: Path) -> FastEmbedder:
        loaded.append((name, cache))
        raise EmbedderError("止める")

    monkeypatch.setattr(server, "FastEmbedder", fake)
    with pytest.raises(EmbedderError):
        server.Server(home, 0, embed_model="some/model").run()
    assert loaded == [("some/model", home.root / "models")]


@pytest.mark.parametrize(("value", "model"), [("  some/model ", "some/model"), (" ", None)])
def test_serve_passes_the_trimmed_setting_and_ends_with_zero(
    value: str, model: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    passed: list[str | None] = []
    hosts: list[list[str]] = []

    class FakeServer:
        def __init__(
            self, home: Home, port: int, *, embed_model: str | None, allowed_hosts: list[str]
        ) -> None:
            passed.append(embed_model)
            hosts.append(allowed_hosts)

        def run(self) -> None:
            pass

    monkeypatch.setattr(server, "Server", FakeServer)
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setenv("RELKB_EMBED_MODEL", value)
    # RELKB_ALLOWED_HOSTS の値も、読んだとおりにサーバーへ渡る
    monkeypatch.setenv("RELKB_ALLOWED_HOSTS", "kb.example.ts.net")
    assert main(["serve"]) == 0
    assert passed == [model]
    assert hosts == [["kb.example.ts.net"]]


def test_without_a_model_search_says_nothing_about_embeddings(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = opened(home, clock, None)
    assert kb.remember(CALLER, fact("猫が窓辺で寝ている")).ok
    capsys.readouterr()
    assert ids(kb.search(CALLER, "窓辺").text) == ["c1"]
    assert "埋め込み" not in capsys.readouterr().err
    kb.close()


def test_the_server_passes_the_model_and_the_stop_signal_to_the_knowledge_base(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = FakeEmbedder()
    seen: list[tuple[object, bool, bool]] = []
    serving = server.Server(home, 0, embed_model="fake-a")

    def fake_open(
        _home: Home, _clock: object, embedder: object, stopping: object, _fetcher: object
    ) -> object:
        assert callable(stopping)
        before = stopping()
        serving.stop()
        seen.append((embedder, before, stopping()))
        raise EmbedderError("止める")

    monkeypatch.setattr(server, "FastEmbedder", lambda name, cache: model)
    monkeypatch.setattr(server, "open_knowledge_base", fake_open)
    with pytest.raises(EmbedderError):
        serving.run()
    # 止める合図を受けたら、そろえる処理に真が見える
    assert seen == [(model, False, True)]


def test_reading_on_with_a_model_neither_repeats_nor_skips_a_claim(
    home: Home, clock: FakeClock
) -> None:
    # 語の順位と意味の順位が違う主張を混ぜる。取る件数を増やしながら足し合わせると、続きを読むたびに並びが変わる
    kb = opened(home, clock, None)
    for i in range(130):
        text = f"猫の記録 {i} {'記録 ' * (i % 7)}" if i % 3 else f"わんちゃんの記録 {i}"
        assert kb.remember(CALLER, fact(text, scope=f"s{i}")).ok
    kb.close()
    kb = opened(home, clock, FakeEmbedder())
    try:
        read_on = [
            claim
            for offset in range(0, 130, 8)
            for claim in ids(kb.search(CALLER, "犬の記録", limit=8, offset=offset).text)
        ]
    finally:
        kb.close()

    assert sorted(read_on) == sorted(f"c{i}" for i in range(1, 131))
