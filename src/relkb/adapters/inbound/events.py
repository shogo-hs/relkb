"""MCP Events（io.modelcontextprotocol/events、SEP-3415）で、見直す合図を知らせる（Issue #15、ADR 0037）。

試しの機能で、環境変数 RELKB_EVENTS=1 のときだけ、常駐の非公開の口に載せる。出来事は保存せず、購読者が
取りに来るたびに保存先から読む（fastmcp-events の reader）。reader は async にして、保存先を開いた受け付けの
ループのスレッドで動かす（ADR 0010。同期の reader は別のスレッドに回される）。
"""

import re
from datetime import date, datetime

from fastmcp import FastMCP
from fastmcp_events import Event, EventBatch, EventPoll, EventsExtension
from pydantic import BaseModel

from relkb.application.use_cases.notices import Notices
from relkb.domain.value_objects.dates import is_stamp

# 1 回の poll で返す出来事の数
MAX_EVENTS = 10
# 閉じた主張を 1 回の poll で見る数
SCAN = 100
# 位置に入れる id の桁の上限（主張の id は数万まで。長い数字で保存先に渡す値が溢れないように）
MAX_ID_DIGITS = 12
# \d は全角の数字にも当たるので、ASCII の数字に限る
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class ClaimsOverdue(BaseModel):
    """その日に、再確認の期限を過ぎて初めて「要再確認」の印が付いた主張がある。

    id は最大 20 件で、total が全部の件数。中身は history で読む。出所を読み直し、今も正しければ recheck、
    変わっていれば remember の replaces。自動で書き換えず、まず人に知らせる。
    """

    day: str
    claim_ids: list[str]
    total: int


class BasisClosed(BaseModel):
    """根拠にされていた主張が閉じた（retire か replaces）。

    dependent_claim_ids はそれを何段かで根拠にしている有効な主張（最大 20 件で、total が全部の件数）。
    history で経緯を読んで見直す。自動で書き換えず、まず人に知らせる。
    """

    closed_claim_id: str
    dependent_claim_ids: list[str]
    total: int


def add_events(mcp: FastMCP, notices: Notices) -> None:
    """MCP のサーバーに、2 つの出来事を載せる。

    配り方は poll と push（fastmcp-events の既定）。webhook は設定しないので使えない。

    Args:
        mcp: 載せる先のサーバー。
        notices: 出来事を読むユースケース。
    """
    events = EventsExtension()
    mcp.add_extension(events)
    events.event("relkb.claims_overdue")(ClaimsOverdue)
    events.event("relkb.basis_closed")(BasisClosed)

    @events.reader(ClaimsOverdue)
    async def read_overdue(poll: EventPoll) -> EventBatch:
        return overdue_batch(notices, poll)

    @events.reader(BasisClosed)
    async def read_closed(poll: EventPoll) -> EventBatch:
        return closed_batch(notices, poll)


def _limit(poll: EventPoll) -> int:
    """1 回の poll で返す出来事の数を決める。

    Args:
        poll: 受けた poll。

    Returns:
        クライアントが求めた数と MAX_EVENTS の小さいほう（1 以上）。
    """
    asked = MAX_EVENTS if poll.max_events is None else poll.max_events
    return max(1, min(asked, MAX_EVENTS))


def _day(value: str | None, today: str) -> str | None:
    """位置の日付を読む。

    Args:
        value: 受けた位置。
        today: 今日。

    Returns:
        実在する `YYYY-MM-DD` で、今日より後でなければその日。読めなければ None。
    """
    if value is None or not _DAY.fullmatch(value):
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value if value <= today else None


def overdue_batch(notices: Notices, poll: EventPoll) -> EventBatch:
    """「要再確認になった主張」の poll に答える。位置（カーソル）は、知らせ終えた日（`YYYY-MM-DD`）。

    出来事は保存せず、poll したときの主張の状態から計算する。そのあいだに recheck されて要再確認でなくなった主張や、
    位置より前の日に印が付いたことになる主張（古い日付で覚えた主張）は知らせない。

    Args:
        notices: 出来事を読むユースケース。
        poll: 受けた poll。

    Returns:
        位置の翌日から今日までに要再確認になった主張を、1 日 1 件の出来事にしたもの。位置が無い（購読を
        始めた）・読めない・今日より後のときは、出来事を返さず今日を位置にする。今日まで知らせ終えていれば、
        全部の主張を読まない。max_age_ms より古い日は飛ばして truncated を立てる。
    """
    today = notices.today()
    after = _day(poll.cursor, today)
    if after is None or after == today:
        # 読めない位置で始め直すときは、取りこぼしたかもしれないと知らせる
        return EventBatch(cursor=today, truncated=after is None and poll.cursor is not None)
    days = notices.overdue_between(after, today)
    oldest = notices.since(poll.max_age_ms) if poll.max_age_ms is not None else None
    # 印が付いたのはその日の 0 時（時計のタイムゾーン）。それが古さの限りより前なら飛ばす
    fresh = [d for d in days if oldest is None or notices.day_start(d.day) >= oldest]
    limit = _limit(poll)
    shown = fresh[:limit]
    found = [
        Event(
            data={"day": d.day, "claim_ids": [f"c{i}" for i in d.claims], "total": d.total},
            event_id=f"overdue:{d.day}",
        )
        for d in shown
    ]
    more = len(fresh) > limit
    return EventBatch(
        events=found,
        cursor=shown[-1].day if more else today,
        has_more=more,
        truncated=len(fresh) < len(days),
    )


def _closed_cursor(value: str | None, now: str) -> tuple[str, int | None] | None:
    """「根拠が閉じた」の位置を読む。

    Args:
        value: 受けた位置。`日時` か、件数で切ったときの `日時|id`。
        now: 今の日時。

    Returns:
        日時と id（無ければ None）。読めないか、今より後なら None。
    """
    if value is None:
        return None
    stamp, _, number = value.partition("|")
    if not is_stamp(stamp) or stamp > now:
        return None
    if not number:
        return (stamp, None) if "|" not in value else None
    digits = number.isascii() and number.isdigit() and len(number) <= MAX_ID_DIGITS
    return (stamp, int(number)) if digits else None


def closed_batch(notices: Notices, poll: EventPoll) -> EventBatch:
    """「根拠が閉じた」の poll に答える。位置は「この日時より前に閉じたものは知らせ終えた」の日時。

    件数で切ったときだけ、同じ秒の続きから読めるよう `日時|id` にする。根拠にしている主張は、poll したときに
    有効なもの。

    Args:
        notices: 出来事を読むユースケース。
        poll: 受けた poll。

    Returns:
        位置の日時以降に閉じた主張のうち、有効な主張の根拠になっていたものを、1 件ずつの出来事にしたもの。
        位置が無い（購読を始めた）・読めない・今より後のときは、出来事を返さず今の日時を位置にする。
        max_age_ms より前に閉じたものは飛ばして truncated を立てる。
    """
    now = notices.now_stamp()
    start = _closed_cursor(poll.cursor, now)
    if start is None:
        return EventBatch(cursor=now, truncated=poll.cursor is not None)
    since, after_id = start
    found, position, more = notices.closed_since(since, after_id, SCAN)
    oldest = notices.since(poll.max_age_ms) if poll.max_age_ms is not None else None
    # 秒未満を切り捨てずに比べる
    fresh = [b for b in found if oldest is None or datetime.fromisoformat(b.at) >= oldest]
    # 取りこぼしは古さの限りで飛ばしたときだけ。件数で切った分は続きで返す
    skipped = len(fresh) < len(found)
    limit = _limit(poll)
    if len(fresh) > limit:
        # 件数で切ったときだけ、同じ秒の続きから読めるよう id も位置に入れる
        fresh, more = fresh[:limit], True
        position = f"{fresh[-1].at}|{fresh[-1].closed}"
    batch = [
        Event(
            data={
                "closed_claim_id": f"c{b.closed}",
                "dependent_claim_ids": [f"c{i}" for i in b.dependents],
                "total": b.total,
            },
            event_id=f"closed:c{b.closed}",
        )
        for b in fresh
    ]
    return EventBatch(events=batch, cursor=position, has_more=more, truncated=skipped)
