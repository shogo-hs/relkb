"""主張の本文の数値を出所の原文と照らす印と、remember の知らせ（ADR 0033）。"""

import re
from unittest.mock import Mock, call

import pytest

from relkb.adapters.home import Home, KnowledgeBase

from .conftest import CALLER, content, fact, original

URL = "https://example.com/page"
LINE = "上限は 12,800 円で、手数料は無い"
NUMBERS = "⚠ 数値が原文に無い"
OLD = "⚠ 数値が旧版の原文にしか無い"
OLD_ADVICE = (
    "（過去の値・版についての主張なら、そのままでよい。今の値の主張なら、最新の原文を read_doc で読み、"
    "変わっていれば remember の replaces）"
)


def cite(locator: str, quote: str) -> dict[str, str]:
    return {"locator": locator, "quote": quote}


def marks(kb: KnowledgeBase, query: str) -> list[str]:
    reply = kb.search(CALLER, query)
    return [line.strip().split("（")[0] for line in content(reply.text) if "⚠" in line]


def notices(text: str) -> list[str]:
    return [line.split("（")[0] for line in text.splitlines() if line.startswith("⚠")]


def placed(kb: KnowledgeBase, body: str, origin: str | None) -> str:
    reply = kb.write_doc(CALLER, "資料", body, origin)
    found = re.match(r"(doc:d\d+) を置いた", reply.text)
    assert found is not None, reply.text
    return found[1]


def test_numbers_in_the_original_raise_nothing(kb: KnowledgeBase) -> None:
    original(kb, URL, f"{LINE}\n")

    remembered = kb.remember(CALLER, fact("上限は 12,800 円", sources=[cite(URL, LINE)]))

    assert remembered.ok, remembered.text
    assert notices(remembered.text) == []
    assert marks(kb, "上限") == []


def test_numbers_missing_from_the_original_are_told_on_remember_and_marked_on_search(
    kb: KnowledgeBase,
) -> None:
    original(kb, URL, f"{LINE}\n")

    remembered = kb.remember(
        CALLER, fact("上限は 12,800 円、残高は最大 30 万円と 2.5 倍", sources=[cite(URL, LINE)])
    )

    # 覚えはする（断らない）
    assert remembered.ok, remembered.text
    assert notices(remembered.text) == [f"{NUMBERS}: 30万、2.5"]
    assert marks(kb, "上限") == [f"{NUMBERS}: 30万、2.5"]


def test_a_number_only_in_an_older_original_is_marked_apart(kb: KnowledgeBase) -> None:
    original(kb, URL, f"{LINE}\n最大 30 万円\n", checked="2026-11-24T00:00:00Z")
    original(kb, URL, f"{LINE}\n", checked="2026-11-25T00:00:00Z")

    remembered = kb.remember(CALLER, fact("12,800 円と 30 万円と 75 件", sources=[cite(URL, LINE)]))

    # 30 万円は旧版にだけある（過去の値かもしれない）。75 件はどの版にも無い
    assert notices(remembered.text) == [f"{NUMBERS}: 75", f"{OLD}: 30万"]
    assert marks(kb, "万円") == [f"{NUMBERS}: 75", f"{OLD}: 30万"]
    assert f"{OLD}: 30万{OLD_ADVICE}" in kb.search(CALLER, "万円").text


def test_older_originals_are_not_read_when_the_newest_is_enough(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """版が増えても、検索と、取りに行かない fetch_doc に掛かる時間を増やさない。"""
    body = f"{LINE}\n" + "本文の行です。\n" * 40
    original(kb, URL, f"{body}旧版\n", checked="2026-11-24T00:00:00Z", via="reader")
    original(kb, URL, body, checked="2026-11-25T00:00:00Z", via="reader")
    assert kb.remember(CALLER, fact("上限は 12,800 円", sources=[cite(URL, LINE)])).ok
    read = Mock(wraps=kb.docs.body)
    monkeypatch.setattr(kb.docs, "body", read)

    assert marks(kb, "上限") == []
    assert read.call_args_list == [call(2)]

    kb.fetch_doc.start(CALLER, URL)
    assert read.call_args_list == [call(2), call(2)]


def test_a_number_in_the_newest_original_of_any_url_raises_nothing(kb: KnowledgeBase) -> None:
    other = "https://example.com/other"
    original(kb, URL, f"{LINE}\n最大 30 万円\n", checked="2026-11-24T00:00:00Z")
    original(kb, URL, f"{LINE}\n", checked="2026-11-25T00:00:00Z")
    original(kb, other, "別のページでも上限は 30 万円までと書く\n", checked="2026-11-25T00:00:00Z")

    sources = [cite(URL, LINE), cite(other, "別のページでも上限は 30 万円までと書く")]
    assert kb.remember(CALLER, fact("12,800 円と 30 万円", sources=sources)).ok

    assert marks(kb, "万円") == []


def test_an_unreadable_newest_original_does_not_say_the_number_is_only_old(
    kb: KnowledgeBase, home: Home
) -> None:
    original(kb, URL, f"{LINE}\n最大 30 万円\n", checked="2026-11-24T00:00:00Z")
    original(kb, URL, f"{LINE}\n", checked="2026-11-25T00:00:00Z")
    assert kb.remember(CALLER, fact("12,800 円と 30 万円と 75 件", sources=[cite(URL, LINE)])).ok
    (home.docs / "d2.md").unlink()

    # 最新の本文が読めないので、30 万円も 75 件も、最新に無いとは言えない
    assert [line for line in marks(kb, "万円") if "数値" in line] == []


def test_a_placed_original_counts_and_a_note_does_not(kb: KnowledgeBase) -> None:
    given = placed(kb, f"{LINE}\n", "渡された PDF")
    note = placed(kb, f"{LINE}\n最大 30 万円\n", None)

    # 原文（取得元のある文書）は照らし、まとめの数値は根拠にしない
    remembered = kb.remember(
        CALLER, fact("12,800 円と 30 万円", sources=[cite(given, LINE), cite(note, LINE)])
    )

    assert remembered.ok, remembered.text
    assert notices(remembered.text) == [f"{NUMBERS}: 30万"]


def test_claims_without_an_original_are_not_checked(kb: KnowledgeBase) -> None:
    note = placed(kb, f"{LINE}\n", None)

    # まとめ・ファイルのパス・人の発言だけなら照らす原文が無いので、印を付けない
    remembered = kb.remember(
        CALLER,
        fact(
            "残高は最大 30 万円",
            sources=[cite(note, LINE), cite("person:佐藤", "最大 30 万円です")],
        ),
    )

    assert remembered.ok, remembered.text
    assert notices(remembered.text) == []
    assert marks(kb, "残高") == []


def test_numbers_are_looked_up_in_the_originals_of_every_url(kb: KnowledgeBase) -> None:
    other = "https://example.com/other"
    original(kb, URL, f"{LINE}\n最大 30 万円\n")
    original(kb, other, "振込の手数料はどの銀行でも無料です\n")

    remembered = kb.remember(
        CALLER,
        fact(
            "12,800 円と 30 万円",
            sources=[cite(URL, LINE), cite(other, "振込の手数料はどの銀行でも無料です")],
        ),
    )

    assert remembered.ok, remembered.text
    assert notices(remembered.text) == []
