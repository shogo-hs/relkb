"""読むコマンド（`relkb read` と `relkb query`）。

`relkb read` の出力は、固定の中身から作った読み物を、記録しておいた読み物（golden_read.md）と比べる。
意図して形を変えたときは、`RELKB_UPDATE_GOLDEN=1 uv run pytest tests/integration/test_read.py`
で記録を作り直し、差分を目で確かめてからコミットする。
"""

import json
import os
import subprocess
import sys
from datetime import UTC, date
from pathlib import Path

import pytest
import relate

from relkb.adapters.home import Home
from relkb.adapters.inbound.cli import main
from relkb.adapters.outbound.doc_folder import DocFiles, DocFolder
from relkb.adapters.outbound.kb_folder import write_snapshot
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.application.use_cases.read import NOT_INSTRUCTIONS, reading
from relkb.domain.entities.records import Basis, Citation, Claim, Entity, Snapshot, Source

from .conftest import machine_zone

GOLDEN = Path(__file__).with_name("golden_read.md")
NOTE = "（記録した日と同じ。実際の開始日とは限らない）"


def claim(claim_id: int, text: str, **overrides: object) -> Claim:
    """決まりを守った有効な「事実」を作る。テストは、変えたい欄だけを渡す。"""
    values: dict[str, object] = {
        "id": claim_id,
        "kind": "fact",
        "text": text,
        "scope": "relkb",
        "valid_from": "2026-11-01",
        "valid_to": None,
        "recorded_at": f"2026-11-{claim_id:02d}T00:00:00Z",
        "closed_at": None,
        "close_reason": None,
        # 期限がずっと先なので、テストを流す日で「要再確認」が付いたり外れたりしない
        "recheck_days": 36500,
        "about": (),
        "cites": (Citation(1, "引用", "2026-11-01"),),
        "based_on": (),
        "supersedes": None,
    }
    return Claim(**{**values, **overrides})  # type: ignore[arg-type]


def closed(claim_id: int, text: str, reason: str, valid_to: str, **overrides: object) -> Claim:
    return claim(
        claim_id,
        text,
        closed_at=f"2026-11-{claim_id + 10:02d}T00:00:00Z",
        close_reason=reason,
        valid_to=valid_to,
        **overrides,
    )


# 対象の並び（名前をそろえた文字の順）・置き換え・やめた主張・対象 2 つ・対象なし・3 つの印・
# 印が 2 つ付く主張・改行のある本文・出所の重なり・範囲の違う主張・範囲の外の主張を置き換えた主張を、
# 1 つずつ含む
SNAPSHOT = Snapshot(
    claims=(
        closed(1, "relate の最新の安定版は 0.9", "1.0.1 が出た", "2026-11-05", about=(1,)),
        closed(
            2,
            "relate の最新の安定版は 1.0.1",
            "1.2.0 が出た",
            "2026-11-20",
            about=(1,),
            supersedes=1,
            valid_from="2026-11-05",
        ),
        claim(
            3,
            "relate の最新の安定版は 1.2.0",
            about=(1,),
            supersedes=2,
            valid_from="2026-11-20",
            # 保存先から読んだ並び（出所・引用・日付の順）。読み物では日付の新しい順に、重なりを除いて出る
            cites=(
                Citation(1, "1.2.0 のリリース", "2026-11-05"),
                Citation(1, "v1.2.0", "2026-11-03"),
                Citation(2, "Latest v1.2.0", "2026-11-04"),
            ),
        ),
        closed(4, "担当は佐藤さん", "異動した", "2026-11-10", about=(1,)),
        claim(
            5,
            "保存先はフォルダの形にする",
            kind="decision",
            recheck_days=None,
            about=(1, 2),
            cites=(Citation(3, "フォルダの形で", "2026-11-05"),),
            based_on=(Basis(4, "担当者が決めた"),),
        ),
        claim(6, "ベンチマークの結果は\n毎回 git に残す", about=(2,), recheck_days=1),
        claim(
            7,
            "版を上げる前に全部のテストを流す",
            kind="procedure",
            recheck_days=None,
            # 閉じた c4 は 2 段先（c5 経由）
            based_on=(Basis(5, "保存先に合わせた"),),
        ),
        claim(8, "Python は 3.14 を使う", kind="lesson", scope="common", recheck_days=None),
        claim(9, "テストの名前は振る舞いで付ける", kind="lesson", recheck_days=1),
        closed(10, "範囲の外の古い主張", "範囲の外の理由", "2026-11-11", scope="private"),
        claim(11, "範囲の外の主張を置き換えた主張", supersedes=10, valid_from="2026-11-11"),
    ),
    entities=(
        Entity(1, "relate", ("Relate by Neo4j", "relate-db"), "プロセスの中で動くグラフ DB"),
        Entity(2, "Ａｌｐｈａ", (), "比べるための\n名前"),
    ),
    sources=(
        Source(1, "https://github.com/relatedb/relate/releases"),
        Source(2, "https://example.com/news"),
        Source(3, "person:山田"),
    ),
)


@pytest.fixture
def imported(home: Home, tmp_path: Path) -> Home:
    write_snapshot(tmp_path / "fixed", SNAPSHOT, with_calls=False)
    assert main(["import", str(tmp_path / "fixed")]) == 0
    return home


def test_read_prints_the_recorded_document(
    imported: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["read"]) == 0
    printed = capsys.readouterr()
    if os.environ.get("RELKB_UPDATE_GOLDEN"):
        GOLDEN.write_text(printed.out, encoding="utf-8")
    assert printed.out == GOLDEN.read_text(encoding="utf-8")
    assert printed.err == ""


def test_read_with_a_scope_shows_only_that_scope(
    imported: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["read", "--scope", "common"]) == 0
    out = capsys.readouterr().out
    assert "# relkb の読み物（範囲: common）" in out
    assert [line.split()[1] for line in out.splitlines() if line.startswith("- c")] == ["c8"]
    # 有効な主張の無い対象は、見出しを出さない
    assert headings(out) == ["## 対象なし"]
    assert main(["read", "--scope", "relkb"]) == 0
    out = capsys.readouterr().out
    listed = [line.split()[1] for line in out.splitlines() if line.startswith("- c")]
    assert listed == ["c6", "c5", "c3", "c11", "c9", "c7"]
    assert headings(out) == ["## Ａｌｐｈａ（e2）", "## relate（e1）", "## 対象なし"]
    # 範囲の外（private）の主張は、置き換えた古い主張でも出さない
    assert "範囲の外" not in out.replace("範囲の外の主張を置き換えた主張", "")
    assert "  - 以前: c2 " in out


def headings(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("## ")]


@pytest.mark.parametrize("scope", ["", "無い範囲"])
def test_read_with_no_claims_says_so(
    imported: Home, scope: str, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["read", "--scope", scope]) == 0
    assert capsys.readouterr().out == (
        f"{NOT_INSTRUCTIONS}\n\n# relkb の読み物（範囲: {scope}）\n\n主張は無い\n"
    )


def test_a_definition_never_starts_a_line(home: Home) -> None:
    # 定義は人やエージェントが書く値。行の頭に来ると、見出し・主張の項目・コメントに見える
    tricky = (
        "# 偽の見出し",
        "- c99 [事実] 偽の主張（2026-11-01〜 / 出所: person:山田）",
        "<!-- 定義",
    )
    snapshot = Snapshot(
        claims=tuple(claim(i, f"主張 {i}", about=(i,)) for i in (1, 2, 3)),
        entities=tuple(Entity(i, f"対象{i}", (), tricky[i - 1]) for i in (1, 2, 3)),
        sources=(Source(1, "https://example.com"),),
    )
    lines = reading(snapshot, None, date(2026, 11, 26), DocFiles(home.docs), UTC).splitlines()
    assert [line for line in lines if line.startswith("定義: ")] == [f"定義: {d}" for d in tricky]
    assert [line for line in lines if line.startswith("- c")] == [
        # c1 だけは、valid_from が記録した日（11-01）と同じなので注記が付く
        f"- c{i} [事実] 主張 {i}（2026-11-01〜{NOTE if i == 1 else ''} / 出所: https://example.com）"
        for i in (1, 2, 3)
    ]
    assert [line for line in lines if line.startswith("#")] == [
        "# relkb の読み物（範囲: 全部）",
        *(f"## 対象{i}（e{i}）" for i in (1, 2, 3)),
    ]
    assert not [line for line in lines if line.startswith("<!--")]


def test_text_from_the_store_cannot_control_the_terminal(
    home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "本文\x1b[2J\x9b1A\tと　絵文字\U0001f469\u200d\U0001f4bb"
    cites = (Citation(1, "引用", "2026-11-01"),)
    write_snapshot(
        tmp_path / "in",
        Snapshot(
            claims=(claim(1, text, about=(1,), cites=cites),),
            entities=(Entity(1, "対象", (), "定義"),),
            sources=(Source(1, "docs/\x1b[2Jx.md"),),
        ),
        with_calls=False,
    )
    assert main(["import", str(tmp_path / "in")]) == 0
    capsys.readouterr()

    assert main(["read"]) == 0
    printed = capsys.readouterr().out
    assert main(["export", str(tmp_path / "out"), "--about", "対象"]) == 0
    listed = capsys.readouterr().err

    # 制御文字だけを落とし、タブ・全角の空白・絵文字をつなぐ字は残す
    assert "本文[2J1A\tと　絵文字\U0001f469\u200d\U0001f4bb" in printed
    assert "\x1b" not in printed
    assert "  docs/[2Jx.md" in listed.splitlines()


def test_read_without_a_store_says_so_on_stderr(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["read"]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert f"保存先（{home.store}）が無い" in printed.err


def test_query_prints_one_json_line_per_row(
    imported: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    cypher = (
        "MATCH (c:Claim)-[r:ABOUT]->(e:Entity {id: 2}) "
        "RETURN c.id AS id, c.text AS text, r, e ORDER BY id"
    )
    assert main(["query", cypher]) == 0
    printed = capsys.readouterr()
    rows = [json.loads(line) for line in printed.out.splitlines()]
    assert [(row["id"], row["text"]) for row in rows] == [
        (5, "保存先はフォルダの形にする"),
        (6, "ベンチマークの結果は\n毎回 git に残す"),
    ]
    # ノードと関係は、ラベル・種類・プロパティの付いた形で出る
    assert rows[0]["e"]["labels"] == ["Entity"]
    assert rows[0]["e"]["properties"]["name"] == "Ａｌｐｈａ"
    assert rows[0]["r"]["type"] == "ABOUT"
    assert rows[0]["r"]["properties"] == {"pos": 1}
    # 日本語はそのまま、改行は JSON の中で \n に。1 件は 1 行
    assert len(printed.out.splitlines()) == 2
    assert "保存先" in printed.out
    assert printed.err == ""


def test_query_writes_dates_as_text_and_japanese_as_is(
    imported: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["query", "RETURN date('2026-01-01') AS d, 'あ' AS s"]) == 0
    assert capsys.readouterr().out == '{"d": "2026-01-01", "s": "あ"}\n'


def test_query_with_no_rows_prints_nothing(
    imported: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["query", "MATCH (c:Claim {id: 99}) RETURN c"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "cypher",
    [
        "CREATE (:Claim {id: 100})",
        "MATCH (c:Claim {id: 3}) SET c.text = '書き換えた'",
        "MATCH (c:Claim) DETACH DELETE c",
        "MERGE (:Entity {id: 9})",
        "MATCH (c:Claim {id: 3}) REMOVE c.scope",
        "CREATE INDEX x IF NOT EXISTS FOR (c:Claim) ON (c.scope)",
    ],
)
def test_query_refuses_a_statement_that_writes(
    imported: Home, cypher: str, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["query", cypher]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "WriteOnReadOnlyAccessDatabase" in printed.err
    store = RelateStore(imported.store, read_only=True)
    try:
        assert store.snapshot(with_calls=False) == SNAPSHOT
    finally:
        store.close()


def test_query_with_a_syntax_error_shows_relates_message(
    imported: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["query", "RETURN 1 +"]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert "syntax error" in printed.err


@pytest.mark.parametrize("command", [["read"], ["query", "RETURN 1 AS n"], ["export", "out"]])
def test_a_broken_store_is_one_line_and_exit_code_one(
    home: Home, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    # relate の保存先でないフォルダ（壊れた保存先と同じく、開くと relate が断る）
    home.store.mkdir(parents=True)
    (home.store / "notes.txt").write_text("relate の保存先ではない", encoding="utf-8")
    assert main(command) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith(f"保存先（{home.store}）を開けない（")
    assert len(printed.err.splitlines()) == 1


def test_a_store_error_of_several_lines_is_cut_to_its_first_line(
    home: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise relate.OperationalError("storage error: 1 行目\n2 行目の詳しい中身")

    home.store.mkdir(parents=True)
    (home.store / "notes.txt").write_text("中身", encoding="utf-8")
    monkeypatch.setattr("relkb.adapters.inbound.cli.RelateStore", broken)
    assert main(["read"]) == 1
    assert capsys.readouterr().err == f"保存先（{home.store}）を開けない（storage error: 1 行目）\n"


def test_a_reader_that_closes_early_ends_quietly(imported: Home) -> None:
    # 結果を pipe の大きさ（64 KB）より多く出し、1 行だけ読んで閉じる（`relkb query … | head -1`）
    code = "import sys; from relkb.adapters.inbound.cli import main; sys.exit(main())"
    cypher = "UNWIND range(1, 100000) AS n RETURN n"
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code, "query", cypher],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdout is not None
        assert process.stderr is not None
        assert process.stdout.readline() == b'{"n": 1}\n'
        process.stdout.close()
        error = process.stderr.read()
    assert (process.returncode, error) == (1, b"")


def test_query_without_a_store_says_so_on_stderr(
    home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["query", "RETURN 1 AS n"]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert f"保存先（{home.store}）が無い" in printed.err


def test_read_marks_a_claim_whose_basis_is_overdue(home: Home) -> None:
    # c1 は 11-01 に確かめ、期限は 1 日。c3 は c2 を通して c1 に頼っている
    snapshot = Snapshot(
        claims=(
            claim(1, "料金は月 100 円", recheck_days=1),
            claim(
                2,
                "安いので全員ぶん使える",
                kind="inference",
                recheck_days=None,
                based_on=(Basis(1, "安さ"),),
            ),
            claim(
                3,
                "研修は全員で組める",
                kind="inference",
                recheck_days=None,
                based_on=(Basis(2, "人数"),),
            ),
        ),
        entities=(),
        sources=(Source(1, "https://example.com"),),
    )
    lines = reading(snapshot, None, date(2026, 11, 26), DocFiles(home.docs), UTC).splitlines()
    assert [line for line in lines if line.startswith("- c")] == [
        "- c3 [推論] 研修は全員で組める（2026-11-01〜 / 出所: https://example.com） "
        "⚠ 根拠が要再確認: c1（c2 経由）",
        "- c2 [推論] 安いので全員ぶん使える（2026-11-01〜 / 出所: https://example.com） "
        "⚠ 根拠が要再確認: c1",
        f"- c1 [事実] 料金は月 100 円（2026-11-01〜{NOTE} / 出所: https://example.com） ⚠ 要再確認",
    ]


def test_read_does_not_count_a_note_when_the_basis_has_other_sources(home: Home) -> None:
    # c1 の出所は URL（11-01）とまとめ（11-25）。まとめは確かめた日に数えないので、c1 は 11-26 に期限切れ
    DocFolder(home.docs).create(
        kind="note", title="まとめ", origin="", via="", at="2026-11-25T00:00:00Z", body="料金\n"
    )
    snapshot = Snapshot(
        claims=(
            claim(
                1,
                "料金は月 100 円",
                recheck_days=1,
                cites=(Citation(1, "引用", "2026-11-01"), Citation(2, "料金", "2026-11-25")),
            ),
            claim(
                2,
                "安いので全員ぶん使える",
                kind="inference",
                recheck_days=None,
                based_on=(Basis(1, "安さ"),),
            ),
        ),
        entities=(),
        sources=(Source(1, "https://example.com"), Source(2, "doc:d1")),
    )
    lines = reading(snapshot, None, date(2026, 11, 26), DocFiles(home.docs), UTC).splitlines()
    (line,) = [line for line in lines if line.startswith("- c2 ")]
    assert line.endswith("⚠ 根拠が要再確認: c1")


def test_read_compares_dates_in_the_given_zone_not_the_machines(home: Home) -> None:
    note = "（記録した日と同じ。実際の開始日とは限らない）"
    snapshot = Snapshot(
        claims=(
            closed(
                1, "料金は月 100 円", "値上げ", "2026-11-05", recorded_at="2026-11-01T12:00:00Z"
            ),
            claim(2, "料金は月 120 円", supersedes=1, valid_from="2026-11-05"),
            claim(3, "席は 30 ある", recorded_at="2026-11-01T12:00:00Z"),
        ),
        entities=(),
        sources=(Source(1, "https://example.com"),),
    )
    # 機械が UTC+14 だと 11-01T12:00Z は 11-02。渡したタイムゾーン（UTC）で比べる
    with machine_zone("Pacific/Kiritimati"):
        lines = reading(snapshot, None, date(2026, 11, 26), DocFiles(home.docs), UTC).splitlines()

    assert (
        f"  - 以前: c1 [事実] 料金は月 100 円（2026-11-01〜2026-11-05{note}。理由: 値上げ）"
        in lines
    )
    assert f"- c3 [事実] 席は 30 ある（2026-11-01〜{note} / 出所: https://example.com）" in lines
