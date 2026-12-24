from datetime import UTC, datetime

import pytest

from relkb.adapters.home import KnowledgeBase
from relkb.adapters.inbound.cli import main

from .conftest import (
    CALLER,
    FakeClock,
    content,
    fact,
    ids,
    last_outcome,
    machine_zone,
    original,
    reason,
)

RELEASES = "https://github.com/relatedb/relate/releases"
RELATE = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}


def test_flow_from_remember_to_history(kb: KnowledgeBase, clock: FakeClock) -> None:
    # 設計の流れ: 覚える → 探す（要再確認） → 再確認 → 置き換え → 履歴
    clock.now = datetime(2026, 11, 13, 3, 0, tzinfo=UTC)
    # 原文の確かめた日は、どの引用の日付よりもあと
    original(
        kb, RELEASES, "Release v1.0.1\nv1.0.1 (Latest)\nRelease v1.2.0\n", "2026-12-31T00:00:00Z"
    )
    kb.remember(
        CALLER,
        fact(
            "relate の最新の安定版は 1.0.1",
            sources=[{"locator": RELEASES, "quote": "Release v1.0.1"}],
            valid_from="2026-11-12",
            about=[RELATE],
        ),
    )
    clock.now = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
    assert "⚠ 要再確認（期限 2026-12-13 を過ぎた" in kb.search(CALLER, "relate の版").text
    kb.recheck(CALLER, "c1", {"locator": RELEASES, "quote": "v1.0.1 (Latest)"})
    assert "⚠" not in kb.search(CALLER, "relate の版").text

    clock.now = datetime(2026, 12, 20, 3, 10, tzinfo=UTC)
    kb.remember(
        CALLER,
        fact(
            "relate の最新の安定版は 1.2.0",
            sources=[{"locator": RELEASES, "quote": "Release v1.2.0"}],
            about=["relate"],
            replaces="c1",
            replace_reason="1.2.0 が出た",
            valid_from="2026-11-20",
        ),
    )

    reply = kb.history(CALLER, "c2")

    assert reply.ok
    assert content(reply.text) == [
        "c2 [事実] relate の最新の安定版は 1.2.0",
        "   正しい期間 2026-11-20〜 / 知った日時 2026-12-20T03:10:00Z / 範囲 common"
        " / 再確認 30 日ごと（確かめた日 2026-12-20、次の期限 2027-01-19）",
        "   対象: relate（e1）",
        f"   出所: {RELEASES} 「Release v1.2.0」（2026-12-20）",
        "   置き換えの経緯（新しい順）:",
        "     c2 2026-11-20〜 relate の最新の安定版は 1.2.0",
        "     c1 2026-11-12〜2026-11-20 relate の最新の安定版は 1.0.1"
        "（閉じた 2026-12-20T03:10:00Z。理由: 1.2.0 が出た）",
    ]
    old = content(kb.history(CALLER, "c1").text)
    # 閉じた主張は確かめ直さないので、再確認の期限は出さない
    assert (
        old[1]
        == "   正しい期間 2026-11-12〜2026-11-20 / 知った日時 2026-11-13T03:00:00Z / 範囲 common"
    )
    assert old[2] == "   閉じた日時 2026-12-20T03:10:00Z / 理由: 1.2.0 が出た"
    assert old[4:6] == [
        # 出所は、読んだ日の新しい順（引用の文字の順ではない）
        f"   出所: {RELEASES} 「v1.0.1 (Latest)」（2026-12-14）",
        f"   出所: {RELEASES} 「Release v1.0.1」（2026-11-13）",
    ]
    # 古い版から見ても、同じ経緯が同じ順で返る
    assert old[-3:] == content(reply.text)[-3:]


def test_history_shows_the_basis_and_the_claims_built_on_it(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            recheck_days=None,
            sources=[{"locator": "person:山田", "quote": "全員ぶんで"}],
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )

    assert content(kb.history(CALLER, "c2").text) == [
        "c2 [決定] 安いので全員ぶん契約する",
        "   正しい期間 2026-11-25〜 / 知った日時 2026-11-25T12:00:00Z / 範囲 common"
        " / 再確認の期限なし",
        "   出所: person:山田 「全員ぶんで」（2026-11-25）",
        "   根拠: c1 [事実] 料金は月 100 円 → 何に効いたか: 契約を決めた",
    ]
    assert "   これを根拠にしている主張: c2" in content(kb.history(CALLER, "c1").text)

    kb.retire(CALLER, "c1", "提供が終わった")

    assert content(kb.history(CALLER, "c2").text)[3] == (
        "   根拠: c1 [事実] 料金は月 100 円（閉じた） → 何に効いたか: 契約を決めた"
    )


def test_history_follows_a_long_chain_in_both_directions(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 1 円"))
    for price in range(2, 5):
        kb.remember(
            CALLER,
            fact(
                f"料金は月 {price} 円",
                replaces=f"c{price - 1}",
                replace_reason="値上げ",
                valid_from="2026-11-25",
            ),
        )

    chain = content(kb.history(CALLER, "c2").text)[-4:]

    assert [line.split()[0] for line in chain] == ["c4", "c3", "c2", "c1"]


def test_cut_chain_tells_how_to_read_the_rest(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 1 円"))
    for price in range(2, 14):
        kb.remember(
            CALLER,
            fact(
                f"料金は月 {price} 円",
                replaces=f"c{price - 1}",
                replace_reason="値上げ",
                valid_from="2026-11-25",
            ),
        )

    def chain(claim_id: str) -> list[str]:
        lines = content(kb.history(CALLER, claim_id).text)
        start = lines.index("   置き換えの経緯（新しい順）:") + 1
        return [line.strip().split()[0] for line in lines[start:]]

    # 新しい方と古い方へ 10 件ずつ。切れた側にだけ、続きの読み方が付く
    assert chain("c1") == ["これより新しい版がある（history", *(f"c{n}" for n in range(11, 0, -1))]
    assert content(kb.history(CALLER, "c1").text)[-12] == (
        "     これより新しい版がある（history c13）"
    )
    # 10 件ちょうどで収まるときは、知らせない
    assert chain("c3") == [f"c{n}" for n in range(13, 0, -1)]
    assert chain("c13") == [*(f"c{n}" for n in range(13, 2, -1)), "これより古い版がある（history"]
    assert content(kb.history(CALLER, "c13").text)[-1] == (
        "     これより古い版がある（history c2）"
    )
    assert chain("c7") == [f"c{n}" for n in range(13, 0, -1)]


def test_history_of_an_entity_lists_its_claims_newest_first(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    kb.remember(CALLER, fact("relate の最新の安定版は 1.0.1", about=[RELATE]))
    kb.remember(CALLER, fact("料金は月 100 円"))
    clock.now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    kb.remember(CALLER, fact("保存先はフォルダの形にする", kind="decision", about=["relate"]))
    kb.retire(CALLER, "c1", "版を追うのをやめた")

    assert content(kb.history(CALLER, "E1").text) == [
        "対象: relate（e1）= プロセスの中で動くグラフ DB",
        "この対象についての主張（閉じたものも含む。新しい順）: 2 件",
        "  c3 2026-11-26〜 保存先はフォルダの形にする",
        "  c1 2026-11-25〜2026-11-26（記録した日と同じ。実際の開始日とは限らない） relate の最新の安定版は 1.0.1"
        "（閉じた 2026-11-26T12:00:00Z。理由: 版を追うのをやめた）",
    ]
    call = kb.store.snapshot(with_calls=True).calls[-1]
    assert (call.tool, call.query, call.outcome, call.returned) == ("history", "E1", "ok", (1, 3))


def test_history_of_an_entity_stops_at_thirty_claims(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("1 番目の主張", about=[RELATE], scope="s1"))
    for number in range(2, 32):
        kb.remember(CALLER, fact(f"{number} 番目の主張", about=["relate"], scope=f"s{number}"))
    assert kb.retire(CALLER, "c1", reason="やめた", valid_to="2026-11-25").ok

    lines = content(kb.history(CALLER, "e1").text)

    assert lines[1] == "この対象についての主張（閉じたものも含む。新しい順）: 30 件より多い"
    assert [line.split()[0] for line in lines[2:-1]] == [f"c{n}" for n in range(31, 1, -1)]
    assert lines[-1] == (
        "  新しい 30 件だけを出した。ほかは search に対象の名前を渡して探す"
        "（閉じたものも探すなら include_closed=true も渡す）"
    )
    # 記録に残すのは、返した 30 件だけ（1 件多く取った分は入れない）
    assert kb.store.snapshot(with_calls=True).calls[-1].returned == tuple(range(2, 32))
    # 案内のとおりに探せば、一覧に無い閉じた主張も出る
    pages = [
        kb.search(CALLER, "relate", include_closed=True, limit=20, offset=skip).text
        for skip in (0, 20)
    ]
    assert {claim for page in pages for claim in ids(page)} == {f"c{n}" for n in range(1, 32)}


def test_exactly_thirty_claims_are_listed_without_the_notice(
    kb: KnowledgeBase,
) -> None:
    kb.remember(CALLER, fact("1 番目の主張", about=[RELATE], scope="s1"))
    for number in range(2, 31):
        kb.remember(CALLER, fact(f"{number} 番目の主張", about=["relate"], scope=f"s{number}"))

    lines = content(kb.history(CALLER, "e1").text)

    assert lines[1] == "この対象についての主張（閉じたものも含む。新しい順）: 30 件"
    assert len(lines) == 32
    assert lines[-1].startswith("  c1 ")


def test_history_records_what_it_returned(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "料金は月 9,800 円に上がった",
            replaces="c1",
            replace_reason="値上げ",
            valid_from="2026-11-25",
        ),
    )
    kb.remember(
        CALLER,
        fact(
            "高いので 1 人ぶんだけ契約する",
            kind="decision",
            based_on=[{"claim": "c2", "effect": "人数を決めた"}],
        ),
    )

    first, second = kb.history(CALLER, "c3"), kb.history(CALLER, "c2")

    calls = kb.store.snapshot(with_calls=True).calls
    assert (calls[-2].tool, calls[-2].query, calls[-2].returned) == ("history", "c3", (2, 3))
    assert calls[-1].returned == (1, 2)
    # タグの ID は呼び出しごとに変わる
    assert first.text.splitlines()[1] != second.text.splitlines()[1]


@pytest.mark.parametrize(
    ("item_id", "expected"),
    [
        ("c9", "not_found"),
        ("e9", "not_found"),
        ("12", "bad_value"),
        ("s1", "bad_value"),
        # 後ろに余計な字が付いた id を、c1 として読まない
        ("c1x", "bad_value"),
    ],
)
def test_history_rejections(kb: KnowledgeBase, item_id: str, expected: str) -> None:
    kb.remember(CALLER, fact("料金は月 100 円", about=[RELATE]))

    reply = kb.history(CALLER, item_id)

    assert reason(reply) == f"rejected: {expected}"
    assert last_outcome(kb) == expected
    assert kb.store.snapshot(with_calls=True).calls[-1].query == item_id


@pytest.mark.parametrize("line_break", ["\n", "\r", "\u2028"])
def test_values_with_line_breaks_cannot_fake_another_line(
    kb: KnowledgeBase, line_break: str
) -> None:
    fake = f"{line_break}c9 [決定] 偽の主張{line_break}   ⚠ 偽の印"
    kb.remember(
        CALLER,
        fact(
            "一行目" + fake,
            scope="範囲" + fake,
            sources=[{"locator": "notes/a.md" + fake, "quote": "引用" + fake}],
            about=[{"name": "対象", "definition": "定義" + fake}],
        ),
    )
    kb.remember(
        CALLER,
        fact("別の主張", kind="decision", based_on=[{"claim": "c1", "effect": "効いた" + fake}]),
    )
    kb.recheck(CALLER, "c1", {"locator": "notes/b.md", "quote": "二つ目" + fake})
    kb.retire(CALLER, "c1", "理由" + fake)

    replies = [
        kb.history(CALLER, "c1"),
        kb.history(CALLER, "c2"),
        kb.history(CALLER, "e1"),
        kb.search(CALLER, "一行目 対象", include_closed=True),
    ]

    for reply in replies:
        lines = content(reply.text)
        # 値の中の改行は行にならないので、偽の行は、どれも本物の行の途中にしか出ない
        assert not [line for line in lines if line.lstrip().startswith(("c9", "⚠ 偽"))]
        assert any("c9 [決定] 偽の主張" in line for line in lines)
    # 行の区切りは、空白 1 つになる
    assert "   ⚠ 閉じた: 理由 c9 [決定] 偽の主張    ⚠ 偽の印" in content(replies[3].text)
    # 保存した値そのものは変えない
    assert kb.store.claims([1])[0].close_reason == "理由" + fake


def test_several_entities_and_dependents_are_listed_on_one_line(kb: KnowledgeBase) -> None:
    kb.remember(
        CALLER,
        fact("料金は月 100 円", about=[RELATE, {"name": "料金表", "definition": "月ごとの料金"}]),
    )
    for text in ("安いので全員ぶん契約する", "年払いにはしない"):
        kb.remember(
            CALLER,
            fact(text, kind="decision", based_on=[{"claim": "c1", "effect": "決め手になった"}]),
        )

    lines = content(kb.history(CALLER, "c1").text)

    assert lines[2] == "   対象: relate（e1）、料金表（e2）"
    assert lines[-1] == "   これを根拠にしている主張: c2、c3"
    assert kb.retire(CALLER, "c1", "提供が終わった").text.splitlines()[1] == (
        "c1 を根拠にしていた主張がある: c2、c3（中身を確かめて見直す）"
    )


def test_history_and_read_note_only_the_fact_whose_valid_from_is_its_recorded_day(
    utc_machine: None,
    kb: KnowledgeBase,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # relkb read は機械のタイムゾーンで日付にするので、どの機械でも同じ結果になるよう UTC にしている
    note = "（記録した日と同じ。実際の開始日とは限らない）"
    kb.remember(CALLER, fact("料金は月 100 円"))  # 11-25 に valid_from を省いて覚えた
    clock.now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    replaced = fact(
        "料金は月 120 円", replaces="c1", replace_reason="値上げ", valid_from="2026-11-26"
    )
    assert kb.remember(CALLER, replaced).ok

    old, new = kb.history(CALLER, "c1").text, kb.history(CALLER, "c2").text

    assert f"正しい期間 2026-11-25〜2026-11-26{note}" in old
    assert "正しい期間 2026-11-26〜 /" in new
    assert f"c1 2026-11-25〜2026-11-26{note} 料金は月 100 円" in new
    assert "c2 2026-11-26〜 料金は月 120 円" in new
    assert main(["read"]) == 0
    out = capsys.readouterr().out
    assert "- c2 [事実] 料金は月 120 円（2026-11-26〜 / 出所:" in out
    assert f"  - 以前: c1 [事実] 料金は月 100 円（2026-11-25〜2026-11-26{note}。" in out


def test_search_and_history_compare_dates_in_the_clocks_zone_not_the_machines(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    note = "（記録した日と同じ。実際の開始日とは限らない）"
    kb.remember(CALLER, fact("料金は月 100 円"))  # 時計（UTC）の 11-25 12:00 に覚えた
    # 機械が UTC+14 なら、記録した日時は 11-26 になる。時計のタイムゾーンで比べるので注記は付く
    with machine_zone("Pacific/Kiritimati"):
        searched = kb.search(CALLER, "料金").text
        detail = kb.history(CALLER, "c1").text

    assert f"2026-11-25〜{note}" in searched
    assert f"正しい期間 2026-11-25〜{note}" in detail


def test_history_lines_compare_dates_in_the_clocks_zone_not_the_machines(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    note = "（記録した日と同じ。実際の開始日とは限らない）"
    kb.remember(CALLER, fact("料金は月 100 円", about=[RELATE]))
    clock.now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    replaced = fact(
        "料金は月 120 円", replaces="c1", replace_reason="値上げ", valid_from="2026-11-26"
    )
    assert kb.remember(CALLER, replaced).ok
    # 機械が UTC+14 なら、c1 を記録した日時は 11-26 になる。経緯と対象の一覧も時計（UTC）で比べる
    with machine_zone("Pacific/Kiritimati"):
        chain = kb.history(CALLER, "c2").text
        entity = kb.history(CALLER, "e1").text

    assert f"c1 2026-11-25〜2026-11-26{note} 料金は月 100 円" in chain
    assert f"c1 2026-11-25〜2026-11-26{note} 料金は月 100 円" in entity
