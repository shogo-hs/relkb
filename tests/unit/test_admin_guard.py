"""承認画面（ADR 0038）の入口の守りと本体の読み方を、サーバーを立てずに確かめる。"""

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from relkb.adapters.inbound.admin import (
    CHALLENGE_SECONDS,
    MAX_BODY,
    MAX_PATH,
    AdminPort,
    Challenges,
    guard_admin,
)
from relkb.adapters.inbound.server import _read_body

ORIGIN = "https://relkb.example.ts.net:8452"
ADMIN = AdminPort(0, ORIGIN)
DONE = {"type": "http.disconnect"}


def chunk(body: bytes, more: bool = False) -> dict[str, Any]:
    return {"type": "http.request", "body": body, "more_body": more}


@dataclass
class Feed:
    """ASGI の receive の代わり。並べた知らせを順に渡し、渡した数を数える。"""

    messages: list[dict[str, Any]]
    taken: int = 0

    async def __call__(self) -> dict[str, Any]:
        self.taken += 1
        return self.messages.pop(0)


def read(limit: int, *messages: dict[str, Any]) -> tuple[tuple[bytes, bool] | None, int]:
    feed = Feed(list(messages))
    return asyncio.run(_read_body(feed, limit)), feed.taken


def test_a_body_is_read_on_when_a_chunk_ends_exactly_at_the_limit() -> None:
    # ちょうど上限で切れた続きを読まずに渡すと、上限を超えた本体が、切り詰めた形で通ってしまう
    assert read(4, chunk(b"xxxx", True), chunk(b"y")) == ((b"xxxxy", False), 2)


def test_reading_stops_once_the_total_is_over_the_limit() -> None:
    # 1 つずつは上限より小さくても、合計が超えたところで読むのをやめる
    more = [chunk(b"xxx", True) for _ in range(3)]

    assert read(4, *more) == ((b"xxxxxx", True), 2)


def test_a_body_cut_off_by_the_peer_is_not_returned() -> None:
    assert read(4, chunk(b"x", True), DONE) == (None, 2)


def test_a_request_without_a_body_is_empty_and_finished() -> None:
    assert read(4, {"type": "http.request"}) == ((b"", False), 1)


@dataclass
class Passed:
    sent: list[dict[str, Any]] = field(default_factory=list)
    # 中のアプリが receive で受け取ったもの（届かなければ空）
    seen: list[dict[str, Any]] = field(default_factory=list)
    taken: int = 0

    @property
    def status(self) -> int:
        found: int = self.sent[0]["status"]
        return found


def request(*headers: tuple[bytes, bytes], kind: str = "http") -> dict[str, Any]:
    return {
        "type": kind,
        "method": "POST",
        "path": "/sweep",
        "client": ("127.0.0.1", 5000),
        "headers": list(headers),
    }


GOOD = ((b"host", b"relkb.example.ts.net:8452"), (b"origin", ORIGIN.encode()))


def run_guard(scope: dict[str, Any], *messages: dict[str, Any], reads: int = 1) -> Passed:
    """守りに要求を 1 つ通す。中のアプリは receive を reads 回呼んでから 200 を返す。"""
    passed = Passed()
    feed = Feed(list(messages))

    async def app(scope: Any, receive: Any, send: Any) -> None:
        for _ in range(reads):
            passed.seen.append(await receive())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def send(message: dict[str, Any]) -> None:
        passed.sent.append(message)

    asyncio.run(guard_admin(app, ADMIN)(scope, feed, send))
    passed.taken = feed.taken
    return passed


def test_the_guard_closes_a_websocket_without_accepting_it() -> None:
    passed = run_guard(request(*GOOD, kind="websocket"), {"type": "websocket.connect"})

    assert passed.sent == [{"type": "websocket.close"}]
    assert passed.seen == []


def test_a_request_without_a_host_is_misdirected(capsys: pytest.CaptureFixture[str]) -> None:
    passed = run_guard(request((b"origin", ORIGIN.encode())), chunk(b"{}"))

    assert passed.status == 421
    assert passed.seen == []
    assert "承認画面: 421 127.0.0.1 /sweep" in capsys.readouterr().err


def test_a_request_from_an_unknown_peer_is_still_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # すぐ切れた接続では、相手のアドレスが取れないことがある
    passed = run_guard({**request(), "client": None}, chunk(b"{}"))

    assert (passed.status, passed.seen) == (421, [])
    assert capsys.readouterr().err == "承認画面: 421 送信元不明 /sweep\n"


def test_a_refused_path_cannot_control_the_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    run_guard({**request(), "path": "/\x1b[2K\u202ex"}, chunk(b"{}"))

    assert capsys.readouterr().err == "承認画面: 421 127.0.0.1 /?[2K?x\n"


def test_a_path_too_long_for_this_screen_is_not_found(capsys: pytest.CaptureFixture[str]) -> None:
    # 4,300 桁を超える番号は、Python が整数に直せずに例外を出す。そこまで届かせない
    path = "/p/" + "9" * 5000

    refused = run_guard({**request(*GOOD), "method": "GET", "path": path}, chunk(b""))

    assert (refused.status, refused.seen) == (404, [])
    assert capsys.readouterr().err == f"承認画面: 404 127.0.0.1 {path[:100]}…\n"
    longest = "/p/" + "9" * 19 + "/options"
    assert run_guard({**request(*GOOD), "path": longest}, chunk(b"{}")).status == 200
    # 断るのは、上限を超えたときだけ
    for length, status in ((MAX_PATH, 200), (MAX_PATH + 1, 404)):
        path = "/p/".ljust(length, "1")
        assert run_guard({**request(*GOOD), "path": path}, chunk(b"{}")).status == status


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_reading_needs_no_origin_but_writing_does(method: str) -> None:
    host = GOOD[0]

    assert run_guard({**request(host), "method": method}, chunk(b"")).status == 200
    refused = run_guard(request(host), chunk(b"{}"))
    assert (refused.status, refused.seen) == (403, [])


def test_the_app_gets_the_whole_body_once_and_then_the_peer() -> None:
    passed = run_guard(request(*GOOD), chunk(b"{", True), chunk(b"}"), DONE, reads=2)

    assert passed.status == 200
    # 分かれて届いた本体は 1 回にまとめて渡し、2 回目からは相手の知らせ（切断）をそのまま渡す
    assert passed.seen == [chunk(b"{}"), DONE]


@pytest.mark.parametrize(
    ("messages", "taken"),
    [
        # 続きが届く途中なら、残りを読み捨ててから断る
        ([chunk(b"x" * (MAX_BODY + 1), True), chunk(b"rest")], 2),
        # 届き終わっていれば、もう読まない（待つと、相手が切るまで止まる）
        ([chunk(b"x" * (MAX_BODY + 1)), DONE], 1),
    ],
)
def test_a_body_over_the_limit_is_refused_with_the_limit_of_this_port(
    messages: list[dict[str, Any]], taken: int
) -> None:
    passed = run_guard(request(*GOOD), *messages)

    assert passed.status == 413
    assert passed.seen == []
    assert passed.taken == taken
    # 断る文の上限は、今の口（1 MiB）ではなく承認画面の 64 KiB
    assert "要求の本体は 65536 バイトまで" in passed.sent[1]["body"].decode()


class Ticks:
    """テストが進められる、秒の時計。"""

    def __init__(self) -> None:
        self.now = 50.0

    def __call__(self) -> float:
        return self.now


SEEN = "a" * 64


def test_a_challenge_brings_back_what_it_was_issued_for() -> None:
    challenges = Challenges(Ticks())

    found = challenges.read(challenges.issue("drop", "4", SEEN, "c12", "b" * 64), {"drop"})

    assert found is not None
    assert (found.purpose, found.target, found.digest) == ("drop", "4", SEEN)
    assert (found.item, found.listed) == ("c12", "b" * 64)
    # 同じことに 2 回出しても、同じ challenge にはならない
    assert challenges.issue("approve", "4", SEEN) != challenges.issue("approve", "4", SEEN)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("purpose", "approve"),
        ("target", "5"),
        ("digest", "c" * 64),
        ("until", 1e9),
        ("item", "all"),
        ("listed", "c" * 64),
    ],
)
def test_a_challenge_rewritten_in_any_field_is_not_ours(field: str, value: object) -> None:
    challenges = Challenges(Ticks())
    challenge = challenges.issue("drop", "4", SEEN, "c12", "b" * 64)
    mac, body = challenge[:32], json.loads(challenge[32:])
    assert body[field] != value

    forged = mac + json.dumps({**body, field: value}).encode()

    assert challenges.read(mac + json.dumps(body).encode(), {"drop"}) is not None
    assert challenges.read(forged, {"drop", "approve"}) is None


@pytest.mark.parametrize("challenge", [b"", b"x" * 31, b"x" * 32, b"x" * 32 + b"{}"])
def test_a_challenge_we_did_not_issue_is_not_ours(challenge: bytes) -> None:
    assert Challenges(Ticks()).read(challenge, {"approve"}) is None
    # 起動し直すと鍵が変わるので、前の起動で出したものも受けない
    before = Challenges(Ticks()).issue("approve", "4", SEEN)
    assert Challenges(Ticks()).read(before, {"approve"}) is None


def test_a_challenge_is_read_only_for_its_purpose_and_until_its_time() -> None:
    ticks = Ticks()
    challenges = Challenges(ticks)
    challenge = challenges.issue("reject", "4")

    assert challenges.read(challenge, {"approve", "drop"}) is None
    ticks.now += CHALLENGE_SECONDS
    assert challenges.read(challenge, {"approve", "reject"}) is not None
    ticks.now += 0.5
    assert challenges.read(challenge, {"approve", "reject"}) is None


def test_a_spent_challenge_is_refused_until_it_would_have_expired() -> None:
    ticks = Ticks()
    challenges = Challenges(ticks)
    first, second = challenges.issue("reject", "4"), challenges.issue("reject", "4")
    challenges.spend(first)
    ticks.now += CHALLENGE_SECONDS
    # 期限ちょうどまで、使ったことを覚えている（別のものを使っても忘れない）
    challenges.spend(second)

    assert challenges.read(first, {"reject"}) is None
    assert challenges.read(second, {"reject"}) is None
