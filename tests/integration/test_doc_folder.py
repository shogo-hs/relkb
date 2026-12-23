import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from relkb.adapters.outbound.doc_folder import DocFiles, DocFolder, parse_head, render
from relkb.domain.entities.documents import DocMeta
from relkb.domain.services.rules import MAX_DOC_ID

AT = "2026-11-25T12:00:00Z"
LATER = "2026-11-26T12:00:00Z"


def note(folder: DocFolder, title: str = "題", body: str = "本文\n") -> DocMeta:
    return folder.create(kind="note", title=title, origin="", via="", at=AT, body=body)


def test_create_writes_the_head_line_and_the_body(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")

    meta = folder.create(
        kind="source", title="題 --> 続き", origin="渡された資料", via="given", at=AT, body="1\n2"
    )

    assert meta == DocMeta(1, "source", "題 --> 続き", "渡された資料", "given", AT, AT)
    head, body = (tmp_path / "docs" / "d1.md").read_text(encoding="utf-8").split("\n", 1)
    assert head.startswith("<!-- relkb {")
    assert head.endswith("} -->")
    assert json.loads(head.removeprefix("<!-- relkb ").removesuffix(" -->")) == {
        "kind": "source",
        "title": "題 --> 続き",
        "origin": "渡された資料",
        "via": "given",
        "created_at": AT,
        "updated_at": AT,
        "rev": 1,
    }
    assert body == "1\n2"
    # 題に --> が入っていても、1 行目は読める
    assert folder.body(1) == "1\n2"
    assert folder.by_origin("渡された資料") == [1]
    assert folder.by_origin("") == []
    assert folder.notes() == []
    # 書きかけの一時ファイルは残らない
    assert sorted(path.name for path in (tmp_path / "docs").iterdir()) == ["d1.md"]


def test_numbers_go_up_from_the_files_and_the_floor(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    assert [note(folder).id, note(folder).id] == [1, 2]
    assert folder.notes() == [1, 2]

    # 保存先の出所が d9 を指していれば、ファイルが無くても 10 から振る
    assert note(DocFolder(tmp_path / "docs", floor=9)).id == 10
    # ファイルの最大のほうが大きければ、そちらから
    assert note(DocFolder(tmp_path / "docs", floor=3)).id == 11


def test_a_name_taken_after_start_moves_the_number_on(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    # 表を作ったあとで、横から同じ名前のファイルが置かれた
    (tmp_path / "docs" / "d1.md").write_text("先に置かれた\n", encoding="utf-8")
    (tmp_path / "docs" / "d3.md").write_text("これも\n", encoding="utf-8")

    # 1 つずつ進める（d2 が空いていればそこに置く）
    assert note(folder).id == 2
    # 既にあるファイルは上書きしない
    assert (tmp_path / "docs" / "d1.md").read_text(encoding="utf-8") == "先に置かれた\n"
    assert note(folder).id == 4


def test_start_reads_only_well_named_files_and_treats_a_broken_head_as_no_body(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    first = DocFolder(docs)
    note(first, "一つ目")
    note(first, "二つ目")
    (docs / "d2.md").write_text("壊れた 1 行目\n本文\n", encoding="utf-8")
    (docs / "d5.md").write_bytes(b"\xff\xfe\n")
    (docs / "notes.md").write_text("x", encoding="utf-8")
    (docs / "d05.md").write_text("x", encoding="utf-8")
    (docs / "d7.md").mkdir()
    (docs / ".relkb-tmp-abc").write_text("書きかけ", encoding="utf-8")

    folder = DocFolder(docs)

    assert (folder.ignored, folder.broken) == (3, 2)
    assert folder.meta(1) is not None
    assert (folder.meta(2), folder.body(2), folder.file_text(2)) == (None, None, None)
    # 前回の書きかけは消す
    assert not (docs / ".relkb-tmp-abc").exists()
    # 1 行目が読めないファイルの番号も、使い回さない
    assert note(folder).id == 6


def test_a_file_gone_while_running_has_no_body(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    note(folder)
    (tmp_path / "docs" / "d1.md").unlink()

    assert folder.meta(1) is not None
    assert folder.body(1) is None
    assert folder.file_text(1) is None
    assert folder.read(1) is None


def test_read_returns_what_is_on_disk_now(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    meta = note(folder)
    path = tmp_path / "docs" / "d1.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace('"題"', '"直した題"').replace("本文", "直した"), encoding="utf-8")

    # 表は、最後に書いたときの欄のまま
    assert folder.read(1) == (replace(meta, title="直した題"), "直した\n")
    assert folder.meta(1) == meta


def test_a_head_broken_while_running_has_no_body(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    note(folder)
    note(folder)
    (tmp_path / "docs" / "d1.md").write_text("1 行目だけで改行が無い", encoding="utf-8")
    (tmp_path / "docs" / "d2.md").write_text("<!-- relkb {} -->\n本文", encoding="utf-8")

    assert folder.body(1) is None and folder.read(1) is None
    assert folder.body(2) is None and folder.read(2) is None


def test_replace_swaps_the_whole_file_and_the_table(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    meta = folder.create(kind="source", title="題", origin="古い", via="given", at=AT, body="前")
    before = (tmp_path / "docs" / "d1.md").stat().st_ino

    folder.replace(replace(meta, origin="新しい", updated_at=LATER), "後\n")

    assert folder.body(1) == "後\n"
    assert folder.meta(1) == replace(meta, origin="新しい", updated_at=LATER)
    assert (folder.by_origin("古い"), folder.by_origin("新しい")) == ([], [1])
    # 一時ファイルからの差し替え（同じファイルを開いて書き直さない）
    assert (tmp_path / "docs" / "d1.md").stat().st_ino != before
    assert sorted(path.name for path in (tmp_path / "docs").iterdir()) == ["d1.md"]
    # 開き直しても同じ表になる
    again = DocFolder(tmp_path / "docs")
    assert again.meta(1) == folder.meta(1)


def test_by_origin_lists_the_newest_first(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    for _ in range(3):
        folder.create(kind="source", title="題", origin="同じ資料", via="given", at=AT, body="x")
    note(folder)

    assert folder.by_origin("同じ資料") == [3, 2, 1]
    assert DocFolder(tmp_path / "docs").by_origin("同じ資料") == [3, 2, 1]


def test_a_write_that_fails_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = DocFolder(tmp_path / "docs")

    def fail(_descriptor: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        note(folder)

    assert list((tmp_path / "docs").iterdir()) == []
    assert folder.meta(1) is None


@pytest.mark.parametrize(
    "line",
    [
        "",
        "<!-- relkb -->",
        "<!-- relkb [] -->",
        '<!-- relkb {"kind":"note"} -->',
        "relkb {} -->",
    ],
)
def test_parse_head_refuses_other_shapes(line: str) -> None:
    assert parse_head(1, line) is None


def test_parse_head_refuses_wrong_kinds_and_types() -> None:
    meta = DocMeta(4, "note", "題", "", "", AT, AT)
    line = render(meta, "").removesuffix("\n")
    assert parse_head(4, line) == meta
    assert parse_head(4, line.replace('"note"', '"memo"')) is None
    assert parse_head(4, line.replace('"題"', "1")) is None
    assert parse_head(4, line.replace(" -->", "")) is None
    assert parse_head(4, line.replace("<!-- relkb ", "<!-- relkb  x")) is None


def test_the_folder_is_made_with_its_parents_for_the_owner_only(tmp_path: Path) -> None:
    DocFolder(tmp_path / "home" / "docs")

    assert (tmp_path / "home" / "docs").stat().st_mode & 0o777 == 0o700


def test_doc_files_read_single_files_without_touching_the_folder(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    first = note(folder, body="一\n二")
    url = "https://example.com/page"
    old = folder.create(kind="source", title="古い", origin=url, via="direct", at=AT, body="x")
    new = folder.create(kind="source", title="新しい", origin=url, via="direct", at=LATER, body="y")
    (tmp_path / "docs" / "d9.md").write_text("壊れた 1 行目\n本文", encoding="utf-8")
    (tmp_path / "docs" / "d10.md").write_text(render(replace(first, id=10), ""), encoding="utf-8")
    # 改行の無い 1 行目だけのファイルは、本文が空（文書のフォルダと同じ読み方）
    head_only = render(replace(first, id=11), "").removesuffix("\n")
    (tmp_path / "docs" / "d11.md").write_text(head_only, encoding="utf-8")
    writing = tmp_path / "docs" / ".relkb-tmp-abc"
    writing.write_text("書きかけ", encoding="utf-8")

    files = DocFiles(tmp_path / "docs")

    assert files.meta(first.id) == first
    assert files.body(first.id) == "一\n二"
    assert files.meta(old.id) == old
    assert files.by_origin(url) == [new.id, old.id]
    assert files.by_origin("") == []
    assert files.by_origin("https://example.com/other") == []
    assert (files.meta(9), files.body(9)) == (None, None)
    assert (files.meta(10), files.body(10)) == (replace(first, id=10), "")
    assert (files.meta(11), files.body(11)) == (replace(first, id=11), "")
    assert (files.meta(99), files.body(99)) == (None, None)
    assert writing.exists()


def test_no_number_past_nine_digits_is_given(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs", floor=MAX_DOC_ID - 2)
    assert note(folder).id == MAX_DOC_ID - 1
    # 表を作ったあとで、最後の番号のファイルが横から置かれた（番号を進めた先も上限を超える）
    (tmp_path / "docs" / f"d{MAX_DOC_ID}.md").write_text("先に置かれた\n", encoding="utf-8")

    with pytest.raises(OSError, match=f"上限（d{MAX_DOC_ID}）"):
        note(folder)
    # 上限の番号の痕跡を取り込んだあとも、書く前に断る（10 桁の名前は読めない）
    with pytest.raises(OSError, match="上限"):
        note(DocFolder(tmp_path / "other", floor=MAX_DOC_ID))

    assert sorted(path.name for path in (tmp_path / "docs").iterdir()) == [
        f"d{MAX_DOC_ID - 1}.md",
        f"d{MAX_DOC_ID}.md",
    ]
    assert list((tmp_path / "other").iterdir()) == []
    # ちょうど上限の番号までは置ける
    assert note(DocFolder(tmp_path / "last", floor=MAX_DOC_ID - 1)).id == MAX_DOC_ID


def test_doc_files_skip_purged_numbers_and_match_cleaned_origins(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path / "docs")
    loud = "https://EXAMPLE.com/page/"
    old = folder.create(kind="source", title="古い", origin=loud, via="direct", at=AT, body="x")
    new = folder.create(
        kind="source", title="新しい", origin=loud, via="direct", at=LATER, body="y"
    )
    broken = folder.create(
        kind="source", title="壊れた", origin="https://[", via="direct", at=AT, body="z"
    )

    files = DocFiles(tmp_path / "docs", gone={old.id})

    assert (files.meta(old.id), files.body(old.id)) == (None, None)
    # 取得元はどちらの表記で引いても、そろえた形で当たる
    assert files.by_origin("https://example.com/page") == [new.id]
    assert files.by_origin(loud) == [new.id]
    # urlsplit で読めない取得元は、そろえずに引く（例外にしない）
    assert files.by_origin("https://[") == [broken.id]


def test_doc_files_on_a_missing_folder_find_nothing(tmp_path: Path) -> None:
    files = DocFiles(tmp_path / "none")

    assert (files.meta(1), files.body(1), files.by_origin("https://example.com")) == (
        None,
        None,
        [],
    )
    assert not (tmp_path / "none").exists()


def test_parse_head_takes_a_title_and_an_origin_of_the_longest_length() -> None:
    meta = DocMeta(1, "source", "あ" * 120, "x" * 2000, "given", AT, AT)
    line = render(meta, "").removesuffix("\n")
    assert parse_head(1, line) == meta
    assert parse_head(1, line.replace("あ" * 120, "あ" * 121)) is None
    assert parse_head(1, line.replace("x" * 2000, "x" * 2001)) is None


def test_has_file_counts_placed_and_broken_files(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "d2.md").write_text("壊れた", encoding="utf-8")
    folder = DocFolder(tmp_path / "docs")
    note(folder)

    assert [folder.has_file(n) for n in (1, 2, 3, 4)] == [False, True, True, False]


@pytest.mark.parametrize(
    ("rev", "expected"), [(5, 5), (1, 1), (0, None), (True, None), ("2", None)]
)
def test_parse_head_reads_the_version(rev: object, expected: int | None) -> None:
    meta = DocMeta(1, "note", "題", "", "", AT, AT)
    values = json.loads(
        render(meta, "").split("\n")[0].removeprefix("<!-- relkb ").removesuffix(" -->")
    )
    line = f"<!-- relkb {json.dumps({**values, 'rev': rev})} -->"

    parsed = parse_head(1, line)

    assert (parsed.rev if parsed else None) == expected


def test_read_head_reads_a_purged_file_that_the_table_leaves_out(tmp_path: Path) -> None:
    made = DocFolder(tmp_path).create(
        kind="source", title="題", origin="https://example.com/a", via="direct", at=AT, body="本文"
    )

    folder = DocFolder(tmp_path, gone={1})

    assert folder.meta(1) is None
    assert folder.read_head(1) == made
    assert folder.read_head(2) is None


def test_delete_skips_a_number_whose_file_is_gone(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path)
    note(folder)
    note(folder)
    (tmp_path / "d1.md").unlink()

    folder.delete([1, 2, 9])

    assert (folder.meta(1), folder.meta(2), list(tmp_path.iterdir())) == (None, None, [])


def test_delete_raises_the_first_failure_after_clearing_the_table(tmp_path: Path) -> None:
    folder = DocFolder(tmp_path)
    note(folder)
    tmp_path.chmod(0o500)
    try:
        # 消せないファイルが 1 つだけでも、その失敗を送出する
        with pytest.raises(PermissionError):
            folder.delete([1])
    finally:
        tmp_path.chmod(0o700)

    assert (folder.meta(1), folder.has_file(1)) == (None, False)
    assert (tmp_path / "d1.md").exists()


def test_delete_raises_when_the_folder_cannot_be_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = DocFolder(tmp_path)
    note(folder)

    def fail(_descriptor: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        folder.delete([1])

    assert folder.meta(1) is None
    assert list(tmp_path.iterdir()) == []
