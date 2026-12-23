"""長さと件数の上限。境目（ちょうどは通り、1 つ多いと断る）を値で確かめる。"""

import time
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from relkb.adapters.home import KnowledgeBase
from relkb.application.services.replies import Caller, Reply
from relkb.application.use_cases.read_ops import ReadOpsRequest
from relkb.application.use_cases.remember import RememberRequest

from .conftest import CALLER, SOURCE, FakeClock, content, fact, last_outcome, original, reason

# 件数と並びだけを見るテストは、照合しない出所（ファイルのパス）で確かめる
PATH = "docs/"
URL = "https://example.com/"
# URL の出所の引用（照合するので 10 字以上で、置いた原文の 1 行にある）
QUOTE = "料金は月 100 円と書いてある"


def long_url(length: int) -> str:
    return URL + "a" * (length - len(URL))


def prepare_basis(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("根拠にする主張", scope="根拠"))


# 欄ごとに、上限・前に要る主張・その長さの値を入れた入力・断ったときの直し方の 1 行。
# 同じ上限の欄（引用と出所の場所、置き換えの理由と何に効いたか）を取り違えても落ちるように、行を丸ごと比べる
REMEMBER_FIELDS: dict[str, tuple[int, bool, Callable[[int], RememberRequest], str]] = {
    "quote": (
        2000,
        False,
        lambda n: fact("料金は月 100 円", sources=[{"locator": PATH, "quote": "あ" * n}]),
        "too_long: 引用（quote）は 2,000 字までにする",
    ),
    "locator": (
        2000,
        False,
        lambda n: fact("料金は月 100 円", sources=[{"locator": long_url(n), "quote": QUOTE}]),
        "too_long: 出所の場所（locator。そろえたあとの形で数える）は 2,000 字までにする",
    ),
    "replace_reason": (
        500,
        True,
        lambda n: fact(
            "料金は月 100 円",
            replaces="c1",
            replace_reason="あ" * n,
            valid_from="2026-11-25",
        ),
        "too_long: 理由（reason）は 500 字までにする",
    ),
    "effect": (
        500,
        True,
        lambda n: fact("料金は月 100 円", based_on=[{"claim": "c1", "effect": "あ" * n}]),
        "too_long: 何に効いたか（effect）は 500 字までにする",
    ),
    "scope": (
        120,
        False,
        lambda n: fact("料金は月 100 円", scope="あ" * n),
        "too_long: 範囲（scope）は 120 字までにする",
    ),
}


@pytest.mark.parametrize("field", REMEMBER_FIELDS)
def test_remember_refuses_a_value_one_over_the_limit(kb: KnowledgeBase, field: str) -> None:
    limit, needs_basis, make, advice = REMEMBER_FIELDS[field]
    if needs_basis:
        prepare_basis(kb)
    if field == "locator":
        original(kb, long_url(limit), f"{QUOTE}\n")
    before = kb.store.snapshot(with_calls=False)

    refused = kb.remember(CALLER, make(limit + 1))

    assert refused.text.splitlines() == ["rejected: too_long", advice]
    assert kb.store.snapshot(with_calls=False) == before
    assert last_outcome(kb) == "too_long"
    assert kb.remember(CALLER, make(limit)).ok


def test_replace_reason_is_measured_and_saved_without_surrounding_spaces(
    kb: KnowledgeBase,
) -> None:
    prepare_basis(kb)
    request = fact(
        "料金は月 100 円",
        scope="根拠",
        replaces="c1",
        replace_reason=" " + "あ" * 500 + " ",
        valid_from="2026-11-25",
    )

    assert kb.remember(CALLER, request).ok
    assert kb.store.claims([1])[0].close_reason == "あ" * 500


def test_locator_is_measured_after_it_is_normalized(kb: KnowledgeBase) -> None:
    # 末尾の / と # 以降は落としてから数えるので、受け取った形では 2,000 字を超えていても通る
    url = long_url(2000)
    quote = QUOTE
    kb.docs.create(
        kind="source",
        title="ページ",
        origin=url,
        via="direct",
        at="2026-11-25T12:00:00Z",
        body=f"{quote}\n",
    )

    assert kb.remember(
        CALLER, fact("料金は月 100 円", sources=[{"locator": url + "/#見出し", "quote": quote}])
    ).ok
    assert kb.store.locators([1]) == {1: url}


def many(name: str, count: int) -> object:
    if name == "sources":
        return [{"locator": f"{PATH}{n}", "quote": "引用"} for n in range(count)]
    if name == "about":
        return [{"name": f"対象{n}", "definition": "定義"} for n in range(count)]
    if name == "based_on":
        return [{"claim": f"c{n + 1}", "effect": "効いた"} for n in range(count)]
    return [f"c{n + 1}" for n in range(count)]


COUNT_ADVICE = {
    "sources": "sources は 1 回の呼び出しで 20 件まで。20 件で覚え、残りは recheck で 1 件ずつ足す",
    "about": "about は 1 回の呼び出しで 20 件まで。主張を分けるか、対象を絞る",
    "based_on": "based_on は 1 回の呼び出しで 20 件まで。主張を分けるか、根拠を絞る",
    "distinct_from": "distinct_from は 1 回の呼び出しで 20 件まで。似た主張に当たったものだけに絞る",
}


@pytest.mark.parametrize("name", COUNT_ADVICE)
def test_remember_takes_at_most_twenty_items_in_each_list(kb: KnowledgeBase, name: str) -> None:
    # 範囲を分けて、似た主張として止まらないようにする
    for n in range(20):
        kb.remember(CALLER, fact(f"根拠にする主張 {n}", scope=f"根拠{n}"))
    before = kb.store.snapshot(with_calls=False)

    refused = kb.remember(CALLER, fact("料金は月 100 円", **{name: many(name, 21)}))

    assert refused.text.splitlines() == ["rejected: too_long", f"too_long: {COUNT_ADVICE[name]}"]
    assert kb.store.snapshot(with_calls=False) == before
    assert last_outcome(kb) == "too_long"
    assert kb.remember(CALLER, fact("料金は月 100 円", **{name: many(name, 20)})).ok


def test_every_input_problem_is_returned_together(kb: KnowledgeBase) -> None:
    sources = [{"locator": f"{PATH}{n}", "quote": "あ" * 2001} for n in range(21)]

    refused = kb.remember(CALLER, fact("料金は月 100 円", kind="memo", sources=sources))

    assert reason(refused) == "rejected: bad_value,too_long"
    assert refused.text.splitlines()[2:] == [
        "too_long: 引用（quote）は 2,000 字までにする",
        f"too_long: {COUNT_ADVICE['sources']}",
    ]


@pytest.mark.parametrize(
    ("source", "advice"),
    [
        ({"locator": PATH, "quote": "あ" * 2001}, REMEMBER_FIELDS["quote"][3]),
        ({"locator": long_url(2001), "quote": "引用"}, REMEMBER_FIELDS["locator"][3]),
    ],
)
def test_recheck_refuses_a_long_quote_or_locator(
    kb: KnowledgeBase, source: dict[str, str], advice: str
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    before = kb.store.snapshot(with_calls=False)

    refused = kb.recheck(CALLER, "c1", source)

    assert refused.text.splitlines() == ["rejected: too_long", advice]
    assert kb.store.snapshot(with_calls=False) == before
    assert last_outcome(kb) == "too_long"


def test_recheck_takes_a_quote_and_locator_of_exactly_the_limit(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))

    original(kb, long_url(2000), "あ" * 2000 + "\n")

    assert kb.recheck(CALLER, "c1", {"locator": long_url(2000), "quote": "あ" * 2000}).ok
    assert kb.store.locators([2]) == {2: long_url(2000)}


def test_retire_reason_is_at_most_500_characters(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    before = kb.store.snapshot(with_calls=False)

    refused = kb.retire(CALLER, "c1", "あ" * 501)

    assert refused.text.splitlines() == [
        "rejected: too_long",
        "too_long: 理由（reason）は 500 字までにする",
    ]
    assert kb.store.snapshot(with_calls=False) == before
    assert last_outcome(kb) == "too_long"
    # 前後の空白は落として保存するので、落としたあとで数える
    assert kb.retire(CALLER, "c1", " " + "あ" * 500 + " ").ok
    assert kb.store.claims([1])[0].close_reason == "あ" * 500


QUERY_ADVICE = "too_long: 探す言葉（query）は 2,000 字までにする"
SCOPE_ADVICE = "too_long: 範囲（scope）は 120 字までにする"


@pytest.mark.parametrize(
    ("query", "scope", "advice"),
    [
        ("移行" + "あ" * 1998, None, None),
        ("移行" + "あ" * 1999, None, QUERY_ADVICE),
        ("移行", "あ" * 120, None),
        ("移行", "あ" * 121, SCOPE_ADVICE),
        # 範囲は前後の空白を落としてから数える
        ("移行", " " + "あ" * 120 + " ", None),
    ],
)
def test_search_limits_the_query_and_the_scope(
    kb: KnowledgeBase, query: str, scope: str | None, advice: str | None
) -> None:
    reply = kb.search(CALLER, query, scope=scope)

    if advice is None:
        assert (reply.ok, last_outcome(kb)) == (True, "ok")
    else:
        assert reply.text.splitlines() == ["rejected: too_long", advice]
        assert last_outcome(kb) == "too_long"


def test_a_remembered_locator_can_be_searched_as_it_is(kb: KnowledgeBase) -> None:
    original(kb, long_url(2000), f"{QUOTE}\n")
    kb.remember(
        CALLER, fact("料金は月 100 円", sources=[{"locator": long_url(2000), "quote": QUOTE}])
    )

    assert content(kb.search(CALLER, long_url(2000)).text)[0] == "c1 [事実] 料金は月 100 円"


def test_search_reports_a_long_query_together_with_a_bad_kind(kb: KnowledgeBase) -> None:
    reply = kb.search(CALLER, "あ" * 2001, kind="memo", scope="い" * 121)

    assert reason(reply) == "rejected: bad_value,too_long"
    assert reply.text.splitlines()[2:] == [QUERY_ADVICE, SCOPE_ADVICE]


def test_long_query_is_refused_without_reporting_it_as_empty(kb: KnowledgeBase) -> None:
    # 長すぎる問いは語に区切らずに断るので、空白だけの長い問いも too_long だけになる
    assert kb.search(CALLER, " " * 2001).text.splitlines() == ["rejected: too_long", QUERY_ADVICE]
    assert reason(kb.search(CALLER, " " * 2000)) == "rejected: empty_query"


@pytest.mark.parametrize(
    "call",
    [
        lambda kb, text: kb.search(CALLER, text),
        lambda kb, text: kb.history(CALLER, text),
        lambda kb, text: kb.retire(CALLER, text, "提供が終わった"),
        lambda kb, text: kb.recheck(CALLER, "c1", {"locator": text, "quote": QUOTE}),
        lambda kb, text: kb.read_doc(CALLER, text),
        lambda kb, text: kb.read_doc(CALLER, claim=text),
        lambda kb, text: kb.read_ops(ReadOpsRequest(op=text)),
        lambda kb, text: kb.remember(
            CALLER, fact("料金は月 100 円", sources=[{"locator": text, "quote": QUOTE}])
        ),
    ],
    ids=["search", "history", "retire", "recheck", "doc", "claim", "op", "locator"],
)
# URL の形の値は、urlsplit がホストを自分でそろえる
@pytest.mark.parametrize("head", ["a", "https://a"])
def test_a_long_run_of_marks_does_not_stop_the_server(
    kb: KnowledgeBase, call: Callable[[KnowledgeBase, str], Reply], head: str
) -> None:
    # 重ねる印が続く値は、そのままそろえると時間が字数の 2 乗で延び、そのあいだサーバー全体が止まる
    text = head + "\u0301\u0316" * 100_000 + "/x"

    # CPU の時間で見る（ほかの処理やディスクを待つ時間を数えない）
    started = time.process_time()
    refused = call(kb, text)

    assert refused.text.startswith("rejected: ")
    assert time.process_time() - started < 2


def test_finding_in_one_long_line_takes_time_in_proportion_to_its_length(
    kb: KnowledgeBase,
) -> None:
    # 当たりごとに行の残りを見直すと、行の長さ×当たりの数の時間がかかる
    kb.write_doc(CALLER, "長い 1 行", "当たり。" * 80_000 + "  終わり")

    started = time.process_time()
    replies = [
        kb.read_doc(CALLER, "d1", find="当たり", from_char=start)
        for start in (None, 160_001, 319_997, 319_998)
    ]

    assert time.process_time() - started < 2
    # 1 回に、500 か所ずつ入る範囲を 4 つ返す
    hits = ["".join(content(reply.text)).count("当たり") for reply in replies]
    assert hits == [2_000, 2_000, 1, 0]


def test_call_record_cuts_the_client_name_and_the_query(kb: KnowledgeBase) -> None:
    kb.search(Caller(client="名" * 121), "あ" * 2001)
    kb.history(Caller(client="名" * 120), "c" + "1" * 2500)
    kb.remember(Caller(client="名" * 121), fact("料金は月 100 円"))

    calls = kb.store.snapshot(with_calls=True).calls
    assert [(call.client, call.query, call.outcome) for call in calls] == [
        ("名" * 120, "あ" * 2000, "too_long"),
        ("名" * 120, "c" + "1" * 1999, "bad_value"),
        ("名" * 120, None, "ok"),
    ]


LONG_ID = "c" + "1" * 5000
SHOWN_ID = "c" + "1" * 99 + "…"


@pytest.mark.parametrize(
    ("call", "advice"),
    [
        (
            lambda kb: kb.history(CALLER, LONG_ID),
            f"bad_value: id は、主張なら c12、対象なら e3 の形で渡す（受け取った値: {SHOWN_ID}）",
        ),
        (
            lambda kb: kb.retire(CALLER, LONG_ID, "古い"),
            f"bad_value: 主張の id は c12 の形で渡す（受け取った値: {SHOWN_ID}）",
        ),
        (
            lambda kb: kb.retire(CALLER, "c1", "古い", valid_to="2" * 5000),
            f"bad_date: 日付は 2026-11-25 の形で、今日までの日にする（受け取った値: {'2' * 100}…）",
        ),
        (
            lambda kb: kb.remember(CALLER, fact("料金は月 100 円", about=["名" * 5000])),
            f"unknown_entity: {'名' * 100}… という対象は無い。既にある対象の名前か別名を渡すか、"
            '同じものを指すなら、その対象の別名として {name, alias_of: "e3"} で足すか、'
            "新しく作るなら {name, definition} を渡す",
        ),
    ],
)
def test_refusal_shows_at_most_100_characters_of_a_received_value(
    kb: KnowledgeBase, call: Callable[[KnowledgeBase], Reply], advice: str
) -> None:
    assert call(kb).text.splitlines()[1] == advice


def test_name_taken_shows_at_most_100_characters_of_the_name(kb: KnowledgeBase) -> None:
    name = "名" * 120
    kb.remember(CALLER, fact("料金は月 100 円", about=[{"name": name, "definition": "定義"}]))

    reply = kb.remember(
        CALLER, fact("担当は佐藤さん", about=[{"name": name, "definition": "定義"}])
    )

    assert reply.text.splitlines()[1].startswith(f"name_taken: {'名' * 100}…（e1）")


def recheck_times(kb: KnowledgeBase, clock: FakeClock, count: int) -> None:
    """出所を count 件にする。n 件目の日付を 2026-11-n にするので、id の大きい出所ほど新しい。"""
    clock.now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    kb.remember(CALLER, fact("料金は月 100 円", sources=[{**SOURCE, "locator": f"{PATH}1"}]))
    for n in range(2, count + 1):
        clock.now = datetime(2026, 11, n, 12, 0, tzinfo=UTC)
        kb.recheck(CALLER, "c1", {"locator": f"{PATH}{n}", "quote": f"引用 {n}"})


def history_sources(kb: KnowledgeBase) -> list[str]:
    return [line for line in content(kb.history(CALLER, "c1").text) if "出所:" in line]


def test_history_shows_all_ten_sources(kb: KnowledgeBase, clock: FakeClock) -> None:
    recheck_times(kb, clock, 10)

    lines = history_sources(kb)

    assert len(lines) == 10
    assert lines[0] == f"   出所: {PATH}10 「引用 10」（2026-11-10）"
    assert lines[-1] == f"   出所: {PATH}1 「原文のままの引用」（2026-11-01）"


def test_history_shows_the_newest_ten_sources_and_counts_the_rest(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    recheck_times(kb, clock, 11)

    lines = history_sources(kb)

    assert len(lines) == 11
    assert lines[0] == f"   出所: {PATH}11 「引用 11」（2026-11-11）"
    assert lines[9] == f"   出所: {PATH}2 「引用 2」（2026-11-02）"
    assert lines[10] == "   出所: ほか 1 件"


def search_sources(kb: KnowledgeBase) -> str:
    return content(kb.search(CALLER, "料金").text)[1].split(" / 出所: ")[1]


def test_search_shows_all_three_locators_newest_first(kb: KnowledgeBase, clock: FakeClock) -> None:
    recheck_times(kb, clock, 3)

    assert search_sources(kb) == f"{PATH}3、{PATH}2、{PATH}1"


def test_search_shows_the_newest_three_locators_and_counts_the_rest(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    recheck_times(kb, clock, 4)
    # 同じ場所を、日を進めて読み直す。場所は 1 つに数え、いちばん新しい日の位置に並ぶ
    clock.now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    kb.recheck(CALLER, "c1", {"locator": f"{PATH}2", "quote": "読み直した"})

    assert search_sources(kb) == f"{PATH}2、{PATH}4、{PATH}3、ほか 1 件（history c1 で読む）"
