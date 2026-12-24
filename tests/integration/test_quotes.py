"""引用の照合・文書の印・まとめへの引用の数え方・edit_doc・read_doc の claim（ADR 0025）。"""

import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.adapters.inbound.cli import main
from relkb.application.services.replies import Reply
from relkb.domain.services.documents import clean_origin

from .conftest import CALLER, ERROR_PAGE, FakeClock, content, fact, git, ids, last_outcome, reason

URL = "https://example.com/page"
LINE = "東京の担当は営業部の佐藤さん"
OTHER = "大阪の担当は総務部の鈴木さん"
OFF = "⚠ 引用が今の文書に無い"
GIVEN = "⚠ 原文は渡された本文"
OVERDUE = "⚠ 要再確認"
JST = timezone(timedelta(hours=9))
STAMP = "2026-11-25T12:00:00Z"


def note(kb: KnowledgeBase, body: str = f"{LINE}\n{OTHER}\n") -> str:
    reply = kb.write_doc(CALLER, "まとめ", body)
    found = re.match(r"(doc:d\d+) を置いた", reply.text)
    assert found is not None, reply.text
    return found[1]


def original(
    kb: KnowledgeBase, body: str, checked: str = "2026-11-24T12:00:00Z", via: str = "direct"
) -> str:
    """URL の原文を置く（取得するツールは別の PR で入るので、置き場に直接置く）。"""
    meta = kb.docs.create(kind="source", title="ページ", origin=URL, via=via, at=checked, body=body)
    return f"doc:d{meta.id}"


def edit(kb: KnowledgeBase, locator: str, **arguments: object) -> Reply:
    """今の版を渡して書き換える（読んでから直したエージェントと同じ）。"""
    meta = kb.docs.meta(int(locator.rsplit("d", 1)[1]))
    assert meta is not None
    return kb.edit_doc(CALLER, locator, rev=meta.rev, **arguments)  # type: ignore[arg-type]


def cite(locator: str, quote: str, at: str | None = None) -> dict[str, str]:
    return {"locator": locator, "quote": quote, **({"at": at} if at else {})}


def marks(kb: KnowledgeBase, query: str) -> list[str]:
    reply = kb.search(CALLER, query)
    return [line.strip().split("（")[0] for line in content(reply.text) if "⚠" in line]


# 引用の照合（remember と recheck）


@pytest.mark.parametrize(
    ("quote", "expected"),
    [
        ("東京の担当は営業部の", None),  # ちょうど 10 字
        ("東京の担当は営業部", "rejected: quote_not_found"),  # 9 字
        (f"{LINE}\n{OTHER}", "rejected: quote_not_found"),  # 行をまたぐ
        ("名古屋の担当は経理部の田中さん", "rejected: quote_not_found"),  # 本文に無い
    ],
)
def test_a_quote_from_a_document_must_be_ten_characters_within_one_line(
    kb: KnowledgeBase, quote: str, expected: str | None
) -> None:
    locator = note(kb)

    remembered = kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, quote)]))

    if expected is None:
        assert remembered.ok, remembered.text
    else:
        assert reason(remembered) == expected
        assert last_outcome(kb) == "quote_not_found"


def test_recheck_checks_the_quote_too(kb: KnowledgeBase) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, LINE)])).ok

    assert reason(kb.recheck(CALLER, "c1", cite(locator, "本文に無い引用の文字列"))) == (
        "rejected: quote_not_found"
    )
    assert kb.recheck(CALLER, "c1", cite(locator, OTHER)).ok


def test_people_commands_and_files_are_not_checked(kb: KnowledgeBase) -> None:
    sources = [
        cite("person:山田", "そう言った"),
        cite("command:uname -a", "Linux"),
        cite("notes/memo.md", "メモ"),
    ]

    assert kb.remember(CALLER, fact("照合しない出所の主張", sources=sources)).ok


def test_a_url_without_an_original_is_refused_and_every_such_url_is_listed(
    kb: KnowledgeBase,
) -> None:
    original(kb, f"{LINE}\n", checked="2026-11-25T12:00:00Z")
    sources = [
        cite("https://example.com/a", "短い"),
        cite(URL, LINE),
        cite("person:山田", "そう言った"),
        cite("https://example.com/b", "別の引用"),
    ]

    refused = kb.remember(CALLER, fact("担当の主張", sources=sources))

    advice = (
        "の原文がサーバーに無い。先に fetch_doc でその URL を取得してから呼び直す。"
        "サーバーが取れないページは、本文を別の手段で手に入れて fetch_doc の given に渡す"
    )
    assert refused.text.splitlines() == [
        "rejected: no_original",
        f"no_original: https://example.com/a {advice}",
        f"no_original: https://example.com/b {advice}",
    ]
    assert last_outcome(kb) == "no_original"
    assert kb.store.snapshot(with_calls=False).claims == ()
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(URL, LINE)])).ok
    refused = kb.recheck(CALLER, "c1", cite("https://example.com/a", "東京の担当は営業部の"))
    assert refused.text.splitlines() == [
        "rejected: no_original",
        f"no_original: https://example.com/a {advice}",
    ]
    assert last_outcome(kb) == "no_original"


# URL を書こうとして崩れた出所（照合をすり抜けないよう、そのまま書いた URL の形に直させる）
BROKEN_URLS = [
    "example.com/x",
    "www.example.com/x",
    "//example.com/x",
    "https:/example.com/x",
    "https:example.com/x",
    "https//example.com/x",
    "ｈｔｔｐｓ://example.com/x",
    "https：//example.com/x",
    "<https://example.com/x>",
    "[x](https://example.com/x)",
    "参考 https://example.com/x",
    "参考 http://example.com/x",
    "url:https://example.com/x",
    "view-source:https://example.com/x",
    "​https://example.com/x",
    # 人の名前の所に書いた URL と、スキームの無い URL の形で始まるパス
    "person:https://example.com/x",
    "v1.2/notes.md",
]


@pytest.mark.parametrize("locator", BROKEN_URLS)
def test_a_locator_written_as_a_broken_url_is_refused(kb: KnowledgeBase, locator: str) -> None:
    refused = kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, LINE)]))

    assert reason(refused) == "rejected: bad_value"
    assert refused.text.splitlines()[1].startswith(
        "bad_value: URL は https:// から始まる形でそのまま書く（原文は先に fetch_doc で置く）。"
        "ファイルのパスなら ./ を付ける（受け取った値: "
    )
    assert kb.store.snapshot(with_calls=False).claims == ()
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite("person:山田", "そう言った")])).ok
    assert reason(kb.recheck(CALLER, "c1", cite(locator, LINE))) == "rejected: bad_value"


@pytest.mark.parametrize(
    "locator",
    [
        ".agents/skills/x.md",
        "docs/adr/0025-x.md",
        "repos/app/src/a.py",
        "README.md",
        "./v1.2/notes.md",
        "docs/a.b/c.md",
        "./notes/a.md",
        "command:curl -s https://example.com/x",
        "person:山田",
        "doc:d1",
    ],
)
def test_paths_and_commands_are_not_taken_for_urls(kb: KnowledgeBase, locator: str) -> None:
    note(kb)
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, LINE)])).ok
    assert kb.recheck(CALLER, "c1", cite(locator, LINE)).ok


# http・https 以外のスキームの場所: サーバーが取りに行けないので、URL のつもりの値に数えない
OTHER_SCHEMES = [
    "s3://bucket/key.md",
    "gs://bucket/key.md",
    "ftp://example.com/x",
    "file:///home/user/a.md",
    "ssh://git@host/repo.git",
    "git://host/repo.git",
    "skill://writing-claims/SKILL.md",
    "backup of s3://bucket/key",
]


@pytest.mark.parametrize("locator", OTHER_SCHEMES)
def test_a_locator_of_another_scheme_is_kept_as_written_and_not_checked(
    kb: KnowledgeBase, locator: str
) -> None:
    kb.remember(CALLER, fact("ほかの主張"))
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, "短い")])).ok

    assert kb.store.locators([2]) == {2: locator}
    assert ids(kb.search(CALLER, locator).text)[0] == "c2"
    assert kb.recheck(CALLER, "c2", cite(locator, "短い")).ok


@pytest.mark.parametrize("origin", OTHER_SCHEMES)
def test_an_origin_of_another_scheme_places_an_original(kb: KnowledgeBase, origin: str) -> None:
    placed = kb.write_doc(CALLER, "資料", f"{LINE}\n", origin)

    assert placed.ok, placed.text
    assert content(kb.read_doc(CALLER, origin).text)[0].startswith("doc:d1 [原文] 資料")


@pytest.mark.parametrize("origin", [URL, *BROKEN_URLS])
def test_an_origin_meant_as_a_url_is_still_refused(
    kb: KnowledgeBase, home: Home, origin: str
) -> None:
    assert reason(kb.write_doc(CALLER, "資料", f"{LINE}\n", origin)) == "rejected: bad_value"
    assert list(home.docs.iterdir()) == []


@pytest.mark.parametrize("written", [f"{URL}​", f"\t{URL}", URL.replace("/page", "/pa\tge")])
def test_a_url_locator_is_evened_out_like_the_origin_of_the_original(
    kb: KnowledgeBase, written: str
) -> None:
    # 見えない字・タブの入った URL も、fetch_doc の取得元と同じ形にそろえてから照合する
    origin = clean_origin(written)
    kb.docs.create(
        kind="source", title="ページ", origin=origin, via="direct", at=STAMP, body=f"{LINE}\n"
    )

    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(written, LINE)])).ok
    assert kb.store.locators([1]) == {1: origin}


def test_a_url_quote_may_come_from_any_original_of_that_url(kb: KnowledgeBase) -> None:
    original(kb, f"{LINE}\n")
    original(kb, f"{OTHER}\n")

    # 古いほうの原文にだけある引用も通る（並べたエージェントが互いの引用を外し合わない）
    assert kb.remember(CALLER, fact("東京の担当", sources=[cite(URL, LINE, "2026-11-24")])).ok
    short = kb.remember(CALLER, fact("大阪の担当", sources=[cite(URL, "総務部の鈴木さん")]))
    assert reason(short) == "rejected: quote_not_found"
    missing = kb.remember(CALLER, fact("名古屋", sources=[cite(URL, "名古屋の担当は経理部")]))
    assert reason(missing) == "rejected: quote_not_found"
    assert "doc:d2、doc:d1" in missing.text


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        ("2026-11-23", None),  # 確かめた日の前日に読んだ
        ("2026-11-24", None),  # 当日
        ("2026-11-25", "rejected: stale_original"),  # 翌日（at を省くと今日）
        (None, "rejected: stale_original"),
    ],
)
def test_a_url_quote_needs_an_original_checked_on_or_after_its_date(
    kb: KnowledgeBase, at: str | None, expected: str | None
) -> None:
    original(kb, f"{LINE}\n", checked="2026-11-24T12:00:00Z")

    remembered = kb.remember(CALLER, fact("東京の担当", sources=[cite(URL, LINE, at)]))

    if expected is None:
        assert remembered.ok, remembered.text
    else:
        assert reason(remembered) == expected
        assert "原文を fetch_doc の refresh で取り直してから呼び直す" in remembered.text
        assert "at に読んだ日を渡す" in remembered.text


def test_stale_original_looks_only_at_the_originals_that_contain_the_quote(
    kb: KnowledgeBase,
) -> None:
    original(kb, f"{LINE}\n", checked="2026-11-20T12:00:00Z")
    original(kb, f"{OTHER}\n", checked="2026-11-25T12:00:00Z")

    assert reason(kb.remember(CALLER, fact("東京の担当", sources=[cite(URL, LINE)]))) == (
        "rejected: stale_original"
    )
    assert kb.remember(CALLER, fact("大阪の担当", sources=[cite(URL, OTHER)])).ok


@pytest.mark.parametrize(("zone", "ok"), [(JST, True), (UTC, False)])
def test_the_checked_day_is_counted_in_the_machine_time_zone(
    kb: KnowledgeBase, clock: FakeClock, zone: timezone, ok: bool
) -> None:
    # 日本時間の 11-25 01:00 に取得した原文。UTC では 11-24
    original(kb, f"{LINE}\n", checked="2026-11-24T16:00:00Z")
    clock.now = datetime(2026, 11, 25, 10, 0, tzinfo=JST).astimezone(zone)

    remembered = kb.remember(CALLER, fact("東京の担当", sources=[cite(URL, LINE)]))

    assert remembered.ok is ok, remembered.text


# 印


def test_a_rewritten_note_marks_the_claim_until_a_current_quote_is_added(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE)])).ok
    assert marks(kb, "佐藤") == []

    edited = edit(kb, locator, old="佐藤さん", new="高橋さん")

    assert "この書き換えで引用が外れた有効な主張: c1" in edited.text
    assert marks(kb, "佐藤") == [f"{OFF}: {locator}"]
    clock.now += timedelta(days=1)
    assert kb.recheck(CALLER, "c1", cite(locator, "東京の担当は営業部の高橋さん")).ok
    assert marks(kb, "佐藤") == []


def test_every_quote_of_the_newest_day_must_still_be_in_the_note(kb: KnowledgeBase) -> None:
    locator = note(kb)
    sources = [cite(locator, LINE), cite(locator, OTHER)]
    assert kb.remember(CALLER, fact("担当は佐藤さんと鈴木さん", sources=sources)).ok

    # 同じ日付の 2 本のうち、1 本だけが外れても付く
    edit(kb, locator, old="鈴木", new="田中")

    assert marks(kb, "担当") == [f"{OFF}: {locator}"]


def test_an_older_quote_that_went_away_does_not_mark_the_claim(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE)])).ok
    clock.now += timedelta(days=1)
    assert kb.recheck(CALLER, "c1", cite(locator, OTHER)).ok

    edit(kb, locator, old="佐藤", new="高橋")

    assert marks(kb, "佐藤") == []


def test_a_missing_body_marks_the_claim(kb: KnowledgeBase, home: Home) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE)])).ok

    (home.docs / "d1.md").unlink()

    assert marks(kb, "佐藤") == [f"{OFF}: {locator}"]


def test_a_url_is_checked_against_its_newest_original(kb: KnowledgeBase) -> None:
    original(kb, f"{LINE}\n", checked="2026-11-25T00:00:00Z")
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(URL, LINE)])).ok
    assert marks(kb, "佐藤") == []

    # ページが変わり、新しい原文には引用が無い
    original(kb, f"{OTHER}\n", checked="2026-11-25T01:00:00Z")

    assert marks(kb, "佐藤") == [f"{OFF}: {URL}"]


def test_a_quote_from_an_error_page_has_no_original(kb: KnowledgeBase) -> None:
    """変換サービスが返したエラーページは、サーバーが取れた原文に数えない（ADR 0026）。"""
    original(kb, ERROR_PAGE, checked="2026-11-25T00:00:00Z", via="reader")
    source = cite(URL, "このページを見る権限がありません。")

    refused = kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[source]))

    assert reason(refused) == "rejected: no_original"


def test_an_url_whose_originals_were_all_given_is_marked(kb: KnowledgeBase) -> None:
    original(kb, f"{LINE}\n", checked="2026-11-25T00:00:00Z", via="given")
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(URL, LINE)])).ok
    assert marks(kb, "佐藤") == [f"{GIVEN}: {URL}"]

    # サーバーが自分で取れた原文が 1 つでもあれば消える
    original(kb, f"{LINE}\n", checked="2026-11-25T01:00:00Z")

    assert marks(kb, "佐藤") == []

    # その上に、渡された本文が重なっても付かない
    original(kb, f"{LINE}\n", checked="2026-11-25T02:00:00Z", via="given")

    assert marks(kb, "佐藤") == []


def test_reading_shows_the_document_marks_beside_the_running_server(
    kb: KnowledgeBase, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE)])).ok
    edit(kb, locator, old="佐藤", new="高橋")
    leftover = home.docs / ".relkb-tmp-writing"
    leftover.write_text("書きかけ", encoding="utf-8")
    capsys.readouterr()

    assert main(["read"]) == 0

    (line,) = [line for line in capsys.readouterr().out.splitlines() if "c1" in line]
    assert line.endswith(f"{OFF}: {locator}")
    # 動いているサーバーの書きかけを消さない
    assert leftover.exists()


# 確かめた日の数え方


def test_a_quote_from_a_note_does_not_clear_the_overdue_mark(kb: KnowledgeBase, home: Home) -> None:
    locator = note(kb)
    old = cite("notes/old.md", "原文", "2026-10-01")
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[old])).ok
    assert marks(kb, "佐藤") == [OVERDUE]

    rechecked = kb.recheck(CALLER, "c1", cite(locator, LINE))

    assert "確かめた日 2026-10-01" in rechecked.text
    assert rechecked.text.splitlines()[1] == (
        "要再確認の印は消えない。まとめ以外の出所がある主張では、まとめへの引用は確かめた日に数えない。"
        "原文（URL など）・コマンドの出力・人の発言を読み直して recheck する"
    )
    assert marks(kb, "佐藤") == [OVERDUE]
    assert "確かめた日 2026-10-01、次の期限 2026-10-31" in kb.history(CALLER, "c1").text
    assert main(["read"]) == 0


def test_a_note_only_claim_does_not_advance_by_citing_the_same_note_again(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb)
    first = cite(locator, LINE, "2026-10-01")
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[first])).ok
    assert marks(kb, "佐藤") == [OVERDUE]

    rechecked = kb.recheck(CALLER, "c1", cite(locator, OTHER))

    # 同じまとめを引き直しただけでは、今の実物を確かめたことにならない（#70）
    assert "確かめた日 2026-10-01" in rechecked.text
    assert rechecked.text.splitlines()[1].startswith(
        "要再確認の印は消えない。同じまとめを引き直しただけでは、確かめた日は進まない。"
    )
    assert marks(kb, "佐藤") == [OVERDUE]


def test_a_note_only_claim_advances_with_a_new_note_and_says_what_it_does_not_know(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb)
    assert kb.remember(
        CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE, "2026-10-01")])
    ).ok
    newer = note(kb, f"測り直した: {LINE}\n")

    rechecked = kb.recheck(CALLER, "c1", cite(newer, f"測り直した: {LINE}"))

    assert "確かめた日 2026-11-25" in rechecked.text
    assert rechecked.text.splitlines()[1].startswith(
        "今回の出所もまとめだけで、今の実物を確かめたかはサーバーには分からない。"
    )
    assert marks(kb, "佐藤") == []


def test_search_lists_documents_first_among_the_sources(kb: KnowledgeBase) -> None:
    locator = note(kb)
    sources = [cite(f"notes/{n}.md", "引用") for n in range(3)]
    sources.append(cite(locator, LINE, "2026-11-01"))
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=sources)).ok

    reply = kb.search(CALLER, "佐藤")

    (where,) = [line for line in content(reply.text) if "出所: " in line]
    assert where.split("出所: ")[1].startswith(f"{locator}、")


# edit_doc


def test_edit_doc_replaces_one_place_and_copies_the_note(
    kb: KnowledgeBase, home: Home, clock: FakeClock
) -> None:
    locator = note(kb, "一\n二\n三\n四\n五\n六\n七\n八\n九\n")
    clock.now += timedelta(hours=1)

    reply = edit(kb, locator, old="五", new="ご\nGO")

    assert reply.ok, reply.text
    assert reply.text.splitlines()[0] == "doc:d1 を書き換えた（版 2。5〜6 行目。全 10 行）"
    assert content(reply.text) == [
        "2\t二",
        "3\t三",
        "4\t四",
        "5\tご",
        "6\tGO",
        "7\t六",
        "8\t七",
        "9\t八",
    ]
    assert reply.text.splitlines()[-1] == "この書き換えで外れた引用は無い"
    meta = kb.docs.meta(1)
    assert meta is not None
    assert (meta.created_at, meta.updated_at) == ("2026-11-25T12:00:00Z", "2026-11-25T13:00:00Z")
    text = (home.docs / "d1.md").read_text(encoding="utf-8")
    assert text.endswith("\n四\nご\nGO\n六\n七\n八\n九\n")
    assert (home.kb / "docs" / "d1.md").read_text(encoding="utf-8") == text
    assert git(home.kb, "log", "-1", "--format=%s") == "edit_doc d1"
    call = kb.store.snapshot(with_calls=True).calls[-1]
    assert (call.tool, call.query, call.outcome) == ("edit_doc", locator, "ok")


@pytest.mark.parametrize(
    ("body", "expected"), [("一\n二", "一\n二\n足した"), ("一\n", "一\n足した"), ("", "足した")]
)
def test_edit_doc_appends_on_a_new_line(kb: KnowledgeBase, body: str, expected: str) -> None:
    meta = kb.docs.create(
        kind="note", title="t", origin="", via="", at="2026-11-25T12:00:00Z", body=body
    )

    reply = kb.edit_doc(CALLER, f"d{meta.id}", new="足した", append=True)

    assert reply.ok, reply.text
    assert kb.docs.body(meta.id) == expected
    assert content(reply.text)[-1].endswith("\t足した")


@pytest.mark.parametrize(
    ("old", "append", "expected"),
    [
        ("無い文字列", False, "rejected: not_found"),
        ("二", False, "rejected: ambiguous"),
        ("一", True, "rejected: bad_value"),
        (None, False, "rejected: bad_value"),
        ("", False, "rejected: bad_value"),
    ],
)
def test_edit_doc_refuses_unless_old_is_in_exactly_one_place(
    kb: KnowledgeBase, old: str | None, append: bool, expected: str
) -> None:
    locator = note(kb, "一\n二\n二\n")

    reply = kb.edit_doc(CALLER, locator, new="x", old=old, append=append, rev=1)

    assert reason(reply) == expected
    assert kb.docs.body(1) == "一\n二\n二\n"


def test_edit_doc_counts_overlapping_places_as_two(kb: KnowledgeBase) -> None:
    locator = note(kb, "ああああ\n")

    assert reason(edit(kb, locator, old="あああ", new="い")) == "rejected: ambiguous"


@pytest.mark.parametrize(
    ("body", "old", "expected"),
    [
        ("the ﬁnal cut", "inal", "rejected: not_found"),  # 合字の中で始まる
        ("bɔ\u0303 と読む", "bɔ", "rejected: not_found"),  # 印だけが残る
        ("bɔ\u200b\u0303 と読む", "bɔ", "rejected: not_found"),
        ("bɔ\u0303 と読む", "\u0303 と", "rejected: not_found"),  # 印だけを取る
        ("ﬀf", "ff", "rejected: ambiguous"),
        ("書いた か\u3099", "書いた か", "rejected: not_found"),
        ("in " + "ﬁn " * 99 + "in", "in", "rejected: ambiguous"),
        ("in " + "ﬁn " * 100 + "in", "in", "rejected: ambiguous"),
        ("a" + "\u0301" * 101 + "xx", "x", "rejected: ambiguous"),
    ],
)
def test_edit_doc_never_cuts_a_letter_or_misses_a_second_place(
    kb: KnowledgeBase, body: str, old: str, expected: str
) -> None:
    locator = note(kb, body)

    assert reason(edit(kb, locator, old=old, new="x")) == expected
    assert kb.docs.body(1) == body


def test_edit_doc_rewrites_whole_ligatures_and_text_after_a_long_run_of_marks(
    kb: KnowledgeBase,
) -> None:
    marks = "\u0301" * 300
    locator = note(kb, f"a{marks} the ﬁnal cut")

    assert edit(kb, locator, old="final", new="first").ok
    assert kb.docs.body(1) == f"a{marks} the first cut"


def test_edit_doc_does_not_rewrite_an_original_or_a_missing_document(
    kb: KnowledgeBase, home: Home
) -> None:
    source = original(kb, f"{LINE}\n")
    assert reason(edit(kb, source, old="佐藤", new="高橋")) == "rejected: immutable"
    assert reason(kb.edit_doc(CALLER, URL, new="足す", append=True)) == "rejected: immutable"
    assert reason(kb.edit_doc(CALLER, "doc:d9", new="足す", append=True)) == "rejected: not_found"
    locator = note(kb)
    (home.docs / "d2.md").unlink()
    assert reason(kb.edit_doc(CALLER, locator, new="足す", append=True)) == "rejected: not_found"


def test_the_later_of_two_edits_to_the_same_place_is_refused(kb: KnowledgeBase) -> None:
    locator = note(kb)

    assert edit(kb, locator, old="佐藤", new="高橋").ok
    later = edit(kb, locator, old="佐藤", new="田中")

    assert reason(later) == "rejected: not_found"
    assert "read_doc で読み直してから" in later.text
    assert kb.docs.body(1) == f"東京の担当は営業部の高橋さん\n{OTHER}\n"


def test_two_agents_who_read_the_same_version_cannot_both_edit(kb: KnowledgeBase) -> None:
    # new が old を含む直し（語を足す）でも、後の呼び出しは版で断る
    locator = note(kb, "末尾の行\n")

    first = kb.edit_doc(CALLER, locator, old="末尾の行", new="末尾の行A", rev=1)
    later = kb.edit_doc(CALLER, locator, old="末尾の行", new="末尾の行B", rev=1)

    assert first.text.splitlines()[0].startswith("doc:d1 を書き換えた（版 2。")
    assert reason(later) == "rejected: rev_mismatch"
    assert "読んだ版 1 のあとで書き換わった（今は版 2。" in later.text
    assert kb.docs.body(1) == "末尾の行A\n"
    # 返事の新しい版を渡せば、続けて直せる。末尾に足すのは版が無くても入る
    assert kb.edit_doc(CALLER, locator, old="A", new="B", rev=2).ok
    assert kb.edit_doc(CALLER, locator, new="足す", append=True).ok
    assert reason(kb.edit_doc(CALLER, locator, new="足す", append=True, rev=3)) == (
        "rejected: rev_mismatch"
    )
    meta = kb.docs.meta(1)
    assert meta is not None
    assert meta.rev == 4
    assert content(kb.read_doc(CALLER, locator).text)[1].startswith("全 2 行 / 版 4 / ")


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"old": "佐藤", "new": "高橋"}, "rejected: bad_value"),  # 替えるのに版が無い
        ({"old": "佐藤", "new": "高橋", "rev": 0}, "rejected: bad_value"),
        ({"old": f"{LINE}\n{OTHER}\n", "new": " \n", "rev": 1}, "rejected: bad_value"),  # 空になる
    ],
)
def test_edit_doc_needs_a_version_and_a_body(
    kb: KnowledgeBase, arguments: dict[str, object], expected: str
) -> None:
    locator = note(kb)

    assert reason(kb.edit_doc(CALLER, locator, **arguments)) == expected  # type: ignore[arg-type]
    assert kb.docs.body(1) == f"{LINE}\n{OTHER}\n"


def test_edit_doc_refuses_a_body_over_the_size_limit(kb: KnowledgeBase) -> None:
    locator = note(kb, "あ" * 349_000 + "\n")  # 1,047,000 バイト

    assert kb.edit_doc(CALLER, locator, new="い" * 500, append=True).ok  # 1,048,501 バイト
    # 改行 1 バイトを挟んで、ちょうど 1,048,576 バイト
    assert kb.edit_doc(CALLER, locator, new="う" * 24 + "ab", append=True).ok
    too_big = kb.edit_doc(CALLER, locator, new="x", append=True)  # 1,048,578 バイト

    assert reason(too_big) == "rejected: too_long"
    meta = kb.docs.meta(1)
    assert meta is not None
    assert meta.rev == 3


def test_an_old_file_without_a_version_reads_as_version_one(kb: KnowledgeBase, home: Home) -> None:
    head = '<!-- relkb {"kind":"note","title":"t","origin":"","via":"","created_at":"2026-11-01T00:00:00Z","updated_at":"2026-11-01T00:00:00Z"} -->'
    (home.docs / "d1.md").write_text(f"{head}\n{LINE}\n", encoding="utf-8")
    kb.close()
    reopened = open_knowledge_base(home, FakeClock())
    try:
        assert reopened.edit_doc(CALLER, "doc:d1", old="佐藤", new="高橋", rev=1).ok
        text = (home.docs / "d1.md").read_text(encoding="utf-8")
        assert '"rev": 2' in text.splitlines()[0]
    finally:
        reopened.close()


def test_a_long_edit_shows_only_its_ends_within_the_reply_limit(kb: KnowledgeBase) -> None:
    locator = note(kb, "前の行\n")

    reply = kb.edit_doc(
        CALLER, locator, new="\n".join(f"足した {n}" for n in range(20_000)), append=True
    )

    assert reply.ok
    assert len(reply.text) <= 10_000
    lines = content(reply.text)
    assert lines[:5] == ["1\t前の行", "2\t足した 0", "3\t足した 1", "4\t足した 2", "5\t足した 3"]
    assert lines[5] == "…（間の 19992 行は read_doc の from_line=6 で読む）"
    assert lines[-1] == "20001\t足した 19999"


def test_a_long_edit_of_long_lines_is_cut_at_the_reply_limit(kb: KnowledgeBase) -> None:
    locator = note(kb, "前の行\n")

    reply = kb.edit_doc(CALLER, locator, new="\n".join("あ" * 3_000 for _ in range(8)), append=True)

    assert len(reply.text) <= 10_000
    lines = content(reply.text)
    numbers = [int(line.split("\t")[0]) for line in lines if "\t" in line]
    assert (
        lines[-1]
        == f"…（返事の上限で省いた。続きは read_doc の from_line={numbers[-1] + 1} で読む）"
    )
    # 切り出した行には、read_doc に渡す続きの位置を書く
    cut = "あ" * 2_000 + "…（1〜2000 字目。全 3,000 字。続きは from_line=2, from_char=2001）"
    assert lines[1] == f"2\t{cut}"
    rest = kb.read_doc(CALLER, locator, from_line=2, from_char=2_001)
    assert content(rest.text)[2] == "2\t…" + "あ" * 1_000 + "（2001〜3000 字目。全 3,000 字）"


@pytest.mark.parametrize(
    ("before", "new", "after", "expected"),
    [
        # 直した所を真ん中にした 2,000 字と、続きの読み方
        (
            5_400,
            "高橋さん",
            3_000,
            f"…{'あ' * 998}高橋さん{'い' * 998}…"
            "（4403〜6402 字目。全 8,404 字。続きは from_line=3, from_char=6403）",
        ),
        # 消したときは、消した所を真ん中にする
        (
            5_400,
            "",
            3_000,
            f"…{'あ' * 1_000}{'い' * 1_000}…"
            "（4401〜6400 字目。全 8,400 字。続きは from_line=3, from_char=6401）",
        ),
        # 新しい文字列が 2,000 字を超えるなら、その頭から 2,000 字
        (
            5_400,
            "う" * 2_001,
            3_000,
            f"…{'う' * 2_000}…"
            "（5401〜7400 字目。全 10,401 字。続きは from_line=3, from_char=7401）",
        ),
        # 行の頭に近ければ頭から。2,000 字までの行は切らない
        (
            10,
            "高橋さん",
            3_000,
            f"{'あ' * 10}高橋さん{'い' * 1_986}…"
            "（1〜2000 字目。全 3,014 字。続きは from_line=3, from_char=2001）",
        ),
        (1_996, "高橋さん", 0, f"{'あ' * 1_996}高橋さん"),
    ],
    ids=["middle", "deleted", "longer-than-the-cut", "near-the-head", "short-line"],
)
def test_an_edit_in_a_long_line_shows_the_place_it_changed(
    kb: KnowledgeBase, before: int, new: str, after: int, expected: str
) -> None:
    locator = note(kb, f"題\n前の行\n{'あ' * before}佐藤{'い' * after}\n後の行\n")

    reply = edit(kb, locator, old="佐藤", new=new)

    assert content(reply.text) == ["1\t題", "2\t前の行", f"3\t{expected}", "4\t後の行"]


def test_an_edit_over_some_lines_shows_where_it_starts_in_a_long_line(kb: KnowledgeBase) -> None:
    locator = note(kb, f"前の行\n{'あ' * 5_400}佐藤{'い' * 3_000}\n後の行\n")

    reply = edit(kb, locator, old="佐藤", new="高橋さん\n\n山田さん")

    # 新しい文字列は 10 字。最初の行は直し始めた所の前から、最後の行は頭から出す
    assert content(reply.text) == [
        "1\t前の行",
        f"2\t…{'あ' * 995}高橋さん（4406〜5404 字目。全 5,404 字）",
        "3\t",
        f"4\t山田さん{'い' * 1_996}…（1〜2000 字目。全 3,004 字。続きは from_line=4, from_char=2001）",
        "5\t後の行",
    ]


def test_edit_doc_lists_only_claims_that_this_edit_broke(kb: KnowledgeBase) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の主張", sources=[cite(locator, LINE)])).ok
    assert kb.remember(CALLER, fact("大阪の主張", sources=[cite(locator, OTHER)])).ok
    edit(kb, locator, old="佐藤", new="高橋")

    reply = edit(kb, locator, old="鈴木", new="田中")

    # c1 は前の書き換えで外れていたので、今回は挙げない
    assert reply.text.splitlines()[-1].startswith("この書き換えで引用が外れた有効な主張: c2（")


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_newlines_are_unified_before_placing_and_editing(kb: KnowledgeBase, newline: str) -> None:
    locator = note(kb, f"{LINE}{newline}{OTHER}{newline}")
    assert kb.docs.body(1) == f"{LINE}\n{OTHER}\n"
    with_cr = kb.remember(CALLER, fact("担当", sources=[cite(locator, f"{LINE}\r")]))
    assert reason(with_cr) == "rejected: quote_not_found"

    assert kb.edit_doc(
        CALLER, locator, old=f"佐藤さん{newline}大阪", new=f"高橋さん{newline}京都", rev=1
    ).ok
    assert kb.docs.body(1) == "東京の担当は営業部の高橋さん\n京都の担当は総務部の鈴木さん\n"


def test_an_original_from_a_url_cannot_be_cited_by_its_number(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    source = original(kb, f"{LINE}\n", checked="2026-11-20T12:00:00Z", via="given")
    by_number = kb.remember(CALLER, fact("東京の担当", sources=[cite(source, LINE)]))

    assert reason(by_number) == "rejected: bad_value"
    assert f"{source} は URL から取得した原文" in by_number.text
    assert content(by_number.text) == [f"{source}: {URL}"]
    assert reason(kb.remember(CALLER, fact("東京の担当", sources=[cite(URL, LINE)]))) == (
        "rejected: stale_original"
    )
    old = cite(URL, LINE, "2026-11-20")
    assert kb.remember(CALLER, fact("東京の担当", sources=[old])).ok
    assert reason(kb.recheck(CALLER, "c1", cite(source, LINE))) == "rejected: bad_value"
    # URL の無い原文（渡された資料）は、今までどおり番号で引く
    given = kb.write_doc(CALLER, "資料", f"{OTHER}\n", "打ち合わせの文字起こし")
    assert given.ok
    assert kb.recheck(CALLER, "c1", cite("doc:d2", OTHER)).ok


@pytest.mark.parametrize("broken", ["deleted", "head"])
def test_a_document_whose_head_cannot_be_read_is_not_counted(
    kb: KnowledgeBase, home: Home, broken: str
) -> None:
    locator = note(kb)
    old = cite("notes/old.md", "原文の引用", "2026-10-01")
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[old])).ok
    assert kb.recheck(CALLER, "c1", cite(locator, LINE)).ok
    if broken == "deleted":
        (home.docs / "d1.md").unlink()
    else:
        (home.docs / "d1.md").write_text(f"壊れた\n{LINE}\n", encoding="utf-8")
    kb.close()
    reopened = open_knowledge_base(home, FakeClock())
    try:
        assert "確かめた日 2026-10-01" in reopened.history(CALLER, "c1").text
        assert OVERDUE in reopened.search(CALLER, "佐藤").text
    finally:
        reopened.close()


def test_a_claim_with_only_notes_still_counts_a_broken_one(kb: KnowledgeBase, home: Home) -> None:
    locator = note(kb)
    assert kb.remember(
        CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE, "2026-11-20")])
    ).ok
    (home.docs / "d1.md").unlink()

    assert "確かめた日 2026-11-20" in kb.history(CALLER, "c1").text


def test_recheck_with_an_old_date_on_a_new_note_does_not_point_to_at(kb: KnowledgeBase) -> None:
    locator = note(kb)
    assert kb.remember(
        CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE, "2026-10-01")])
    ).ok

    newer = note(kb, f"測り直した: {LINE}\n")

    rechecked = kb.recheck(CALLER, "c1", cite(newer, f"測り直した: {LINE}", "2026-10-02"))

    assert "確かめた日 2026-10-02" in rechecked.text
    # 古い日付で足した新しいまとめは、その日で数える。at を直しても同じまとめでは進まないので、その案内はしない
    assert rechecked.text.splitlines()[1].startswith(
        "期限を過ぎたままなので、要再確認の印は消えない（このまとめは、今回の引用の日で数えた。"
    )
    assert "at に" not in rechecked.text


def test_edit_doc_lists_only_open_claims_whose_quotes_went_away(kb: KnowledgeBase) -> None:
    locator = note(kb)
    for text, quote in [("閉じる主張", LINE), ("東京の主張", LINE), ("大阪の主張", OTHER)]:
        assert kb.remember(CALLER, fact(text, sources=[cite(locator, quote)])).ok
    assert kb.retire(CALLER, "c1", "誤りだった").ok

    reply = edit(kb, locator, old="佐藤", new="高橋")

    assert reply.text.splitlines()[-1].startswith("この書き換えで引用が外れた有効な主張: c2（")


# read_doc の claim


def test_read_doc_with_a_claim_shows_each_quote_in_its_document(kb: KnowledgeBase) -> None:
    body = "\n".join(f"行{n}" for n in range(1, 61)).replace("行30", LINE)
    locator = note(kb, body)
    source = original(kb, f"前置き\n{OTHER}\n", checked="2026-11-25T00:00:00Z")
    sources = [cite(locator, LINE), cite(URL, OTHER), cite("person:山田", "そう言った")]
    assert kb.remember(CALLER, fact("担当の主張", sources=sources)).ok

    reply = kb.read_doc(CALLER, claim="c1")

    assert reply.ok, reply.text
    lines = content(reply.text)
    assert lines[0] == "c1 [事実] 担当の主張"
    heads = [line for line in lines if "の引用「" in line]
    assert heads == [
        f"{locator} の引用「{LINE}」 → {locator} [まとめ] まとめ の 30 行目（全 60 行）",
        f"{URL} の引用「{OTHER}」 → {source} [原文] ページ の 2 行目（全 2 行）",
        "person:山田 の引用「そう言った」: サーバーに本文が無い",
    ]
    numbered = [line.split("\t")[0] for line in lines if "\t" in line]
    assert numbered[:41] == [str(n) for n in range(10, 51)]
    assert numbered[41:] == ["1", "2"]
    call = kb.store.snapshot(with_calls=True).calls[-1]
    assert (call.tool, call.query, call.outcome, call.returned) == ("read_doc", "c1", "ok", (1,))


def test_read_doc_with_a_claim_says_when_the_quote_is_gone(kb: KnowledgeBase, home: Home) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, LINE)])).ok
    edit(kb, locator, old="佐藤", new="高橋")

    reply = kb.read_doc(CALLER, claim="c1")

    assert content(reply.text)[1] == (
        f"{locator} の引用「{LINE}」: {locator} の今の本文に無い"
        "（書き換わったか、ページが変わったか、本文が無い）"
    )


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "rejected: bad_value"),
        ({"doc": "d1", "claim": "c1"}, "rejected: bad_value"),
        ({"claim": "c1", "find": "佐藤"}, "rejected: bad_value"),
        ({"claim": "c1", "from_line": 1}, "rejected: bad_value"),
        ({"claim": "c1", "from_char": 1}, "rejected: bad_value"),
        ({"claim": "1"}, "rejected: bad_value"),
        ({"claim": "c9"}, "rejected: not_found"),
    ],
)
def test_read_doc_needs_either_a_doc_or_a_claim(
    kb: KnowledgeBase, arguments: dict[str, object], expected: str
) -> None:
    note(kb)

    reply = kb.read_doc(CALLER, **arguments)  # type: ignore[arg-type]

    assert reason(reply) == expected
    call = kb.store.snapshot(with_calls=True).calls[-1]
    assert call.query == arguments.get("claim", arguments.get("doc"))
    assert call.returned == ()


def test_read_doc_with_a_claim_looks_past_newer_originals_and_missing_bodies(
    kb: KnowledgeBase, home: Home
) -> None:
    older = original(kb, f"{LINE}\n", checked="2026-11-25T00:00:00Z")
    newer = original(kb, f"{OTHER}\n", checked="2026-11-25T01:00:00Z")
    locator = note(kb)
    sources = [cite(URL, LINE), cite(locator, OTHER)]
    assert kb.remember(CALLER, fact("担当の主張", sources=sources)).ok
    (home.docs / "d3.md").unlink()

    lines = content(kb.read_doc(CALLER, claim="c1").text)

    assert [line for line in lines if "の引用「" in line] == [
        f"{URL} の引用「{LINE}」 → {older} [原文] ページ の 1 行目（全 1 行）"
        f"。旧版（最後に確かめた日時 2026-11-25T00:00:00Z）で、最新の {newer} には無い",
        f"{locator} の引用「{OTHER}」: {locator} の今の本文に無い"
        "（書き換わったか、ページが変わったか、本文が無い）",
    ]


@pytest.mark.parametrize(("newer", "found"), [(4, True), (5, False)])
def test_read_doc_with_a_claim_looks_at_five_originals_at_most(
    kb: KnowledgeBase, newer: int, found: bool
) -> None:
    oldest = original(kb, f"{LINE}\n", checked="2026-11-25T00:00:00Z")
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(URL, LINE)])).ok
    for n in range(newer):
        original(kb, f"{OTHER}{n}\n", checked=f"2026-11-25T0{n + 1}:00:00Z")

    lines = content(kb.read_doc(CALLER, claim="c1").text)

    (line,) = [line for line in lines if "の引用「" in line]
    assert (f"→ {oldest} " in line) is found
    assert ("の今の本文に無い" in line) is not found


@pytest.mark.parametrize(("count", "footer"), [(5, False), (6, True)])
def test_read_doc_with_a_claim_returns_five_quotes_at_most(
    kb: KnowledgeBase, clock: FakeClock, count: int, footer: bool
) -> None:
    rows = [f"{n} 番目の担当は営業部の佐藤さん" for n in range(count)]
    locator = note(kb, "\n".join(rows))
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, rows[0])])).ok
    for row in rows[1:]:
        clock.now += timedelta(days=1)
        assert kb.recheck(CALLER, "c1", cite(locator, row)).ok

    reply = kb.read_doc(CALLER, claim="c1")

    heads = [line for line in content(reply.text) if "の引用「" in line]
    # 新しい順に 5 か所まで
    assert [head.split("「")[1].split(" ")[0] for head in heads] == [
        str(n) for n in reversed(range(count))
    ][:5]
    assert ("か所までを返した" in reply.text) is footer


def test_read_doc_with_a_claim_narrows_the_lines_to_keep_the_quote(kb: KnowledgeBase) -> None:
    rows = [f"{n:02} 行目" + "あ" * 1_500 for n in range(41)]
    rows[20] = LINE + "あ" * 1_500
    locator = note(kb, "\n".join(rows))
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, LINE)])).ok

    reply = kb.read_doc(CALLER, claim="c1")

    assert len(reply.text) <= 10_000
    numbers = [line.split("\t")[0] for line in content(reply.text) if "\t" in line]
    # 引用のある 21 行目を落とさずに、前後を減らす
    assert numbers == ["19", "20", "21", "22", "23"]
    assert reply.text.splitlines()[-1] == (
        "返事の上限に収めるため、当たった行の前後を 2 行までに減らした。"
        "ほかの行は doc と from_line を渡して読む"
    )


def test_read_doc_with_a_claim_is_cut_when_the_quotes_alone_do_not_fit(
    kb: KnowledgeBase, clock: FakeClock
) -> None:
    rows = [f"{n} 番目の担当は営業部の佐藤さん" + "あ" * 3_000 for n in range(6)]
    locator = note(kb, "\n短い行\n".join(rows))
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, rows[0][:17])])).ok
    for row in rows[1:]:
        clock.now += timedelta(days=1)
        assert kb.recheck(CALLER, "c1", cite(locator, row[:17])).ok

    reply = kb.read_doc(CALLER, claim="c1")

    assert len(reply.text) <= 10_000
    numbers = [line.split("\t")[0] for line in content(reply.text) if "\t" in line]
    assert numbers == ["11", "9", "7", "5"]
    assert reply.text.splitlines()[-3:] == [
        "引用は 6 か所あり、新しい 5 か所までを返した（ほかは history c1 で読む）",
        "返事の上限に収めるため、当たった行の前後を 0 行までに減らした。"
        "ほかの行は doc と from_line を渡して読む",
        "返事の上限で、ここから先を省いた。read_doc に文書の番号と find を渡して読む",
    ]


def test_read_doc_with_a_claim_keeps_every_heading_when_no_lines_fit_around(
    kb: KnowledgeBase,
) -> None:
    rows = [f"{n} 番目の担当は営業部の佐藤さん" + "あ" * 3_000 for n in range(1, 8)]
    locator, changed = note(kb, "\n".join(rows)), note(kb)
    sources = [
        *(cite(locator, rows[n][:17]) for n in (1, 3, 5)),
        cite("person:山田", "そう言った"),
        cite(changed, LINE),
    ]
    assert kb.remember(CALLER, fact("担当の主張", sources=sources)).ok
    assert edit(kb, changed, old=LINE, new="消した").ok

    reply = kb.read_doc(CALLER, claim="c1")

    lines = content(reply.text)
    assert lines[0] == "c1 [事実] 担当の主張"
    assert sum("の引用「" in line for line in lines) == 5
    assert [line.split("\t")[0] for line in lines if "\t" in line] == ["2", "4", "6"]
    assert "前後を 0 行までに減らした" in reply.text


def test_read_doc_with_a_claim_cuts_a_long_line_around_the_quote(kb: KnowledgeBase) -> None:
    locator = note(kb, "あ" * 5_000 + LINE + "い" * 5_000)
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, LINE)])).ok

    lines = content(kb.read_doc(CALLER, claim="c1").text)

    (cut,) = (line for line in lines if "\t" in line)
    start = 5_000 - (2_000 - len(LINE)) // 2
    end = start + 2_000
    assert LINE in cut
    # 前後が足りなければ、見出しの文書の番号に、印の位置を足して読む
    assert cut.endswith(
        f"…（{start + 1}〜{end} 字目。全 10,014 字。続きは from_line=1, from_char={end + 1}）"
    )
    rest = kb.read_doc(CALLER, locator, from_line=1, from_char=end + 1)
    assert content(rest.text)[2].startswith("1\t…" + "い" * (10_014 - end) + "（")


def test_read_doc_with_a_claim_fills_the_reply_but_never_passes_the_limit(
    kb: KnowledgeBase,
) -> None:
    lengths = []
    for n, width in enumerate(range(225, 250), 1):
        rows = ["あ" * width for _ in range(41)]
        rows[20] = LINE + "あ" * (width - len(LINE))
        # 似た主張と言われないように、主張ごとに違う字を並べる
        text = "".join(chr(0x4E00 + n * 20 + k) for k in range(10))
        assert kb.remember(CALLER, fact(text, sources=[cite(note(kb, "\n".join(rows)), LINE)])).ok
        lengths.append(len(kb.read_doc(CALLER, claim=f"c{n}").text))

    assert 9_600 < max(lengths) <= 10_000


def test_edit_doc_reports_the_lines_of_a_new_text_ending_with_a_newline(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb, "一\n二\n三\n")

    reply = edit(kb, locator, old="二\n", new="弐\n")

    assert reply.text.splitlines()[0] == "doc:d1 を書き換えた（版 2。2〜2 行目。全 3 行）"


def test_edit_doc_refuses_when_the_folder_cannot_be_written(kb: KnowledgeBase, home: Home) -> None:
    locator = note(kb)
    home.docs.chmod(0o500)
    try:
        reply = kb.edit_doc(CALLER, locator, new="足す", append=True)
    finally:
        home.docs.chmod(0o700)

    assert reason(reply) == "rejected: write_failed"
    assert last_outcome(kb) == "write_failed"
    assert kb.docs.body(1) == f"{LINE}\n{OTHER}\n"


def test_edit_doc_still_succeeds_when_the_copy_cannot_be_written(
    kb: KnowledgeBase, home: Home
) -> None:
    locator = note(kb)
    (home.kb / "docs" / "d1.md.tmp").mkdir(parents=True)

    reply = kb.edit_doc(CALLER, locator, new="足す", append=True)

    assert reply.ok
    assert reply.text.splitlines()[-1].startswith("まとめの書き出しに失敗した")


def test_edit_doc_lists_broken_claims_in_number_order(kb: KnowledgeBase) -> None:
    locator = note(kb)
    for n in range(11):
        assert kb.remember(
            CALLER,
            fact(
                f"主張 {n} 番は別物",
                sources=[cite(locator, LINE)],
                distinct_from=[f"c{i}" for i in range(1, n + 1)],
            ),
        ).ok

    reply = edit(kb, locator, old="佐藤", new="高橋")

    listed = reply.text.splitlines()[-1].split(": ")[1].split("（")[0]
    assert listed == "、".join(f"c{n}" for n in range(1, 12))


def test_reading_does_not_mark_quotes_that_are_still_there(
    kb: KnowledgeBase, capsys: pytest.CaptureFixture[str]
) -> None:
    locator = note(kb)
    original(kb, f"{OTHER}\n", checked="2026-11-25T00:00:00Z", via="given")
    sources = [cite(locator, LINE), cite(URL, OTHER)]
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=sources)).ok
    capsys.readouterr()

    assert main(["read"]) == 0

    (line,) = [line for line in capsys.readouterr().out.splitlines() if "c1" in line]
    assert line.endswith(f"{GIVEN}: {URL}")
    assert OFF not in line


def test_a_path_that_is_also_an_origin_is_not_checked(kb: KnowledgeBase) -> None:
    # 取得元に同じ文字列を持つ文書があっても、ファイルのパスの出所は照合しない
    assert kb.write_doc(CALLER, "資料", f"{LINE}\n", "notes/memo.md").ok

    assert kb.remember(CALLER, fact("メモの主張", sources=[cite("notes/memo.md", "短い")])).ok


def test_each_source_is_judged_by_its_own_newest_day(kb: KnowledgeBase, clock: FakeClock) -> None:
    locator = note(kb)
    sources = [cite(locator, LINE), cite("notes/other.md", "別の出所の引用")]
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=sources)).ok
    clock.now += timedelta(days=1)
    # ほかの出所の引用が新しくても、まとめへの引用はまとめの中で一番新しい日のものを見る
    assert kb.recheck(CALLER, "c1", cite("notes/other.md", "別の出所の引用")).ok

    edit(kb, locator, old="佐藤", new="高橋")

    assert marks(kb, "佐藤") == [f"{OFF}: {locator}"]


@pytest.mark.parametrize(("doc", "new", "append"), [(" ", "x", True), ("d1", "", True)])
def test_edit_doc_needs_a_doc_and_something_to_append(
    kb: KnowledgeBase, doc: str, new: str, append: bool
) -> None:
    note(kb)

    reply = kb.edit_doc(CALLER, doc, new=new, append=append)

    assert reply.text.splitlines()[:2] == [
        "rejected: bad_value",
        "bad_value: doc に、書き換えるまとめの番号（doc:d12）を渡す"
        if doc == " "
        else "bad_value: new に、末尾に足す文字列を渡す",
    ]


def test_appending_after_a_last_line_without_a_newline_counts_the_new_line(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb, "一\n二")

    reply = kb.edit_doc(CALLER, locator, new="三", append=True)

    assert reply.text.splitlines()[0] == "doc:d1 を書き換えた（版 2。3〜3 行目。全 3 行）"


@pytest.mark.parametrize(("added", "skipped"), [(8, None), (9, 1)])
def test_an_edit_is_split_only_when_lines_are_left_between_its_ends(
    kb: KnowledgeBase, added: int, skipped: int | None
) -> None:
    locator = note(kb, "".join(f"前 {n}\n" for n in range(5)))

    reply = kb.edit_doc(
        CALLER, locator, new="\n".join(f"足 {n}" for n in range(added)), append=True
    )

    lines = content(reply.text)
    numbers = [int(line.split("\t")[0]) for line in lines if "\t" in line]
    gaps = [line for line in lines if line.startswith("…（間の")]
    if skipped is None:
        assert gaps == []
        assert numbers == list(range(3, 6 + added))
    else:
        assert gaps == [f"…（間の {skipped} 行は read_doc の from_line=10 で読む）"]
        assert numbers == [*range(3, 10), *range(11, 6 + added)]


def test_a_quote_from_a_given_source_document_counts_for_the_checked_day(
    kb: KnowledgeBase,
) -> None:
    old = cite("notes/old.md", "原文の引用", "2026-10-01")
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[old])).ok
    assert kb.write_doc(CALLER, "資料", f"{LINE}\n", "打ち合わせの文字起こし").ok

    rechecked = kb.recheck(CALLER, "c1", cite("doc:d1", LINE))

    assert "確かめた日 2026-11-25" in rechecked.text
    assert marks(kb, "佐藤") == []


@pytest.mark.parametrize(("zone", "ok"), [(JST, True), (UTC, False)])
def test_recheck_counts_the_checked_day_in_the_machine_time_zone(
    kb: KnowledgeBase, clock: FakeClock, zone: timezone, ok: bool
) -> None:
    original(kb, f"{LINE}\n", checked="2026-11-24T16:00:00Z")
    assert kb.remember(CALLER, fact("東京の担当", sources=[cite(URL, LINE, "2026-11-24")])).ok
    clock.now = datetime(2026, 11, 25, 10, 0, tzinfo=JST).astimezone(zone)

    assert kb.recheck(CALLER, "c1", cite(URL, LINE)).ok is ok


# 見分けのつかない字（ADR 0025）


def test_a_quote_typed_with_plain_spaces_matches_an_original_with_no_break_spaces(
    kb: KnowledgeBase,
) -> None:
    # arXiv の HTML 版では、図表の番号の前の空白が U+00A0 になっている
    original(kb, "前置き\nas shown in Table\u00a0II and Figure\u00a07.\n", "2026-11-25T00:00:00Z")
    quote = "as shown in Table II and Figure 7."

    assert kb.remember(CALLER, fact("表の主張", sources=[cite(URL, quote)])).ok
    assert marks(kb, "表の主張") == []
    heads = [line for line in content(kb.read_doc(CALLER, claim="c1").text) if "の引用「" in line]
    assert heads == [f"{URL} の引用「{quote}」 → doc:d1 [原文] ページ の 2 行目（全 2 行）"]


@pytest.mark.parametrize(
    "quote",
    [
        "The model's \"fast mode\" isn't available in the EU - yet.",
        "The model’s “fast mode” isn’t available in the EU — yet.",
        "Use the non-streaming API for the first workflow",
    ],
)
def test_a_quote_typed_with_plain_punctuation_matches_an_english_original(
    kb: KnowledgeBase, quote: str
) -> None:
    body = (
        "The model’s “fast mode” isn’t available in the EU — yet.\n"
        "Use the non‑streaming API for the ﬁrst workﬂow.\n"
    )
    original(kb, body, "2026-11-25T00:00:00Z")

    assert kb.remember(CALLER, fact("モードの主張", sources=[cite(URL, quote)])).ok
    assert marks(kb, "モードの主張") == []
    # 引用は書いたまま、原文も取ったままで残す
    assert f"「{quote}」" in kb.read_doc(CALLER, claim="c1").text
    assert kb.docs.body(1) == body


def test_a_new_quote_that_glues_two_table_cells_is_refused(kb: KnowledgeBase) -> None:
    # 12 と 34 のマスを、原文に無い 1234 として通さない（ADR 0026）
    original(kb, "売上（百万円）の合計は\t12\t34\n", "2026-11-25T00:00:00Z")

    glued = kb.remember(
        CALLER, fact("売上の主張", sources=[cite(URL, "売上（百万円）の合計は1234")])
    )

    assert reason(glued) == "rejected: quote_not_found"
    spaced = cite(URL, "売上（百万円）の合計は 12 34")
    assert kb.remember(CALLER, fact("売上の主張", sources=[spaced])).ok


@pytest.mark.parametrize("quote", ["東京の担当は営業部\u200b", "\u200b東京の担当は営業部"])
def test_invisible_characters_do_not_count_toward_the_ten_characters(
    kb: KnowledgeBase, quote: str
) -> None:
    locator = note(kb)

    remembered = kb.remember(CALLER, fact("担当の主張", sources=[cite(locator, quote)]))

    assert reason(remembered) == "rejected: quote_not_found"
    assert "見えない字を除いて 10 字以上" in remembered.text


def test_edit_doc_finds_old_typed_with_plain_spaces_and_replaces_the_span_in_the_body(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb, "表\u00a01 を見る\n表\u00a02 を見る\n")

    assert edit(kb, locator, old="表 1 を", new="表 3 を").ok
    assert kb.docs.body(1) == "表 3 を見る\n表\u00a02 を見る\n"


def test_edit_doc_counts_places_that_differ_only_in_look_alike_spaces_as_two(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb, "表 1 を見る\n表\u00a01 を見る\n")

    assert reason(edit(kb, locator, old="表 1 を見る", new="x")) == "rejected: ambiguous"


@pytest.mark.parametrize(("unlink", "where"), [(False, " には無い"), (True, " の本文は読めない")])
def test_read_doc_with_a_claim_does_not_say_missing_when_the_newest_is_unreadable(
    kb: KnowledgeBase, home: Home, unlink: bool, where: str
) -> None:
    older = original(kb, f"{LINE}\n", checked="2026-11-25T00:00:00Z", via="given")
    newer = original(kb, f"{OTHER}\n", checked="2026-11-25T01:00:00Z")
    assert kb.remember(CALLER, fact("担当の主張", sources=[cite(URL, LINE)])).ok
    if unlink:
        (home.docs / f"{newer.removeprefix('doc:')}.md").unlink()

    lines = content(kb.read_doc(CALLER, claim="c1").text)

    assert [line for line in lines if "の引用「" in line] == [
        f"{URL} の引用「{LINE}」 → {older} [原文] ページ の 1 行目（全 1 行）"
        f"。旧版（渡された本文、置いた日時 2026-11-25T00:00:00Z）で、最新の {newer}{where}"
    ]


def test_a_note_recheck_on_a_claim_within_its_deadline_does_not_talk_about_the_mark(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb)
    # 出所は今日読んだファイルで、期限内。まとめの引用は数えないが、要再確認の印は付いていない
    assert kb.remember(
        CALLER, fact("東京の担当は佐藤さん", sources=[cite("notes/a.md", "原文")])
    ).ok

    rechecked = kb.recheck(CALLER, "c1", cite(locator, LINE))

    assert rechecked.text.splitlines()[1].startswith("まとめ以外の出所がある主張では、")


def test_a_new_note_on_the_same_day_is_counted_and_not_called_a_re_citation(
    kb: KnowledgeBase,
) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE)])).ok
    newer = note(kb, f"測り直した: {LINE}\n")

    # 確かめた日は同じ日のままだが、初めて引くまとめなので、引き直しとは言わない
    rechecked = kb.recheck(CALLER, "c1", cite(newer, f"測り直した: {LINE}"))

    assert "確かめた日 2026-11-25" in rechecked.text
    assert rechecked.text.splitlines()[1].startswith("今回の出所もまとめだけで")


def test_a_new_note_on_a_claim_with_other_sources_points_only_to_primary_sources(
    kb: KnowledgeBase,
) -> None:
    first = note(kb)
    sources = [cite("notes/a.md", "原文"), cite(first, LINE)]
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=sources)).ok
    newer = note(kb, f"測り直した: {LINE}\n")

    rechecked = kb.recheck(CALLER, "c1", cite(newer, f"測り直した: {LINE}"))

    # まとめ以外の出所があるので、新しいまとめを書いても進まない。その直し方は案内しない
    assert rechecked.text.splitlines()[1].startswith("まとめ以外の出所がある主張では、")
    assert "新しいまとめ" not in rechecked.text


def test_citing_one_of_two_notes_again_is_a_re_citation(kb: KnowledgeBase) -> None:
    first, second = note(kb), note(kb, f"二つ目: {LINE}\n")
    sources = [cite(first, LINE), cite(second, f"二つ目: {LINE}")]
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=sources)).ok

    rechecked = kb.recheck(CALLER, "c1", cite(first, OTHER))

    # 期限内なので印の話はせず、引き直しでは進まないことだけを言う
    assert rechecked.text.splitlines()[1] == (
        "同じまとめを引き直しただけでは、確かめた日は進まない。原文（URL など）・コマンドの出力・人の発言を"
        "読み直して recheck するか、測り直した結果を新しいまとめに書き、それを出所に recheck する"
    )


def test_a_primary_source_recheck_on_a_note_claim_adds_no_note_advice(kb: KnowledgeBase) -> None:
    locator = note(kb)
    assert kb.remember(CALLER, fact("東京の担当は佐藤さん", sources=[cite(locator, LINE)])).ok

    rechecked = kb.recheck(CALLER, "c1", cite("notes/a.md", "原文"))

    assert len(rechecked.text.splitlines()) == 1
