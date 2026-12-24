"""消す提案と、その実行・却下・原文の掃除（ADR 0038）。"""

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.inbound.cli import main
from relkb.adapters.outbound.kb_folder import KbFolder
from relkb.application.services.replies import Caller, Reply
from relkb.application.use_cases.disposal import (
    ProposalView,
    Selection,
    _fingerprint,
    sweep_reason,
)
from relkb.application.use_cases.documents import Fetching
from relkb.domain.entities.operations import NewProcedure
from relkb.domain.entities.records import (
    Call,
    NewCall,
    NewCitation,
    NewProposal,
    Proposal,
    Tombstone,
)
from relkb.ports.outbound.page_fetcher import Page

from .conftest import CALLER, ERROR_PAGE, FakeClock, content, fact, git, original, reason

WEATHER = "https://example.com/weather"
NOTE = "今日の東京の天気は晴れで、最高気温は 15 度だった。\n"
PAGE = "東京の天気は晴れ。最高気温は 15 度の見込み。\n"
WHY = "天気の主張を間違って登録した"
AT = "2026-11-25T12:00:00Z"
DAY = timedelta(days=1)
ADMIN = Caller("admin")


def bundle(kb: KnowledgeBase) -> None:
    """関係の無い c1 と、閉じた天気の束（c2・c3、まとめ d1・原文 d2）を作る。"""
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん")).ok
    assert kb.write_doc(CALLER, "天気のまとめ", NOTE).ok
    original(kb, WEATHER, PAGE)
    page = {"locator": WEATHER, "quote": "東京の天気は晴れ。最高気温は 15 度"}
    assert kb.remember(CALLER, fact("東京の天気は晴れ", sources=[page])).ok
    note = {"locator": "doc:d1", "quote": "最高気温は 15 度だった"}
    assert kb.remember(CALLER, fact("東京の最高気温は 15 度", sources=[note])).ok
    for claim in ("c2", "c3"):
        assert kb.retire(CALLER, claim, "誤登録", was_wrong=True).ok


def propose(
    kb: KnowledgeBase,
    claims: tuple[str, ...] = ("c2", "c3"),
    docs: tuple[str, ...] = ("doc:d1", "d2"),
    why: str = WHY,
) -> Reply:
    return kb.propose_disposal(CALLER, list(claims), list(docs), why)


def number(reply: Reply) -> int:
    assert reply.ok, reply.text
    found = re.match(r"提案 x(\d+) を作った", reply.text)
    assert found is not None, reply.text
    return int(found[1])


def proposal(kb: KnowledgeBase, n: int = 1) -> Proposal:
    (found,) = kb.store.proposals([n])
    return found


def state(kb: KnowledgeBase, home: Home) -> tuple[object, ...]:
    """消すと変わるものを全部並べる（呼び出しの記録は除く）。"""
    files = sorted(path.name for path in home.docs.iterdir())
    copies = sorted(path.name for path in (home.kb / "docs").iterdir())
    return kb.store.snapshot(with_calls=False), files, copies, kb.docs.by_origin(WEATHER)


def calls(kb: KnowledgeBase) -> tuple[Call, ...]:
    return kb.store.snapshot(with_calls=True).calls


def cite(kb: KnowledgeBase, claim: int, locator: str) -> None:
    """覚えるときの検査を通さずに出所を足す（前の版で、URL の原文を番号で引けた主張と同じ形にする）。"""
    citation = NewCitation(locator, "前の版で番号で引いた", "2026-11-25")
    kb.store.add_citation(claim, citation, NewCall("test", "recheck", AT, f"c{claim}", "ok"))


def test_a_proposal_changes_no_knowledge(kb: KnowledgeBase, home: Home) -> None:
    bundle(kb)
    before = state(kb, home)
    found = content(kb.search(CALLER, "天気", include_closed=True).text)
    shown = content(kb.history(CALLER, "c2").text)

    reply = propose(kb)

    size = sum((home.docs / name).stat().st_size for name in ("d1.md", "d2.md"))
    assert reply.text == (
        f"提案 x1 を作った（主張 2 件・文書 2 本・文書の大きさの合計 {size:,} バイト）。まだ何も消していない。"
        "人が承認画面で承認するまで何も変わらない（期限は 2026-12-02T12:00:00Z）\n承認画面が設定されていない"
    )
    assert state(kb, home) == before
    assert content(kb.search(CALLER, "天気", include_closed=True).text) == found
    assert content(kb.history(CALLER, "c2").text) == shown
    made = proposal(kb)
    assert (made.created_at, made.expires_at, made.by, made.kind, made.reason) == (
        AT,
        "2026-12-02T12:00:00Z",
        "test",
        "bundle",
        WHY,
    )
    assert (made.claims, made.docs, made.state, made.decided_at) == (
        (2, 3),
        (1, 2),
        "pending",
        None,
    )
    assert re.fullmatch(r"[0-9a-f]{64}", made.digest)
    # 呼び出しは今のツールと同じ記録に残る（問いは理由）
    calls = kb.store.snapshot(with_calls=True).calls
    assert [(c.query, c.outcome) for c in calls if c.tool == "propose_disposal"] == [(WHY, "ok")]


@pytest.mark.parametrize(
    ("port", "expected"),
    [
        ("8452", "承認画面: https://relkb.example.ts.net:8452/p/1"),
        ("", "承認画面が設定されていない"),
    ],
)
def test_the_reply_points_to_the_approval_screen_when_it_is_set(
    home: Home, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, port: str, expected: str
) -> None:
    monkeypatch.setenv("RELKB_ADMIN_ORIGIN", "https://relkb.example.ts.net:8452")
    monkeypatch.setenv("RELKB_ADMIN_PORT", port)
    kb = open_knowledge_base(home, clock)
    try:
        bundle(kb)
        assert propose(kb).text.splitlines()[-1] == expected
    finally:
        kb.close()


def test_input_problems_are_returned_together_and_recorded(kb: KnowledgeBase) -> None:
    reply = kb.propose_disposal(CALLER, ["x1"], ["e3"], " ")

    assert reason(reply) == "rejected: bad_value,no_reason"
    assert "x1" in reply.text and "e3" in reply.text
    assert reason(kb.propose_disposal(CALLER, [], [], WHY)) == "rejected: empty_proposal"
    many = [f"c{i}" for i in range(1, 60)], [f"d{i}" for i in range(1, 43)]
    assert reason(kb.propose_disposal(CALLER, *many, WHY)) == "rejected: too_long"
    assert reason(kb.propose_disposal(CALLER, ["c1"], [], "理" * 501)) == "rejected: too_long"
    call = kb.store.snapshot(with_calls=True).calls[0]
    assert (call.tool, call.query, call.outcome) == ("propose_disposal", " ", "bad_value,no_reason")
    assert kb.store.proposals([1]) == []


@pytest.mark.parametrize(
    ("claims", "docs", "expected"),
    [
        (("c2", "c9"), (), "c9 は無い"),
        (("c2",), ("d9",), "d9 は無い"),
        (("c1", "c2"), (), "c1 は閉じていない。"),
    ],
)
def test_missing_or_open_claims_are_refused(
    kb: KnowledgeBase, claims: tuple[str, ...], docs: tuple[str, ...], expected: str
) -> None:
    bundle(kb)

    reply = propose(kb, claims, docs)

    assert reason(reply).startswith("rejected: not_")
    assert expected in reply.text
    assert kb.store.proposals([1]) == []


def test_only_the_first_problem_found_in_the_store_is_returned(kb: KnowledgeBase) -> None:
    bundle(kb)
    reply = propose(kb, ("c1", "c9"), ())
    assert reason(reply) == "rejected: not_found"
    assert "c1" not in reply.text


def test_a_claim_pointed_to_from_outside_the_bundle_is_refused(kb: KnowledgeBase) -> None:
    assert kb.remember(CALLER, fact("東京の天気は晴れ")).ok
    assert kb.remember(CALLER, fact("東京の最高気温は 15 度")).ok
    basis = {"claim": "c1", "effect": "天気の見立てに効いた"}
    assert kb.remember(CALLER, fact("東京は傘が要らない", kind="inference", based_on=[basis])).ok
    # 閉じた主張から指されていても断る
    assert kb.retire(CALLER, "c3", "誤登録", was_wrong=True).ok
    replaced = fact(
        "東京の最高気温は 16 度",
        replaces="c2",
        replace_reason="測り直した",
        valid_from="2026-11-25",
    )
    assert kb.remember(CALLER, replaced).ok
    assert kb.retire(CALLER, "c1", "誤登録", was_wrong=True).ok

    reply = propose(kb, ("c1", "c2"), ())

    assert reason(reply) == "rejected: depended_on"
    assert "c1 を c3 が根拠にしている、c2 を c4 が置き換えた" in reply.text
    # 束の中から指されているのは数えない
    assert number(propose(kb, ("c1", "c3"), ())) == 1


def test_a_bundle_replacing_a_claim_outside_it_is_proposed_with_a_notice(
    kb: KnowledgeBase,
) -> None:
    assert kb.remember(CALLER, fact("東京の最高気温は 15 度")).ok
    assert kb.remember(CALLER, fact("東京の天気は晴れ")).ok
    for claim, text in (("c1", "東京の最高気温は 16 度"), ("c2", "東京の天気は曇り")):
        newer = fact(text, replaces=claim, replace_reason="測り直した", valid_from="2026-11-25")
        assert kb.remember(CALLER, newer).ok
    for claim in ("c3", "c4"):
        assert kb.retire(CALLER, claim, "誤登録", was_wrong=True).ok

    # c3 は束の外の c1 を、c4 は束の中の c2 を置き換えている。断らずに、束の外の分だけを 1 行で知らせる
    reply = propose(kb, ("c2", "c3", "c4"), ())

    assert number(reply) == 1
    assert reply.text.splitlines()[1:] == [
        "c3 は c1 を置き換えた。消すと c1 は閉じたまま残り、置き換え先は無くなる",
        "承認画面が設定されていない",
    ]
    view = kb.proposals.one(1)
    assert view is not None and view.replaced == (
        "c3 は c1 を置き換えた。消すと c1 は閉じたまま残り、置き換え先は無くなる",
    )
    assert kb.execute(ADMIN, 1, view.digest, "passkey:abc").ok
    (left,) = kb.store.claims([1])
    assert left.closed_at is not None
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]


def test_a_claim_behind_a_procedure_is_refused_unless_dropped(kb: KnowledgeBase) -> None:
    bundle(kb)
    made = NewProcedure("天気を調べる", AT, (2,), None, "天気")
    kb.ops.add_procedure(made, [])
    kb.ops.add_procedure(NewProcedure("天気を捨てる", AT, (3,), None, "天気"), [], state="dropped")

    reply = propose(kb, docs=())

    assert reason(reply) == "rejected: in_procedure"
    assert "c2 は p1" in reply.text and "c3" not in reply.text


@pytest.mark.parametrize("closed", [False, True])
def test_a_document_cited_from_outside_the_bundle_is_refused(
    kb: KnowledgeBase, closed: bool
) -> None:
    bundle(kb)
    page = {"locator": WEATHER, "quote": "最高気温は 15 度の見込み"}
    assert kb.remember(CALLER, fact("東京は晴れの見込み", sources=[page])).ok
    if closed:
        assert kb.retire(CALLER, "c4", "追うのをやめた").ok

    reply = propose(kb)

    assert reason(reply) == "rejected: still_cited"
    assert "d2 は c4 から引かれている" in reply.text


def test_a_note_cited_by_number_from_outside_the_bundle_is_refused(kb: KnowledgeBase) -> None:
    bundle(kb)
    note = {"locator": "doc:d1", "quote": "今日の東京の天気は晴れ"}
    assert kb.remember(CALLER, fact("東京は晴れていた", sources=[note])).ok

    reply = propose(kb)

    assert reason(reply) == "rejected: still_cited"
    assert "d1 は c4 から引かれている" in reply.text


def test_a_document_written_in_a_note_outside_the_bundle_is_refused(kb: KnowledgeBase) -> None:
    bundle(kb)
    assert kb.write_doc(CALLER, "ほかのまとめ", "天気の原文は doc:d2 にある。doc:d20 は別\n").ok

    reply = propose(kb)

    assert reason(reply) == "rejected: still_cited"
    assert "d2 は まとめ d3 から引かれている" in reply.text


def test_a_document_written_in_a_note_inside_the_bundle_is_not_counted(kb: KnowledgeBase) -> None:
    bundle(kb)
    assert kb.edit_doc(CALLER, "doc:d1", "原文は doc:d2\n", append=True).ok

    assert number(propose(kb)) == 1


@pytest.mark.parametrize(
    "mention",
    ["ＤＯＣ：Ｄ２ を見た", "DOC:D2 を見た", "原文は https://EXAMPLE.com/weather/#top）を見た"],
)
def test_a_note_mentioning_an_original_in_another_form_is_counted(
    kb: KnowledgeBase, clock: FakeClock, mention: str
) -> None:
    bundle(kb)
    assert kb.write_doc(CALLER, "ほかのまとめ", f"{mention}\n").ok

    reply = propose(kb)

    assert reason(reply) == "rejected: still_cited"
    assert "d2 は まとめ d3 から引かれている" in reply.text


def test_a_note_with_the_same_words_as_a_given_original_is_not_counted(kb: KnowledgeBase) -> None:
    bundle(kb)
    assert kb.write_doc(CALLER, "渡された資料", PAGE, "議事録").ok
    cite(kb, 2, "doc:d3")
    # 取得元が URL でない原文は、ふつうの言葉と見分けがつかない。まとめからは `doc:d3` で指す
    assert kb.write_doc(CALLER, "ほかのまとめ", "来週から議事録の書き方を変える\n").ok

    assert propose(kb, docs=("doc:d1", "d2", "d3")).ok


def test_an_original_whose_other_version_is_cited_from_outside_is_refused(
    kb: KnowledgeBase,
) -> None:
    bundle(kb)
    original(kb, WEATHER, "東京の天気は曇り。\n", checked="2026-11-25T13:00:00Z")
    cite(kb, 1, "doc:d3")

    reply = propose(kb)

    assert reason(reply) == "rejected: still_cited"
    assert "d2 と同じ取得元の d3 が c1 から引かれている" in reply.text


def bundle_proposed(kb: KnowledgeBase) -> Proposal:
    bundle(kb)
    assert number(propose(kb)) == 1
    return proposal(kb)


def test_execute_deletes_the_bundle_and_leaves_tombstones(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    made = bundle_proposed(kb)
    assert git(home.kb, "ls-files", "docs") == "docs/d1.md"
    # 期限ちょうどまでは実行できる
    clock.now += 7 * DAY
    stamp = "2026-12-02T12:00:00Z"

    reply = kb.execute(ADMIN, 1, made.digest, "passkey:abc")

    assert reply == Reply(True, "提案 x1 を実行した（主張 2 件・文書 2 本を消し、痕跡を残した）")
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]
    gone = [
        Tombstone("claim", 2, stamp, 1, WHY, AT, 1, None, None),
        Tombstone("claim", 3, stamp, 1, WHY, AT, 1, None, None),
        Tombstone("doc", 1, stamp, 1, WHY, None, None, "", ""),
        Tombstone("doc", 2, stamp, 1, WHY, None, None, WEATHER, "direct"),
    ]
    assert kb.store.tombstones() == gone
    assert sorted(path.name for path in home.docs.iterdir()) == []
    assert (kb.docs.meta(1), kb.docs.meta(2), kb.docs.by_origin(WEATHER)) == (None, None, [])
    assert not (home.kb / "docs" / "d1.md").exists()
    assert git(home.kb, "ls-files", "docs") == ""
    assert git(home.kb, "log", "-2", "--format=%s").splitlines() == ["dispose x1", "dispose x1"]
    assert (
        git(home.kb, "status", "--porcelain", "--", "docs", "claims.jsonl", "tombstones.jsonl")
        == ""
    )
    rows = (home.kb / "claims.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["id"] for row in rows] == [1]
    rows = (home.kb / "tombstones.jsonl").read_text(encoding="utf-8").splitlines()
    assert [(json.loads(r)["kind"], json.loads(r)["id"]) for r in rows] == [
        ("claim", 2),
        ("claim", 3),
        ("doc", 1),
        ("doc", 2),
    ]
    done = proposal(kb)
    assert (done.state, done.decided_at, done.decided_by) == ("executed", stamp, "passkey:abc")
    assert content(kb.history(CALLER, "c2").text)[0].startswith(f"c2 は {stamp} に取り消した")
    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: already_decided"
    assert reason(kb.reject(ADMIN, 1, "passkey:abc")) == "rejected: already_decided"


def test_after_execution_the_store_reopens_and_numbers_are_not_reused(
    home: Home, clock: FakeClock, tmp_path: Path
) -> None:
    kb = open_knowledge_base(home, clock)
    made = bundle_proposed(kb)
    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok
    kb.close()

    kb = open_knowledge_base(home, clock)
    try:
        assert kb.remember(CALLER, fact("大阪の担当は鈴木さん")).text.startswith("c4 を覚えた")
        assert kb.write_doc(CALLER, "大阪のまとめ", "大阪の担当\n").text.startswith(
            "doc:d3 を置いた"
        )
        assert kb.retire(CALLER, "c4", "誤登録").ok
        assert number(propose(kb, ("c4",), ())) == 2
    finally:
        kb.close()

    # 提案は書き出さないので、取り込み直すと痕跡だけが提案の番号を覚えている
    assert main(["export", str(tmp_path / "out")]) == 0
    home.store.rename(home.root / "store.old")
    assert main(["import", str(tmp_path / "out")]) == 0
    kb = open_knowledge_base(home, clock)
    try:
        assert kb.store.proposals([1, 2]) == []
        assert number(propose(kb, ("c4",), ())) == 2
    finally:
        kb.close()


def test_execute_refuses_an_expired_proposal(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    made = bundle_proposed(kb)
    before = state(kb, home)
    clock.now += 7 * DAY + timedelta(seconds=1)

    reply = kb.execute(ADMIN, 1, made.digest, "passkey:abc")

    assert reason(reply) == "rejected: expired"
    assert "2026-12-02T12:00:00Z" in reply.text
    assert state(kb, home) == before
    assert (kb.store.tombstones(), proposal(kb).state) == ([], "pending")
    # 期限を過ぎた提案も却下はできる
    assert kb.reject(ADMIN, 1, "passkey:abc") == Reply(
        True, "提案 x1 を却下した（何も消していない）"
    )


def test_execute_refuses_a_digest_other_than_the_one_seen(kb: KnowledgeBase, home: Home) -> None:
    made = bundle_proposed(kb)
    before = state(kb, home)

    reply = kb.execute(ADMIN, 1, "0" * 64, "passkey:abc")

    assert reply == Reply(
        False,
        "rejected: changed\n"
        "changed: x1 の中身か消すものが、提案したときか承認画面で見たときと違うので消さない。"
        "承認画面を開き直して確かめる（中身が変わっていれば、提案を出し直す）",
    )
    assert state(kb, home) == before
    assert proposal(kb) == made


def test_execute_refuses_when_the_documents_changed_after_the_proposal(
    kb: KnowledgeBase, home: Home
) -> None:
    made = bundle_proposed(kb)
    assert kb.edit_doc(CALLER, "doc:d1", "書き足した\n", append=True).ok
    before = state(kb, home)

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    assert state(kb, home) == before
    assert kb.store.tombstones() == []


def test_execute_refuses_when_cited_from_outside_after_the_proposal(
    kb: KnowledgeBase, home: Home
) -> None:
    made = bundle_proposed(kb)
    page = {"locator": WEATHER, "quote": "最高気温は 15 度の見込み"}
    assert kb.remember(CALLER, fact("東京は晴れの見込み", sources=[page])).ok
    before = state(kb, home)

    reply = kb.execute(ADMIN, 1, made.digest, "passkey:abc")

    assert reason(reply) == "rejected: still_cited"
    assert "d2 は c4 から引かれている" in reply.text
    assert state(kb, home) == before
    assert proposal(kb).state == "pending"


def test_reject_changes_only_the_proposal(kb: KnowledgeBase, home: Home) -> None:
    made = bundle_proposed(kb)
    before = state(kb, home)

    assert kb.reject(ADMIN, 1, "passkey:abc").ok

    assert state(kb, home) == before
    done = proposal(kb)
    assert (done.state, done.decided_at, done.decided_by) == ("rejected", AT, "passkey:abc")
    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: already_decided"
    assert reason(kb.reject(ADMIN, 9, "passkey:abc")) == "rejected: not_found"
    assert reason(kb.execute(ADMIN, 9, made.digest, "passkey:abc")) == "rejected: not_found"
    # 承認画面からの却下と実行は、断ったものも含めて相手の名前 admin で記録に残す
    decided = [(c.client, c.tool, c.query, c.outcome) for c in calls(kb) if c.client == "admin"]
    assert decided == [
        ("admin", "reject_proposal", "x1", "ok"),
        ("admin", "execute_proposal", "x1", "already_decided"),
        ("admin", "reject_proposal", "x9", "not_found"),
        ("admin", "execute_proposal", "x9", "not_found"),
    ]


def test_an_executed_proposal_is_recorded_with_the_deletion(kb: KnowledgeBase) -> None:
    made = bundle_proposed(kb)

    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok

    (call,) = [c for c in calls(kb) if c.client == "admin"]
    assert (call.tool, call.query, call.outcome, call.at) == ("execute_proposal", "x1", "ok", AT)


def test_proposals_shows_pending_ones_with_their_current_contents(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    made = bundle_proposed(kb)
    assert number(propose(kb, ("c3",), ())) == 2
    assert kb.reject(ADMIN, 2, "passkey:abc").ok

    view = kb.proposals.one(1)

    assert view is not None
    assert (view.proposal, [c.id for c in view.claims], [m.id for m, _ in view.docs]) == (
        made,
        [2, 3],
        [1, 2],
    )
    assert view.size == sum(size for _, size in view.docs) > 0
    assert (view.digest, view.pending, view.changed, view.replaced) == (
        made.digest,
        True,
        False,
        (),
    )
    # 一覧は、提案と文書の大きさの合計だけ（決めた提案は出さない）
    assert kb.proposals.pending() == [(made, view.size)]
    rejected = kb.proposals.one(2)
    assert rejected is not None and rejected.pending is False
    assert kb.proposals.one(9) is None
    # 中身が変われば指紋も変わる（人が見る指紋は今の中身のもの）
    assert kb.edit_doc(CALLER, "doc:d1", "書き足した\n", append=True).ok
    changed = kb.proposals.one(1)
    assert changed is not None and changed.digest != made.digest and changed.changed is True
    # 期限を過ぎた提案は承認待ちに出さない
    clock.now += 7 * DAY + timedelta(seconds=1)
    assert kb.proposals.pending() == []
    expired = kb.proposals.one(1)
    assert expired is not None and (expired.expired, expired.pending) == (True, False)


def fetched(kb: KnowledgeBase, url: str, at: str = AT, via: str = "direct") -> int:
    meta = kb.docs.create(kind="source", title="ページ", origin=url, via=via, at=at, body="本文\n")
    return meta.id


def candidates(kb: KnowledgeBase) -> list[int]:
    return kb.sweep.candidates()


def test_an_original_becomes_a_candidate_seven_days_after_its_last_check(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    fetched(kb, "https://example.com/a")
    fetched(kb, "https://example.com/b", via="reader")
    # 旧版が古くても、最新の版を確かめたのが 7 日より前でなければ、取得元ごと候補にしない
    fetched(kb, "https://example.com/c")
    fetched(kb, "https://example.com/c", at="2026-11-26T12:00:00Z")

    clock.now += 7 * DAY - timedelta(seconds=1)
    assert candidates(kb) == []
    clock.now += timedelta(seconds=1)
    assert candidates(kb) == [1, 2]
    clock.now += DAY
    assert candidates(kb) == [1, 2, 3, 4]


def test_cited_or_given_originals_are_not_candidates(kb: KnowledgeBase, clock: FakeClock) -> None:
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん")).ok
    original(kb, WEATHER, PAGE)
    page = {"locator": WEATHER, "quote": "東京の天気は晴れ。最高気温は 15 度"}
    assert kb.remember(CALLER, fact("東京の天気は晴れ", sources=[page])).ok
    # 閉じた主張から引かれていても候補にしない
    assert kb.retire(CALLER, "c2", "誤登録", was_wrong=True).ok
    fetched(kb, "https://example.com/old")
    fetched(kb, "https://example.com/old")
    cite(kb, 1, "doc:d2")
    fetched(kb, "https://example.com/given", via="given")
    fetched(kb, "https://example.com/noted")
    assert kb.write_doc(CALLER, "まとめ", "原文は doc:d5\n").ok
    fetched(kb, "https://example.com/mixed", via="given")
    fetched(kb, "https://example.com/mixed")
    clock.now += 30 * DAY

    # 旧版が番号で引かれている取得元・渡された本文だけの取得元・まとめに書かれた原文は外れ、
    # 渡された本文の版はサーバーが取った版と同じ取得元でも候補にしない
    assert candidates(kb) == [8]


def test_originals_written_in_a_note_are_not_candidates_whatever_follows_the_url(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    pages = [*(f"https://example.com/{n}" for n in range(1, 9)), "https://example.com/wiki/日本語"]
    for page in [*pages, "https://example.com/wiki/英語", "https://example.com/unwritten"]:
        fetched(kb, page)
    note = (
        "[https://example.com/1](https://example.com/1) と **https://example.com/2** を見た\n"
        "|https://example.com/3|次の欄|\n~~https://example.com/4~~\n"
        "https://example.com/5,https://example.com/6\n_[題](https://example.com/7)_\n"
        "https://example.com/8 を見た。https://example.com/wiki/日本語を見た\n"
    )
    assert kb.write_doc(CALLER, "まとめ", note).ok
    clock.now += 8 * DAY

    # 本文のどこにも書かれていない 2 本だけが残る
    assert candidates(kb) == [10, 11]


def test_originals_written_in_a_title_or_in_another_source_are_not_candidates(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    for page in ("abs/2401.00001", "html/2401.00002v1", "abs/2401.00003", "abs/2401.00004"):
        fetched(kb, f"https://arxiv.org/{page}")
    for page in ("title", "chapter", "price"):
        fetched(kb, f"https://example.com/{page}")
    assert kb.write_doc(CALLER, "読んだ論文", "- GEPA（2401.00001）\n- arXiv:2401.00002v2\n").ok
    # まとめの題と、主張の URL でない出所も、まとめの本文と同じに読む。番号のすぐ次の欄は、数字で始まってもよい
    assert kb.write_doc(CALLER, "doc:d5 と GEPA 2401.00003", "2 日先の天気を当てる\n").ok
    others = ("arXiv:2401.00004", "2 章 doc:d6", "command:curl -s https://example.com/price")
    sources = [{"locator": locator, "quote": "天気を当てる"} for locator in others]
    assert kb.remember(CALLER, fact("論文の方法は天気を当てる", sources=sources)).ok
    # URL で引いた主張は、引用を照らした原文だけを引いている。同じ論文の、別のページは引いていない
    fetched(kb, "https://arxiv.org/pdf/2401.00005")
    original(kb, "https://arxiv.org/abs/2401.00005", PAGE)
    abstract = {
        "locator": "https://arxiv.org/abs/2401.00005",
        "quote": "東京の天気は晴れ。最高気温",
    }
    assert kb.remember(CALLER, fact("東京の天気は晴れ", sources=[abstract])).ok
    clock.now += 8 * DAY

    left = [meta.origin for n in candidates(kb) if (meta := kb.docs.meta(n))]
    assert left == ["https://arxiv.org/pdf/2401.00005"]


def test_a_sweep_fixes_the_candidates_into_one_proposal(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    assert kb.sweep(ADMIN) == Reply(True, "引かれていない原文は無い（提案は作らなかった）")
    assert kb.store.proposals([1]) == []
    fetched(kb, "https://example.com/a")
    fetched(kb, "https://example.com/b")
    clock.now += 7 * DAY

    assert kb.sweep(ADMIN) == Reply(True, "提案 x1 を作った（原文 2 本）")
    # 承認待ちの掃除の提案があるあいだは、重ねて作らない
    assert kb.sweep.waiting() == 1
    assert kb.sweep(ADMIN) == Reply(
        True, "掃除の提案 x1 が承認待ちなので、新しく作らなかった（先に承認するか却下する）"
    )
    assert [p.id for p in kb.store.proposals()] == [1]

    made = proposal(kb)
    assert (made.by, made.kind, made.reason, made.claims, made.docs) == (
        "admin",
        "sweep",
        sweep_reason(),
        (),
        (1, 2),
    )
    # 承認画面からの提案の作成は、相手の名前 admin で呼び出しの記録に残す
    assert [(c.client, c.tool, c.query, c.outcome) for c in calls(kb)] == [
        ("admin", "propose_sweep", None, "ok")
    ]
    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok
    assert sorted(path.name for path in home.docs.iterdir()) == []
    assert [(t.kind, t.id, t.via) for t in kb.store.tombstones()] == [
        ("doc", 1, "direct"),
        ("doc", 2, "direct"),
    ]


def test_an_error_page_is_deleted_as_one_that_was_never_fetched(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    """変換サービスが返したエラーページの痕跡は、あとで渡された本文を断る理由にしない（ADR 0038）。"""
    kb = open_knowledge_base(home, clock)
    original(kb, "https://example.com/a", ERROR_PAGE, via="reader")
    original(kb, "https://example.com/b", "本文の行です。\n" * 40, via="reader")
    clock.now += 7 * DAY
    assert kb.sweep(ADMIN).ok
    left = (home.docs / "d1.md").read_bytes()
    assert kb.execute(ADMIN, 1, proposal(kb).digest, "passkey:abc").ok
    assert [(t.id, t.origin, t.via) for t in kb.store.tombstones()] == [
        (1, "https://example.com/a", "failed"),
        (2, "https://example.com/b", "reader"),
    ]
    kb.close()

    # ファイルを消す前に落ちていても、次の起動で消す（ファイルの 1 行目の入り方は reader のまま）
    (home.docs / "d1.md").write_bytes(left)
    capsys.readouterr()
    open_knowledge_base(home, clock).close()

    assert "消した文書のファイルが 1 本・写しが 0 本残っていたので消した" in capsys.readouterr().err
    assert sorted(path.name for path in home.docs.iterdir()) == []


def test_startup_cleans_up_files_left_by_an_interrupted_execution(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    bundle(kb)
    metas = [m for n in (1, 2) if (m := kb.docs.meta(n)) is not None]
    # 保存先のトランザクションのあとで落ちた（ファイルと写しが残っている）
    kb.store.purge([2, 3], metas, at=AT, proposal=1, reason=WHY)
    kb.close()
    assert (home.docs / "d1.md").exists() and (home.kb / "docs" / "d1.md").exists()
    capsys.readouterr()

    kb = open_knowledge_base(home, clock)
    try:
        err = capsys.readouterr().err
        assert "消した文書のファイルが 2 本・写しが 1 本残っていたので消した" in err
        # 消した文書を指す doc: の出所のノードは残るが、本文の無い文書には数えない
        assert "本文の無い文書" not in err
        assert sorted(path.name for path in home.docs.iterdir()) == []
        assert git(home.kb, "ls-files", "docs") == ""
        assert git(home.kb, "log", "-1", "--format=%s") == "startup dispose"
    finally:
        kb.close()
    open_knowledge_base(home, clock).close()
    assert "残っていたので消した" not in capsys.readouterr().err


def test_relkb_call_proposes_and_records_like_the_server(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    remembered = {"kind": "fact", "text": "天気は晴れ", "recheck_days": 30}
    remembered["sources"] = [{"locator": "docs/handbook.md", "quote": "原文のままの引用"}]
    assert main(["call", "remember", json.dumps(remembered)]) == 0
    assert main(["call", "retire", '{"id": "c1", "reason": "誤登録", "was_wrong": true}']) == 0
    capsys.readouterr()

    assert main(["call", "propose_disposal", '{"claims": ["c1"], "reason": "誤登録"}']) == 0
    assert capsys.readouterr().out.startswith("提案 x1 を作った（主張 1 件・文書 0 本")
    assert main(["call", "propose_disposal", '{"claims": ["c1"]}']) == 1
    assert "rejected: no_reason" in capsys.readouterr().err


def test_a_bundle_takes_only_documents_its_claims_cite(kb: KnowledgeBase) -> None:
    bundle(kb)
    kb.docs.create(
        kind="source", title="契約書", origin="契約書.pdf", via="given", at=AT, body="本文\n"
    )

    assert reason(propose(kb, (), ("d3",))) == "rejected: empty_proposal"
    reply = propose(kb, docs=("d1", "d2", "d3"))
    assert reason(reply) == "rejected: not_in_bundle"
    assert "d3" in reply.text and "d1" not in reply.text.split("\n", 1)[1]
    assert kb.store.proposals([1]) == []


def test_an_original_with_a_newer_version_drops_out_of_a_sweep(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    fetched(kb, "https://example.com/a")
    clock.now += 10 * DAY
    assert kb.sweep(ADMIN).ok
    made = proposal(kb)
    fetched(kb, "https://example.com/a", at="2026-12-05T12:00:00Z")
    before = state(kb, home)

    # 新しい版が来る前の画面での署名では、消さない
    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    # 開き直すと、消すものが 1 つも無い
    view = shown(kb)
    assert (view.changed, view.chosen.docs, list(view.chosen.held)) == (False, (), ["d1"])
    reply = kb.execute(ADMIN, 1, view.digest, "passkey:abc")
    assert reason(reply) == "rejected: nothing_selected"
    assert state(kb, home) == before
    assert proposal(kb).state == "pending"


def test_a_sweep_skips_originals_read_or_fetched_in_the_last_seven_days(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    fetched(kb, "https://example.com/a")
    fetched(kb, "https://example.com/b")
    fetched(kb, "https://example.com/c")
    clock.now += 10 * DAY
    # 取り直さずに使い回している最中の原文（URL でも番号でも。頭に見えない字の付いた URL も read_doc は読める）
    assert kb.read_doc(CALLER, "\u200bhttps://EXAMPLE.com/a/").ok
    kb.read_doc(CALLER, "doc:d2")
    assert kb.sweep(ADMIN) == Reply(True, "提案 x1 を作った（原文 1 本）")
    assert proposal(kb).docs == (3,)
    made = proposal(kb)
    kb.read_doc(CALLER, "d3")

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    clock.now += 7 * DAY + timedelta(seconds=1)
    assert kb.sweep(ADMIN) == Reply(True, "提案 x2 を作った（原文 3 本）")


def test_unreadable_notes_stop_proposals_and_sweeps(
    home: Home, clock: FakeClock, kb: KnowledgeBase
) -> None:
    bundle(kb)
    fetched(kb, "https://example.com/a")
    assert kb.write_doc(CALLER, "ほかのまとめ", "原文は doc:d3\n").ok
    path = home.docs / "d4.md"
    head = path.read_bytes().split(b"\n", 1)[0]
    # 本文が UTF-8 で読めない
    path.write_bytes(head + b"\n\xff\xfe")
    clock.now += 10 * DAY

    reply = propose(kb)
    assert reason(reply) == "rejected: unreadable_note"
    assert "d4" in reply.text
    assert reason(kb.sweep(ADMIN)) == "rejected: unreadable_note"
    assert kb.store.proposals([1]) == []


def test_a_note_with_a_broken_first_line_stops_sweeps(home: Home, clock: FakeClock) -> None:
    kb = open_knowledge_base(home, clock)
    fetched(kb, "https://example.com/a")
    kb.close()
    (home.docs / "d5.md").write_text("壊れた 1 行目\n原文は doc:d1\n", encoding="utf-8")
    clock.now += 10 * DAY
    kb = open_knowledge_base(home, clock)
    try:
        reply = kb.sweep(ADMIN)
        assert reason(reply) == "rejected: unreadable_note"
        assert "d5" in reply.text
    finally:
        kb.close()


def test_a_file_that_cannot_be_deleted_is_gone_from_the_tables_and_cleaned_up_later(
    home: Home, clock: FakeClock
) -> None:
    kb = open_knowledge_base(home, clock)
    made = bundle_proposed(kb)
    home.docs.chmod(0o500)
    try:
        reply = kb.execute(ADMIN, 1, made.digest, "passkey:abc")
        assert reply.ok
        assert "文書のファイルを消せなかった（次の起動で消す）" in reply.text
        assert (kb.docs.meta(1), kb.docs.meta(2), kb.docs.by_origin(WEATHER)) == (None, None, [])
        assert "その文書は無い" in kb.read_doc(CALLER, "doc:d1").text
        note = {"locator": "doc:d1", "quote": "最高気温は 15 度だった"}
        assert reason(kb.remember(CALLER, fact("最高気温は 15 度", sources=[note]))) == (
            "rejected: not_found"
        )
        # 書き出しと写しの削除まで進む
        assert not (home.kb / "docs" / "d1.md").exists()
        rows = (home.kb / "tombstones.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(rows) == 4
    finally:
        home.docs.chmod(0o700)
        kb.close()
    assert (home.docs / "d1.md").exists()

    open_knowledge_base(home, clock).close()

    assert sorted(path.name for path in home.docs.iterdir()) == []


def test_a_same_size_change_to_a_document_is_caught(kb: KnowledgeBase, home: Home) -> None:
    made = bundle_proposed(kb)
    path = home.docs / "d1.md"
    path.write_bytes(path.read_bytes().replace("15 度だった".encode(), "16 度だった".encode()))
    before = state(kb, home)

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    assert state(kb, home) == before


def test_a_change_to_a_document_that_cannot_be_read_is_caught_by_its_size(
    kb: KnowledgeBase, home: Home
) -> None:
    bundle(kb)
    path = home.docs / "d2.md"
    first = path.read_bytes().split(b"\n", 1)[0]
    # 原文の本文が UTF-8 でないと、中身の指紋は取れない。指紋に入れた大きさで、変わったことに気づく
    path.write_bytes(first + b"\n\xff\xfe")
    assert number(propose(kb)) == 1
    made = proposal(kb)
    path.write_bytes(first + b"\n\xff\xfe\xfd")
    before = state(kb, home)

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    assert state(kb, home) == before


def test_execute_refuses_when_a_note_mentions_a_document_after_the_proposal(
    kb: KnowledgeBase, home: Home
) -> None:
    made = bundle_proposed(kb)
    assert kb.write_doc(CALLER, "ほかのまとめ", "原文は doc:d2\n").ok

    reply = kb.execute(ADMIN, 1, made.digest, "passkey:abc")

    assert reason(reply) == "rejected: still_cited"
    assert kb.store.tombstones() == []


def test_a_second_proposal_on_the_same_targets_is_changed_after_the_first(
    kb: KnowledgeBase,
) -> None:
    made = bundle_proposed(kb)
    assert number(propose(kb)) == 2
    assert proposal(kb, 2).digest == made.digest
    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok

    assert reason(kb.execute(ADMIN, 2, made.digest, "passkey:abc")) == "rejected: changed"


def test_execute_reports_what_purge_refuses_and_changes_nothing(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん")).ok
    # 手で直した 1 行目の取得元がそろっていない。主張は、そろえた URL を出所にしている
    fetched(kb, "https://EXAMPLE.com/weather/")
    cite(kb, 1, WEATHER)
    clock.now += 10 * DAY
    assert kb.sweep(ADMIN).ok
    made = proposal(kb)
    before = state(kb, home)

    reply = kb.execute(ADMIN, 1, made.digest, "passkey:abc")

    assert reason(reply) == "rejected: not_purgeable"
    assert "c1 が d1 を出所にしている" in reply.text
    assert state(kb, home) == before
    assert (kb.store.tombstones(), proposal(kb).state) == ([], "pending")


def test_a_replaced_procedure_does_not_hold_its_claims(kb: KnowledgeBase) -> None:
    bundle(kb)
    kb.ops.add_procedure(NewProcedure("天気を調べる", AT, (2,), None, "天気"), [], state="adopted")
    kb.ops.add_procedure(
        NewProcedure("天気を調べる", AT, (), None, "天気"), [], state="adopted", replaces=1
    )

    assert number(propose(kb, docs=())) == 1


def test_sweeps_skip_an_origin_with_an_odd_version(kb: KnowledgeBase, clock: FakeClock) -> None:
    fetched(kb, "https://example.com/a")
    kb.docs.create(
        kind="note", title="まとめ", origin="https://example.com/a", via="direct", at=AT, body="x\n"
    )
    fetched(kb, "https://example.com/b")
    fetched(kb, "https://example.com/b", at="")
    fetched(kb, "https://example.com/c")
    clock.now += 10 * DAY

    assert kb.sweep(ADMIN) == Reply(True, "提案 x1 を作った（原文 1 本）")
    assert proposal(kb).docs == (5,)


def test_the_number_of_a_document_deleted_while_running_is_not_reused(
    kb: KnowledgeBase,
) -> None:
    made = bundle_proposed(kb)
    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok

    assert kb.write_doc(CALLER, "まとめ", "本文\n").text.startswith("doc:d3 を置いた")


def test_inputs_at_the_limits_and_in_other_forms(kb: KnowledgeBase, home: Home) -> None:
    claims = [f"c{i}" for i in range(1, 61)]
    docs = [f"d{i}" for i in range(1, 41)]
    assert reason(kb.propose_disposal(CALLER, claims, docs, "理" * 500)) == "rejected: not_found"
    bundle(kb)

    reply = kb.propose_disposal(
        Caller("a" * 200), ["c3", "c2", "C2"], ["d2", "doc:d2", "DOC:D1"], WHY
    )

    size = sum((home.docs / name).stat().st_size for name in ("d1.md", "d2.md"))
    assert f"（主張 2 件・文書 2 本・文書の大きさの合計 {size:,} バイト）" in reply.text
    made = proposal(kb)
    assert (made.claims, made.docs, made.by) == ((2, 3), (1, 2), "a" * 120)


@pytest.mark.parametrize("tool", ["execute", "reject", "sweep", "sweep_candidates"])
def test_relkb_call_has_no_way_to_execute_or_sweep(
    tool: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["call", tool, "{}"]) == 1
    assert tool in capsys.readouterr().err


def test_a_bad_input_through_the_tool_is_recorded_with_the_reason(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["call", "propose_disposal", '{"claims": "c1", "reason": "誤登録"}']) == 1
    assert "rejected: bad_value" in capsys.readouterr().err
    kb = open_knowledge_base(home, FakeClock())
    try:
        call = kb.store.snapshot(with_calls=True).calls[-1]
        assert (call.tool, call.query, call.outcome) == ("propose_disposal", "誤登録", "bad_value")
    finally:
        kb.close()


def test_startup_keeps_a_leftover_file_that_is_not_the_deleted_document(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    bundle(kb)
    metas = [m for n in (1, 2) if (m := kb.docs.meta(n)) is not None]
    kb.store.purge([2, 3], metas, at=AT, proposal=1, reason=WHY)
    kb.close()
    other = home.docs / "d2.md"
    other.write_text(
        other.read_text(encoding="utf-8").replace(WEATHER, "https://example.com/other"),
        encoding="utf-8",
    )
    capsys.readouterr()

    kb = open_knowledge_base(home, clock)
    try:
        err = capsys.readouterr().err
        assert "d2 は消した文書と取得元か入り方が違うので消さなかった" in err
        assert other.exists() and not (home.docs / "d1.md").exists()
        # 残したファイルは、消した番号のままなので表に載せない（読めない）
        assert (kb.docs.meta(2), kb.docs.by_origin("https://example.com/other")) == (None, [])
    finally:
        kb.close()


@pytest.mark.parametrize("staged", [False, True])
def test_startup_commits_a_copy_deleted_before_its_commit(
    home: Home, clock: FakeClock, staged: bool
) -> None:
    kb = open_knowledge_base(home, clock)
    bundle(kb)
    metas = [m for n in (1, 2) if (m := kb.docs.meta(n)) is not None]
    kb.store.purge([2, 3], metas, at=AT, proposal=1, reason=WHY)
    kb.docs.delete([1, 2])
    kb.close()
    # 写しを消したところで落ちた（staged なら、削除を索引に入れたところで落ちた）
    if staged:
        git(home.kb, "rm", "-q", "docs/d1.md")
    else:
        (home.kb / "docs" / "d1.md").unlink()

    open_knowledge_base(home, clock).close()

    assert git(home.kb, "ls-files", "docs") == ""
    assert git(home.kb, "status", "--porcelain", "--", "docs") == ""
    assert git(home.kb, "log", "-1", "--format=%s") == "startup dispose"


def test_claims_alone_are_proposed_while_a_note_is_unreadable(
    home: Home, kb: KnowledgeBase
) -> None:
    bundle(kb)
    assert kb.remember(CALLER, fact("東京は雨")).ok
    assert kb.retire(CALLER, "c4", "誤登録", was_wrong=True).ok
    path = home.docs / "d1.md"
    path.write_bytes(path.read_bytes().split(b"\n", 1)[0] + b"\n\xff\xfe")

    # 文書を消さない提案は、まとめの本文を見ない
    assert number(propose(kb, ("c4",), ())) == 1
    assert reason(propose(kb, ("c2",), ("d2",))) == "rejected: unreadable_note"


def test_a_file_gone_after_the_proposal_is_refused_as_changed(
    kb: KnowledgeBase, home: Home
) -> None:
    made = bundle_proposed(kb)
    (home.docs / "d2.md").unlink()

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    assert (kb.store.tombstones(), proposal(kb).state) == ([], "pending")


def test_a_document_whose_file_is_gone_counts_as_no_bytes(kb: KnowledgeBase, home: Home) -> None:
    bundle(kb)
    (home.docs / "d2.md").unlink()

    reply = propose(kb)

    size = (home.docs / "d1.md").stat().st_size
    assert f"文書 2 本・文書の大きさの合計 {size:,} バイト" in reply.text


def test_a_claim_cited_again_after_the_proposal_is_refused_as_changed(
    kb: KnowledgeBase, home: Home
) -> None:
    made = bundle_proposed(kb)
    cite(kb, 2, "docs/handbook.md")
    before = state(kb, home)

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    assert state(kb, home) == before


def test_execute_checks_again_that_a_bundle_cites_its_documents(
    kb: KnowledgeBase, home: Home
) -> None:
    bundle(kb)
    found = {c.id: c for c in kb.store.snapshot(with_calls=False).claims}
    # 提案の検査を通さずに、束の主張（c2）が引いていないまとめ（d1）を入れた提案を置く
    digest = _fingerprint((2,), found, (1,), kb.docs)
    loose = NewProposal(AT, "2026-12-02T12:00:00Z", "test", "bundle", WHY, (2,), (1,), digest)
    assert kb.store.add_proposal(loose, None) == 1
    before = state(kb, home)

    reply = kb.execute(ADMIN, 1, digest, "passkey:abc")

    assert reason(reply) == "rejected: not_in_bundle"
    assert state(kb, home) == before


def test_a_decided_proposal_says_how_it_was_decided(kb: KnowledgeBase) -> None:
    made = bundle_proposed(kb)
    assert number(propose(kb)) == 2
    assert kb.reject(ADMIN, 2, "passkey:abc").ok
    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok

    executed, rejected = kb.reject(ADMIN, 1, "passkey:abc"), kb.reject(ADMIN, 2, "passkey:abc")

    assert reason(executed) == reason(rejected) == "rejected: already_decided"
    assert f"x1 は {AT} に実行した" in executed.text
    assert f"x2 は {AT} に却下した" in rejected.text


def test_startup_cleans_up_a_file_after_a_number_whose_file_is_gone(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    bundle(kb)
    metas = [m for n in (1, 2) if (m := kb.docs.meta(n)) is not None]
    kb.store.purge([2, 3], metas, at=AT, proposal=1, reason=WHY)
    # d1 はファイルも写しも消してコミットまで済み、d2 のファイルを消す前に落ちた
    kb.docs.delete([1])
    kb.close()
    assert KbFolder(home.kb).drop_docs([1], "dispose x1") is None
    capsys.readouterr()

    open_knowledge_base(home, clock).close()

    assert "消した文書のファイルが 1 本・写しが 0 本残っていたので消した" in capsys.readouterr().err
    assert sorted(path.name for path in home.docs.iterdir()) == []


def test_startup_goes_on_when_a_leftover_file_cannot_be_deleted(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    bundle(kb)
    metas = [m for n in (1, 2) if (m := kb.docs.meta(n)) is not None]
    kb.store.purge([2, 3], metas, at=AT, proposal=1, reason=WHY)
    kb.close()
    capsys.readouterr()
    home.docs.chmod(0o500)
    try:
        kb = open_knowledge_base(home, clock)
        try:
            err = capsys.readouterr().err
            assert "消した文書のファイルを消せなかった（次の起動で消す）: " in err
            assert "None" not in err
            # 消せなかったファイルも、表には載せない
            assert (kb.docs.meta(1), kb.docs.meta(2)) == (None, None)
        finally:
            kb.close()
    finally:
        home.docs.chmod(0o700)
    assert (home.docs / "d2.md").exists()


def test_an_original_without_an_origin_does_not_stop_sweeps(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    # 1 行目を手で直すと、取得元の無い原文もありうる
    kb.docs.create(kind="source", title="資料", origin="", via="given", at=AT, body="本文\n")
    page = fetched(kb, "https://example.com/a")
    clock.now += 8 * DAY

    assert candidates(kb) == [page]


def test_startup_tells_when_a_leftover_copy_cannot_be_deleted(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    kb = open_knowledge_base(home, clock)
    bundle(kb)
    metas = [m for n in (1, 2) if (m := kb.docs.meta(n)) is not None]
    kb.store.purge([2, 3], metas, at=AT, proposal=1, reason=WHY)
    kb.close()
    capsys.readouterr()
    copies = home.kb / "docs"
    copies.chmod(0o500)
    try:
        open_knowledge_base(home, clock).close()
    finally:
        copies.chmod(0o700)

    err = capsys.readouterr().err
    # ファイルは消せて、写しは消せなかった（次の起動で消す）
    assert "消した文書のファイルが 2 本・写しが 0 本残っていたので消した" in err
    assert "まとめの写しを消せなかった（次の起動で消す）: " in err
    assert (copies / "d1.md").exists()
    assert sorted(path.name for path in home.docs.iterdir()) == []


def shown(kb: KnowledgeBase, n: int = 1) -> ProposalView:
    found = kb.proposals.one(n)
    assert found is not None
    return found


def test_kept_items_and_what_they_cite_are_not_deleted(kb: KnowledgeBase, home: Home) -> None:
    made = bundle_proposed(kb)
    recorded = len(calls(kb))

    # c3 は doc:d1 を出所にしているので、c3 を残すと d1 も残る
    assert kb.keep(1, [3], [], keep=True) == Reply(True, "提案 x1 の残すものを選び直した")

    view = shown(kb)
    assert (view.chosen.claims, view.chosen.docs, dict(view.chosen.held)) == (
        (2,),
        (2,),
        {"d1": "d1 は c3 から引かれている"},
    )
    # 人が見る指紋は消すものだけの指紋で、提案の全部の指紋は変わらない
    found = {claim.id: claim for claim in kb.store.claims([2])}
    assert view.digest == _fingerprint((2,), found, (2,), kb.docs) != made.digest
    assert (view.whole, view.changed) == (made.digest, False)
    assert view.size == (home.docs / "d2.md").stat().st_size
    # 選び直しは、知識を変えず、呼び出しの記録にも残さない
    assert (proposal(kb).kept_claims, proposal(kb).kept_docs) == ((3,), ())
    assert len(calls(kb)) == recorded

    reply = kb.execute(ADMIN, 1, view.digest, "passkey:abc")

    assert reply == Reply(
        True,
        "提案 x1 を実行した（主張 1 件・文書 1 本を消し、痕跡を残した）\n"
        "残した: 主張 1 件・文書 1 本",
    )
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1, 3]
    assert [(t.kind, t.id) for t in kb.store.tombstones()] == [("claim", 2), ("doc", 2)]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md"]
    assert kb.docs.meta(1) is not None and kb.docs.meta(2) is None
    assert (home.kb / "docs" / "d1.md").exists()
    # 提案には人が残すにしたものだけを、呼び出しの記録には依存で残したものも含めて残す
    done = proposal(kb)
    assert (done.state, done.kept_claims, done.kept_docs) == ("executed", (3,), ())
    (call,) = [c for c in calls(kb) if c.client == "admin"]
    assert (call.tool, call.query, call.outcome) == (
        "execute_proposal",
        "x1 残した: 主張 1 件・文書 1 本（c3、d1）",
        "ok",
    )


def test_a_kept_note_keeps_the_documents_its_body_names(kb: KnowledgeBase, home: Home) -> None:
    bundle(kb)
    assert kb.edit_doc(CALLER, "doc:d1", "原文は doc:d2\n", append=True).ok
    assert number(propose(kb)) == 1

    assert kb.keep(1, [], [1], keep=True).ok

    view = shown(kb)
    assert (view.chosen.claims, view.chosen.docs, dict(view.chosen.held)) == (
        (2, 3),
        (),
        {"d2": "d2 は まとめ d1 から引かれている"},
    )
    assert view.size == 0
    assert kb.execute(ADMIN, 1, view.digest, "passkey:abc").ok
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md", "d2.md"]


def test_what_a_kept_claim_points_to_is_kept_and_so_is_what_that_cites(
    kb: KnowledgeBase, home: Home
) -> None:
    original(kb, WEATHER, PAGE)
    page = {"locator": WEATHER, "quote": "東京の天気は晴れ。最高気温は 15 度"}
    assert kb.remember(CALLER, fact("東京の天気は晴れ", sources=[page])).ok
    basis = {"claim": "c1", "effect": "天気の見立てに効いた"}
    assert kb.remember(CALLER, fact("東京は傘が要らない", kind="inference", based_on=[basis])).ok
    for claim in ("c2", "c1"):
        assert kb.retire(CALLER, claim, "誤登録", was_wrong=True).ok
    assert number(propose(kb, ("c1", "c2"), ("d1",))) == 1
    before = state(kb, home)

    # c2 を残すと、根拠の c1 が残り、c1 が出所にしている d1 も残る（消すものが無くなる）
    assert kb.keep(1, [2], [], keep=True).ok

    view = shown(kb)
    assert (view.chosen.claims, view.chosen.docs, dict(view.chosen.held)) == (
        (),
        (),
        {"c1": "c1 を c2 が根拠にしている", "d1": "d1 は c1 から引かれている"},
    )
    reply = kb.execute(ADMIN, 1, view.digest, "passkey:abc")
    assert reason(reply) == "rejected: nothing_selected"
    assert state(kb, home) == before
    assert proposal(kb).state == "pending"


def test_a_claim_replaced_by_a_kept_claim_is_kept(kb: KnowledgeBase) -> None:
    assert kb.remember(CALLER, fact("東京の最高気温は 15 度")).ok
    newer = fact(
        "東京の最高気温は 16 度",
        replaces="c1",
        replace_reason="測り直した",
        valid_from="2026-11-25",
    )
    assert kb.remember(CALLER, newer).ok
    assert kb.retire(CALLER, "c2", "誤登録", was_wrong=True).ok
    assert number(propose(kb, ("c1", "c2"), ())) == 1

    assert kb.keep(1, [2], [], keep=True).ok

    assert dict(shown(kb).chosen.held) == {"c1": "c1 を c2 が置き換えた"}
    # 置き換えた側だけを消すのはできる
    assert kb.keep(1, None, (), keep=False).ok
    # 置き換え元も一緒に消すなら、置き換えの知らせは出ない
    assert shown(kb).replaced == ()
    assert kb.keep(1, [1], [], keep=True).ok
    view = shown(kb)
    assert (view.chosen.claims, dict(view.chosen.held)) == ((2,), {})
    # 置き換え元を残すと、実際に消す束の外になるので、知らせが出る
    assert view.replaced == (
        "c2 は c1 を置き換えた。消すと c1 は閉じたまま残り、置き換え先は無くなる",
    )
    assert kb.execute(ADMIN, 1, view.digest, "passkey:abc").ok
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]


def test_reselecting_after_the_screen_was_shown_is_refused_as_changed(
    kb: KnowledgeBase, home: Home
) -> None:
    made = bundle_proposed(kb)
    before = state(kb, home)

    # 全部消すの画面で署名したあとに、d2 を残すにした
    assert kb.keep(1, [], [2], keep=True).ok
    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"
    # d2 を残す画面で署名したあとに、消すに戻した（見ていないものは消えない）
    narrowed = shown(kb).digest
    assert kb.keep(1, [], [2], keep=False).ok
    assert reason(kb.execute(ADMIN, 1, narrowed, "passkey:abc")) == "rejected: changed"
    assert state(kb, home) == before
    assert proposal(kb).state == "pending"

    # 全部消すに戻せば、指紋も結果も、選べなかった版と同じ
    assert shown(kb).digest == made.digest
    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc") == Reply(
        True, "提案 x1 を実行した（主張 2 件・文書 2 本を消し、痕跡を残した）"
    )
    assert [c.id for c in kb.store.snapshot(with_calls=False).claims] == [1]
    assert sorted(path.name for path in home.docs.iterdir()) == []
    done = proposal(kb)
    assert (done.state, done.kept_claims, done.kept_docs) == ("executed", (), ())
    assert [c.query for c in calls(kb) if c.outcome == "ok" and c.client == "admin"] == ["x1"]


def test_only_what_an_open_proposal_holds_can_be_kept(kb: KnowledgeBase, clock: FakeClock) -> None:
    bundle_proposed(kb)
    recorded = len(calls(kb))

    reply = kb.keep(1, [1, 2], [9], keep=True)

    assert reason(reply) == "rejected: not_in_proposal"
    assert "c1、d9 は x1 に無い" in reply.text
    # 1 つでも提案に無ければ、どれも残すにしない
    assert (proposal(kb).kept_claims, proposal(kb).kept_docs) == ((), ())
    assert reason(kb.keep(1, [], [3], keep=False)) == "rejected: not_in_proposal"
    assert reason(kb.keep(9, [2], [], keep=True)) == "rejected: not_found"
    assert number(propose(kb, ("c3",), ())) == 2
    assert kb.reject(ADMIN, 2, "passkey:abc").ok
    assert reason(kb.keep(2, [3], [], keep=True)) == "rejected: already_decided"
    assert proposal(kb, 2).kept_claims == ()
    # 期限ちょうどまでは選び直せて、過ぎたら選び直せない
    clock.now += 7 * DAY
    assert kb.keep(1, [2], [], keep=True).ok
    clock.now += timedelta(seconds=1)
    assert reason(kb.keep(1, [3], [], keep=True)) == "rejected: expired"
    assert reason(kb.keep(1, None, (), keep=False)) == "rejected: expired"
    assert proposal(kb).kept_claims == (2,)
    # 断った選び直しも、呼び出しの記録には残さない（残るのは提案と却下の 2 件）
    assert [c.tool for c in calls(kb)[recorded:]] == ["propose_disposal", "reject_proposal"]


def test_everything_can_be_kept_or_dropped_at_once(kb: KnowledgeBase, home: Home) -> None:
    made = bundle_proposed(kb)
    before = state(kb, home)

    assert kb.keep(1, None, (), keep=True).ok

    assert (proposal(kb).kept_claims, proposal(kb).kept_docs) == ((2, 3), (1, 2))
    view = shown(kb)
    assert (view.chosen.claims, view.chosen.docs, dict(view.chosen.held), view.size) == (
        (),
        (),
        {},
        0,
    )
    assert view.digest != made.digest
    assert reason(kb.execute(ADMIN, 1, view.digest, "passkey:abc")) == "rejected: nothing_selected"
    assert state(kb, home) == before
    # 1 つずつ消すに戻せる
    assert kb.keep(1, [2], [2], keep=False).ok
    assert (proposal(kb).kept_claims, proposal(kb).kept_docs) == ((3,), (1,))
    assert kb.keep(1, None, (), keep=False).ok
    assert (proposal(kb).kept_claims, proposal(kb).kept_docs) == ((), ())
    assert shown(kb).digest == made.digest


def test_a_rejection_records_what_was_kept(kb: KnowledgeBase) -> None:
    bundle_proposed(kb)
    assert kb.keep(1, [3], [2], keep=True).ok

    assert kb.reject(ADMIN, 1, "passkey:abc").ok

    (call,) = [c for c in calls(kb) if c.client == "admin"]
    assert (call.tool, call.query) == (
        "reject_proposal",
        "x1 残した: 主張 1 件・文書 1 本（c3、d2）",
    )
    done = proposal(kb)
    assert (done.state, done.kept_claims, done.kept_docs) == ("rejected", (3,), (2,))


def swept(kb: KnowledgeBase, clock: FakeClock, count: int = 3) -> None:
    """引かれていない原文を count 本置き、10 日後に掃除の提案 x1 を作る。"""
    for name in "abcdef"[:count]:
        fetched(kb, f"https://example.com/{name}")
    clock.now += 10 * DAY
    assert kb.sweep(ADMIN) == Reply(True, f"提案 x1 を作った（原文 {count} 本）")


def refreshed(kb: KnowledgeBase, url: str, body: str = "本文\n") -> None:
    """fetch_doc の refresh で取り直し、前と同じ中身が取れた（Web に出る段だけを飛ばす）。"""
    started = kb.fetch_doc.start(CALLER, url, refresh=True)
    assert isinstance(started, Fetching)
    reply = kb.fetch_doc.finish(started, Page(url, "ページ", body, "direct"))
    assert "原文の中身は変わっていない。確かめた日時を進めた" in reply.text


def test_originals_used_after_a_sweep_was_proposed_are_kept_and_the_rest_is_deleted(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん")).ok
    swept(kb, clock, count=6)
    assert kb.keep(1, [], [6], keep=True).ok
    seen = shown(kb).digest
    # 提案のあとで、d2 を同じ中身で取り直し、d3 を読み、d4 を主張が引いた。人が残すにした d6 も読んだ
    refreshed(kb, "https://example.com/b")
    assert kb.read_doc(CALLER, "d3").ok and kb.read_doc(CALLER, "d6").ok
    cite(kb, 1, "https://example.com/d")

    view = shown(kb)

    # 中身は変わっていないので、残りの d1・d5 を消せる。残すものには番号と理由が付く
    assert (view.changed, view.chosen.docs) == (False, (1, 5))
    assert dict(view.chosen.held) == {
        f"d{n}": f"d{n} は提案のあとで使われた（読まれた・取り直された・引かれたのどれか）"
        for n in (2, 3, 4)
    }
    # 使われる前の画面での署名では、何も消さない
    assert reason(kb.execute(ADMIN, 1, seen, "passkey:abc")) == "rejected: changed"
    assert len(list(home.docs.iterdir())) == 6

    assert kb.execute(ADMIN, 1, view.digest, "passkey:abc") == Reply(
        True,
        "提案 x1 を実行した（主張 0 件・文書 2 本を消し、痕跡を残した）\n"
        "残した: 主張 0 件・文書 4 本",
    )
    assert sorted(path.name for path in home.docs.iterdir()) == ["d2.md", "d3.md", "d4.md", "d6.md"]
    assert [(t.kind, t.id) for t in kb.store.tombstones()] == [("doc", 1), ("doc", 5)]
    done = [c.query for c in calls(kb) if c.tool == "execute_proposal" and c.outcome == "ok"]
    assert done == ["x1 残した: 主張 0 件・文書 4 本（d2、d3、d4、d6）"]
    # 自動で残ったものは、人が残すにしたのではないので、次の掃除では「消す」で入る（引かれた d4 は候補でない）
    assert proposal(kb).kept_docs == (6,)
    clock.now += 10 * DAY
    assert kb.sweep(ADMIN).ok
    assert shown(kb, 2).chosen == Selection(docs=(2, 3))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("本文\n", "本分\n"),
        ('"title": "ページ"', '"title": "ページ 2"'),
        # 文字として書けない符号（片割れのサロゲート）でも、落ちずに気づく
        ('"title": "ページ"', '"title": "\\ud83d"'),
        ("https://example.com/a", "https://example.com/z"),
        ('"via": "direct"', '"via": "reader"'),
        ('"created_at": "2026-11-25', '"created_at": "2026-11-24'),
        ('"rev": 1', '"rev": 2'),
    ],
)
def test_a_sweep_is_refused_when_an_original_changed_on_disk(
    home: Home, clock: FakeClock, old: str, new: str
) -> None:
    kb = open_knowledge_base(home, clock)
    swept(kb, clock)
    digest = shown(kb).digest
    path = home.docs / "d1.md"
    path.write_text(path.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")

    # 動いているあいだも、起動し直したあとも、気づく
    for _ in range(2):
        assert shown(kb).changed is True
        assert reason(kb.execute(ADMIN, 1, digest, "passkey:abc")) == "rejected: changed"
        assert len(list(home.docs.iterdir())) == 3
        kb.close()
        kb = open_knowledge_base(home, clock)
    kb.close()


def test_refreshing_an_original_placed_before_versions_does_not_stop_a_sweep(
    home: Home, clock: FakeClock
) -> None:
    kb = open_knowledge_base(home, clock)
    fetched(kb, "https://example.com/a")
    kb.close()
    # 版の欄を持つ前に置いたファイル。取り直すと欄が書き足され、中身が同じでも大きさが変わる
    path = home.docs / "d1.md"
    path.write_text(path.read_text(encoding="utf-8").replace(', "rev": 1', ""), encoding="utf-8")
    size = path.stat().st_size
    kb = open_knowledge_base(home, clock)
    try:
        clock.now += 10 * DAY
        assert kb.sweep(ADMIN).ok
        refreshed(kb, "https://example.com/a")
        assert path.stat().st_size > size
        assert shown(kb).changed is False
    finally:
        kb.close()


def test_refreshing_an_original_with_the_same_contents_does_not_stop_a_bundle(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    made = bundle_proposed(kb)
    clock.now += timedelta(hours=1)
    refreshed(kb, WEATHER, PAGE)

    assert kb.execute(ADMIN, 1, made.digest, "passkey:abc").ok
    assert sorted(home.docs.iterdir()) == []


@pytest.mark.parametrize(
    ("broken", "later"),
    [
        # 1 行目が読めない。大きさが同じでも、ファイルの中身で気づく
        (b"broken\n15", b"broken\n16"),
        # 文字として読めない。大きさで気づく
        (b"\xff", b"\xff\xff"),
    ],
)
def test_a_change_in_an_original_that_broke_while_running_is_caught(
    kb: KnowledgeBase, home: Home, broken: bytes, later: bytes
) -> None:
    bundle(kb)
    path = home.docs / "d2.md"
    path.write_bytes(broken)
    assert number(propose(kb)) == 1
    assert shown(kb).changed is False
    made = proposal(kb)
    path.write_bytes(later)

    assert reason(kb.execute(ADMIN, 1, made.digest, "passkey:abc")) == "rejected: changed"


def test_a_sweep_opens_but_is_not_executed_while_a_note_is_unreadable(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    swept(kb, clock)
    assert kb.write_doc(CALLER, "まとめ", "関係の無い本文\n").ok
    path = home.docs / "d4.md"
    path.write_bytes(path.read_bytes().split(b"\n", 1)[0] + b"\n\xff\xfe")

    view = shown(kb)

    assert view.chosen.docs == (1, 2, 3)
    reply = kb.execute(ADMIN, 1, view.digest, "passkey:abc")
    assert reason(reply) == "rejected: unreadable_note"
    assert kb.store.tombstones() == []


def resweep(kb: KnowledgeBase, clock: FakeClock) -> Proposal:
    """前の提案の期限が切れてから、掃除の提案を作り直す。"""
    clock.now += 8 * DAY
    assert kb.sweep(ADMIN).ok
    return kb.store.proposals()[-1]


def test_what_a_person_kept_starts_as_kept_in_the_next_sweeps(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    swept(kb, clock)
    assert proposal(kb).carried_docs == ()
    assert kb.keep(1, [], [1, 3], keep=True).ok
    clock.now += 8 * DAY

    # 承認しないまま期限が切れたあとに作り直しても、残すにしたものは初めから残す
    assert kb.sweep(ADMIN) == Reply(
        True,
        "提案 x2 を作った（原文 3 本）\nうち 2 本は、前の提案で「残す」にしたので、初めから「残す」にした",
    )
    second = proposal(kb, 2)
    assert (second.docs, second.carried_docs, second.kept_docs) == ((1, 2, 3), (1, 3), (1, 3))
    view = shown(kb, 2)
    assert (view.chosen.docs, dict(view.chosen.held)) == ((2,), {})
    # 人が署名して「残す」から外した d3 は、次の掃除で「残す」に戻さない。却下しても、外したことは残る
    assert kb.keep(2, [], [3], keep=False).ok
    assert kb.reject(ADMIN, 2, "passkey:abc").ok
    third = resweep(kb, clock)
    assert (third.docs, third.carried_docs, third.kept_docs) == ((1, 2, 3), (1,), (1,))
    # 実行したあとの掃除にも引き継ぐ
    view = shown(kb, 3)
    assert kb.execute(ADMIN, 3, view.digest, "passkey:abc").ok
    assert sorted(path.name for path in home.docs.iterdir()) == ["d1.md"]
    fourth = resweep(kb, clock)
    assert (fourth.docs, fourth.kept_docs) == ((1,), (1,))


def test_what_a_person_kept_is_remembered_while_it_is_not_in_a_sweep(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    swept(kb, clock)
    assert kb.keep(1, [], [1], keep=True).ok
    # 作り直すときに d1 が候補でない（読まれたばかり）と、x2 には入らない
    clock.now += 8 * DAY
    assert kb.read_doc(CALLER, "d1").ok
    assert kb.sweep(ADMIN) == Reply(True, "提案 x2 を作った（原文 2 本）")

    third = resweep(kb, clock)

    assert (third.docs, third.kept_docs) == ((1, 2, 3), (1,))


def test_a_sweep_made_before_keeps_were_carried_does_not_undo_them(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    swept(kb, clock)
    first = proposal(kb)
    assert kb.keep(1, [], [1], keep=True).ok
    # 前の版が作り直した提案は、何も引き継いでいない。d1 が入っていないのは、人が外したからではない
    again = NewProposal(
        first.created_at, first.expires_at, "admin", "sweep", "掃除", (), (1, 2, 3), first.digest
    )
    assert kb.store.add_proposal(again, None) == 2
    assert kb.keep(2, [], [2], keep=True).ok

    assert resweep(kb, clock).kept_docs == (1, 2)


def test_an_original_kept_in_a_bundle_starts_as_kept_in_a_sweep(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    bundle_proposed(kb)
    # c2 を残すと、c2 が引く d2 も残る（人が選んだのは c2 だけ）
    assert kb.keep(1, [2], [], keep=True).ok
    assert kb.execute(ADMIN, 1, shown(kb).digest, "passkey:abc").ok
    assert sorted(path.name for path in home.docs.iterdir()) == ["d2.md"]
    assert number(propose(kb, ("c2",), ("d2",))) == 2
    # 今度は、c2 だけを消して d2 は残すと、人が選んだ
    assert kb.keep(2, [], [2], keep=True).ok
    assert kb.execute(ADMIN, 2, shown(kb, 2).digest, "passkey:abc").ok

    assert resweep(kb, clock).kept_docs == (2,)


def test_what_a_kept_claim_held_is_not_taken_as_kept_by_a_person(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    bundle_proposed(kb)
    assert kb.keep(1, [2], [], keep=True).ok
    assert kb.execute(ADMIN, 1, shown(kb).digest, "passkey:abc").ok
    assert number(propose(kb, ("c2",), ())) == 2
    assert kb.execute(ADMIN, 2, shown(kb, 2).digest, "passkey:abc").ok

    made = resweep(kb, clock)

    assert (made.docs, made.kept_docs) == ((2,), ())
