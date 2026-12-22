"""日付と日時を、文字列の比較で前後が決まる形にそろえる（ADR 0004）。"""

from datetime import UTC, date, datetime, tzinfo

from relkb.i18n import tr

_STAMP = "%Y-%m-%dT%H:%M:%SZ"


def to_date(value: str, today: date) -> str:
    """日付を `2026-11-25` の形にそろえる。

    Args:
        value: 受け取った日付。
        today: 今日。これより後の日付は受け付けない。

    Returns:
        そろえた日付。

    Raises:
        ValueError: 日付として読めないか、未来の日付のとき。
    """
    parsed = date.fromisoformat(value.strip())
    if parsed > today:
        raise ValueError(tr(t"未来の日付: {value}"))
    return parsed.isoformat()


def to_stamp(moment: datetime) -> str:
    """日時を、UTC の秒までの `2026-11-25T07:00:00Z` の形にする。

    Args:
        moment: タイムゾーンつきの日時。

    Returns:
        そろえた日時。
    """
    return moment.astimezone(UTC).strftime(_STAMP)


def is_stamp(value: str) -> bool:
    """文字列が `to_stamp` の形どおりかを返す。

    Args:
        value: 確かめる文字列。

    Returns:
        形どおりなら真。`+09:00` つきや小数の秒は偽（文字列の比較が外れるため）。
    """
    try:
        return datetime.strptime(value, _STAMP).strftime(_STAMP) == value
    except ValueError:
        return False


def stamp_day(stamp: str, zone: tzinfo | None) -> str | None:
    """`to_stamp` の形の日時を、タイムゾーンの日付にする。

    「今日」を機械のタイムゾーンで数えるので、日時と日付を比べるときは日時の側をそろえる
    （UTC のまま比べると、日本時間の 0〜9 時の日時が前日になる）。

    Args:
        stamp: UTC の日時（`2026-11-25T07:00:00Z`）。
        zone: そろえる先のタイムゾーン。None なら機械のタイムゾーン。

    Returns:
        `2026-11-25` の形の日付。形が違うか、タイムゾーンに移せなければ None。
    """
    try:
        # 9999-12-31T23:59:59Z のような端の日時は、東のタイムゾーンに移すと年が溢れる
        return (
            datetime.strptime(stamp, _STAMP).replace(tzinfo=UTC).astimezone(zone).date().isoformat()
        )
    except ValueError, OverflowError:
        return None
