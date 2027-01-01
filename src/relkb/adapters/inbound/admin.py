"""人が消す提案を承認・却下する Web の承認画面（ADR 0038）。

今の口・公開口とは別の待ち受けで、ブラウザの画面をサーバーで組み立てて返す。承認と却下は、登録済みのパスキーの
署名を確かめたときだけ呼ぶ。提案のうち残すものの選び直しは、消す範囲を狭める（消す → 残す）ほうだけを署名なしで
受け、広げる（残す → 消す）ほうは承認・却下と同じく署名を確かめる。エージェントは同じ機械から要求を送れても、
パスキーの秘密鍵は認証器の中にあるので署名を作れない（署名なしで届くのは、消す範囲を狭める要求だけ）。画面の処理は全部 `async def` で、受け付けのループのスレッドで kb を呼ぶ（ADR 0010）。
"""

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, replace
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import (
    base64url_to_bytes,
    bytes_to_base64url,
    decode_credential_public_key,
    decoded_public_key_to_cryptography,
    options_to_json_dict,
    parse_authentication_credential_json,
    parse_client_data_json,
    parse_registration_credential_json,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticationCredential,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from relkb.adapters.home import KnowledgeBase
from relkb.adapters.inbound.public import source_of
from relkb.adapters.inbound.server import (
    _close,
    _drain,
    _quietly_cut,
    _read_body,
    _refuse,
    _refuse_too_long,
    _replaying,
)
from relkb.application.services.replies import Caller, Clock, Reply, flat, logged
from relkb.application.use_cases.disposal import ProposalView
from relkb.domain.entities.documents import DOC_KINDS
from relkb.domain.entities.records import NewCall, Proposal
from relkb.domain.services.rules import shown
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import language, tr

# 承認画面からの呼び出しの記録に残す、相手の名前
ADMIN = "admin"
# 要求の本体の上限。署名の JSON は数 KB なので、それより大きいものは読まない
MAX_BODY = 64 * 1024
# challenge を出してから署名を受け付けるまでの秒数。過ぎたら、画面を開き直してやり直す
CHALLENGE_SECONDS = 120
# 1 本も無いときに、署名なしで最初のパスキーを登録できる、起動からの秒数。過ぎたら起動し直す
ENROLL_SECONDS = 600
# 提案の中身で、1 ページに並べる文書の数（掃除の提案は数千本になる）。続きは ?page=N で送る
SHOWN = 200
# 掃除の画面の上の知らせに、原文の番号を並べる数の上限。残りは本数だけを書く（1 件ずつの欄には印が付く）
LINKED = 50
# 提案の番号の上限（保存先の整数の幅）。超える番号の提案は無い
MAX_NUMBER = 2**63 - 1
# 要求のパスの長さの上限（字）。この画面のパスはどれも 40 字までで、4,300 桁を超える番号は Python が整数に直せない
MAX_PATH = 200
# 画面の JS は自前の 1 本だけで、インラインの JS・よその読み込み・base の付け替え・フォームの送信を許さない
CSP = (
    "default-src 'self'; script-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'"
)
# どの返事にも付けるヘッダー（提案の中身を途中の機械やブラウザに残させず、中身の種類を推し量らせない）
HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
]
# 画面と実行の指紋の形（SHA-256 の 16 進）
DIGEST = re.compile(r"[0-9a-f]{64}")
# 選び直すもの（提案の全部・今のページに出ているもの・主張 1 件・文書 1 本）
ITEM = re.compile(r"all|shown|[cd][1-9][0-9]{0,17}")
BROKEN = (
    "パスキーのファイルが読めない。登録も承認も却下もできない。サーバーを止め、admin/passkeys.json を"
    "直すか消してから起動し直す"
)
LATE = (
    "最初のパスキーを署名なしで登録できるのは、サーバーが起動してから 10 分の間だけ。"
    "サーバーを起動し直してから 10 分以内に登録する"
)
# 実行・却下を断った理由を、画面を見る人向けに言い換えた文（理由の名前 → 文）
WHY = {
    "changed": "提案したあとで中身が変わったか、画面を開いたあとで消すものが変わった（残すものを選び直したか、"
    "原文が使われた）ので、実行しなかった。画面を開き直して確かめる（中身が変わっていれば、却下して"
    "提案を出し直してもらう）",
    "expired": "期限を過ぎたので、実行しなかった",
    "still_cited": "対象の文書が、ほかの主張かまとめから引かれているので、実行しなかった。"
    "却下して、提案を出し直してもらう",
    "not_purgeable": "保存先が消すのを断ったので、実行しなかった。却下して、提案を出し直してもらう",
    "depended_on": "対象の主張が、ほかの主張の根拠か置き換え元になっているので、実行しなかった。"
    "却下して、提案を出し直してもらう",
    "in_procedure": "対象の主張が、手順の根拠になっているので、実行しなかった。"
    "却下して、提案を出し直してもらう",
    "ops_unavailable": "操作の記録と手順の保存先を開けず、手順の根拠になっているかを確かめられないので、実行しなかった。"
    "サーバーのログに出ている直し方のとおりに直してから、もう一度承認する",
    "not_closed": "対象の主張が閉じていないので、実行しなかった。却下して、提案を出し直してもらう",
    "not_found": "提案か、その対象が無い（既に消したものを含む）",
    "already_decided": "この提案は、既に実行したか却下した",
    "not_in_proposal": "この提案に無いものは選べない",
    "nothing_selected": "消すものが 1 つも選ばれていないので、実行しなかった",
    "unreadable_note": "本文の読めないまとめがあるので、文書は消さない"
    "（どの文書を書いているか確かめられない）",
}
# 署名なしの選び直しの口に、消す範囲を広げる要求が来たときの文
UNSIGNED = "「残す」から「消す」に戻すには、パスキーの署名が要る。画面のチェックボックスかボタンから操作する"
# パスキーの持ち主は固定の 1 人（使うのは利用者 1 人）
USER_ID = b"relkb-admin"
# 画面の JS と CSS（パッケージに入れて配る）
HERE = Path(__file__).parent
KINDS = {"bundle": "調べ物の束", "sweep": "引かれていない原文の掃除"}
# 画面の JS（admin.js）が出す文。{0} などの場所には、JS が値を入れる
SCRIPT_TEXTS = {
    "checking": "確かめている…",
    "failed": "できなかった（{0}: {1}）。もう一度押すとやり直せる",
    "restoring": "{0} を「消す」に戻す署名を待っている",
    "unchanged": "選び直せなかった（{0}: {1}）。もう一度やり直せる",
    "unreadable": "サーバーの返事が読めない（状態 {0}）",
    "unsure": "送ったあとで失敗した（{0}: {1}）。画面を開き直して、もう済んでいるかを確かめる",
}


def _script_texts() -> str:
    """画面の JS が出す文を、body の属性（data-*）にする。

    Returns:
        今の言語の文を並べた属性。頭に空白が付く。
    """
    return "".join(f' data-{name}="{_e(tr(text))}"' for name, text in SCRIPT_TEXTS.items())


@dataclass(frozen=True)
class AdminPort:
    """承認画面の設定。

    Attributes:
        port: 127.0.0.1 と ::1（あれば）で待ち受けるポート。0 なら空いているポート。
        origin: ブラウザが開く origin（`parse_origin` でそろえたもの）。Host・Origin・RP ID の照合に使う。
    """

    port: int
    origin: str

    @property
    def host(self) -> str:
        """Host で受け付ける名前とポート（既定のポートなら名前だけ）。"""
        return self.origin.partition("://")[2]

    @property
    def rp_id(self) -> str:
        """パスキーの RP ID（origin の名前）。"""
        return self.host.rpartition(":")[0] if ":" in self.host else self.host


def parse_origin(value: str) -> str:
    """環境変数 RELKB_ADMIN_ORIGIN の値を、Host・Origin と比べる形にそろえる。

    受けるのは https の origin と、同じ機械のブラウザで開く `http://localhost:<ポート>`（ブラウザは
    localhost を安全な文脈として扱い、パスキーが使える）。

    Args:
        value: 環境変数の文字列。

    Returns:
        `https://<名前>[:<ポート>]` か `http://localhost[:<ポート>]`。名前は小文字にし、既定のポート
        （https は 443、http は 80）は書かない（ブラウザが送る Origin と同じ形）。

    Raises:
        ValueError: 形が違うとき（理由と直し方の文を持つ）。
    """
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError(_origin_help(value)) from None
    problem = _origin_problem(parts, value)
    if problem is not None:
        raise ValueError(problem)
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{parts.hostname}" + (
        f":{port}" if port not in (None, default) else ""
    )


def _origin_problem(parts: SplitResult, value: str) -> str | None:
    """RELKB_ADMIN_ORIGIN の形の誤りを 1 つ返す。

    Args:
        parts: 分けた URL。
        value: 環境変数の文字列（断る文に入れる）。

    Returns:
        断る文。形が合っていれば None。
    """
    name = parts.hostname or ""
    if any(mark in value for mark in "*@?#") or parts.path or not name:
        return _origin_help(value)
    try:
        ip_address(name)
    except ValueError:
        pass
    else:
        # WebAuthn は、origin の名前が IP アドレスだとパスキーを使わせない（Level 3 の 5.1.3・5.1.4）
        return tr(
            "RELKB_ADMIN_ORIGIN に IP アドレスは使えない（ブラウザがパスキーを使わせない）。",
            "同じ機械なら http://localhost:<ポート> にする",
        )
    if parts.scheme == "https" or (parts.scheme == "http" and name == "localhost"):
        return None
    return _origin_help(value)


def _origin_help(value: str) -> str:
    """RELKB_ADMIN_ORIGIN の形が違うときの文を作る。

    Args:
        value: 環境変数の文字列。

    Returns:
        断る文。
    """
    return tr(
        "RELKB_ADMIN_ORIGIN は https://<名前>[:<ポート>] か http://localhost:<ポート> にする",
        t"（パス・末尾の /・* は付けない。受け取った値: {shown(value)}）",
    )


@dataclass(frozen=True)
class Passkey:
    """登録済みのパスキー 1 本（公開鍵だけで、秘密鍵は認証器の外に出ない）。"""

    # credential id（base64url）。先頭 12 字を、決めた人の識別として提案に残す
    id: str
    # COSE の公開鍵（base64url）
    public_key: str
    sign_count: int
    created_at: str
    last_used_at: str | None = None


class Passkeys:
    """登録済みのパスキー。ファイル（`$RELKB_HOME/admin/passkeys.json`）は起動時に 1 回だけ読む。

    以後はメモリの一覧を正にする。動いているあいだにファイルを書き換えられても、登録済みの一覧は変わらない
    （書くのは、登録・外し・使った回数の更新のときだけ）。
    """

    def __init__(self, path: Path) -> None:
        """ファイルを読む。形が違えば、空として扱わずに壊れているとして持つ。

        Args:
            path: ファイル。フォルダごと、最初から本人だけが入れる権限で作る。
        """
        self._path = path
        self._keys: list[Passkey] = []
        # ファイルが読めなければ真。空として扱うと誰でも登録できてしまうので、登録も署名も全部断る
        self.broken = False
        try:
            self._keys = _stored(path)
        except (OSError, ValueError, TypeError) as error:
            self.broken = True
            print(
                tr(t"承認画面: パスキーのファイルが読めない（{flat(str(error))}）"), file=sys.stderr
            )

    def all(self) -> list[Passkey]:
        """登録済みのパスキーを、登録した順に返す。

        Returns:
            パスキー（メモリの一覧の写し）。
        """
        return list(self._keys)

    def save(self, keys: Sequence[Passkey]) -> None:
        """パスキーを書く。途中で落ちても前の中身が残るよう、別のファイルに書いてから差し替える。

        Args:
            keys: 書くパスキーの全部。
        """
        folder = self._path.parent
        folder.mkdir(mode=0o700, exist_ok=True)
        folder.chmod(0o700)
        written = self._path.with_suffix(".tmp")
        written.unlink(missing_ok=True)
        # 最初から 0600 で作る（作ってから権限を変えると、そのあいだ同じ機械の別の利用者が読める）
        descriptor = os.open(written, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump([asdict(key) for key in keys], file, ensure_ascii=False, indent=2)
            file.write("\n")
        written.replace(self._path)
        self._keys = list(keys)


def _stored(path: Path) -> list[Passkey]:
    """パスキーのファイルを読む。

    Args:
        path: ファイル。

    Returns:
        パスキー。ファイルが無ければ空。

    Raises:
        OSError: 読めないとき。
        ValueError: JSON でないか、リストでない・欄の型や値の形が違う・同じ id が 2 つあるとき。
        TypeError: 欄が足りないか、知らない欄があるとき。
    """
    if not path.exists():
        return []
    path.chmod(0o600)
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(tr("パスキーのリストでない"))
    keys = [Passkey(**row) for row in rows]
    for key in keys:
        texts = (key.id, key.public_key, key.created_at, key.last_used_at or "")
        if not all(isinstance(text, str) for text in texts) or type(key.sign_count) is not int:
            raise ValueError(tr("欄の型が違う"))
        if not key.id or bytes_to_base64url(base64url_to_bytes(key.id)) != key.id:
            raise ValueError(tr("id の形が違う"))
        _check_public_key(base64url_to_bytes(key.public_key))
        if not 0 <= key.sign_count < 2**32:
            raise ValueError(tr("使った回数が範囲の外"))
    if len({key.id for key in keys}) < len(keys):
        raise ValueError(tr("同じ id が 2 つある"))
    return keys


def _check_public_key(public_key: bytes) -> None:
    """署名を確かめるのに使える公開鍵かを見る（使えないものを持つと、署名のときに初めて落ちる）。

    Args:
        public_key: COSE の公開鍵。

    Raises:
        ValueError: 公開鍵として読めないとき。
    """
    try:
        decoded_public_key_to_cryptography(decode_credential_public_key(public_key))
    except Exception as error:
        # ライブラリは、壊れ方によって IndexError・KeyError・TypeError・独自の例外を出し分ける
        raise ValueError(tr(t"公開鍵を読めない（{type(error).__name__}）")) from None


@dataclass(frozen=True)
class Pending:
    """出した challenge 1 つで、何をしてよいか。"""

    # approve・reject・drop（提案。drop は残すものを消すに戻す）、add・remove（パスキー）、
    # register（登録の challenge）
    purpose: str
    # 提案の番号・外すパスキーの id・登録の入り方（first か added）
    target: str
    # 人が画面で見た指紋（承認と drop のとき）
    digest: str
    until: float
    # 消すに戻すものの名前（all・shown・c12・d5）と、それが指す主張と文書の一覧の指紋（drop のときだけ）
    item: str = ""
    listed: str = ""


class Challenges:
    """1 回だけ使える challenge を出し、返ってきたものを確かめる。

    出したものを溜めると、署名の要らない要求を重ねるだけで、人が署名している途中のものを押し出せる。溜めずに、
    何をしてよいかを challenge そのものに書き、起動ごとの鍵の HMAC で自分の出したものかを見分ける。
    """

    def __init__(self, ticks: Callable[[], float]) -> None:
        """時計を受け取る。

        Args:
            ticks: 秒を返す時計（増えるだけのもの）。期限を測る。
        """
        self._ticks = ticks
        self._key = secrets.token_bytes(32)
        # 使った challenge と、忘れてよくなる時刻
        self._used: dict[bytes, float] = {}

    def issue(
        self, purpose: str, target: str = "", digest: str = "", item: str = "", listed: str = ""
    ) -> bytes:
        """何をしてよいかを書き込んだ challenge を出す。サーバーは控えを持たない。

        Args:
            purpose: 署名で許すこと。
            target: 対象。
            digest: 人が画面で見た指紋。
            item: 消すに戻すものの名前（drop のときだけ）。
            listed: それが指す主張と文書の一覧の指紋（drop のときだけ）。

        Returns:
            challenge（改ざんを見分ける 32 バイトと、中身の JSON）。
        """
        until = self._ticks() + CHALLENGE_SECONDS
        fields = asdict(Pending(purpose, target, digest, until, item, listed))
        body = json.dumps({**fields, "nonce": secrets.token_hex(16)}).encode()
        return hmac.digest(self._key, body, "sha256") + body

    def read(self, challenge: bytes, purposes: Iterable[str]) -> Pending | None:
        """返ってきた challenge が自分の出したもので、まだ使えるかを確かめ、中身を読む。

        Args:
            challenge: 署名に入っていた challenge。
            purposes: この口で受ける用途。

        Returns:
            出したときの中身。出していない・書き換えた・使った・期限が過ぎた・別の用途の challenge なら None。
        """
        mac, body = challenge[:32], challenge[32:]
        if not hmac.compare_digest(mac, hmac.digest(self._key, body, "sha256")):
            return None
        fields = json.loads(body)
        del fields["nonce"]
        found = Pending(**fields)
        if challenge in self._used or found.until < self._ticks() or found.purpose not in purposes:
            return None
        return found

    def spend(self, challenge: bytes) -> None:
        """署名か登録の確かめが通った challenge を、もう受けないようにする。

        通らなかったものは控えない（控えると、署名の無い相手がいくらでも増やせる）。

        Args:
            challenge: read で読めた challenge。
        """
        now = self._ticks()
        self._used = {c: until for c, until in self._used.items() if until >= now}
        self._used[challenge] = now + CHALLENGE_SECONDS


def guard_admin(app: Any, admin: AdminPort) -> Any:
    """承認画面の入口の守りを app に被せる。

    本体を読む前に、Host が承認画面の名前とポートでなければ 421、GET・HEAD でない要求の Origin が承認画面の
    origin でなければ 403、パスが長すぎれば 404 で断る。そのあと本体を MAX_BODY まで読み、超えたら 413。合言葉と公開トークンは見ない
    （この口に MCP は無い）。

    Args:
        app: 包む ASGI のアプリ（承認画面）。
        admin: 承認画面の設定。

    Returns:
        ASGI のアプリ。断った要求は、状態の番号・送信元・パスを標準エラーに 1 行で残す。
    """

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await _close(scope, receive, send)
            return
        refusal = _refusal(scope, admin)
        if refusal is not None:
            _log(scope, refusal[0])
            await _drain(receive)
            await _refuse(send, *refusal)
            return
        read = await _read_body(receive, MAX_BODY)
        if read is None:
            return
        body, more = read
        if len(body) > MAX_BODY:
            _log(scope, 413)
            await _refuse_too_long(receive, send, more, MAX_BODY)
            return
        await _quietly_cut(app, scope, _replaying(body, receive), send)

    return guarded


def _sealed(app: Any) -> Any:
    """どの返事（入口で断った返事と、無いパスの 404 も含む）にも HEADERS を足す。

    Args:
        app: 包む ASGI のアプリ。

    Returns:
        ASGI のアプリ。
    """

    async def sealed(scope: Any, receive: Any, send: Any) -> None:
        async def sending(message: Any) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *HEADERS]}
            await send(message)

        await app(scope, receive, sending)

    return sealed


def _refusal(scope: Any, admin: AdminPort) -> tuple[int, str] | None:
    """本体を読む前の 3 つ（Host・Origin・パスの長さ）を当てる。

    Args:
        scope: ASGI の scope。
        admin: 承認画面の設定。

    Returns:
        断るなら状態の番号と本文。通すなら None。
    """
    headers = dict(scope["headers"])
    if headers.get(b"host", b"").decode("latin-1").lower() != admin.host:
        return 421, "Misdirected Request"
    if scope["method"] not in ("GET", "HEAD") and headers.get(b"origin") != admin.origin.encode():
        return 403, tr("forbidden: Origin が承認画面と違う")
    if len(scope["path"]) > MAX_PATH:
        return 404, "Not Found"
    return None


def _log(scope: Any, status: int) -> None:
    """断った要求を、公開口と同じ形で標準エラーに 1 行残す。

    送信元は、逆プロキシの中継（ループバックから `X-Forwarded-For` 付き）ならその最後の値、同じ機械の
    ブラウザから直に来たならその相手。

    Args:
        scope: ASGI の scope。
        status: 返す状態の番号。
    """
    where = logged(scope.get("path", ""))
    source = source_of(scope) or (scope.get("client") or (tr("送信元不明"),))[0]
    print(tr(t"承認画面: {status} {source} {where}"), file=sys.stderr)


def admin_app(
    kb: KnowledgeBase,
    admin: AdminPort,
    passkeys: Path,
    clock: Clock,
    ticks: Callable[[], float],
) -> Any:
    """承認画面のアプリ（入口の守りを被せたもの）を作る。

    Args:
        kb: 開いたナレッジベース。受け付けのループのスレッドで開いたもの。
        admin: 承認画面の設定。
        passkeys: 登録済みのパスキーのファイル。
        clock: 今の日時を返す関数。
        ticks: 秒を返す時計（増えるだけのもの）。

    Returns:
        ASGI のアプリ。lifespan は持たない。
    """
    screen = Screen(kb, admin, Passkeys(passkeys), clock, ticks)
    page, post = screen.page, ["POST"]
    routes = [
        Route("/", page(screen.index)),
        Route("/admin.js", screen.script),
        Route("/admin.css", screen.style),
        Route("/sweep", page(screen.sweep), methods=post),
        Route("/p/{number:int}", page(screen.detail)),
        Route("/p/{number:int}/keep", page(screen.keep), methods=post),
        Route("/p/{number:int}/options", page(screen.options), methods=post),
        Route("/p/{number:int}/decide", page(screen.decide), methods=post),
        Route("/passkeys", page(screen.keys)),
        Route("/passkeys/options", page(screen.key_options), methods=post),
        Route("/passkeys/decide", page(screen.key_decide), methods=post),
        Route("/passkeys/register", page(screen.register), methods=post),
    ]
    return _sealed(guard_admin(Starlette(routes=routes), admin))


@dataclass(frozen=True)
class Page:
    """組み立てる前のページ。パスキーの一覧の欄は、返す直前に Screen が足す。"""

    title: str
    # main の中の HTML。値は、作る側でエスケープしておく
    body: str
    status: int = 200


# 画面の処理が返すもの（ページか、JSON などのそのまま返す返事）
type Answer = Page | Response


class Screen:
    """承認画面の各ページと、パスキーの登録・署名の確かめ。"""

    def __init__(
        self,
        kb: KnowledgeBase,
        admin: AdminPort,
        passkeys: Passkeys,
        clock: Clock,
        ticks: Callable[[], float],
    ) -> None:
        """使うものを受け取る。

        Args:
            kb: 開いたナレッジベース。
            admin: 承認画面の設定。
            passkeys: 登録済みのパスキー。
            clock: 今の日時を返す関数。
            ticks: 秒を返す時計（増えるだけのもの）。登録の窓と challenge の期限は、時計を合わせ直されても
                開き直したり切れたりしないよう、日時ではなくこれで測る。
        """
        self._kb = kb
        self._admin = admin
        self._passkeys = passkeys
        self._clock = clock
        self._ticks = ticks
        self._challenges = Challenges(ticks)
        # 1 本も無いときに、署名なしで最初の 1 本を登録できる期限（起動から ENROLL_SECONDS 秒）
        self._enroll_until = ticks() + ENROLL_SECONDS
        self._script = (HERE / "admin.js").read_text(encoding="utf-8")
        self._style = (HERE / "admin.css").read_text(encoding="utf-8")

    def page(self, handler: Callable[[Request], Awaitable[Answer]]) -> Any:
        """画面の処理を包む。パスキーのファイルが読めなければ何もさせず、ページにはパスキーの一覧を足す。

        Args:
            handler: 画面の処理。

        Returns:
            Starlette の Route に渡す関数。
        """

        async def run(request: Request) -> Response:
            if self._passkeys.broken:
                return self._render(_refused(503, tr(BROKEN)))
            made = await handler(request)
            return self._render(made) if isinstance(made, Page) else made

        return run

    def _render(self, page: Page) -> HTMLResponse:
        """ページを HTML にする。どのページにも、登録済みのパスキーの本数・登録した日時・id の先頭を出す。

        知らないパスキーが足されていたら、どのページを開いても人が気づけるようにする。

        Args:
            page: 組み立てる前のページ。

        Returns:
            HTML の返事。
        """
        keys = self._passkeys.all()
        if self._passkeys.broken:
            listed = tr("<p>パスキーのファイルが読めない</p>")
        else:
            items = "".join(
                tr(t"<li><code>{_e(key.id[:12])}</code> 登録 {_e(key.created_at)}</li>")
                for key in keys
            )
            listed = tr(t"<p>登録済みのパスキー: {len(keys)} 本</p><ul>{items}</ul>")
        text = (
            f'<!doctype html><html lang="{language()}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{_e(page.title)} - relkb</title>"
            '<link rel="stylesheet" href="/admin.css"><script src="/admin.js" defer></script>'
            f"</head><body{_script_texts()}><main><h1>{_e(page.title)}</h1>{page.body}"
            f"<footer>{listed}</footer></main></body></html>"
        )
        return HTMLResponse(text, page.status)

    def _late(self) -> bool:
        """署名なしで最初の 1 本を登録できる期限を過ぎていれば真。

        Returns:
            起動から ENROLL_SECONDS 秒を過ぎたか。
        """
        return self._ticks() > self._enroll_until

    async def script(self, request: Request) -> Response:
        """画面の JS を返す。

        Args:
            request: 要求。

        Returns:
            JS。
        """
        return Response(self._script, media_type="text/javascript")

    async def style(self, request: Request) -> Response:
        """画面の CSS を返す。

        Args:
            request: 要求。

        Returns:
            CSS。
        """
        return Response(self._style, media_type="text/css")

    async def index(self, request: Request) -> Answer:
        """承認待ちの提案の一覧。パスキーが 1 本も無ければ、登録の画面への案内だけを出す。

        Args:
            request: 要求。

        Returns:
            HTML。
        """
        if not self._passkeys.all():
            body = tr(
                '<p>パスキーが登録されていない。<a href="/passkeys">パスキーの画面</a>で 1 本登録する。</p>'
            )
            return Page(tr("承認画面"), body)
        found = self._kb.proposals.pending()
        items = "".join(_summary(p, size) for p, size in found) or tr(
            "<li>承認待ちの提案は無い</li>"
        )
        body = tr(
            t'<ul class="cards">{items}</ul>',
            '<p><button data-url="/sweep">引かれていない原文の掃除の提案を作る</button></p>',
            '<p id="status" role="status"></p>',
            '<p><a href="/passkeys">パスキー</a></p>',
        )
        return Page(tr("承認待ちの提案"), body)

    async def sweep(self, request: Request) -> Answer:
        """引かれていない原文の掃除の提案を作る。

        Args:
            request: 要求。

        Returns:
            結果のページ。承認待ちの掃除の提案があれば、作らずにその提案へ案内する。候補が無ければ作らない。
        """
        waiting = self._kb.sweep.waiting()
        if waiting is not None:
            body = tr(
                t'<p class="reply">掃除の提案 <a href="/p/{waiting}">x{waiting}</a> が承認待ちなので、',
                "新しく作らなかった。先にそれを承認するか却下する</p>",
                '<p><a href="/">承認待ちの提案</a></p>',
            )
            return Page(tr("結果"), body)
        return _result(self._kb.sweep(Caller(ADMIN)))

    async def detail(self, request: Request) -> Answer:
        """提案の中身。期限切れか決めた提案は、状態だけを出す。

        Args:
            request: 要求（パスの number が提案の番号。?page=N で文書の続きのページ）。

        Returns:
            ページ。無い提案なら 404。
        """
        number = _number(request)
        view = None if number is None else self._kb.proposals.one(number)
        if view is None:
            return _no_proposal()
        body = _header(view) + (_contents(view, _page(request)) if view.pending else _state(view))
        return Page(tr(t"提案 x{number}"), body)

    async def keep(self, request: Request) -> Answer:
        """提案のうち、消すものを残すに選び直す。署名は要らない（消す範囲を狭めるだけ）。

        残すものを消すに戻す（消す範囲を広げる）要求は、ここでは断る。そちらは options に action=drop で
        challenge を取り、署名を decide に送る。

        Args:
            request: 要求（本体は {keep: "1", item: all か shown か c12・d5 の形}。shown は、?page=N の
                ページに出ている主張と文書）。

        Returns:
            選び直したあとの提案の中身のページ。断るときは、理由のページ（keep が "0" なら 403。未決で
            期限内の提案だけ・提案にあるものだけ）。
        """
        number = _number(request)
        if number is None:
            return _no_proposal()
        body = await _json(request)
        keep, item = body.get("keep"), body.get("item")
        if keep not in ("0", "1") or not isinstance(item, str) or ITEM.fullmatch(item) is None:
            return _refused(400, tr("keep（1 で残す）と item（all・shown・c12・d5 の形）を送る"))
        if keep == "0":
            return _refused(403, tr(UNSIGNED))
        reply = self._kb.keep(number, *self._items(number, item, _page(request)), keep=True)
        return await self.detail(request) if reply.ok else _result(reply)

    def _items(self, number: int, item: str, page: int) -> tuple[Sequence[int], Sequence[int]]:
        """選び直すものの名前を、主張の id と文書の番号の一覧にする。

        Args:
            number: 提案の番号。
            item: all（提案の全部）・shown（そのページに出ているもの）・c12・d5 の形。
            page: 文書の何ページ目か（shown のときだけ見る）。

        Returns:
            主張の id と文書の番号。無い提案の all と shown は、どちらも空。
        """
        if item == "shown":
            return self._shown(number, page)
        if item == "all":
            found = self._kb.store.proposals([number])
            return (found[0].claims, found[0].docs) if found else ((), ())
        return ([int(item[1:])], []) if item[0] == "c" else ([], [int(item[1:])])

    def _shown(self, number: int, page: int) -> tuple[Sequence[int], Sequence[int]]:
        """提案の中身のページに出ている主張と文書の番号を返す。

        Args:
            number: 提案の番号。
            page: 文書の何ページ目か。

        Returns:
            主張の id の全部（どのページにも出す）と、そのページの文書の番号。無い提案なら、どちらも空。
        """
        found = self._kb.store.proposals([number])
        if not found:
            return (), ()
        there = [n for n in found[0].docs if self._kb.docs.meta(n) is not None]
        _, _, first = _slice(len(there), page)
        return found[0].claims, there[first : first + SHOWN]

    async def options(self, request: Request) -> Answer:
        """承認・却下・消すに戻すための署名の challenge を出す（画面に出した指紋を一緒に書く）。

        消すに戻す（drop）ときは、戻すものの名前と番号の一覧の指紋も challenge に書く。署名は、その提案の
        その一覧にしか使えない。

        Args:
            request: 要求（本体は {action: approve か reject か drop, digest: 画面に出した指紋,
                item: drop で消すに戻すもの（all・shown・c12・d5 の形）}）。

        Returns:
            WebAuthn の認証の options と、署名を送る先の JSON。断るときはページ。
        """
        number = _number(request)
        if number is None:
            return _no_proposal()
        body = await _json(request)
        action, digest, item = body.get("action"), body.get("digest"), body.get("item")
        well_formed = isinstance(digest, str) and DIGEST.fullmatch(digest) is not None
        if action not in ("approve", "reject", "drop") or not well_formed:
            return _refused(
                400,
                tr(
                    "action（approve か reject か drop）と digest（画面の指紋。64 字の 16 進）を送る"
                ),
            )
        if action != "drop":
            return self._authentication(action, str(number), str(digest), f"/p/{number}/decide")
        if not isinstance(item, str) or ITEM.fullmatch(item) is None:
            return _refused(400, tr("drop には item（all・shown・c12・d5 の形）を送る"))
        page = _page(request)
        return self._authentication(
            action,
            str(number),
            str(digest),
            f"/p/{number}/decide?page={page}",
            item,
            _listed(self._items(number, item, page)),
        )

    async def decide(self, request: Request) -> Answer:
        """署名を確かめ、通れば提案を実行するか却下する。drop の署名なら、残すものを消すに戻す。

        Args:
            request: 要求（本体は {credential: navigator.credentials.get の結果の JSON}）。

        Returns:
            結果のページ。drop なら、選び直したあとの提案の中身のページ。
        """
        number = _number(request)
        if number is None:
            return _no_proposal()
        signed = self._signed(await _json(request), {"approve", "reject", "drop"}, str(number))
        if isinstance(signed, Page):
            return signed
        pending, key = signed
        by = key.id[:12]
        if pending.purpose == "drop":
            return await self._drop(request, number, pending)
        if pending.purpose == "approve":
            return _result(self._kb.execute(Caller(ADMIN), number, pending.digest, by))
        return _result(self._kb.reject(Caller(ADMIN), number, by))

    async def _drop(self, request: Request, number: int, pending: Pending) -> Answer:
        """署名の通った「消すに戻す」を行う。

        Args:
            request: 要求（?page=N のページを返す。shown が指すのも、このページに出ているもの）。
            number: 提案の番号。
            pending: challenge を出したときの中身（人が見た指紋と、消すに戻すもの）。

        Returns:
            選び直したあとの提案の中身のページ。署名を待つあいだに、実際に消すものか、戻すものの一覧が
            変わっていたら、何も変えずに断るページ。
        """
        view = self._kb.proposals.one(number)
        if view is None:
            return _no_proposal()
        items = self._items(number, pending.item, _page(request))
        if (view.digest, _listed(items)) != (pending.digest, pending.listed):
            return _refused(
                409,
                tr(
                    "画面を開いたあとで、消すものか中身が変わったので、「消す」に戻さなかった。",
                    "画面を開き直して確かめる",
                ),
            )
        reply = self._kb.keep(number, *items, keep=False)
        return await self.detail(request) if reply.ok else _result(reply)

    async def keys(self, request: Request) -> Answer:
        """登録済みのパスキーの一覧と、登録・追加・外すボタン。

        Args:
            request: 要求。

        Returns:
            HTML。
        """
        keys = self._passkeys.all()
        if not keys and self._late():
            body = tr(t"<p>パスキーはまだ 1 本も無い。{_e(tr(LATE))}</p>")
        elif not keys:
            body = tr(
                "<p>パスキーはまだ 1 本も無い。使う認証器（端末の生体認証・PIN・セキュリティキー・",
                "パスワード管理ソフトなど）で 1 本登録する（署名なしで登録できるのは、サーバーが起動して",
                "から 10 分の間だけ）。登録したら、下の一覧が自分の 1 本だけかを確かめる。</p>",
                '<p><button data-url="/passkeys/options" data-action="add">パスキーを登録する</button></p>',
            )
        else:
            items = "".join(_key_item(key, removable=len(keys) > 1) for key in keys)
            body = tr(
                t'<ul class="cards">{items}</ul>',
                '<p><button data-url="/passkeys/options" data-action="add">パスキーを足す</button>',
                "（登録済みのパスキーで署名してから足す）</p>",
            )
        body += tr('<p id="status" role="status"></p><p><a href="/">承認待ちの提案</a></p>')
        return Page(tr("パスキー"), body)

    async def key_options(self, request: Request) -> Answer:
        """パスキーを足すか外すための challenge を出す。1 本も無ければ、署名なしで登録の options を出す。

        Args:
            request: 要求（本体は {action: add か remove, key: 外すパスキーの id}）。

        Returns:
            WebAuthn の options と、次に送る先の JSON。断るときはページ（1 本も無いのに、起動から
            ENROLL_SECONDS 秒を過ぎているときを含む）。
        """
        body = await _json(request)
        action, target = body.get("action"), body.get("key")
        keys = self._passkeys.all()
        if action == "add" and not keys:
            return _refused(403, tr(LATE)) if self._late() else self._registration("first", keys)
        if action == "remove" and not any(key.id == target for key in keys):
            return _refused(404, tr("そのパスキーは登録されていない"))
        if action == "remove" and len(keys) == 1:
            return _refused(409, tr("最後の 1 本は外せない（先に別のパスキーを足す）"))
        if action not in ("add", "remove"):
            return _refused(400, tr("action（add か remove）を送る"))
        return self._authentication(action, str(target or ""), "", "/passkeys/decide")

    async def key_decide(self, request: Request) -> Answer:
        """署名を確かめ、通れば登録の options を出す（足す）か、パスキーを外す。

        Args:
            request: 要求（本体は {credential: navigator.credentials.get の結果の JSON}）。

        Returns:
            登録の options の JSON か、結果のページ。
        """
        signed = self._signed(await _json(request), {"add", "remove"}, None)
        if isinstance(signed, Page):
            return signed
        pending, _ = signed
        keys = self._passkeys.all()
        if pending.purpose == "add":
            return self._registration("added", keys)
        left = [key for key in keys if key.id != pending.target]
        if len(left) == len(keys) or not left:
            return _refused(409, tr("そのパスキーは外せない（無いか、最後の 1 本）"))
        self._passkeys.save(left)
        self._record("remove_passkey", pending.target)
        return _result(Reply(True, tr(t"パスキー {pending.target[:12]} を外した")))

    async def register(self, request: Request) -> Answer:
        """登録の応答を確かめ、通ればパスキーを足す。

        Args:
            request: 要求（本体は {credential: navigator.credentials.create の結果の JSON}）。

        Returns:
            結果のページ。
        """
        made = self._registered(await _json(request))
        if isinstance(made, Page):
            return made
        keys = self._passkeys.all()
        if any(key.id == made.id for key in keys):
            return _refused(409, tr("そのパスキーは登録済み"))
        self._passkeys.save([*keys, made])
        self._record("add_passkey", made.id)
        return _result(Reply(True, tr(t"パスキー {made.id[:12]} を登録した")))

    def _authentication(
        self,
        purpose: str,
        target: str,
        digest: str,
        then: str,
        item: str = "",
        listed: str = "",
    ) -> Answer:
        """署名の challenge を出し、WebAuthn の認証の options を返す。

        Args:
            purpose: 署名で許すこと。
            target: 対象。
            digest: 人が画面で見た指紋。
            then: 署名を送る先のパス。
            item: 消すに戻すものの名前（drop のときだけ）。
            listed: それが指す主張と文書の一覧の指紋（drop のときだけ）。

        Returns:
            options と送る先の JSON。パスキーが 1 本も無ければ断るページ。
        """
        keys = self._passkeys.all()
        if not keys:
            return _refused(403, tr("パスキーが登録されていない。パスキーの画面で 1 本登録する"))
        options = generate_authentication_options(
            rp_id=self._admin.rp_id,
            challenge=self._challenges.issue(purpose, target, digest, item, listed),
            allow_credentials=[_descriptor(key) for key in keys],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return JSONResponse({"get": options_to_json_dict(options), "then": then})

    def _registration(self, target: str, keys: Sequence[Passkey]) -> Response:
        """登録の challenge を出し、WebAuthn の登録の options を返す。認証器の種類は決めない。

        Args:
            target: 登録の入り方（first は 1 本も無いときの最初の 1 本、added は署名してから足す）。
            keys: 登録済みのパスキー（同じ認証器で重ねて作らせない）。

        Returns:
            options と送る先の JSON。
        """
        options = generate_registration_options(
            rp_id=self._admin.rp_id,
            rp_name="relkb",
            user_name="relkb",
            user_id=USER_ID,
            user_display_name=tr("relkb の承認"),
            challenge=self._challenges.issue("register", target),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[_descriptor(key) for key in keys],
        )
        return JSONResponse({"create": options_to_json_dict(options), "then": "/passkeys/register"})

    def _signed(
        self, body: dict[str, Any], purposes: set[str], target: str | None
    ) -> tuple[Pending, Passkey] | Page:
        """署名（navigator.credentials.get の結果）を確かめ、パスキーの使った回数と日時を書く。

        確かめが通った challenge は、もう受けない。照らすのは、出した challenge か・
        用途・対象（提案の番号）・RP ID・origin・user verification・登録済みのパスキーの公開鍵での署名・
        使った回数（戻っていないか）。

        Args:
            body: 要求の本体（credential を持つ）。
            purposes: この口で受ける用途。
            target: challenge を出した対象と一致しなければ断る値（URL の提案の番号）。None なら見ない。

        Returns:
            出したときの中身と、使ったパスキー。通らなければ断るページ。
        """
        try:
            credential = parse_authentication_credential_json(body.get("credential"))  # type: ignore[arg-type]
            challenge = parse_client_data_json(credential.response.client_data_json).challenge
        except WebAuthnException, ValueError, TypeError, AttributeError:
            return _refused(400, tr("署名の形が違う"))
        pending = self._challenges.read(challenge, purposes)
        if pending is None or (target is not None and pending.target != target):
            return _refused(
                403,
                tr(
                    "使えない署名（challenge が無いか、使った・期限が過ぎた・別の操作か別の提案のもの）"
                ),
            )
        return self._verified(credential, challenge, pending)

    def _verified(
        self, credential: AuthenticationCredential, challenge: bytes, pending: Pending
    ) -> tuple[Pending, Passkey] | Page:
        """署名を、登録済みのパスキーの公開鍵で確かめる。通れば challenge を使い終え、使った回数と日時を書く。

        Args:
            credential: 読んだ署名（AuthenticationCredential）。
            challenge: 署名に入っていた challenge（出したもの）。
            pending: challenge を出したときの中身。

        Returns:
            pending と、使ったパスキー。通らなければ断るページ（詳しい理由は標準エラーに 1 行で残す）。
        """
        keys = self._passkeys.all()
        key = next((k for k in keys if k.id == bytes_to_base64url(credential.raw_id)), None)
        if key is None:
            return _refused(403, tr("登録していないパスキーの署名"))
        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=self._admin.rp_id,
                expected_origin=self._admin.origin,
                credential_public_key=base64url_to_bytes(key.public_key),
                credential_current_sign_count=key.sign_count,
                require_user_verification=True,
            )
        except WebAuthnException as error:
            print(tr(t"承認画面: 署名を確かめられない（{logged(str(error))}）"), file=sys.stderr)
            return _refused(403, tr("署名を確かめられない。画面を開き直して、もう一度やり直す"))
        self._challenges.spend(challenge)
        used = replace(key, sign_count=verified.new_sign_count, last_used_at=self._stamp())
        self._passkeys.save([used if k.id == key.id else k for k in keys])
        return pending, used

    def _registered(self, body: dict[str, Any]) -> Passkey | Page:
        """登録の応答（navigator.credentials.create の結果）を確かめる。

        Args:
            body: 要求の本体（credential を持つ）。

        Returns:
            新しいパスキー。通らなければ断るページ（詳しい理由は標準エラーに 1 行で残す）。最初の 1 本の
            challenge で、そのあいだに別の 1 本が登録されていたら断る（2 本目からは、登録済みのパスキーの
            署名が要る）。起動から ENROLL_SECONDS 秒を過ぎていても断る。
        """
        try:
            credential = parse_registration_credential_json(body.get("credential"))  # type: ignore[arg-type]
            challenge = parse_client_data_json(credential.response.client_data_json).challenge
        except WebAuthnException, ValueError, TypeError, AttributeError:
            return _refused(400, tr("登録の応答の形が違う"))
        pending = self._challenges.read(challenge, {"register"})
        if pending is None:
            return _refused(403, tr("使えない登録（challenge が無いか、使った・期限が過ぎた）"))
        if pending.target == "first" and self._passkeys.all():
            return _refused(
                409, tr("パスキーは登録済み。足すときは、登録済みのパスキーで署名してから足す")
            )
        if pending.target == "first" and self._late():
            return _refused(403, tr(LATE))
        try:
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=self._admin.rp_id,
                expected_origin=self._admin.origin,
                require_user_verification=True,
            )
            _check_public_key(verified.credential_public_key)
        except (WebAuthnException, ValueError) as error:
            print(tr(t"承認画面: 登録を確かめられない（{logged(str(error))}）"), file=sys.stderr)
            return _refused(403, tr("登録を確かめられない。画面を開き直して、もう一度やり直す"))
        self._challenges.spend(challenge)
        return Passkey(
            id=bytes_to_base64url(verified.credential_id),
            public_key=bytes_to_base64url(verified.credential_public_key),
            sign_count=verified.sign_count,
            created_at=self._stamp(),
        )

    def _record(self, tool: str, key: str) -> None:
        """パスキーの登録と外したことを、呼び出しの記録に残す。

        Args:
            tool: 記録のツールの欄（add_passkey か remove_passkey）。
            key: パスキーの id（先頭 12 字を残す）。
        """
        self._kb.store.log_call(NewCall(ADMIN, tool, self._stamp(), key[:12], "ok"), [])

    def _stamp(self) -> str:
        """今の日時を、記録の形にする。

        Returns:
            日時（UTC）。
        """
        return to_stamp(self._clock())


async def _json(request: Request) -> dict[str, Any]:
    """要求の本体を JSON のオブジェクトとして読む。

    Args:
        request: 要求。

    Returns:
        オブジェクト。JSON でないかオブジェクトでなければ空（呼んだ側が欄の無いものとして断る）。
    """
    try:
        value = json.loads(await request.body())
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _descriptor(key: Passkey) -> PublicKeyCredentialDescriptor:
    """登録済みのパスキーを、options に並べる形にする。

    Args:
        key: パスキー。

    Returns:
        credential の記述。
    """
    return PublicKeyCredentialDescriptor(id=base64url_to_bytes(key.id))


def _number(request: Request) -> int | None:
    """パスの提案の番号を読む。

    Args:
        request: 要求（パスの number）。

    Returns:
        番号。保存先が持てない大きさなら None（そういう提案は無い）。
    """
    number = int(request.path_params["number"])
    return number if number <= MAX_NUMBER else None


def _listed(items: tuple[Sequence[int], Sequence[int]]) -> str:
    """消すに戻す主張と文書の一覧の指紋を作る（数千本になる一覧を、challenge に入れずに済ませる）。

    Args:
        items: 主張の id と文書の番号。

    Returns:
        SHA-256 の 16 進。
    """
    return hashlib.sha256(json.dumps([list(numbers) for numbers in items]).encode()).hexdigest()


def _page(request: Request) -> int:
    """文書の何ページ目を出すかを、?page=N から読む。

    Args:
        request: 要求。

    Returns:
        ページ（1 から）。数字でないか 10 桁からは 1。
    """
    asked = request.query_params.get("page", "")
    return int(asked) if asked.isascii() and asked.isdigit() and len(asked) < 10 else 1


def _slice(total: int, page: int) -> tuple[int, int, int]:
    """文書のページ送りの位置を決める。

    Args:
        total: 文書の本数。
        page: 頼まれたページ（範囲の外なら端に寄せる）。

    Returns:
        出すページ・ページの数・そのページの先頭の文書の位置（0 から）。
    """
    pages = max(1, -(-total // SHOWN))
    page = min(max(page, 1), pages)
    return page, pages, (page - 1) * SHOWN


def _no_proposal() -> Page:
    """無い提案のページを作る。

    Returns:
        404 のページ。
    """
    return Page(tr("提案"), tr('<p>その提案は無い</p><p><a href="/">承認待ちの提案</a></p>'), 404)


def _result(reply: Reply) -> Page:
    """ユースケースの返事を、結果のページにする。

    Args:
        reply: 返事。

    Returns:
        ページ（断られたら 409。理由は、画面を見る人向けの文に言い換える）。
    """
    text = reply.text if reply.ok else _plain(reply.text)
    body = tr(t'<p class="reply">{_e(text)}</p><p><a href="/">承認待ちの提案</a></p>')
    return Page(tr("結果"), body, 200 if reply.ok else 409)


def _plain(text: str) -> str:
    """断る返事（エージェント向けの直し方の文）を、画面を見る人向けの短い文に言い換える。

    Args:
        text: 1 行目が `rejected: <理由の名前>` の返事。

    Returns:
        言い換えた文と理由の名前。知らない理由なら、名前だけを添えた文。
    """
    names = text.partition("\n")[0].removeprefix("rejected:").strip()
    known = next(
        (tr(WHY[name]) for name in names.split(",") if name in WHY), tr("実行できなかった")
    )
    return tr(t"{known}。何も消していない（理由: {names}）")


def _refused(status: int, text: str) -> Page:
    """断ったことを、結果のページにする。

    Args:
        status: HTTP の状態の番号。
        text: 断る文。

    Returns:
        ページ。
    """
    return Page(
        tr("断った"),
        tr(t'<p class="reply">{_e(text)}</p><p><a href="/">承認待ちの提案</a></p>'),
        status,
    )


def _e(value: object) -> str:
    """表示する値を HTML でエスケープする。

    Args:
        value: 値。None は空にする。

    Returns:
        エスケープした文字列。
    """
    return html.escape("" if value is None else str(value))


def _summary(p: Proposal, size: int) -> str:
    """一覧の 1 件。

    Args:
        p: 提案。
        size: 対象の文書の大きさの合計（バイト）。

    Returns:
        HTML の li。
    """
    return tr(
        t'<li><a href="/p/{p.id}">x{p.id}</a> {_e(tr(KINDS.get(p.kind, p.kind)))}',
        t"<br>作った {_e(p.created_at)}・期限 {_e(p.expires_at)}・出した相手 {_e(p.by)}",
        t"<br>理由: {_e(p.reason)}",
        t"<br>主張 {len(p.claims)} 件・文書 {len(p.docs)} 本・{size:,} バイト</li>",
    )


def _header(view: ProposalView) -> str:
    """提案の中身のページの、頭の欄。

    Args:
        view: 提案の中身。

    Returns:
        HTML。
    """
    p = view.proposal
    rows = [
        (tr("種類"), tr(KINDS.get(p.kind, p.kind))),
        (tr("作った"), p.created_at),
        (tr("期限"), p.expires_at),
        (tr("出した相手"), p.by),
        (tr("理由"), p.reason),
    ]
    return "<dl>" + "".join(f"<dt>{_e(k)}</dt><dd>{_e(v)}</dd>" for k, v in rows) + "</dl>"


def _state(view: ProposalView) -> str:
    """決めたか期限の過ぎた提案の、状態だけの欄。

    Args:
        view: 提案の中身。

    Returns:
        HTML。
    """
    p = view.proposal
    if p.state == "executed":
        text = tr(t"{p.decided_at} に実行した（{p.decided_by}）")
    elif p.state == "rejected":
        text = tr(t"{p.decided_at} に却下した（{p.decided_by}）")
    else:
        text = tr(t"期限（{p.expires_at}）を過ぎたので実行できない")
    return tr(t'<p class="reply">{_e(text)}</p><p><a href="/">承認待ちの提案</a></p>')


def _contents(view: ProposalView, page: int) -> str:
    """承認待ちの提案の、対象・合計・指紋・ボタンの欄。

    Args:
        view: 提案の中身。
        page: 文書の何ページ目を出すか（1 から。範囲の外なら端に寄せる）。

    Returns:
        HTML。主張と文書は 1 件ずつ、消すか残すかのチェックボックスを付ける。提案したあとで中身が変わって
        いれば、承認のボタンを出さずにそう書き、選び直しもさせない。
    """
    p, chosen = view.proposal, view.chosen
    page, pages, first = _slice(len(view.docs), page)
    keep = f'data-url="/p/{p.id}/keep?page={page}"'
    drop = f'data-url="/p/{p.id}/options?page={page}" data-digest="{_e(view.digest)}"'
    dropped = {f"c{i}" for i in chosen.claims} | {f"d{n}" for n in chosen.docs}
    carried = {f"d{n}" for n in p.carried_docs}

    def card(name: str, text: str) -> str:
        fields = "" if view.changed else keep if name in dropped else drop
        return _card(name, text, dropped, chosen.held, carried, fields)

    claims = "".join(
        card(f"c{c.id}", tr(t"c{c.id} {_e(c.text)}<br>閉じた理由: {_e(c.close_reason)}"))
        for c in view.claims
    )
    notes = "".join(f"<p>{_e(line)}</p>" for line in view.replaced)
    docs = "".join(
        card(
            f"d{m.id}",
            tr(
                t"d{m.id}（{_e(tr(DOC_KINDS[m.kind]))}）{_e(m.title)}<br>{_e(m.origin)}・{size:,} バイト"
            ),
        )
        for m, size in view.docs[first : first + SHOWN]
    )
    kept = chosen.kept(p)
    left = tr(t"<br>残すもの: 主張 {len(kept[0])} 件・文書 {len(kept[1])} 本") if any(kept) else ""
    total = tr(
        t"消すものの合計: 主張 {len(chosen.claims)} 件・文書 {len(chosen.docs)} 本・",
        t"{view.size:,} バイト{left}",
    )
    # 人が残すにしたものが無ければ、消すに戻すボタンは出さない（戻すものが無い）
    tools = _tools(keep, drop if p.kept_claims or p.kept_docs else "", p.id, pages)
    return tr(
        t'<p class="total">{total}</p>',
        t"{_stuck(view) + ('' if view.changed else _left(view) + tools)}",
        t'<h2>主張 {len(view.claims)} 件</h2><ul class="cards">{claims}</ul>{notes}',
        t'<h2>文書 {len(view.docs)} 本</h2><ul class="cards">{docs}</ul>',
        t"{_pager(p.id, page, pages, first, len(view.docs))}",
        t"<p>{total}",
        t"<br>指紋: <code>{_e(view.digest[:16])}</code></p>",
        t"{_actions(view)}",
        '<p id="status" role="status"></p>',
    )


def _left(view: ProposalView) -> str:
    """掃除で、前の提案で「残す」にした原文と、提案のあとで使われたので残す原文を知らせる欄。

    前の提案で「残す」にしたものは、人が「消す」に戻したあとも出す（「全部「消す」にする」で一緒に戻しても、
    どれを残していたかが分かる）。

    Args:
        view: 提案の中身。

    Returns:
        HTML。どちらも無いか、束なら空（束で自動で残すものの理由は、1 件ずつの欄にだけ書く）。
    """
    p = view.proposal
    if p.kind != "sweep":
        return ""
    carried = set(p.carried_docs)
    text = ""
    if kept := carried & set(p.kept_docs):
        text += tr(
            t"<p>前の提案で「残す」にした原文 {len(kept)} 本は、初めから「残す」にしてある: ",
            t"{_links(view, kept)}</p>",
        )
    if back := carried - set(p.kept_docs):
        text += tr(
            t"<p>前の提案で「残す」にした原文 {len(back)} 本は、「消す」に戻してある: ",
            t"{_links(view, back)}</p>",
        )
    if used := {n for n in p.docs if f"d{n}" in view.chosen.held}:
        text += tr(
            t"<p>提案のあとで使われた（読まれた・取り直された・引かれた）原文 {len(used)} 本は、今回は消さずに残す: ",
            t"{_links(view, used)}</p>",
        )
    return text


def _links(view: ProposalView, numbers: Set[int]) -> str:
    """文書の番号を、その文書の欄へのリンクにして並べる（数千本の中から、ページを送って探さなくて済む）。

    Args:
        view: 提案の中身。
        numbers: 文書の番号。

    Returns:
        HTML。初めの LINKED 本と、残りの本数。
    """
    found = [(m.id, i // SHOWN + 1) for i, (m, _) in enumerate(view.docs) if m.id in numbers]
    links = [
        f'<a href="/p/{view.proposal.id}?page={page}#pick-d{n}">d{n}</a>'
        for n, page in found[:LINKED]
    ]
    rest = len(found) - LINKED
    return tr("、").join([*links, tr(t"ほか {rest} 本")] if rest > 0 else links)


def _count(claims: int, docs: int) -> str:
    """主張と文書の件数を、ボタンの文言に入れる形にする。

    Args:
        claims: 主張の件数。
        docs: 文書の本数。

    Returns:
        `主張 3 件・文書 1,999 本`。0 のほうは書かない。
    """
    parts = [tr(t"主張 {claims:,} 件")] if claims else []
    return tr("・").join(parts + ([tr(t"文書 {docs:,} 本")] if docs else []))


def _tools(keep: str, drop: str, number: int, pages: int) -> str:
    """まとめて選び直すボタンの欄。「残す」にするボタンと「消す」に戻すボタンは、両端に離して見た目も分ける。

    Args:
        keep: 「残す」にするボタンの欄（署名なしで送る先）。
        drop: 「消す」に戻すボタンの欄（署名の challenge を取る先と、画面の指紋）。空なら出さない。
        number: 提案の番号（署名を待つあいだの文に入れる）。
        pages: 文書のページの数。2 ページ以上なら、今のページだけを選び直すボタンも出す。

    Returns:
        HTML。
    """
    scopes = [("all", tr("全部"))] + ([("shown", tr("このページを全部"))] if pages > 1 else [])
    keeps = "".join(
        tr(t'<button {keep} data-keep="1" data-item="{item}">{label}「残す」にする</button>')
        for item, label in scopes
    )
    drops = "".join(
        tr(
            t'<button class="widen" {drop} data-action="drop" data-item="{item}" ',
            t'data-wait="x{number} の{label}を「消す」に戻す署名を待っている">',
            t"{label}「消す」にする（署名が要る）</button>",
        )
        for item, label in scopes
        if drop
    )
    return tr(
        "<p>消すものにチェックを付ける。チェックを外したものは残す（選んだ状態は、ページを送っても",
        "開き直しても残り、「残す」にした原文は、次の掃除にも引き継ぐ）。「残す」から「消す」に戻すときは、",
        "パスキーの署名が要る。</p>",
        t'<p class="tools"><span>{keeps}</span><span>{drops}</span></p>',
    )


def _card(
    name: str,
    text: str,
    dropped: Set[str],
    held: Mapping[str, str],
    carried: Set[str],
    fields: str,
) -> str:
    """主張か文書 1 件の欄。消すならチェックの入ったチェックボックス、残すなら外したものを付ける。

    Args:
        name: `c12` か `d5`。
        text: 中身の HTML（エスケープ済み）。
        dropped: 消すものの名前。
        held: 人は消すにしたが、自動で残すもの（名前 → 理由の文）。選び直せない。
        carried: 前の提案で人が残すにしていたので、初めから残すにしたもの（今は消すに戻したものも含む）。
        fields: 選び直しを送る先の欄（消すものは署名なしで残すにする先、残すものは消すに戻す署名の
            challenge を取る先と画面の指紋）。空なら選び直させない。

    Returns:
        HTML の li。残すものには、そう書く（自動で残すものには理由も）。消すものには、前の提案で残すにして
        いたときだけ、そう書く。
    """
    on, why = name in dropped, held.get(name)
    if on:
        state = tr("前の提案では「残す」にしていた") if name in carried else ""
    elif why:
        state = tr(t"これも残す: {why}")
    else:
        state = tr("残す（前の提案から引き継いだ）") if name in carried else tr("残す")
    note = f'<p class="state">{_e(state)}</p>' if state else ""
    box = tr(
        t'<label class="pick"><input type="checkbox" id="pick-{name}" value="{name}" ',
        t'aria-label="{name} を消す"{f" {fields}" if fields else ""}',
        t"{' checked' if on else ''}{' disabled' if why or not fields else ''}>消す</label>",
    )
    return f"<li{'' if on else ' class="kept"'}>{box}<div>{text}{note}</div></li>"


def _pager(number: int, page: int, pages: int, first: int, total: int) -> str:
    """文書のページ送りの欄。

    Args:
        number: 提案の番号。
        page: 今のページ。
        pages: ページの数。
        first: 今のページの先頭の文書の位置（0 から）。
        total: 文書の本数。

    Returns:
        HTML。1 ページに収まるなら空。
    """
    if pages == 1:
        return ""
    links = "".join(
        f' <a href="/p/{number}?page={n}">{label}</a>'
        for n, label in ((page - 1, tr("前のページ")), (page + 1, tr("次のページ")))
        if 1 <= n <= pages
    )
    last = min(first + SHOWN, total)
    return tr(t"<p>{first + 1}〜{last} 本目（ページ {page} / {pages}）{links}</p>")


def _stuck(view: ProposalView) -> str:
    """承認できない理由と、次にすることの欄。ボタンの上のほか、文書の並びより前にも出す。

    Args:
        view: 提案の中身。

    Returns:
        HTML。承認できるなら空。
    """
    p, chosen = view.proposal, view.chosen
    if view.changed:
        why = tr("中身が変わったので実行できない。却下して出し直す")
        if p.kind == "sweep" and p.kept_docs:
            why += tr("（「残す」にした原文は、次の掃除でも「残す」から始まる）")
    elif chosen.claims or chosen.docs:
        return ""
    elif p.kind == "sweep" and chosen.held:
        why = tr(
            "消すものが無い（どれも、「残す」にしたか、提案のあとで使われた）。却下して、必要なら掃除の提案を作り直す"
        )
    else:
        why = tr("消すものが選ばれていない。承認するには、1 つ以上を「消す」にする")
    return f'<p class="reply">{why}</p>'


def _actions(view: ProposalView) -> str:
    """承認と却下のボタンの欄。

    Args:
        view: 提案の中身。

    Returns:
        HTML。承認は消す操作だと分かる見た目にし、却下と離す。中身が変わっているか、消すものが 1 つも
        選ばれていなければ、却下だけを出す。
    """
    number = view.proposal.id
    fields = f'data-url="/p/{number}/options" data-digest="{_e(view.digest)}"'
    reject = tr(
        t'<button {fields} data-action="reject" data-wait="x{number} を却下する署名を待っている">',
        "却下する（何も消さない）</button>",
    )
    if stuck := _stuck(view):
        return f'{stuck}<p class="actions">{reject}</p>'
    chosen = view.chosen
    kept = chosen.kept(view.proposal)
    left = tr(t"（残す {_count(len(kept[0]), len(kept[1]))}）") if any(kept) else ""
    label = tr(t"承認して、{_count(len(chosen.claims), len(chosen.docs))}を消す{left}")
    approve = tr(
        t'<button class="danger" {fields} data-action="approve" ',
        t'data-wait="x{number} を承認して消す署名を待っている">{label}</button>',
    )
    return f'<p class="actions">{approve}{reject}</p>'


def _key_item(key: Passkey, *, removable: bool) -> str:
    """パスキーの一覧の 1 件。

    Args:
        key: パスキー。
        removable: 外すボタンを出すか（最後の 1 本は外せない）。

    Returns:
        HTML の li。
    """
    used = key.last_used_at or tr("まだ使っていない")
    remove = (
        tr(
            t' <button data-url="/passkeys/options" data-action="remove" data-key="{_e(key.id)}">外す</button>'
        )
        if removable
        else ""
    )
    return tr(
        t"<li><code>{_e(key.id[:12])}</code><br>登録 {_e(key.created_at)}・最後に使った {_e(used)}",
        t"{remove}</li>",
    )
