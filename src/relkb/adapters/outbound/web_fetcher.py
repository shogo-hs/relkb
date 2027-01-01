"""Web のページを標準ライブラリだけで取りに行き、本文のテキストにする（ADR 0026）。

宛先は、名前を 1 回だけ解決して全部が公開のアドレスであることを確かめ、確かめたアドレスにつなぐ。
リダイレクトは 1 つずつ同じ検査をしてからたどる。時間は 1 回の取得の合計で、大きさは読んだ量で数える。
"""

import codecs
import http.client
import io
import ipaddress
import re
import socket
import ssl
import tarfile
import threading
import time
import unicodedata
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser
from typing import ClassVar
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree

from relkb.domain.services.documents import (
    MIN_CHARS,
    MIN_WARNED_CHARS,
    reader_missed,
    reader_warnings,
)
from relkb.i18n import tr
from relkb.ports.outbound.page_fetcher import FetchError, FetchFailure, Page

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 30.0
MAX_REDIRECTS = 5
# スキームごとの既定のポート。つないでよいポートもこの 2 つだけ
_PORTS = {"http": 80, "https": 443}
_REDIRECTS = {301, 302, 303, 307, 308}
# is_global が真でも、内向きに届きうる IPv6 の範囲（NAT64・IPv4 互換・SIIT・SRv6 の SID・廃止されたサイトローカル）
_NOT_PUBLIC_V6 = tuple(
    ipaddress.ip_network(n)
    for n in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96", "5f00::/16", "fec0::/10")
)
# エラーの応答から、相手の文として返す分
_ERROR_BYTES = 4096
_REMOTE_CHARS = 500
_CHUNK = 64 * 1024
MAX_TITLE = 120
# 置換文字と制御文字がこれより多ければ、テキストと名乗ったバイナリとみて断る（10 字＋1%）
_BINARY_SLACK = 10
# 題から除く字の種類（制御文字・書式文字・行と段落の区切り）。空白に当たる字は空白にする
_HIDDEN = frozenset({"Cc", "Cf", "Zl", "Zp"})
_LINE_BREAKS = str.maketrans(dict.fromkeys("\r\v\f\x85\u2028\u2029", "\n"))
_CONTROLS = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f]")
_USER_AGENT = "relkb"
_UNSAFE = re.compile(r"[\x00-\x20\x7f]")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_.:-]+)""", re.IGNORECASE)
# 名乗っても使わない文字コード。punycode は長さの 2 乗で遅くなって締め切りを越え、ほかはただの ASCII を別の字
# （UTF-8 で書けない字を含む）に変える。どれもページの文字コードではない
_NOT_CHARSETS = frozenset(
    {"punycode", "idna", "undefined", "utf-7", "unicode-escape", "raw-unicode-escape"}
)
# どの文字コードでも名乗るとおりに読めないときに試す、名乗る名前より広い文字コード（ブラウザーと同じ）。名乗る
# とおりの字の表には無い字（丸数字・拡張の漢字）を含むページが多い
_WIDER = {
    "shift_jis": "cp932",
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "euc_kr": "cp949",
    "big5": "big5hkscs",
}
_NOT_ASCII = re.compile(r"[^\x00-\x7f]")
# 英語などのページ（cp1252）を cp932 と読み違えたときに出る字。引用符やアクセントの付いた字は、前後に ASCII 以外の
# 字が無いまま、読めない字か半角カナになるか、英字に接した 1 字の漢字になる（It’s が It痴 になる）
_MISREAD = re.compile(
    r"(?<![^\x00-\x7f])(?:[\ufffd\uff61-\uff9f]|(?<=[A-Za-z])[^\x00-\x7f]|[^\x00-\x7f](?=[A-Za-z]))"
    r"(?![^\x00-\x7f])"
)
_BOMS = ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"))
_TEXT_TYPES = {"application/json", "application/ld+json", "application/xml", "application/csv"}
# 1 行目が arXiv の URL の形なら、版つきの ID で HTML 版か LaTeX のソースを取る
_ARXIV = re.compile(
    r"^https?://(?:www\.|export\.)?arxiv\.org/(abs|pdf|html|e-print|src)/([^?#]+?)(?:\.pdf)?/?(?:[?#].*)?$"
)
# arXiv の ID の形（新: 2401.00001・旧: hep-th/9901001。どちらも版つきでよい）
_ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z]+(?:-[a-z]+)*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?")
_ATOM = "{http://www.w3.org/2005/Atom}"
# HTML の取り出しの途中で挟む印（Unicode がプログラムの中だけで使う字に決めた範囲）。順に、HTML のソースの改行・
# ブロックの境目・表のマスの始まり・pre の中の li の始まり。_gap が、続く空白とまとめて改行・タブ・空白に替える
_WRAP, _EDGE, _CELL, _ITEM = "\ufdd0", "\ufdd1", "\ufdd2", "\ufdd6"
_GAP = re.compile(rf"[ \t\n\u3000{_WRAP}{_EDGE}{_CELL}{_ITEM}]+")
_SOURCE_BREAK = re.compile(r"[\n\r\f]")
# pre の中の空白は、画面にそのまま出る（コードの字下げや、字でそろえた列）。_gap がまとめないように印に替えておき、
# 最後に戻す
_KEEP = {0x20: "\ufdd3", 0x09: "\ufdd4", 0x3000: "\ufdd5"}
_RESTORE = {ord(mark): space for space, mark in _KEEP.items()}
_MARKED = "".join(_KEEP.values())
# 続きの途中から探し直さない（空白だけが何 MB も続くページで、長さの 2 乗の時間がかかる）
_KEPT_AT_END = re.compile(rf"(?<![{_MARKED}])[{_MARKED}]++(?=\n|\Z)")
# 捨てる要素の入れ子を覚える深さ。限らないと、開いたままの要素を並べたページで、終わりのタグのたびに全部を探す
_MAX_SKIPPING = 100

type Resolve = Callable[[str, float], Sequence[str]]
type Connect = Callable[[str, int, float], socket.socket]
type Clock = Callable[[], float]


def resolve_host(host: str, timeout: float) -> list[str]:
    """名前を解決してアドレスを返す。

    getaddrinfo には時間の上限が無いので、別のスレッドで引き、残り時間だけ待つ。
    待ちきれなかった解決は裏で終わるまで走るが、結果は使わない。

    Args:
        host: ホスト名か IP アドレスの文字列。
        timeout: 待つ秒数。

    Returns:
        解決したアドレス（重複を除き、返った順）。

    Raises:
        TimeoutError: 時間内に引けなかったとき。
        OSError: 名前が引けなかったとき。
    """
    found: list[list[str] | OSError] = []

    def run() -> None:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            found.append(list(dict.fromkeys(str(info[4][0]) for info in infos)))
        except OSError as error:
            found.append(error)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if not found:
        raise TimeoutError
    if isinstance(found[0], OSError):
        raise found[0]
    return found[0]


def open_socket(address: str, port: int, timeout: float) -> socket.socket:
    """確かめたアドレスにつなぐ。

    Args:
        address: つなぐ IP アドレス。
        port: ポート。
        timeout: つなぐまで待つ秒数。

    Returns:
        つないだソケット。
    """
    return socket.create_connection((address, port), timeout=timeout)


def is_public(address: str) -> bool:
    """公開のアドレスかを返す。

    IPv4 を写した IPv6（`::ffff:a.b.c.d`）は IPv4 として判定する。NAT64・IPv4 互換・SIIT の
    範囲（経路がある網では内向きの IPv4 に届く）と、廃止されたサイトローカル、マルチキャストは公開としない。

    Args:
        address: IP アドレスの文字列。

    Returns:
        公開のアドレスなら真。
    """
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and any(ip in net for net in _NOT_PUBLIC_V6):
        return False
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True)
class _Target:
    """つなぐ先。URL を分けたもの。"""

    scheme: str
    host: str
    port: int
    path: str

    @property
    def host_header(self) -> str:
        """Host ヘッダーの値（IPv6 は角括弧で囲み、既定でないポートは添える）。"""
        name = f"[{self.host}]" if ":" in self.host else self.host.encode("idna").decode("ascii")
        return name if self.port == _PORTS[self.scheme] else f"{name}:{self.port}"


@dataclass(frozen=True)
class _Reply:
    """1 回の応答。本文は圧縮を展開したもの。"""

    status: int
    reason: str
    headers: Message
    body: bytes


def _bad(message: str) -> FetchError:
    return FetchError(FetchFailure.BAD_URL, message)


def _target(url: str, *, guard: bool = True) -> _Target:
    """URL を分け、形・スキーム・ポート・user@ を確かめる。

    Args:
        url: 取る URL。
        guard: 真ならポートを 80 と 443 に限る（変換サービスの URL は利用者の設定なので限らない）。

    Returns:
        つなぐ先。

    Raises:
        FetchError: 形の誤り（BAD_URL）・ポートが 80・443 でない（OTHER_PORT）。
    """
    if _UNSAFE.search(url):
        raise _bad(tr("URL に空白や制御文字を入れない"))
    # 直し方が分かるよう、形の誤りは原因ごとの固定の文で断る（受け取った字は入れない）
    try:
        parts = urlsplit(url)
    except ValueError:
        raise _bad(tr("ホスト名の形が正しくない（IPv6 のアドレスは [ ] で囲む）")) from None
    try:
        port = parts.port
    except ValueError:
        raise _bad(tr("ポートは 1〜65535 の半角の数字で書く")) from None
    try:
        # idna にすると全角の空白などが空白になるので、そのあとの名前も確かめる
        ascii_host = (parts.hostname or "").encode("idna").decode("ascii")
    except UnicodeError:
        raise _bad(
            tr("ホスト名の形が正しくない（空のラベルや 63 字を超えるラベルを入れない）")
        ) from None
    if _UNSAFE.search(ascii_host):
        raise _bad(tr("URL に空白や制御文字を入れない"))
    if parts.scheme not in _PORTS or not parts.hostname:
        raise _bad(tr("http か https の URL を渡す"))
    if "@" in parts.netloc:
        raise _bad(tr("user@ を外した URL を書く（原文の取得元に資格情報を残さない）"))
    port = _PORTS[parts.scheme] if port is None else port
    if guard and port not in _PORTS.values():
        # URL としては正しいので、形の誤りではなく取りに行かない宛先として断る（given を受ける）
        raise FetchError(
            FetchFailure.OTHER_PORT, tr("ポートが 80・443 でない宛先には取りに行かない")
        )
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return _Target(parts.scheme, parts.hostname, port, quote(path, safe="!#$%&'()*+,/:;=?@[]~"))


def _shutdown(sock: socket.socket) -> None:
    """締め切りで、読み書きの途中のソケットを止める（TLS のソケットも OS の層で止める）。"""
    with suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


@contextmanager
def _backstop(sock: socket.socket, seconds: float) -> Iterator[None]:
    """締め切りが来たらソケットを止める。

    1 回の読み書きの時間はソケットの timeout で限れるが、少しずつ送られると、ヘッダーや TLS の
    やり取りの中で合計が延びる。その分を、時刻で止めて打ち切る。
    """
    timer = threading.Timer(seconds, _shutdown, [sock])
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _gunzip(data: bytes, limit: int, *, whole: bool = True) -> bytes:
    """本文の gzip を、上限＋1 バイトまで展開する（展開で膨らむものを止める）。

    Args:
        data: gzip の本文。
        limit: 展開してよい大きさ。超えたかは、返りの長さが limit を超えるかで分かる。
        whole: 真なら、上限に届かないまま途中で切れているものを断る（先頭だけを読むときは偽）。

    Returns:
        展開した本文（最大で limit＋1 バイト）。

    Raises:
        FetchError: 壊れている・途中で切れている（UNSUPPORTED）。
    """
    unpacker = zlib.decompressobj(wbits=31)
    try:
        unpacked = unpacker.decompress(data, limit + 1)
        if unpacker.eof or len(unpacked) > limit or not whole:
            return unpacked
    except zlib.error:
        pass
    raise FetchError(FetchFailure.UNSUPPORTED, tr("gzip を展開できない"))


def _too_large() -> FetchError:
    return FetchError(
        FetchFailure.TOO_LARGE, tr(t"ページが {MAX_BYTES // 1024 // 1024} MiB を超える")
    )


def _decoded_body(headers: Message, body: bytes, limit: int, *, whole: bool) -> bytes:
    """Content-Encoding に従って、本文を上限＋1 バイトまで展開する。

    Raises:
        FetchError: 扱えない圧縮・whole なのに途中で切れた圧縮（UNSUPPORTED）。
    """
    encoding = (headers.get("Content-Encoding") or "identity").strip().lower()
    if encoding in {"gzip", "x-gzip"}:
        return _gunzip(body, limit, whole=whole)
    if encoding != "identity":
        raise FetchError(FetchFailure.UNSUPPORTED, tr("扱えない圧縮で返ってきた"))
    return body


def _charsets(body: bytes, declared: str | None, html: bool) -> list[str]:
    """試す文字コード（Python が知っているもの）を、ヘッダー → BOM → HTML の meta → utf-8 の順に並べる。"""
    names = [declared] if declared else []
    names += [name for mark, name in _BOMS if body.startswith(mark)]
    if html and (found := _META_CHARSET.search(body[:4096])):
        name = found.group(1).decode("ascii")
        # 1 バイトずつ読めた meta が utf-16 を名乗っても、utf-16 のページではない（HTML の規格も utf-8 とみなす）
        names += [] if name.lower().startswith(("utf-16", "utf-32")) else [name]
    found_names = []
    for name in [*names, "utf-8"]:
        with suppress(LookupError, ValueError):
            codec = codecs.lookup(name).name
            if codec not in _NOT_CHARSETS:
                # latin-1 と名乗るページは、ブラウザーと同じく cp1252 で読む（曲がった引用符がある）
                found_names.append("cp1252" if codec == "iso8859-1" else codec)
    return list(dict.fromkeys(found_names))


def _extended(error: UnicodeError) -> tuple[str, int]:
    """EUC-JP の表に無い 2 バイト（①・㈱・髙・﨑）を、Windows の拡張の字として読む（ブラウザーと同じ）。

    Python の euc_jp はこの字を読めず、euc_jis_2004 は同じ場所に別の漢字を置いている。
    """
    if not isinstance(error, UnicodeDecodeError):
        raise error
    row, cell = (*(b - 0xA1 for b in error.object[error.start : error.start + 2]), -1)[:2]
    if 0 <= row < 94 and 0 <= cell < 94:
        lead = row // 2 + (0x81 if row < 62 else 0xC1)
        trail = cell + (0x9F if row % 2 else 0x40 + (cell >= 63))
        with suppress(ValueError):
            return bytes([lead, trail]).decode("cp932"), error.start + 2
    return "\ufffd", error.end


codecs.register_error("relkb-extended", _extended)


def _misread(text: str) -> bool:
    """英語などのページ（cp1252）を、2 バイトの文字コードで読み違えた文かを返す。"""
    return len(_MISREAD.findall(text)) * 2 > len(_NOT_ASCII.findall(text))


def _decode(body: bytes, declared: str | None, *, html: bool) -> str:
    """本文を文字列にする。どの文字コードでも欠けなく読めなければ、読めない字がいちばん少ないもので読む。

    少し壊れただけのページは、壊れた字だけを置換文字にする。ASCII でない字の半分より多くが読めなければ、名乗る文字コードが
    違うとみて、cp932 か cp1252 で読む。
    """
    names = []
    for name in _charsets(body, declared, html):
        with suppress(LookupError):
            try:
                return body.decode(name).removeprefix("\ufeff")
            except ValueError:
                names.append(name)
    readings = []
    for name in dict.fromkeys([*names, *filter(None, map(_WIDER.get, names))]):
        # 1 字が 1 バイトの文字コードは、どのページもほとんど読めてしまい、合っているかが分からない
        if not name.startswith(("cp125", "iso8859", "koi8")):
            errors = "relkb-extended" if name == "euc_jp" else "replace"
            text = body.decode(name, errors=errors).removeprefix("\ufeff")
            if name.startswith("utf") or not _misread(text):
                readings.append(text)
    best = min(readings, key=lambda text: text.count("\ufffd"))
    if best.count("\ufffd") * 2 <= len(_NOT_ASCII.findall(best)):
        return best
    # Shift_JIS と名乗りながら Windows の拡張（丸数字など）を含むページも、ここで読める
    text = body.decode("cp932", errors="replace")
    return body.decode("cp1252", errors="replace") if _misread(text) else text


def _lines(text: str) -> str:
    """行の区切りに見える字（CRLF・CR・U+2028 など）を LF にそろえ、ほかの制御文字を除く。"""
    return _CONTROLS.sub("", text.replace("\r\n", "\n").translate(_LINE_BREAKS))


def _readable(text: str) -> str:
    """置換文字と制御文字が多ければ、テキストと名乗ったバイナリとみて断る。

    Raises:
        FetchError: 読めない字が 10 字＋全体の 1% を超える（UNSUPPORTED）。
    """
    bad = text.count("\ufffd") + len(_CONTROLS.findall(text))
    if bad > _BINARY_SLACK + len(text) // 100:
        raise FetchError(
            FetchFailure.UNSUPPORTED, tr("読めない字が多い（テキストと名乗ったバイナリ）")
        )
    return text


def _clean_title(title: str) -> str:
    """題から制御文字・書式文字・行と段落の区切りを除き、空白をそろえて MAX_TITLE 字で切る。"""
    kept = "".join(
        " " if c.isspace() else "" if unicodedata.category(c) in _HIDDEN else c for c in title
    )
    return " ".join(kept.split())[:MAX_TITLE]


def _gap(found: re.Match[str]) -> str:
    """続く空白と印を、画面での離れ方に合わせて 1 つにする。

    ブロックの境目を含めば改行（要素の始まりと HTML のソースの改行が 2 つ以上か、pre の中に空の li があれば空行）、
    表のマスの間ならタブ、ほかは空白にする。行の頭の空のマスは、下の行と列がずれないようタブを残す。
    """
    run = found[0]
    if "\n" not in run and _EDGE not in run:
        return "\t" * run.count(_CELL) or " "
    if _CELL in run:
        return "\n" + "\t" * (re.split(f"[\n{_EDGE}]", run)[-1].count(_CELL) - 1)
    blank = run.count("\n") + run.count(_WRAP) > 1 or run.count(_ITEM) > 1
    breaks = "\n\n" if blank else "\n"
    return breaks + (" " if _WRAP not in run and re.search(r"[ \t\u3000]\Z", run) else "")


class _TextExtractor(HTMLParser):
    """HTML から本文のテキストと題を取り出す。画面に出ない要素と、周りの飾り（nav など）は捨てる。

    行を分けるのは、ブロックの要素と pre の中の改行だけ。ソースの折り返しの改行は、画面と同じく空白にする。
    pre の中は、字下げと続く空白も画面のとおりに残す。
    """

    # annotation は MathML の中の LaTeX の原文。画面には出ないので、残すと数式が二重になる。
    # title は画面に出ない（最初のものだけを題にする）
    SKIP = frozenset(
        {"script", "style", "noscript", "svg", "head", "nav", "footer", "annotation"}
        | {"annotation-xml", "title"}
    )
    BLOCK = frozenset(
        {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}
        | {"section", "article", "pre", "blockquote", "table"}
    )
    # head の中に書ける要素。`</head>` も `<body>` も省いたページでは、ほかの要素が始まったところから本文
    HEAD = frozenset(
        {"base", "basefont", "bgsound", "head", "link", "meta", "noframes", "noscript", "script"}
        | {"style", "svg", "template", "title"}
    )
    # 前後の字とは行を分けるが、それだけでは空行を作らない要素（HTML の標準で display が block のもの）
    BOX = frozenset(
        {"address", "aside", "caption", "center", "dd", "details", "dialog", "dl", "dt", "fieldset"}
        | {"figcaption", "figure", "footer", "form", "header", "hgroup", "hr", "legend", "main"}
        | {"menu", "nav", "ol", "option", "summary", "ul"}
    )
    # 要素の始まりに挟む字
    MARKS: ClassVar[dict[str, str]] = {
        **dict.fromkeys(BLOCK, "\n"),
        **dict.fromkeys(BOX, _EDGE),
        **dict.fromkeys(("td", "th"), _CELL),
    }

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        # 開いている捨てる要素（終わりのタグと名前で対応を取る）
        self.skipping: list[str] = []
        self.title = ""
        self._in_title = False
        self._title_done = False
        self._in_body = False
        self._in_pre = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """捨てる要素に入り、ブロックの要素と表のマスの前に区切りを挟む。

        `</head>` は省いてよいので、`<body>` か、head の中に書けない要素が始まったら捨てるのをやめる。題は、本文より
        前で svg などの中でない、最初の `title` だけを使う。
        """
        if self.skipping == ["head"] and tag not in self.HEAD:
            self.skipping.clear()
        if tag == "body":
            self._in_body = True
            self.skipping.clear()
        elif (
            # 本文の template は、画面に出るもの（shadowrootmode）があるので残す
            (tag in self.SKIP or (tag == "template" and self.skipping))
            and len(self.skipping) < _MAX_SKIPPING
            and not (tag == "head" and self._in_body)
        ):
            self.skipping.append(tag)
        if tag == "title" and not (self._title_done or self._in_body or "svg" in self.skipping):
            self._in_title = True
        # pre の中で 1 行ずつ要素に分けたコードは、行の間に空行が無い。要素の境目だけにして、改行は数えない。
        # li は、中身が無くても画面で 1 行を占めるので、空の行と分かるよう印を足す
        line = self._in_pre and tag in self.BLOCK and tag != "br"
        self._in_pre = self._in_pre or tag == "pre"
        mark = _EDGE + _ITEM if tag == "li" else _EDGE
        self.parts.append(mark if line else self.MARKS.get(tag, ""))

    def handle_endtag(self, tag: str) -> None:
        """捨てる要素を出て、ブロックの要素の後ろに境目を挟む。

        捨てる要素は、名前の合う、いちばん内側の要素とその中を閉じる。
        """
        if tag in self.skipping:
            del self.skipping[len(self.skipping) - 1 - self.skipping[::-1].index(tag) :]
        if tag == "title" and self._in_title:
            self._in_title = False
            self._title_done = True
        self._in_pre = self._in_pre and tag != "pre"
        if tag in self.BLOCK or tag in self.BOX:
            self.parts.append(_EDGE)

    def handle_data(self, data: str) -> None:
        """題か本文に足す。捨てる要素の中は足さない。"""
        if self._in_title:
            self.title += data
        elif not self.skipping:
            self.parts.append(
                data.translate(_KEEP) if self._in_pre else _SOURCE_BREAK.sub(_WRAP, data)
            )

    def text(self) -> str:
        """空白（pre の中を除く）を 1 つに、空行の連続を 1 つにした本文を返す（まとめ方は _gap）。

        U+2061〜2064 は MathML の目に見えない演算子。残ると引用が一致しないので消す。
        """
        joined = re.sub("[⁡-⁤]", "", _lines("".join(self.parts)))
        gathered = _KEPT_AT_END.sub("", _GAP.sub(_gap, joined)).lstrip(" \n")
        return re.sub(r"\n\s*\n+", "\n\n", gathered.translate(_RESTORE)).rstrip()


def _html_text(body: str, check: Callable[[], object]) -> tuple[str, str]:
    """HTML を (題, 本文) にする。小分けに流し、合間に check（締め切りの確かめ）を呼ぶ。"""
    parser = _TextExtractor()
    for start in range(0, len(body), _CHUNK):
        check()
        parser.feed(body[start : start + _CHUNK])
    parser.close()
    return _clean_title(parser.title), parser.text()


def _no_check() -> None:
    """締め切りを確かめない（エラーページの先頭だけを読むとき）。"""


def _is_text(content_type: str) -> bool:
    return (
        content_type.startswith("text/")
        or content_type in _TEXT_TYPES
        or content_type.endswith(("+json", "+xml"))
    )


def _convert(reply: _Reply, check: Callable[[], object] = _no_check) -> tuple[str, str]:
    """取れた本文を (題, テキスト) にする。HTML は取り出し、ほかのテキストはそのまま。

    Args:
        reply: 応答。
        check: HTML を取り出す合間に呼ぶ、締め切りの確かめ。

    Returns:
        (題, テキスト)。

    Raises:
        FetchError: テキストでない形式・読めない字が多い（UNSUPPORTED）。
    """
    content_type = reply.headers.get_content_type()
    html = "html" in content_type
    if reply.body.startswith(b"%PDF") or not (html or _is_text(content_type)):
        # 型の名前は相手のヘッダーの字なので、理由の文に入れず相手の文として返す
        raise FetchError(
            FetchFailure.UNSUPPORTED,
            tr("テキストでない形式は読めない"),
            remote=content_type[:_REMOTE_CHARS],
        )
    text = _readable(_decode(reply.body, reply.headers.get_content_charset(), html=html))
    return _html_text(text, check) if html else ("", _lines(text))


def _snippet(reply: _Reply) -> str:
    """エラーの応答の理由句と中身の先頭（相手の文として返す分）。"""
    try:
        _, text = _convert(reply)
    except FetchError:
        text = ""
    return f"{reply.reason}\n{text[:_REMOTE_CHARS]}".strip()


def _ensure_ok(reply: _Reply) -> None:
    """エラーの応答なら断る。

    Raises:
        FetchError: 2xx でない応答（HTTP_ERROR）。
    """
    if not 200 <= reply.status < 300:
        raise FetchError(
            FetchFailure.HTTP_ERROR,
            tr(t"相手のサーバーがエラーを返した（{reply.status}）"),
            status=reply.status,
            remote=_snippet(reply),
        )


def _long_enough(text: str, least: int = MIN_CHARS) -> str:
    """中身が短すぎれば断る。

    Args:
        text: 本文。
        least: 下限の字数。

    Returns:
        渡された本文。

    Raises:
        FetchError: 本文が least 字未満（TOO_SHORT）。
    """
    if len(text.strip()) < least:
        raise FetchError(
            FetchFailure.TOO_SHORT,
            tr(
                t"取れた中身が {least:,} 字未満（同意画面や機械よけのページかもしれない。",
                "もともと短いページなら、本文を given で渡す）",
            ),
            remote=text[:_REMOTE_CHARS],
        )
    return text


def _next_url(current: str, reply: _Reply) -> str:
    """リダイレクト先を、今の URL から解決して確かめる。

    https から http へ下がる先は断る（取った原文を途中で書き換えられないことを保つ）。

    Raises:
        FetchError: 先が無い・形が正しくない・下がる（REDIRECT）。
    """
    location = reply.headers.get("Location", "")
    target = urljoin(current, location.strip())
    if not location.strip():
        raise FetchError(FetchFailure.REDIRECT, tr("リダイレクト先が無い"), status=reply.status)
    try:
        nxt = _target(target)
    except FetchError:
        raise FetchError(
            FetchFailure.REDIRECT, tr("リダイレクト先の URL が検査を通らない"), remote=location
        ) from None
    if urlsplit(current).scheme == "https" and nxt.scheme == "http":
        raise FetchError(
            FetchFailure.REDIRECT,
            tr("https から http へのリダイレクトはたどらない"),
            remote=location,
        )
    return target


def _tex(data: bytes) -> str | None:
    """論文のソース（arXiv の e-print。tar か tar.gz か、.tex 1 本の gzip）から .tex を名前の順につないで返す。

    Returns:
        つないだ LaTeX。tar でも gzip でもない（PDF だけの投稿など）・.tex が無いなら None。

    Raises:
        FetchError: 展開後が大きすぎる（TOO_LARGE）・壊れている（UNSUPPORTED）。
    """
    gzipped = data[:2] == b"\x1f\x8b"
    raw = _gunzip(data, MAX_BYTES) if gzipped else data
    if len(raw) > MAX_BYTES:
        raise _too_large()
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
            members = sorted(
                (m for m in tar.getmembers() if m.isfile() and m.name.endswith(".tex")),
                key=lambda m: m.name,
            )
            # 疎なファイル（GNU sparse）は、小さな tar から大きな中身を作れるので、名乗る大きさで止める
            if sum(m.size for m in members) > MAX_BYTES:
                raise _too_large()
            parts = [f"%% ==== {m.name} ====\n{_member(tar, m)}" for m in members]
            return "\n\n".join(parts) or None
    except tarfile.TarError:
        pass
    return raw.decode("utf-8", errors="replace") if gzipped else None


def _member(tar: tarfile.TarFile, member: tarfile.TarInfo) -> str:
    stream = tar.extractfile(member)
    return stream.read().decode("utf-8", errors="replace") if stream else ""


def _arxiv_entry(body: bytes) -> tuple[str, str, str] | None:
    """論文の API（arXiv）の Atom から (版つきの ID, 題, 投稿日) を取る。読めなければ None。"""
    try:
        # 相手は arXiv の API で、大きさは MAX_BYTES で限ってある。展開の爆発は expat が止める
        entry = ElementTree.fromstring(body).find(f"{_ATOM}entry")  # noqa: S314
    except ElementTree.ParseError:
        return None
    if entry is None:
        return None
    canon = (entry.findtext(f"{_ATOM}id") or "").rpartition("/abs/")[2]
    if not _ARXIV_ID.fullmatch(canon):
        return None
    title = " ".join((entry.findtext(f"{_ATOM}title") or "").split())
    return canon, title, (entry.findtext(f"{_ATOM}published") or "")[:10]


class WebFetcher:
    """Web のページを取る（`PageFetcher` の実装）。

    同期の関数で、呼ぶたびに状態を作るので、別々のスレッドから同時に呼んでよい。
    """

    def __init__(
        self,
        reader_url: str | None = None,
        *,
        resolve: Resolve = resolve_host,
        connect: Connect = open_socket,
        tls: ssl.SSLContext | None = None,
        timeout: float = TIMEOUT_SECONDS,
        clock: Clock = time.monotonic,
    ) -> None:
        """取り方を決める。

        Args:
            reader_url: 変換サービスの URL。後ろに取得先の URL をつないで取る。None なら使わない。
            resolve: 名前を解決する関数（ホスト名, 待つ秒数）。テストで差し替える。
            connect: 確かめたアドレスにつなぐ関数（アドレス, ポート, 待つ秒数）。テストで差し替える。
            tls: TLS の設定。省くと既定（証明書と名前を確かめる）。
            timeout: 1 回の取得の合計の秒数。
            clock: 締め切りを測る時計（秒）。
        """
        self._reader_url = reader_url
        self._resolve = resolve
        self._connect = connect
        self._tls = tls or ssl.create_default_context()
        self._timeout = timeout
        self._clock = clock

    def fetch(self, url: str) -> Page:
        """ページを取り、本文のテキストにする。

        arXiv の URL は版つきの ID で HTML 版（無いか大きすぎれば LaTeX のソース）を取る。変換サービスを
        設定していれば先に通し、返りがページの本文でなければ直接取得に落ちる。

        Args:
            url: 取るページの URL。

        Returns:
            取れたページ。

        Raises:
            FetchError: 取れなかったとき。
        """
        deadline = self._clock() + self._timeout
        target = _target(url)
        if found := _ARXIV.match(url):
            if not _ARXIV_ID.fullmatch(found.group(2)):
                raise _bad(
                    tr("arXiv の ID の形（2401.00001 や hep-th/9901001。版つきでもよい）にする")
                )
            return self._arxiv(found.group(1), found.group(2), deadline)
        least = MIN_CHARS
        if self._reader_url is not None:
            self._addresses(target, deadline)
            if page := self._via_reader(url, deadline):
                if not reader_missed(page.text):
                    return page
                if "CAPTCHA" in reader_warnings(page.text):
                    # 機械よけの画面は、直接取っても 200 で返ることがあり、状態コードでは分からない
                    least = MIN_WARNED_CHARS
        return self._direct(url, deadline, least)

    def _direct(self, url: str, deadline: float, least: int) -> Page:
        """相手のサーバーから直接取る。

        Args:
            url: 取るページの URL。
            deadline: 締め切り。
            least: 本文の下限の字数。

        Returns:
            取れたページ。

        Raises:
            FetchError: 取れなかったとき・本文が least 字未満のとき。
        """
        reply = self._follow(url, deadline)
        _ensure_ok(reply)
        title, text = _convert(reply, lambda: self._left(deadline))
        return Page(url, title, _long_enough(text, least), "direct")

    def _via_reader(self, url: str, deadline: float) -> Page | None:
        """変換サービスを通して取る。返りがページの本文かは見ない（呼ぶ側が reader_missed で見る）。

        Args:
            url: 取るページの URL。
            deadline: 締め切り。

        Returns:
            変換サービスの返り。つながらない・エラー・読めない返りなら None（直接取得に落ちる）。
        """
        try:
            reply = self._request(f"{self._reader_url}{url}", deadline, guard=False)
            _ensure_ok(reply)
            raw = _decode(reply.body, reply.headers.get_content_charset(), html=False)
            text = _lines(_readable(raw))
        except FetchError:
            return None
        # 変換サービスが文字コードを読み違えると置換文字が並ぶ。エラーを本文として返すこともある
        if text.count("�") >= 10 or text.startswith(("error", '{"code"')):
            return None
        first = text.split("\n", 1)[0]
        title = _clean_title(first.removeprefix("Title:")) if first.startswith("Title:") else ""
        return Page(url, title, text, "reader")

    def _arxiv(self, form: str, given: str, deadline: float) -> Page:
        """論文（arXiv）を、版つきの ID の HTML 版、無いか大きすぎれば LaTeX のソースで取る。

        Raises:
            FetchError: どちらも取れない（HTML 版が大きすぎれば TOO_LARGE、ほかは _arxiv_source の理由）・
                HTML 版の取得が、大きすぎるほかの理由で失敗した。
        """
        aid, title, published = self._arxiv_meta(given, deadline)
        note = tr(t"（arXiv {aid}") + (tr(t"・{published} 投稿）") if published else tr("）"))
        too_large = False
        if form not in {"e-print", "src"}:
            html_url = f"https://arxiv.org/html/{aid}"
            try:
                reply = self._follow(html_url, deadline)
                if reply.status == 200:
                    found, text = _convert(reply, lambda: self._left(deadline))
                    if len(text.strip()) >= MIN_CHARS:
                        return Page(html_url, (title or found) + note, text, "direct")
            except FetchError as error:
                if error.failure is not FetchFailure.TOO_LARGE:
                    raise
                too_large = True
        try:
            return self._arxiv_source(aid, title, note, deadline)
        except FetchError:
            if not too_large:
                raise
        raise FetchError(
            FetchFailure.TOO_LARGE,
            tr(
                t"arXiv の HTML 版が {MAX_BYTES // 1024 // 1024} MiB を超え、",
                "LaTeX のソースも取れない",
            ),
        )

    def _arxiv_source(self, aid: str, title: str, note: str, deadline: float) -> Page:
        """論文（arXiv）を、LaTeX のソースで取る。

        Raises:
            FetchError: 取れない（HTTP_ERROR など）・PDF だけの投稿（UNSUPPORTED）。
        """
        source_url = f"https://arxiv.org/e-print/{aid}"
        reply = self._follow(source_url, deadline)
        _ensure_ok(reply)
        tex = _tex(reply.body)
        if tex is None:
            raise FetchError(
                FetchFailure.UNSUPPORTED, tr("arXiv に HTML 版も、読める LaTeX のソースも無い")
            )
        text = _long_enough(_lines(_readable(tex)))
        return Page(source_url, tr(t"LaTeX ソース: {title}{note}"), text, "direct")

    def _arxiv_meta(self, given: str, deadline: float) -> tuple[str, str, str]:
        """論文の API（arXiv）で (版つきの ID, 題, 投稿日) を引く。引けなければ渡された ID のまま。

        版で固定すると、後で次の版が出ても、原文と出所の URL が食い違わない。
        """
        try:
            reply = self._follow(f"https://export.arxiv.org/api/query?id_list={given}", deadline)
        except FetchError:
            return given, "", ""
        entry = _arxiv_entry(reply.body) if reply.status == 200 else None
        if entry is None or not entry[0]:
            return given, "", ""
        canon, title, published = entry
        return (given if re.search(r"v\d+$", given) else canon), title, published

    def _follow(self, url: str, deadline: float) -> _Reply:
        """リダイレクトを 1 つずつ検査してたどり、最後の応答を返す。

        Raises:
            FetchError: 取れなかったとき・リダイレクトが MAX_REDIRECTS 回を超えたとき（REDIRECT）。
        """
        location = ""
        for _ in range(MAX_REDIRECTS + 1):
            reply = self._request(url, deadline, remote=location)
            if reply.status not in _REDIRECTS:
                return reply
            location = reply.headers.get("Location", "")
            url = _next_url(url, reply)
        raise FetchError(
            FetchFailure.REDIRECT, tr(t"リダイレクトが {MAX_REDIRECTS} 回を超えた"), remote=location
        )

    def _left(self, deadline: float) -> float:
        """締め切りまでの秒数。過ぎていれば断る。

        Raises:
            FetchError: 締め切りを過ぎた（TIMEOUT）。
        """
        left = deadline - self._clock()
        if left <= 0:
            raise FetchError(FetchFailure.TIMEOUT, tr(t"{self._timeout:g} 秒で取り終わらなかった"))
        return left

    def _addresses(self, target: _Target, deadline: float, remote: str = "") -> list[str]:
        """名前を 1 回だけ解決し、全部のアドレスが公開のものであることを確かめる。

        Raises:
            FetchError: 引けない（UNREACHABLE）・時間切れ（TIMEOUT）・内向き（INTERNAL）。
        """
        addresses = self._lookup(target.host, deadline)
        if not all(is_public(address) for address in addresses):
            raise FetchError(
                FetchFailure.INTERNAL,
                tr("公開のアドレスでない宛先には取りに行かない"),
                remote=remote,
            )
        return addresses

    def _lookup(self, host: str, deadline: float) -> list[str]:
        try:
            addresses = list(self._resolve(host, self._left(deadline)))
        except TimeoutError:
            raise FetchError(
                FetchFailure.TIMEOUT, tr("名前の解決が締め切りまでに終わらない")
            ) from None
        except OSError:
            addresses = []
        if not addresses:
            raise FetchError(FetchFailure.UNREACHABLE, tr("ホストの名前が引けない"))
        return addresses

    def _request(
        self, url: str, deadline: float, *, guard: bool = True, remote: str = ""
    ) -> _Reply:
        """1 回だけ取りに行く（リダイレクトはたどらない）。

        Args:
            url: 取る URL。
            deadline: 締め切りの時刻。
            guard: 真なら宛先を公開のアドレスとポート 80・443 に限る。
            remote: リダイレクトでここに来たときの Location（断るときに相手の文として添える）。

        Returns:
            応答。

        Raises:
            FetchError: 取れなかったとき。
        """
        target = _target(url, guard=guard)
        addresses = (
            self._addresses(target, deadline, remote)
            if guard
            else self._lookup(target.host, deadline)
        )
        sock = self._open(addresses, target.port, deadline)
        try:
            if target.scheme == "https":
                # 手を握るのは締め切りの見張りを付けてから（TLS の名前と証明書は元のホスト名で確かめる）
                sock = self._tls.wrap_socket(
                    sock, server_hostname=target.host, do_handshake_on_connect=False
                )
            with _backstop(sock, self._left(deadline)):
                return self._exchange(sock, target, deadline)
        except OSError, http.client.HTTPException:
            # 例外は相手の文（壊れた状態行など）を持ちうるので、鎖に残さないよう except の外で断る
            pass
        finally:
            sock.close()
        self._left(deadline)  # 締め切りで止めたのなら時間切れとして断る
        raise FetchError(FetchFailure.UNREACHABLE, tr("取得の途中で通信が切れた"))

    def _open(self, addresses: Sequence[str], port: int, deadline: float) -> socket.socket:
        """確かめたアドレスに順につなぐ。

        Raises:
            FetchError: どれにもつながらない（UNREACHABLE）・時間切れ（TIMEOUT）。
        """
        for address in addresses:
            try:
                return self._connect(address, port, self._left(deadline))
            except TimeoutError:
                self._left(deadline)
            except OSError:
                continue
        raise FetchError(FetchFailure.UNREACHABLE, tr("相手のサーバーにつながらない"))

    def _exchange(self, sock: socket.socket, target: _Target, deadline: float) -> _Reply:
        """TLS の手を握り、要求を送り、応答を上限まで読む。

        Raises:
            FetchError: 大きすぎる（TOO_LARGE）・時間切れ（TIMEOUT）・扱えない圧縮（UNSUPPORTED）。
            OSError: 通信が切れたとき。
            http.client.HTTPException: 応答の形が崩れているとき・本文が名乗った長さより短いとき。
        """
        # 1 回の読み書きの時間は、つないだときに残り時間で決めた timeout で限り、合計は _backstop で限る
        if isinstance(sock, ssl.SSLSocket):
            sock.do_handshake()
        connection = http.client.HTTPConnection(target.host, target.port)
        connection.sock = sock
        headers = {
            "Host": target.host_header,
            "User-Agent": _USER_AGENT,
            "Accept-Encoding": "gzip",
            "Connection": "close",
        }
        connection.request("GET", target.path, headers=headers)
        response = connection.getresponse()
        ok = 200 <= response.status < 300
        # エラーの応答は、相手の文として返す先頭だけを読み、展開もそこまでにする
        limit = MAX_BYTES if ok else _ERROR_BYTES
        with response:  # 読み残しても、応答が握るソケットの参照を放す
            raw = self._read(response, limit, deadline)
        # chunked の途中切れは http.client が断るが、名乗った長さに足りないのは断らない
        if ok and len(raw) <= limit and response.length:
            raise http.client.IncompleteRead(b"", response.length)
        body = _decoded_body(response.msg, raw[: limit + 1], limit, whole=ok)
        if ok and max(len(raw), len(body)) > limit:
            raise _too_large()
        return _Reply(response.status, response.reason, response.msg, body[:limit])

    def _read(self, response: http.client.HTTPResponse, limit: int, deadline: float) -> bytes:
        """本文を、名乗った長さを信じずに上限＋1 バイトまで読む。読むたびに締め切りを確かめる。"""
        chunks: list[bytes] = []
        size = 0
        # 本文を読み終えると http.client がソケットを閉じるので、閉じたら読まない
        while size <= limit and not response.isclosed():
            self._left(deadline)
            chunk = response.read1(min(_CHUNK, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        # 締め切りでソケットを止められて読み終えたのなら、途中までの本文は使わない
        self._left(deadline)
        return b"".join(chunks)
