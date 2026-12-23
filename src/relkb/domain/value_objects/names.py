"""名前と出所の場所を、比べられる形にそろえる。"""

import functools
import re
import unicodedata
from typing import Literal
from urllib.parse import SplitResult, urlsplit, urlunsplit

# URL を書こうとして崩れた形（ADR 0025）。スキームの崩れ（https:/x・https:x・https//x）と、
# ドットでつながったホスト名のあとにスラッシュが続く、スキームの無い URL（example.com/x）。HTTP/3 は規格の名前
_BROKEN_SCHEME = re.compile(r"https?(?::|/(?!\d))")
_BARE_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+/")
# 中身をそれぞれの決まりで見る出所の頭
_OWN_RULES = ("command:", "doc:")
# 重ねる印が続いてよい数
_MAX_MARKS = 100


@functools.cache
def _marks() -> frozenset[str]:
    """重ねる印（アクセント・濁点など。そろえると印になる半角の濁点も）を全部返す。"""
    return frozenset(
        char
        for char in map(chr, range(0x300, 0x1F000))
        if all(map(unicodedata.combining, unicodedata.normalize("NFKD", char)))
    )


@functools.cache
def _long_marks() -> re.Pattern[str]:
    """重ねる印が _MAX_MARKS 個を超えて続くところに当たる形を作る。"""
    marks = "".join(sorted(_marks()))
    near = "".join(char for char in marks if char <= "\uffff")
    # U+10000 以上の字が混ざった表では、re は表を引かずに順に比べる。ふつうの字（ほとんどの字）は、先に小さい表で外す
    return re.compile(f"(?=[{near}\U00010000-\U0010ffff])[{marks}]{{{_MAX_MARKS}}}(?=[{marks}])")


def _spaced(text: str) -> str:
    """重ねる印が長く続くところにだけ、区切りの字（U+034F）を挟む。

    `unicodedata.normalize` は、重ねる印が続くと、並べ替えに、続いた数の 2 乗の時間を使う（20 万字で 20 秒を超え、
    そのあいだサーバー全体が止まる）。Unicode の Stream-Safe Text Format（UAX #15）と同じやり方で、続きを切る。
    ふつうの文には、印がこれほど続くところは無い。

    Args:
        text: 受け取った文。

    Returns:
        正規形にそろえる時間が、字数に比例する文。
    """
    # _MAX_MARKS 個を超えて続くところは、その間隔で拾った字に必ず印が入る
    if _marks().isdisjoint(text[::_MAX_MARKS]):
        return text
    return _long_marks().sub("\\g<0>\u034f", text)


def unify(text: str, form: Literal["NFC", "NFD", "NFKC"] = "NFKC") -> str:
    """Unicode の正規形にそろえる。どんな入力でも、かかる時間は字数に比例する。

    Args:
        text: 受け取った文。
        form: 正規形の名前。

    Returns:
        そろえた文字列。
    """
    return unicodedata.normalize(form, _spaced(text))


def _split(url: str) -> SplitResult:
    """URL を分ける。urlsplit は、ホストを自分で正規形にして確かめるので、先に印の続きを切る。

    Args:
        url: 分ける値。

    Returns:
        分けた URL。

    Raises:
        ValueError: ホストに読めない字が混ざっているとき。
    """
    return urlsplit(_spaced(url))


def normalize_name(name: str) -> str:
    """全角半角と大文字小文字をそろえ、前後の空白を落とす。

    2 つの名前が「一致する」とは、この結果が同じであることを言う。

    Args:
        name: 対象の名前・別名、または比べたい文。

    Returns:
        そろえた文字列。
    """
    return unify(name).casefold().strip()


def normalize_locator(locator: str) -> str:
    """出所の場所をそろえる。同じページが別の出所にならないようにする。

    Args:
        locator: URL・ファイルのパス・`person:<名前>` のどれか。

    Returns:
        URL なら scheme と host を小文字にし、`#` 以降と末尾の `/` を落としたもの。
        人なら `person:<名前>` の形（全角や大文字の `Ｐｅｒｓｏｎ：` も同じ人になる。
        名前の全角半角もそろえる）。
        それ以外は前後の空白を落としただけのもの。
    """
    locator = locator.strip()
    head, colon, name = unify(locator).partition(":")
    if colon and head.strip().casefold() == "person":
        return f"person:{name.strip()}"
    if is_url(locator):
        parts = _split(locator)
        return urlunsplit(
            (parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), parts.query, "")
        )
    return locator


def clean_line(value: str) -> str:
    """題と取得元を 1 行にする。表示できない字を落とす。

    Args:
        value: 受け取った値。

    Returns:
        空白の仲間（改行・タブ・全角の空白など）は半角の空白にし、制御文字と見えない書式文字は落として、
        続く空白を 1 つにまとめ、前後の空白を落としたもの。
    """
    spaced = (" " if char.isspace() else char for char in value)
    return " ".join("".join(char for char in spaced if char.isprintable()).split())


def means_url(value: str) -> bool:
    """値が URL のつもりで書かれたかを返す。出所と文書の取得元で、URL かどうかの線引きを 1 か所にする。

    形の正しい URL（is_url が真）のほか、見えない字と制御文字を落とし、全角半角と大文字小文字をそろえた値が、
    URL か、`http://` か `https://` を含むか、`www.` か `//` で始まるか、スキームが崩れているか
    （`https:/x`・`https//x`）、スキームの無い URL（`example.com/x`）の形で始まるものを、URL のつもりの値とする。
    http・https 以外のスキーム（`s3://`・`ftp://`・`file://` など）の値は当てない。サーバーが取りに行けず、
    断っても直し方が無いので、URL の無い場所として受ける（ADR 0025）。
    `command:` と `doc:` で始まる値は、それぞれの決まりで見るので当てない。

    Args:
        value: 出所の場所か、文書の取得元。

    Returns:
        URL のつもりの値なら真。
    """
    if is_url(value):
        return True
    wide = unify(clean_line(value)).casefold()
    if wide.startswith(_OWN_RULES):
        return False
    return bool(
        is_url(wide)
        or "http://" in wide
        or "https://" in wide
        or wide.startswith(("www.", "//"))
        or _BROKEN_SCHEME.match(wide)
        or _BARE_HOST.match(wide)
    )


def is_url(value: str) -> bool:
    """値が http か https の URL の形かを返す。

    Args:
        value: 調べる値。

    Returns:
        scheme が http・https で、ホストがあれば真。ホストに読めない字が混ざっていれば偽。
    """
    try:
        parts = _split(value.strip())
    except ValueError:
        # 角括弧の中が IP アドレスでない・全角の記号が続く（`https://example.com：…`）など
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def mentions(text: str, name: str) -> bool:
    """文の中に名前が出てくるかを返す。英数字の語の途中に当たったものは数えない。

    Args:
        text: `normalize_name` でそろえた文。
        name: `normalize_name` でそろえた名前。

    Returns:
        出てくれば真。`c` は `docker` の中の c には当たらない。
    """
    start = text.find(name) if name else -1
    while start != -1:
        end = start + len(name)
        glued_left = start > 0 and _is_word(text[start - 1]) and _is_word(name[0])
        glued_right = end < len(text) and _is_word(text[end]) and _is_word(name[-1])
        if not glued_left and not glued_right:
            return True
        start = text.find(name, start + 1)
    return False


def _is_word(char: str) -> bool:
    """英数字（ASCII）なら真を返す。

    Args:
        char: 1 文字。

    Returns:
        ASCII の英字か数字なら真。
    """
    return char.isascii() and char.isalnum()
