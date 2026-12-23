import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from relkb.domain.entities.records import (
    Basis,
    Call,
    Citation,
    Claim,
    Entity,
    NewCall,
    Snapshot,
    Source,
    Tombstone,
)
from relkb.domain.services.rules import (
    MAX_DOC_ID,
    MAX_ID,
    MAX_LOCATOR,
    MAX_REASON,
    clipped,
    definition_problem,
    name_problem,
    shown,
    snapshot_problems,
)

TODAY = date(2026, 11, 25)
CLAIM = Claim(
    id=1,
    kind="fact",
    text="relate の最新の安定版は 1.2.0",
    scope="common",
    valid_from="2026-11-20",
    valid_to=None,
    recorded_at="2026-11-25T07:00:00Z",
    closed_at=None,
    close_reason=None,
    recheck_days=30,
    about=(1,),
    cites=(Citation(1, "v1.2.0", "2026-11-25"),),
    based_on=(),
    supersedes=None,
)
CLOSED: dict[str, Any] = {
    "valid_to": "2026-11-20",
    "closed_at": "2026-11-25T07:00:00Z",
    "close_reason": "古い",
}
ENTITY = Entity(1, "relate", ("Relate by Neo4j",), "プロセスの中で動くグラフ DB")
SOURCE = Source(1, "https://example.com/releases")


def problems(
    *claims: Claim, entities: tuple[Entity, ...] = (ENTITY,), **parts: object
) -> list[str]:
    found = snapshot_problems(
        Snapshot(claims=claims, entities=entities, sources=(SOURCE,), **parts),  # type: ignore[arg-type]
        TODAY,
    )
    # 理由の名前のあとに続く直し方（`c1: no_source: …`）は、ここでは比べない
    return [": ".join(problem.split(": ")[:2]) for problem in found]


def test_valid_snapshot_has_no_problems() -> None:
    old = replace(CLAIM, id=2, about=(), **CLOSED)
    assert problems(replace(CLAIM, supersedes=2, based_on=(Basis(2, "版を決めた"),)), old) == []


def test_each_claim_is_checked_by_the_input_rules() -> None:
    bad = replace(CLAIM, kind="memo", text="あ" * 501, recheck_days=None, cites=())
    assert problems(bad) == ["c1: bad_value", "c1: too_long", "c1: no_source"]
    assert problems(replace(CLAIM, recheck_days=None)) == ["c1: no_recheck"]
    assert problems(replace(CLAIM, text="一行目\n\n二行目")) == ["c1: too_long"]
    assert problems(replace(CLAIM, id=2), replace(CLAIM, based_on=(Basis(2, " "),))) == [
        "c1: no_effect"
    ]


def test_inference_needs_a_basis() -> None:
    assert problems(replace(CLAIM, kind="inference")) == ["c1: no_basis"]
    inference = replace(CLAIM, kind="inference", based_on=(Basis(2, "前提にした"),))
    assert problems(replace(CLAIM, id=2), inference) == []


def test_dates_must_be_in_the_fixed_form_and_not_in_the_future() -> None:
    assert problems(replace(CLAIM, valid_from="2026-11-27")) == ["c1: bad_date"]
    # 日付が先に変わる場所で覚えた主張は、まだ前の日の機械でも取り込める
    assert problems(replace(CLAIM, valid_from="2026-11-26")) == []
    assert problems(replace(CLAIM, valid_from="20261120")) == ["c1: bad_date"]
    assert problems(replace(CLAIM, recorded_at="2026-11-25T16:00:00+09:00")) == ["c1: bad_date"]
    assert problems(replace(CLAIM, cites=(Citation(1, "v1.2.0", "昨日"),))) == ["c1: bad_date"]


def test_entity_definition_is_required_and_short() -> None:
    assert len(problems(CLAIM, entities=(replace(ENTITY, definition=""),))) == 1
    assert len(problems(CLAIM, entities=(replace(ENTITY, definition="あ" * 121),))) == 1


@pytest.mark.parametrize(
    ("text", "limit"),
    [("あ", 1), ("a", 2), ("é", 2), ("한", 1), ("ｱ", 2), ("Ａ", 1)],
    ids=["kana", "ascii", "accent", "hangul", "half-width kana", "full-width letter"],
)
def test_half_width_characters_count_as_half(text: str, limit: int) -> None:
    """英語は同じ中身で字数が 2 倍ほどになるので、半角は 1,000 字と 240 字まで通す。"""

    def refused(size: int, definition: int) -> list[str]:
        entity = replace(ENTITY, definition=text * definition)
        return problems(replace(CLAIM, text=text * size), entities=(entity,))

    assert refused(500 * limit, 120 * limit) == []
    assert len(refused(500 * limit + 1, 120 * limit)) == 1
    assert len(refused(500 * limit, 120 * limit + 1)) == 1


def test_a_value_cut_to_the_stated_limit_passes() -> None:
    """断られたエージェントは、直し方に書かれた字数まで縮めて渡し直す。その字数で、もう一度断らない。"""

    def refused(size: int, definition: int) -> list[str]:
        entity = replace(ENTITY, definition="a" * definition)
        claim = replace(CLAIM, text="a" * size)
        return snapshot_problems(Snapshot((claim,), (entity,), (SOURCE,)), TODAY)

    def limit(problem: str) -> int:
        return int(re.findall(r"半角は ([\d,]+) 字", problem)[0].replace(",", ""))

    claim, entity = refused(5000, 5000)
    assert [claim[:4], entity[:4]] == ["c1: ", "e1: "]
    assert refused(limit(claim), limit(entity)) == []
    assert len(refused(limit(claim) + 1, limit(entity) + 1)) == 2
    # 覚えるときの直し方にも、取り込むときと同じ字数を書く
    problem = definition_problem("a" * 5000)
    assert problem is not None
    assert limit(problem.advice) == limit(entity)


def test_duplicate_ids_and_names_are_refused() -> None:
    assert problems(CLAIM, CLAIM) == ["主張の番号が重なっている: 1"]
    twin = Entity(2, "RELATE BY NEO4J", (), "別の対象")
    assert problems(CLAIM, entities=(ENTITY, twin)) == [
        "対象の名前か別名が重なっている: relate by neo4j"
    ]


def test_missing_references_are_refused() -> None:
    dangling = replace(
        CLAIM,
        about=(9,),
        cites=(Citation(8, "引用", "2026-11-25"),),
        based_on=(Basis(7, "効いた"),),
        supersedes=6,
    )
    assert problems(dangling) == [
        "c1: 参照の先が無い（e9）",
        "c1: 参照の先が無い（出所 8）",
        "c1: 参照の先が無い（c7）",
        "c1: 参照の先が無い（c6）",
    ]
    call = Call(1, "c", "search", "2026-11-25T07:00:00Z", "q", "ok", (5,), ())
    assert problems(CLAIM, calls=(call,)) == ["呼び出し 1: 参照の先が無い（c5）"]


def test_supersedes_must_be_a_single_line_without_a_loop() -> None:
    a = replace(CLAIM, id=1, supersedes=2, **CLOSED)
    b = replace(CLAIM, id=2, supersedes=1, **CLOSED)
    assert problems(a, b) == ["c1: 置き換えが輪になっている", "c2: 置き換えが輪になっている"]
    old = replace(CLAIM, id=3, **CLOSED)
    assert problems(
        replace(CLAIM, id=1, supersedes=3), replace(CLAIM, id=2, supersedes=3), old
    ) == ["c3 を置き換える主張が 2 つ以上ある"]


def test_closed_claim_needs_all_three_closing_values() -> None:
    half_closed = replace(CLAIM, closed_at="2026-11-25T07:00:00Z")
    assert problems(half_closed) == [
        "c1: 閉じた主張には closed_at・close_reason・valid_to の 3 つが要る"
    ]


def test_closing_date_must_be_well_formed_past_and_not_before_the_start() -> None:
    for valid_to in ("2026/11/20", "2026-11-27", "2026-11-19"):
        assert problems(replace(CLAIM, **{**CLOSED, "valid_to": valid_to})) == ["c1: bad_date"]


def test_closed_claim_without_valid_to_is_refused() -> None:
    no_end = replace(CLAIM, closed_at="2026-11-25T07:00:00Z", close_reason="古い")
    assert problems(no_end) == [
        "c1: 閉じた主張には closed_at・close_reason・valid_to の 3 つが要る"
    ]


def test_duplicate_locator_is_refused() -> None:
    snapshot = Snapshot((CLAIM,), (ENTITY,), (SOURCE, Source(2, SOURCE.locator)))
    assert snapshot_problems(snapshot, TODAY) == [
        "出所の場所が重なっている: https://example.com/releases"
    ]


def test_superseded_claim_must_be_closed() -> None:
    assert problems(replace(CLAIM, supersedes=2), replace(CLAIM, id=2)) == [
        "c2: 置き換えられた主張が閉じていない"
    ]


def test_ids_must_be_positive() -> None:
    assert problems(replace(CLAIM, id=0)) == [f"c0: id は 1〜{2**53} の整数にする"]
    assert len(problems(replace(CLAIM, id=-1))) == 1


def test_duplicate_citation_is_refused() -> None:
    cite = CLAIM.cites[0]
    assert problems(replace(CLAIM, cites=(cite, cite))) == [
        "c1: 同じ出所・引用・日付の組が重なっている"
    ]


def test_entity_name_must_be_a_short_single_line_that_is_not_an_id() -> None:
    for name in ("", "二行の\n名前", "あ" * 121, "E７"):
        assert len(problems(replace(CLAIM, about=()), entities=(replace(ENTITY, name=name),))) == 1


def test_recheck_days_must_be_a_plain_integer_in_range() -> None:
    wrong: tuple[Any, ...] = (True, 30.5, 0, 10**30)
    for days in wrong:
        assert problems(replace(CLAIM, recheck_days=days)) == ["c1: bad_value"]


def test_largest_id_leaves_room_for_the_next_one() -> None:
    assert problems(replace(CLAIM, id=2**53)) == []
    assert problems(replace(CLAIM, id=2**53 + 1)) == [
        f"c{2**53 + 1}: id は 1〜{2**53} の整数にする"
    ]


def test_aliases_follow_the_same_rules_as_names() -> None:
    for alias in ("e5", "", "二行の\u2028別名", "二行の\r別名", "あ" * 121, "末尾に改行\n"):
        entity = replace(ENTITY, aliases=(alias,))
        assert len(problems(replace(CLAIM, about=()), entities=(entity,))) == 1, alias


def test_blank_close_reason_is_refused() -> None:
    blank = replace(CLAIM, **{**CLOSED, "close_reason": "  "})
    assert problems(blank) == ["c1: 閉じた主張には closed_at・close_reason・valid_to の 3 つが要る"]


def test_recheck_days_upper_bound_is_exact() -> None:
    assert problems(replace(CLAIM, recheck_days=36500)) == []
    assert problems(replace(CLAIM, recheck_days=36501)) == ["c1: bad_value"]


def test_refused_claim_comes_with_how_to_fix_it() -> None:
    snapshot = Snapshot((replace(CLAIM, recheck_days=None),), (ENTITY,), (SOURCE,))
    (problem,) = snapshot_problems(snapshot, TODAY)
    assert problem.startswith("c1: no_recheck: 事実には recheck_days")


def test_locators_must_be_in_the_normalized_form() -> None:
    sources = (Source(1, "https://example.com/releases"), Source(2, "Person:山田"))
    found = snapshot_problems(Snapshot(claims=(CLAIM,), entities=(ENTITY,), sources=sources), TODAY)

    assert found == ["出所 2: 場所がそろっていない（そろえた形: person:山田）"]


LONG_FIELDS: list[tuple[Callable[[str], dict[str, Any]], int]] = [
    (lambda text: {"cites": (Citation(1, text, "2026-11-25"),)}, 2000),
    (lambda text: {"based_on": (Basis(2, text),)}, 500),
    (lambda text: {"scope": text}, 120),
    (lambda text: {**CLOSED, "close_reason": text}, 500),
]


@pytest.mark.parametrize(
    ("change", "limit"), LONG_FIELDS, ids=["quote", "effect", "scope", "close_reason"]
)
def test_import_refuses_a_value_one_over_the_length_limit(
    change: Callable[[str], dict[str, Any]], limit: int
) -> None:
    basis = replace(CLAIM, id=2)

    assert problems(replace(CLAIM, **change("あ" * limit)), basis) == []
    assert problems(replace(CLAIM, **change("あ" * (limit + 1))), basis) == ["c1: too_long"]


def test_import_refuses_a_locator_over_2000_characters() -> None:
    url = "https://example.com/"

    def sources(length: int) -> list[str]:
        snapshot = Snapshot((CLAIM,), (ENTITY,), (Source(1, url + "a" * (length - len(url))),))
        return snapshot_problems(snapshot, TODAY)

    assert sources(2000) == []
    assert sources(2001) == [
        "出所 1: too_long: 出所の場所（locator。そろえたあとの形で数える）は 2,000 字までにする"
    ]


def test_import_does_not_limit_the_number_of_sources_of_a_claim() -> None:
    cites = tuple(Citation(1, f"引用 {n}", "2026-11-25") for n in range(21))

    assert problems(replace(CLAIM, cites=cites)) == []


def test_call_record_values_are_cut_at_the_limits() -> None:
    call = NewCall("名" * 121, "search", "2026-11-25T07:00:00Z", "あ" * 2001, "too_long")

    assert clipped(call) == replace(call, client="名" * 120, query="あ" * 2000)
    assert clipped(replace(call, query=None)).query is None
    exact = replace(call, client="名" * 120, query="あ" * 2000)
    assert clipped(exact) == exact
    # 取り込む記録（id・返した主張つき）も、同じに切る
    imported = Call(3, "名" * 121, "search", "2026-11-25T07:00:00Z", "あ" * 2001, "ok", (1,), ())
    assert clipped(imported) == replace(imported, client="名" * 120, query="あ" * 2000)


def test_received_value_is_shown_up_to_100_characters() -> None:
    assert shown("あ" * 100) == "あ" * 100
    assert shown("あ" * 101) == "あ" * 100 + "…"


def test_names_with_invisible_format_characters_are_refused_but_combining_marks_are_not() -> None:
    assert name_problem("pgvector​") is not None
    assert name_problem("pg­vector") is not None
    # 結合文字（Mn）は、正しい名前に使う言語がある
    assert name_problem("Amélie") is None


GONE = Tombstone(
    "claim", 2, "2026-11-25T07:00:00Z", 3, "間違って登録した", "2026-11-25T07:00:00Z", 1, None, None
)
GONE_DOC = Tombstone(
    "doc", 4, "2026-11-25T07:00:00Z", None, "引かれていない", None, None, SOURCE.locator, "direct"
)
SHAPE = (
    f"主張の痕跡は closed_at と 0〜{MAX_ID} の cites を持ち、origin と via は持たない。"
    "文書の痕跡はその逆にする"
)
ORIGIN = (
    "origin は、そろえた形（URL は scheme とホストを小文字にし、# 以降と末尾の / を落とす）で "
    f"{MAX_LOCATOR:,} 字までにする"
)
VIA = "まとめ（origin が空）の via は空、原文の via は direct・reader・given・failed のどれかにする"


def test_tombstones_that_keep_to_the_rules_have_no_problems() -> None:
    assert problems(CLAIM, tombstones=(GONE, GONE_DOC)) == []


@pytest.mark.parametrize(
    ("tombstone", "found"),
    [
        (replace(GONE, kind="note"), "痕跡 note 2: 種類は claim か doc にする"),
        (replace(GONE, id=0), f"痕跡 claim 0: id は 1〜{MAX_ID} の整数にする"),
        (replace(GONE, at="2026-11-25"), "痕跡 claim 2: bad_date"),
        (replace(GONE, closed_at="2026-11-25T07:00:00+09:00"), "痕跡 claim 2: bad_date"),
        (replace(GONE, cites=None), f"痕跡 claim 2: {SHAPE}"),
        (replace(GONE, cites=-1), f"痕跡 claim 2: {SHAPE}"),
        (replace(GONE, origin=""), f"痕跡 claim 2: {SHAPE}"),
        (replace(GONE_DOC, via=None), f"痕跡 doc 4: {SHAPE}"),
        (replace(GONE_DOC, cites=0), f"痕跡 doc 4: {SHAPE}"),
        (replace(GONE, id=1), "c1: 消した主張の痕跡と番号が重なっている"),
        (replace(GONE, id=MAX_ID + 1), f"痕跡 claim {MAX_ID + 1}: id は 1〜{MAX_ID} の整数にする"),
        # 文書の番号は 9 桁まで（ファイルの名前と doc:d の形が受ける長さ）
        (
            replace(GONE_DOC, id=MAX_DOC_ID + 1),
            f"痕跡 doc {MAX_DOC_ID + 1}: id は 1〜{MAX_DOC_ID} の整数にする",
        ),
        (replace(GONE, proposal=0), f"痕跡 claim 2: proposal は 1〜{MAX_ID} の整数か null にする"),
        (
            replace(GONE, proposal=MAX_ID + 1),
            f"痕跡 claim 2: proposal は 1〜{MAX_ID} の整数か null にする",
        ),
        (replace(GONE, cites=MAX_ID + 1), f"痕跡 claim 2: {SHAPE}"),
        (replace(GONE, reason=" "), f"痕跡 claim 2: reason に {MAX_REASON} 字までの理由を書く"),
        (
            replace(GONE, reason="あ" * (MAX_REASON + 1)),
            f"痕跡 claim 2: reason に {MAX_REASON} 字までの理由を書く",
        ),
        (replace(GONE_DOC, origin="https://EXAMPLE.com/releases/"), f"痕跡 doc 4: {ORIGIN}"),
        (replace(GONE_DOC, origin=" 書籍  X "), f"痕跡 doc 4: {ORIGIN}"),
        (
            replace(GONE_DOC, origin="https://example.com/" + "a" * MAX_LOCATOR),
            f"痕跡 doc 4: {ORIGIN}",
        ),
        # urlsplit が読めない取得元も、例外にせず挙げる
        (replace(GONE_DOC, origin="https://["), f"痕跡 doc 4: {ORIGIN}"),
        (replace(GONE_DOC, origin="http://["), f"痕跡 doc 4: {ORIGIN}"),
        (replace(GONE_DOC, origin="HTTP://["), f"痕跡 doc 4: {ORIGIN}"),
        (replace(GONE_DOC, via="Direct"), f"痕跡 doc 4: {VIA}"),
        (replace(GONE_DOC, origin="", via="reader"), f"痕跡 doc 4: {VIA}"),
        (replace(GONE_DOC, origin="", via="failed"), f"痕跡 doc 4: {VIA}"),
        (replace(GONE_DOC, via=""), f"痕跡 doc 4: {VIA}"),
    ],
)
def test_a_tombstone_out_of_the_rules_is_refused(tombstone: Tombstone, found: str) -> None:
    assert problems(CLAIM, tombstones=(tombstone,)) == [found]


@pytest.mark.parametrize(
    "tombstone",
    [
        replace(GONE, id=MAX_ID, proposal=MAX_ID, cites=MAX_ID),
        replace(GONE, proposal=1, cites=0, reason="あ" * MAX_REASON),
        replace(GONE_DOC, id=MAX_DOC_ID),
        replace(GONE_DOC, via="reader"),
        replace(GONE_DOC, via="given"),
        replace(GONE_DOC, via="failed"),
        replace(GONE_DOC, origin="書籍 X"),
        # ちょうど上限の長さの取得元
        replace(GONE_DOC, origin="https://example.com/" + "a" * (MAX_LOCATOR - 20)),
        # まとめは取得元も入り方も空
        replace(GONE_DOC, origin="", via=""),
    ],
)
def test_tombstones_at_the_limits_are_accepted(tombstone: Tombstone) -> None:
    assert problems(CLAIM, tombstones=(tombstone,)) == []


def test_tombstones_of_the_same_kind_and_number_are_refused_but_of_other_kinds_are_not() -> None:
    assert problems(CLAIM, tombstones=(GONE, GONE)) == ["痕跡の種類と番号が重なっている: claim 2"]
    assert problems(CLAIM, tombstones=(GONE, replace(GONE_DOC, id=2))) == []


def test_bases_replacements_and_calls_pointing_to_a_purged_claim_are_named() -> None:
    pointing = replace(CLAIM, based_on=(Basis(2, "版を決めた"),), supersedes=2)
    call = Call(1, "test", "search", "2026-11-25T07:00:00Z", "版", "ok", (2,), ())

    assert problems(pointing, tombstones=(GONE,), calls=(call,)) == [
        "c1: 参照の先が無い（c2。消した主張）",
        "c1: 参照の先が無い（c2。消した主張）",
        "呼び出し 1: 参照の先が無い（c2。消した主張）",
    ]
    # 痕跡の無い番号は、今までどおり番号だけを挙げる
    assert problems(pointing, calls=(call,))[0] == "c1: 参照の先が無い（c2）"


def test_a_claim_citing_a_purged_document_is_refused() -> None:
    claim = replace(CLAIM, cites=(*CLAIM.cites, Citation(2, "まとめの一文", "2026-11-25")))
    snapshot = Snapshot(
        claims=(claim,),
        entities=(ENTITY,),
        sources=(SOURCE, Source(2, "doc:d4")),
        tombstones=(GONE_DOC,),
    )

    assert snapshot_problems(snapshot, TODAY) == ["c1: 消した文書 d4 を出所にしている"]
    assert snapshot_problems(replace(snapshot, tombstones=(replace(GONE_DOC, id=5),)), TODAY) == []
