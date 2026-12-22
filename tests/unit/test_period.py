import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from relkb.application.services.replies import local_now, period, zone_of
from relkb.domain.entities.records import Claim

from .test_rules import CLAIM

NOTE = "（記録した日と同じ。実際の開始日とは限らない）"
# 正午（UTC）に記録した。テストは period に UTC を渡すので 2026-11-25 になる
SAME = replace(CLAIM, kind="fact", valid_from="2026-11-25", recorded_at="2026-11-25T12:00:00Z")


@pytest.mark.parametrize(
    ("claim", "expected"),
    [
        (SAME, f"2026-11-25〜{NOTE}"),
        (replace(SAME, valid_from="2026-11-01"), "2026-11-01〜"),
        (replace(SAME, valid_to="2026-12-01"), f"2026-11-25〜2026-12-01{NOTE}"),
        # 決定・推論は、ふつう決めた日・出した日に書く
        (replace(SAME, kind="decision"), "2026-11-25〜"),
        (replace(SAME, kind="inference"), "2026-11-25〜"),
        (replace(SAME, kind="lesson"), "2026-11-25〜"),
        (replace(SAME, kind="procedure"), "2026-11-25〜"),
        # 置き換えた主張は valid_from が必須なので、省いた日ではない
        (replace(SAME, supersedes=3), "2026-11-25〜"),
        # 最初から誤りだった主張の空の期間
        (replace(SAME, valid_to="2026-11-25"), "2026-11-25〜2026-11-25"),
    ],
)
def test_period_notes_facts_that_start_on_the_day_they_were_recorded(
    claim: Claim, expected: str
) -> None:
    assert period(claim, UTC) == expected


JST = timezone(timedelta(hours=9))


def test_period_compares_dates_in_the_clocks_time_zone() -> None:
    # 日本時間の 11-25 01:00 に記録した。UTC では 11-24
    late = replace(SAME, recorded_at="2026-11-24T16:00:00Z")

    assert period(late, JST) == f"2026-11-25〜{NOTE}"
    assert period(late, UTC) == "2026-11-25〜"
    assert period(replace(late, valid_from="2026-11-24"), UTC) == f"2026-11-24〜{NOTE}"


def test_period_survives_a_stamp_that_cannot_be_moved_to_the_time_zone() -> None:
    edge = replace(SAME, valid_from="9999-12-31", recorded_at="9999-12-31T23:59:59Z")

    assert period(edge, JST) == "9999-12-31〜"


def test_zone_of_uses_the_machine_zone_only_for_the_machine_clock() -> None:
    def fixed() -> datetime:
        return datetime(2026, 11, 25, 12, 0, tzinfo=JST)

    assert zone_of(local_now) is None
    assert zone_of(fixed) is JST


def test_period_on_the_machine_clock_counts_summer_time_of_the_recorded_day() -> None:
    # ニューヨークの 7 月 1 日 0 時半（夏時間、UTC-4）に記録した。冬の差（UTC-5）で数えると 6 月 30 日になる
    summer = replace(SAME, valid_from="2026-07-01", recorded_at="2026-07-01T04:30:00Z")
    # 同じ UTC の時刻でも、1 月（冬時間、UTC-5）は前日の 23 時半。どの固定の差でも両方は満たせない
    winter = replace(SAME, valid_from="2026-01-14", recorded_at="2026-01-15T04:30:00Z")
    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        assert period(summer, None) == f"2026-07-01〜{NOTE}"
        assert period(winter, None) == f"2026-01-14〜{NOTE}"
        assert period(summer, timezone(timedelta(hours=-5))) == "2026-07-01〜"
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()
