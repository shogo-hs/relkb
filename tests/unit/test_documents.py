import time
import tracemalloc
import unicodedata
from itertools import islice

import pytest

from relkb.application.use_cases.documents import (
    _CUT_ROOM,
    AROUND,
    _fits,
    _found,
    _from,
    _widest,
)
from relkb.domain.services.documents import (
    MAX_BODY_BYTES,
    body_lines,
    claim_numbers,
    clean_line,
    doc_locator,
    doc_number,
    doc_problems,
    is_repeated,
    locate,
    locate_all,
    locator_problems,
    parse_doc_id,
    quote_in,
    reader_missed,
    stray_numbers,
    url_finder,
)
from relkb.domain.services.rules import Problem


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ("doc:d12", 12),
        ("doc:d1", 1),
        ("Doc:D12", None),
        ("doc:12", None),
        ("doc:d012", None),
        ("doc:d0", None),
        ("doc:d12 ", None),
        ("d12", None),
        ("https://example.com/doc:d12", None),
    ],
)
def test_doc_number_reads_only_the_exact_form(locator: str, expected: int | None) -> None:
    assert doc_number(locator) == expected


def test_doc_locator_is_what_doc_number_reads() -> None:
    assert doc_locator(12) == "doc:d12"
    assert doc_number(doc_locator(7)) == 7


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("doc:d12", 12),
        ("d12", 12),
        ("Ｄ１２", 12),
        (" DOC:D3 ", 3),
        ("d0", None),
        ("doc:12", None),
        ("https://example.com/a", None),
        ("notes/a.md", None),
    ],
)
def test_parse_doc_id_reads_the_number_leniently(value: str, expected: int | None) -> None:
    assert parse_doc_id(value) == expected


def test_locator_problems_refuse_doc_heads_of_the_wrong_shape_and_bare_numbers() -> None:
    assert locator_problems(["doc:d12", "https://example.com/a", "person:佐藤", "docs/a.md"]) == []
    found = locator_problems(["Doc:D12", "ｄｏｃ：12", " doc :d1"])
    # 同じ直し方は 1 つにまとめず、値ごとに出す（受け取った値が違う）
    assert [problem.reason for problem in found] == ["bad_value"] * 3
    assert "doc:d12 の形" in found[0].advice
    assert "Doc:D12" in found[0].advice
    (bare,) = locator_problems(["D12"])
    assert bare.reason == "bad_value"
    assert "doc:d12 の形で書く" in bare.advice
    # 同じ値を 2 回渡しても、不備は 1 つ
    assert len(locator_problems(["d3", "d3"])) == 1
    # d と数字だけでないもの（ファイルの名前など）は出所として通す
    assert locator_problems(["d12.md", "dd12", "d"]) == []
    # 頭は最初の : の前で見る
    assert [p.reason for p in locator_problems(["doc:a:b"])] == ["bad_value"]


def test_clean_line_drops_what_cannot_be_shown() -> None:
    # 改行・タブは空白にし、続く空白は 1 つにまとめる。見えない書式文字は落とす
    assert clean_line(" 題\n名\r\t前\u2028\u200b --> ") == "題 名 前 -->"
    assert clean_line("a\nb") == "a b"
    assert clean_line("a\tb\x00c") == "a bc"
    # 全角の空白は半角の空白にする
    assert clean_line("a　b") == "a b"


def test_doc_problems() -> None:
    assert doc_problems("題", "本文", None) == []
    assert doc_problems("題", "本文", "渡された資料") == []
    assert doc_problems("", " \n", None) == [
        Problem("bad_value", "title に文書の題を書く"),
        Problem("bad_value", "body に本文を書く"),
    ]
    assert [p.reason for p in doc_problems("あ" * 120, "本文", None)] == []
    assert [p.reason for p in doc_problems("あ" * 121, "本文", None)] == ["too_long"]
    assert [p.reason for p in doc_problems("題", "本文", "")] == ["bad_value"]
    assert [p.reason for p in doc_problems("題", "本文", "x" * 2000)] == []
    assert [p.reason for p in doc_problems("題", "本文", "x" * 2001)] == ["too_long"]
    # 本文は UTF-8 のバイト数で上限を見る（1 字 3 バイトの字で、字数では届かない大きさでも断る）
    assert [p.reason for p in doc_problems("題", "x" * MAX_BODY_BYTES, None)] == []
    assert [p.reason for p in doc_problems("題", "x" * (MAX_BODY_BYTES + 1), None)] == ["too_long"]
    assert [p.reason for p in doc_problems("題", "あ" * (MAX_BODY_BYTES // 3 + 1), None)] == [
        "too_long"
    ]
    (url,) = doc_problems("題", "本文", "https://example.com/a")
    assert url.reason == "bad_value"
    assert "fetch_doc でサーバーに取得させて置く" in url.advice


def test_body_lines_split_only_at_line_feeds() -> None:
    assert body_lines("a\nb\n") == ["a", "b"]
    assert body_lines("a\n\n") == ["a", ""]
    assert body_lines("a b\r\nc") == ["a b\r", "c"]
    assert body_lines("") == [""]


def test_reply_helpers_at_their_boundaries() -> None:
    # 行をつなぐ改行も数え、ちょうど枠までは入る
    assert _fits(["ab"], "c", 5) is True
    assert _fits(["ab"], "c", 4) is False
    assert _fits([], "abc", 4) is True
    # 最後の 1 行が枠に入らなければ、その行から続きを読ませる
    assert _from(["a", "b"], (0, 0), 4) == (["1\ta"], ["続きは from_line=2（全 2 行）"])
    assert _from(["a", "b"], (0, 0), 8) == (["1\ta", "2\tb"], [])
    # 前の範囲の終わりにちょうど接する範囲は、1 つにまとめる（… で分けない）
    lines = ["当たり" if n in (0, 41) else "x" for n in range(70)]
    found, footer = _found(lines, "当たり", 100_000)
    assert "…" not in found
    assert (found[0].split("\t")[0], found[-1].split("\t")[0], footer) == ("1", "62", [])
    # 間が 1 行でも空けば、… で分ける
    lines = ["当たり" if n in (0, 42) else "x" for n in range(70)]
    assert _found(lines, "当たり", 100_000)[0][20:23] == ["21\tx", "…", "23\tx"]
    # ちょうど 5 か所なら、ほかにもあるとは書かない
    five = ["当たり" if n % 50 == 0 else "x" for n in range(250)]
    assert _found(five, "当たり", 100_000)[1] == []


def test_numbers_have_at_most_nine_digits() -> None:
    assert doc_number("doc:d999999999") == 999999999
    assert doc_number("doc:d1000000000") is None
    assert parse_doc_id("d1000000000") is None
    assert [p.reason for p in locator_problems(["doc:d1000000000"])] == ["bad_value"]


@pytest.mark.parametrize("start", [0, 7])
def test_a_long_line_is_cut_only_when_the_rest_does_not_fit(start: int) -> None:
    mark = "（8〜{0} 字目。全 {0:,} 字）" if start else ""
    whole = 0
    for size in range(9_300, 9_600):
        rows, footer = _from(["x" * size, "次の行"], (0, start), 9_500)
        expected = f"1\t{'…' if start else ''}{'x' * (size - start)}{mark.format(size)}"
        # 改行の 1 字も入れて枠に収まるなら、切らずに返す
        if len(expected) + 1 <= 9_500:
            assert rows[0] == expected
            whole += 1
        else:
            # 同じ行を、1 つの返事の中で 2 つに分けない
            assert len(rows) == 1
            assert footer[0].startswith("続きは from_line=1, from_char=")
    assert 0 < whole < 300


def test_a_long_line_fills_the_room_left_by_the_lines_before_it() -> None:
    rows, footer = _from([*["x"] * 100, "y" * 20_000], (0, 0), 9_500)

    assert len(rows) == 101
    assert 9_500 - _CUT_ROOM < sum(len(row) + 1 for row in rows) <= 9_500
    assert footer[0].startswith("続きは from_line=101, from_char=")


def test_no_continuation_when_not_one_line_fits() -> None:
    assert _from(["x" * 10], (0, 0), 3) == ([], [])


# 見分けのつかない字（ADR 0025）。エージェントは本文の U+00A0 を普通の空白と見分けて書き写せない
NBSP, ZWSP = "\u00a0", "\u200b"


@pytest.mark.parametrize(
    ("text", "needle", "expected"),
    [
        (f"see Table{NBSP}II now", "Table II", (4, 12)),  # U+00A0 は普通の空白と同じ
        (f"a{ZWSP}b c", "ab c", (0, 5)),  # 幅の無い字は本文の側で飛ばす
        ("ab c", f"a{ZWSP}b c", (0, 4)),  # 探す側でも飛ばす
        ("a \u3000 b", "a b", (0, 5)),  # 空白の仲間の続きは 1 つの空白
        ("a b", "a  b", (0, 3)),
        ("a b", "ab", None),  # 空白があるか無いかは見分ける
        ("ab", "a b", None),
        ("a b", "a c", None),  # ほかの字は 1 字ずつ同じであること
        ("a\nb", "a b", None),  # 改行は空白とみなさない
        ("a\nb", "a\nb", (0, 3)),  # 改行はそのまま比べる（edit_doc の old）
        (f"x{ZWSP}y", ZWSP, (1, 2)),  # 幅の無い字だけなら、そのままの一致で探す
        (f"{ZWSP}x{ZWSP}", ZWSP, (0, 1)),  # 先頭で当たる最初の 1 か所
        ("xy", ZWSP, None),
        # 英語のページの引用符とダッシュは、どの向き・長さの字でも同じとみなす
        ("a ‘b’ “c”", "a 'b' \"c\"", (0, 9)),
        ("isnʼt", "isn’t", (0, 5)),
        ("it's", "it’s", (0, 4)),
        ("a – b — c", "a - b - c", (0, 9)),
        ("non‑stop −5", "non-stop -5", (0, 11)),
        ("a - b", "a — b", (0, 5)),
        ("a'b", 'a"b', None),  # 種類の違う引用符は見分ける
        ("データベース", "データベ-ス", None),  # 長音はダッシュではない
        ("[a]", "'a]", None),
        # 合字（PDF から取り出した本文に多い）は、ばらの字と同じ。位置は元の本文のまま
        ("the ﬁrst workﬂow", "first workflow", (4, 16)),
        ("eﬃcient", "efficient", (0, 7)),
        ("eﬀicient eﬄuent", "efficient effluent", (0, 15)),
        ("ofﬁce", "office", (0, 5)),
        ("first office", "ﬁrst oﬃce", (0, 12)),
        (f"of{ZWSP}f{ZWSP}ice", "office", (0, 8)),
        ("ofice", "office", None),
        ("ofﬁce", "oﬀice", (0, 5)),  # 合字の切れ目は見分けない
        ("the ﬁrst", "irst", (4, 8)),  # 合字の途中から始まる・途中で終わるなら、合字を丸ごと含む
        ("ﬁn ﬁ", "f", (0, 1)),
        # 印を重ねた 2 字の書き方と、1 字の書き方。位置は元の本文のまま
        ("un mode\u0300le", "modèle", (3, 10)),
        ("un modèle", "mode\u0300le", (3, 9)),
        ("カ\u3099イト\u3099", "ガイド", (0, 5)),
        ("fi\u0301n", "fín", (0, 4)),
        ("modele", "modèle", None),  # 印があるか無いかは見分ける
        ("カイト", "ガイド", None),
        ("ガイド", "ガイト", None),  # 印を分けて書いた字も、印の手前で切らない
        (f"か{ZWSP}゙く", "がく", (0, 4)),
        ("ﬁ\u0301n", "fín", (0, 3)),
        ("fín", "ﬁ\u0301n", (0, 3)),
        ("bɔ\u0303 と", "bɔ", (0, 3)),  # 1 字にまとまらない印の手前で終わるなら、印も含む
        ("bɔ\u0303 と", "\u0303 と", (1, 5)),  # 印から始まるときも、印の付いた字を含む
        (f"bɔ{ZWSP}\u0303 と", "bɔ", (0, 4)),
        ("字\u20dd", "字", (0, 2)),  # 並べ替えの順が 0 の印
        ("ｶﾞス", "ｶ", (0, 2)),
        ("👍🏽です", "👍", (0, 2)),
        ("\u0e17\u0e33\u0e07", "\u0e17", (0, 2)),  # タイ文字の「ทำ」
        ("النسبة ٪\u061c12", "٪12", (7, 11)),
        ("記号\u00a0\u3099の例", "記号 ", (0, 4)),
        ("記号 \u2066ABC\u2069", "記号 ", (0, 3)),  # 空白の後ろの、向きの指定は含まない
        (
            "x\u2066abc \u2069y",
            "\u2066abc \u2069",
            (1, 7),
        ),  # そのまま写したなら、端の見えない字も含む
        ("x\u2066abc \u2069y", "abc ", (2, 6)),
        (f"か\u3099か{ZWSP}か", f"か{ZWSP}", (2, 4)),
        ("❤\ufe0f", "❤", (0, 1)),  # 見た目を選ぶだけの字は、字の一部と数えない
        ("a\u0315\u0301", "\u0315", (0, 3)),
        ("\u1100\u1161\u11a8", "각", (0, 3)),
        ("각", "\u1100\u1161\u11a8", (0, 1)),
        ("A\u034f\u030a", "Å", None),  # U+034F は飛ばさない（字数の下限には数えるため）
        # 印の長い続きでも、後ろの位置がずれない
        ("a" + "\u0301" * 100 + "xx", "x", (101, 102)),
        ("a" + "\u0301" * 101 + "xx", "x", (102, 103)),
        ("a" + "\u0301" * 301 + "x", "x", (302, 303)),
        ("a  b", " b", (1, 4)),
        (f"a {ZWSP} b", f"a{ZWSP} ", (0, 4)),  # 空白で終われば、続きの終わりまで
        (f"a{ZWSP} b", "a", (0, 1)),
    ],
)
def test_locate_treats_only_look_alike_characters_as_the_same(
    text: str, needle: str, expected: tuple[int, int] | None
) -> None:
    assert locate(text, needle) == expected


@pytest.mark.parametrize(
    ("text", "needle", "expected"),
    [
        ("ab ab ab", "ab", [(0, 2), (3, 5), (6, 8)]),
        ("ab", "c", []),
        ("ああああああ", "ああ", [(0, 2), (2, 4), (4, 6)]),  # 重ならないように返す
        (f"a b a{NBSP}b a  b", "a b", [(0, 3), (4, 7), (8, 12)]),
        ("がかか\u3099が", "が", [(0, 1), (2, 4), (4, 5)]),
        ("ﬁn ﬃ f", "f", [(0, 1), (3, 4), (5, 6)]),  # 1 つの合字の中で 2 回当たっても 1 か所
        ("ﬁﬁ", "if", [(0, 2)]),
        ("ﬁf", "f", [(0, 1), (1, 2)]),
        ("  a  a", " a", [(0, 3), (3, 6)]),
        (f"{ZWSP}ab{ZWSP}ab", f"{ZWSP}ab", [(0, 3), (3, 6)]),  # 写した端の見えない字も含む
        (f"{ZWSP}a{ZWSP}a{ZWSP}", f"{ZWSP}a{ZWSP}", [(0, 3), (3, 5)]),  # その字も 1 回だけ
        ("ab c", f"ab{ZWSP}", [(0, 2)]),  # 本文に無ければ、範囲は広げない
        (f"a{ZWSP}b{ZWSP}", ZWSP, [(1, 2), (3, 4)]),
    ],
)
def test_locate_all_returns_every_place_in_order(
    text: str, needle: str, expected: list[tuple[int, int]]
) -> None:
    # 同じ当たりを返し続ける壊れ方のとき、落ちる前にメモリを使い切らないよう、数を区切って受ける
    assert list(islice(locate_all(text, needle), len(expected) + 1)) == expected
    assert locate(text, needle) == (expected[0] if expected else None)


@pytest.mark.parametrize(
    ("text", "needle", "expected"),
    [
        (f"a b a{NBSP}b", "a b", True),
        ("a b", "a b", False),
        ("a b", "c", False),
        ("ああああ", "あああ", True),  # 重なる所も数える
        ("がかか\u3099", "が", True),
        ("がか", "が", False),
        ("a  b", " b", False),  # 空白の続きは 1 か所
        (f"a {ZWSP} b", " b", False),
        ("ﬁn in", "in", True),  # 合字の途中に当たる所も数える
        ("ﬀf", "ff", True),
        ("ﬀ", "ff", False),
        (f"{ZWSP}x{ZWSP}", ZWSP, True),
        (f"x{ZWSP}", ZWSP, False),
        ("x", ZWSP, False),
    ],
)
def test_is_repeated_counts_look_alike_and_overlapping_places(
    text: str, needle: str, expected: bool
) -> None:
    assert is_repeated(text, needle) is expected


def test_quote_in_looks_within_one_line_and_allows_look_alike_spaces() -> None:
    body = f"前置き\nTable{NBSP}II の表\n"

    assert quote_in(body, "Table II の表")
    assert not quote_in(body, "Table III の表")
    # 改行をまたがず、改行を含む引用は当たらない
    assert not quote_in(body, "前置き Table II")
    assert not quote_in(body, "前置き\nTable")


@pytest.mark.parametrize(
    ("body", "quote", "expected"),
    [
        ("書いた か\u3099", "書いた か", False),  # 2 字で書いた「が」の印の手前では切らない
        ("書いた が", "書いた か", False),
        ("書いた か\u3099", "書いた が", True),
        ("書いた か\u3099\n書いた か", "書いた か", True),
        (f"書いた か{ZWSP}\u3099", "書いた か", False),
        ("か\u3099 と", "\u3099 と", False),
        ("東京の担当", "東京\u034f\u034f", False),  # 10 字の下限に数える字は、飛ばさない
        ("the ﬁle was deleted", "ile was deleted", True),  # 画面で読める字の並びで見る
        ("ﬁ\u0301n", "fín", True),
        (f"a{ZWSP}b", ZWSP, True),
        ("ab", ZWSP, False),
    ],
)
def test_quote_in_agrees_with_locate(body: str, quote: str, expected: bool) -> None:
    assert quote_in(body, quote) is expected
    assert quote_in(body, quote, new=True) is expected
    assert (locate(body, quote) is not None) is expected


def test_quotes_taken_from_glued_or_spaced_cells_still_match_a_tabbed_row() -> None:
    row = "Claude Opus\t$8 USD / MTok\t$40 USD / MTok\n"

    # 前の取り方の原文では、表のマスが区切り無しでつながっていた（ADR 0026）
    assert quote_in(row, "Claude Opus$8 USD / MTok$40 USD / MTok")
    assert quote_in(row, "Claude Opus $8 USD / MTok $40 USD / MTok")
    assert quote_in(row, "Claude Opus\t$8 USD / MTok")
    assert not quote_in(row, "Claude Opus $8 USD / MTok$41")
    assert not quote_in(row, "$40 USD / MTok\n")


def test_a_new_quote_cannot_join_two_cells() -> None:
    row = "売上は 12\t34 百万円\n"

    assert quote_in(row, "売上は 1234 百万円")
    assert not quote_in(row, "売上は 1234 百万円", new=True)
    assert quote_in(row, "売上は 12 34 百万円", new=True)


# 主張の本文の数値と原文（ADR 0033）


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("出所 1,499 個のうち 67.0% と 88.3%", ["1,499", "67.0", "88.3"]),
        ("同じ数 12 と 12", ["12"]),
        # 日付・年・月日・時刻・年の範囲・arXiv の番号は照らさない
        ("2026-12-11 に読んだ。2026-06 時点", []),
        ("2025 年 4 月 10 日、5 月 21 日ごろ、14:43", []),
        ("2005-2024 の期間と 2025-2029年度", []),
        ("arXiv 2603.00822 と 2610.21614v2", []),
        # 1 桁の数と、名前や番号の一部は照らさない
        ("2 つの層と 3 段階", []),
        ("c4541・GPT-5・4B・12B・1.7M・doc:d3353・No.1463・#55", []),
        ("C-12 の型と、型 X-12", []),
        # 外した数値の後ろも見る。先頭の数値は、本文の末尾の字と比べない
        ("c4541 で 12,800 円", ["12,800"]),
        ("12 件の例は x", ["12"]),
        ("-45.4% は A", ["45.4"]),
        # 外した日付・時刻の場所は空白にし、前後の字をつなげない
        ("X14:45 25 件", ["25"]),
        ("CVE-2024-29510 と RTX 3090", []),
        # 英語の語の後ろでも、小数は照らす。前に記号が無い負の数も照らす
        ("SM 8.6 と MMAU 78.40%（-45.4%）", ["8.6", "78.40", "45.4"]),
        # 版番号は 1 つの塊、万は数値に付けて返す
        ("llama-cpp-python 0.3.37 と 版 3.0.0", ["0.3.37", "3.0.0"]),
        ("約 7,600 万ページと 320万件", ["7,600万", "320万"]),
        ("320 万件 ab", ["320万"]),
        # 万の付いた 1 桁は照らす（3 万は 1 桁の数ではない）
        ("3 万円", ["3万"]),
        # 全角は半角にそろえる
        ("１２，８００円", ["12,800"]),
    ],
)
def test_claim_numbers_picks_the_numbers_to_check(text: str, expected: list[str]) -> None:
    assert claim_numbers(text) == expected


@pytest.mark.parametrize(
    ("text", "body", "expected"),
    [
        ("12,800 円", "返金 12,800 円", []),
        ("1,499 個", "1499 sources", []),
        ("13,821 人", "13 821 people", []),
        ("0.15 ドル", "the lesser of $.15 or 75%", []),
        ("７６ 点", "76 points", []),
        ("7,600 万ページ", "about 76 million pages", []),
        ("320 万件", "3.2M calls", []),
        ("170 万トークン", "170万トークン", []),
        ("1,000 万件", "10 million", []),
        ("50 万件", "0.5 million", []),
        ("12.50 万件", "0.125 million", []),
        ("1,000 万件", "1 million", ["1,000万"]),
        # 前後に数字がつながるものは別の数値
        ("12 件", "12,800 件", ["12"]),
        ("2.5 倍", "2.55 倍", ["2.5"]),
        # 桁区切りの空白は読むが、表の隣のマス（タブ）はつなげない
        ("1,200 件", "1\t200", ["1,200"]),
        ("25 件", "125 件", ["25"]),
        ("0.15 ドル", "10.15 ドル", ["0.15"]),
        ("76 万", "176 million", ["76万"]),
        ("3.0.0", "3.0.01", ["3.0.0"]),
        ("12,800 円と 30 万円", "12,800 円", ["30万"]),
    ],
)
def test_stray_numbers_lists_the_numbers_missing_from_every_body(
    text: str, body: str, expected: list[str]
) -> None:
    assert stray_numbers(text, [body]) == expected


PAGE = (
    "It supports 200 concurrent connections. The rate limit is 10. The run took 30 minutes and used "
    "8 workers. The model scored 59% on MMLU. It uses 2,100 tokens. The limit is 1,000 req/min. "
    "The card has 24 GB of memory and costs $1,599. See Section 4 of the 2019 paper."
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # ふつうの語の後ろの整数は照らす
        ("The API supports 500 concurrent connections.", ["500"]),
        ("The rate limit is 60.", ["60"]),
        ("The run took 45 minutes and used 12 workers.", ["45", "12"]),
        ("It uses 1200 tokens per call.", ["1200"]),
        ("The API supports 200 connections and 1000 requests per minute.", []),
        # 文の頭の語は大文字で始まるので、名前とはみなさない
        ("Over 500 teams use it. About 300 of them pay.", ["500", "300"]),
        # % の付いた数値は、名前の後ろでも照らす
        ("The model scored 95% on MMLU.", ["95"]),
        ("It reached MMLU 95% last week.", ["95"]),
        # 名前の後ろの整数は番号とみなす
        ("The RTX 3090 has 24 GB of memory.", []),
        ("RTX 3090 cards run on Windows 11, as Figure 12 shows.", []),
        ("It needs an iPhone 17 or later.", []),
        # 日付と、添えられた年は照らさない
        ("As of December 22, 2026, the limit is 1,000 req/min.", []),
        ("As of Dec. 22, 2026, the limit is 1,000 req/min.", []),
        ("The limit was 1,000 on 22 December 2026 and on the 22nd of Dec.", []),
        ("Checked on 12/22/2026 and again on 22-Dec-2026.", []),
        ("The limit is 1,000 req/min (2026 pricing).", []),
        ("In Q3 2026, the limit is 1,000 req/min.", []),
        ("The 2025/26 and 2025-2027 plans keep it, as did May 5–17, 2026.", []),
        ("Since January 2026 it supports 200 connections.", []),
        # 年に見えても、数量は照らす
        ("The default is 2048 tokens, or 2000 in Sept. 2026.", ["2048", "2000"]),
        ("It costs $2025 and serves 2,026 users.", ["2025", "2,026"]),
        ("In March 5,000 users signed up.", ["5,000"]),
        ("On May 5 the limit rose to 1500 requests.", ["1500"]),
        ("On May 5 1500 requests failed.", ["1500"]),
        # 外した日付の場所は空白にし、前の名前と後ろの数値をつなげない
        ("In Q3-Dec 2026 500 teams joined.", ["500"]),
    ],
)
def test_numbers_in_english_sentences(text: str, expected: list[str]) -> None:
    assert stray_numbers(text, [PAGE]) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("上限は port 8455 番で、In 2026 の RTX 3090 と MMLU 95%", []),
        ("2026 件（2025 pricing）と Dec. 22, 2026", ["2026", "2025", "22"]),
        # 日本語の字が、照らさない日付の中にしか無くても、日本語の文として読む
        ("2026 年 4 月: port 8455, 2025 pricing", ["2025"]),
    ],
)
def test_english_words_in_a_japanese_sentence_are_read_as_before(
    text: str, expected: list[str]
) -> None:
    # 日本語の文では、数値の前の英語の語は名前のことが多いので、語の形で分けない
    assert claim_numbers(text) == expected


def test_stray_numbers_looks_at_every_body() -> None:
    assert stray_numbers("12,800 円と 30 万円", ["12,800 円", "上限 30 万円"]) == []
    assert stray_numbers("12,800 円", []) == ["12,800"]


@pytest.mark.parametrize(
    ("origin", "body"),
    [
        ("https://example.com/a", "見た https://example.com/a。次"),
        ("https://example.com/a", "https://example.com/aを見た"),
        ("https://example.com/a", "https://example.com/a２０２６年に見た"),
        ("https://example.com/a", "https://example.com/a."),
        ("https://example.com/a", "https://example.com/a?!"),
        ("https://example.com/a", "https://example.com/a/#top"),
        ("https://example.com/a", "[題](https://example.com/a)s"),
        ("https://example.com/a", "[https://example.com/a](https://example.com/b)"),
        ("https://example.com/a", "[https://example.com/a][1]"),
        ("https://example.com/a", "https://example.com/a[^1]"),
        ("https://example.com/a", "**https://example.com/a**"),
        ("https://example.com/a", "_https://example.com/a_"),
        ("https://example.com/a", "~~https://example.com/a~~"),
        ("https://example.com/a", "==https://example.com/a=="),
        ("https://example.com/a", "|https://example.com/a|次の欄|"),
        ("https://example.com/a", "https://example.com/a,https://example.com/b"),
        ("https://example.com/a", "https://example.com/a;https://example.com/b"),
        ("https://example.com/a", "&lt;https://example.com/a/&gt;"),
        # すぐ後ろに別の URL が続けば、間に何があっても、前の URL はそこで終わっている
        ("https://example.com/a", "https://example.com/ahttps://example.com/b"),
        ("https://example.com/a", "https://example.com/a/http://example.com/b"),
        ("https://example.com/a", "https://example.com/a-https://example.com/b"),
        # ホストの大文字・スキームと `www.` の違いと、スキームを省いた形
        ("https://example.com/a", "HTTP://Example.com/a"),
        ("https://example.com/a", "example.com/a を見た"),
        ("https://example.com/a", "…example.com/a"),
        ("https://example.com/a", "続きは...example.com/a"),
        ("https://example.com/a", "出典-example.com/a"),
        ("https://example.com/a", "git+https://example.com/a@v1"),
        ("https://example.com/a", "https://www.example.com/a"),
        ("https://www.example.com/a", "example.com/a を見た"),
        ("https://www.example.com/", "出典: example.com（2026-12-01 に見た）"),
        ("https://example.com/", "見たのは example.com."),
        ("https://example.com:8080/a", "example.com:8080/a"),
        ("http://www.local/a", "www.local/a"),
        # ホストの頭でない `www.` は、URL の終わりと、文の終わりの点
        ("https://example.com/www", "The site is https://example.com/www. It is new."),
        # URL の中の記号は、Markdown や HTML のために書き換えてあっても、そのままでも読む
        ("https://example.com/a_b", r"https://example.com/a\_b"),
        ("https://example.com/a?x=1&y=2", "https://example.com/a?x=1&amp;y=2"),
        ("https://example.com/Moore's_law", "https://example.com/Moore's_law"),
        ("https://example.com/Moore's_law", "https://example.com/Moore&#x27;s_law"),
        ("https://example.com/a", "https://example.com/a&nbsp;text"),
        (
            "https://example.com/a",
            "&amp;lt;a href=&amp;quot;https://example.com/a&amp;quot;&amp;gt;",
        ),
        ("https://example.com/a?x=1&copy=2", "https://example.com/a?x=1&amp;copy=2"),
        ("https://example.com/1*a,b.png", "https://example.com/1*a,b.png"),
        ("https://example.com/A_(b)", "(https://example.com/A_(b))"),
        ("https://example.com/A_(b)", "https://example.com/A_%28b%29"),
        # ASCII でない字は、そのままと %E6 の形のどちらで書いてあっても、同じ URL
        ("https://example.com/東京", "https://Example.com/東京の天気"),
        ("https://example.com/東京", "https://example.com/%E6%9D%B1%E4%BA%AC"),
        ("https://example.com/%E6%9D%B1%E4%BA%AC", "https://example.com/東京を見た"),
        ("https://example.com/が", f"https://example.com/{unicodedata.normalize('NFD', 'が')}"),
        # ASCII でない字を含む URL は、後ろに英数字が続いても、地の文かもしれないので、書かれているほうに数える
        ("https://example.com/東京", "https://example.com/東京2026年に見た"),
        ("https://example.com/東京", "https://example.com/東京.Then read on"),
        # 取得元は、末尾と `?` の前の `/` を落とした形で比べる
        ("https://example.com/search/?q=東京", "https://example.com/search/?q=東京"),
        ("https://example.com/a//?x=1", "https://example.com/a//?x=1"),
        # 見えない字は、URL の中にあっても（取得元からは落としてある）、URL の終わりにあっても読む
        (f"https://example.com/{ZWSP}long", f"https://example.com/{ZWSP}long"),
        ("https://example.com/a", f"https://example.com/a{ZWSP}text"),
        ("https://example.com/", "https://example.com を見た"),
        # ホスト名に `.` が無くても、ASCII でなくても読む
        ("http://localhost:8080/a", "http://localhost:8080/a を見た"),
        ("https://例え.jp/a", "https://例え.jp/aを見た"),
    ],
)
def test_an_origin_written_in_a_note_is_found_in_any_style(origin: str, body: str) -> None:
    others = {"https://example.com/other", "議事録"}
    # 返すのは、渡された取得元そのもの
    assert url_finder({origin, *others})(f"議事録から。{body}\n") == {origin}


@pytest.mark.parametrize(
    ("origin", "body"),
    [
        ("https://arxiv.org/abs/2401.00001", "GEPA（2401.00001）を読んだ"),
        ("https://arxiv.org/abs/2401.00001", "arXiv:2401.00001"),
        ("https://arxiv.org/abs/2401.00001", r"[arXiv 2401\.00001]"),
        ("https://arxiv.org/abs/2401.00001", "2401.\u200b00001"),
        # 版（v2）は見分けない
        ("https://arxiv.org/abs/2401.00001", "arXiv 2401.00001v3 の 3 章"),
        ("https://arxiv.org/pdf/2401.00001v2.pdf", "2401.00001"),
        # 2014 年までの番号は、点の後ろが 4 桁
        ("https://arxiv.org/html/1412.3555", "GRU（1412.3555）"),
        # 2007 年までの番号。分野の書き方は 2 通りある
        ("https://arxiv.org/abs/hep-th/9901001", "hep-th/9901001 を読んだ"),
        ("https://arxiv.org/abs/math/0211159v1", "arXiv:math.DG/0211159"),
        # 同じ論文の、別のページ
        ("https://arxiv.org/pdf/2401.00001", "https://arxiv.org/abs/2401.00001"),
        ("https://papers.example/2401.00001", "arXiv:2401.00001"),
    ],
)
def test_a_paper_written_by_its_number_in_a_note_is_found(origin: str, body: str) -> None:
    others = {"https://arxiv.org/abs/2401.00002", "https://arxiv.org/abs/hep-th/9901002"}
    assert url_finder({origin, *others})(f"論文は {body}\n") == {origin}


@pytest.mark.parametrize(
    "body",
    [
        "2401.000012",
        "12401.00001",
        "2401.0000",
        "240100001",
        "9901001",
        "hep-th/99010012",
        "01/9901001",
    ],
)
def test_a_number_that_only_contains_the_number_of_a_paper_is_another_one(body: str) -> None:
    papers = {"https://arxiv.org/abs/2401.00001", "https://arxiv.org/abs/hep-th/9901001"}
    assert url_finder(papers)(f"値は {body} だった") == set()


def test_every_origin_of_the_same_page_is_found() -> None:
    same = {"http://example.com/a", "https://example.com/a", "https://www.example.com/a/"}
    assert url_finder({*same, "https://example.com/b"})("https://example.com/a") == same
    paper = {f"https://arxiv.org/{page}" for page in ("abs/2401.00001", "pdf/2401.00001v2")}
    assert url_finder({*paper, "https://arxiv.org/abs/2401.00002"})("2401.00001") == paper


@pytest.mark.parametrize(
    "body",
    [
        "https://example.com/ab",
        "https://example.com/a1",
        "https://example.com/a&b=1",
        "https://example.com/a/b",
        "https://example.com/a.md",
        "https://example.com/a?page=2",
        "https://example.com/a-b",
        "https://example.com/a_b",
        "https://example.com/a%62",
        "https://example.com",
        "https://example.org/a",
        "https://sub.example.com/a",
        "sub.example.com/a と sub-example.com/a",
        "example.com/a/b と example.com",
        "&#" + "1" * 5_000 + ";",
        "a",
        "",
    ],
)
def test_a_longer_or_different_url_is_not_taken_for_the_origin(body: str) -> None:
    assert url_finder({"https://example.com/a"})(body) == set()


def test_an_origin_that_wraps_another_url_is_a_page_of_its_own() -> None:
    saved = "https://archive.example/2026/https://example.com/a"
    find = url_finder({saved})

    assert find(f"控えは {saved} にある") == {saved}
    assert find("https://example.com/a を見た") == set()


@pytest.mark.parametrize(
    "tail",
    [
        ")" * 200_000,
        "/" * 200_000,
        "https://" * 25_000,
        "a." * 100_000,
        "a-" * 100_000,
        "%" * 200_000,
        "&a" * 100_000,
        "www." * 50_000,
        f"{ZWSP}/" * 100_000,
    ],
)
def test_searching_urls_does_not_hang_on_a_long_run_of_marks(tail: str) -> None:
    # 記号の並びのどこからでも読み直すと、時間が字数の 2 乗で延びる（20 万字で 20 秒を超える）
    find = url_finder(
        {"https://example.com/a", *(f"https://example.com/{'b' * n}" for n in range(200))}
    )
    started = time.process_time()

    assert "https://example.com/a" in find(
        f"https://example.com/a {tail} https://example.com/a{tail}"
    )
    assert time.process_time() - started < 2


def test_a_quote_that_starts_with_a_space_is_quick_to_check() -> None:
    # 途中の空白のどこからでも比べると、長さの 2 乗の時間がかかる
    started = time.perf_counter()

    assert locate(" " * 200_000 + "x", " abcdefghijk") is None

    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("a" * 100_000, "a" * 10_000 + "b"),
        ("’" * 100_000, "'" * 10_000 + "b"),
        ("ﬁ" * 50_000, "i" + "fi" * 5_000 + "b"),
        ("が" * 50_000 + f"か{ZWSP}い" + "が" * 50_000, "が" * 50_001),
        ("é" * 50_000, "é" * 10_000 + "e"),
        (f" {ZWSP}" * 50_000, " á̱bcdefgh"),
        (" " * 100_000, f"{ZWSP} abcdefghijk"),
    ],
    ids=["same", "quotes", "inside-ligatures", "voiced", "marks", "gaps", "hidden-first"],
)
def test_a_long_run_of_the_same_characters_is_quick_to_check(text: str, needle: str) -> None:
    # 続きのどこからでも比べ直すと、本文×引用の時間がかかる（10 万字で 30 秒を超える）
    started = time.process_time()

    assert locate(text, needle) is None
    assert time.process_time() - started < 2


def test_every_letter_that_unicode_joins_keeps_the_place_after_it() -> None:
    # Unicode の版が上がって、まとまる字が増えたときに気づく
    split = [
        parts
        for char in map(chr, range(0x110000))
        if len(parts := unicodedata.normalize("NFD", char)) > 1
    ]
    split.append("\U00016d67\U00016d68")

    assert len(split) > 10_000
    assert [
        parts for parts in split if locate(f"{parts}x", "x") != (len(parts), len(parts) + 1)
    ] == []


def test_long_texts_are_not_kept_in_memory() -> None:
    tracemalloc.start()
    try:
        for n in range(5):
            assert locate(" " * (1_000_000 + n) + "x", "x") is not None
            assert locate("x", "é" * (1_000_000 + n)) is None
        assert tracemalloc.get_traced_memory()[0] < 1_000_000
    finally:
        tracemalloc.stop()


def test_a_match_at_the_end_of_a_long_run_is_quick_to_find() -> None:
    started = time.process_time()

    assert locate("a" * 100_000 + "b", "a" * 10_000 + "b") == (90_000, 100_001)
    assert locate("あ" * 1_000_000 + "b", "あb") == (999_999, 1_000_001)
    assert time.process_time() - started < 1


@pytest.mark.parametrize("gap", ["x", " ", "ﬁ"])
def test_every_place_in_a_long_line_is_found_in_one_pass(gap: str) -> None:
    # 当たりごとに、行の残りへ当て直したり、同じ字の続きを写したりすると、行の長さ×当たりの数の時間がかかる
    # （頭の空白 2 つが無いと、行の全部が 1 つの続きになり、写しは起きない）
    line = "  " + f"検索{gap}" * 100_000
    started = time.process_time()

    places = list(islice(locate_all(line, "検索"), 100_001))

    assert time.process_time() - started < 2
    assert (len(places), places[-1]) == (100_000, (299_999, 300_001))


def test_many_quotes_from_one_long_line_are_quick_to_check() -> None:
    # 引用ごとに長い行をそろえ直すと、行の長さ×引用の数の時間がかかる
    line = "a" * 800_000
    started = time.process_time()

    assert all(quote_in(line, "a" * n) for n in range(10, 1_010))
    assert time.process_time() - started < 0.2


@pytest.mark.parametrize(
    ("text", "body", "expected"),
    [
        ("The plan costs USD 90 a month.", "The plan costs USD 40 a month.", ["90"]),
        ("料金は USD 90。", "The plan costs USD 40 a month.", ["90"]),
        ("USD 90 is the monthly price.", "The plan costs USD 40 a month.", ["90"]),
        ("Usage was 12.5 million in May 13.5 million.", "12.5 million", ["13.5"]),
        ("Churn rose in March 35% to a peak.", "Churn was 30%.", ["35"]),
        ("Acme had in May 12 million users.", "Acme had 11 million users.", ["12"]),
        ("Released on May 12, 2026 with 40 fixes.", "40 fixes", []),
        # 小数の部分が 0 だけなら、有っても無くても同じ
        ("It costs $15 per seat.", "$15.00 per seat", []),
        ("It costs $15.00 per seat.", "$15 per seat", []),
        ("It costs $15 per seat.", "$15.05 per seat", ["15"]),
        ("It costs $2.5 per seat.", "$2.50 per seat", []),
        ("It costs $2.50 per seat.", "$2.5 per seat", []),
        # 省いてよいのは末尾の 0 だけ
        ("It costs $2.55 per seat.", "$2.5 per seat", ["2.55"]),
        ("It costs $2.505 per seat.", "$2.5 per seat", ["2.505"]),
        # 1 桁の 5.0 は、記号が無ければ、図の番号や個数の 5 とは別
        ("It costs $3.00 per seat.", "$3 per seat", []),
        ("The error rate was 5.0%.", "The error rate was 7.2% (see Figure 5).", ["5.0"]),
        ("It took 3.0 seconds.", "It took 3.00 seconds.", []),
        # 32 以上は日ではない
        ("In March 45 engineers joined.", "In March 54 engineers joined.", ["45"]),
        ("It opened on March 31 with 40 seats.", "40 seats", []),
        # 通貨の記号が無ければ、版の番号のことがあるので区別する
        ("It needs version 3.1 of it.", "version 3.10", ["3.1"]),
        ("It needs version 3.10 of it.", "version 3.1", ["3.10"]),
        ("The rate was 0.0 last year.", "The rate was 5 last year.", ["0.0"]),
    ],
)
def test_english_prices_and_dates_are_told_apart(text: str, body: str, expected: list[str]) -> None:
    assert stray_numbers(text, [body]) == expected


def test_widest_counts_a_newline_per_line_and_may_fill_the_budget() -> None:
    rows = [(0, "HHHH"), (1, "xxxx")]

    assert _widest(rows, 10) == AROUND
    assert _widest(rows, 9) == 0


def test_found_never_drops_a_hit_while_it_shows_lines_around_the_others() -> None:
    lines = ["HIT" if n % 10 == 4 else "x" * 9 for n in range(50)]

    for budget in range(30, 700):
        shown, footer = _found(lines, "HIT", budget)
        # 離れた当たりを分ける「…」も字数に入る
        assert sum(len(line) + 1 for line in shown) <= budget
        if any("x" in line for line in shown):
            assert sum("HIT" in line for line in shown) == 5, budget
            assert not any("省いた" in line for line in footer)


# 変換サービスの返り（ADR 0026）

NOT_FOUND = "Target URL returned error 404: Not Found"
FORBIDDEN = "Target URL returned error 403: Forbidden"
CAPTCHA = (
    "This page maybe requiring CAPTCHA, please make sure you are authorized to access this page."
)
LOADING = "This page maybe not yet fully loaded, consider explicitly specify a timeout."
LINK = f"[次へ](https://example.com/{'a' * 300})"


def answer(content: str, *warnings: str) -> str:
    """変換サービスの返りの形にする。頭の欄（題・URL・警告）だけで 200 字を超える。"""
    lines = "".join(f"Warning: {warning}\n" for warning in warnings)
    url = "https://example.com/" + "a" * 200
    return f"Title: 窓口の案内\n\nURL Source: {url}\n\n{lines}\nMarkdown Content:\n{content}"


@pytest.mark.parametrize(
    ("text", "missed"),
    [
        # 相手が 404・410 を返したページは、長くても本文ではない（案内や一覧の付いた「見つかりません」）
        (answer("あ" * 5000, NOT_FOUND), True),
        (answer("あ" * 5000, "Target URL returned error 410: Gone"), True),
        (answer("あ" * 5000, CAPTCHA, NOT_FOUND), True),
        # ほかのエラーと機械よけの警告は、中身が取れていることもあるので長さで決める
        (answer("あ" * 1999, FORBIDDEN), True),
        (answer("あ" * 2000, FORBIDDEN), False),
        (answer("あ" * 1999, CAPTCHA), True),
        (answer("あ" * 2000, CAPTCHA), False),
        (answer("あ" * 2000, FORBIDDEN, CAPTCHA), False),
        (answer("あ" * 1995 + LINK, FORBIDDEN), True),
        (answer("あ" * 1996 + LINK, FORBIDDEN), False),
        (answer('{"error": "forbidden"}', FORBIDDEN), True),
        # 警告が無ければ、頭の欄・リンク先・前後の空白を除いた中身だけを 200 字と比べる
        (answer(""), True),
        (answer("\n " + "あ" * 199 + " \n"), True),
        (answer("あ" * 200), False),
        (answer(f"!{LINK}"), True),
        (answer("あ" * 199, LOADING), True),
        (answer("あ" * 200, LOADING), False),
        # 短い JSON は、それで全部
        (answer('{"status": "ok"}'), False),
        (answer("[1, 2]"), False),
        (answer('{"body": "[次へ](https://example.com/)"}'), False),
        # リンク 1 つだけの返りは、リンク先を外すと JSON の配列に見える
        (answer("[](https://example.com/)"), True),
        (answer("[1](https://example.com/)"), True),
        (answer("[a](" + "[" * 100_000 + ")"), True),
        (answer("404"), True),
        (answer('"ok"'), True),
        # 頭の欄を入れても 200 字に届かない返りは、JSON でも断る
        ("Title: x\n\nMarkdown Content:\n{}", True),
        # 中身に写された警告は、このページの警告ではない
        (answer("あ" * 200 + f"\nWarning: {NOT_FOUND}\n"), False),
        # 頭の欄の無い返り（別の変換サービス）
        ("あ" * 199, True),
        ("あ" * 200, False),
        (f"Warning: {NOT_FOUND}\n" + "あ" * 200, False),
        ("返りの例を載せたページ\n" + answer("", NOT_FOUND), False),
    ],
)
def test_a_reader_answer_without_the_body_of_the_page_is_missed(text: str, missed: bool) -> None:
    assert reader_missed(text) is missed
