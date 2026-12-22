"""文書（まとめと原文）が守る決まりと、出所の `doc:d12` の読み方（ADR 0024）。"""

import functools
import re
from collections.abc import Iterable
from decimal import Decimal

from relkb.domain.services.rules import MAX_LOCATOR, MAX_NAME, Problem, shown
from relkb.domain.value_objects.names import (
    clean_line,
    is_url,
    means_url,
    normalize_locator,
    normalize_name,
    unify,
)
from relkb.i18n import tr

# 出所に書く形。数字は 0 で始めず、9 桁まで（主張の番号と同じ。ファイルの名前 d12.md と 1 対 1 にする）
_DOC_LOCATOR = re.compile(r"doc:d([1-9][0-9]{0,8})")
# read_doc が受ける番号の形（`doc:d12` と `d12`。全角と大文字もそろえて読む）
_DOC_ID = re.compile(r"(?:doc:)?d([1-9][0-9]{0,8})")
# まとめの本文に書かれた文書の番号（後ろに数字が続くものは別の番号なので当てない）と URL。URL は ASCII の続きを取り、
# 括弧や引用符で切る
_MENTION = re.compile(r"doc:d([1-9][0-9]{0,8})(?![0-9])")
_URL = re.compile(r"https?://(?:(?![<>\"'`])[\x21-\x7e])+", re.IGNORECASE)
_URL_TAIL = ".,;:!?]}'\""
# 頭の `doc:` を忘れた出所（ファイルのパスや URL と取り違えないよう、`d` と数字だけのもの）
_BARE = re.compile(r"d[0-9]+")
MAX_TITLE = MAX_NAME
# 本文の大きさの上限（UTF-8 のバイト数）。1 回の要求の上限と同じ。書き換えたあとの本文にも当てる
MAX_BODY_BYTES = 1024 * 1024
# 本文と照合する引用の下限の字数（ADR 0025）。短い引用は、どの文書のどこにでも当たる。仮の値で、使って決める
MIN_QUOTE = 10
# 本文と比べるときに見分けない字（ADR 0025）。空白の仲間のうち改行でないもの（U+00A0・U+2009・U+3000 など）と、
# 幅の無い書式文字（U+00AD・U+200B〜U+200F・向きの指定・U+2060〜U+2064・U+FEFF）
_BLANK = r"[^\S\n]"
_HIDDEN = "[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
# 字に重ねる印（アクセントと、ばらに書いた濁点・半濁点）
_MARK = r"[\u0300-\u036f\u3099\u309a]"
# 比べる文字列を、空白の仲間の続きと、合字になりうるつづりと、それ以外の 1 字（重ねる印を含む）に分ける
_TOKEN = re.compile(rf"{_BLANK}+|(?:ff[il]?|f[il])(?!{_MARK})|.{_MARK}*", re.DOTALL)
# 向きや長さだけが違う引用符とダッシュ。英語のページは曲がった引用符が普通で、エージェントは ' と " と - に直して写す
_ALIKE = ("'‘’ʼ", '"“”', "-‐‑‒–—―−")
_SAME = {char: f"[{re.escape(group)}]" for group in _ALIKE for char in group}
# 合字（PDF から取り出した本文に多い）を、ばらの字に直す表と、どちらの字でも当たる形（~ は幅の無い書式文字）
_LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl"})
_SPELLED = {
    letters: f"(?:{forms.replace('~', f'{_HIDDEN}*')})"
    for letters, forms in {
        "ff": "ﬀ|f~f",
        "fi": "ﬁ|f~i",
        "fl": "ﬂ|f~l",
        "ffi": "ﬃ|ﬀ~i|f~ﬁ|f~f~i",
        "ffl": "ﬄ|ﬀ~l|f~ﬂ|f~f~l",
    }.items()
}
# 1 つの正規表現で探すと遅い引用（_key）は、頭のこの数の区切り（_TOKEN）だけを正規表現で探し、残りは _match_from で比べる
_HEAD = 32
# 頭から同じ並びがこの回数を超えて続く引用は、同じ並びの続く本文で、本文×引用の時間がかかる
_REPEATS = 32
# これより長い引用は、正規表現を作るだけで 1 秒近くかかる（1 万字で 2 秒）
_LONG = 4096
# 幅の無い書式文字を挟んだ空白の長い続き。空白で始まる引用を、続きの途中の空白ごとに比べ直すことになる
_LONG_GAP = re.compile(rf"{_HIDDEN}{_BLANK}(?:{_BLANK}|{_HIDDEN}){{64}}")
# 見分けない字を 1 つの書き方に畳む表（_plain）
_PLAIN = _LIGATURES | {ord(char): group[0] for group in _ALIKE for char in group}


def doc_locator(number: int) -> str:
    """文書の番号を、主張の出所に書く形にする。

    Args:
        number: 文書の番号。

    Returns:
        `doc:d12` の形。
    """
    return f"doc:d{number}"


def doc_number(locator: str) -> int | None:
    """出所が文書を指していれば、その番号を返す。

    Args:
        locator: そろえたあとの出所の場所。

    Returns:
        形が `doc:d<数字>` ちょうどなら番号。それ以外は None（`Doc:D12` も None）。
    """
    match = _DOC_LOCATOR.fullmatch(locator)
    return int(match[1]) if match else None


def mentioned_docs(body: str) -> set[int]:
    """まとめの本文に `doc:d<番号>` で書かれた文書の番号を返す（消してよいかを決めるのに使う。ADR 0038）。

    read_doc が受ける番号と同じく、全角半角と大文字小文字をそろえて読む（`ＤＯＣ：Ｄ１２` も `DOC:D12` も d12）。

    Args:
        body: まとめの本文。

    Returns:
        番号。`doc:d12` の後ろに数字が続くもの（`doc:d1234567890`）は当てない。
    """
    return {int(match[1]) for match in _MENTION.finditer(normalize_name(body))}


def mentioned_urls(body: str) -> set[str]:
    """まとめの本文に書かれた URL を、原文の取得元と同じ形にそろえて返す（ADR 0038）。

    Args:
        body: まとめの本文。

    Returns:
        clean_origin でそろえた URL。尻の句読点と、対になっていない閉じ括弧は外す（Markdown のリンクの `)` など）。
    """
    found = set()
    for match in _URL.finditer(body):
        url = match[0]
        end, extra = len(url), url.count(")") - url.count("(")
        while end and (url[end - 1] in _URL_TAIL or (url[end - 1] == ")" and extra > 0)):
            end -= 1
            extra -= url[end] == ")"
        url = url[:end]
        if is_url(url):
            found.add(clean_origin(url))
    return found


def parse_doc_id(value: str) -> int | None:
    """read_doc に渡された値が文書の番号なら、その数を返す。

    Args:
        value: 受け取った値。

    Returns:
        `doc:d12`・`d12`（全角・大文字も読む）なら番号。それ以外は None（URL や取得元として読む）。
    """
    match = _DOC_ID.fullmatch(normalize_name(value))
    return int(match[1]) if match else None


def locator_problems(locators: Iterable[str]) -> list[Problem]:
    """文書か URL を指すつもりの出所の、形の不備を返す。入力だけで分かる検査で、取り込みには当てない。

    頭が `doc:` の出所（全角半角と大文字小文字をそろえて見る。`person:` と同じ見方）は、
    `doc:d<数字>` ちょうどの形だけを受ける。`d12` だけの出所も断る（ファイルのパスとして通ってしまう）。
    URL のつもりなのに形の崩れた出所（`example.com/x`・`www.` から・全角のスキームなど）も断る
    （照合をすり抜けないよう、そのまま書いた URL の形に直させる）。

    Args:
        locators: そろえたあとの出所の場所。

    Returns:
        形の違う出所ごとの bad_value。無ければ空。
    """
    problems = []
    for locator in locators:
        head, colon, _ = normalize_name(locator).partition(":")
        if colon and head.strip() == "doc" and doc_number(locator) is None:
            problems.append(
                Problem(
                    "bad_value",
                    tr(
                        "文書の出所は doc:d12 の形（小文字、数字は 0 で始めない）で書く",
                        t"（受け取った値: {shown(' '.join(locator.splitlines()))}）",
                    ),
                )
            )
        elif not is_url(locator) and means_url(locator):
            problems.append(
                Problem(
                    "bad_value",
                    tr(
                        "URL は https:// から始まる形でそのまま書く（原文は先に fetch_doc で置く）。",
                        "ファイルのパスなら ./ を付ける",
                        t"（受け取った値: {shown(' '.join(locator.splitlines()))}）",
                    ),
                )
            )
        elif _BARE.fullmatch(normalize_name(locator)):
            problems.append(
                Problem(
                    "bad_value",
                    tr(
                        t"文書を出所にするときは doc:{normalize_name(locator)} の形で書く",
                        t"（受け取った値: {shown(' '.join(locator.splitlines()))}）",
                    ),
                )
            )
    return list(dict.fromkeys(problems))


def clean_origin(value: str) -> str:
    """取得元を、置くときと引くときで同じ形にそろえる。

    Args:
        value: 受け取った取得元（read_doc では渡された値）。

    Returns:
        clean_line でそろえ、出所と同じそろえ方（URL のホスト、`person:` の頭）をかけたもの。
    """
    return normalize_locator(clean_line(value))


def doc_problems(title: str, body: str, origin: str | None) -> list[Problem]:
    """作る文書の、入力だけで分かる不備を全部返す。

    Args:
        title: clean_line でそろえた題。
        body: 本文。
        origin: clean_origin でそろえた取得元。まとめなら None。

    Returns:
        不備。無ければ空。
    """
    problems = []
    if not title:
        problems.append(Problem("bad_value", tr("title に文書の題を書く")))
    if len(title) > MAX_TITLE:
        problems.append(Problem("too_long", tr(t"題（title）は {MAX_TITLE} 字までにする")))
    if not body.strip():
        problems.append(Problem("bad_value", tr("body に本文を書く")))
    if len(body.encode()) > MAX_BODY_BYTES:
        problems.append(
            Problem(
                "too_long", tr(t"本文（body）は {MAX_BODY_BYTES:,} バイトまでにする。分けて置く")
            )
        )
    if origin is not None:
        if not origin:
            problems.append(
                Problem(
                    "bad_value",
                    tr("origin には何の資料か（取得元）を 1 行で書く。まとめなら origin を省く"),
                )
            )
        if len(origin) > MAX_LOCATOR:
            problems.append(
                Problem("too_long", tr(t"取得元（origin）は {MAX_LOCATOR:,} 字までにする"))
            )
        # 全角で書いた URL・スキームの崩れた URL・スキームの無い URL も、URL の無い資料の説明には要らない
        if means_url(origin):
            problems.append(
                Problem(
                    "bad_value",
                    tr(
                        "URL のページは、本文を渡さず、fetch_doc でサーバーに取得させて置く",
                        "（origin には URL の無い資料の説明を書く）",
                    ),
                )
            )
    return problems


def body_lines(body: str) -> list[str]:
    """本文を行に分ける。区切りは改行（LF）だけ（ほかの改行に見える字では分けない）。

    Args:
        body: 本文。

    Returns:
        行。末尾の改行 1 つは、空の行として数えない。
    """
    return body.removesuffix("\n").split("\n")


def _piece(part: str) -> str:
    """探す文字列の 1 区切り（_TOKEN）を、見分けのつかない字のどれにも当たる形にする。"""
    if part.isspace() and part != "\n":
        return rf"{_BLANK}(?:{_BLANK}|{_HIDDEN})*+"
    if known := _SPELLED.get(part) or _SAME.get(part):
        return known
    # é や が は、1 字でも、字と印の 2 字でも書ける（macOS のファイル名や PDF から来た文は 2 字のことがある）
    forms = dict.fromkeys([part, unify(part, "NFC"), unify(part, "NFD")])
    return re.escape(part) if len(forms) == 1 else f"(?:{'|'.join(map(re.escape, forms))})"


def _parts(needle: str) -> list[str]:
    """探す文字列を、幅の無い書式文字を除き、合字をばらの字に直して、区切り（_TOKEN）に分ける。"""
    return _TOKEN.findall(re.sub(_HIDDEN, "", needle).translate(_LIGATURES))


@functools.lru_cache(maxsize=64)
def _needle(needle: str, size: int | None = None) -> re.Pattern[str] | None:
    """探す文字列（size があれば頭のその数の区切りだけ）を、見分けのつかない字の違いを許して探す形にする。

    幅の無い書式文字だけなら None。
    """
    pieces = [_piece(part) for part in _parts(needle)[:size]]
    if not pieces:
        return None
    # 空白で始まるなら、空白の続きの頭からだけ比べる（途中からも比べると、長い空白で長さの 2 乗の時間がかかる）
    head = f"(?<!{_BLANK})" if needle[:1].isspace() and needle[0] != "\n" else ""
    return re.compile(head + f"{_HIDDEN}*".join(pieces))


@functools.lru_cache(maxsize=4096)
def _plain(char: str) -> str:
    """1 字を、見分けない字どうしで同じになる形にする。空白の仲間は空白 1 つ、幅の無い書式文字は空にする。"""
    if re.match(_HIDDEN, char):
        return ""
    if char.isspace() and char != "\n":
        return " "
    return unify(char.translate(_PLAIN), "NFD")


def _folded(text: str, start: int = 0) -> tuple[str, list[int]]:
    """本文の start から後ろを、見分けない字どうしで同じになる形に畳み、その 1 字ごとに元の位置を付けて返す。"""
    folded: list[str] = []
    at = []
    for index, char in enumerate(text[start:], start):
        for plain in _plain(char):
            if plain != " " or folded[-1:] != [" "]:
                folded.append(plain)
                at.append(index)
    return "".join(folded), at


def _overlaps(text: str) -> list[int]:
    """頭からそれぞれの字までの部分ごとに、頭と尻が重なる長さを返す（KMP 法の表）。時間は長さに比例する。"""
    table = [0]
    for char in text[1:]:
        size = table[-1]
        while size and text[size] != char:
            size = table[size - 1]
        table.append(size + (text[size] == char))
    return table


@functools.lru_cache(maxsize=64)
def _key(needle: str) -> tuple[str, bool]:
    """探す文字列を畳んだ形と、1 つの正規表現で探すと遅い（長いか、頭から同じ並びが続く）かを返す。

    `_needle` が当てる範囲は、どれも、畳むとこの形になる。そう言えない引用（重ねる印の並べ方で畳んだ形が変わるものと、
    印が 100 個を超えて続くもの）と、幅の無い書式文字だけの引用では、空にして、遅くても 1 つの正規表現で探させる。
    """
    parts = _parts(needle)
    key, _ = _folded("".join(parts))
    for form in ("NFC", "NFD"):
        if _folded("".join(unify(part, form) for part in parts))[0] != key:
            return "", False
    repeated = any(n > _REPEATS * (n - size) for n, size in enumerate(_overlaps(key), 1))
    return key, repeated or len(key) > _LONG


@functools.lru_cache(maxsize=64)
def _pieces(needle: str) -> list[re.Pattern[str]]:
    """探す文字列の区切り（_TOKEN）ごとに、前にある幅の無い書式文字を飛ばして当てる形を返す。"""
    parts = _parts(needle)
    forms = {part: re.compile(f"{_HIDDEN}*{_piece(part)}") for part in dict.fromkeys(parts)}
    return [forms[part] for part in parts]


def _match_from(text: str, needle: str, key: str, start: int) -> tuple[int, int] | None:
    """本文の start から後ろと探す文字列を畳んで、1 つの正規表現と同じ範囲を探す。

    畳んだ形が合っても、合字の切れ目などが違えば当たらないので、合う所を区切りごとの正規表現で確かめる。時間は、確かめて
    外れる所が何度も続かなければ、長さに比例する。1 字ごとに Python で見るので、ふつうの引用では 1 つの正規表現より遅い。
    """
    folded, at = _folded(text, start)
    at.append(len(text))
    # 幅の無い書式文字は畳んだ形に残らないので、間に挟む区切りに使える
    for end, size in enumerate(_overlaps(f"{key}\u200b{folded}")[len(key) + 1 :], 1):
        first = end - size
        # 1 字の é や合字の途中から始まる・途中で終わる所は、確かめるまでもなく外れる
        if size < len(key) or at[first] == at[first - 1] or at[end] == at[end - 1]:
            continue
        spot = at[first]
        for piece in _pieces(needle):
            if (match := piece.match(text, spot)) is None:
                break
            spot = match.end()
        else:
            return at[first], spot
    return None


def locate(text: str, needle: str, start: int = 0) -> tuple[int, int] | None:
    """探す文字列が本文の中にある最初の範囲を、見分けのつかない字の違いを許して返す（ADR 0025）。

    エージェントは、本文の U+00A0 を普通の空白と見分けて書き写せない。そこで、空白の仲間（改行を除く）の続きは
    どれも 1 つの空白と同じとみなし、幅の無い書式文字は needle と text の両方で飛ばす。向きや長さだけが違う引用符と
    ダッシュ（’ と '・— と -）、合字とばらの字（ﬁ と fi）、1 字の é と、e に印を重ねた 2 字の é も同じとみなす。
    ほかの字（改行を含む）は 1 字ずつ同じであること。

    Args:
        text: 探す先（本文か、本文の 1 行）。
        needle: 探す文字列（エージェントが書いた引用・find・old）。
        start: 探し始める位置（字の数）。

    Returns:
        当たった範囲の始まりと終わり（text の中の字の位置）。無ければ None。needle が幅の無い書式文字だけなら、
        そのままの一致で探す（飛ばすと空になり、どこにでも当たるため）。
    """
    key, slow = _key(needle)
    size = _HEAD if slow else None
    if key[:1] == " " and (not needle[0].isspace() or _LONG_GAP.search(text, start)):
        size = 1
    form = _needle(needle, size)
    if form is None:
        found = text.find(needle, start)
        return None if found < 0 else (found, found + len(needle))
    match = form.search(text, start)
    if match is None or size is None:
        return None if match is None else match.span()
    return _match_from(text, needle, key, match.start())


def quote_in(body: str, quote: str, *, new: bool = False) -> bool:
    """引用が、本文のどれか 1 行の中にあるかを、見分けのつかない字の違いを許して返す（ADR 0025）。

    2026-12-22 より前に取った原文では、表のマスが区切り無しでつながっている（ADR 0026）。そこから写した引用が、
    取り直した原文でも当たるよう、マスの区切り（タブ）を除いた本文とも比べる。これから付ける引用では比べない
    （`12` と `34` のマスが、原文に無い `1234` として通るため）。

    Args:
        body: 本文。
        quote: 引用。
        new: これから付ける引用か。

    Returns:
        どれかの行が引用を含めば真（比べ方は locate）。行は改行（LF）だけで切るので、改行を含む引用は当たらない。
    """
    return "\n" not in quote and (
        quote in body
        or locate(body, quote) is not None
        or (not new and quote in body.replace("\t", ""))
    )


def unify_newlines(text: str) -> str:
    """行の区切りを改行（LF）にそろえる。

    行は LF だけで切るので、CRLF と CR のまま置くと、行の末尾に CR が残り、照合と行番号が食い違う。

    Args:
        text: 本文か、本文の一部。

    Returns:
        CRLF と CR を LF にしたもの。
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


# 主張の本文の数値のうち、原文と照らさないもの（ADR 0033）。日付と時刻（読んだ日・時点はエージェントが添える）と
# arXiv の番号（出所の URL にあり、本文には無いことが多い）
_UNCHECKED = re.compile(
    r"(?<![\w-])(?:\d{4}[-–〜~]\d{4}|\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?)(?![\d-])"
    r"|\d{4} ?年|\d{1,2} ?月(?: ?\d{1,2} ?日)?|\d{1,2}:\d{2}|\d{4}\.\d{4,5}(?:v\d+)?"
)
# 英語の文にだけ当てる、日付の書き方（Dec. 22, 2026・22 December 2026・Sept. 2026・12/22/2026）と、単独の年。
# 単独の年は、読んだ年として添えられる 2010〜2039 だけにする。2000 や 2048 は数量のことが多く、照らさないと誤りを見落とす
_YEAR = r"(?:19|20)\d{2}(?!\d)"
_DAY = (
    r"(?:3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?(?:[-–]\d{1,2})?"
    r"(?!\d|,\d{3}(?!\d)|\.\d| ?%| (?:percent|thousand|million|billion|trillion)\b)"
)
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)(?![A-Za-z])\.?"
)
_ENGLISH_DATE = re.compile(
    rf"\b{_MONTH} {_DAY}(?:,? {_YEAR})?|\b{_DAY}[ -](?:of )?{_MONTH}(?:,?[ -]{_YEAR})?"
    rf"|\b{_MONTH},? {_YEAR}|\b\d{{1,2}}/\d{{1,2}}/{_YEAR}"
    r"|(?<![\w.,$€£#/:-])20[1-3]\d(?:[-–/]\d{2}(?:\d{2})?)?(?![\w%]|[.,]\d)"
)
_JAPANESE = re.compile(r"[\u3041-\u30ff\u3400-\u9fff]")
# 英語の文で、数値の前の語が名前かを見る形（途中に大文字か数字のある RTX・Q3・iPhone と、文の頭でない所で大文字から
# 始まる Windows・Figure）。文の頭の Over や Supports は、名前とみなさない
_NAMED = re.compile(r"(?<![\w-])(?:[A-Za-z][\w-]*[A-Z0-9][\w-]*|(?<=[\w,)] )[A-Z][\w-]*) \Z")
# 数値の前に書く通貨。名前ではないので、続く数値を照らす（USD 40）
_CURRENCY = re.compile(
    r"(?<![\w-])(?:USD|EUR|GBP|JPY|CNY|KRW|TWD|HKD|SGD|INR|AUD|NZD|CAD|CHF|SEK|NOK|DKK|BRL|MXN) \Z"
)
# 月の名前も、日付でなければ（in May 12 million users）名前ではない
_AFTER_MONTH = re.compile(rf"\b{_MONTH} \Z")
# 照らす数値。版番号（0.3.37）は 1 つの塊、桁区切りのカンマは数値の一部にする
_NUMBER = re.compile(
    r"\d+(?:\.\d+){2,}|(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?: ?万(?!\d))?"
)
# 「万」の付いた数値を、英語の原文の million の形でも探す（7,600 万 と 76 million）
_MAN = " ?万"
# 識別子のつなぎ（GPT-5・No.1463・doc:d12 の前の字）
_JOINER = "-./:_@"


def _is_identifier(text: str, start: int, end: int, *, english: bool) -> bool:
    """数値が名前や番号の一部かを返す。

    英字に接している（c4541・4B）、英数字と記号でつながっている（GPT-5・CVE-2024-29510）、# の後ろ（#55）、
    英語の語の後ろに空白 1 つで続く整数（RTX 3090）を、名前や番号の一部とみなす。英語の文では、数値の前にふつうの語
    （supports 500）も来るので、名前の形の語（_NAMED）の後ろだけにし、% の付いた数値は照らす。
    """
    before = text[start - 1] if start else " "
    after = text[end] if end < len(text) else " "
    before2 = text[start - 2] if start >= 2 else " "
    if (before.isascii() and before.isalpha()) or (after.isascii() and after.isalpha()):
        return True
    if before == " " and _CURRENCY.search(text[max(0, start - 5) : start]):
        return False
    if before == " " and english:
        named = after != "%" and _NAMED.search(text[:start]) is not None
        named = named and _AFTER_MONTH.search(text[max(0, start - 12) : start]) is None
        return named and text[start:end].isdigit()
    if before == " " and before2.isascii() and before2.isalpha():
        return text[start:end].isdigit()
    return before == "#" or (before in _JOINER and before2.isascii() and before2.isalnum())


def claim_numbers(text: str) -> list[str]:
    """主張の本文から、原文と照らす数値を出てきた順に重なりなく返す（ADR 0033）。

    日付・時刻・arXiv の番号、1 桁の数（「2 つ」「3 段階」のように数の語として書かれやすい）、名前や番号の一部
    （c4541・GPT-5・4B）は外す。日本語の字が 1 つも無い文は、英語の書き方（Dec. 22, 2026・supports 500）で見分ける。

    Args:
        text: 主張の本文。

    Returns:
        本文に書かれた形（NFKC にしたもの）の数値。
    """
    text = unify(text)
    english = _JAPANESE.search(text) is None
    text = _UNCHECKED.sub(lambda m: " " * len(m.group()), text)
    if english:
        text = _ENGLISH_DATE.sub(lambda m: " " * len(m.group()), text)
    found = []
    for match in _NUMBER.finditer(text):
        token = match.group()
        end = match.start() + len(re.sub(_MAN, "", token))
        named = _is_identifier(text, match.start(), end, english=english)
        if named or (token.isdigit() and len(token) == 1):
            continue
        found.append(re.sub(_MAN, "万", token))
    return list(dict.fromkeys(found))


def _figure_pattern(figure: str) -> str:
    """数値 1 つ（万を除いた形）を探す形を作る。

    桁区切りはカンマ・空白・無しのどれでもよく（1,499・13 821）、整数部が 0 の小数は 0 を省いた形（$.15）にも当てる。
    小数の部分が 0 だけなら、有っても無くてもよい（$15 と $15.00）。通貨の記号が前にあれば、2 桁目の 0 も同じ
    （$2.5 と $2.50）。記号が無い 3.1 と 3.10 は、版の番号のことがあるので区別する。1 桁の 5.0 も、記号が無ければ、
    図の番号や個数の 5 には当てない。
    """
    if figure.count(".") >= 2:
        return re.escape(figure)
    whole, dot, frac = figure.replace(",", "").partition(".")
    if dot and len(whole) == 1 and not frac.strip("0"):
        return rf"(?:{whole}\.0+|(?<=[$€£¥]){whole})"
    if not frac.strip("0"):
        dot = ""
    groups = [whole[max(0, i - 3) : i] for i in range(len(whole), 0, -3)][::-1]
    head = "(?:0)?" if whole == "0" and dot else "[, \u00a0\u2009\u202f]?".join(groups)
    if not dot:
        return head + r"(?:\.0+)?"
    tail = re.escape(dot + frac)
    if len(frac) == 1:
        return head + tail + rf"(?:(?<=[$€£¥]{re.escape(whole + dot + frac)})0)?"
    if len(frac) == 2 and frac[1] == "0":
        return f"(?:{head}{tail}|(?<=[$€£¥]){head}{re.escape(dot + frac[0])})"
    return head + tail


def _number_pattern(token: str) -> re.Pattern[str]:
    """数値が本文にあるかを探す形を作る（claim_numbers の形を受ける）。

    「万」の付いた数値は、同じ数値に万が付いた形と、100 で割った million の形（7,600万 と 76 million）に当てる。
    前後に数字がつながるもの（12 に対する 12,800・2.5 に対する 2.55）には当てない。
    """
    if token.endswith("万"):
        figure = token[:-1]
        # normalize で小数の末尾の 0 を落とし、"f" で指数の形（1E+1）を避ける（1,000 万は 10 million）
        million = format((Decimal(figure.replace(",", "")) / 100).normalize(), "f")
        body = rf"(?:{_figure_pattern(figure)} ?万|{_figure_pattern(million)} ?(?:million|M\b))"
    else:
        body = _figure_pattern(token)
    return re.compile(rf"(?<!\d)(?<!\d[.,]){body}(?![.,]?\d)")


def stray_numbers(text: str, bodies: Iterable[str]) -> list[str]:
    """主張の本文の数値のうち、どの本文にも無いものを返す（ADR 0033）。

    Args:
        text: 主張の本文。
        bodies: 照らす本文（原文）。

    Returns:
        どの本文にも無い数値（claim_numbers の形）。出てきた順。
    """
    joined = "\n".join(map(unify, bodies))
    return [token for token in claim_numbers(text) if not _number_pattern(token).search(joined)]
