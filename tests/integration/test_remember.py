import re
from datetime import UTC, datetime
from typing import Any

import pytest

from relkb.adapters.home import KnowledgeBase
from relkb.application.use_cases.remember import RememberRequest
from relkb.domain.services.rules import MAX_ITEMS

from .conftest import (
    CALLER,
    SOURCE,
    FakeClock,
    claim_count,
    content,
    fact,
    ids,
    last_outcome,
    original,
    reason,
)


def test_remember_then_replace_keeps_the_old_claim_closed(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    first = kb.remember(
        CALLER,
        fact(
            "relate の最新の安定版は 1.0.1",
            valid_from="2026-11-12",
            about=[{"name": "relate", "definition": "プロセスの中で動くグラフ DB"}],
        ),
    )
    assert first.text == "c1 を覚えた"

    clock.now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    second = kb.remember(
        CALLER,
        fact(
            "relate の最新の安定版は 1.2.0",
            about=["Relate"],
            replaces="c1",
            replace_reason="1.2.0 が出た",
            valid_from="2026-11-20",
        ),
    )
    assert second.text == "c2 を覚えた\nc1 を閉じて置き換えた"

    old, new = kb.store.claims([1, 2])
    assert (old.valid_from, old.valid_to) == ("2026-11-12", "2026-11-20")
    assert (old.closed_at, old.close_reason) == ("2026-12-20T12:00:00Z", "1.2.0 が出た")
    assert (new.supersedes, new.closed_at, new.about) == (1, None, (1,))
    assert new.recorded_at == "2026-12-20T12:00:00Z"
    assert kb.store.current_version(1) == 2


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"sources": []}, "no_source"),
        ({"sources": [{"locator": "https://example.com", "quote": " "}]}, "no_source"),
        ({"sources": [{"quote": "場所が無い"}]}, "no_source"),
        ({"text": "あ" * 501}, "too_long"),
        ({"text": "一つ目の段落\n\n二つ目の段落"}, "too_long"),
        ({"valid_from": "2026-11-26"}, "bad_date"),
        ({"valid_from": "11/25"}, "bad_date"),
        ({"sources": [{**SOURCE, "at": "2026-12-01"}]}, "bad_date"),
        ({"recheck_days": None}, "no_recheck"),
        ({"based_on": [{"claim": "c1", "effect": ""}]}, "no_effect"),
        ({"based_on": [{"claim": "c1"}]}, "no_effect"),
        ({"based_on": [{"effect": "効いた"}]}, "bad_value"),
        ({"replaces": "c1", "valid_from": "2026-11-20"}, "no_reason"),
        ({"replaces": "c1", "replace_reason": "変わった"}, "no_reason"),
        ({"kind": "memo"}, "bad_value"),
        ({"text": "  "}, "bad_value"),
        ({"recheck_days": 0}, "bad_value"),
        ({"about": [{"name": "新しい対象"}]}, "bad_value"),
        ({"about": [{"name": "新しい対象", "definition": "あ" * 121}]}, "bad_value"),
        ({"about": [{"definition": "名前が無い"}]}, "bad_value"),
        ({"about": [{"name": "別名", "alias_of": "x1"}]}, "bad_value"),
        # 見えない書式文字（ゼロ幅スペース・ソフトハイフン）を混ぜた名前は、見た目が同じで一致しない
        ({"about": [{"name": "pgvector\u200b", "alias_of": "e1"}]}, "bad_value"),
        ({"about": [{"name": "pg\u00advector", "definition": "ベクトルの拡張"}]}, "bad_value"),
        ({"about": [{"name": "e5", "alias_of": "e1"}]}, "bad_value"),
        ({"about": [{"name": "あ" * 121, "alias_of": "e1"}]}, "bad_value"),
        ({"about": [{"alias_of": "e1"}]}, "bad_value"),
        ({"distinct_from": ["12"]}, "bad_value"),
        ({"recheck_days": True}, "bad_value"),
        ({"recheck_days": 30.5}, "bad_value"),
        ({"recheck_days": 10**30}, "bad_value"),
        ({"distinct_from": ["c" + "9" * 30]}, "bad_value"),
        ({"about": [{"name": "e7", "definition": "id の形の名前"}]}, "bad_value"),
        ({"about": [{"name": "二行の\n名前", "definition": "改行のある名前"}]}, "bad_value"),
        ({"replaces": "c1", "replace_reason": "  ", "valid_from": "2026-11-25"}, "no_reason"),
        ({"was_wrong": True}, "bad_value"),
        # 後ろの対象を読んでも、前の欄の不備は消えない
        (
            {"valid_from": "11/25", "about": [{"name": "新しい対象", "definition": "定義"}]},
            "bad_date",
        ),
    ],
)
def test_input_only_rejections(kb: KnowledgeBase, overrides: dict[str, Any], expected: str) -> None:
    kb.remember(CALLER, fact("根拠にする主張"))

    reply = kb.remember(CALLER, fact(**{"text": "覚えようとする主張", **overrides}))

    assert reason(reply) == f"rejected: {expected}"
    assert claim_count(kb) == 1
    assert last_outcome(kb) == expected


def test_input_problems_are_all_reported_at_once(kb: KnowledgeBase) -> None:
    reply = kb.remember(CALLER, fact("主張", sources=[], recheck_days=None, valid_from="明日"))

    assert reason(reply) == "rejected: bad_date,no_recheck,no_source"
    assert last_outcome(kb) == "bad_date,no_recheck,no_source"


def test_defaults_for_recheck_days_depend_on_kind(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("サーバーの立て方", kind="procedure", recheck_days=None))
    kb.remember(CALLER, fact("保存先はフォルダの形にする", kind="decision", recheck_days=None))

    procedure, decision = kb.store.claims([1, 2])
    assert (procedure.recheck_days, decision.recheck_days) == (180, None)
    assert procedure.valid_from == "2026-11-25"
    assert procedure.cites[0].at == "2026-11-25"


def test_not_found(kb: KnowledgeBase) -> None:
    reply = kb.remember(CALLER, fact("主張", based_on=[{"claim": "c9", "effect": "効いた"}]))

    assert reason(reply) == "rejected: not_found"
    assert "c9" in reply.text


def test_already_closed_points_to_the_current_claim(kb: KnowledgeBase) -> None:
    replacing = {"replaces": "c1", "replace_reason": "変わった", "valid_from": "2026-11-25"}
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(CALLER, fact("料金は月 9,800 円に上がった", **replacing))

    reply = kb.remember(CALLER, fact("料金は年 12 万円の契約だけになった", **replacing))

    assert reason(reply) == "rejected: already_closed"
    assert "今の有効な主張は c2" in reply.text
    assert claim_count(kb) == 2


def test_replacement_cannot_start_before_the_replaced_claim(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円", valid_from="2026-11-20"))
    replacing = {"replaces": "c1", "replace_reason": "変わった", "valid_from": "2026-11-19"}

    reply = kb.remember(CALLER, fact("料金は月 9,800 円に上がった", **replacing))

    assert reason(reply) == "rejected: bad_date"
    assert "2026-11-20" in reply.text


def test_was_wrong_empties_the_period_the_old_claim_was_true(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円", valid_from="2026-11-20"))
    replacing = {"replaces": "c1", "replace_reason": "読み違い", "valid_from": "2026-11-19"}

    reply = kb.remember(CALLER, fact("料金は月 9,800 円", was_wrong=True, **replacing))

    assert reply.ok
    assert kb.store.claims([1])[0].valid_to == "2026-11-20"


def test_closed_basis(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "料金は月 9,800 円に上がった",
            replaces="c1",
            replace_reason="変わった",
            valid_from="2026-11-25",
        ),
    )

    reply = kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )

    assert reason(reply) == "rejected: closed_basis"
    assert "今の有効な主張は c2" in reply.text


def test_replacing_reports_claims_based_on_the_old_one(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    kb.remember(
        CALLER,
        fact(
            "安いので全員ぶん契約する",
            kind="decision",
            based_on=[{"claim": "c1", "effect": "契約を決めた"}],
        ),
    )

    reply = kb.remember(
        CALLER,
        fact(
            "料金は月 9,800 円に上がった",
            replaces="c1",
            replace_reason="変わった",
            valid_from="2026-11-25",
        ),
    )

    assert "c1 を根拠にしていた主張がある: c2" in reply.text
    assert kb.store.claims([2])[0].based_on[0].effect == "契約を決めた"


def test_unknown_entity(kb: KnowledgeBase) -> None:
    reply = kb.remember(CALLER, fact("主張", about=["どこにも無い対象"]))

    assert reason(reply) == "rejected: unknown_entity"
    assert kb.store.entities() == []


def test_entity_is_found_by_name_alias_free_form_and_id(kb: KnowledgeBase) -> None:
    new = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}
    kb.remember(CALLER, fact("一つ目", about=[new]))
    kb.remember(CALLER, fact("まったく別の二つ目", about=[" ＲＥＬＡＴＥ ", "e1"]))

    assert kb.store.claims([2])[0].about == (1,)
    assert len(kb.store.entities()) == 1


def test_name_taken_by_an_existing_entity_or_within_the_same_call(kb: KnowledgeBase) -> None:
    new = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}
    kb.remember(CALLER, fact("一つ目", about=[new]))

    existing = kb.remember(CALLER, fact("まったく別の二つ目", about=[{**new, "name": "Relate"}]))
    twice = kb.remember(
        CALLER,
        fact(
            "まったく別の三つ目",
            about=[{"name": "X", "definition": "あ"}, {"name": "x", "definition": "い"}],
        ),
    )

    assert reason(existing) == "rejected: name_taken"
    assert "e1" in existing.text
    assert reason(twice) == "rejected: name_taken"
    assert len(kb.store.entities()) == 1


def test_same_exists_only_within_the_scope_and_ignores_spacing(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("締めは月末", scope="案件A"))

    same = kb.remember(CALLER, fact("締め は 月末", scope="案件A"))
    other_scope = kb.remember(CALLER, fact("締めは月末", scope="案件B"))

    assert reason(same) == "rejected: same_exists"
    assert "c1" in same.text
    assert other_scope.ok


def test_similar_exists_shows_the_similar_claims_inside_content_tags(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("relate の最新の安定版は 1.0.1"))

    reply = kb.remember(CALLER, fact("relate の最新の安定版は 1.2.0"))

    assert reason(reply) == "rejected: similar_exists"
    tagged = re.search(r"<kb_content id=(\w+)>\n(.*)\n</kb_content id=\1>", reply.text, re.DOTALL)
    assert tagged is not None
    assert tagged[2] == "c1 [事実] relate の最新の安定版は 1.0.1"
    assert claim_count(kb) == 1


def test_similar_claim_is_accepted_when_declared_distinct(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("relate の最新の安定版は 1.0.1"))

    reply = kb.remember(CALLER, fact("relate の最新の安定版は 1.2.0", distinct_from=["c1"]))

    assert reply.text == "c2 を覚えた"


def _one_for_each_project(kb: KnowledgeBase, count: int) -> None:
    """同じ形で、プロジェクトの名前だけが違う決定を並べる。互いに似ているので、番号で別物だと示して覚える。

    Args:
        kb: 足す先。
        count: 件数。
    """
    for n in range(1, count + 1):
        others = [f"c{i}" for i in range(max(1, n - MAX_ITEMS), n)]
        assert kb.remember(CALLER, fact(_support(n), distinct_from=others)).ok


def _support(number: int) -> str:
    return f"project{number} の本番は acme 9 に据え置き、更新は 2030 年まで待つ"


def test_similar_exists_shows_every_similar_claim_at_once(kb: KnowledgeBase) -> None:
    _one_for_each_project(kb, 7)

    refused = kb.remember(CALLER, fact(_support(8)))
    shown = re.findall(r"^c\d+", refused.text, re.MULTILINE)
    accepted = kb.remember(CALLER, fact(_support(8), distinct_from=shown))

    assert reason(refused) == "rejected: similar_exists"
    assert sorted(shown) == [f"c{n}" for n in range(1, 8)]
    assert accepted.text.startswith("c8 を覚えた")


def test_claim_is_accepted_when_more_are_similar_than_can_be_declared(kb: KnowledgeBase) -> None:
    _one_for_each_project(kb, MAX_ITEMS + 5)
    text = _support(MAX_ITEMS + 6)

    # 先に見つけてあった分を足しても、渡せる件数を超えないだけを見せる
    refused = kb.remember(CALLER, fact(text, distinct_from=["c1", "c2"]))
    shown = re.findall(r"^c\d+", refused.text, re.MULTILINE)
    accepted = kb.remember(CALLER, fact(text, distinct_from=["c1", "c2", *shown]))

    assert reason(refused) == "rejected: similar_exists"
    assert len(shown) == MAX_ITEMS - 2
    # 残りの 5 件のうち、並ぶのは 3 件。ほかにもありうると分かる文にする
    assert accepted.text.startswith(
        f"c{MAX_ITEMS + 6} を覚えた\n近い主張がある（近い順に 3 件まで）"
    )
    assert len(re.findall(r"^c\d+ \[", accepted.text, re.MULTILINE)) == 3


def test_unrelated_ids_do_not_count_as_checked(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact(_support(1)))
    unrelated = []
    for n in range(2, MAX_ITEMS + 2):
        kb.remember(CALLER, fact(f"alpha{n} beta{n} gamma{n}"))
        unrelated.append(f"c{n}")

    reply = kb.remember(CALLER, fact(_support(2), distinct_from=unrelated))

    assert claim_count(kb) == MAX_ITEMS + 1
    assert reason(reply) == "rejected: similar_exists"
    assert "c1 [事実]" in reply.text


def test_near_claims_are_shown_without_stopping(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("X を使う"))

    reply = kb.remember(CALLER, fact("X を使わない"))

    assert reply.ok
    assert reply.text.startswith("c2 を覚えた\n近い主張がある")
    assert "c1 [事実] X を使う" in reply.text


def test_failed_write_leaves_nothing_behind(
    kb: KnowledgeBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("記録の途中で落ちた")

    monkeypatch.setattr(kb.store, "_write_call", fail)

    with pytest.raises(RuntimeError):
        kb.remember(
            CALLER, fact("途中で落ちる主張", about=[{"name": "relate", "definition": "グラフ DB"}])
        )

    snapshot = kb.store.snapshot(with_calls=True)
    assert (snapshot.claims, snapshot.entities, snapshot.sources, snapshot.calls) == (
        (),
        (),
        (),
        (),
    )


def test_calls_are_recorded_with_what_they_wrote(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("覚える主張"))
    kb.remember(CALLER, RememberRequest(text="出所の無い主張", kind="lesson", sources=[]))

    ok, rejected = kb.store.snapshot(with_calls=True).calls
    assert (ok.tool, ok.client, ok.outcome, ok.wrote) == (
        "remember",
        "test",
        "ok",
        (1,),
    )
    assert (rejected.outcome, rejected.wrote, rejected.at) == (
        "no_source",
        (),
        "2026-11-25T12:00:00Z",
    )


def test_same_source_and_quote_are_stored_once(kb: KnowledgeBase) -> None:
    page = {"locator": "https://example.com/doc", "quote": "原文のままの引用を写す"}
    original(kb, page["locator"], f"{page['quote']}\n")
    kb.remember(
        CALLER,
        fact(
            "一つ目",
            sources=[page, page, {**page, "locator": "HTTPS://EXAMPLE.com/doc/#top"}],
        ),
    )

    snapshot = kb.store.snapshot(with_calls=False)
    assert [source.locator for source in snapshot.sources] == ["https://example.com/doc"]
    assert len(snapshot.claims[0].cites) == 1


def test_claim_id_is_read_regardless_of_width_and_case(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    replacing = {"replaces": " Ｃ１ ", "replace_reason": "変わった", "valid_from": "2026-11-25"}

    assert kb.remember(CALLER, fact("契約は年払いだけになった", **replacing)).ok


def test_replaced_claim_cannot_also_be_the_basis(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))

    reply = kb.remember(
        CALLER,
        fact(
            "契約は年払いだけになった",
            replaces="c1",
            replace_reason="変わった",
            valid_from="2026-11-25",
            based_on=[{"claim": "c1", "effect": "元の主張"}],
        ),
    )

    assert reason(reply) == "rejected: closed_basis"
    assert "この呼び出しで置き換えて閉じる" in reply.text
    assert kb.store.claims([1])[0].closed_at is None


def test_text_of_a_closed_claim_can_be_remembered_again(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("料金は月 100 円"))
    replacing = {"replaces": "c1", "replace_reason": "変わった", "valid_from": "2026-11-25"}
    kb.remember(CALLER, fact("契約は年払いだけになった", **replacing))

    assert kb.remember(CALLER, fact("料金は月 100 円")).text == "c3 を覚えた"


def test_entity_name_with_any_line_separator_is_rejected(kb: KnowledgeBase) -> None:
    for name in ("二行の\r名前", "二行の\u2028名前"):
        reply = kb.remember(CALLER, fact("主張", about=[{"name": name, "definition": "定義"}]))
        assert reason(reply) == "rejected: bad_value"


def test_entity_id_is_read_regardless_of_width_and_case(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("一つ目", about=[{"name": "relate", "definition": "グラフ DB"}]))

    assert kb.remember(CALLER, fact("まったく別の二つ目", about=[" Ｅ１ "])).ok
    assert kb.store.claims([2])[0].about == (1,)


def test_blank_scope_is_common(kb: KnowledgeBase) -> None:
    assert kb.remember(CALLER, fact("料金は月 100 円", scope="  ")).ok

    assert kb.store.claims([1])[0].scope == "common"


RELATE = {"name": "relate", "definition": "プロセスの中で動くグラフ DB"}


def test_alias_is_added_and_every_claim_about_the_entity_is_found_by_it(
    kb: KnowledgeBase,
) -> None:
    neo4j = {"name": "Neo4j", "definition": "グラフ DB の会社"}
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE, neo4j]))
    kb.retire(CALLER, "c1", "やめた")
    alias = {"name": "リレート", "alias_of": "Ｅ1"}

    reply = kb.remember(CALLER, fact("読み取り専用で開ける", about=[alias]))
    later = kb.remember(CALLER, fact("版は 1.2.0 にする", about=["relate"]))

    assert reply.text.splitlines()[0] == "c2 を覚えた"
    assert content(reply.text) == ["e1（relate）に別名 リレート を足した"]
    assert later.text == "c3 を覚えた"
    assert kb.store.entities()[0].aliases == ("リレート",)
    assert kb.store.claims([2])[0].about == (1,)
    # 別名を足す前に覚えた主張（閉じたものも）も、足した別名で当たる
    assert sorted(ids(kb.search(CALLER, "リレート", include_closed=True).text)) == [
        "c1",
        "c2",
        "c3",
    ]
    # 作り直しても、ほかの対象（Neo4j）の名前は c1 のコピーに残る
    assert ids(kb.search(CALLER, "Neo4j", include_closed=True).text) == ["c1"]


def test_two_aliases_for_one_entity_in_one_call_are_both_added(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE]))
    first, second = {"name": "リレート", "alias_of": "e1"}, {"name": "RDB", "alias_of": "e1"}

    reply = kb.remember(CALLER, fact("読み取り専用で開ける", about=[first, second]))

    assert content(reply.text) == [
        "e1（relate）に別名 リレート を足した",
        "e1（relate）に別名 RDB を足した",
    ]
    assert kb.store.entities()[0].aliases == ("リレート", "RDB")
    assert sorted(ids(kb.search(CALLER, "RDB").text)) == ["c1", "c2"]


def test_alias_is_not_written_when_a_later_check_refuses(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE]))
    alias = {"name": "リレート", "alias_of": "e1"}

    reply = kb.remember(CALLER, fact("保存先は フォルダの形にする", about=[alias]))

    assert reason(reply) == "rejected: same_exists"
    assert kb.store.entities()[0].aliases == ()
    assert "c1" not in kb.search(CALLER, "リレート").text


def test_alias_that_already_names_the_entity_adds_nothing(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE]))
    alias = {"name": " ＲＥＬＡＴＥ ", "alias_of": "e1"}

    reply = kb.remember(CALLER, fact("読み取り専用で開ける", about=[alias, alias]))

    assert reply.text == "c2 を覚えた"
    assert kb.store.entities()[0].aliases == ()
    assert kb.store.claims([2])[0].about == (1,)


def test_the_same_alias_twice_in_one_call_is_added_once(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE]))
    alias = {"name": "リレート", "alias_of": "e1"}

    reply = kb.remember(CALLER, fact("読み取り専用で開ける", about=[alias, "e1", alias]))

    assert content(reply.text) == ["e1（relate）に別名 リレート を足した"]
    assert kb.store.entities()[0].aliases == ("リレート",)


def test_alias_of_an_entity_that_does_not_exist(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE]))

    # alias_of も about の文字列と同じく読む。e01 は e1 ではない
    missing = [{"name": "x", "alias_of": "e9"}, {"name": "y", "alias_of": "e01"}]

    reply = kb.remember(CALLER, fact("読み取り専用で開ける", about=missing))

    assert reason(reply) == "rejected: not_found"
    assert "e9・e01 という対象は無い" in reply.text
    assert last_outcome(kb) == "not_found"
    assert claim_count(kb) == 1


@pytest.mark.parametrize(
    ("about", "shown"),
    [
        # 別の対象の名前と重なる。2 つの対象を 1 つにまとめることはしない
        ([{"name": "NEO4J", "alias_of": "e1"}], "e2"),
        # 同じ呼び出しで新しく作る名前と重なる
        (
            [{"name": "新しい", "definition": "あ"}, {"name": "新しい", "alias_of": "e1"}],
            "同じ呼び出し",
        ),
        # 同じ名前を、別々の対象の別名として足す
        (
            [{"name": "グラフ", "alias_of": "e1"}, {"name": "グラフ", "alias_of": "e2"}],
            "同じ呼び出し",
        ),
        (
            [{"name": "グラフ", "alias_of": "e1"}, {"name": "グラフ", "definition": "い"}],
            "同じ呼び出し",
        ),
    ],
)
def test_alias_that_names_another_entity_is_name_taken(
    kb: KnowledgeBase, about: list[object], shown: str
) -> None:
    kb.remember(CALLER, fact("保存先はフォルダの形にする", about=[RELATE]))
    kb.remember(CALLER, fact("会社の話", about=[{"name": "neo4j", "definition": "会社"}]))

    reply = kb.remember(CALLER, fact("読み取り専用で開ける", about=about))

    assert reason(reply) == "rejected: name_taken"
    assert shown in reply.text
    assert [entity.aliases for entity in kb.store.entities()] == [(), ()]
    assert claim_count(kb) == 2


def _entities(kb: KnowledgeBase, *names: str) -> None:
    for i, name in enumerate(names):
        new = {"name": name, "definition": f"定義{i}"}
        kb.remember(CALLER, fact(f"主張その{i}は{'あいうえおかきくけこ'[i] * 8}", about=[new]))


def test_unknown_entity_shows_up_to_three_similar_entities(kb: KnowledgeBase) -> None:
    # 記号と空白を落とすと一致する対象は、候補にする（同じ対象にはしない）。似た順・id の順に 3 件まで
    _entities(kb, "relate", "C++", "C#", "C--", "C/")

    reply = kb.remember(CALLER, fact("主張", about=["Ｃ"]))

    assert reason(reply) == "rejected: unknown_entity"
    assert content(reply.text) == [
        "対象: C++（e2）= 定義1",
        "対象: C#（e3）= 定義2",
        "対象: C--（e4）= 定義3",
    ]
    assert last_outcome(kb) == "unknown_entity"


def test_unknown_entity_candidates_are_ranked_by_how_similar_the_names_are(
    kb: KnowledgeBase,
) -> None:
    # 「ab」との Dice 係数は、abcd が 0.5（候補にする）、abcde が 0.4（しない）、relat が 0
    _entities(kb, "abcde", "abcd", "relate")
    kb.remember(CALLER, fact("別名を足す", about=[{"name": "Relate by Neo4j", "alias_of": "e3"}]))

    near = kb.remember(CALLER, fact("主張", about=["ab"]))
    by_alias = kb.remember(CALLER, fact("主張", about=["relat", "relate-by-neo4j"]))

    assert content(near.text) == ["対象: abcd（e2）= 定義1"]
    assert content(by_alias.text) == ["対象: relate（e3）= 定義2。別名: Relate by Neo4j"]


def test_unknown_entity_candidates_come_most_similar_first(kb: KnowledgeBase) -> None:
    # 「relate」との Dice 係数は、rela が 0.75、relates が 0.91
    _entities(kb, "rela", "relates")

    reply = kb.remember(CALLER, fact("主張", about=["relate"]))

    assert content(reply.text) == ["対象: relates（e2）= 定義1", "対象: rela（e1）= 定義0"]


def test_unknown_entity_candidates_look_only_at_the_head_of_a_long_name(kb: KnowledgeBase) -> None:
    # 名前は 120 字まで。長い値を丸ごと比べると、対象の数だけ時間がかかる
    _entities(kb, "名" * 120)

    reply = kb.remember(CALLER, fact("主張", about=["名" * 120 + "続き" * 1000]))

    assert content(reply.text) == [f"対象: {'名' * 120}（e1）= 定義0"]


def test_unknown_entity_without_similar_entities_shows_no_candidates(kb: KnowledgeBase) -> None:
    _entities(kb, "relate")

    reply = kb.remember(CALLER, fact("主張", about=["まったく別のもの"]))

    assert reason(reply) == "rejected: unknown_entity"
    assert "kb_content" not in reply.text


def test_unknown_entity_advice_keeps_the_name_on_one_line(kb: KnowledgeBase) -> None:
    reply = kb.remember(CALLER, fact("主張", about=["二行の\n名前"]))

    assert reply.text.splitlines()[1].startswith("unknown_entity: 二行の 名前 という対象は無い")


def test_similar_and_near_thresholds_include_the_boundary(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("a b c"))

    # 語の Dice 係数は、4 語を足したものが 0.6（SIMILAR ちょうど）、14 語を足したものが 0.3（NEAR ちょうど）
    similar = kb.remember(CALLER, fact("a b c w x y z"))
    near = kb.remember(CALLER, fact("a b c " + " ".join(str(n) for n in range(14))))

    assert reason(similar) == "rejected: similar_exists"
    assert near.text.splitlines()[:2] == [
        "c2 を覚えた",
        "近い主張がある（近い順に 3 件まで）。食い違っていないかを確かめる:",
    ]


def test_inference_without_a_basis_is_refused(kb: KnowledgeBase) -> None:
    reply = kb.remember(CALLER, fact("安いので全員ぶん使える", kind="inference"))

    assert reason(reply) == "rejected: no_basis"
    assert kb.store.snapshot(with_calls=False).claims == ()
