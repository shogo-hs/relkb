"""テキストの書き出し（1 件 1 行の JSON）と、データ用の git（ADR 0007）。"""

import contextlib
import json
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields, is_dataclass
from itertools import chain, repeat
from pathlib import Path
from types import UnionType
from typing import Any, get_args, get_origin

from relkb.adapters.outbound.doc_folder import NAME
from relkb.domain.entities.records import (
    Basis,
    Call,
    Citation,
    Claim,
    Entity,
    Snapshot,
    Source,
    Tombstone,
)
from relkb.i18n import tr
from relkb.messages_en import MESSAGES

# 書き出しはこの順に 1 つずつ差し替える。痕跡（ADR 0038）を主張より先にする。途中で落ちても、主張だけ減って
# 痕跡が増えていない書き出しが残らない（起動時の数の確かめは、両方にある番号を 1 回だけ数えるので、痕跡だけ
# 先に増えた書き出しでも健全な保存先を断らない）。痕跡は前の版の書き出しには無い。無ければ空として読む
_TOMBSTONES, _CLAIMS, _ENTITIES, _SOURCES = _FILES = (
    "tombstones.jsonl",
    "claims.jsonl",
    "entities.jsonl",
    "sources.jsonl",
)
_CALLS = "calls.jsonl"
# 書き込みのたびに全件を書くので、行ごとに asdict（中身を深くコピーする）と json.dumps（設定つきだと毎回作り直す）を
# 使わない。欄は宣言の順に並ぶ
_ENCODE = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=vars).encode
_DOCS = "docs"
_README = (
    "# relkb の書き出し\n\n"
    "このフォルダは relkb が書き出す。手で直しても保存先には反映されず、次の書き出しで消える。\n"
    "直すときは、エージェントに頼んでツールを通す。\n\n"
    "`docs/` は、エージェントが書いたまとめの文書（`d<番号>.md`）の写し。正本はデータの置き場の `docs/` にあり、"
    "書き換える前の版はこの git の履歴に残る。原文（Web のページなど）は写さない。\n"
)
# 利用者の設定に左右されない形で git を呼ぶ。利用者の設定のままだと、署名のパスワード待ちで
# 全部のツールが止まる・名前が未設定でずっと失敗する、が起きる
_GIT = (
    "git",
    "-c",
    "user.name=relkb",
    "-c",
    "user.email=relkb@localhost",
    "-c",
    "commit.gpgsign=false",
    "-c",
    f"core.hooksPath={os.devnull}",
    # 設定のファイルを読ませなくても、既定の場所（~/.config/git/ の ignore と attributes）は読まれる
    "-c",
    f"core.excludesFile={os.devnull}",
    "-c",
    f"core.attributesFile={os.devnull}",
    "-c",
    "gc.auto=0",
    # コミットのたびに裏で起きる保守は、プロセスのグループから抜けて時間切れで止められないので切る
    "-c",
    "maintenance.auto=false",
    # 詰め直しで差分を探す窓は、スレッドの数だけ持つ。上限が無いと 5 MB の claims.jsonl の版が並んで
    # 約 160 MB になり、サービスのメモリの上限を超えて止まった。1 スレッド・16 MB で約 45 MB（ADR 0032）
    "-c",
    "pack.threads=1",
    "-c",
    "pack.windowMemory=16m",
)
_GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
_GIT_TIMEOUT = 10
# 時間切れで終わりの合図を送ってから、強制で止めるまで待つ秒数。git はこの間に一時ファイルと gc.pid を片付ける
_STOP_GRACE = 5
# 5,000 件のとき、詰め直すまでは 1 コミットで約 1.5 MB 増える（実測）。20 回なら 30 MB ほどで収まる
_GC_EVERY = 20


class SnapshotFormatError(Exception):
    """書き出しのファイルが、決まった形で読めないときに送出する。"""


# 書き出しのファイルの名前から、前に書いた行の並び（行にする前の中身と、行の文）への対応
type _Lines = dict[str, list[tuple[object, str]]]


def write_snapshot(
    folder: Path, snapshot: Snapshot, *, with_calls: bool, written: _Lines | None = None
) -> None:
    """中身をテキストに書く。同じ中身なら同じバイト列になる。

    Args:
        folder: 書き出す先のフォルダ。無ければ作る。
        snapshot: 書き出す中身。id の小さい順に並んでいること。
        with_calls: 真なら呼び出しの記録も書く。
        written: 前に書いた行。中身の同じ行は文を作り直さずに使い、今回の行に入れ替える。

    Raises:
        OSError: 書けなかったとき。
    """
    folder.mkdir(parents=True, exist_ok=True)
    records: list[Sequence[object]] = [
        snapshot.tombstones,
        snapshot.claims,
        snapshot.entities,
        snapshot.sources,
    ]
    names = list(_FILES)
    if with_calls:
        records.append(snapshot.calls)
        names.append(_CALLS)
    written = {} if written is None else written
    for name, rows in zip(names, records, strict=True):
        # 番号の小さい順に並び、増えるのは末尾なので、前と同じ位置の行と比べれば足りる
        before = chain(written.get(name, ()), repeat((None, "")))
        written[name] = lines = [
            (row, line if row == old else _ENCODE(row) + "\n")
            for row, (old, line) in zip(rows, before, strict=False)
        ]
        text = "".join(line for _, line in lines)
        # 一時ファイルに書いてから差し替える。途中で落ちても、壊れたファイルが残らない
        temporary = folder / f"{name}.tmp"
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(folder / name)


def read_snapshot(folder: Path) -> Snapshot:
    """テキストから中身を読む。読むのは決まった名前の 5 つのファイルだけ。

    Args:
        folder: 書き出しのフォルダ。

    Returns:
        読んだ中身。決まりを守っているかは、まだ確かめていない。

    Raises:
        SnapshotFormatError: claims.jsonl が無いか、行が決まった形で読めないとき。
    """
    if not (folder / _CLAIMS).is_file():
        raise SnapshotFormatError(tr(t"{folder} に {_CLAIMS} が無い"))
    return Snapshot(
        claims=tuple(_read(folder / _CLAIMS, _claim)),
        entities=tuple(_read(folder / _ENTITIES, _entity)),
        sources=tuple(_read(folder / _SOURCES, lambda row: Source(**row))),
        calls=tuple(_read(folder / _CALLS, _call)),
        tombstones=tuple(_read(folder / _TOMBSTONES, lambda row: Tombstone(**row))),
    )


class KbFolder:
    """書き出しのフォルダ。それ自体が git のリポジトリで、書き直すたびにコミットする。"""

    def __init__(self, folder: Path) -> None:
        """フォルダの場所を受け取る。

        Args:
            folder: 書き出しのフォルダ（`RELKB_HOME/kb`）。
        """
        self._folder = folder
        self._written: _Lines = {}

    def prepare(self) -> None:
        """フォルダが無ければ作り、git のリポジトリと README をそろえる。

        git が使えなくても例外は送出しない（コミットのたびに、返事に 1 行添えて知らせる）。
        """
        self._folder.mkdir(parents=True, exist_ok=True)
        readme = self._folder / "README.md"
        # 説明を足したときに、前の版の README も今の文に直す。サーバーとコマンドで言葉の設定が違っても、開くたびに
        # 書き換わらないよう、もう 1 つの言葉で書いた今の文は残す
        now = {_README, MESSAGES[_README]}
        if not readme.is_file() or readme.read_text(encoding="utf-8") not in now:
            readme.write_text(tr(_README), encoding="utf-8")
        if not (self._folder / ".git").exists():
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                self._git("init", "--quiet")

    def publish(self, snapshot: Snapshot, message: str) -> str | None:
        """中身を書き直し、変わっていればコミットする。失敗しても例外は送出しない。

        Args:
            snapshot: 書き出す中身。
            message: コミットのメッセージ（例 `remember c12`）。

        Returns:
            失敗したときは、返事に添える 1 行。うまくいけば None。
        """
        return self.sync(snapshot, message)[0]

    def sync(self, snapshot: Snapshot, message: str) -> tuple[str | None, bool]:
        """中身を書き直し、変わっていればコミットして、コミットしたかも返す（起動時の知らせに使う）。

        Args:
            snapshot: 書き出す中身。
            message: コミットのメッセージ。

        Returns:
            失敗したときの 1 行（うまくいけば None）と、コミットを 1 つ足したら真。
        """
        try:
            write_snapshot(self._folder, snapshot, with_calls=False, written=self._written)
        except OSError as error:
            return tr(t"書き出しに失敗した（次の書き込みか次の起動で書き出し直す）: {error}"), False
        return self._commit(_FILES, message)

    def publish_doc(self, number: int, text: str, message: str) -> str | None:
        """まとめの文書を `docs/d<番号>.md` に写し、変わっていればコミットする。失敗しても例外は送出しない。

        Args:
            number: 文書の番号。
            text: 文書のファイルの中身。
            message: コミットのメッセージ（例 `write_doc d12`）。

        Returns:
            失敗したときは、返事に添える 1 行。うまくいけば None。
        """
        return self.sync_docs({number: text}, message)[0]

    def sync_docs(self, texts: Mapping[int, str], message: str) -> tuple[str | None, int]:
        """まとめの文書のうち、写しと中身が違うものだけを写し直し、まとめて 1 つコミットする。

        起動時に、文書を置いてから写すまでの間に落ちた分を直すのにも使う。写しは合っていても
        コミットに失敗していた分は、渡した文書を全部 add するので、ここでコミットに入る。

        Args:
            texts: 文書の番号からファイルの中身への対応。
            message: コミットのメッセージ。

        Returns:
            失敗したときの 1 行（うまくいけば None）と、写し直した文書の数。
        """
        folder = self._folder / _DOCS
        names = [f"{_DOCS}/d{number}.md" for number in sorted(texts)]
        changed = 0
        try:
            folder.mkdir(exist_ok=True)
            for leftover in folder.glob("d*.md.tmp"):
                # 前回、写す途中で落ちた残り
                leftover.unlink()
            for number, text in sorted(texts.items()):
                target = folder / f"d{number}.md"
                if target.is_file() and target.read_bytes() == text.encode("utf-8"):
                    continue
                temporary = folder / f"d{number}.md.tmp"
                temporary.write_bytes(text.encode("utf-8"))
                temporary.replace(target)
                changed += 1
        except OSError as error:
            return tr(t"まとめの書き出しに失敗した（次の起動で写し直す）: {error}"), changed
        if not names:
            return None, 0
        return self._commit(names, message)[0], changed

    def drop_docs(self, numbers: Sequence[int], message: str) -> str | None:
        """消したまとめの写しを消し、git が追跡している分の削除をコミットする。失敗しても例外は送出しない。

        Args:
            numbers: 消した文書の番号。写しの無い番号は飛ばす。
            message: コミットのメッセージ。

        Returns:
            失敗したときは、返事に添える 1 行。うまくいけば None。
        """
        return self.sync_drops(numbers, message)[0]

    def sync_drops(self, numbers: Sequence[int], message: str) -> tuple[str | None, int]:
        """消したまとめの写しを消し、削除をコミットして、片付けた数も返す（起動時の片付けに使う）。

        写しを消したあとで落ちて、削除がコミットされていない分（索引に残っている・索引からは消えて HEAD に
        残っている）も、ここでコミットに入る。

        Args:
            numbers: 消した文書の番号。写しも削除の残りも無い番号は飛ばす。
            message: コミットのメッセージ。

        Returns:
            失敗したときの 1 行（うまくいけば None）と、消した写しかコミットした削除の数。
        """
        names = [f"{_DOCS}/d{number}.md" for number in sorted(numbers)]
        if not names:
            # 名前を渡さない ls-files・ls-tree は、全部のファイルを返す
            return None, 0
        try:
            removed = {name for name in names if (self._folder / name).is_file()}
            for name in removed:
                (self._folder / name).unlink()
            # git の知らない名前を渡すとコミットが断るので、索引か HEAD にある名前だけを渡す
            tracked = set(self._git("ls-files", "--", *names).split())
            tracked |= set(self._git("ls-tree", "-r", "--name-only", "HEAD", "--", *names).split())
        except (OSError, subprocess.SubprocessError) as error:
            return tr(t"まとめの写しを消せなかった（次の起動で消す）: {error}"), 0
        if not tracked:
            return None, len(removed)
        warning, committed = self._commit(sorted(tracked), message, removed=True)
        return warning, len(removed | (tracked if committed else set()))

    def doc_numbers(self) -> list[int]:
        """`docs/` に写しのある文書の番号を返す（写しのある番号を、別の文書に振り直さないため）。

        Returns:
            番号の小さい順。フォルダが無ければ空。
        """
        folder = self._folder / _DOCS
        if not folder.is_dir():
            return []
        found = (NAME.fullmatch(path.name) for path in folder.iterdir())
        return sorted(int(match[1]) for match in found if match)

    def _commit(
        self, paths: Sequence[str], message: str, *, removed: bool = False
    ) -> tuple[str | None, bool]:
        """書いたファイルだけを add し、変わっていればコミットする。決まった回数ごとに詰め直す。

        Args:
            paths: コミットに入れるファイル（書き出しのフォルダからの相対パス）。
            message: コミットのメッセージ。
            removed: 真なら、消したファイルとして索引から外してコミットする（add は無いファイルを断る）。

        Returns:
            失敗したときの 1 行（うまくいけば None）と、コミットを 1 つ足したら真。
        """
        try:
            if removed:
                self._git("rm", "--quiet", "--cached", "--ignore-unmatch", "--", *paths)
            else:
                self._git("add", "--", *paths)
            if not self._git("status", "--porcelain", "--", *paths).strip():
                return None, False
            # コミットに入れるのは relkb が書いたファイルだけ
            self._git("commit", "--quiet", "-m", message, "--", *paths)
            if int(self._git("rev-list", "--count", "HEAD")) % _GC_EVERY == 0:
                # 自動の詰め直しは切ってあるので、決まった回数ごとに詰め直す
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    self._git("gc", "--quiet", timeout=_GIT_TIMEOUT * 12)
        except (OSError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None)
            if isinstance(detail, bytes):
                # 時間切れのときは、text=True でも bytes のまま入る
                detail = detail.decode(errors="replace")
            reason = (detail or str(error)).strip().split("\n")[0]
            return tr(
                t"データ用の git へのコミットに失敗した（書き出しは済んでいる）: {reason}"
            ), False
        return None, True

    def _git(self, *args: str, timeout: int = _GIT_TIMEOUT) -> str:
        """書き出しのフォルダで git を流す。

        Args:
            *args: git に渡す引数。
            timeout: 打ち切るまでの秒数。

        Returns:
            標準出力。

        Raises:
            OSError: git が入っていないとき。
            subprocess.SubprocessError: git が失敗したか、時間切れのとき。時間切れのときは、git が起こした
                子（gc の repack・pack-objects）まで止め、残ったロックを消してから送出する。
        """
        command = [*_GIT, *args]
        before = self._locks()
        with subprocess.Popen(  # noqa: S603  引数は、このモジュールが決めた値とコミットのメッセージだけ
            command,
            cwd=self._folder,
            # 呼び出し元の GIT_DIR や GIT_INDEX_FILE を受け継ぐと、別のリポジトリに書いてしまう
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | _GIT_ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # git の子と孫を 1 つのグループにまとめ、時間切れのときにグループごと止める。
            # 直の子だけを止めると、残った pack-objects がメモリを持ったままサービスごと止めた（ADR 0032）
            process_group=0,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _stop_group(process)
                # 強制で止めた git はロックを片付けられない。残すと、以後のコミットが全部断られる（ADR 0032）。
                # 前からあったロックは、ほかの git が使っているかもしれないので消さない
                for lock in self._locks() - before:
                    lock.unlink(missing_ok=True)
                raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)
        return stdout

    def _locks(self) -> set[Path]:
        """データ用の git に今あるロックのファイル（索引・HEAD・ブランチなど）を返す。

        Returns:
            ロックのファイルのパス。リポジトリがまだ無ければ空。
        """
        inside = self._folder / ".git"
        return {*inside.glob("*.lock"), *(inside / "refs").rglob("*.lock")}


def _stop_group(process: subprocess.Popen[str]) -> None:
    """時間切れの git を、起こした子と孫ごと止める。

    まず終わりの合図を送り、git に一時ファイルと gc.pid を片付けさせる。待っても終わらなければ強制で止める。
    合図のあとの communicate が返るのは、出力の管を持つグループの全員が終わったとき。

    Args:
        process: process_group=0 で起動した git。
    """
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=_STOP_GRACE)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        # 管は待たない。グループから抜けた子が持っていると、いつまでも返らない
        process.wait()


def _read[T](path: Path, build: Callable[[dict[str, Any]], T]) -> list[T]:
    """ファイルを 1 行ずつ読んで、決まった形のものにする。

    Args:
        path: 読むファイル。無ければ空として扱う。
        build: 1 行ぶんの辞書から、決まった形のものを作る関数。

    Returns:
        読んだもの。

    Raises:
        SnapshotFormatError: 行が JSON でないか、欄の過不足・型の違いがあるとき。
    """
    if not path.is_file():
        return []
    records = []
    # 行の区切りは \n だけ。splitlines() は本文の中の U+2028 などでも割ってしまう
    lines = path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    for number, line in enumerate(lines if lines != [""] else [], start=1):
        try:
            record = build(json.loads(line))
        except (ValueError, TypeError, KeyError) as error:
            raise SnapshotFormatError(
                tr(t"{path.name} の {number} 行目が読めない: {error}")
            ) from error
        if not _fits(record, type(record)):
            raise SnapshotFormatError(tr(t"{path.name} の {number} 行目に、型の違う欄がある"))
        records.append(record)
    return records


def _claim(row: dict[str, Any]) -> Claim:
    """辞書から主張を作る。

    Args:
        row: 1 行ぶんの辞書。

    Returns:
        主張。
    """
    return Claim(
        **{
            **row,
            "about": _items(row["about"]),
            "cites": tuple(Citation(**cite) for cite in _items(row["cites"])),
            "based_on": tuple(Basis(**basis) for basis in _items(row["based_on"])),
        }
    )


def _entity(row: dict[str, Any]) -> Entity:
    """辞書から対象を作る。

    Args:
        row: 1 行ぶんの辞書。

    Returns:
        対象。
    """
    return Entity(**{**row, "aliases": _items(row["aliases"])})


def _call(row: dict[str, Any]) -> Call:
    """辞書から呼び出しの記録を作る。

    Args:
        row: 1 行ぶんの辞書。

    Returns:
        呼び出しの記録。
    """
    return Call(**{**row, "returned": _items(row["returned"]), "wrote": _items(row["wrote"])})


def _items(value: object) -> tuple[Any, ...]:
    """リストの欄を読む。

    Args:
        value: 欄の値。

    Returns:
        リストの要素。

    Raises:
        TypeError: リストでないとき。文字列を 1 文字ずつのリストとして読まない（"RA" が別名 R と A になる）。
    """
    if not isinstance(value, list):
        raise TypeError(tr(t"リストの欄に {type(value).__name__} が入っている"))
    return tuple(value)


def _fits(value: object, kind: Any) -> bool:
    """値が、欄に決めた型どおりかを返す。テキストは人が手で直せるので、取り込む前に確かめる。

    Args:
        value: 確かめる値。
        kind: 欄の型（int・str・`X | None`・`tuple[X, ...]`・dataclass）。

    Returns:
        型どおりなら真。真偽値は整数として通さない。
    """
    if isinstance(kind, UnionType):
        return any(_fits(value, option) for option in get_args(kind))
    if get_origin(kind) is tuple:
        return isinstance(value, tuple) and all(_fits(item, get_args(kind)[0]) for item in value)
    if isinstance(kind, type) and is_dataclass(kind):
        return isinstance(value, kind) and all(
            _fits(getattr(value, field.name), field.type) for field in fields(kind)
        )
    return type(value) is kind
