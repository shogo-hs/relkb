"""文書をデータの置き場のファイル（`docs/d12.md`）として持つ（ADR 0024）。

1 文書 1 ファイルで、1 行目に欄を 1 行の JSON で持ち、2 行目からが本文。行は改行（LF）だけで切る。
起動時に全ファイルの 1 行目だけを読み、番号 → 欄と、取得元 → 番号の表をメモリに作る。
"""

import contextlib
import json
import os
import re
import tempfile
from collections.abc import Sequence, Set
from dataclasses import asdict
from pathlib import Path

from relkb.domain.entities.documents import DOC_KINDS, DocMeta
from relkb.domain.services.documents import MAX_TITLE, clean_origin
from relkb.domain.services.rules import MAX_DOC_ID, MAX_LOCATOR
from relkb.i18n import tr

# 番号は 9 桁まで（主張の番号と同じ）。超えた名前は読まない
NAME = re.compile(r"d([1-9][0-9]{0,8})\.md")
_HEAD = "<!-- relkb "
_TAIL = " -->"
# 書きかけの一時ファイルの名前の頭。文書の名前の形に当たらないようにする
_TEMPORARY = ".relkb-tmp-"
_FIELDS = ("kind", "title", "origin", "via", "created_at", "updated_at")


def place_copy(source: Path, target: Path) -> None:
    """文書のファイルを、別の置き場から写す。

    途中で落ちたり空きが無くなったりしても、切れたファイルが文書の名前で残らない（残ると、写し直されない）。

    Args:
        source: 写す元。
        target: 置く場所。

    Raises:
        OSError: 写せないとき。
    """
    _place(target, source.read_bytes(), overwrite=True)


def _place(target: Path, data: bytes, *, overwrite: bool) -> None:
    """一時ファイルに全体を書いてディスクに同期し、名前を付ける。

    途中で落ちても、半端なファイルが文書の名前で残らない。

    Args:
        target: 置く場所。
        data: 中身。
        overwrite: 真なら既にあるファイルを差し替える。偽なら、同じ名前があれば失敗する。

    Raises:
        FileExistsError: overwrite が偽で、同じ名前のファイルが既にあるとき。
        OSError: 書けないとき。
    """
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=_TEMPORARY)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if overwrite:
            temporary.replace(target)
        else:
            # link は、同じ名前があれば上書きせずに失敗する
            target.hardlink_to(temporary)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def render(meta: DocMeta, body: str) -> str:
    """文書のファイルの中身を作る。

    Args:
        meta: 欄。番号はファイルの名前に持つので、1 行目には入れない。
        body: 本文。

    Returns:
        1 行目の欄と本文。JSON は改行を逃がすので、1 行目はかならず 1 行になる。
    """
    values = {key: value for key, value in asdict(meta).items() if key != "id"}
    return f"{_HEAD}{json.dumps(values, ensure_ascii=False)}{_TAIL}\n{body}"


def parse_head(number: int, line: str) -> DocMeta | None:
    """ファイルの 1 行目を欄として読む。

    頭の `<!-- relkb ` と尻の ` -->` を長さで外してから JSON として読む（題に `-->` が入っても壊れない）。

    Args:
        number: ファイルの名前から読んだ番号。
        line: 1 行目（改行を除く）。

    Returns:
        欄。形が違うか、題・取得元が上限より長ければ None（その文書は「本文が無い」と同じに扱う）。
    """
    if not (line.startswith(_HEAD) and line.endswith(_TAIL)):
        return None
    try:
        values = json.loads(line[len(_HEAD) : len(line) - len(_TAIL)])
    except ValueError, RecursionError:
        return None
    if not isinstance(values, dict):
        return None
    # 版の欄が無いのは、版を持つ前に置いたファイル。版 1 として読む
    rev = values.pop("rev", 1)
    if sorted(values) != sorted(_FIELDS) or type(rev) is not int or rev < 1:
        return None
    if not all(isinstance(values[key], str) for key in _FIELDS) or values["kind"] not in DOC_KINDS:
        return None
    # 手で直して長くした題・取得元は、返事の枠に入らないので壊れた扱いにする
    if len(values["title"]) > MAX_TITLE or len(values["origin"]) > MAX_LOCATOR:
        return None
    return DocMeta(id=number, **values, rev=rev)


def split_text(number: int, text: str) -> tuple[DocMeta, str] | None:
    """ファイルの中身を、欄と本文に分ける。

    Args:
        number: ファイルの名前から読んだ番号。
        text: ファイルの中身。

    Returns:
        欄と本文（2 行目から。改行の無い 1 行目だけなら空）。1 行目が読めなければ None（本文が無い）。
    """
    # 改行の無い 1 行目だけのファイルは、本文が空（起動時の表と同じ読み方）
    head, _, body = text.partition("\n")
    meta = parse_head(number, head)
    return None if meta is None else (meta, body)


def _read_text(path: Path) -> str | None:
    """ファイルの中身を読む。

    Args:
        path: ファイル。

    Returns:
        中身。無い・開けない・UTF-8 で読めないときは None。
    """
    try:
        return path.read_bytes().decode("utf-8")
    except OSError, UnicodeDecodeError:
        return None


class DocFolder:
    """文書のフォルダ。番号の表をメモリに持ち、ファイルは名前を付けて置くか丸ごと差し替える。

    Attributes:
        ignored: 起動時に見つけた、名前の形が `d<番号>.md` でないもの（読まない）の数。
        broken: 起動時に見つけた、名前の形は合うが 1 行目が読めないファイルの数（本文が無い扱い）。
    """

    def __init__(self, folder: Path, floor: int = 0, gone: Set[int] = frozenset()) -> None:
        """フォルダの全ファイルの 1 行目を読み、表を作る。フォルダが無ければ作る。

        Args:
            folder: 文書のフォルダ（`RELKB_HOME/docs`）。
            floor: 次の番号はこれより大きくする（保存先の出所にある `doc:d<番号>` の最大）。
                ファイルを消した番号を、別の文書に振り直さないため。
            gone: 消した文書の番号（ADR 0038）。ファイルが残っていても表に載せない（無い文書と同じに扱う）。

        Raises:
            OSError: フォルダを作れない・読めないとき。
        """
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._folder = folder
        self._floor = floor
        self._gone = gone
        self._top = 0
        self._metas: dict[int, DocMeta] = {}
        self._origins: dict[str, list[int]] = {}
        # 名前の形の合うファイルがある番号（1 行目が読めないものも含む）
        self._files: set[int] = set()
        self.ignored = 0
        self.broken = 0
        for path in folder.iterdir():
            self._scan(path)

    def _scan(self, path: Path) -> None:
        """起動時に 1 つのファイルを見て、表に足す。

        Args:
            path: フォルダの中のもの。
        """
        if path.name.startswith(_TEMPORARY):
            # 前回、置く途中で落ちた残り
            with contextlib.suppress(OSError):
                path.unlink()
            return
        match = NAME.fullmatch(path.name)
        if match is None or not path.is_file():
            self.ignored += 1
            return
        number = int(match[1])
        self._top = max(self._top, number)
        if number in self._gone:
            return
        self._files.add(number)
        meta = self._read_head(path, number)
        if meta is None:
            self.broken += 1
            return
        self._add(meta)

    @staticmethod
    def _read_head(path: Path, number: int) -> DocMeta | None:
        """ファイルの 1 行目だけを読んで欄にする。

        Args:
            path: ファイル。
            number: 名前から読んだ番号。

        Returns:
            欄。開けない・読めないときは None。
        """
        try:
            with path.open("rb") as file:
                line = file.readline().removesuffix(b"\n").decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None
        return parse_head(number, line)

    def _add(self, meta: DocMeta) -> None:
        """表に欄を入れる（同じ番号があれば差し替える）。

        Args:
            meta: 欄。
        """
        old = self._metas.get(meta.id)
        if old is not None and old.origin:
            self._origins[old.origin].remove(meta.id)
        self._metas[meta.id] = meta
        if meta.origin:
            self._origins.setdefault(meta.origin, []).append(meta.id)

    def path(self, number: int) -> Path:
        """番号の文書のファイルの場所を返す。

        Args:
            number: 文書の番号。

        Returns:
            `docs/d<番号>.md`。
        """
        return self._folder / f"d{number}.md"

    def meta(self, number: int) -> DocMeta | None:
        """番号の文書の欄を返す（DocStore.meta）。

        Args:
            number: 文書の番号。

        Returns:
            欄。無ければ None。
        """
        return self._metas.get(number)

    def has_file(self, number: int) -> bool:
        """番号のファイルを起動時に見つけたか、動いている間に置いたかを返す（DocStore.has_file）。

        Args:
            number: 文書の番号。

        Returns:
            1 行目が読めないファイルでも真。
        """
        return number in self._files

    def by_origin(self, origin: str) -> list[int]:
        """取得元がこの値の文書の番号を、新しい順に返す（DocStore.by_origin）。

        Args:
            origin: 取得元。

        Returns:
            番号の大きい順。空の取得元（まとめ）は引かない。
        """
        return sorted(self._origins.get(origin, []), reverse=True) if origin else []

    def notes(self) -> list[int]:
        """まとめの番号を全部返す（DocStore.notes）。

        Returns:
            番号の小さい順。
        """
        return sorted(number for number, meta in self._metas.items() if meta.kind == "note")

    def originals(self) -> list[int]:
        """原文の番号を全部返す（DocStore.originals）。

        Returns:
            番号の小さい順。
        """
        return sorted(number for number, meta in self._metas.items() if meta.kind == "source")

    def unreadable(self) -> list[int]:
        """1 行目が読めない文書の番号を返す（DocStore.unreadable）。

        Returns:
            番号の小さい順。
        """
        return sorted(self._files - self._metas.keys())

    def read_head(self, number: int) -> DocMeta | None:
        """番号のファイルの 1 行目を、表を見ずに直に読む（表に載せない消した文書のファイルを確かめるため）。

        Args:
            number: 文書の番号。

        Returns:
            欄。ファイルが無い・読めないときは None。
        """
        return self._read_head(self.path(number), number)

    def size(self, number: int) -> int | None:
        """ファイルの大きさを返す（DocStore.size）。

        Args:
            number: 文書の番号。

        Returns:
            バイト数。表に無い・開けないときは None。
        """
        if number not in self._files:
            return None
        try:
            return self.path(number).stat().st_size
        except OSError:
            return None

    def delete(self, numbers: Sequence[int]) -> None:
        """表から外してファイルを消し、フォルダをディスクに同期する（DocStore.delete）。

        ファイルを消せなくても、渡した番号は全部表から外す。番号の最大（`_top`）は下げない（動いている間に、
        消した番号を別の文書に振り直さない）。

        Args:
            numbers: 消す文書の番号。ファイルが無い番号は飛ばす。

        Raises:
            OSError: 消せないファイルがあったか、フォルダを同期できないとき（表からは全部外したあと）。
        """
        failed: list[OSError] = []
        for number in numbers:
            self._files.discard(number)
            old = self._metas.pop(number, None)
            if old is not None and old.origin:
                self._origins[old.origin].remove(number)
            try:
                self.path(number).unlink(missing_ok=True)
            except OSError as error:
                failed.append(error)
        try:
            self._sync_folder()
        except OSError as error:
            failed.append(error)
        if failed:
            raise failed[0]

    def file_text(self, number: int) -> str | None:
        """ファイルの中身をそのまま返す（DocStore.file_text）。

        Args:
            number: 文書の番号。

        Returns:
            中身。表に無い・開けない・読めないときは None。
        """
        if number not in self._metas:
            return None
        try:
            return self.path(number).read_bytes().decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None

    def read(self, number: int) -> tuple[DocMeta, str] | None:
        """ファイルを読み直して、欄と本文を返す（DocStore.read）。

        Args:
            number: 文書の番号。

        Returns:
            欄と本文。無い・読めない・1 行目が壊れたときは None。
        """
        text = self.file_text(number)
        return None if text is None else split_text(number, text)

    def body(self, number: int) -> str | None:
        """本文を返す（DocStore.body）。動いている間に開けなくなったファイルは、本文が無い扱いにする。

        Args:
            number: 文書の番号。

        Returns:
            本文。無い・読めない・1 行目が壊れたときは None。
        """
        found = self.read(number)
        return None if found is None else found[1]

    def create(
        self, *, kind: str, title: str, origin: str, via: str, at: str, body: str
    ) -> DocMeta:
        """新しい番号で文書を置く（DocStore.create）。

        番号は「ファイルの最大」と floor の大きいほう＋1。同じ名前のファイルがあれば番号を進めて置き直す。
        番号が 9 桁（MAX_DOC_ID）を超えるなら、書く前に断る（10 桁の名前は読めない）。

        Args:
            kind: 種類。
            title: 題。
            origin: 取得元。
            via: 入り方。
            at: 作った日時。
            body: 本文。

        Returns:
            置いた文書の欄。

        Raises:
            OSError: 書けないときと、番号が上限を超えるとき。
        """
        number = max(self._top, self._floor) + 1
        while True:
            if number > MAX_DOC_ID:
                raise OSError(
                    tr(t"文書の番号が上限（d{MAX_DOC_ID}）を超えるので、新しい文書を置けない")
                )
            meta = DocMeta(number, kind, title, origin, via, at, at)
            try:
                self._place(number, render(meta, body), overwrite=False)
            except FileExistsError:
                number += 1
                continue
            self._top = number
            self._files.add(number)
            self._add(meta)
            return meta

    def replace(self, meta: DocMeta, body: str) -> None:
        """既にある文書を丸ごと差し替える（DocStore.replace）。

        Args:
            meta: 差し替えたあとの欄。
            body: 差し替えたあとの本文。

        Raises:
            OSError: 書けないとき。
        """
        self._place(meta.id, render(meta, body), overwrite=True)
        self._add(meta)

    def _place(self, number: int, text: str, *, overwrite: bool) -> None:
        """文書のファイルを置き、フォルダも同期する。

        Args:
            number: 文書の番号。
            text: 中身。
            overwrite: 真なら既にあるファイルを差し替える。偽なら、同じ番号があれば失敗する。

        Raises:
            FileExistsError: overwrite が偽で、同じ番号のファイルが既にあるとき。
            OSError: 書けないとき。
        """
        _place(self.path(number), text.encode("utf-8"), overwrite=overwrite)
        self._sync_folder()

    def _sync_folder(self) -> None:
        """フォルダをディスクに同期する（置いた・消した名前を、落ちても失わない）。

        Raises:
            OSError: 開けない・同期できないとき。
        """
        directory = os.open(self._folder, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class DocFiles:
    """サーバーの横で読むコマンド（`relkb read`）が使う、読むだけの文書の口（DocReader）。

    起動時の表を作らず、聞かれた番号のファイルだけを直接開く。取得元から番号を引くときだけ、
    初めて聞かれたときに全ファイルの 1 行目を読む。フォルダを作らず、書きかけの一時ファイルも消さない
    （動いているサーバーが書いている途中かもしれない）。ロックは取らない。新しいファイルは名前を付けて置き、
    書き換えは差し替えなので、横で読んでも古いか新しいかのどちらかが読める。
    """

    def __init__(self, folder: Path, gone: Set[int] = frozenset()) -> None:
        """文書のフォルダを受け取る。まだ何も読まない。

        Args:
            folder: 文書のフォルダ（`RELKB_HOME/docs`）。無くてもよい。
            gone: 消した文書の番号（ADR 0038）。ファイルが残っていても読まない（DocFolder と同じ）。
        """
        self._folder = folder
        self._gone = gone
        self._read: dict[int, tuple[DocMeta, str] | None] = {}
        self._origins: dict[str, list[int]] | None = None

    def _get(self, number: int) -> tuple[DocMeta, str] | None:
        """番号のファイルを読む（1 回だけ）。

        Args:
            number: 文書の番号。

        Returns:
            欄と本文。無い・読めない・消した番号のときは None。
        """
        if number in self._gone:
            return None
        if number not in self._read:
            text = _read_text(self._folder / f"d{number}.md")
            self._read[number] = None if text is None else split_text(number, text)
        return self._read[number]

    def meta(self, number: int) -> DocMeta | None:
        """番号の文書の欄を返す（DocReader.meta）。

        Args:
            number: 文書の番号。

        Returns:
            欄。無ければ None。
        """
        found = self._get(number)
        return None if found is None else found[0]

    def body(self, number: int) -> str | None:
        """番号の文書の本文を返す（DocReader.body）。

        Args:
            number: 文書の番号。

        Returns:
            本文。無ければ None。
        """
        found = self._get(number)
        return None if found is None else found[1]

    def by_origin(self, origin: str) -> list[int]:
        """取得元がこの値の文書の番号を、新しい順に返す（DocReader.by_origin）。

        ファイルの取得元も引く値も clean_origin でそろえて照らす（手で直した 1 行目や前の版のファイルの、そろって
        いない取得元も、出所の URL で引ける）。消した番号は返さない。

        Args:
            origin: 取得元。

        Returns:
            番号の大きい順。空の取得元は引かない。
        """
        if self._origins is None:
            self._origins = {}
            paths = self._folder.iterdir() if self._folder.is_dir() else iter(())
            for path in paths:
                match = NAME.fullmatch(path.name)
                if match is None or int(match[1]) in self._gone:
                    continue
                meta = DocFolder._read_head(path, int(match[1]))
                if meta is not None and (key := clean_origin(meta.origin)):
                    self._origins.setdefault(key, []).append(meta.id)
        key = clean_origin(origin)
        return sorted(self._origins.get(key, []), reverse=True) if key else []
