"""データの置き場（RELKB_HOME）と、部品の組み立て（ADR 0007）。"""

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, ClassVar, NoReturn, cast

import relate

from relkb.adapters.outbound.claude_code_record import ClaudeCodeRecord
from relkb.adapters.outbound.doc_folder import DocFolder
from relkb.adapters.outbound.fastembed_embedder import EmbedderError
from relkb.adapters.outbound.kb_folder import KbFolder
from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.adapters.outbound.relate_store import (
    VERSION,
    QueryError,
    RelateConnection,
    RelateStore,
    StoreNotAdoptedError,
)
from relkb.adapters.outbound.shared_folder import SharedFolder
from relkb.adapters.outbound.web_fetcher import WebFetcher
from relkb.application.services.embeddings import align_embeddings
from relkb.application.services.replies import Clock, Reply, local_now, rejection
from relkb.application.use_cases.decide_procedure import DecideProcedure
from relkb.application.use_cases.disposal import (
    ExecuteProposal,
    KeepInProposal,
    ProposeDisposal,
    ProposeSweep,
    RejectProposal,
    ShowProposals,
)
from relkb.application.use_cases.documents import EditDoc, FetchDoc, ReadDoc, WriteDoc
from relkb.application.use_cases.history import ShowHistory
from relkb.application.use_cases.ingest import IngestRun
from relkb.application.use_cases.merge import MergeClaims
from relkb.application.use_cases.read_ops import ReadOps
from relkb.application.use_cases.recheck import RecheckClaim
from relkb.application.use_cases.remember import RememberClaim
from relkb.application.use_cases.retire import RetireClaim
from relkb.application.use_cases.search import SearchClaims
from relkb.application.use_cases.share import ShareProcedure
from relkb.application.use_cases.write_procedure import WriteProcedure
from relkb.domain.entities.records import Snapshot, Tombstone
from relkb.domain.services.documents import clean_origin, doc_number
from relkb.domain.services.rules import Rejected, refuse, shown
from relkb.domain.value_objects.dates import to_stamp
from relkb.domain.value_objects.names import is_url
from relkb.i18n import tr
from relkb.ports.outbound.embedder import Embedder
from relkb.ports.outbound.page_fetcher import PageFetcher

try:
    import fcntl
except ImportError:
    # 言語を決める前に落ちるので、英語だけで出す
    sys.exit("relkb runs on Linux and macOS. On Windows, run it inside WSL.")

# ほかの relkb がデータの置き場のロックを持っているときに、放されるのを待つ秒数と、取り直す間隔（秒）。
# 並べて呼ばれた `relkb call` どうしや、call が走っている瞬間のサーバーの再起動を、すぐ断らないため
LOCK_WAIT_SECONDS = 30
LOCK_POLL_SECONDS = 0.1
# relate の記録のファイル（wal/*.log）の、見出しのバイト数。これより小さいものに中身は無い
WAL_MAGIC = 8


class StoreBehindError(Exception):
    """保存先が開けないか、書き出しのテキストより古いか、書き出しが読めずに比べられないときに送出する。"""


class BackupError(Exception):
    """relate の版が変わったのに、保存先の控えを取れないときに送出する（保存先は開かない）。"""


class AlreadyRunningError(Exception):
    """同じデータの置き場を、ほかの relkb（serve・import・merge・tools・call）が使っているときに送出する。"""


class BadTokenFileError(Exception):
    """合言葉か公開トークンのファイルの中身が、決まった形（16 進の 64 字）でないときに送出する。"""


_TOKEN = re.compile(r"[0-9a-f]{64}")
# ロックのファイルに serve が書くポートの形（Home.serving）。str.isdigit は「²」なども数字と見なす
_PORT = re.compile(rb"[0-9]{1,5}")
# 控えの名前に入れる relate の版の形。値は保存先から読むので、パスに使う前に確かめる
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}")
# 前の版の印のまま（relate 1.4 以前）で読み取り専用では開けず、Meta の版を読めない保存先の、控えの名前に入れる版
_BEFORE_ADOPTION = "1.4-or-older"


def setting(name: str) -> str:
    """環境変数の値を読む。どの変数も、空白だけか空なら設定していないとみなす。

    Args:
        name: 環境変数の名前。

    Returns:
        前後の空白を落とした値。設定していなければ空。
    """
    return os.environ.get(name, "").strip()


def setup_record() -> Path:
    """`relkb setup` が足した物の控えのファイルを返す。データの置き場を移しても外せるように、置き場の外に置く。

    Returns:
        ファイルのパス（無いこともある）。
    """
    return Path.home() / ".config/relkb-setup.json"


def chosen_language() -> str:
    """このプロセスが使う言語を決める（ADR 0041）。

    Returns:
        環境変数 RELKB_LANG の値（正しいかは set_language が見る）。無ければ、`relkb setup` を実行したときの言語。
        それも無いか、控えを読めなければ `en`。
    """
    if named := setting("RELKB_LANG"):
        return named
    try:
        chosen = json.loads(setup_record().read_bytes())["lang"]
    # ホームのフォルダが分からないと、RuntimeError になる
    except OSError, ValueError, TypeError, LookupError, RuntimeError:
        return "en"
    return "ja" if chosen == "ja" else "en"


def taken(file: IO[str]) -> bool:
    """ほかに誰も持っていなければ、ファイルのロックを取る。

    Args:
        file: `Home.flag` で開いたファイル。

    Returns:
        取れたら真。誰かが持っていれば偽。
    """
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@dataclass(frozen=True)
class Home:
    """データの置き場。コマンドは今いるフォルダに頼らず、ここを見る。"""

    # RELKB_PORT を設定していないとき、serve が待ち受けるポート
    PORT: ClassVar[int] = 8765
    root: Path

    @classmethod
    def from_env(cls) -> Home:
        """環境変数からデータの置き場を決める。

        Returns:
            `RELKB_HOME` があればそこ。無ければ `~/.local/share/relkb`。
        """
        configured = setting("RELKB_HOME")
        root = Path(configured).expanduser() if configured else Path.home() / ".local/share/relkb"
        # 相対パスのままだと、コマンドを叩いたフォルダで置き場が変わる
        return cls(root.resolve())

    @property
    def store(self) -> Path:
        """保存先（relate）のフォルダ。"""
        return self.root / "store"

    @property
    def ops(self) -> Path:
        """操作の記録の保存先（relate）のフォルダ。主張とは別の保存先にする。"""
        return self.root / "ops"

    @property
    def adopted(self) -> Path:
        """最後に採否を決めたときの、操作の記録の保存先の控え（ADR 0018）。"""
        return self.root / "ops.adopted"

    @property
    def shared(self) -> Path:
        """配る手順を書き出すフォルダ。テキストの書き出し（kb/）とは別にする（ADR 0007 を当てない）。"""
        return self.root / "shared"

    @property
    def docs(self) -> Path:
        """文書（まとめと原文）のフォルダ。文書の正本で、まとめの写しは kb/docs/ に書き出す（ADR 0024）。"""
        return self.root / "docs"

    @property
    def has_store(self) -> bool:
        """保存先があれば真。空のフォルダは、無いものとして扱う。"""
        return self.store.is_dir() and any(self.store.iterdir())

    @property
    def kb(self) -> Path:
        """テキストの書き出しのフォルダ。それ自体が git のリポジトリ。"""
        return self.root / "kb"

    @contextmanager
    def lock(
        self, *, wait: bool = True, served: Callable[[], bool] = lambda: False
    ) -> Iterator[bool]:
        """データの置き場を本人だけが入れる権限にして、サーバーのロックを取る。

        サーバーの起動・取り込み（`relkb import`）・足す（`relkb merge`）・`relkb tools` と `relkb call` のいちばん最初に取る。relate の
        ロックは保存先を書き込み用に開くときにしか効かないので、それより前の処理が、動いているサーバーの置き場に
        対して走らないようにする（ADR 0010）。ほかのプロセスが持っていれば待ち、
        LOCK_WAIT_SECONDS 秒のあいだ持ち主が替わらなければやめる。替わっていれば列は進んでいるので、数え直す
        （同時に呼んだ call は 1 つずつ済むので、数が多いと、合わせた時間はこの秒数を超える）。

        持ち主が替わったことは、取るたびに付け直すロックのファイルの日時で見る。

        ロックのファイルの中身は、取った直後と放す直前に空にする。中身を書くのは serve だけで、受け付けている
        ポートを書く（serving_on。CLI が serve に委ねるため。ADR 0040）。

        Args:
            wait: 偽なら待たない。ほかのプロセスが持っていれば、待つと知らせずにすぐ AlreadyRunningError を送出する。
            served: ほかのプロセスが持っているとわかるたびに呼ぶ。真を返せば、用は済んだとみて待つのをやめる
                （待つあいだに受け付けを始めた serve に、要求を渡すため）。

        Yields:
            ロックを取れたら真、served が真を返して取らなかったら偽。取れたロックは抜けると放す（プロセスが
            落ちても OS が放す）。

        Raises:
            AlreadyRunningError: LOCK_WAIT_SECONDS 秒のあいだ（wait が偽なら 1 回目で）、同じプロセスがロックを
                持ち続けているとき。
        """
        self._prepare()
        with self._lock_file.open("a") as file:
            deadline = time.monotonic() + (LOCK_WAIT_SECONDS if wait else 0)
            held_since = os.fstat(file.fileno()).st_mtime_ns
            waiting = False
            while True:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if served():
                        yield False
                        return
                    # ponytail: 順番は決めないので、呼び出しが途切れず続くと、いつまでも取れないことがある。
                    # 困るようになったら、待つ列のファイルを足して順に取る
                    if wait and (now := os.fstat(file.fileno()).st_mtime_ns) != held_since:
                        held_since, deadline = now, time.monotonic() + LOCK_WAIT_SECONDS
                    if time.monotonic() >= deadline:
                        raise AlreadyRunningError(
                            tr(
                                t"ほかの relkb（serve・import・merge・tools・call）がこの置き場（{self.root}）を",
                                t"使っていて、{LOCK_WAIT_SECONDS} 秒待っても空かなかった。",
                                "少し待ってからやり直す（起動や取り込みの途中かもしれないので、止めない）。",
                                "import・merge・serve を流すなら、動いている serve を止めてからやり直す",
                            )
                        ) from None
                    if not waiting:
                        print(
                            tr(
                                "ほかの relkb がこの置き場を使っているので、済むか、起動し終わるのを待つ",
                                t"（{LOCK_WAIT_SECONDS} 秒のあいだ進まなければやめる）",
                            ),
                            file=sys.stderr,
                        )
                        waiting = True
                    time.sleep(LOCK_POLL_SECONDS)
            # 落ちた前の持ち主が残したポートを、次の持ち主の分として読ませない
            file.truncate(0)
            os.utime(file.fileno())
            try:
                yield True
            finally:
                file.truncate(0)

    def _prepare(self) -> None:
        """データの置き場を作り、本人だけが入れる権限にする。"""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 既にあるフォルダには mkdir の mode が効かないので、毎回直す
        self.root.chmod(0o700)

    @contextmanager
    def flag(self, name: str) -> Iterator[IO[str]]:
        """`relkb mcp` と serve が互いの居ることを知らせ合うファイル（`run/`）を開く（ADR 0044）。

        中身は使わず、flock だけを使う。プロセスが落ちても OS が放すので、居ない相手の印が残らない。

        Args:
            name: `clients`（標準入出力でつないでいるクライアント）・`start`（裏の serve を起動している
                クライアント）・`serve`（人かサービスが起動した serve）・`background`（裏で起動した serve）のどれか。

        Yields:
            開いたファイル。閉じると、取ったロックを放す。
        """
        self._prepare()
        (self.root / "run").mkdir(exist_ok=True)
        with (self.root / "run" / name).open("a") as file:
            yield file

    @contextmanager
    def held(self, name: str, operation: int) -> Iterator[None]:
        """`flag` のファイルのロックを、取れるまで待って持つ。

        Args:
            name: ファイルの名前（`flag` を参照）。
            operation: fcntl.LOCK_SH（何人でも持てる）か fcntl.LOCK_EX（1 人だけ）。

        Yields:
            ロックを持っているあいだ。
        """
        with self.flag(name) as file:
            fcntl.flock(file, operation)
            yield

    def in_background(self) -> bool:
        """置き場を開いているのが、`relkb mcp` が裏で起動した serve かを確かめる。

        Returns:
            裏の serve が動いていれば真。人かサービスが serve を起動すれば、譲って止まる。
        """
        with self.flag("background") as file:
            return not taken(file)

    @property
    def _lock_file(self) -> Path:
        """ロックを取るファイル。serve が持っているあいだは、受け付けているポートが書いてある。"""
        return self.root / "lock"

    def serving_on(self, port: int | None) -> None:
        """ロックを持つ serve が、今の口を受け付けているポートをロックのファイルに書く（ADR 0040）。

        ロックを持っているあいだだけ呼ぶ。放すときは lock が空にするが、serve は止め始めたときに None で
        先に消す（止まる途中で待ち受けを閉じたあと、空いたポートを別のプロセスが取りうるため）。

        Args:
            port: 今の口（127.0.0.1）のポート。None なら消す。

        Raises:
            OSError: ロックのファイルに書けないとき。
        """
        self._lock_file.write_text("" if port is None else f"{port}\n")

    def serving(self) -> int | None:
        """ロックを持つ serve が受け付けているポートを、ロックを取らずに読む。

        Returns:
            ポート。serve でない relkb（import・merge・call）が持っている・誰も持っていない・serve が
            受け付けの前か止め始めたあと・中身が 1〜65535 の数字でないなら None。
        """
        try:
            text = self._lock_file.read_bytes().strip()
        except OSError:
            return None
        if _PORT.fullmatch(text) is None or not 0 < int(text) < 65536:
            return None
        return int(text)

    @property
    def token_file(self) -> Path:
        """接続に使う合言葉のファイル。"""
        return self.root / "token"

    @property
    def passkeys_file(self) -> Path:
        """承認画面（ADR 0038）に登録したパスキーの公開鍵のファイル。フォルダごと本人だけが入れる権限にする。"""
        return self.root / "admin" / "passkeys.json"

    @property
    def public_token_file(self) -> Path:
        """公開口（ADR 0031）の接続に使うトークンのファイル。今の口の合言葉とは別にする。"""
        return self.root / "public-token"

    def token(self) -> str:
        """接続に使う合言葉を返す。無ければ 32 バイトの乱数で作る。

        Returns:
            合言葉（16 進の 64 字）。作り方と検査は `_secret` を参照。

        Raises:
            BadTokenFileError: 既にあるファイルの中身か場所が、決まった形でないとき。
        """
        return _secret(self.token_file, tr("合言葉"))

    def existing_token(self) -> str | None:
        """既にある合言葉を、作らず権限も直さずに読む（ロックを持たない CLI が serve につなぐときに使う）。

        Returns:
            合言葉（16 進の 64 字）。ファイルが無い・普通のファイルでない・形が違う・読めないなら None。
        """
        # FIFO などを読みに行って止まらない
        if not self.token_file.is_file():
            return None
        try:
            value = self.token_file.read_bytes().decode(errors="replace").strip()
        except OSError:
            return None
        return value if _TOKEN.fullmatch(value) else None

    def public_token(self) -> str:
        """公開口の接続に使うトークンを返す。無ければ 32 バイトの乱数で作る（合言葉と同じ作法）。

        Returns:
            公開トークン（16 進の 64 字）。作り方と検査は `_secret` を参照。

        Raises:
            BadTokenFileError: 既にあるファイルの中身か場所が、決まった形でないとき。
        """
        return _secret(self.public_token_file, tr("公開トークン"))


def _secret(path: Path, label: str) -> str:
    """接続に使う秘密の値をファイルから読む。無ければ 32 バイトの乱数で作る。

    Args:
        path: 値を置くファイル。
        label: 断るときの文に入れる、値の呼び名（合言葉・公開トークン）。

    Returns:
        値（16 進の 64 字）。ファイルは最初から本人だけが読める権限（0600）で作る。
        作ってから権限を変えると、そのあいだは同じ機械の別の利用者が読めるため。
        既にあるファイルの権限が緩んでいれば、0600 に直す。

    Raises:
        BadTokenFileError: 既にあるファイルの中身が、16 進の 64 字でないとき（空・壊れている）と、
            その場所が普通のファイルでないとき（フォルダ・リンク先の無いシンボリックリンク）。
    """
    # フォルダや、リンク先の無いシンボリックリンクは、読めず作れもしない
    if os.path.lexists(path) and not path.is_file():
        raise BadTokenFileError(
            tr(
                t"{label}のファイル（{path}）が普通のファイルでない。消して起動し直す",
                "（作り直したら、接続の設定も足し直す）",
            )
        )
    if path.exists():
        path.chmod(0o600)
        value = path.read_bytes().decode(errors="replace").strip()
        if _TOKEN.fullmatch(value) is None:
            raise BadTokenFileError(
                tr(
                    t"{label}のファイル（{path}）の形が違う（16 進の 64 字でない）。",
                    "消して起動し直す（作り直したら、接続の設定も足し直す）",
                )
            )
        return value
    value = secrets.token_hex(32)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(value + "\n")
    return value


@dataclass(frozen=True)
class KnowledgeBase:
    """開いたナレッジベース。使い終わったら ops・store の順に閉じる（開いた逆）。"""

    store: RelateStore
    ops: RelateOpsStore
    docs: DocFolder
    search: SearchClaims
    remember: RememberClaim
    recheck: RecheckClaim
    retire: RetireClaim
    history: ShowHistory
    ingest: IngestRun
    read_ops: ReadOps
    write_procedure: WriteProcedure
    decide_procedure: DecideProcedure
    share: ShareProcedure
    write_doc: WriteDoc
    read_doc: ReadDoc
    edit_doc: EditDoc
    fetch_doc: FetchDoc
    merge: MergeClaims
    propose_disposal: ProposeDisposal
    # 原文の掃除の提案・提案の一覧と中身・残すものの選び直し・実行・却下は、ツールにも CLI にも出さない（承認画面だけが呼ぶ。ADR 0038）
    proposals: ShowProposals
    sweep: ProposeSweep
    keep: KeepInProposal
    execute: ExecuteProposal
    reject: RejectProposal

    def close(self) -> None:
        """開いた保存先を、開いた逆の順に閉じる。"""
        self.ops.close()
        self.store.close()


def open_knowledge_base(
    home: Home,
    clock: Clock = local_now,
    embedder: Embedder | None = None,
    stopping: Callable[[], bool] = lambda: False,
    fetcher: PageFetcher | None = None,
) -> KnowledgeBase:
    """データの置き場をそろえ、保存先を確かめてから書き込み用に開く。

    操作の記録の保存先だけが壊れていて開けなければ、手順のツールと、消すことだけを断る形で開く（ADR 0017）。
    書き込み用に開く前に、保存先を読み取り専用で開いて、減ることの無い 4 つの数と、最後に書き込んだ
    relate の版を読む。どれかの数が書き出しより少なければ開かない。版が今と違えば、保存先を控えに写して
    から開く。埋め込みモデルがあれば、開いたあとで埋め込みをそろえる。控えのこと・埋め込みの進み具合・
    起動時の書き出し直しの結果は、標準エラーに 1 行ずつ出す。

    Args:
        home: データの置き場。
        clock: 今の日時を返す関数。
        embedder: 埋め込みモデル。None なら埋め込みを使わない。
        stopping: 止める合図を受けていれば真を返す関数。真なら、埋め込みをそろえる途中でやめる。
        fetcher: Web のページの取り方。None なら、環境変数 RELKB_READER_URL を読んで WebFetcher を作る。

    Returns:
        開いたナレッジベース。

    Raises:
        StoreBehindError: 主張の保存先が開けないか、書き出しより古いか、書き出しの行が読めないとき。
        BackupError: 版が変わったのに、控えを取れないとき（版の形が違う・写せない）。
        StoreLockedError: ほかのプロセスが保存先を書き込み用に開いているとき。
        EmbedderError: 埋め込みをそろえる途中で、モデルが計算に失敗したとき（保存先は閉じる）。
    """
    kb = KbFolder(home.kb)
    kb.prepare()
    written_by, same, backed_up = _check_store(home)
    if not backed_up and written_by is not None and written_by != VERSION:
        print(_back_up(home, home.store, "store", written_by), file=sys.stderr)
    store = RelateStore(home.store)
    try:
        # 壊れているときの代わり（ClosedOps）は、どの読み書きも断る
        ops = cast("RelateOpsStore", _ops_or_closed(home))
    except Exception:
        store.close()
        raise
    if embedder is not None:
        try:
            align_embeddings(store, embedder, lambda line: print(line, file=sys.stderr), stopping)
        except Exception as error:
            ops.close()
            store.close()
            reason = str(error).split("\n")[0]
            raise EmbedderError(
                tr(
                    t"起動時に埋め込みを計算できない（{reason}）。モデルを確かめるか、",
                    "RELKB_EMBED_MODEL を外して起動する（計算した分は残り、次の起動で続きから計算する）",
                )
            ) from None
    # 前回、書き出しの途中で落ちていても、ここで直る
    snapshot = store.snapshot(with_calls=False)
    warning, committed = kb.sync(snapshot, "startup")
    print(warning or _synced(home, committed=committed, same=same), file=sys.stderr)
    try:
        docs = _open_docs(home, kb, snapshot)
    except Exception:
        ops.close()
        store.close()
        raise
    remember = RememberClaim(store, kb, docs, clock, embedder)
    opened = KnowledgeBase(
        store=store,
        ops=ops,
        docs=docs,
        search=SearchClaims(store, docs, clock, embedder),
        remember=remember,
        recheck=RecheckClaim(store, kb, docs, clock),
        retire=RetireClaim(store, kb, clock),
        history=ShowHistory(store, docs, clock),
        ingest=IngestRun(ops, ClaudeCodeRecord(), clock),
        read_ops=ReadOps(ops, store, docs, clock),
        write_procedure=WriteProcedure(ops, clock),
        decide_procedure=DecideProcedure(ops, store, clock, lambda: _keep_adopted(home, ops)),
        share=ShareProcedure(ops, store, SharedFolder(home.shared), clock),
        write_doc=WriteDoc(store, docs, kb, clock),
        read_doc=ReadDoc(store, docs, clock),
        edit_doc=EditDoc(store, docs, kb, clock),
        fetch_doc=FetchDoc(store, docs, fetcher or WebFetcher(reader_url()), clock),
        merge=MergeClaims(store, remember, docs, kb, clock),
        propose_disposal=ProposeDisposal(store, ops, docs, clock, admin_origin()),
        proposals=ShowProposals(store, docs, clock),
        sweep=ProposeSweep(store, docs, clock),
        keep=KeepInProposal(store, clock),
        execute=ExecuteProposal(store, ops, docs, kb, clock),
        reject=RejectProposal(store, clock),
    )
    if isinstance(ops, ClosedOps):
        refusing: Any = ops.refusing
        return replace(
            opened,
            ingest=refusing,
            read_ops=refusing,
            write_procedure=refusing,
            decide_procedure=refusing,
            share=refusing,
        )
    return opened


def admin_origin() -> str | None:
    """承認画面の origin を、環境変数 RELKB_ADMIN_ORIGIN から読む（提案の返事に、人に伝える URL を書く）。

    形を確かめるのは `relkb serve` の起動のとき（cli の admin_port）で、ここでは確かめない。

    Returns:
        origin（前後の空白を落としたもの）。RELKB_ADMIN_PORT と RELKB_ADMIN_ORIGIN のどちらかが無ければ None。
    """
    origin = setting("RELKB_ADMIN_ORIGIN")
    if not origin or not setting("RELKB_ADMIN_PORT"):
        return None
    return origin


def reader_url() -> str | None:
    """変換サービスの URL を、環境変数 RELKB_READER_URL から読む（ADR 0026）。

    Returns:
        URL。空・未設定なら None。http か https の URL の形でなければ、標準エラーに 1 行出して None
        （起動は止めず、変換サービスを使わずに直接取る）。
    """
    value = setting("RELKB_READER_URL")
    if not value:
        return None
    if not is_url(value):
        print(
            # 値は出さない（変換サービスの合言葉が入っていることがある）
            tr(
                "RELKB_READER_URL が http か https の URL の形でないので、変換サービスを使わずに直接取る"
            ),
            file=sys.stderr,
        )
        return None
    return value


def _open_docs(home: Home, kb: KbFolder, snapshot: Snapshot) -> DocFolder:
    """文書のフォルダを開いて表を作り、まとめの写しを書き出しにそろえる。

    次の番号は、保存先の出所にある `doc:d<番号>` の最大と、書き出しに写しのある番号の最大と、消した文書の
    痕跡の番号の最大より大きくする（ファイルを消した番号を振り直さない。写しの git の履歴に、別の文書の版が
    積まれないようにする。ADR 0038）。消した文書の番号のファイルが残っていても、表に載せない（読めず、写さない）。
    残っているファイルと写しは消す（実行の途中で落ちたときの片付け）。
    片付けた文書・本文の無い番号を指す出所（消した文書を除く）・写しはあるのに本文の無いまとめ（消した文書を除く）・
    読まないファイル・1 行目が読めないファイル・写し直したまとめがあれば、
    標準エラーに 1 行ずつ出す（どれがあってもサーバーは起動する）。

    Args:
        home: データの置き場。
        kb: テキストの書き出し。
        snapshot: 保存先の中身（出所と痕跡を見る）。

    Returns:
        開いた文書のフォルダ。

    Raises:
        OSError: 文書のフォルダを作れない・読めないとき。
    """
    numbers = [n for n in (doc_number(s.locator) for s in snapshot.sources) if n is not None]
    copies = kb.doc_numbers()
    gone = {t.id: t for t in snapshot.tombstones if t.kind == "doc"}
    docs = DocFolder(home.docs, max([*numbers, *copies, *gone], default=0), gone.keys())
    cleaned = _clean_up(docs, kb, gone)
    # 消した文書は本文が無くて正しい（引く主張の無くなった出所のノードは残る。ADR 0038）
    missing = sum(docs.meta(number) is None for number in numbers if number not in gone)
    orphans = sum(docs.meta(number) is None for number in copies if number not in gone)
    found = [
        cleaned,
        tr(t"本文の無い文書を指す doc: の出所が {missing} 件") if missing else "",
        tr(t"kb/docs/ に写しがあるのに本文の無いまとめが {orphans} 本") if orphans else "",
        tr(t"名前が d<番号>.md の形でないので読まないものが {docs.ignored} 個")
        if docs.ignored
        else "",
        tr(t"1 行目が読めないので本文が無い扱いの文書が {docs.broken} 本") if docs.broken else "",
    ]
    if any(found):
        print(f"{home.docs}: " + tr("。").join(line for line in found if line), file=sys.stderr)
    texts = {n: text for n in docs.notes() if (text := docs.file_text(n)) is not None}
    warning, copied = kb.sync_docs(texts, "startup docs")
    if warning or copied:
        print(
            warning or tr(t"まとめの写しを {copied} 本写し直した（startup docs）"), file=sys.stderr
        )
    return docs


def _clean_up(docs: DocFolder, kb: KbFolder, gone: Mapping[int, Tombstone]) -> str:
    """消した文書のファイルとまとめの写しが残っていれば消す（実行の途中で落ちたときの片付け。ADR 0038）。

    ファイルは、1 行目の取得元（そろえた形）と入り方が痕跡と合うときだけ消す（別の置き場の書き出しを取り込んだ
    など、同じ番号の別の文書かもしれないものは消さずに知らせる）。写しは、作業ツリーに残ったものと、消したのに
    削除がコミットされていないものを片付ける。

    Args:
        docs: 開いた文書のフォルダ。
        kb: テキストの書き出し。
        gone: 痕跡のある文書の番号から、その痕跡への対応。

    Returns:
        片付けたとき・消さなかったファイルがあるとき・消すかコミットに失敗したときに、標準エラーに出す文。
        何も無ければ空。
    """
    files: list[int] = []
    kept: list[int] = []
    for number, tombstone in sorted(gone.items()):
        # 消した文書は表に載っていないので、ファイルを直に見る
        if not docs.path(number).is_file():
            continue
        head = docs.read_head(number)
        same = head is not None and (clean_origin(head.origin), head.via) == (
            tombstone.origin,
            # 取れていなかった原文（failed）のファイルの 1 行目は、変換サービスで取ったまま
            "reader" if tombstone.via == "failed" else tombstone.via,
        )
        (files if same else kept).append(number)
    lines = []
    try:
        docs.delete(files)
    except OSError as error:
        lines.append(tr(t"消した文書のファイルを消せなかった（次の起動で消す）: {error}"))
    notes = sorted(n for n, t in gone.items() if (t.origin, t.via) == ("", ""))
    warning, copies = kb.sync_drops(notes, "startup dispose")
    if files or copies:
        lines.insert(
            0, tr(t"消した文書のファイルが {len(files)} 本・写しが {copies} 本残っていたので消した")
        )
    if kept:
        lines.append(
            tr(
                t"{tr('・').join(f'd{n}' for n in kept)} は消した文書と取得元か入り方が違うので消さなかった",
                "（ファイルを確かめる）",
            )
        )
    return tr("。").join([*lines, *([warning] if warning else [])])


def _synced(home: Home, *, committed: bool, same: bool | None) -> str:
    """起動時の書き出し直しがうまくいったときに出す 1 行を返す。

    Args:
        home: データの置き場。
        committed: 書き出し直してコミットしたら真。
        same: 4 つの数が、保存先と書き出しで同じだったら真。書き出しが無かったら None。

    Returns:
        出す 1 行。数が同じなのにコミットしたときは、書き出しの中身が保存先と違っていた
        （4 つの数では拾えない古い保存先かもしれない）ので、前の中身の在りかを添える。
    """
    if not committed:
        return tr("書き出しは保存先と同じ")
    if same is None:
        return tr("書き出しを作ってコミットした（startup）")
    if same:
        return tr(
            "書き出しが保存先と違っていたので、保存先に合わせて書き直した（startup）。",
            t"前の中身は {home.kb} の git の履歴にある",
        )
    return tr("書き出しが保存先より遅れていたので、書き出し直してコミットした（startup）")


def _check_store(home: Home) -> tuple[str | None, bool | None, bool]:
    """保存先を読み取り専用で開いて、書き出しより古くないかを確かめる。

    比べるのは、減ることの無い 4 つの数（主張の数・閉じた主張の数・出所の引用の数に、それぞれ消した主張の
    痕跡の分を足したものと、痕跡の件数。ADR 0007・0038）。

    Args:
        home: データの置き場。

    Returns:
        保存先を最後に書き込み用に開いた relate の版（保存先が無いか空か、Meta が無ければ None）と、
        4 つの数が保存先と書き出しで同じなら真（書き出しが無ければ None）と、前の版の印のままだったので
        控えを取ったなら真。

    Raises:
        StoreBehindError: 保存先のファイルが壊れていて開けないとき、保存先の数のどれかが書き出しより少ないとき
            （保存先を失ったか、古い控えから戻したとき。そのまま開くと、書き出しを古い中身で上書きし、失われた主張の番号を使い回す）と、
            書き出しの行が JSON として読めないとき。
    """
    stored, written_by, backed_up = (0, 0, 0, 0), None, False
    if home.has_store:
        try:
            store, backed_up = _probe(home, home.store, "store", RelateStore)
        except relate.OperationalError as error:
            reason = str(error).split("\n")[0]
            fix = _emptied(home.store) or tr(
                "別の場所へ退避して、relkb import で書き出しから作り直す"
            )
            raise StoreBehindError(
                tr(t"保存先（{home.store}）を開けない（{reason}）。{fix}")
            ) from None
        try:
            stored, written_by = store.counts(), store.written_by()
        finally:
            store.close()
    exported = _exported_counts(home)
    if exported is None:
        return written_by, None, backed_up
    if any(have < want for have, want in zip(stored, exported, strict=True)):
        names = (tr("主張"), tr("閉じた主張"), tr("出所の引用"), tr("痕跡"))
        shown_counts = tr("・").join(
            tr(t"{name} {have} と {want}")
            for name, have, want in zip(names, stored, exported, strict=True)
        )
        raise StoreBehindError(
            tr(
                t"保存先（{home.store}）が書き出し（{home.kb / 'claims.jsonl'}）より古い",
                t"（保存先と書き出しの順に、{shown_counts}。主張・閉じた主張・出所の引用は、消した主張の痕跡の分を",
                "足した数）。保存先があれば別の場所へ退避し、",
                "`relkb import` で作り直す（件数の少ないフォルダを `relkb import` に渡したせいなら、",
                t"{home.kb} を別の場所へ退避してから起動し直す）",
            )
        )
    return written_by, stored == exported, backed_up


def _probe[T: RelateConnection](home: Home, path: Path, name: str, kind: type[T]) -> tuple[T, bool]:
    """保存先を読み取り専用で開く。前の版の印のままで開けなければ、控えを取り、印を付け替えてから開き直す。

    relate 1.5 は、1.4 以前の保存先を最初に書き込み用で開いたときに印のファイルを付け替え、それまでは読み取り
    専用で開けない。付け替えると前の版では開けなくなるので、付け替える前に控えを取る（ADR 0003）。

    Args:
        home: データの置き場。
        path: 保存先のフォルダ。
        name: 控えの名前の頭（`store` か `ops`）。
        kind: 開く保存先の型。

    Returns:
        読み取り専用で開いた保存先と、控えを取ったなら真。

    Raises:
        BackupError: 控えを取れないとき（付け替えずに止める）。
        relate.OperationalError: 保存先のファイルが壊れていて開けないとき。
    """
    try:
        return kind(path, read_only=True), False
    except StoreNotAdoptedError:
        print(_back_up(home, path, name, _BEFORE_ADOPTION), file=sys.stderr)
        kind.adopt(path)
        return kind(path, read_only=True), True


def _emptied(path: Path) -> str:
    """ディスクの空きが無いまま止まったせいで開けない保存先の、直し方を返す。

    空きが無いまま止まると、relate は見出し（WAL_MAGIC バイト）も書けていない記録のファイルを残し、空きを作っても
    次に開くのを断る。覚えた中身はほかのファイルにあるので、そのファイルを退ければ開く。relkb は勝手に動かさない。

    Args:
        path: 保存先のフォルダ。

    Returns:
        直し方の文。中身の無い記録のファイルが無ければ空。
    """
    empty = [log for log in sorted(path.glob("wal/*.log")) if log.stat().st_size < WAL_MAGIC]
    if not empty:
        return ""
    files = tr("、").join(str(log) for log in empty)
    return tr(
        "空きが無いまま止まったときに残る、中身の無いファイルがある。",
        t"空きを作り、{files} を別の場所へ移して起動し直す（覚えた中身はほかのファイルにある）",
    )


# claims.jsonl のほかに、書き出しが必ず書くファイル（kb_folder の _FILES）
_OTHER_FILES = ("tombstones.jsonl", "entities.jsonl", "sources.jsonl")


def _exported_counts(home: Home) -> tuple[int, int, int, int] | None:
    """書き出し（claims.jsonl と tombstones.jsonl）の、4 つの数を数える。

    Args:
        home: データの置き場。

    Returns:
        主張の数・閉じた主張の数・出所の引用の数に、それぞれ消した主張の痕跡の分を足したものと、痕跡の件数
        （保存先の counts と同じ数え方）。主張は、主張の番号と痕跡の主張の番号を合わせて 1 回ずつ数え、痕跡に
        ある番号は閉じた主張として痕跡の引用の数で数える（書き出しは痕跡を先に差し替えるので、途中で落ちると
        同じ番号が両方に残る。kb_folder の _FILES）。書き出しのファイルが 1 つも無ければ None（初めての起動）。
        tombstones.jsonl が無ければ、痕跡は 0 件（前の版の書き出し）。空行は飛ばす。

    Raises:
        StoreBehindError: 行が JSON として読めないときと、ほかの書き出しのファイルがあるのに claims.jsonl が
            無いとき（壊れた書き出し。主張 0 件と数えると、古い保存先でも開いてしまう）。比べられないので開かない。
    """
    paths = home.kb / "claims.jsonl", home.kb / "tombstones.jsonl"
    if not paths[0].is_file():
        others = [name for name in _OTHER_FILES if (home.kb / name).is_file()]
        if not others:
            return None
        raise StoreBehindError(
            tr(
                t"書き出し（{home.kb}）に {tr('・').join(others)} があるのに claims.jsonl が無く、保存先と比べられない。",
                t"{home.kb} を別の場所へ退避して起動し直すと、保存先から書き出し直す",
            )
        )
    # 主張の番号から、閉じているかと引用の数
    claims: dict[int, tuple[bool, int]] = {}
    tombstones: list[tuple[str, int, int]] = []

    def claim(row: dict[str, Any]) -> None:
        claims[int(row["id"])] = (row["closed_at"] is not None, len(row["cites"]))

    def tombstone(row: dict[str, Any]) -> None:
        kind = row["kind"]
        tombstones.append((kind, int(row["id"]), int(row["cites"]) if kind == "claim" else 0))

    for path, count in zip(paths, (claim, tombstone), strict=True):
        if path.is_file():
            _count(home, path, count)
    merged = claims | {i: (True, cites) for kind, i, cites in tombstones if kind == "claim"}
    return (
        len(merged),
        sum(closed for closed, _ in merged.values()),
        sum(cites for _, cites in merged.values()),
        len(tombstones),
    )


def _count(home: Home, path: Path, count: Callable[[dict[str, Any]], None]) -> None:
    """書き出しのファイルを、空行を飛ばして 1 行ずつ JSON として読み、数える関数に渡す。

    Args:
        home: データの置き場。
        path: 書き出しのファイル。
        count: 1 行ぶんの辞書を受けて数える関数。欄が無い・型が違えば KeyError・TypeError・ValueError を送出する。

    Raises:
        StoreBehindError: 行が JSON として読めないか、数える欄が読めないとき（比べられないので開かない）。
    """
    # 区切りは \n だけ（本文の U+2028 などで割らない）
    for number, line in enumerate(path.read_bytes().split(b"\n"), start=1):
        if not line.strip():
            continue
        try:
            count(json.loads(line))
        except ValueError, TypeError, KeyError:
            raise StoreBehindError(
                tr(
                    t"書き出し（{path}）の {number} 行目が読めず、保存先と比べられない。手で直したなら戻すか、",
                    t"{home.kb} を別の場所へ退避して起動し直す（どこが外れているかは、",
                    "保存先の無い置き場で `relkb import` に渡すと分かる）",
                )
            ) from None


class ClosedOps:
    """開けない操作の記録の保存先の代わり。どの読み書きも、使えない理由と直し方を付けて断る（ADR 0017）。"""

    def __init__(self, advice: str) -> None:
        """断る文を受け取る。

        Args:
            advice: 使えない理由と直し方。
        """
        self._advice = advice

    def refusing(self, *_: object) -> Reply:
        """手順のツールの代わりに、断る返事を返す。

        Returns:
            使えない理由と直し方。
        """
        return rejection(self._refused())

    def close(self) -> None:
        """何も開いていないので、何もしない。"""

    def __getattr__(self, name: str) -> NoReturn:
        """保存先の読み書き（消してよいかを確かめるときの、手順の根拠の読み出しなど）を断る。

        Args:
            name: 呼ばれた読み書きの名前。

        Raises:
            Rejected: 必ず。
        """
        raise self._refused()

    def _refused(self) -> Rejected:
        """断る理由を作る。

        Returns:
            使えない理由と直し方。
        """
        return refuse("ops_unavailable", self._advice)


def _ops_or_closed(home: Home) -> RelateOpsStore | ClosedOps:
    """操作の記録の保存先を開く。壊れていれば、断るだけの代わりを返す（主張の検索や記録は止めない。ADR 0017）。

    `ops/` が無い（空の）のに控えがあるときも開かない。空から始めると、次に採否を決めたときに、残っている控えを
    空に近い中身で置き換えてしまう。

    Args:
        home: データの置き場。

    Returns:
        開いた保存先か、断るだけの代わり。

    Raises:
        BackupError: 版が変わったのに、控えを取れないとき。
        StoreLockedError: ほかのプロセスが書き込み用に開いているとき。
    """
    try:
        _settle(home)
        if home.adopted.exists() and not _has_ops(home):
            return _closed(home, tr("ops/ が無いか空なのに、控えの ops.adopted がある"))
        ops = _open_ops(home)
    except relate.OperationalError as error:
        return _closed(home, str(error).split("\n")[0])
    except OSError as error:
        # フォルダを読む権限が無いときなど。relate が読み書きに失敗したときと同じ形の理由にする
        return _closed(home, f"io error: {error.strerror}")
    # 控えを取れなかったときや、控えを取らない版で決めた採否も守る
    if _missed_backup(home, ops):
        warning = _keep_adopted(home, ops)
        if warning:
            print(warning, file=sys.stderr)
    return ops


def _closed(home: Home, reason: str) -> ClosedOps:
    """開けない理由に直し方を添えて、断るだけの代わりを作り、標準エラーに 1 行出す。

    返事はエージェントが読むので、データの置き場のパスは出さず、置き場の中の名前だけを書く（ADR 0027）。

    Args:
        home: データの置き場。
        reason: 開けない理由。

    Returns:
        断るだけの代わり。
    """
    if home.adopted.exists():
        fix = tr(
            "relkb を止め、ops/ があれば別の場所へ移し、最後に採否を決めたときの控え ops.adopted を ops という名前で",
            "コピーして、起動し直す（手順が要らなければ、ops.adopted も別の場所へ移すと空から始まる）",
        )
    else:
        fix = tr(
            "控え（ops.bak-…）があれば戻す。無ければ、別の場所へ退避すると空から始まる",
            "（操作の記録と手順は無くなる）",
        )
    if "io error" in reason:
        fix = tr(
            "データの置き場の空きと、読み書きの権限を確かめて、relkb を起動し直す。",
            t"それでも開けなければ、次のようにする: {fix}",
        )
    fix = _emptied(home.ops) or fix
    text = tr(
        t"操作の記録と手順の保存先（データの置き場の ops/）を開けない（{reason}）ので、手順のツールと、記録を消すことは",
        t"使えない。検索や、覚えることは使える。直し方: {fix}",
    ).replace(f"{home.root}/", "")
    print(f"{home.ops}: {text}", file=sys.stderr)
    advice = tr(t"{text}。置き場のファイルは自分で触らず、この直し方を利用者に伝える")
    return ClosedOps(advice)


def _has_ops(home: Home) -> bool:
    """操作の記録の保存先に中身があるかを確かめる。

    Args:
        home: データの置き場。

    Returns:
        フォルダがあって、空でなければ真。
    """
    return home.ops.is_dir() and any(home.ops.iterdir())


def _open_ops(home: Home) -> RelateOpsStore:
    """操作の記録の保存先を書き込み用に開く。版が変わっていれば、先に控えを取る。

    主張の保存先と違って、テキストの書き出しと比べる確認（`_check_store`）は当てない。操作の記録は
    書き出さないので比べる相手が無く、主張の数を数える `counts()` は必ず 0 になって、主張が 1 件でも
    あれば古いと判定されてしまう。

    Args:
        home: データの置き場。

    Returns:
        開いた保存先。

    Raises:
        BackupError: 版が変わったのに、控えを取れないとき。
        relate.OperationalError: 保存先のファイルが壊れていて開けないとき。
        StoreLockedError: ほかのプロセスが書き込み用に開いているとき。
    """
    written_by, backed_up = None, False
    if _has_ops(home):
        probe, backed_up = _probe(home, home.ops, "ops", RelateOpsStore)
        try:
            written_by = probe.written_by()
        finally:
            probe.close()
    if not backed_up and written_by is not None and written_by != VERSION:
        print(_back_up(home, home.ops, "ops", written_by), file=sys.stderr)
    return RelateOpsStore(home.ops)


def _settle(home: Home) -> None:
    """控えを差し替える途中で落ちていれば、よけてあった前の控えを元の名前に戻し、残りを片付ける。

    Args:
        home: データの置き場。
    """
    fresh, before = _beside(home)
    if before.exists() and not home.adopted.exists():
        before.rename(home.adopted)
    for left in (fresh, before):
        shutil.rmtree(left, ignore_errors=True)


def _beside(home: Home) -> tuple[Path, Path]:
    """控えを差し替えるあいだだけ使う、2 つの名前を返す。

    Args:
        home: データの置き場。

    Returns:
        写しかけの新しい控えと、よけておく前の控え。
    """
    name = home.adopted.name
    return home.adopted.with_name(f"{name}.tmp"), home.adopted.with_name(f"{name}.old")


def _missed_backup(home: Home, ops: RelateOpsStore) -> bool:
    """控えを取ったあとに決めた採否があるかを、日時で確かめる。

    控えを開いて採否を比べると、コマンドを 1 回呼ぶたびに約 0.3 秒延びるので、控えのフォルダの日時で見る。

    Args:
        home: データの置き場。
        ops: 開いた操作の記録の保存先。

    Returns:
        控えが無いか古くて、取り直すなら真。採否を読めなければ、残っている控えを置き換えないように偽。
    """
    try:
        newest = max((str(row["at"]) for row in _decisions(ops)), default="")
        if not home.adopted.exists():
            return bool(newest)
        taken = datetime.fromtimestamp(home.adopted.stat().st_mtime, UTC)
    except OSError, relate.Error, QueryError:
        return False
    return newest > to_stamp(taken)


def _decisions(ops: RelateOpsStore) -> list[dict[str, Any]]:
    """人が決めた採否を読む。起動を止めないように、ほかの欄の形は見ない。

    Args:
        ops: 開いた操作の記録の保存先。

    Returns:
        採否を決めた手順の、番号・採否・決めた日時・根拠。番号の順。
    """
    return ops.query(
        "MATCH (p:Procedure) WHERE p.decided_at IS NOT NULL "
        "RETURN p.id AS id, p.state AS state, p.decided_at AS at, p.claims AS claims ORDER BY id"
    )


def _keep_adopted(home: Home, ops: RelateOpsStore) -> str:
    """操作の記録の保存先を、採否を決めるたびに控え（`ops.adopted`）に写す（ADR 0018）。

    一時の名前に写し、開いて採否が同じことを確かめ、ディスクに書き終えてから、前の控えと差し替える。どこで
    落ちても、前の控えか新しい控えのどちらかが残る（`_settle`）。写すのは保存先を持つスレッドなので、その間に
    書き込みは無い。

    Args:
        home: データの置き場。
        ops: 開いている操作の記録の保存先。

    Returns:
        控えを取れなかったときに知らせる文（前の控えは残る）。取れたら空。
    """
    fresh, before = _beside(home)
    try:
        _settle(home)
        shutil.copytree(home.ops, fresh)
        copied = RelateOpsStore(fresh, read_only=True)
        try:
            same = _decisions(copied) == _decisions(ops)
        finally:
            copied.close()
        if not same:
            raise OSError(tr("写した中身が元と違う"))
        # フォルダの日時は元から写るので、控えを取った日時にする（_missed_backup）
        fresh.touch()
        for path in (*fresh.rglob("*"), fresh):
            _flush(path)
        if home.adopted.exists():
            home.adopted.rename(before)
        fresh.rename(home.adopted)
        _flush(home.root)
        shutil.rmtree(before, ignore_errors=True)
    except (OSError, relate.Error, QueryError) as error:
        # 空きが足りないときに、写しかけで埋めたままにしない
        shutil.rmtree(fresh, ignore_errors=True)
        reason = str(error).split("\n")[0].replace(f"{home.root}/", "")
        return tr(
            t"手順の控えを取れなかった（{reason}）。手順の採否は保存してある。データの置き場の空きと権限を確かめる",
            "（次に起動したときか、採否を決めたときに、取り直す）",
        )
    return ""


def _flush(path: Path) -> None:
    """ファイルかフォルダの中身を、ディスクに書き終えるまで待つ（電源が落ちても、控えが空にならないように）。

    Args:
        path: ファイルかフォルダ。
    """
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _digest(folder: Path) -> str:
    """フォルダの中身（全部のファイルの相対パスと中身）の sha256 の先頭 12 字を返す。

    Args:
        folder: 中身を測るフォルダ。

    Returns:
        16 進の 12 字。中身が同じなら同じ値になる。
    """
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(folder)).encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:12]


def _back_up(home: Home, path: Path, name: str, written_by: str) -> str:
    """保存先を、前の版と中身から決まる名前の控え（`<名前>.bak-<前の版>-<中身の sha256 の先頭 12 字>`）に写す。

    中身から名前を決めるので、中身が同じなら写し直さず（起動のやり直しが続いても増えない）、中身が変われば
    別の控えになる。一時の名前（末尾に `.tmp`）に写し終えてから名前を変えるので、途中で落ちても、
    半端な控えが正しい名前で残らない。前に残った一時の名前の控えは消す。

    Args:
        home: データの置き場。
        path: 写す保存先のフォルダ。
        name: 控えの名前の頭（主張の保存先なら `store`、操作の記録なら `ops`）。保存先が 2 つあるので、
            どちらの控えかが名前で分かるようにする。
        written_by: 保存先を最後に書き込み用に開いた relate の版。

    Returns:
        起動時に出す 1 行。

    Raises:
        BackupError: 版の形が違う（英数字で始まり、英数字と `.`・`+`・`-` だけ、64 字まで、でない）とき
            と、写せない（名前が長すぎる・書けない・空きが足りない）とき。
    """
    if _VERSION.fullmatch(written_by) is None:
        raise BackupError(
            tr(
                t"保存先の Meta にある relate の版（{shown(written_by)}）の形が違うので、控えを取れず、",
                "開かない（英数字で始まり、英数字と . + - だけ、64 字まで）。",
                "保存先を別の場所へ退避し、`relkb import` で作り直す",
            )
        )
    changed = tr(t"relate の版が {written_by} から {VERSION} に変わった")
    try:
        for leftover in home.root.glob(f"{name}.bak-*.tmp"):
            # 前回、写す途中で落ちた残り
            shutil.rmtree(leftover)
        backup = home.root / f"{name}.bak-{written_by}-{_digest(path)}"
        if backup.exists():
            return tr(t"{changed}。同じ中身の控え（{backup}）が既にあるので写し直さない")
        temporary = backup.with_name(backup.name + ".tmp")
        shutil.copytree(path, temporary)
        temporary.rename(backup)
    except OSError as error:
        reason = str(error).split("\n")[0]
        raise BackupError(
            tr(
                t"{changed}が、保存先の控えを写せないので開かない（{reason}）。",
                t"{home.root} の空きと書き込みの権限を確かめて起動し直す",
            )
        ) from None
    return tr(t"{changed}ので、保存先を {backup} に写した")
