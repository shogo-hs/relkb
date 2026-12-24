"""文書（まとめと原文）が守る決まりと、出所の `doc:d12` の読み方（ADR 0024）。"""

import functools
import html
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from decimal import Decimal
from urllib.parse import unquote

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
# まとめの本文に書かれた文書の番号（後ろに数字が続くものは別の番号なので当てない）
_MENTION = re.compile(r"doc:d([1-9][0-9]{0,8})(?![0-9])")
_SCHEME = re.compile(r"https?://")
# スキームを省いた URL（`example.com/a`・`example.com`）の始まりを、本文を逆順にして、`.` から読む形。前から読むと、
# 英数字の続くところごとに試すので遅い
_BARE_HOST = re.compile(r"\.(?<=[0-9a-z]\.)(?>[0-9a-z-]*[0-9a-z])(?!\.[0-9a-z])")
_NOT_LABEL = re.compile(r"[^0-9a-z-]")
# `%E6%9D%B1` の形の符号の続き
_PERCENT = re.compile(r"%[0-9a-fA-F]{2}(?:%[0-9a-fA-F]{2})*")
# Markdown で、記号の前に付ける `\`（`a\_b`）
_ESCAPE = re.compile(r"\\(?=[!-/:-@\[-`{-~])")
# HTML の文字参照（`&amp;`・`&#x27;`）。`;` の無いもの（`?a=1&copy=2`）は、URL の引数なので当てない。名前は長くても 32 字で、
# 数がとても長いと、戻すときに例外になる
_ENTITY = re.compile(r"&#?\w{1,32}+;")
_BEFORE_QUERY = re.compile(r"(?<!/)/++\?")
# 取得元と同じ字のすぐ後ろにあれば、別の（もっと長い）URL とみなすもの。英数字と、その前に挟まる記号。続くのが別の URL の
# 始まりか、文字参照（2 回書き換えた HTML には、1 回戻しても残る）なら、前の URL はそこで終わっている
_LONGER = re.compile(rf"(?:[/.?_-]|(?!{_ENTITY.pattern})&)*+(?!https?://)[0-9a-z]")
# 論文の番号。arXiv の今の形（`2401.00001`）と、2007 年までの形（`hep-th/9901001`・`math.DG/0211159`）の数字のところ。
# 前の字の決まりから書き始めると、長い本文で 5 倍ほど遅くなるので、数字を 1 つ読んでから確かめる
_PAPER = re.compile(r"[0-9](?:(?<![0-9]{2})[0-9]{3}\.[0-9]{4,5}|(?<=[a-z]/[0-9])[0-9]{6})(?![0-9])")
# 頭の `doc:` を忘れた出所（ファイルのパスや URL と取り違えないよう、`d` と数字だけのもの）
_BARE = re.compile(r"d[0-9]+")
MAX_TITLE = MAX_NAME
# 本文の大きさの上限（UTF-8 のバイト数）。1 回の要求の上限と同じ。書き換えたあとの本文にも当てる
MAX_BODY_BYTES = 1024 * 1024
# 本文と照合する引用の下限の字数（ADR 0025）。短い引用は、どの文書のどこにでも当たる。仮の値で、使って決める
MIN_QUOTE = 10
# サーバーが取れたとみなす本文の下限の字数（ADR 0026）。同意画面や機械よけのページは短い
MIN_CHARS = 200
# 変換サービスが、相手のエラーか機械よけの警告を付けたページの下限（どう数えて決めたかは ADR 0026）
MIN_WARNED_CHARS = 2_000
# 変換サービスの返りの、頭の欄（題・URL・警告）
_READER_HEAD = re.compile(r"Title:.*?\nMarkdown Content:", re.DOTALL)
_READER_WARNING = re.compile(r"^Warning: .*?(error \d+|CAPTCHA)", re.MULTILINE)
# Markdown のリンクと画像の、リンク先。`(` で止め、`](` の並ぶ長い本文でも時間を伸ばさない（括弧を含む URL は外さない）
_LINK_TARGET = re.compile(r"\]\([^()]*\)")
# 本文と比べるときに見分けない字（ADR 0025）。空白の仲間のうち改行でないもの（U+00A0・U+2009・U+3000 など）と、
# 幅の無い書式文字（U+00AD・U+061C・U+200B〜U+200F・向きの指定・U+2060〜U+2064・U+FEFF）
_BLANK = r"[^\S\n]"
_HIDDEN = "[\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
# 前の字とまとまって 1 字になる字のうち、分類が印（M）でないもの。ハングルの字母、タイ・ラオ・キラト・ライの各文字の
# 母音、半角の濁点、絵文字の肌の色
_JOINING = re.compile(
    r"[\u0e33\u0eb3\u1161-\u1175\u11a8-\u11c2\U00016d67\U00016d68\uff9e\uff9f\U0001f3fb-\U0001f3ff]"
)
# 絵文字や漢字の見た目を選ぶだけの、見えない字（異体字セレクタ）。分類は印だが、字の一部とは数えない
_SELECTOR = re.compile("[\ufe00-\ufe0f\U000e0100-\U000e01ef]")
# 合字（PDF から取り出した本文に多い）をばらの字に、向きや長さだけが違う引用符とダッシュを ' と " と - に直す表。英語の
# ページは曲がった引用符が普通で、エージェントは ' と " と - に直して写す
_PLAIN = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl"} | {
    char: group[0] for group in ("'‘’ʼ", '"“”', "-‐‑‒–—―−") for char in group[1:]
}
_FANCY = re.compile(f"[{''.join(_PLAIN)}]")


def reader_warnings(text: str) -> list[str]:
    """変換サービスの返りの頭の欄から、相手のエラーと機械よけの警告を読む（ADR 0026）。

    変換サービスは、相手がエラーを返しても自分は 200 で返し、頭の欄に警告の行を書く。

    Args:
        text: 変換サービスの返り。

    Returns:
        警告ごとに `error 403` か `CAPTCHA`。警告か頭の欄が無ければ空。
    """
    head = _READER_HEAD.match(text)
    return _READER_WARNING.findall(head[0]) if head else []


def reader_missed(text: str) -> bool:
    """変換サービスの返りが、ページの本文でない（エラーページ・機械よけ・空）かを返す（ADR 0026）。

    取ったときと、置いてある原文を見るときの両方で使う。決まりを変えると、置いてある原文の扱いも変わる。

    Args:
        text: 変換サービスの返り。

    Returns:
        全体が MIN_CHARS 字に届かないか、相手が 404・410 を返したか、頭の欄とリンク先を除いた中身が下限（警告が
        あれば MIN_WARNED_CHARS 字、無ければ MIN_CHARS 字）に届かなければ真。警告の無い短い JSON は、それで
        全部なので偽。
    """
    if len(text.strip()) < MIN_CHARS:
        return True
    head = _READER_HEAD.match(text)
    if head is None:
        return False
    content = text[head.end() :].strip()
    size = len(_LINK_TARGET.sub("]", content))
    if warnings := reader_warnings(text):
        gone = not {"error 404", "error 410"}.isdisjoint(warnings)
        return gone or size < MIN_WARNED_CHARS
    return size < MIN_CHARS and not _is_json(content)


def _is_json(text: str) -> bool:
    """JSON のオブジェクトか配列として読めるかを返す。

    Args:
        text: 本文。

    Returns:
        読めれば真。数や文字列だけのものと、入れ子が深すぎて読めないものは偽。
    """
    try:
        return isinstance(json.loads(text), (dict, list))
    except ValueError, RecursionError:
        return False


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
    """まとめなどの文に `doc:d<番号>` で書かれた文書の番号を返す（消してよいかを決めるのに使う。ADR 0038）。

    read_doc が受ける番号と同じく、全角半角と大文字小文字をそろえて読む（`ＤＯＣ：Ｄ１２` も `DOC:D12` も d12）。

    Args:
        body: まとめの題と本文か、URL でない出所。

    Returns:
        番号。`doc:d12` の後ろに数字が続くもの（`doc:d1234567890`）は当てない。
    """
    return {int(match[1]) for match in _MENTION.finditer(normalize_name(body))}


def url_finder(origins: Iterable[str]) -> Callable[[str], set[str]]:
    """原文の取得元のうち、まとめなどの文に URL か論文の番号で書かれているものを探す関数を作る（ADR 0038）。

    本文だけを見ても、どこまでが URL かは決められない（すぐ後ろに、地の文や Markdown の記号が続く）ので、取得元の
    ほうを本文に当てる。書かれているのに見落とすと原文が消えるので、別の URL と言い切れない書き方は、書かれている
    ほうに数える。論文は番号だけで書くことが多いので、取得元の URL に入っている番号も当てる。

    Args:
        origins: 取得元。URL でないものは探さない（「議事録」など、ふつうの言葉と見分けがつかない）。

    Returns:
        文を渡すと、書かれている取得元を、渡されたときの形で返す関数。
    """
    known: defaultdict[str, set[str]] = defaultdict(set)
    # 本文に当ててみる長さ。ホスト名の最初の部分（`docs.example.com` の `docs`）ごとに分けて、試す数を減らす
    sizes: defaultdict[str, set[int]] = defaultdict(set)
    papers: defaultdict[str, set[str]] = defaultdict(set)
    for origin in filter(is_url, origins):
        url = _url_form(clean_origin(origin)).partition("://")[2].removeprefix("www.")
        known[url].add(origin)
        sizes[_first_label(url)].add(len(url))
        for number in _PAPER.findall(url):
            papers[number].add(origin)

    def find(body: str) -> set[str]:
        found: set[str] = set()
        # 見えない字は、URL の中に混ざったのか、URL の終わりに置いたのかを決められないので、両方で読む
        for text in map(_url_form, {body, re.sub(_HIDDEN, "", body)}):
            for number in papers.keys() & _PAPER.findall(text):
                found |= papers[number]
            starts = {match.end() for match in _SCHEME.finditer(text)}
            starts |= {len(text) - match.end() for match in _BARE_HOST.finditer(text[::-1])}
            # `www.` の有無は見分けない。取得元からは落としてある
            for start in {at + 4 if text.startswith("www.", at) else at for at in starts}:
                for end in (start + size for size in sizes.get(_first_label(text, start), ())):
                    url = text[start:end]
                    # ASCII でない字を含む URL は、続く英数字も地の文かもしれない（`…/東京2026年に見た`）
                    if url in known and not (url.isascii() and _LONGER.match(text, end)):
                        found |= known[url]
        return found

    return find


def _first_label(text: str, start: int = 0) -> str:
    """ホスト名の、最初の `.` までの部分を返す。長くても 63 字までなので、その先は見ない。

    Args:
        text: ホスト名から始まる URL か、それを含む本文。
        start: ホスト名の始まり。

    Returns:
        英数字とハイフンの続き。ホスト名が ASCII でなければ空。
    """
    return _NOT_LABEL.split(text[start : start + 64], 1)[0]


def _url_form(text: str) -> str:
    """同じページの URL の書き方の違いを落とす。取得元とまとめの本文の両方にかけて比べる。

    Args:
        text: 取得元か、まとめの本文。

    Returns:
        Markdown で記号の前に付ける字・HTML の文字参照・`%E6` の形の符号・Unicode の正規形・大文字小文字・`?` の前の
        `/` をそろえたもの。
    """
    plain = _ENTITY.sub(lambda match: html.unescape(match[0]), _ESCAPE.sub("", text))
    # unquote に全部を渡すと、符号の無い長い本文でも、作り直すのに時間がかかる
    plain = _PERCENT.sub(lambda match: unquote(match[0]), plain)
    return _BEFORE_QUERY.sub("?", unify(plain, "NFC").casefold())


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


def _joins(char: str) -> bool:
    """前の字とまとまって 1 字に見える字（重ねる印など）かを返す。"""
    if unicodedata.category(char)[0] == "M":
        return not _SELECTOR.match(char)
    return bool(_JOINING.match(char))


@functools.cache
def _letters() -> re.Pattern[str]:
    """本文を字のまとまりに分ける形を作る。

    組に入るのは、そろえても 1 字のままの字の続き（まとめて数えるため）。ほかは、幅の無い書式文字の続きか、空白の仲間の
    続きか 1 字と、それに付く印。まとまりごとにそろえてつなぐと、全体をそろえたものと同じになる。
    """
    joining = "".join(filter(_joins, map(chr, range(0x300, 0x10000))))
    # U+10000 以上の字を 1 つの表に混ぜると、re は表を引かずに順に比べるので、分けて置く（1 字あたり 10 倍遅くなる）
    far = "\U00010000-\U0010ffff"
    far_joining = "".join(filter(_joins, map(chr, range(0x10000, 0x20000))))
    mark = f"(?:[{joining}]|(?=[{far}])[{far_joining}])"
    longer = "".join(
        char
        for char in map(chr, range(0x300, 0x10000))
        if len(unicodedata.normalize("NFC", _PLAIN.get(char, char))) > 1
    )
    return re.compile(
        rf"([^\s{_HIDDEN[1:-1]}{joining}{longer}{far}]+)(?!{_HIDDEN}|{mark})"
        rf"|{_HIDDEN}++|(?:{_BLANK}(?:{_HIDDEN}*+{_BLANK})*+|.)(?:{_HIDDEN}*+{mark})*+",
        re.DOTALL,
    )


def _fold(text: str) -> str:
    """見分けのつかない字どうしが同じになる形にそろえる（ADR 0025）。時間は長さに比例する。"""
    if not text.isascii():
        text = _FANCY.sub(lambda char: _PLAIN[char[0]], re.sub(_HIDDEN, "", text))
        text = unify(text, "NFC")
    # 普通の空白 1 つだけの所は、そのままでよいので当てない（ほとんどの空白がこれで、当てると遅い）
    return re.sub(rf"[^\S\n ]{_BLANK}*| {_BLANK}+", " ", text)


# 引用は、同じものを 1 行ずつに当てることがあるので、直前の 1 つだけ覚えておく
_key = functools.lru_cache(maxsize=1)(_fold)


def _hidden_head(text: str) -> int:
    """頭に続く、幅の無い書式文字の数を返す。"""
    return len(text) - len(re.sub(rf"\A{_HIDDEN}+", "", text))


def alike(text: str, other: str) -> bool:
    """2 つの文字列が、見分けのつかない字の違いを除いて同じかを返す（比べ方は locate）。"""
    return _fold(text) == _fold(other)


def locate(text: str, needle: str) -> tuple[int, int] | None:
    """探す文字列が本文の中にある最初の範囲を、見分けのつかない字の違いを許して返す（ADR 0025）。

    エージェントは、本文の U+00A0 を普通の空白と見分けて書き写せない。そこで、空白の仲間（改行を除く）の続きは
    どれも 1 つの空白と同じとみなし、幅の無い書式文字は needle と text の両方で飛ばす。向きや長さだけが違う引用符と
    ダッシュ（’ と '・— と -）、合字とばらの字（ﬁ と fi）、Unicode の NFC で同じになる字（1 字の é と、e に印を重ねた
    2 字の é など）も同じとみなす。ほかの字（改行を含む）は 1 字ずつ同じであること。

    Args:
        text: 探す先（本文か、本文の 1 行）。
        needle: 探す文字列（エージェントが書いた引用・find・old）。

    Returns:
        当たった範囲の始まりと終わり（text の中の字の位置）。無ければ None。合字の途中や、重ねる印の手前で始まるか
        終わるときは、その字を丸ごと含む（範囲が needle と同じかは alike で確かめる）。needle が幅の無い書式文字だけ
        なら、そのままの一致で探す（飛ばすと空になり、どこにでも当たるため）。
    """
    return next(locate_all(text, needle), None)


def locate_all(text: str, needle: str) -> Iterator[tuple[int, int]]:
    """探す文字列が本文の中にある範囲を、頭から順に、重ならないように全部返す（比べ方と範囲の端は locate）。

    本文の走査は 1 回で済ませる。当たりごとに残りへ当て直すと、本文の長さ×当たりの数の時間がかかる。

    Args:
        text: 探す先（本文か、本文の 1 行）。
        needle: 探す文字列。

    Yields:
        当たった範囲の始まりと終わり。
    """
    key = _fold(needle)
    if not key:
        yield from (hit.span() for hit in re.finditer(re.escape(needle), text))
        return
    folded = _fold(text)
    found = folded.find(key)
    # needle の端にある幅の無い字が、本文にもそのままあれば範囲に入れる（本文から写した old の一部だけを替えないように）
    head, tail = needle[: _hidden_head(needle)], needle[len(needle) - _hidden_head(needle[::-1]) :]
    # そろえた字数を頭から足していき、当たった所を元の位置に戻す
    first = last = seen = 0
    for letter in _letters().finditer(text):
        start, end = letter.span()
        # 組は取り出さない（取り出すたびに、字の続きを丸ごと写す）
        run = letter.lastindex is not None
        width = end - start if run else 1 if letter[0] in " \n" else len(_fold(letter[0]))
        while found >= 0:
            if seen <= found:
                first = start + found - seen if run else start
            beyond = seen + width - found - len(key)
            if beyond < 0:
                break
            # 前の当たりに入れた字までは広げない
            begin = first - len(head) if text.endswith(head, last, first) else first
            last = end - beyond if run else end
            last += len(tail) if text.startswith(tail, last) else 0
            yield begin, last
            found = folded.find(key, found + len(key) if run else seen + width)
        if found < 0:
            return
        seen += width


def is_repeated(text: str, needle: str) -> bool:
    """探す文字列が本文の 2 か所以上にあるかを返す（比べ方は locate）。重なる所も、合字の途中に当たる所も数える。"""
    key = _fold(needle)
    text, key = (_fold(text), key) if key else (text, needle)
    found = text.find(key)
    return found >= 0 and text.find(key, found + 1) >= 0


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
    key = _key(quote)
    if not key:
        return quote in body
    # そのままで当たり、両端が字の切れ目なら、本文をそろえずに済む（本文の全体をそろえるのは遅い）
    at = body.find(quote)
    end = at + len(quote)
    edges = quote[0] + body[end : end + 1]
    whole = at >= 0 and not any(_joins(char) or re.match(_HIDDEN, char) for char in edges)
    found = (
        whole
        or key in _fold(body)
        or (not new and "\t" in body and key in _fold(body.replace("\t", "")))
    )
    # 先に見ると、長い引用を 1 行ずつに当てるとき、行ごとに引用の長さの時間がかかる
    return found and "\n" not in key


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
