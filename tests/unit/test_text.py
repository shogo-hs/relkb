import sys
import unicodedata
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from relkb.application.use_cases.remember import SIMILAR
from relkb.domain.services.ranking import (
    dice,
    fuse,
    name_likeness,
    split_by_match,
    word_dice,
)
from relkb.domain.services.tokenize import (
    camel_names,
    index_text,
    index_tokens,
    query_tokens,
    search_terms,
    stem,
)
from relkb.domain.value_objects.dates import is_stamp, to_date, to_stamp
from relkb.domain.value_objects.names import (
    is_url,
    means_url,
    mentions,
    normalize_locator,
    normalize_name,
    unify,
)


def test_unify_splits_only_long_runs_of_combining_marks() -> None:
    # 100 個までは Unicode の正規形のまま。超えたところにだけ、どこから始まっていても、区切りの字が入る
    assert unify("ｶﾞ" + "x\u0301\u0316" + "が") == "ガx\u0316\u0301が"
    assert unify("e\u0301", "NFC") == "é"
    for before in ("x", "x" * 99, "x" * 150):
        assert unify(before + "\u0316" * 100) == before + "\u0316" * 100
        assert unify(before + "\u0316" * 201) == before + "\u034f".join(
            ["\u0316" * 100, "\u0316" * 100, "\u0316"]
        )
    # 半角の濁点は、そろえると重ねる印になる
    assert unify("ﾞ" * 101) == "\u3099" * 100 + "\u034f\u3099"


def test_japanese_is_indexed_by_one_and_two_characters() -> None:
    assert index_tokens("顧客の型") == ["顧", "客", "の", "型", "顧客", "客の", "の型"]


def test_query_uses_two_characters_or_the_single_character() -> None:
    assert query_tokens("顧客の型") == ["顧客", "客の", "の型"]
    assert query_tokens("型") == ["型"]


@pytest.mark.parametrize(
    ("text", "joined"),
    [("1.2.0", "1qdq2qdq0"), ("utf-8", "utfqhq8"), ("C++", "cqpqqpq"), ("C#", "cqsq")],
)
def test_symbol_joined_words_become_one_query_token(text: str, joined: str) -> None:
    assert query_tokens(text) == [joined]
    assert joined in index_tokens(text)


def test_joined_word_is_also_indexed_by_parts() -> None:
    assert index_tokens("relate 1.2.0") == ["relate", "1", "2", "0", "1qdq2qdq0"]


def test_names_inside_a_joined_word_are_indexed_as_one_word_each() -> None:
    parts = ["github", "com", "acme", "notes", "app"]
    # 全体、`/` で区切った一部、隣り合う 2 つの続き。記号の無い一部（acme）は、部品に入っているので足さない
    names = ["github.com/acme/notes-app", "github.com", "notes-app", "github.com/acme"]
    joined = [query_tokens(name)[0] for name in [*names, "acme/notes-app"]]
    assert index_tokens("github.com/acme/notes-app") == [*parts, *joined]
    assert index_tokens("24/7") == ["24", "7", "24qlq7"]


@pytest.mark.parametrize(
    "written",
    [
        "https://github.com/acme/notes-app",
        "HTTP://www.github.com/acme/notes-app/",
        "https://github.com/acme/notes-app/#readme",
        "https://github.com/acme/notes-app#使い方",
        "git+https://github.com/acme/notes-app.git",
        "https://github.com/acme/notes-app.git#main",
    ],
)
def test_a_url_is_marked_by_the_same_word_however_it_is_written(written: str) -> None:
    mark = "qcqgithubqdqcomqlqacmeqlqnotesqhqapp"
    assert mark in index_tokens(written)
    assert mark in search_terms(written)


def test_only_a_url_and_a_document_number_are_marked() -> None:
    assert index_tokens("https://example.com と doc:d12") == [
        *["https", "qcqexampleqdqcom", "example", "com", "exampleqdqcom"],
        "と",
        *["doc", "qcqd12", "d12"],
    ]
    assert search_terms("https://example.com/v1.2.3") == search_terms("https://example.com/1.2.3")
    assert not any(token.startswith("qcq") for token in index_tokens("example.com/faq d12"))


def test_a_version_is_indexed_without_the_leading_v() -> None:
    assert index_tokens("tool-v1.2.3") == ["tool", "v1", "2", "3", "toolqhq1qdq2qdq3", "1qdq2qdq3"]
    # 数が 2 つだけの版は、問いの v を落とさないので、v の付いた形も入れる
    assert index_tokens("v1.2") == ["v1", "2", "v1qdq2", "1qdq2"]
    # 版の頭ではない v は落とさない
    assert index_tokens("v2 dev1.2") == ["v2", "dev1", "2", "dev1qdq2"]


@pytest.mark.parametrize(
    ("text", "query", "found"),
    [
        ("acme/notes-app は、ノートの整理に使う", "notes-app", True),
        ("https://github.com/acme/notes を読む", "acme/notes", True),
        ("https://github.com/acme/notes を読む", "github.com", True),
        ("https://www.example.com/faq を読む", "example.com/faq", True),
        ("src/app/home.py を直した", "home.py", True),
        # # の後ろ（行・見出し・Issue の番号）が付いていても、名前だけで当たる
        ("src/app/home.py#L12 を直した", "app/home.py", True),
        ("acme/notes-app#123 で直った", "notes-app", True),
        ("acme/notes-app#123 で直った", "notes-app#123", True),
        ("acme/notes-app#123 で直った", "acme/notes-app#123", True),
        ("acme/notes-app#使い方 を読む", "notes-app", True),
        ("https://github.com/acme/notes#readme を読む", "github.com/acme/notes", True),
        ("https://example.com/guide/setup/#install を読む", "example.com/guide/setup", True),
        ("git clone https://github.com/acme/notes-app.git で取る", "notes-app", True),
        ("acme/notes-app は、ノートの整理に使う", "acme/notes-app.git", True),
        ("git+https://github.com/acme/notes-app で入れる", "git+https", True),
        ("c#/net を使う", "c#", True),
        # 問いに # の後ろまで書いてあれば、そこまで同じものだけに当たる
        ("C は 1972 年にできた", "C#", False),
        ("acme/notes-app#99 で直った", "acme/notes-app#12", False),
        ("acme/tool/releases/tag/v1.2.3", "1.2.3", True),
        ("acme/tool#v1.2.3 で直った", "1.2.3", True),
        # 版は、どちらの側に v が付いていても同じ版
        ("v1.2.3 で直った", "1.2.3", True),
        ("1.2.3 で直った", "v1.2.3", True),
        ("tool-1.2.3 を入れる", "tool-v1.2.3", True),
        # 語の中の版も、版だけで当たる
        ("tool-v1.2.3 を入れる", "1.2.3", True),
        ("tool_1.2.3+build5.tar.gz を入れる", "v1.2.3", True),
        ("tool-v0.5 を入れる", "0.5", True),
        # 短い版と長い版が混ざっていても、書いたとおりの問いで当たる
        ("notes/compare/v0.5...v0.5.3 を見る", "notes/compare/v0.5...v0.5.3", True),
        ("v0.5 で直った", "0.5", True),
        ("v0.5 で直った", "v0.5", True),
        # 数が 2 つだけの版は、小数と見分けがつかないので、v の無い数には当てない
        ("0.5 秒で返る", "v0.5", False),
        ("ubuntu-24.04.iso で動く", "24.04", False),
        # 版の途中で切らない
        ("tool-3.14.0rc2 で動く", "3.14", False),
        ("rev1.2.3 を使う", "1.2.3", False),
        ("rev1.2.3.4 を使う", "2.3.4", False),
        ("v1.2.3 で直った", "1.2.30", False),
        ("v1.2.3 で直った", "2.3", False),
        ("acme/notes-app は、ノートの整理に使う", "app", True),
        ("acme/notes-app は、ノートの整理に使う", "acme/notes", False),
        ("24/7 で動く", "2/7", False),
    ],
)
def test_a_name_or_a_version_is_found_by_itself(text: str, query: str, found: bool) -> None:
    (term,) = search_terms(query)
    assert (term in map(stem, index_tokens(text))) is found


@pytest.mark.parametrize(
    ("text", "query", "name", "held"),
    [
        ("NotesApp を使う", "notes app", "notesapp", ["note", "app"]),
        ("ＮｏｔｅｓＡｐｐを使う", "notes app", "notesapp", ["note", "app"]),
        ("CaféApp を使う", "cafe", "cafeapp", ["caf"]),
        ("R2Notes を使う", "r2 notes", "r2notes", ["r2", "note"]),
        # 大文字の続きは、次の語の頭の前で分ける
        ("OpenAIClient を使う", "ai client", "openaiclient", ["ai", "client"]),
        ("MCPServer を使う", "server", "mcpserver", ["server"]),
        ("OpenAI を使う", "ai", "openai", ["ai"]),
        # 名前の語形も、索引に入れる語と同じにそろえる
        ("CodeReviews を使う", "code reviews", "codereview", ["cod", "review"]),
        # よくある語は、問いと同じように外して並びを見る
        ("NotesOnTheGo を使う", "notes on the go", "notesonthego", ["note", "go"]),
        # ほかの語を添えても、並びの合う 2 語は当てる
        ("NotesApp を使う", "notes app 料金", "notesapp", ["note", "app"]),
        # 複数形の s・1 字の部品・大文字の境の無い語・問いの語の一部だけのものには当てない
        ("LLMs を使う", "ms", "", []),
        ("LaTeX を使う", "x", "", []),
        ("notesapp を使う", "notes", "", []),
        ("AppBoard を使う", "notes app", "", []),
        ("NotesApp を使う", "notes 料金", "", []),
    ],
)
def test_a_name_joined_by_capitals_is_matched_by_its_parts(
    text: str, query: str, name: str, held: list[str]
) -> None:
    assert camel_names(search_terms(query), [text]) == {term: [name] for term in held}


def test_texts_are_not_read_when_no_joined_name_can_match() -> None:
    def texts() -> Iterator[str]:
        raise AssertionError("読まない")
        yield

    assert camel_names(search_terms("料金の上限は 5 円"), texts()) == {}


def test_version_query_does_not_share_a_token_with_another_version() -> None:
    assert not set(query_tokens("1.2.0")) & set(index_tokens("1.0.1"))


def test_sentence_ending_symbol_is_not_part_of_the_word() -> None:
    assert query_tokens("1.2.0") == query_tokens("最新は 1.2.0.")[-1:]
    assert query_tokens("see https://example.com/a/") == ["see", "https", "exampleqdqcomqlqa"]


def test_tokens_ignore_width_case_and_punctuation() -> None:
    assert query_tokens("ＲＥＬＡＴＥ、「版」。") == ["relate", "版"]
    assert query_tokens("、。・「」 ^~") == []


@pytest.mark.parametrize(
    ("text", "terms"),
    [
        ("Größe für Übertragungen", ["grosse", "fur", "ubertragungen"]),
        ("le modèle, año", ["le", "modele", "ano"]),
        ("dữ liệu", ["du", "lieu"]),
        ("Размер кэша", ["размер", "кэша"]),
        ("데이터", ["데이", "이터"]),
        ("がぎ", ["がぎ"]),
        ("α版", ["α", "版"]),
    ],
)
def test_words_with_accents_stay_whole(text: str, terms: list[str]) -> None:
    """空白で語を分ける文字は、a〜z でなくても 1 語のままにし、アクセントの有無を区別しない。"""
    assert query_tokens(text) == terms


def test_index_text_includes_entity_names() -> None:
    assert index_text("保存先", ["relate"]).split() == ["保", "存", "先", "保存", "存先", "relate"]


def test_normalize_name() -> None:
    assert normalize_name("  Ｒｅｌａｔｅ ") == "relate"


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ("HTTPS://GitHub.com/Relate/Releases/#v1", "https://github.com/Relate/Releases"),
        ("https://example.com/a?b=1", "https://example.com/a?b=1"),
        (" person:山田 ", "person:山田"),
        ("Ｐｅｒｓｏｎ：山田", "person:山田"),
        ("PERSON : 山田", "person:山田"),
        # 名前の中の「:」は、人かどうかの判定に使わない（最初の「:」で分ける）
        ("Ｐｅｒｓｏｎ：山田:営業", "person:山田:営業"),
        ("HTTP://Example.com/a/", "http://example.com/a"),
        # http と https だけをそろえる。末尾から落とすのは「/」だけ
        ("ftp://Host/a/", "ftp://Host/a/"),
        ("https://example.com/docs/X", "https://example.com/docs/X"),
        # person で始まるだけの場所や、ほかの「:」つきの場所は変えない
        ("personal:notes.md", "personal:notes.md"),
        ("C:/docs/Ａ.md", "C:/docs/Ａ.md"),
        ("docs/a.md", "docs/a.md"),
    ],
)
def test_normalize_locator(locator: str, expected: str) -> None:
    assert normalize_locator(locator) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # http・https 以外のスキームの場所は、URL のつもりの値に数えない
        ("s3://bucket/key.md", False),
        ("gs://bucket/key.md", False),
        ("ftp://example.com/x", False),
        ("file:///home/user/a.md", False),
        ("ssh://git@host/repo.git", False),
        ("git://host/repo.git", False),
        ("skill://writing-claims/SKILL.md", False),
        ("backup of s3://bucket/key", False),
        # 言葉や囲みの中・別の頭のあとの http・https の URL
        ("参考 https://example.com/x", True),
        ("参考 http://example.com/x", True),
        ("<https://example.com/x>", True),
        ("[x](https://example.com/x)", True),
        ("url:https://example.com/x", True),
        ("view-source:https://example.com/x", True),
        ("person:https://example.com/x", True),
        # 崩れた URL・スキームの無い URL・全角・見えない字
        ("www.example.com/x", True),
        ("//example.com/x", True),
        ("example.com/x", True),
        ("https:/example.com/x", True),
        ("https:example.com/x", True),
        ("https//example.com/x", True),
        ("ｈｔｔｐｓ://example.com/x", True),
        ("https：//example.com/x", True),
        ("​https://example.com/x", True),
        ("https://example.com/x", True),
        # それぞれの決まりで見る頭・パス・人
        ("command:curl -s https://example.com/x", False),
        ("doc:d12", False),
        ("./notes/a.md", False),
        ("docs/adr/0025-x.md", False),
        ("README.md", False),
        ("person:田中", False),
        # 規格の名前（HTTP/3）で始まる説明
        ("HTTP/3 performance whitepaper (PDF)", False),
        ("HTTP/1.1 の仕様", False),
    ],
)
def test_means_url(value: str, expected: bool) -> None:
    assert means_url(value) is expected


def test_mentions_respects_word_boundaries() -> None:
    assert mentions("c の配列", "c")
    assert not mentions("docker を使う", "c")
    assert mentions("relateの版", "relate")
    assert mentions("東京都の顧客", "顧客")
    assert not mentions("何か", "")


def test_to_date_normalizes_and_refuses_future_and_unreadable() -> None:
    today = date(2026, 11, 25)
    assert to_date(" 2026-11-25 ", today) == "2026-11-25"
    with pytest.raises(ValueError, match="未来"):
        to_date("2026-11-26", today)
    with pytest.raises(ValueError):
        to_date("11/25", today)


def test_stamp_is_utc_seconds() -> None:
    jst = timezone(timedelta(hours=9))
    assert to_stamp(datetime(2026, 11, 25, 16, 0, 0, 5, tzinfo=jst)) == "2026-11-25T07:00:00Z"
    assert is_stamp("2026-11-25T07:00:00Z")
    assert not is_stamp("2026-11-25T16:00:00+09:00")
    assert not is_stamp("2026-11-25T07:00:00.5Z")
    assert to_stamp(datetime(2026, 11, 25, 7, tzinfo=UTC)) == "2026-11-25T07:00:00Z"


def test_dice_matches_the_reviewed_examples() -> None:
    assert dice("X を使う", "X を使わない") == 0.5
    assert dice("同じ 文", "同じ文") == 1.0
    assert dice("あ", "あ") == 1.0
    assert dice("あ", "い") == 0.0
    assert dice("relate の最新の安定版は 1.0.1", "relate の最新の安定版は 1.2.0") > 0.6


def test_stamp_must_be_zero_padded() -> None:
    assert not is_stamp("2026-11-25T7:00:00Z")


def test_mentions_checks_the_left_boundary_too() -> None:
    assert not mentions("abc を使う", "c")


def test_fuse_adds_one_over_sixty_plus_rank() -> None:
    # 2 は 1/62 + 1/61、3 は 1/63 + 1/62（> 1/61）、1 は 1/61
    assert fuse([1, 2, 3], [2, 3]) == [2, 3, 1]


def test_fuse_breaks_ties_by_the_smaller_id() -> None:
    assert fuse([5, 4], [4, 5]) == [4, 5]


def test_fuse_of_one_ranking_keeps_its_order() -> None:
    assert fuse([3, 1, 2]) == [3, 1, 2]


def test_name_likeness_counts_names_equal_without_symbols_as_the_same() -> None:
    assert name_likeness("C++", "ｃ＃") == 1.0
    assert name_likeness("Relate by Neo4j", "relate-by-neo4j") == 1.0
    # 記号だけの名前どうしは、記号を落とすと空になるので、一致とは見なさない
    assert name_likeness("++", "#") == 0.0
    assert name_likeness("ab", "abcd") == 0.5


def test_fuse_uses_sixty_plus_a_rank_counted_from_one() -> None:
    fillers = list(range(100, 160))
    # 2 は両方で 61 位: 2/121 ＞ 1 の 1/61（ずらすと 2/120 ＝ 1/60 の同点で 1 が先）
    assert fuse([1, *fillers[:59], 2], [*fillers[59:], *range(200, 259), 2])[:2] == [2, 1]
    # 2 は両方で 62 位: 2/122 ＝ 1/61 の同点で 1 が先（1 つずらすと 2/123 ＞ 1/62 で 2 が先）
    assert fuse([1, *fillers, 2], [*range(300, 361), 2])[:2] == [1, 2]


def test_accents_are_dropped_from_every_letter_that_has_one() -> None:
    def marks(text: str) -> list[str]:
        return [c for c in unicodedata.normalize("NFD", text) if "\u0300" <= c <= "\u036f"]

    # Unicode の版が上がって、アクセントの付く字が増えても気づけるように、全部の字で確かめる
    accented = [char for char in map(chr, range(sys.maxunicode + 1)) if marks(char)]
    assert len(accented) > 900
    assert [char for char in accented if marks("".join(index_tokens(f"か{char}")))] == []


def test_split_by_match_keeps_the_order_and_counts_sure_claims_as_hits() -> None:
    rates = {1: 0.2, 2: 0.5, 3: 0.49, 4: 0.9}

    assert split_by_match([4, 3, 2, 1], rates, {1}) == ([4, 2, 1], [3])


@pytest.mark.parametrize(
    "value",
    ["https://example.com：接続できない", "https://example.com？", "http://[host]:8080 に届かない"],
)
def test_a_broken_host_is_not_a_url_but_still_means_one(value: str) -> None:
    # urlsplit は、ホストに読めない字が混ざると ValueError を送出する
    assert is_url(value) is False
    assert means_url(value) is True
    assert normalize_locator(f" {value} ") == value


@pytest.mark.parametrize(
    ("left", "right", "similar"),
    [
        # 値だけが違う・言い回しが少し違う主張は、同じことを言っているかもしれないので止める
        ("relate の最新の安定版は 1.0.1", "relate の最新の安定版は 1.2.0", True),
        (
            "The latest stable release of relate is 1.0.1",
            "The latest stable release of relate is 1.2.0",
            True,
        ),
        (
            "The free plan allows 100 requests per minute.",
            "The free plan allows 60 requests per minute",
            True,
        ),
        # 同じ話題の別のことと、無関係な長い英文は止めない
        (
            "The Acme API's free plan allows 100 requests per minute.",
            "The nightly sync sends 80 requests per minute, so it fits in Acme's free plan.",
            False,
        ),
        (
            "The city council decided in March to close the central bridge for eighteen months while "
            "engineers replace the steel cables, repaint the towers and widen the lane for cyclists.",
            "Under the revised travel policy, employees may book business class on flights longer than "
            "eight hours, provided that a manager approves the request at least two weeks in advance.",
            False,
        ),
    ],
)
def test_word_dice_stops_the_same_claim_but_not_another_one(
    left: str, right: str, similar: bool
) -> None:
    found = word_dice(set(query_tokens(left)), set(query_tokens(right)))

    assert (found >= SIMILAR) is similar


def test_word_dice_of_nothing_is_zero() -> None:
    assert word_dice(set(), set()) == 0.0


@pytest.mark.parametrize(
    "words",
    [
        "configure configures configured configuring configuration configurations",
        "run runs running",
        "dependency dependencies",
        "release releases released",
        "limit limits limited limiting",
        "note notes",
        "process processes processing",
        "validate validates validated validating validation validations",
        "migrate migrated migrating migration migrations",
        "create creates created creating creation",
        "repeat repeats repeated repeating",
        "float floats floating",
        "state states stated",
        "use uses used using",
        "add adds added adding",
        "control controls controlled controlling",
        "cancel cancels canceled cancelled cancelling cancellation",
        "install installs installed installing",
        "embed embeds embedded embedding embeddings",
    ],
)
def test_word_forms_share_a_stem(words: str) -> None:
    assert len({stem(word) for word in words.split()}) == 1


@pytest.mark.parametrize(
    "word",
    [
        "bus",
        "class",
        "status",
        "analysis",
        "speed",
        "use",
        "api",
        "v2",
        "relkb",
        "note",
        "one",
        "安定",
        "gptqhq5",
        # 数字の混ざる語（コミットの番号など）は、語尾に見える字も番号のうち
        "4f2a9ce",
    ],
)
def test_words_that_only_look_inflected_are_left_alone(word: str) -> None:
    assert stem(word) == word


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        ("What is the rate limit of the GitHub API?", ["rat", "limit", "github", "api"]),
        ("How do I configure retries", ["configur", "retry"]),
        # よくある語しか無ければ、外さずに使う
        ("what is it", ["what", "is", "it"]),
        ("顧客の型は何か", ["顧客", "客の", "の型", "型は", "は何", "何か"]),
        ("1.2.0", ["1qdq2qdq0"]),
        # URL と文書の番号は、頭（https・doc）の代わりに、それを書いた印の 1 語を数える
        ("https://example.com/faq", ["qcqexampleqdqcomqlqfaq", "exampleqdqcomqlqfaq"]),
        ("https://example.com/faq#top", ["qcqexampleqdqcomqlqfaq", "exampleqdqcomqlqfaqqsqtop"]),
        ("ＨＴＴＰ：//example.com の料金", ["qcqexampleqdqcom", "exampleqdqcom", "の料", "料金"]),
        ("doc:d12 の続き", ["qcqd12", "d12", "の続", "続き"]),
        # URL や番号の形でなければ、ふつうの語
        ("http:// と https:// の違い", ["http", "と", "https", "の違", "違い"]),
        ("Streamable HTTP", ["streamabl", "http"]),
        ("doc:deploy", ["doc", "deploy"]),
        # 人・コマンド・論文の出所の頭は、ほかの語が 1 つだけなら数えない（よくある語でも、その 1 つで探す）
        ("person:山田", ["山田"]),
        ("ｐｅｒｓｏｎ：「山田」", ["山田"]),
        ("person:Will", ["will"]),
        ("Person: 山田", ["山田"]),
        ("command:./run.sh", ["runqdqsh"]),
        ("arXiv:2401.00001", ["2401qdq00001"]),
        ("arXiv:hep-th/9901001", ["hepqhqthqlq9901001"]),
        ("arXiv:math.GT/0309136", ["mathqdqgtqlq0309136"]),
        ("person:山田 料金", ["person", "山田", "料金"]),
        ("command:git status", ["command", "git", "status"]),
        # 後ろにすぐ字が続かないものは、ふつうの語
        ("person:", ["person"]),
        ("command: uptime", ["command", "uptim"]),
        ("arxiv:cs/recent", ["arxiv", "csqlqrecent"]),
        # 版の頭ではない v は落とさない
        ("rev1.2.3", ["rev1qdq2qdq3"]),
    ],
)
def test_search_terms_drop_common_words_and_align_forms(query: str, terms: list[str]) -> None:
    assert search_terms(query) == terms


def test_search_terms_split_a_url_without_the_parts_every_url_has() -> None:
    # www と、ホスト名の最後の部品（jp）、末尾の .git は数えない。つないだ 1 語を残すのは、部品の半分では当たりにしないため
    assert search_terms("https://www.example.co.jp/faq/v1.2 料金", parts=True) == [
        *["wwwqdqexampleqdqcoqdqjpqlqfaqqlqv1qdq2", "exampl", "co", "faq", "v1", "2"],
        "料金",
    ]
    assert search_terms("http://localhost/faq", parts=True) == [
        "localhostqlqfaq",
        "localhost",
        "faq",
    ]
    assert search_terms("https://github.com/acme/tool.git", parts=True) == [
        *["githubqdqcomqlqacmeqlqtoolqdqgit", "github", "acm", "tool"],
    ]
    # 出所の頭も数えず、つないだ 1 語を残す（`2401` だけが同じ、別の論文を当たりにしない）
    assert search_terms("arxiv:2401.00001", parts=True) == ["2401qdq00001", "2401", "00001"]
    # URL でなければ、部品だけにする
    assert search_terms("www.example.com/faq", parts=True) == ["www", "exampl", "com", "faq"]


def test_search_terms_can_split_a_joined_name() -> None:
    assert search_terms("GPT-5.2 adapters/home.py", parts=True) == [
        "gpt",
        "5",
        "2",
        "adapter",
        "hom",
        "py",
    ]
