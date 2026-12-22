from datetime import UTC, datetime

import pytest
import relate

from relkb.adapters.home import Home, open_knowledge_base

from .conftest import CALLER, FakeClock, fact

# 設計の「その日に正しかったこと」と「その日にナレッジベースが信じていたこと」の問い方（ADR 0004）
TRUE_ON = (
    "MATCH (c:Claim) WHERE c.valid_from <= $day AND (c.valid_to IS NULL OR c.valid_to > $day) "
    "RETURN c.id AS id"
)
BELIEVED_AT = (
    "MATCH (c:Claim) WHERE c.recorded_at <= $at AND (c.closed_at IS NULL OR c.closed_at > $at) "
    "RETURN c.id AS id"
)


@pytest.fixture
def closed_three_ways(home: Home, clock: FakeClock) -> Home:
    """置き換え・やめる・最初から誤り、の 3 通りで 1 件ずつ閉じた保存先を作る。"""

    def at(day: int) -> None:
        clock.now = datetime(2026, 11, day, 12, 0, tzinfo=UTC)

    at(10)
    kb = open_knowledge_base(home, clock)
    kb.remember(CALLER, fact("料金は月 100 円", valid_from="2026-11-01"))
    kb.remember(CALLER, fact("担当は佐藤さん", valid_from="2026-11-01"))
    kb.remember(CALLER, fact("サーバーは 3 台ある", valid_from="2026-11-01"))
    at(20)
    # 世界が変わった: c1 は 11-15 まで正しかった
    replacing = {"replaces": "c1", "replace_reason": "値上げ", "valid_from": "2026-11-15"}
    assert kb.remember(CALLER, fact("料金は月 200 円", **replacing)).ok
    at(21)
    # やめた: c2 は 11-18 まで正しかった
    assert kb.retire(CALLER, "c2", "異動した", valid_to="2026-11-18").ok
    at(22)
    # 最初から誤りだった: c3 は 1 日も正しくなかった
    wrong = {"replaces": "c3", "replace_reason": "数え違い", "valid_from": "2026-11-01"}
    assert kb.remember(CALLER, fact("サーバーは 5 台ある", was_wrong=True, **wrong)).ok
    kb.close()
    return home


def ask(home: Home, query: str, **params: str) -> list[int]:
    conn = relate.connect(str(home.store), read_only=True)
    try:
        return sorted(row["id"] for row in conn.execute(query, params).data())
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("2026-10-31", []),
        # c3（最初から誤り）は、どの日にも出ない。置き換えた c5 が最初の日から出る
        ("2026-11-01", [1, 2, 5]),
        ("2026-11-14", [1, 2, 5]),
        # 置き換えの日から、新しい方（c4）に切り替わる
        ("2026-11-15", [2, 4, 5]),
        ("2026-11-17", [2, 4, 5]),
        # やめた主張は、valid_to の日から出ない
        ("2026-11-18", [4, 5]),
    ],
)
def test_what_was_true_on_a_day(closed_three_ways: Home, day: str, expected: list[int]) -> None:
    assert ask(closed_three_ways, TRUE_ON, day=day) == expected


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        ("2026-11-10T11:59:59Z", []),
        # 誤りだと分かる前は、c3 を信じていた
        ("2026-11-10T12:00:00Z", [1, 2, 3]),
        ("2026-11-20T11:59:59Z", [1, 2, 3]),
        ("2026-11-20T12:00:00Z", [2, 3, 4]),
        ("2026-11-21T12:00:00Z", [3, 4]),
        ("2026-11-22T12:00:00Z", [4, 5]),
    ],
)
def test_what_the_knowledge_base_believed_at_a_moment(
    closed_three_ways: Home, at: str, expected: list[int]
) -> None:
    assert ask(closed_three_ways, BELIEVED_AT, at=at) == expected
