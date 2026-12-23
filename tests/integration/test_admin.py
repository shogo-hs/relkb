"""承認画面（ADR 0038）を、本物の Server を 3 本目の待ち受けで立て、テスト用のパスキーで署名して確かめる。"""

import errno
import hashlib
import json
import re
import secrets
import socket
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url, encode_cbor

from relkb.adapters.home import Home, KnowledgeBase, admin_origin, open_knowledge_base
from relkb.adapters.inbound.admin import AdminPort, Passkeys, parse_origin
from relkb.adapters.inbound.cli import admin_port, main
from relkb.adapters.inbound.public import PUBLIC_TOOLS, PublicPort
from relkb.adapters.inbound.server import ServeError, Server
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.application.use_cases import disposal
from relkb.domain.entities.records import NewProposal, Proposal

from .conftest import CALLER, FakeClock, fact
from .test_disposal import WEATHER, WHY, bundle, propose
from .test_server import WAIT, Running, calls, wait_until
from .test_server import call as private_call

ORIGIN = "https://relkb.example.ts.net:8452"
HOST = "relkb.example.ts.net:8452"


class Authenticator:
    """テスト用のパスキー。P-256 の鍵で、authenticatorData と clientDataJSON を組み立てて署名する。"""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.raw_id = secrets.token_bytes(16)
        self.count = 0

    @property
    def id(self) -> str:
        return bytes_to_base64url(self.raw_id)

    @property
    def cose(self) -> dict[int, Any]:
        """登録で渡す公開鍵（COSE の形）。"""
        numbers = self.key.public_key().public_numbers()
        return {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32), -3: numbers.y.to_bytes(32)}

    def create(
        self, options: dict[str, Any], origin: str = ORIGIN, *, uv: bool = True
    ) -> dict[str, Any]:
        attested = bytes(16) + len(self.raw_id).to_bytes(2) + self.raw_id + encode_cbor(self.cose)
        data = self._data(options["rp"]["id"], uv=uv, more=0x40) + attested
        client = self._client("webauthn.create", options["challenge"], origin)
        attestation = encode_cbor({"fmt": "none", "attStmt": {}, "authData": data})
        return self._credential(
            {"clientDataJSON": _b64(client), "attestationObject": _b64(attestation)}
        )

    def get(
        self,
        options: dict[str, Any],
        origin: str = ORIGIN,
        *,
        uv: bool = True,
        count: int | None = None,
    ) -> dict[str, Any]:
        self.count = self.count + 1 if count is None else count
        data = self._data(options["rpId"], uv=uv)
        client = self._client("webauthn.get", options["challenge"], origin)
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        sent = {"clientDataJSON": _b64(client), "authenticatorData": _b64(data)}
        return self._credential({**sent, "signature": _b64(signature)})

    def _data(self, rp_id: str, *, uv: bool, more: int = 0) -> bytes:
        # 利用者がいた（0x01）・本人を確かめた（0x04）・登録の鍵が続く（0x40）
        flags = 0x01 | (0x04 if uv else 0) | more
        return hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + self.count.to_bytes(4)

    def _client(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def _credential(self, response: dict[str, str]) -> dict[str, Any]:
        return {"id": self.id, "rawId": self.id, "type": "public-key", "response": response}


def _b64(data: bytes) -> str:
    return bytes_to_base64url(data)


@dataclass
class Admin:
    url: str
    server: Server
    thread: threading.Thread
    private: Running


@dataclass
class Answer:
    status: int
    text: str
    headers: dict[str, str]

    def json(self) -> dict[str, Any]:
        assert self.headers.get("content-type", "").startswith("application/json"), self.text
        found: dict[str, Any] = json.loads(self.text)
        return found


def start_admin(
    home: Home, clock: FakeClock, ticks: Callable[[], float] | None = None, port: int = 0
) -> Admin:
    # 渡さなければ、期限を測る時計も FakeClock と一緒に進む
    ticks = ticks or (lambda: clock.now.timestamp())
    server = Server(home, 0, clock, admin=AdminPort(port, ORIGIN), ticks=ticks)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_until(lambda: server.started or not thread.is_alive())
    assert server.started
    assert server.address is not None and server.admin_address is not None
    assert server.public_address is None
    private_port = server.address[1]
    private = Running(f"http://127.0.0.1:{private_port}/mcp", home.token(), private_port)
    return Admin(f"http://127.0.0.1:{server.admin_address[1]}", server, thread, private)


def prepared(home: Home, clock: FakeClock, setup: Callable[[KnowledgeBase], None]) -> None:
    """サーバーを立てる前に、保存先を開いて中身を作り、閉じる（サーバーがロックを取る）。"""
    kb = open_knowledge_base(home, clock)
    try:
        setup(kb)
    finally:
        kb.close()


def proposed(kb: KnowledgeBase) -> None:
    """天気の束の提案を、同じ中身で 2 つ（x1・x2）作る。指紋は同じになる。"""
    bundle(kb)
    assert propose(kb).ok
    assert propose(kb).ok


@contextmanager
def running(
    home: Home,
    clock: FakeClock,
    setup: Callable[[KnowledgeBase], None] = proposed,
    ticks: Callable[[], float] | None = None,
) -> Iterator[Admin]:
    """中身を作ってから、承認画面つきのサーバーを立てる。抜けるときに止める。"""
    prepared(home, clock, setup)
    handle = start_admin(home, clock, ticks)
    try:
        yield handle
    finally:
        handle.server.stop()
        handle.thread.join(WAIT)
    assert not handle.thread.is_alive()


@pytest.fixture
def admin(home: Home, clock: FakeClock) -> Iterator[Admin]:
    with running(home, clock) as handle:
        yield handle


def send(
    admin: Admin, path: str, body: object = None, *, method: str | None = None, **overrides: str
) -> Answer:
    """承認画面に要求を送る。ヘッダーはブラウザと同じ Host と（POST なら）Origin。空の値で外す。"""
    post = body is not None or method == "POST"
    base = {
        "Host": HOST,
        **({"Origin": ORIGIN, "Content-Type": "application/json"} if post else {}),
    }
    merged = {**base, **{k.replace("_", "-"): v for k, v in overrides.items()}}
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if post else None
    request = urllib.request.Request(  # noqa: S310
        admin.url + path,
        data=data,
        headers={k: v for k, v in merged.items() if v},
        method=method or ("POST" if post else "GET"),
    )
    try:
        with urllib.request.urlopen(request, timeout=WAIT) as response:  # noqa: S310
            answer = Answer(response.status, response.read().decode(), _lower(response.headers))
    except urllib.error.HTTPError as error:
        answer = Answer(error.code, error.read().decode(), _lower(error.headers))
    if answer.headers.get("content-type", "").startswith("text/html"):
        # どの画面にも題があり、断った画面には、題のすぐ下に理由がある
        why = r"<p[^>]*>[^<]+</p>" if answer.status >= 400 else ""
        assert re.search(r"<h1>[^<]+</h1>" + why, answer.text), answer.text
        assert ">None<" not in answer.text, answer.text
    return answer


def _lower(headers: Any) -> dict[str, str]:
    return {k.lower(): v for k, v in dict(headers).items()}


def enroll(admin: Admin, key: Authenticator) -> Answer:
    """最初の 1 本を登録する（署名は要らない）。"""
    options = send(admin, "/passkeys/options", {"action": "add"}).json()
    assert options["then"] == "/passkeys/register"
    return send(admin, "/passkeys/register", {"credential": key.create(options["create"])})


def digest(admin: Admin, number: int) -> str:
    """提案の中身のページに出した指紋（ボタンが持つ全部の桁）を読む。"""
    found = re.search(r'data-digest="([0-9a-f]{64})"', send(admin, f"/p/{number}").text)
    assert found is not None
    return found[1]


def signed(
    admin: Admin, key: Authenticator, number: int, action: str, seen: str | None = None, **how: Any
) -> dict[str, Any]:
    """提案の承認か却下の challenge を取り、署名を作る。"""
    body = {"action": action, "digest": seen if seen is not None else digest(admin, number)}
    options = send(admin, f"/p/{number}/options", body).json()
    assert options["then"] == f"/p/{number}/decide"
    assert options["get"]["userVerification"] == "required"
    return key.get(options["get"], **how)


def decide(admin: Admin, number: int, credential: dict[str, Any]) -> Answer:
    return send(admin, f"/p/{number}/decide", {"credential": credential})


def proposals(home: Home) -> list[Proposal]:
    store = RelateStore(home.store, read_only=True)
    try:
        return store.proposals()
    finally:
        store.close()


def states(home: Home) -> list[str]:
    return [p.state for p in proposals(home)]


def picks(page: str) -> dict[str, bool]:
    """提案の中身のページのチェックボックスを、名前 → 消すにチェックが入っているか、で読む。"""
    found = re.findall(r'<input type="checkbox" id="pick-(\w+)" value="(\w+)"([^>]*)>', page)
    assert all(name == value for name, value, _ in found)
    return {name: " checked" in more for name, _, more in found}


def keep(admin: Admin, number: int, item: str, how: str = "1", page: int | None = None) -> Answer:
    """提案のうち残すものを、署名なしで選び直す（how が 0 の「消すに戻す」は断られる）。"""
    where = f"/p/{number}/keep" + ("" if page is None else f"?page={page}")
    return send(admin, where, {"keep": how, "item": item})


def drop_signed(
    admin: Admin, key: Authenticator, number: int, item: str, page: int | None = None
) -> dict[str, Any]:
    """残すものを消すに戻す challenge を取り、署名を作る。"""
    where = "" if page is None else f"?page={page}"
    body = {"action": "drop", "item": item, "digest": digest(admin, number)}
    options = send(admin, f"/p/{number}/options{where}", body).json()
    assert options["then"] == f"/p/{number}/decide?page={page or 1}"
    return key.get(options["get"])


def drop(
    admin: Admin, key: Authenticator, number: int, item: str, page: int | None = None
) -> Answer:
    """残すものを、署名して消すに戻す。返るのは、選び直したあとの画面（頼んだページ）。"""
    credential = {"credential": drop_signed(admin, key, number, item, page)}
    return send(admin, f"/p/{number}/decide?page={page or 1}", credential)


def claim_ids(home: Home) -> list[int]:
    store = RelateStore(home.store, read_only=True)
    try:
        return [claim.id for claim in store.snapshot(with_calls=False).claims]
    finally:
        store.close()


def stored_keys(home: Home) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = json.loads(home.passkeys_file.read_text(encoding="utf-8"))
    return found


def test_a_correct_signature_executes_and_is_recorded(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    assert (
        home.passkeys_file.stat().st_mode & 0o777,
        home.passkeys_file.parent.stat().st_mode & 0o777,
    ) == (
        0o600,
        0o700,
    )

    answer = decide(admin, 1, signed(admin, key, 1, "approve"))

    assert answer.status == 200, answer.text
    assert "提案 x1 を実行した（主張 2 件・文書 2 本を消し、痕跡を残した）" in answer.text
    # 通った返事は、断りの言い換えを通さない
    assert '<p class="reply">提案 x1 を実行した' in answer.text
    done = proposals(home)[0]
    assert (done.state, done.decided_by) == ("executed", key.id[:12])
    assert [(c.client, c.tool, c.query, c.outcome) for c in calls(home) if c.client == "admin"] == [
        ("admin", "add_passkey", key.id[:12], "ok"),
        ("admin", "execute_proposal", "x1", "ok"),
    ]
    (stored,) = stored_keys(home)
    assert (stored["id"], stored["sign_count"], stored["last_used_at"]) == (
        key.id,
        1,
        "2026-11-25T12:00:00Z",
    )
    # 決めた提案は状態だけを出し、ボタンを出さない
    page = send(admin, "/p/1").text
    assert f"に実行した（{key.id[:12]}）" in page and "data-action" not in page


def test_a_correct_signature_rejects(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200

    answer = decide(admin, 2, signed(admin, key, 2, "reject"))

    assert answer.status == 200, answer.text
    assert "提案 x2 を却下した（何も消していない）" in answer.text
    assert states(home) == ["pending", "rejected"]
    assert ("admin", "reject_proposal", "x2", "ok") in [
        (c.client, c.tool, c.query, c.outcome) for c in calls(home)
    ]


def test_a_challenge_for_another_proposal_or_a_used_one_is_refused(
    admin: Admin, home: Home
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    # x1 と x2 は同じ中身なので指紋も同じ。x1 のために出した challenge の署名では x2 を決められない
    assert digest(admin, 1) == digest(admin, 2)
    for_x1 = signed(admin, key, 1, "approve")

    answer = decide(admin, 2, for_x1)

    assert answer.status == 403
    assert "別の操作か別の提案" in answer.text
    assert send(admin, "/passkeys/decide", {"credential": for_x1}).status == 403
    assert states(home) == ["pending", "pending"]
    # 出した先の x1 には使えて、通った署名は、もう一度は使えない
    assert decide(admin, 1, for_x1).status == 200
    assert "使えない署名" in decide(admin, 1, for_x1).text
    assert states(home) == ["executed", "pending"]


def test_other_requests_do_not_push_out_a_signature_in_progress(admin: Admin, home: Home) -> None:
    key = Authenticator()
    enrolling = send(admin, "/passkeys/options", {"action": "add"}).json()["create"]
    # 署名は要らないので、承認画面に届く相手なら誰でもいくつでも要求できる
    for _ in range(150):
        assert send(admin, "/passkeys/options", {"action": "add"}).status == 200
    done = send(admin, "/passkeys/register", {"credential": key.create(enrolling)})
    assert done.status == 200, done.text
    mine = signed(admin, key, 1, "reject")
    flood = {"action": "reject", "digest": "0" * 64}
    for _ in range(150):
        assert send(admin, "/p/1/options", flood).status == 200

    assert decide(admin, 1, mine).status == 200
    assert states(home) == ["rejected", "pending"]


@pytest.mark.parametrize(
    "credential", [None, "x", [], {"id": 1}, {"response": {"clientDataJSON": 1}}]
)
def test_a_malformed_signature_is_refused(admin: Admin, home: Home, credential: object) -> None:
    assert enroll(admin, Authenticator()).status == 200

    assert decide(admin, 1, credential).status == 400  # type: ignore[arg-type]
    assert send(admin, "/passkeys/decide", {"credential": credential}).status == 400
    assert send(admin, "/passkeys/register", {"credential": credential}).status == 400
    # 本体が JSON のオブジェクトでないときも、欄が無いものとして断る
    body = [credential]
    assert [
        send(admin, path, body).status
        for path in ("/p/1/decide", "/p/1/options", "/passkeys/options", "/passkeys/register")
    ] == [400, 400, 400, 400]
    assert states(home) == ["pending", "pending"]


def test_an_expired_challenge_is_refused(admin: Admin, home: Home, clock: FakeClock) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    late = signed(admin, key, 1, "approve")
    clock.now += timedelta(seconds=121)

    assert decide(admin, 1, late).status == 403
    assert states(home) == ["pending", "pending"]


def test_a_challenge_is_good_until_exactly_two_minutes(
    admin: Admin, home: Home, clock: FakeClock
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    on_time = signed(admin, key, 1, "reject")
    clock.now += timedelta(seconds=120)
    # ちょうど期限の時刻に別の challenge を出しても、まだ捨てない
    signed(admin, key, 2, "reject")

    assert decide(admin, 1, on_time).status == 200
    assert states(home) == ["rejected", "pending"]


@pytest.mark.parametrize(
    ("how", "expected"),
    [
        ({"origin": "https://evil.example"}, "署名を確かめられない"),
        ({"uv": False}, "署名を確かめられない"),
    ],
)
def test_a_signature_from_another_origin_or_without_user_verification_is_refused(
    admin: Admin, home: Home, how: dict[str, Any], expected: str
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200

    answer = decide(admin, 1, signed(admin, key, 1, "approve", **how))

    assert answer.status == 403
    assert expected in answer.text
    assert states(home) == ["pending", "pending"]


def test_a_signature_by_an_unregistered_key_is_refused(admin: Admin, home: Home) -> None:
    assert enroll(admin, Authenticator()).status == 200
    stranger = Authenticator()

    answer = decide(admin, 1, signed(admin, stranger, 1, "approve"))

    assert answer.status == 403
    assert "登録していないパスキー" in answer.text
    assert states(home) == ["pending", "pending"]


def test_a_signature_whose_count_went_back_is_refused(
    admin: Admin, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    assert decide(admin, 2, signed(admin, key, 2, "reject", count=5)).status == 200
    capsys.readouterr()

    answer = decide(admin, 1, signed(admin, key, 1, "approve", count=3))

    assert answer.status == 403
    # 画面には短い文だけを出し、ライブラリの例外の文は標準エラーの 1 行に残す
    assert "署名を確かめられない。画面を開き直して、もう一度やり直す" in answer.text
    assert "sign count" not in answer.text
    logged = [line for line in capsys.readouterr().err.splitlines() if "sign count" in line]
    assert len(logged) == 1 and logged[0].startswith("承認画面: 署名を確かめられない（")
    assert states(home) == ["pending", "rejected"]
    assert stored_keys(home)[0]["sign_count"] == 5


def test_a_digest_other_than_the_current_one_is_not_executed(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200

    answer = decide(admin, 1, signed(admin, key, 1, "approve", seen="0" * 64))

    assert answer.status == 409
    # 断りの理由は、画面を見る人向けの文に言い換える（エージェント向けの直し方の文は出さない）
    assert (
        "提案したあとで中身が変わったか、画面を開いたあとで消すものが変わった（残すものを選び直したか、"
        "原文が使われた）ので、実行しなかった。"
        "画面を開き直して確かめる（中身が変わっていれば、却下して提案を出し直してもらう）。"
        "何も消していない（理由: changed）"
    ) in answer.text
    assert "rejected:" not in answer.text and "提案を出し直す" not in answer.text
    assert states(home) == ["pending", "pending"]


def test_a_refusal_without_words_of_its_own_is_told_by_its_name(
    home: Home, clock: FakeClock
) -> None:
    def setup(kb: KnowledgeBase) -> None:
        bundle(kb)
        found = {c.id: c for c in kb.store.snapshot(with_calls=False).claims}
        # 提案の検査を通さずに、束の主張（c2）が引いていないまとめ（d1）を入れた提案を置く
        seen = disposal._fingerprint((2,), found, (1,), kb.docs)
        at, until = "2026-11-25T12:00:00Z", "2026-12-02T12:00:00Z"
        loose = NewProposal(at, until, "test", "bundle", WHY, (2,), (1,), seen)
        assert kb.store.add_proposal(loose, None) == 1

    with running(home, clock, setup) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200

        answer = decide(handle, 1, signed(handle, key, 1, "approve"))

    assert answer.status == 409
    assert "実行できなかった。何も消していない（理由: not_in_bundle）" in answer.text
    assert states(home) == ["pending"] and claim_ids(home) == [1, 2, 3]


@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({"Host": "relkb.example.ts.net"}, 421),
        ({"Host": "127.0.0.1"}, 421),
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": ""}, 403),
    ],
)
def test_the_wrong_host_or_origin_is_refused_before_the_body(
    admin: Admin,
    home: Home,
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, str],
    status: int,
) -> None:
    capsys.readouterr()
    answer = send(admin, "/sweep", {}, **overrides)

    assert answer.status == status
    assert f"承認画面: {status} 127.0.0.1 /sweep" in capsys.readouterr().err
    assert ("admin", "propose_sweep") not in [(c.client, c.tool) for c in calls(home)]


def test_a_body_over_64_kilobytes_is_refused(
    admin: Admin, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    answer = send(admin, "/sweep", b"x" * (64 * 1024 + 1))

    assert answer.status == 413
    assert "承認画面: 413" in capsys.readouterr().err
    assert send(admin, "/sweep", b"x" * (64 * 1024)).status == 200


def test_without_passkeys_only_the_way_to_enroll_is_shown(admin: Admin) -> None:
    page = send(admin, "/")

    assert page.status == 200
    assert '<a href="/passkeys">' in page.text
    assert "x1" not in page.text and "掃除" not in page.text
    # 署名の challenge も出さない
    assert send(admin, "/p/1/options", {"action": "approve", "digest": "0" * 64}).status == 403


def test_the_list_shows_pending_proposals_and_the_sweep_button(admin: Admin, home: Home) -> None:
    assert enroll(admin, Authenticator()).status == 200

    page = send(admin, "/").text

    assert '<a href="/p/1">x1</a>' in page and '<a href="/p/2">x2</a>' in page
    assert f"理由: {WHY}" in page
    assert "主張 2 件・文書 2 本" in page
    assert 'data-url="/sweep"' in page
    # 人が決める材料（種類・作った日時・期限・出した相手・理由・大きさ）を、1 件ごとに出す
    first, second = ((home.docs / name).stat().st_size for name in ("d1.md", "d2.md"))
    assert (
        '<li><a href="/p/1">x1</a> 調べ物の束'
        "<br>作った 2026-11-25T12:00:00Z・期限 2026-12-02T12:00:00Z・出した相手 test"
        f"<br>理由: {WHY}<br>主張 2 件・文書 2 本・{first + second:,} バイト</li>"
    ) in page
    # ファイルの消えた文書は、大きさに数えない
    (home.docs / "d1.md").unlink()
    assert f"主張 2 件・文書 2 本・{second:,} バイト</li>" in send(admin, "/").text
    assert "・0 バイト</div></li>" in send(admin, "/p/1").text
    assert f"消すものの合計: 主張 2 件・文書 2 本・{second:,} バイト" in send(admin, "/p/1").text


def test_the_sweep_button_proposes_and_records(admin: Admin, home: Home) -> None:
    answer = send(admin, "/sweep", {})

    assert answer.status == 200
    assert "引かれていない原文は無い（提案は作らなかった）" in answer.text
    assert len(proposals(home)) == 2


def test_values_are_escaped_and_the_page_is_locked_down(home: Home, clock: FakeClock) -> None:
    def setup(kb: KnowledgeBase) -> None:
        assert kb.remember(CALLER, fact("<script>alert(1)</script> & 天気")).ok
        assert kb.retire(CALLER, "c1", "<b>誤登録</b>", was_wrong=True).ok
        assert kb.propose_disposal(CALLER, ["c1"], [], "<i>理由</i>").ok

    prepared(home, clock, setup)
    handle = start_admin(home, clock)
    try:
        assert enroll(handle, Authenticator()).status == 200
        page = send(handle, "/p/1")
        listed = send(handle, "/").text
    finally:
        handle.server.stop()
        handle.thread.join(WAIT)

    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; 天気" in page.text
    assert "&lt;b&gt;誤登録&lt;/b&gt;" in page.text
    assert "<script>alert" not in page.text and "<b>" not in page.text
    assert "&lt;i&gt;理由&lt;/i&gt;" in listed and "<i>" not in listed
    # JS は自前の 1 本だけ（インラインの JS は無い）
    assert re.findall(r"<script[^>]*>", page.text) == ['<script src="/admin.js" defer>']
    assert page.headers["content-security-policy"] == (
        "default-src 'self'; script-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    )
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in page.text


def old_pages(count: int) -> Callable[[KnowledgeBase], None]:
    """取ってから 7 日以上たった、引かれていない原文を count 本作る setup を返す。"""

    def setup(kb: KnowledgeBase) -> None:
        for n in range(count):
            kb.docs.create(
                kind="source",
                title=f"ページ {n}",
                origin=f"https://example.com/{n}",
                via="direct",
                at="2026-11-01T00:00:00Z",
                body="本文\n",
            )

    return setup


def test_a_sweep_with_many_originals_is_paged_through_all_of_them(
    home: Home, clock: FakeClock
) -> None:
    with running(home, clock, old_pages(203)) as handle:
        assert enroll(handle, Authenticator()).status == 200
        assert "提案 x1 を作った（原文 203 本）" in send(handle, "/sweep", {}).text
        first = send(handle, "/p/1").text
        second = send(handle, "/p/1?page=2").text
        beyond = send(handle, "/p/1?page=99").text
        odd = send(handle, "/p/1?page=x").text
        nine, ten = (send(handle, f"/p/1?page={n}").text for n in ("999999999", "1000000000"))

    assert first.count("<div>d") == 200 == first.count('type="checkbox"')
    assert "ページ 199<" in first and "ページ 200<" not in first
    assert '1〜200 本目（ページ 1 / 2） <a href="/p/1?page=2">次のページ</a>' in first
    # 残りの 3 本も、ページを送れば見られる
    assert second.count("<div>d") == 3
    assert all(f"ページ {n}<" in second for n in (200, 201, 202))
    assert '201〜203 本目（ページ 2 / 2） <a href="/p/1?page=1">前のページ</a>' in second
    # どのページにも、全体の合計と承認のボタンがある
    assert "消すものの合計: 主張 0 件・文書 203 本" in second and 'data-action="approve"' in second
    # 範囲の外は端に寄せ、数字でなければ 1 ページ目
    assert "201〜203 本目" in beyond and "1〜200 本目" in odd
    # 9 桁までは数として読み、10 桁からは読まない
    assert "201〜203 本目" in nine and "1〜200 本目" in ten
    assert ("admin", "propose_sweep") in [(c.client, c.tool) for c in calls(home)]


def test_a_sweep_is_not_proposed_again_while_one_is_pending(home: Home, clock: FakeClock) -> None:
    with running(home, clock, old_pages(2)) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200
        assert "提案 x1 を作った（原文 2 本）" in send(handle, "/sweep", {}).text

        again = send(handle, "/sweep", {})

        assert again.status == 200
        assert '掃除の提案 <a href="/p/1">x1</a> が承認待ちなので、新しく作らなかった' in again.text
        assert '<p><a href="/">承認待ちの提案</a></p>' in again.text
        assert len(proposals(home)) == 1
        # 却下すれば、また作れる
        assert decide(handle, 1, signed(handle, key, 1, "reject")).status == 200
        assert "提案 x2 を作った（原文 2 本）" in send(handle, "/sweep", {}).text
        # ちょうど期限の時刻までは承認待ちで、過ぎれば新しく作れる
        clock.now += timedelta(days=7)
        assert "x2</a> が承認待ちなので" in send(handle, "/sweep", {}).text
        clock.now += timedelta(seconds=1)
        assert "提案 x3 を作った（原文 2 本）" in send(handle, "/sweep", {}).text


def test_the_list_does_not_compute_fingerprints(
    admin: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert enroll(admin, Authenticator()).status == 200
    real, made = disposal._rows, []

    def counted(*args: Any) -> dict[str, list[list[object]]]:
        made.append(args[0])
        return real(*args)

    monkeypatch.setattr(disposal, "_rows", counted)

    listed = send(admin, "/").text

    assert '<a href="/p/1">x1</a>' in listed and "主張 2 件・文書 2 本・" in listed
    assert made == []
    # 中身の画面では計算する（消すものの指紋と全部の指紋を出しても、文書のファイルを読むのは 1 回）
    assert send(admin, "/p/1").status == 200
    assert len(made) == 1


def test_the_first_key_can_only_be_enrolled_within_ten_minutes_of_the_start(
    admin: Admin, home: Home, clock: FakeClock
) -> None:
    early = send(admin, "/passkeys/options", {"action": "add"}).json()
    clock.now += timedelta(minutes=10)
    in_time = send(admin, "/passkeys/options", {"action": "add"}).json()
    assert in_time["then"] == "/passkeys/register"
    clock.now += timedelta(seconds=1)

    late = send(admin, "/passkeys/options", {"action": "add"})

    assert late.status == 403
    assert "サーバーを起動し直してから 10 分以内に登録する" in late.text
    # 窓の中で出した challenge でも、窓を過ぎたら登録できない
    key = Authenticator()
    for options in (early, in_time):
        answer = send(admin, "/passkeys/register", {"credential": key.create(options["create"])})
        assert answer.status == 403
    assert not home.passkeys_file.exists()
    page = send(admin, "/passkeys").text
    assert "サーバーを起動し直してから 10 分以内に登録する" in page and "data-action" not in page


def test_moving_the_wall_clock_neither_reopens_nor_closes_the_window(
    home: Home, clock: FakeClock
) -> None:
    passed = 0.0
    with running(home, clock, ticks=lambda: passed) as handle:
        # 起動のあとで時計が合わされて先へ飛んでも、窓は閉じない
        clock.now += timedelta(days=1)
        assert send(handle, "/passkeys/options", {"action": "add"}).status == 200
        passed = 601.0
        # 窓を過ぎてから時計が戻っても、開き直さない
        clock.now -= timedelta(days=2)
        assert send(handle, "/passkeys/options", {"action": "add"}).status == 403


def test_moving_the_wall_clock_back_does_not_revive_a_challenge(
    home: Home, clock: FakeClock
) -> None:
    passed = 0.0
    with running(home, clock, ticks=lambda: passed) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200
        old = signed(handle, key, 1, "approve")
        passed = 121.0
        clock.now -= timedelta(hours=1)
        assert decide(handle, 1, old).status == 403
    assert states(home) == ["pending", "pending"]


def test_every_page_lists_the_enrolled_keys(admin: Admin) -> None:
    assert "登録済みのパスキー: 0 本" in send(admin, "/").text
    empty = send(admin, "/passkeys").text
    assert "登録済みのパスキー: 0 本" in empty and "10 分の間だけ" in empty
    assert '<button data-url="/passkeys/options" data-action="add">パスキーを登録する' in empty
    first, second = Authenticator(), Authenticator()
    assert enroll(admin, first).status == 200
    ask = send(admin, "/passkeys/options", {"action": "add"}).json()
    created = send(admin, "/passkeys/decide", {"credential": first.get(ask["get"])}).json()
    added = send(admin, "/passkeys/register", {"credential": second.create(created["create"])})

    refused = send(admin, "/p/1/options", {"action": "delete", "digest": "0" * 64})
    pages = [added, refused, *(send(admin, path) for path in ("/", "/p/1", "/p/9", "/passkeys"))]

    assert [page.status for page in pages] == [200, 400, 200, 200, 404, 200]
    for page in pages:
        assert "登録済みのパスキー: 2 本" in page.text
        for key in (first, second):
            assert f"<li><code>{key.id[:12]}</code> 登録 2026-11-25T12:00:00Z</li>" in page.text


def test_the_keys_in_memory_win_over_a_file_rewritten_while_running(
    admin: Admin, home: Home
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    # 動いているあいだにファイルを空にされても、署名なしの登録の窓は開かない
    home.passkeys_file.write_text("[]\n", encoding="utf-8")

    ask = send(admin, "/passkeys/options", {"action": "add"}).json()

    assert ask["then"] == "/passkeys/decide"
    assert "登録済みのパスキー: 1 本" in send(admin, "/").text
    # 登録済みの鍵は使え、使うとメモリの一覧でファイルを書き直す
    assert decide(admin, 2, signed(admin, key, 2, "reject")).status == 200
    assert [k["id"] for k in stored_keys(home)] == [key.id]


def test_enrolled_keys_are_read_once_at_the_start(home: Home, clock: FakeClock) -> None:
    key = Authenticator()
    with running(home, clock) as handle:
        assert enroll(handle, key).status == 200
        assert decide(handle, 2, signed(handle, key, 2, "reject")).status == 200
    # 権限が緩んでいたら、読むときに本人だけに戻す
    home.passkeys_file.chmod(0o644)
    # 起動し直しても、ファイルから読んだ鍵と使った回数が生きている（窓が開いていても署名なしでは足せない）
    handle = start_admin(home, clock)
    try:
        mode = home.passkeys_file.stat().st_mode & 0o777
        ask = send(handle, "/passkeys/options", {"action": "add"}).json()
        stale = decide(handle, 1, signed(handle, key, 1, "approve", count=1))
        fresh = decide(handle, 1, signed(handle, key, 1, "approve"))
    finally:
        handle.server.stop()
        handle.thread.join(WAIT)

    assert ask["then"] == "/passkeys/decide"
    assert (stale.status, fresh.status) == (403, 200)
    assert states(home) == ["executed", "rejected"]
    assert mode == 0o600


@pytest.mark.parametrize(
    "content",
    [
        "{}",
        '"x"',
        "[1]",
        '[{"id": "a"}]',
        '[{"id": "a", "public_key": "b", "sign_count": "0", "created_at": "c"}]',
        '[{"id": "a", "public_key": "b", "sign_count": 0, "created_at": "c", "more": 1}]',
        '[{"id": "a", "public_key": "b", "sign_count": 0, "created_at": "c", "last_used_at": 5}]',
        "not json",
    ],
)
def test_a_malformed_key_file_stops_everything(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    home.passkeys_file.parent.mkdir(parents=True, exist_ok=True)
    home.passkeys_file.write_text(content, encoding="utf-8")
    with running(home, clock) as handle:
        answers = [
            send(handle, "/"),
            send(handle, "/p/1"),
            send(handle, "/passkeys"),
            send(handle, "/passkeys/options", {"action": "add"}),
            send(handle, "/passkeys/register", {"credential": {}}),
            send(handle, "/p/1/options", {"action": "reject", "digest": "0" * 64}),
            send(handle, "/p/1/decide", {"credential": {}}),
            send(handle, "/sweep", {}),
        ]

    assert [answer.status for answer in answers] == [503] * 8
    for answer in answers:
        assert "パスキーのファイルが読めない。登録も承認も却下もできない" in answer.text
        assert "x1" not in answer.text and "data-action" not in answer.text
    assert home.passkeys_file.read_text(encoding="utf-8") == content
    assert states(home) == ["pending", "pending"]
    (line,) = [x for x in capsys.readouterr().err.splitlines() if "パスキーのファイル" in x]
    assert line.startswith("承認画面: パスキーのファイルが読めない（") and "None" not in line


def _cose(change: dict[int, Any]) -> str:
    """正しい公開鍵の一部を変えて、ファイルに書く形にする。None なら欄を落とす。"""
    fields = {**Authenticator().cose, **change}
    return _b64(encode_cbor({k: v for k, v in fields.items() if v is not None}))


@pytest.mark.parametrize(
    "changed",
    [
        {"id": "a"},
        {"id": "!!!"},
        {"id": ""},
        {"id": "鍵"},
        # 復号はできるが、認証器の返す id と比べる形（余りの字の無い base64url）でない
        {"id": "YWJj=="},
        {"public_key": ""},
        {"public_key": "a"},
        {"public_key": "YWJj"},
        {"public_key": _cose({-3: None})},
        {"public_key": _cose({1: 99})},
        # 形は正しいが、曲線の上に無い点
        {"public_key": _cose({-2: b"\x01" * 32, -3: b"\x01" * 32})},
        {"sign_count": -5},
        {"sign_count": 2**32},
    ],
)
def test_a_key_that_could_never_sign_is_found_at_the_start(
    home: Home, capsys: pytest.CaptureFixture[str], changed: dict[str, object]
) -> None:
    key = Authenticator()
    good = {
        "id": key.id,
        "public_key": _b64(encode_cbor(key.cose)),
        "sign_count": 0,
        "created_at": "2026-11-25T12:00:00Z",
    }
    home.passkeys_file.parent.mkdir(parents=True)
    # 使った回数は 4 バイトなので、その上限まで使った鍵も読める
    for count in (0, 2**32 - 1):
        home.passkeys_file.write_text(json.dumps([{**good, "sign_count": count}]), encoding="utf-8")
        assert [(k.id, k.sign_count) for k in Passkeys(home.passkeys_file).all()] == [
            (key.id, count)
        ]
    assert capsys.readouterr().err == ""

    # 署名のときに 500 にせず、起動のときに理由を 1 行出して止める
    for rows in ([{**good, **changed}], [good, good]):
        home.passkeys_file.write_text(json.dumps(rows), encoding="utf-8")
        found = Passkeys(home.passkeys_file)
        assert (found.broken, found.all()) == (True, [])
        (line,) = capsys.readouterr().err.splitlines()
        assert line.startswith("承認画面: パスキーのファイルが読めない（") and "None" not in line


def test_a_key_that_could_not_be_read_back_is_not_enrolled(
    admin: Admin, home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 登録してしまうと、次の起動でファイルの全部が読めない扱いになり、ほかの鍵まで使えなくなる
    broken = Authenticator()
    off_curve = {**broken.cose, -2: b"\x01" * 32, -3: b"\x01" * 32}
    monkeypatch.setattr(Authenticator, "cose", property(lambda self: off_curve))

    answer = enroll(admin, broken)

    assert answer.status == 403 and "登録を確かめられない" in answer.text
    assert not home.passkeys_file.exists()


@pytest.mark.parametrize("seen", ["0" * 63, "0" * 65, "g" * 64, "A" * 64, "", 1, None])
def test_a_digest_that_is_not_64_hex_digits_is_refused(admin: Admin, seen: object) -> None:
    assert enroll(admin, Authenticator()).status == 200

    for action in ("approve", "reject"):
        answer = send(admin, "/p/1/options", {"action": action, "digest": seen})
        assert answer.status == 400
        assert "64 字の 16 進" in answer.text


def test_the_approve_button_looks_destructive_and_says_what_is_signed(
    admin: Admin, home: Home
) -> None:
    assert enroll(admin, Authenticator()).status == 200

    page = send(admin, "/p/2").text

    # 承認の前に見る欄は、提案の値をそのまま出す。1 ページに収まるなら、ページ送りは出さない
    assert (
        "<dl><dt>種類</dt><dd>調べ物の束</dd><dt>作った</dt><dd>2026-11-25T12:00:00Z</dd>"
        "<dt>期限</dt><dd>2026-12-02T12:00:00Z</dd><dt>出した相手</dt><dd>test</dd>"
        f"<dt>理由</dt><dd>{WHY}</dd></dl>"
    ) in page
    seen = digest(admin, 2)
    sizes = [(home.docs / f"d{n}.md").stat().st_size for n in (1, 2)]
    total = f"消すものの合計: 主張 2 件・文書 2 本・{sum(sizes):,} バイト"
    assert f"</ul><p>{total}<br>指紋: <code>{seen[:16]}</code></p>" in page
    # 合計は、カードの一覧の前にも出す
    assert f'</dl><p class="total">{total}</p><p>消すものにチェックを付ける。' in page
    # 文書は、種類・題・取得元・大きさを出す。1 件ずつ、消すにチェックの入ったチェックボックスが付く
    assert f"<div>d1（まとめ）天気のまとめ<br>・{sizes[0]:,} バイト</div></li>" in page
    assert (
        '<li><label class="pick"><input type="checkbox" id="pick-d2" value="d2" '
        'aria-label="d2 を消す" data-url="/p/2/keep?page=1" checked>消す</label>'
        f"<div>d2（原文）ページ<br>{WEATHER}・{sizes[1]:,} バイト</div></li>"
    ) in page
    assert picks(page) == {"c2": True, "c3": True, "d1": True, "d2": True}
    # 1 ページに収まり、残すものが無ければ、まとめて選び直すボタンは「全部『残す』にする」だけ
    assert (
        '<p class="tools"><span><button data-url="/p/2/keep?page=1" data-keep="1" data-item="all">'
        "全部「残す」にする</button></span><span></span></p>"
    ) in page
    fields = f'data-url="/p/2/options" data-digest="{seen}"'
    assert (
        f'<p class="actions"><button class="danger" {fields} data-action="approve" '
        'data-wait="x2 を承認して消す署名を待っている">承認して、主張 2 件・文書 2 本を消す</button>'
        f'<button {fields} data-action="reject" data-wait="x2 を却下する署名を待っている">'
        "却下する（何も消さない）</button></p>"
    ) in page
    # 署名を待つあいだ、ボタンの data-wait を status に出す
    script = send(admin, "/admin.js").text
    assert "const { url, wait, ...body } = button.dataset;" in script
    assert 'status.textContent = wait || text("checking");' in script
    assert ' data-checking="確かめている…"' in page
    style = send(admin, "/admin.css").text
    assert ".danger { background: #b91c1c;" in style and "justify-content: space-between" in style


@pytest.mark.parametrize("number", ["99999999999999999999999", str(2**63)])
def test_a_number_too_large_for_the_store_is_not_found(admin: Admin, number: str) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    credential = signed(admin, key, 1, "reject")

    assert send(admin, f"/p/{number}").status == 404
    body = {"action": "reject", "digest": "0" * 64}
    assert send(admin, f"/p/{number}/options", body).status == 404
    assert send(admin, f"/p/{number}/decide", {"credential": credential}).status == 404
    # 保存先が持てるいちばん大きい番号は、ただの無い提案
    assert send(admin, f"/p/{2**63 - 1}").status == 404
    # 断った要求は challenge を使わない
    assert decide(admin, 1, credential).status == 200


def test_every_answer_carries_the_headers(admin: Admin) -> None:
    answers = [
        send(admin, "/"),
        send(admin, "/passkeys/options", {"action": "add"}),
        send(admin, "/admin.js"),
        send(admin, "/admin.css"),
        send(admin, "/nothing"),
        send(admin, "/", Host="evil.example"),
        send(admin, "/sweep", b"x" * (64 * 1024 + 1)),
    ]

    assert [answer.status for answer in answers] == [200, 200, 200, 200, 404, 421, 413]
    for answer in answers:
        assert (
            answer.headers["cache-control"],
            answer.headers["x-content-type-options"],
            answer.headers["content-security-policy"],
        ) == (
            "no-store",
            "nosniff",
            "default-src 'self'; script-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'",
        )


def test_a_changed_proposal_shows_no_approve_button(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    assert 'data-action="approve"' in keep(admin, 1, "d2").text
    with (home.docs / "d1.md").open("a", encoding="utf-8") as file:
        file.write("あとから書き足した\n")

    page = send(admin, "/p/1").text

    # 出し直した束には「残す」を引き継がないので、引き継ぐとは書かない
    why = '<p class="reply">中身が変わったので実行できない。却下して出し直す</p>'
    assert page.count(why) == 2 and f"</p>{why}<h2>主張 2 件</h2>" in page
    assert 'data-action="approve"' not in page and "を消す</button>" not in page
    assert page.count("<button") == 1 and 'data-action="reject"' in page
    # 選び直しもさせない
    assert page.count("<input") == page.count(" disabled>") == 4
    assert "/keep" not in page and 'data-action="drop"' not in page and "?page=" not in page
    # 却下はできる
    assert decide(admin, 1, signed(admin, key, 1, "reject")).status == 200
    assert states(home) == ["rejected", "pending"]


def test_a_replacement_of_a_claim_outside_the_bundle_is_shown(home: Home, clock: FakeClock) -> None:
    def setup(kb: KnowledgeBase) -> None:
        assert kb.remember(CALLER, fact("東京の最高気温は 15 度")).ok
        newer = fact(
            "東京の最高気温は 16 度",
            replaces="c1",
            replace_reason="測り直した",
            valid_from="2026-11-25",
        )
        assert kb.remember(CALLER, newer).ok
        assert kb.retire(CALLER, "c2", "誤登録", was_wrong=True).ok
        assert kb.propose_disposal(CALLER, ["c2"], [], WHY).ok

    with running(home, clock, setup) as handle:
        assert enroll(handle, Authenticator()).status == 200
        page = send(handle, "/p/1").text

    assert "<p>c2 は c1 を置き換えた。消すと c1 は閉じたまま残り、置き換え先は無くなる</p>" in page


def test_enrolling_without_a_signature_is_only_for_the_first_key(admin: Admin, home: Home) -> None:
    first, second = Authenticator(), Authenticator()
    early = send(admin, "/passkeys/options", {"action": "add"}).json()
    late = send(admin, "/passkeys/options", {"action": "add"}).json()
    # 認証器の種類を決めない（端末・セキュリティキー・パスワード管理ソフトのどれでもよい）
    assert "authenticatorAttachment" not in early["create"]["authenticatorSelection"]
    assert early["create"]["authenticatorSelection"]["userVerification"] == "required"
    assert early["create"]["authenticatorSelection"]["residentKey"] == "preferred"
    # 持ち主は固定の 1 人（同じ認証器で登録し直しても、アカウントを増やさない）
    assert early["create"]["user"]["id"] == bytes_to_base64url(b"relkb-admin")
    assert (
        send(admin, "/passkeys/register", {"credential": first.create(early["create"])}).status
        == 200
    )

    # 1 本目のあとは、署名なしの登録の challenge では足せない
    answer = send(admin, "/passkeys/register", {"credential": second.create(late["create"])})
    assert answer.status == 409
    assert send(admin, "/passkeys/options", {"action": "add"}).json()["then"] == "/passkeys/decide"
    assert [k["id"] for k in stored_keys(home)] == [first.id]


def test_a_registration_without_user_verification_reused_or_repeated_is_refused(
    admin: Admin, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    key = Authenticator()
    options = send(admin, "/passkeys/options", {"action": "add"}).json()["create"]
    capsys.readouterr()
    answer = send(admin, "/passkeys/register", {"credential": key.create(options, uv=False)})
    assert answer.status == 403
    assert "登録を確かめられない" in answer.text
    # 通らなかった理由（ライブラリの例外の文）は、標準エラーの 1 行に残す
    logged = capsys.readouterr()
    (line,) = logged.err.splitlines()
    assert line.startswith("承認画面: 登録を確かめられない（User verification is required")
    assert "承認画面" not in logged.out
    # 確かめの通らなかった challenge は、期限まではやり直せる。通ったら、もう使えない
    made = {"credential": key.create(options)}
    assert send(admin, "/passkeys/register", made).status == 200
    assert "使えない登録" in send(admin, "/passkeys/register", made).text
    # 同じ鍵は重ねて登録しない（署名してから足す道でも）
    ask = send(admin, "/passkeys/options", {"action": "add"}).json()
    created = send(admin, "/passkeys/decide", {"credential": key.get(ask["get"])}).json()
    again = send(admin, "/passkeys/register", {"credential": key.create(created["create"])})
    assert again.status == 409
    assert [k["id"] for k in stored_keys(home)] == [key.id]
    assert send(admin, "/passkeys/options", {"action": "remove", "key": "nothing"}).status == 404
    assert send(admin, "/passkeys/options", {"action": "drop"}).status == 400


def test_decided_or_expired_proposals_show_only_their_state(admin: Admin, clock: FakeClock) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    assert decide(admin, 2, signed(admin, key, 2, "reject")).status == 200
    assert f"に却下した（{key.id[:12]}）" in send(admin, "/p/2").text
    assert send(admin, "/p/9").status == 404
    bad = send(admin, "/p/1/options", {"action": "delete", "digest": "0" * 64})
    assert bad.status == 400

    # ちょうど期限の時刻までは、承認待ちに出す
    clock.now += timedelta(days=7)
    assert 'href="/p/1"' in send(admin, "/").text and "data-action" in send(admin, "/p/1").text
    clock.now += timedelta(seconds=1)

    page = send(admin, "/p/1").text
    assert "期限（2026-12-02T12:00:00Z）を過ぎたので実行できない" in page
    assert "data-action" not in page
    # 承認待ちが 1 つも無くなっても、一覧は開ける
    listed = send(admin, "/")
    assert listed.status == 200
    assert '<ul class="cards"><li>承認待ちの提案は無い</li></ul>' in listed.text


def test_the_script_and_the_style_are_served_from_the_package(admin: Admin) -> None:
    script = send(admin, "/admin.js")
    style = send(admin, "/admin.css")

    assert script.headers["content-type"].startswith("text/javascript")
    assert "navigator.credentials.get" in script.text
    assert style.headers["content-type"].startswith("text/css")
    assert "overflow-wrap: anywhere" in style.text


def test_a_second_key_is_added_and_removed_with_a_signature(admin: Admin, home: Home) -> None:
    first, second = Authenticator(), Authenticator()
    assert enroll(admin, first).status == 200
    # 最後の 1 本は外せない
    assert send(admin, "/passkeys/options", {"action": "remove", "key": first.id}).status == 409
    alone = send(admin, "/passkeys").text
    assert (
        f"<li><code>{first.id[:12]}</code><br>登録 2026-11-25T12:00:00Z・"
        "最後に使った まだ使っていない</li>"
    ) in alone
    assert 'data-action="remove"' not in alone

    ask = send(admin, "/passkeys/options", {"action": "add"}).json()
    created = send(admin, "/passkeys/decide", {"credential": first.get(ask["get"])}).json()
    assert created["then"] == "/passkeys/register"
    # 登録済みの鍵で重ねて作らせない
    assert [c["id"] for c in created["create"]["excludeCredentials"]] == [first.id]
    added = send(admin, "/passkeys/register", {"credential": second.create(created["create"])})
    assert added.status == 200, added.text
    # どの鍵を足した・外したかは、一覧と同じ先頭 12 字で出す
    assert f'<p class="reply">パスキー {second.id[:12]} を登録した</p>' in added.text
    page = send(admin, "/passkeys").text
    assert first.id[:12] in page and second.id[:12] in page
    assert "最後に使った 2026-11-25T12:00:00Z" in page and "最後に使った まだ使っていない" in page
    # 2 本あれば、どちらにも外すボタンを出す
    for key in (first, second):
        remove = f'<button data-url="/passkeys/options" data-action="remove" data-key="{key.id}">'
        assert f"<li><code>{key.id[:12]}</code><br>登録 2026-11-25T12:00:00Z" in page
        assert page.count(remove) == 1
    # 署名の options には、登録済みの鍵だけを並べる
    ask = send(admin, "/passkeys/options", {"action": "add"}).json()
    assert [c["id"] for c in ask["get"]["allowCredentials"]] == [first.id, second.id]

    # 足した鍵でも承認できる
    assert decide(admin, 2, signed(admin, second, 2, "reject")).status == 200
    ask = send(admin, "/passkeys/options", {"action": "remove", "key": first.id}).json()
    # 外す署名に、提案の challenge は使えない
    assert decide(admin, 1, second.get(ask["get"])).status == 403
    ask = send(admin, "/passkeys/options", {"action": "remove", "key": first.id}).json()
    removed = send(admin, "/passkeys/decide", {"credential": second.get(ask["get"])})
    assert removed.status == 200, removed.text
    assert f'<p class="reply">パスキー {first.id[:12]} を外した</p>' in removed.text
    assert [k["id"] for k in stored_keys(home)] == [second.id]
    assert [(c.tool, c.query) for c in calls(home) if c.tool.endswith("_passkey")] == [
        ("add_passkey", first.id[:12]),
        ("add_passkey", second.id[:12]),
        ("remove_passkey", first.id[:12]),
    ]


def test_a_removal_signed_before_another_removal_is_refused(admin: Admin, home: Home) -> None:
    first, second = Authenticator(), Authenticator()
    assert enroll(admin, first).status == 200
    ask = send(admin, "/passkeys/options", {"action": "add"}).json()
    created = send(admin, "/passkeys/decide", {"credential": first.get(ask["get"])}).json()
    assert (
        send(admin, "/passkeys/register", {"credential": second.create(created["create"])}).status
        == 200
    )
    # 2 本あるうちに、first を外す署名を 2 つと、second を外す署名を 1 つ取っておく
    asks = [
        send(admin, "/passkeys/options", {"action": "remove", "key": key.id}).json()["get"]
        for key in (first, first, second)
    ]
    signatures = [second.get(options) for options in asks]

    answers = [send(admin, "/passkeys/decide", {"credential": one}) for one in signatures]

    # 1 つ目で first を外したあとは、もう無い鍵も、最後の 1 本も外さない（記録にも残さない）
    assert [answer.status for answer in answers] == [200, 409, 409]
    assert [k["id"] for k in stored_keys(home)] == [second.id]
    assert [c.query for c in calls(home) if c.tool == "remove_passkey"] == [first.id[:12]]


def test_no_other_port_offers_approval_or_execution(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    # 今の口のツールに、承認・実行・却下・掃除・一覧は無い
    for tool in (
        "execute_proposal",
        "reject_proposal",
        "propose_sweep",
        "keep_in_proposal",
        "keep",
    ):
        assert private_call(admin.private, tool, {})[0] is True
    # 公開口のツールは、読むだけの 3 つ
    assert {"search", "history", "read_doc"} == PUBLIC_TOOLS
    # 承認画面には MCP が無く、合言葉を付けても入れない
    mcp = send(admin, "/mcp", {}, Authorization=f"Bearer {home.token()}")
    assert mcp.status == 404
    admin.server.stop()
    admin.thread.join(WAIT)
    # relkb call にも無い
    for tool in (
        "execute_proposal",
        "reject_proposal",
        "propose_sweep",
        "sweep",
        "execute",
        "keep_in_proposal",
        "keep",
    ):
        assert main(["call", tool, "{}"]) == 1


def test_the_tool_list_has_no_approval_tools(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["tools"]) == 0
    names = re.findall(r"^## (\S+)$", capsys.readouterr().out, re.MULTILINE)
    assert "propose_disposal" in names
    for word in ("execute", "reject", "sweep", "approve", "passkey", "proposals", "keep", "select"):
        assert [name for name in names if word in name] == []


def test_without_the_setting_the_third_port_is_not_opened(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert admin_port() is None
    server = Server(home, 0)
    assert server.admin_address is None
    monkeypatch.setenv("RELKB_ADMIN_PORT", "8452")
    monkeypatch.setenv("RELKB_ADMIN_ORIGIN", ORIGIN)
    assert admin_port() == AdminPort(8452, ORIGIN)


@pytest.mark.parametrize(
    ("port", "origin", "message"),
    [
        ("8452", "", "両方設定する"),
        ("", ORIGIN, "両方設定する"),
        ("abc", ORIGIN, "0〜65535 の整数"),
        ("8765", ORIGIN, "別のポート"),
        ("8766", ORIGIN, "別のポート"),
        ("8452", "https://*.example.ts.net", "https://<名前>"),
        ("8452", "https://relkb.example.ts.net/", "https://<名前>"),
        ("8452", "https://relkb.example.ts.net/admin", "https://<名前>"),
        ("8452", "https://relkb.example.ts.net:99999", "https://<名前>"),
        ("8452", "https://user@relkb.example.ts.net", "https://<名前>"),
        ("8452", "http://relkb.example.ts.net:8452", "https://<名前>"),
        ("8452", "http://127.0.0.1:8452", "IP アドレスは使えない"),
        ("8452", "https://100.64.0.1", "IP アドレスは使えない"),
        ("8452", "relkb.example.ts.net", "https://<名前>"),
        ("8452", "https://:8452", "https://<名前>"),
    ],
)
def test_a_wrong_setting_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, port: str, origin: str, message: str
) -> None:
    monkeypatch.setenv("RELKB_PUBLIC_PORT", "8766")
    monkeypatch.setenv("RELKB_PUBLIC_HOSTS", "relkb-pub.example.ts.net")
    monkeypatch.setenv("RELKB_ADMIN_PORT", port)
    monkeypatch.setenv("RELKB_ADMIN_ORIGIN", origin)

    with pytest.raises(ValueError, match=re.escape(message)):
        admin_port()


def test_the_reply_names_the_screen_only_when_both_settings_are_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # どちらの環境変数も無い（空ではなく、設定していない）ところから、片方ずつ足す
    assert admin_origin() is None
    monkeypatch.setenv("RELKB_ADMIN_ORIGIN", f" {ORIGIN} ")
    assert admin_origin() is None
    monkeypatch.setenv("RELKB_ADMIN_PORT", "8452")
    assert admin_origin() == ORIGIN
    monkeypatch.delenv("RELKB_ADMIN_ORIGIN")
    assert admin_origin() is None


def test_the_third_port_is_told_apart_from_the_public_port(home: Home, clock: FakeClock) -> None:
    public = PublicPort(0, frozenset({"relkb-pub.example.ts.net"}), ())
    server = Server(home, 0, clock, public=public, admin=AdminPort(0, ORIGIN))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        wait_until(lambda: server.started or not thread.is_alive())
        assert server.address and server.public_address and server.admin_address
        ports = [server.address[1], server.public_address[1], server.admin_address[1]]
        handle = Admin(f"http://127.0.0.1:{ports[2]}", server, thread, Running("", "", ports[0]))
        page = send(handle, "/passkeys")
    finally:
        server.stop()
        thread.join(WAIT)

    assert len(set(ports)) == 3
    assert page.status == 200 and "登録済みのパスキー: 0 本" in page.text


@pytest.fixture
def ipv6() -> None:
    """IPv6 のループバック（::1）の無い機械では、::1 の待ち受けのテストを飛ばす。"""
    try:
        socket.create_server(("::1", 0), family=socket.AF_INET6).close()
    except OSError:
        pytest.skip("この機械に ::1 が無い")


def refused_start(home: Home, port: int) -> str:
    """承認画面のポートを決めてサーバーを起動し、断った文を返す。"""
    server = Server(home, 0, admin=AdminPort(port, f"http://localhost:{port}"))
    # 断らずに受け付けを始めても、すぐに止まるようにしておく
    server.stop()
    with pytest.raises(ServeError) as refused:
        server.run()
    return str(refused.value)


@pytest.mark.usefixtures("ipv6")
def test_the_screen_holds_the_same_port_on_both_loopback_addresses(admin: Admin) -> None:
    # ブラウザは http://localhost を ::1 から先に試す。空けておくと、別のプロセスが画面を横取りできる
    port = int(admin.url.rpartition(":")[2])
    screen = replace(admin, url=f"http://[::1]:{port}")

    page = send(screen, "/passkeys")

    assert page.status == 200 and "登録済みのパスキー: 0 本" in page.text
    for host in ("::1", "::"):
        with socket.socket(socket.AF_INET6) as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            if host == "::" and sys.platform == "darwin":
                # macOS では :: でも待ち受けられるが、[::1] への接続は画面に届く
                other.bind((host, port))
                other.listen()
                page = send(screen, "/passkeys")
                assert page.status == 200 and "登録済みのパスキー: 0 本" in page.text
                continue
            with pytest.raises(OSError) as taken:
                other.bind((host, port))
            assert taken.value.errno == errno.EADDRINUSE
    # 今の口は 127.0.0.1 だけのまま
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("::1", admin.private.port), WAIT)


@pytest.mark.usefixtures("ipv6")
@pytest.mark.parametrize(
    "host",
    [
        "::1",
        pytest.param(
            "::",
            marks=pytest.mark.skipif(
                sys.platform == "darwin", reason="macOS では :: が使用中でも [::1] を取れる"
            ),
        ),
        "127.0.0.1",
    ],
)
def test_a_process_already_on_either_loopback_address_stops_the_start(
    home: Home, host: str
) -> None:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.create_server((host, 0), family=family, reuse_port=True) as other:
        port = other.getsockname()[1]

        text = refused_start(home, port)

    where = "127.0.0.1" if host == "127.0.0.1" else "[::1]"
    assert text.startswith(f"{where}:{port} で待ち受けられない（Address already in use）")
    assert "RELKB_ADMIN_PORT" in text


@pytest.mark.usefixtures("ipv6")
@pytest.mark.skipif(sys.platform != "darwin", reason="ほかの OS では起動を断る")
def test_on_macos_the_screen_wins_over_a_process_already_on_every_address(
    home: Home, clock: FakeClock
) -> None:
    with socket.create_server(("::", 0), family=socket.AF_INET6, reuse_port=True) as other:
        port = other.getsockname()[1]
        handle = start_admin(home, clock, port=port)
        try:
            page = send(replace(handle, url=f"http://[::1]:{port}"), "/passkeys")
        finally:
            handle.server.stop()
            handle.thread.join(WAIT)

    assert page.status == 200 and "登録済みのパスキー: 0 本" in page.text


@pytest.mark.parametrize("code", [errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL])
def test_a_machine_without_ipv6_serves_the_screen_on_ipv4(
    home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    class NoIPv6(socket.socket):
        def __init__(self, family: int = -1, *args: Any, **more: Any) -> None:
            if family == socket.AF_INET6 and code == errno.EAFNOSUPPORT:
                raise OSError(code, "Address family not supported by protocol")
            super().__init__(family, *args, **more)

        def bind(self, address: Any) -> None:
            if self.family == socket.AF_INET6:
                # Linux は、::1 が無いことより先に、1024 より小さいポートの権限を確かめて断る
                if 0 < address[1] < 1024:
                    raise PermissionError(errno.EACCES, "Permission denied")
                raise OSError(code, "Cannot assign requested address")
            super().bind(address)

    monkeypatch.setattr("relkb.adapters.inbound.server.socket.socket", NoIPv6)
    with running(home, clock) as handle:
        assert send(handle, "/passkeys").status == 200


def test_the_port_is_compared_with_where_the_private_port_was_moved_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELKB_PORT", "9000")
    monkeypatch.setenv("RELKB_ADMIN_ORIGIN", ORIGIN)
    monkeypatch.setenv("RELKB_ADMIN_PORT", "9000")
    with pytest.raises(ValueError, match="別のポート"):
        admin_port()
    # 今の口が既定のポートを空けていれば、そこは使える
    monkeypatch.setenv("RELKB_ADMIN_PORT", "8765")
    assert admin_port() == AdminPort(8765, ORIGIN)


def test_serve_opens_the_third_port_with_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    passed: list[object] = []

    class FakeServer:
        def __init__(self, home: Any, port: int, **options: Any) -> None:
            passed.append(options.get("admin"))

        def run(self) -> None:
            pass

    monkeypatch.setattr("relkb.adapters.inbound.server.Server", FakeServer)
    monkeypatch.setenv("RELKB_PORT", "0")
    monkeypatch.setenv("RELKB_ADMIN_PORT", "8452")
    monkeypatch.setenv("RELKB_ADMIN_ORIGIN", ORIGIN)

    assert main(["serve"]) == 0
    assert passed == [AdminPort(8452, ORIGIN)]


def test_the_start_announces_each_port_under_its_own_name(home: Home) -> None:
    public = PublicPort(0, frozenset({"relkb-pub.example.ts.net"}), ())
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.create_server(("127.0.0.1", 0))) for _ in range(3)]
        first, second, third = (listener.getsockname()[1] for listener in listeners)
        screen = f"（ブラウザでは {ORIGIN} を開く）"

        all_three = Server(home, 0, public=public, admin=AdminPort(0, ORIGIN))._announcements(
            listeners
        )
        without_public = Server(home, 0, admin=AdminPort(0, ORIGIN))._announcements(listeners[:2])

    assert all_three == [
        f"{home.root} のナレッジベースを http://127.0.0.1:{first}/mcp で受け付ける",
        f"{home.root} の公開口（読むだけ）を http://127.0.0.1:{second}/mcp で受け付ける",
        f"{home.root} の承認画面を http://127.0.0.1:{third}/ で受け付ける{screen}",
    ]
    assert without_public == [
        f"{home.root} のナレッジベースを http://127.0.0.1:{first}/mcp で受け付ける",
        f"{home.root} の承認画面を http://127.0.0.1:{second}/ で受け付ける{screen}",
    ]


def test_a_wrong_setting_is_one_line_and_exit_code_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELKB_ADMIN_PORT", "8452")

    assert main(["serve"]) == 1
    assert capsys.readouterr().err.strip().splitlines() == [
        "承認画面を開くときは、RELKB_ADMIN_PORT と RELKB_ADMIN_ORIGIN を両方設定する"
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://Relkb.Example.ts.net:8452", "https://relkb.example.ts.net:8452"),
        ("https://RELKB.EXAMPLE.TS.NET", "https://relkb.example.ts.net"),
        ("https://relkb.example.ts.net:443", "https://relkb.example.ts.net"),
        ("https://relkb.example.ts.net", "https://relkb.example.ts.net"),
        ("http://localhost:8452", "http://localhost:8452"),
        ("http://localhost:80", "http://localhost"),
    ],
)
def test_parse_origin_matches_what_the_browser_sends(value: str, expected: str) -> None:
    parsed = parse_origin(value)
    assert parsed == expected
    admin = AdminPort(0, parsed)
    assert admin.host == expected.partition("://")[2]
    assert admin.rp_id == expected.partition("://")[2].partition(":")[0]


def test_unchecked_items_are_kept_and_only_the_rest_is_deleted(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    whole = digest(admin, 1)

    # c3 のチェックを外す（残す）。署名は要らない
    answer = keep(admin, 1, "c3")

    assert answer.status == 200
    # 返るのは選び直したあとの画面。c3 が出所にしている d1 も残すことになり、理由を出して選ばせない
    assert picks(answer.text) == {"c2": True, "c3": False, "d1": False, "d2": True}
    narrowed = digest(admin, 1)
    # 残すもののチェックボックスは、消すに戻す署名の challenge を取る先と、画面の指紋を持つ
    assert (
        '<li class="kept"><label class="pick"><input type="checkbox" id="pick-c3" value="c3" '
        f'aria-label="c3 を消す" data-url="/p/1/options?page=1" data-digest="{narrowed}">消す</label>'
        "<div>c3 東京の最高気温は 15 度<br>閉じた理由: 誤登録"
        '<p class="state">残す</p></div></li>'
    ) in answer.text
    assert (
        f'aria-label="d1 を消す" data-url="/p/1/options?page=1" data-digest="{narrowed}" disabled>'
    ) in answer.text
    # 残すものがあれば、消すに戻すボタンを「残す」にするボタンと離して出す（署名が要ると書く）
    assert (
        '</button></span><span><button class="widen" data-url="/p/1/options?page=1" '
        f'data-digest="{narrowed}" data-action="drop" data-item="all" '
        'data-wait="x1 の全部を「消す」に戻す署名を待っている">全部「消す」にする（署名が要る）'
        "</button></span></p>"
    ) in answer.text
    assert '<p class="state">これも残す: d1 は c3 から引かれている</p></div></li>' in answer.text
    assert "提案のあとで使われた" not in answer.text
    size = (home.docs / "d2.md").stat().st_size
    assert (
        f"<p>消すものの合計: 主張 1 件・文書 1 本・{size:,} バイト"
        "<br>残すもの: 主張 1 件・文書 1 本<br>指紋: <code>"
    ) in answer.text
    assert (
        ">承認して、主張 1 件・文書 1 本を消す（残す 主張 1 件・文書 1 本）</button>" in answer.text
    )
    # 選んだ状態はサーバーが持つので、開き直しても同じで、署名する指紋は消すものだけのもの
    again = send(admin, "/p/1").text
    assert picks(again) == picks(answer.text)
    assert digest(admin, 1) == narrowed != whole and digest(admin, 2) == whole
    assert states(home) == ["pending", "pending"] and claim_ids(home) == [1, 2, 3]

    done = decide(admin, 1, signed(admin, key, 1, "approve"))

    assert done.status == 200, done.text
    assert "提案 x1 を実行した（主張 1 件・文書 1 本を消し、痕跡を残した）" in done.text
    assert "残した: 主張 1 件・文書 1 本" in done.text
    assert claim_ids(home) == [1, 3]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md"]
    first = proposals(home)[0]
    # 提案に残るのは、人が残すにしたものだけ（c3 が引く d1 は入らない）
    assert (first.state, first.kept_claims, first.kept_docs) == ("executed", (3,), ())
    # 残したものは、選び直しのたびではなく、承認のときに記録に残す
    assert [(c.tool, c.query) for c in calls(home) if c.client == "admin"] == [
        ("add_passkey", key.id[:12]),
        ("execute_proposal", "x1 残した: 主張 1 件・文書 1 本（c3、d1）"),
    ]


def test_a_choice_made_after_the_challenge_deletes_nothing(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    # 全部消すの画面で承認を押し、署名を作ったあとで、d2 を残すにした
    credential = signed(admin, key, 1, "approve")
    assert keep(admin, 1, "d2").status == 200

    answer = decide(admin, 1, credential)

    assert answer.status == 409
    assert "画面を開いたあとで消すものが変わった（残すものを選び直したか、" in answer.text
    assert "何も消していない（理由: changed）" in answer.text
    assert states(home) == ["pending", "pending"] and claim_ids(home) == [1, 2, 3]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md", "d2.md"]
    # 選び直したあとの画面で署名し直せば、選んだものだけが消える
    assert decide(admin, 1, signed(admin, key, 1, "approve")).status == 200
    assert claim_ids(home) == [1]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d2.md"]


def test_with_nothing_to_delete_there_is_no_approve_button(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200

    why = '<p class="reply">消すものが選ばれていない。承認するには、1 つ以上を「消す」にする</p>'
    # 残す主張が頼っているだけの文書が残っていても、書くことは同じ
    assert keep(admin, 1, "c2").status == 200 and why in keep(admin, 1, "c3").text

    page = keep(admin, 1, "all").text

    assert picks(page) == {"c2": False, "c3": False, "d1": False, "d2": False}
    assert why in page
    assert 'data-action="approve"' not in page and 'data-action="reject"' in page
    assert (
        "消すものの合計: 主張 0 件・文書 0 本・0 バイト<br>残すもの: 主張 2 件・文書 2 本" in page
    )
    # ボタンを通さずに承認の署名を送っても、消さない
    answer = decide(admin, 1, signed(admin, key, 1, "approve"))
    assert answer.status == 409
    assert "消すものが 1 つも選ばれていないので、実行しなかった" in answer.text
    assert states(home) == ["pending", "pending"] and claim_ids(home) == [1, 2, 3]
    # 全部を消すに戻す（署名が要る）と、選べなかった版と同じ画面と結果になる
    back = drop(admin, key, 1, "all").text
    assert picks(back) == {"c2": True, "c3": True, "d1": True, "d2": True}
    assert ">承認して、主張 2 件・文書 2 本を消す</button>" in back and "残すもの" not in back
    assert digest(admin, 1) == digest(admin, 2)
    done = decide(admin, 1, signed(admin, key, 1, "approve"))
    assert "提案 x1 を実行した（主張 2 件・文書 2 本を消し、痕跡を残した）</p>" in done.text
    assert claim_ids(home) == [1] and sorted(home.docs.iterdir()) == []
    assert ("execute_proposal", "x1", "ok") in [(c.tool, c.query, c.outcome) for c in calls(home)]


def test_a_choice_in_a_sweep_survives_paging(home: Home, clock: FakeClock) -> None:
    with running(home, clock, old_pages(203)) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200
        assert "提案 x1 を作った（原文 203 本）" in send(handle, "/sweep", {}).text

        # 2 ページ目の d201 を残す。返るのは同じ 2 ページ目
        second = keep(handle, 1, "d201", page=2).text

        assert "201〜203 本目（ページ 2 / 2）" in second
        assert picks(second) == {"d201": False, "d202": True, "d203": True}
        # ページを送っても、選んだ状態と合計は変わらない
        first = send(handle, "/p/1").text
        assert len(picks(first)) == 200 and all(picks(first).values())
        for page in (first, send(handle, "/p/1?page=2").text):
            assert "消すものの合計: 主張 0 件・文書 202 本" in page
            assert "残すもの: 主張 0 件・文書 1 本" in page
        assert picks(send(handle, "/p/1?page=2").text) == picks(second)
        # 2 ページ以上なら、今のページだけをまとめて選び直すボタンも出す
        assert re.findall(
            r'<button [^>]*data-url="([^"?]+)[^>]*data-item="(\w+)"[^>]*>([^<]+)<', first
        ) == [
            ("/p/1/keep", "all", "全部「残す」にする"),
            ("/p/1/keep", "shown", "このページを全部「残す」にする"),
            ("/p/1/options", "all", "全部「消す」にする（署名が要る）"),
            ("/p/1/options", "shown", "このページを全部「消す」にする（署名が要る）"),
        ]
        # 件数は桁を区切ってボタンに入れ、0 のほうは書かない
        assert ">承認して、文書 202 本を消す（残す 文書 1 本）</button>" in first
        # このページを全部残す → 1 ページ目の 200 本だけが残すになる
        kept = keep(handle, 1, "shown", page=1).text
        assert not any(picks(kept).values()) and len(picks(kept)) == 200
        assert "消すものの合計: 主張 0 件・文書 2 本" in kept
        assert proposals(home)[0].kept_docs == (*range(1, 201), 201)
        # 2 ページ目を戻す署名を 1 ページ目に送っても、署名した一覧と違うので、何も戻さない
        credential = {"credential": drop_signed(handle, key, 1, "shown", page=2)}
        moved = send(handle, "/p/1/decide?page=1", credential)
        assert moved.status == 409 and "「消す」に戻さなかった" in moved.text
        assert proposals(home)[0].kept_docs == (*range(1, 201), 201)
        # このページを全部消す（署名が要る）→ 2 ページ目の d201 だけが消すに戻り、同じ 2 ページ目が返る
        back = drop(handle, key, 1, "shown", page=2).text
        assert "201〜203 本目（ページ 2 / 2）" in back and all(picks(back).values())
        assert proposals(home)[0].kept_docs == tuple(range(1, 201))

        done = decide(handle, 1, signed(handle, key, 1, "approve"))

        assert "提案 x1 を実行した（主張 0 件・文書 3 本を消し、痕跡を残した）" in done.text
        assert "残した: 主張 0 件・文書 200 本" in done.text
        assert len(list(home.docs.iterdir())) == 200
        assert not any((home.docs / f"d{n}.md").exists() for n in (201, 202, 203))


def test_originals_used_after_a_sweep_are_named_and_the_rest_can_be_approved(
    home: Home, clock: FakeClock
) -> None:
    with running(home, clock, old_pages(203)) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200
        assert send(handle, "/sweep", {}).status == 200
        assert "使われた" not in send(handle, "/p/1").text
        before = signed(handle, key, 1, "approve")
        for name in ("d2", "d202"):
            assert private_call(handle.private, "read_doc", {"doc": name})[0] is False

        # 使われる前の画面での署名では、何も消さない
        assert "理由: changed" in decide(handle, 1, before).text
        assert len(list(home.docs.iterdir())) == 203
        # どのページにも、どの原文が残るのかを、カードへのリンクで出す
        first, second = (send(handle, f"/p/1?page={n}").text for n in (1, 2))
        for page in (first, second):
            assert (
                "<p>提案のあとで使われた（読まれた・取り直された・引かれた）原文 2 本は、今回は消さずに残す: "
                '<a href="/p/1?page=1#pick-d2">d2</a>、<a href="/p/1?page=2#pick-d202">d202</a></p>'
            ) in page
            assert ">承認して、文書 201 本を消す（残す 文書 2 本）</button>" in page
        assert [name for name, on in picks(first).items() if not on] == ["d2"]
        assert picks(second) == {"d201": True, "d202": False, "d203": True}
        assert '<p class="state">これも残す: d202 は提案のあとで使われた' in second

        done = decide(handle, 1, signed(handle, key, 1, "approve"))

        assert "提案 x1 を実行した（主張 0 件・文書 201 本を消し、痕跡を残した）" in done.text
        assert sorted(path.name for path in home.docs.iterdir()) == ["d2.md", "d202.md"]


def test_a_sweep_with_only_kept_and_used_originals_does_not_ask_to_delete_the_kept_ones(
    home: Home, clock: FakeClock
) -> None:
    with running(home, clock, old_pages(3)) as handle:
        assert enroll(handle, Authenticator()).status == 200
        assert send(handle, "/sweep", {}).status == 200
        for name in ("d1", "d2"):
            assert private_call(handle.private, "read_doc", {"doc": name})[0] is False

        page = keep(handle, 1, "d3").text

        # 「消す」にできるのは、人が残すと決めた d3 だけ。それを「消す」にするようには言わない
        why = (
            '<p class="reply">消すものが無い（どれも、「残す」にしたか、提案のあとで使われた）。'
            "却下して、必要なら掃除の提案を作り直す</p>"
        )
        # 理由は、合計のすぐ下と、ボタンの上に出す（あいだに 200 件までの文書が並ぶ）
        assert page.count(why) == 2 and page.index(why) < page.index("<h2>")
        assert "1 つ以上を「消す」にする" not in page
        assert 'data-action="approve"' not in page and 'data-action="reject"' in page


def test_originals_kept_before_start_as_kept_and_are_named(home: Home, clock: FakeClock) -> None:
    with running(home, clock, old_pages(52)) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200
        assert send(handle, "/sweep", {}).status == 200
        page = keep(handle, 1, "all").text
        assert page.count('<p class="state">残す</p>') == 52 and "前の提案" not in page
        assert "消すものが選ばれていない。承認するには、1 つ以上を「消す」にする" in page
        # d52 だけは、残すのをやめる
        assert "前の提案" not in drop(handle, key, 1, "d52").text
        assert decide(handle, 1, signed(handle, key, 1, "reject")).status == 200

        made = send(handle, "/sweep", {}).text

        assert (
            "提案 x2 を作った（原文 52 本）\n"
            "うち 51 本は、前の提案で「残す」にしたので、初めから「残す」にした</p>"
        ) in made
        page = send(handle, "/p/2").text
        assert [name for name, on in picks(page).items() if on] == ["d52"]
        links = [f'<a href="/p/2?page=1#pick-d{n}">d{n}</a>' for n in range(1, 52)]
        assert (
            "残すもの: 主張 0 件・文書 51 本</p>"
            "<p>前の提案で「残す」にした原文 51 本は、初めから「残す」にしてある: "
            f"{'、'.join(links[:50])}、ほか 1 本</p>"
        ) in page
        assert page.count('<p class="state">残す（前の提案から引き継いだ）</p>') == 51
        assert "「消す」に戻してある" not in page and "「残す」にしていた" not in page
        # 署名して「消す」に戻したものは、戻したものとして出す
        back = drop(handle, key, 2, "d3").text
        assert (
            "<p>前の提案で「残す」にした原文 50 本は、初めから「残す」にしてある: "
            f"{'、'.join(links[:2] + links[3:])}</p>"
            f"<p>前の提案で「残す」にした原文 1 本は、「消す」に戻してある: {links[2]}</p>"
        ) in back
        assert [name for name, on in picks(back).items() if on] == ["d3", "d52"]
        assert back.count('<p class="state">前の提案では「残す」にしていた</p></div></li>') == 1
        # まとめて「消す」に戻しても、どれを残していたかは分かる（使われたので今回は消えない d4 も）
        assert private_call(handle.private, "read_doc", {"doc": "d4"})[0] is False
        assert keep(handle, 2, "all").status == 200
        back = drop(handle, key, 2, "all").text
        assert (
            "<p>前の提案で「残す」にした原文 51 本は、「消す」に戻してある: "
            f"{'、'.join(links[:50])}、ほか 1 本</p>"
        ) in back
        assert back.count('<p class="state">前の提案では「残す」にしていた</p></div></li>') == 50
        # 中身が変わって出し直すときも、「残す」が引き継がれると、画面の上と下の両方に書く
        with (home.docs / "d1.md").open("a", encoding="utf-8") as file:
            file.write("あとから書き足した\n")
        why = '<p class="reply">中身が変わったので実行できない。却下して出し直す'
        assert send(handle, "/p/2").text.count(f"{why}</p>") == 2
        page = keep(handle, 2, "d2").text
        why += "（「残す」にした原文は、次の掃除でも「残す」から始まる）</p>"
        assert page.count(why) == 2 and page.index(why) < page.index("<h2>")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"keep": "1"},
        {"item": "c2"},
        {"keep": "2", "item": "c2"},
        {"keep": 1, "item": "c2"},
        {"keep": "1", "item": 2},
        {"keep": "1", "item": "x1"},
        {"keep": "1", "item": "c0"},
        {"keep": "1", "item": "c2 "},
        {"keep": "1", "item": "d" + "9" * 19},
        ["c2"],
    ],
)
def test_a_malformed_choice_is_refused(admin: Admin, home: Home, body: object) -> None:
    assert send(admin, "/p/1/keep", body).status == 400
    assert proposals(home)[0].kept_claims == ()


def test_the_way_to_choose_is_guarded_like_the_other_posts(
    admin: Admin, home: Home, clock: FakeClock
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    body = {"keep": "1", "item": "c2"}

    # Origin が無いか違う要求・違う Host・大きすぎる本体は、中身を読む前に断る
    assert [
        send(admin, "/p/1/keep", body, **overrides).status
        for overrides in ({"Origin": ""}, {"Origin": "https://evil.example"}, {"Host": "127.0.0.1"})
    ] == [403, 403, 421]
    assert send(admin, "/p/1/keep", b"x" * (64 * 1024 + 1)).status == 413
    assert send(admin, "/p/1/keep").status == 405
    assert send(admin, f"/p/{2**63}/keep", body).status == 404
    # 提案に無い番号・無い提案は断る
    strange = keep(admin, 1, "c1")
    assert strange.status == 409
    assert "この提案に無いものは選べない。何も消していない（理由: not_in_proposal）" in strange.text
    assert keep(admin, 1, "d9").status == 409 and keep(admin, 9, "c2").status == 409
    assert keep(admin, 9, "shown").status == 409
    assert proposals(home)[0].kept_claims == ()
    # 決めた提案は選び直せない
    assert decide(admin, 2, signed(admin, key, 2, "reject")).status == 200
    decided = keep(admin, 2, "c2")
    assert decided.status == 409 and "この提案は、既に実行したか却下した" in decided.text
    # 期限ちょうどまでは選び直せて、過ぎたら選び直せない
    clock.now += timedelta(days=7)
    assert keep(admin, 1, "c2").status == 200
    clock.now += timedelta(seconds=1)
    late = keep(admin, 1, "c3")
    assert late.status == 409 and "期限を過ぎた" in late.text
    assert [(p.kept_claims, p.kept_docs) for p in proposals(home)] == [((2,), ()), ((), ())]
    # 選び直しは、通っても断っても、呼び出しの記録に残さない
    assert [c.tool for c in calls(home) if c.client == "admin"] == [
        "add_passkey",
        "reject_proposal",
    ]


def test_widening_what_is_deleted_needs_a_signature(admin: Admin, home: Home) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    assert keep(admin, 1, "c3").status == 200 and keep(admin, 1, "d2").status == 200
    assert keep(admin, 2, "c2").status == 200
    chosen = [((3,), (2,)), ((2,), ())]

    # 署名なしの口は、残すものを消すに戻す要求を、1 件でも・全部でも・ページの全部でも断る
    for item in ("c3", "d2", "all", "shown"):
        refused = keep(admin, 1, item, "0")
        assert refused.status == 403
        assert "「残す」から「消す」に戻すには、パスキーの署名が要る" in refused.text
    assert [(p.kept_claims, p.kept_docs) for p in proposals(home)] == chosen

    # 署名すると、署名した 1 件だけが消すに戻る（c3 が戻れば、c3 が引いていた d1 も消すに戻る）
    back = drop(admin, key, 1, "c3")

    assert back.status == 200
    assert picks(back.text) == {"c2": True, "c3": True, "d1": True, "d2": False}
    assert [(p.kept_claims, p.kept_docs) for p in proposals(home)] == [((), (2,)), ((2,), ())]
    # 消すに戻すのは、呼び出しの記録に残さない（残したものは、承認のときに記録する）
    assert [c.tool for c in calls(home) if c.client == "admin"] == ["add_passkey"]


def test_a_signature_to_widen_is_bound_to_its_proposal_items_and_screen(
    admin: Admin, home: Home
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    for number in (1, 2):
        assert keep(admin, number, "c2").status == 200
        assert keep(admin, number, "d2").status == 200
    chosen = [((2,), (2,)), ((2,), (2,))]

    # x1 の署名は x2 に使えない
    credential = drop_signed(admin, key, 1, "c2")
    assert send(admin, "/p/2/decide", {"credential": credential}).status == 403
    # c2 の署名を待つあいだに選び方が変わったら、何も戻さない（人が見た画面と違う）
    credential = drop_signed(admin, key, 1, "c2")
    assert keep(admin, 1, "c3").status == 200
    stale = send(admin, "/p/1/decide", {"credential": credential})
    assert stale.status == 409
    assert (
        '<p class="reply">画面を開いたあとで、消すものか中身が変わったので、「消す」に戻さなかった。'
        "画面を開き直して確かめる</p>"
    ) in stale.text
    assert [(p.kept_claims, p.kept_docs) for p in proposals(home)] == [((2, 3), (2,)), chosen[1]]
    # 戻るのは、challenge を取ったときに名指した対象だけ（本体に別の対象を足しても見ない）
    credential = drop_signed(admin, key, 2, "c2")
    extra = {"credential": credential, "item": "all", "action": "drop"}
    assert send(admin, "/p/2/decide", extra).status == 200
    assert proposals(home)[1].kept_docs == (2,) and proposals(home)[1].kept_claims == ()
    # 提案に無い対象は、署名しても断る
    strange = drop(admin, key, 2, "c1")
    assert strange.status == 409 and "理由: not_in_proposal" in strange.text
    # 対象の形が違う drop は、challenge を出さない
    seen = digest(admin, 2)
    for item in (None, "x1", "c0", 2):
        body = {"action": "drop", "digest": seen, "item": item}
        assert send(admin, "/p/2/options", body).status == 400
    assert states(home) == ["pending", "pending"] and claim_ids(home) == [1, 2, 3]


def narrow_and_whole(kb: KnowledgeBase) -> None:
    """中身の違う提案を 2 つ作る。x1 は c2 だけ、x2 は天気の束の全部。"""
    bundle(kb)
    assert propose(kb, ("c2",), ()).ok
    assert propose(kb).ok


def test_all_and_the_page_mean_the_items_of_the_proposal_asked_for(
    home: Home, clock: FakeClock
) -> None:
    with running(home, clock, narrow_and_whole) as handle:
        key = Authenticator()
        assert enroll(handle, key).status == 200
        nothing = {"c2": False, "c3": False, "d1": False, "d2": False}

        # x2 の「全部」は x2 の主張と文書で、先にある x1（c2 だけ）のものではない
        assert picks(keep(handle, 2, "all").text) == nothing
        assert [(p.kept_claims, p.kept_docs) for p in proposals(home)] == [
            ((), ()),
            ((2, 3), (1, 2)),
        ]
        # 署名して全部を消すに戻すのも、「このページを全部」も同じ
        assert all(picks(drop(handle, key, 2, "all").text).values())
        assert proposals(home)[1].kept_claims == () and proposals(home)[1].kept_docs == ()
        assert picks(keep(handle, 2, "shown").text) == nothing
        assert proposals(home)[0].kept_claims == ()
        # 無い提案の「全部」は、断る（提案が無いと返す）
        assert keep(handle, 9, "all").status == 409
        # 文書の無い提案の承認のボタンには、0 本の文書を書かない
        assert ">承認して、主張 1 件を消す</button>" in send(handle, "/p/1").text


def test_what_a_signature_does_is_fixed_when_its_challenge_is_issued(
    admin: Admin, home: Home
) -> None:
    key = Authenticator()
    assert enroll(admin, key).status == 200
    assert keep(admin, 1, "c3").status == 200

    # 消すに戻す challenge の署名に、承認の本体を付けて送っても、承認は走らない（c3 が消すに戻るだけ）
    credential = drop_signed(admin, key, 1, "c3")
    body = {"credential": credential, "action": "approve", "digest": digest(admin, 1)}
    back = send(admin, "/p/1/decide", body)

    assert back.status == 200 and all(picks(back.text).values())
    assert states(home) == ["pending", "pending"] and claim_ids(home) == [1, 2, 3]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md", "d2.md"]
    assert [c.tool for c in calls(home) if c.client == "admin"] == ["add_passkey"]

    # 承認の challenge の署名に、消すに戻す本体を付けて送っても、残すものは変わらない（残したまま実行する）
    assert keep(admin, 1, "c3").status == 200
    credential = signed(admin, key, 1, "approve")
    body = {"credential": credential, "action": "drop", "item": "all"}
    done = send(admin, "/p/1/decide?page=1", body)

    assert done.status == 200 and "提案 x1 を実行した（主張 1 件・文書 1 本を消し" in done.text
    first = proposals(home)[0]
    # c3 が出所にしている d1 も残る
    assert (first.state, first.kept_claims, first.kept_docs) == ("executed", (3,), ())
    assert claim_ids(home) == [1, 3]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md"]
