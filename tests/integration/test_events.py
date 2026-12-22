"""MCP Events（試し、ADR 0037）。メモリの上のクライアントでつなぎ、poll で出来事を読む。"""

import asyncio
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from fastmcp import Client
from fastmcp_events import EventPoll, EventsClientExtension, list_events, poll_events_mcp

from relkb.adapters.home import Home, KnowledgeBase
from relkb.adapters.inbound import server
from relkb.adapters.inbound.cli import main
from relkb.adapters.inbound.events import closed_batch, overdue_batch
from relkb.adapters.inbound.public import DEFAULT_NETWORKS, PublicPort, parse_networks, public_mcp
from relkb.adapters.inbound.server import Fetches, Server, private_mcp
from relkb.application.services.replies import local_now
from relkb.application.use_cases.notices import ClosedBasis, Notices, OverdueDay

from .conftest import CALLER, FakeClock, fact, machine_zone
from .test_public import PUBLIC_HOST
from .test_server import WAIT, wait_until

PERSON = {"locator": "person:山田", "quote": "それで進めて"}


@pytest.fixture
def fetches() -> Iterator[Fetches]:
    opened = Fetches()
    yield opened
    opened.close()


def _poll(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches, name: str, cursor: Any, **options: Any
) -> Any:
    mcp = private_mcp(kb, clock, fetches, events=True)

    async def run() -> Any:
        async with Client(mcp, extensions=[EventsClientExtension()]) as client:
            return await poll_events_mcp(client, name, cursor=cursor, **options)

    return asyncio.run(run())


def test_events_are_offered_only_when_turned_on(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    async def names(events: bool) -> list[str]:
        mcp = private_mcp(kb, clock, fetches, events=events)
        async with Client(mcp, extensions=[EventsClientExtension()]) as client:
            try:
                return sorted(t.name for t in await list_events(client))
            except RuntimeError:
                return []

    assert asyncio.run(names(True)) == ["relkb.basis_closed", "relkb.claims_overdue"]
    assert asyncio.run(names(False)) == []


def test_a_claim_is_announced_on_the_day_its_overdue_mark_appears(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))  # 11-25 に確かめ、期限は 12-25。印は 12-26 から
    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    start = _poll(kb, clock, fetches, "relkb.claims_overdue", None)
    assert (start.events, start.cursor) == ([], "2026-12-20")

    clock.now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    later = _poll(kb, clock, fetches, "relkb.claims_overdue", start.cursor)

    assert [(e.event_id, e.data) for e in later.events] == [
        ("overdue:2026-12-26", {"day": "2026-12-26", "claim_ids": ["c1"], "total": 1})
    ]
    assert later.cursor == "2026-12-27"
    assert _poll(kb, clock, fetches, "relkb.claims_overdue", later.cursor).events == []


def _contract(kb: KnowledgeBase, *bases: str) -> None:
    """根拠を持つ決定を覚える。"""
    kb.remember(
        CALLER,
        fact(
            f"安いので全員ぶん契約する（{'・'.join(bases)}）",
            kind="decision",
            recheck_days=None,
            sources=[PERSON],
            scope="契約" + "".join(bases),
            based_on=[{"claim": b, "effect": "契約を決めた"} for b in bases],
        ),
    )


def test_a_closed_basis_is_announced_with_the_claims_built_on_it(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("席は 30 ある"))
    _contract(kb, "c1")
    start = _poll(kb, clock, fetches, "relkb.basis_closed", None)
    assert (start.events, start.cursor) == ([], "2026-11-25T12:00:00Z")

    # c2 は根拠にされていないので知らせない。c1 は c3 の根拠。今の秒に閉じたものは次の poll に回す
    kb.retire(CALLER, "c2", "席が減った")
    kb.retire(CALLER, "c1", "提供が終わった")
    assert _poll(kb, clock, fetches, "relkb.basis_closed", start.cursor).events == []
    clock.now = datetime(2026, 11, 25, 12, 0, 1, tzinfo=UTC)
    later = _poll(kb, clock, fetches, "relkb.basis_closed", start.cursor)

    assert [(e.event_id, e.data) for e in later.events] == [
        ("closed:c1", {"closed_claim_id": "c1", "dependent_claim_ids": ["c3"], "total": 1})
    ]
    assert later.cursor == "2026-11-25T12:00:01Z"
    # 知らせ終えたものは、次の poll で繰り返さない
    assert _poll(kb, clock, fetches, "relkb.basis_closed", later.cursor).events == []


def test_a_smaller_id_closed_later_in_the_same_second_is_not_lost(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    for text in ["料金は月 100 円", "席は 30 ある"]:
        kb.remember(CALLER, fact(text))
    _contract(kb, "c1")
    _contract(kb, "c2")
    start = _poll(kb, clock, fetches, "relkb.basis_closed", None)
    kb.retire(CALLER, "c2", "席が減った")
    middle = _poll(kb, clock, fetches, "relkb.basis_closed", start.cursor)
    # 同じ秒のうちに、id の小さい c1 があとから閉じる
    kb.retire(CALLER, "c1", "提供が終わった")
    clock.now = datetime(2026, 11, 25, 12, 0, 1, tzinfo=UTC)

    later = _poll(kb, clock, fetches, "relkb.basis_closed", middle.cursor)

    assert [e.event_id for e in later.events] == ["closed:c1", "closed:c2"]


def test_closed_bases_in_one_second_are_read_one_by_one(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    for text in ["料金は月 100 円", "席は 30 ある"]:
        kb.remember(CALLER, fact(text))
    _contract(kb, "c1")
    _contract(kb, "c2")
    start = _poll(kb, clock, fetches, "relkb.basis_closed", None)
    kb.retire(CALLER, "c1", "提供が終わった")
    kb.retire(CALLER, "c2", "席が減った")
    clock.now = datetime(2026, 11, 25, 12, 0, 1, tzinfo=UTC)

    seen, cursor = [], start.cursor
    for _ in range(3):
        batch = _poll(kb, clock, fetches, "relkb.basis_closed", cursor, max_events=1)
        seen += [e.event_id for e in batch.events]
        cursor = batch.cursor

    assert seen == ["closed:c1", "closed:c2"]
    assert cursor == "2026-11-25T12:00:01Z"


class _Notices:
    """決まった出来事を返す Notices の代わり。今は 2026-12-31T12:00:00Z。"""

    def __init__(self, days: list[OverdueDay], closed: list[ClosedBasis]) -> None:
        self.days = days
        self.closed = closed
        self.asked = 0

    def today(self) -> str:
        return "2026-12-31"

    def now_stamp(self) -> str:
        return "2026-12-31T12:00:00Z"

    def since(self, max_age_ms: int) -> datetime:
        assert max_age_ms == 86_400_000  # 1 日
        return datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    def day_start(self, day: str) -> datetime:
        return datetime.fromisoformat(f"{day}T00:00:00+00:00")

    def overdue_between(self, after: str, until: str) -> list[OverdueDay]:
        self.asked += 1
        return self.days

    def closed_since(
        self, since: str, after_id: int | None, limit: int
    ) -> tuple[list[ClosedBasis], str, bool]:
        return self.closed, "2026-12-31T12:00:00Z", False


def test_overdue_poll_stops_at_the_limit_and_skips_work_when_caught_up() -> None:
    days = [OverdueDay(f"2026-12-{d:02d}", [d], 1) for d in range(10, 13)]
    fake = _Notices(days, [])
    notices = cast(Any, fake)

    batch = overdue_batch(notices, EventPoll(cursor="2026-12-01", max_events=2))
    assert ([e.event_id for e in batch.events], batch.cursor, batch.has_more) == (
        ["overdue:2026-12-10", "overdue:2026-12-11"],
        "2026-12-11",
        True,
    )
    # 今日まで知らせ終えていれば、全部の主張を読まない。読めない位置・今日より後の位置は今日にする
    for cursor in ["2026-12-31", "壊れた位置", "9999-99-99", "2027-01-01", "2026-02-30"]:
        assert overdue_batch(notices, EventPoll(cursor=cursor)).cursor == "2026-12-31"
    assert fake.asked == 1


def test_overdue_poll_skips_days_older_than_the_clients_max_age() -> None:
    days = [OverdueDay(f"2026-12-{d:02d}", [d], 1) for d in (29, 30, 31)]
    notices = cast(Any, _Notices(days, []))

    batch = overdue_batch(notices, EventPoll(cursor="2026-12-01", max_age_ms=86_400_000))

    # 12-30 の印は 0 時に付いたので、1 日前（12-30 の 12 時）より古い
    assert ([e.event_id for e in batch.events], batch.truncated) == (["overdue:2026-12-31"], True)


def test_closed_poll_stops_at_the_limit_and_resumes_after_the_last_one() -> None:
    closed = [ClosedBasis(i, f"2026-12-0{i}T00:00:00Z", [i + 10], 1) for i in range(1, 4)]
    notices = cast(Any, _Notices([], closed))

    batch = closed_batch(notices, EventPoll(cursor="2026-12-01T00:00:00Z", max_events=2))

    # 件数で切っただけなら、取りこぼしではない
    assert ([e.event_id for e in batch.events], batch.cursor, batch.has_more, batch.truncated) == (
        ["closed:c1", "closed:c2"],
        "2026-12-02T00:00:00Z|2",
        True,
        False,
    )


@pytest.mark.parametrize(
    "cursor",
    [
        "壊れた",
        "Z|1",
        "|123",
        "2026-12-01T00:00:00Z|",
        "2026-12-01T00:00:00Z|1" + "0" * 20,
        "2027-01-01T00:00:00Z",
    ],
)
def test_closed_poll_restarts_from_now_on_a_cursor_it_cannot_read(cursor: str) -> None:
    notices = cast(Any, _Notices([], []))

    batch = closed_batch(notices, EventPoll(cursor=cursor))

    assert (list(batch.events), batch.cursor) == ([], "2026-12-31T12:00:00Z")


def test_closed_poll_skips_closes_older_than_the_clients_max_age() -> None:
    closed = [
        ClosedBasis(1, "2026-12-29T00:00:00Z", [11], 1),
        ClosedBasis(2, "2026-12-31T00:00:00Z", [12], 1),
    ]
    notices = cast(Any, _Notices([], closed))

    batch = closed_batch(notices, EventPoll(cursor="2026-12-01T00:00:00Z", max_age_ms=86_400_000))

    assert ([e.event_id for e in batch.events], batch.truncated) == (["closed:c2"], True)


def test_notices_cap_the_ids_but_count_them_all(kb: KnowledgeBase, clock: FakeClock) -> None:
    # 似た主張の検査は同じ範囲の中だけなので、範囲を分けて 25 件を覚える
    for n in range(25):
        assert kb.remember(CALLER, fact(f"料金表の {n} 行目は月 {100 + n} 円", scope=f"s{n}")).ok

    (day,) = Notices(kb.store, kb.docs, clock).overdue_between("2026-12-20", "2026-12-31")

    assert (day.day, day.claims, day.total) == ("2026-12-26", list(range(1, 21)), 25)


def test_overdue_days_follow_the_search_mark_and_skip_closed_and_undated_claims(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))  # 期限 12-25、印は 12-26
    kb.remember(
        CALLER, fact("保存先はフォルダ", kind="decision", recheck_days=None, sources=[PERSON])
    )
    kb.remember(CALLER, fact("席は 30 ある", scope="席"))
    kb.retire(CALLER, "c3", "席が減った")
    kb.remember(CALLER, fact("手数料は無い", recheck_days=31, scope="手数料"))  # 印は 12-27
    notices = Notices(kb.store, kb.docs, clock)

    def days(after: str, until: str) -> list[tuple[str, list[int]]]:
        return [(d.day, d.claims) for d in notices.overdue_between(after, until)]

    assert days("2026-12-24", "2026-12-25") == []
    assert days("2026-12-25", "2026-12-26") == [("2026-12-26", [1])]
    assert days("2026-12-26", "2026-12-27") == [("2026-12-27", [4])]
    assert days("2026-12-20", "2026-12-31") == [("2026-12-26", [1]), ("2026-12-27", [4])]


def test_a_basis_closed_by_replaces_names_claims_two_steps_away(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    for text, basis in [("安いので全員ぶん使える", "c1"), ("研修は全員で組める", "c2")]:
        kb.remember(
            CALLER,
            fact(
                text,
                kind="inference",
                recheck_days=None,
                based_on=[{"claim": basis, "effect": "前提"}],
            ),
        )
    start = _poll(kb, clock, fetches, "relkb.basis_closed", None)
    replaced = fact(
        "料金は月 120 円", replaces="c1", replace_reason="値上げ", valid_from="2026-11-25"
    )
    assert kb.remember(CALLER, replaced).ok
    clock.now = datetime(2026, 11, 25, 12, 0, 1, tzinfo=UTC)

    later = _poll(kb, clock, fetches, "relkb.basis_closed", start.cursor)

    assert [e.data for e in later.events] == [
        {"closed_claim_id": "c1", "dependent_claim_ids": ["c2", "c3"], "total": 2}
    ]


@pytest.mark.parametrize(("asked", "returned"), [(None, 10), (50, 10), (0, 1), (3, 3)])
def test_a_poll_returns_at_most_ten_events_and_at_least_one(
    asked: int | None, returned: int
) -> None:
    days = [OverdueDay(f"2026-12-{d:02d}", [d], 1) for d in range(1, 13)]
    notices = cast(Any, _Notices(days, []))

    batch = overdue_batch(notices, EventPoll(cursor="2026-11-30", max_events=asked))

    assert (len(batch.events), batch.has_more) == (returned, True)


def test_restarting_from_an_unreadable_cursor_says_events_may_be_missed() -> None:
    notices = cast(Any, _Notices([], []))

    assert overdue_batch(notices, EventPoll(cursor="２０２６-１２-０１")).truncated is True
    assert overdue_batch(notices, EventPoll(cursor=None)).truncated is False
    assert closed_batch(notices, EventPoll(cursor="壊れた")).truncated is True
    assert closed_batch(notices, EventPoll(cursor=None)).truncated is False


def test_the_public_port_offers_no_events(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    async def names() -> list[str]:
        async with Client(
            public_mcp(kb, clock, fetches), extensions=[EventsClientExtension()]
        ) as c:
            try:
                return [t.name for t in await list_events(c)]
            except RuntimeError:
                return []

    assert asyncio.run(names()) == []


@pytest.mark.parametrize(
    ("value", "expected"), [("1", True), (" 1 ", True), ("0", None), ("", None)]
)
def test_serve_turns_events_on_only_with_relkb_events_1(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool | None
) -> None:
    passed: list[bool | None] = []

    class FakeServer:
        def __init__(self, home: Any, port: int, **options: Any) -> None:
            passed.append(options.get("events"))

        def run(self) -> None:
            pass

    monkeypatch.setattr(server, "Server", FakeServer)
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setenv("RELKB_EVENTS", value)

    assert main(["serve"]) == 0
    assert passed == [expected]


def test_serve_refuses_an_events_setting_it_would_ignore(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setenv("RELKB_EVENTS", "true")

    assert main(["serve"]) == 1
    assert capsys.readouterr().err == "RELKB_EVENTS は 1（使う）か 0 にする（受け取った値: true）\n"


@pytest.mark.parametrize("max_age_ms", [10**18, -86_400_000, -(10**18)])
def test_an_extreme_max_age_does_not_crash_and_a_negative_one_means_now(
    kb: KnowledgeBase, clock: FakeClock, max_age_ms: int
) -> None:
    notices = Notices(kb.store, kb.docs, clock)
    since = notices.since(max_age_ms)

    # 古すぎれば限り無し（何も飛ばさない）、負なら 0 とみなして今
    assert since is None if max_age_ms > 0 else since == clock.now


def test_max_age_is_compared_without_dropping_fractions_of_a_second() -> None:
    class Notices_(_Notices):
        def since(self, max_age_ms: int) -> datetime:
            return datetime(2026, 12, 30, 12, 0, 0, 500_000, tzinfo=UTC)

    closed = [
        ClosedBasis(1, "2026-12-30T12:00:00Z", [11], 1),  # 0.5 秒だけ古い
        ClosedBasis(2, "2026-12-30T12:00:01Z", [12], 1),
    ]
    batch = closed_batch(
        cast(Any, Notices_([], closed)), EventPoll(cursor="2026-12-01T00:00:00Z", max_age_ms=1)
    )

    assert ([e.event_id for e in batch.events], batch.truncated) == (["closed:c2"], True)


def test_the_start_of_a_day_counts_summer_time_on_the_machine_clock(kb: KnowledgeBase) -> None:
    notices = Notices(kb.store, kb.docs, local_now)
    with machine_zone("America/New_York"):
        # 2026-03-08 は 2 時に夏時間が始まるので、0 時はまだ冬時間（UTC-5）。7 月は夏時間（UTC-4）
        spring, summer = notices.day_start("2026-03-08"), notices.day_start("2026-07-01")

    assert spring.isoformat() == "2026-03-08T00:00:00-05:00"
    assert summer.isoformat() == "2026-07-01T00:00:00-04:00"


def test_max_age_counts_real_time_across_a_summer_time_change(kb: KnowledgeBase) -> None:
    from zoneinfo import ZoneInfo

    # 2026-03-08 03:30 EDT（07:30 UTC）。2 時に夏時間が始まったので、2.5 時間前は 05:00 UTC
    def clock() -> datetime:
        return datetime(2026, 3, 8, 3, 30, tzinfo=ZoneInfo("America/New_York"))

    since = Notices(kb.store, kb.docs, clock).since(9_000_000)

    assert since == datetime(2026, 3, 8, 5, 0, tzinfo=UTC)


def test_the_start_of_a_day_uses_the_zone_of_an_injected_clock(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    # 差し込んだ時計（UTC）なら、機械のタイムゾーンによらずその時計のタイムゾーンの 0 時
    with machine_zone("Asia/Tokyo"):
        start = Notices(kb.store, kb.docs, clock).day_start("2026-12-26")

    assert start.isoformat() == "2026-12-26T00:00:00+00:00"


def _served_events(home: Home, clock: FakeClock, public: bool, events: bool = False) -> list[str]:
    """常駐を立て、今の口に HTTP でつないで出来事の種類を読む。"""
    port = PublicPort(0, frozenset({PUBLIC_HOST}), parse_networks(DEFAULT_NETWORKS))
    # 頼まないときは events を渡さず、既定で載らないことを確かめる
    shared = port if public else None
    running = (
        Server(home, 0, clock, public=shared, events=True)
        if events
        else Server(home, 0, clock, public=shared)
    )
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    wait_until(lambda: running.started or not thread.is_alive())
    assert running.address is not None

    async def names() -> list[str]:
        url = f"http://127.0.0.1:{running.address[1]}/mcp"  # type: ignore[index]
        async with Client(url, auth=home.token(), extensions=[EventsClientExtension()]) as c:
            try:
                return sorted(t.name for t in await list_events(c))
            except RuntimeError:
                return []

    try:
        return asyncio.run(names())
    finally:
        running.stop()
        thread.join(WAIT)


@pytest.mark.parametrize("public", [False, True])
def test_the_running_server_offers_events_only_when_asked(
    home: Home, clock: FakeClock, public: bool
) -> None:
    assert _served_events(home, clock, public, events=True) == [
        "relkb.basis_closed",
        "relkb.claims_overdue",
    ]
    assert _served_events(home, clock, public) == []


def test_closed_since_pages_by_the_limit_and_ends_at_now(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    for text in ["料金は月 100 円", "席は 30 ある"]:
        kb.remember(CALLER, fact(text))
    _contract(kb, "c1")
    _contract(kb, "c2")
    kb.retire(CALLER, "c1", "提供が終わった")
    kb.retire(CALLER, "c2", "席が減った")
    clock.now = datetime(2026, 11, 25, 12, 0, 1, tzinfo=UTC)
    notices = Notices(kb.store, kb.docs, clock)

    def page(after_id: int | None, limit: int) -> tuple[list[int], str, bool]:
        found, position, more = notices.closed_since("2026-11-25T12:00:00Z", after_id, limit)
        return [b.closed for b in found], position, more

    assert page(None, 1) == ([1], "2026-11-25T12:00:00Z|1", True)
    assert page(1, 1) == ([2], "2026-11-25T12:00:01Z", False)
    assert page(None, 2) == ([1, 2], "2026-11-25T12:00:01Z", False)


def test_overdue_days_read_note_sources_through_the_documents(
    kb: KnowledgeBase, clock: FakeClock, fetches: Fetches
) -> None:
    locator = kb.write_doc(CALLER, "まとめ", "料金は月 100 円と測った\n").text.split(" を置いた")[0]
    kb.remember(
        CALLER,
        fact("料金は月 100 円", sources=[{"locator": locator, "quote": "料金は月 100 円と測った"}]),
    )

    (day,) = Notices(kb.store, kb.docs, clock).overdue_between("2026-12-20", "2026-12-31")
    # 常駐に載せた口も、文書の置き場を読んで答える
    clock.now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    polled = _poll(kb, clock, fetches, "relkb.claims_overdue", "2026-12-20")

    assert (day.day, day.claims) == ("2026-12-26", [1])
    assert [e.event_id for e in polled.events] == ["overdue:2026-12-26"]


def test_overdue_poll_edges_of_the_cursor_the_limit_and_the_max_age() -> None:
    days = [OverdueDay(f"2026-12-{d:02d}", [d], 1) for d in (30, 31)]
    notices = cast(Any, _Notices(days, []))

    caught_up = overdue_batch(notices, EventPoll(cursor="2026-12-31"))
    exact = overdue_batch(notices, EventPoll(cursor="2026-12-01", max_events=2))

    assert (caught_up.cursor, caught_up.truncated) == ("2026-12-31", False)
    assert (len(exact.events), exact.has_more, exact.truncated) == (2, False, False)


def test_overdue_poll_keeps_a_day_that_starts_exactly_at_the_max_age() -> None:
    class Notices_(_Notices):
        def since(self, max_age_ms: int) -> datetime:
            return datetime(2026, 12, 31, 0, 0, tzinfo=UTC)

    days = [OverdueDay("2026-12-31", [1], 1)]

    batch = overdue_batch(
        cast(Any, Notices_(days, [])), EventPoll(cursor="2026-12-01", max_age_ms=1)
    )

    assert [e.event_id for e in batch.events] == ["overdue:2026-12-31"]


def test_closed_poll_edges_of_the_limit_and_the_max_age() -> None:
    class Notices_(_Notices):
        def since(self, max_age_ms: int) -> datetime:
            return datetime(2026, 12, 2, 0, 0, tzinfo=UTC)

    closed = [ClosedBasis(i, f"2026-12-0{i}T00:00:00Z", [i + 10], 1) for i in (2, 3)]

    batch = closed_batch(
        cast(Any, Notices_([], closed)),
        EventPoll(cursor="2026-12-01T00:00:00Z", max_events=2, max_age_ms=1),
    )

    # ちょうど古さの限りの c2 は入れ、ちょうど件数の上限なら続きは無い
    assert ([e.event_id for e in batch.events], batch.has_more, batch.truncated) == (
        ["closed:c2", "closed:c3"],
        False,
        False,
    )


@pytest.mark.parametrize(
    ("cursor", "accepted"),
    [
        ("2026-12-31T12:00:00Z", True),  # 今と同じ秒
        ("2026-12-01T00:00:00Z|" + "9" * 12, True),
        ("2026-12-01T00:00:00Z|" + "9" * 13, False),
        ("2026-12-01T00:00:00Z|１２", False),
        ("2026-12-01T00:00:00Z|", False),
        ("2027-01-01T00:00:00Z", False),
    ],
)
def test_closed_cursor_edges(cursor: str, accepted: bool) -> None:
    batch = closed_batch(cast(Any, _Notices([], [])), EventPoll(cursor=cursor))

    assert batch.truncated is not accepted
