"""本文と問いを、全文検索の語に区切る（ADR 0006）。"""

import functools
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from itertools import pairwise

from relkb.domain.entities.records import Entity, NewEntity
from relkb.domain.value_objects.names import normalize_name, unify

# 英数字をつなぐ記号は、決まった英数字の並びに置き換えて 1 語にする（`1.2.0` で `1.0.1` に当たらないように）
_JOINERS = {".": "qdq", "-": "qhq", "_": "quq", "+": "qpq", "#": "qsq", "/": "qlq"}
# 空白で語を分ける文字（英数字と、ラテン・ギリシャ・キリル・ヘブライ・アラビアなどの字）の 1 字。
# 1 字ごとに先読みで記号を外すと 2 倍以上遅いので、記号を除いた字を並べておく
_LETTER = f"[0-9a-z{''.join(char for char in map(chr, range(0xDF, 0x800)) if char.isalnum())}]"
# word: その文字の語。記号は、字の間にあるものと、末尾の + と #（c++・c#）だけを語に入れる
#       （文末の . や / まで入れると、`1.2.0.` と書かれた本文が `1.2.0` で当たらなくなる）
# run:  ほかの文字のひと続き（日本語など、空白で語を分けないもの）
_SEGMENT = re.compile(
    rf"(?P<word>{_LETTER}+(?:[.\-_+#/]+{_LETTER}+)*[+#]*)|(?P<run>[^\W_0-9a-z\u00df-\u07ff]+)"
)
_PART = re.compile(rf"{_LETTER}+")
# head: URL の頭（`https://`）と、文書の番号の頭（`doc:d12` の `doc:`）。後ろに字が続かなければ、ふつうの語として扱う
_HEADED = re.compile(r"(?P<head>(?:git\+)?https?://|doc:(?=d\d))?" + _SEGMENT.pattern)
# origin: 問いでだけ見る、出所の頭（人・流したコマンドと、番号の続く論文）。人の名前の前の空白は、あっても同じ出所に
# なるので頭に含める。ほかは、間に空白があれば、ふつうの語として扱う
_ASKED = re.compile(
    r"(?P<origin>person:\W*|command:[^\w\s]*|arxiv:(?=(?:[a-z.-]+/)?\d))?"
    rf"(?:{_HEADED.pattern})"
)
# 索引でも問いでも落とす、版の頭の v。数が 2 つだけの版（v0.5）は、小数（0.5 秒）と見分けがつかないので落とさない
_LONG_VERSION = re.compile(rf"(?<!{_LETTER})v(?=\d+\.\d+\.\d)")
# 索引に足す、語の中の版（`tool-1.2.3` の `1.2.3`・`v0.5` の `0.5`）。数が 2 つだけなら、v の付いたものだけを版とみなす。
# 前か後ろに字が続くもの（`rev1.2.3.4`・`3.14.0rc2`）は、途中で切らずに外す
_VERSIONS = re.compile(
    rf"(?<!{_LETTER})(?<!\d\.)(?:v|(?=\d+\.\d+\.\d))(\d+(?:\.\d+)++)(?!{_LETTER})"
)
# 大文字と小文字（全角も）。大文字の境は、大文字小文字をそろえる前の字で見つける
_UPPER, _LOWER = (
    "".join(filter(case, map(chr, [*range(0x800), *range(0xFF21, 0xFF5B)])))
    for case in (str.isupper, str.islower)
)
_CASED = re.compile(rf"[\d{_UPPER}{_LOWER}]+")
# 大文字でつないだ語の境（`NotesApp` の s と A の間、`MCPServer` の P と S の間）。`APIs` の I の前では分けない
_HUMP = re.compile(rf"(?<=[\d{_LOWER}])(?=[{_UPPER}])|(?<=[{_UPPER}])(?=[{_UPPER}][{_LOWER}]{{2}})")
# 字に付くアクセント（é・ü・й の印）。日本語の濁点はこの範囲に無い
_ACCENTS = re.compile(r"[\u0300-\u036f]")
# 問いから外す、英語のよくある語（冠詞・前置詞・代名詞・助動詞・疑問詞）。どの主張にも出てくるので、当たりの割合を乱す
_STOP = frozenset(
    [
        "a",
        "an",
        "the",
        "of",
        "to",
        "in",
        "on",
        "at",
        "by",
        "for",
        "from",
        "with",
        "into",
        "over",
        "under",
        "and",
        "or",
        "but",
        "if",
        "so",
        "as",
        "than",
        "then",
        "that",
        "this",
        "these",
        "those",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "am",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "can",
        "could",
        "will",
        "would",
        "shall",
        "should",
        "may",
        "might",
        "must",
        "i",
        "me",
        "my",
        "we",
        "us",
        "our",
        "you",
        "your",
        "he",
        "she",
        "it",
        "its",
        "they",
        "them",
        "their",
        "there",
        "here",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "when",
        "where",
        "why",
        "how",
        "not",
        "no",
        "s",
        "t",
    ]
)
# 英語の語尾。上から試し、最初に当てはまったものを 1 回だけ落とす。-ate の動詞は、-ation の名詞とそろえる
_TAILS = (
    ("ations", ""), ("ation", ""), ("ates", ""), ("ated", ""), ("ating", ""), ("ate", ""), ("ies", "y"), ("ied", "y"), ("ings", ""), ("ing", ""),
    ("ions", ""), ("ion", ""), ("ed", ""), ("es", ""), ("s", ""), ("e", ""),
)  # fmt: skip
_VOWEL = re.compile(r"[aeiouy]")
# 語尾の決まりから外れる、技術の文書によく出る語
_ODD = {"used": "use", "using": "use", "embed": "embed"}
# 語尾の前で l を重ねる動詞（controlled）。ほかの -ll は、もとから重なっている（installed）
_ONE_L = frozenset({"cancel", "control", "label", "model", "signal", "travel"})


def index_tokens(text: str) -> list[str]:
    """索引に入れる語を返す。細かい語と粗い語の両方を入れる。

    Args:
        text: 主張の本文や、対象の名前。

    Returns:
        日本語などは 1 文字ずつと 2 文字ずつ、英数字の語はそのまま、
        記号でつながった英数字は部品と、つないだ 1 語（中の名前と版も 1 語ずつ）。
        URL と文書の番号には、それを書いた印の 1 語も足す。
    """
    tokens: list[str] = []
    for match in _HEADED.finditer(_folded(text)):
        run, word, head = match["run"], match["word"], match["head"]
        if head:
            tokens += [*index_tokens(head), _cited(word)]
        if run:
            tokens += [*run, *_pairs(run)]
        elif _PART.fullmatch(word):
            tokens.append(word)
        else:
            tokens += [*_PART.findall(word), *_names(word)]
    return tokens


def _plain(word: str) -> str:
    """書く人によって付いたり付かなかったりするもの（版の頭の v と、末尾の `.git`）を落とす。

    Args:
        word: 英数字と、それをつなぐ記号。

    Returns:
        落とした形。どちらも無ければ元のまま。
    """
    return _LONG_VERSION.sub("", word).removesuffix(".git")


def _page(word: str) -> str:
    """`#` から後ろ（ページの中の見出しや、Issue の番号）と頭の `www.` も落とし、ページや名前だけにする。

    Args:
        word: 英数字と、それをつなぐ記号。

    Returns:
        落とした形。どれも無ければ元のまま。
    """
    return _plain(word.partition("#")[0].rstrip("/")).removeprefix("www.")


def _cited(word: str) -> str:
    """その URL や文書の番号を書いた印の 1 語を作る。書き方の違い（`_page` が落とすもの）では変わらない。

    Args:
        word: 頭（`https://`・`doc:`）を除いた URL か、文書の番号。URL が `?` や `:` で切れるなら、その前まで。

    Returns:
        ふつうの本文には出てこない 1 語。
    """
    return "qcq" + _joined(_page(word))


def _names(word: str) -> list[str]:
    """記号でつながった語の中の、それだけでも探される名前と版を、つないだ 1 語にして返す。

    Args:
        word: 記号でつながった英数字。

    Returns:
        全体と、`/` で区切った一部（`acme/notes-app` の `notes-app`）、隣り合う 2 つの続き
        （`github.com/acme/notes` の `acme/notes`）。後ろに `#12` などがあれば、外したものも同じように分ける。
        ほかに、語の中の版（`tool-v1.2.3` の `1.2.3`）。記号の無いものは、部品と同じなので入れない。
    """
    names: list[str] = []
    for whole in (_plain(word), _page(word)):
        pieces = [match["word"] for match in _SEGMENT.finditer(whole.replace("/", " "))]
        names += [whole, *pieces, *map("/".join, pairwise(pieces))]
    names += _VERSIONS.findall(_plain(word))
    return [_joined(name) for name in dict.fromkeys(names) if not _PART.fullmatch(name)]


def query_tokens(text: str) -> list[str]:
    """2 つの文の近さ（`word_dice`）を測る語を返す。粗い語だけを使う。

    Args:
        text: 比べる文。

    Returns:
        日本語などは 2 文字ずつ（1 文字だけなら 1 文字）、英数字はつないだ 1 語。
        同じ語は 1 つにまとめる。文字も数字も無ければ空。
    """
    tokens: list[str] = []
    for match in _SEGMENT.finditer(_folded(text)):
        run, word = match["run"], match["word"]
        tokens += (_pairs(run) or [run]) if run else [_joined(word)]
    return list(dict.fromkeys(tokens))


def search_terms(text: str, *, parts: bool = False) -> list[str]:
    """探すための語を返す。`query_tokens` と同じ粗い語から、よくある語を外し、書き方と語形をそろえる。

    Args:
        text: 探す言葉。
        parts: 真なら、記号でつながった語（`gpt-5.2`）を部品に分ける。URL と、出所の頭に続く語は、
            つないだ 1 語も残す。

    Returns:
        語形をそろえた語。同じ語は 1 つにまとめる。よくある語しか無い問いでは、外さずに使う。
        URL と文書の番号は、頭（`https`・`doc`）を外し、それを書いた印の 1 語を足す（`parts` が真なら足さない）。
        ほかの出所の頭（`person`・`command`・`arxiv`）は、ほかの語が 1 つしか無いときと、`parts` が真のときに外す。
    """
    origins: list[str] = []
    tokens: list[str] = []
    for match in _ASKED.finditer(_folded(text)):
        run, word, head, origin = match["run"], match["word"], match["head"], match["origin"]
        origins += _PART.findall(origin or "")
        if run:
            tokens += _pairs(run) or [run]
        elif parts:
            tokens += [_joined(word)] if origin else []
            tokens += _url_parts(word) if head else _PART.findall(word)
        else:
            # 頭（https）はどの URL にもあり、数えるとそれだけで半分に届くので、その URL を書いた印に替える
            tokens += [_cited(word), _joined(_plain(word))] if head else [_joined(_plain(word))]
    kept = [token for token in tokens if token not in _STOP] or tokens
    terms = list(dict.fromkeys(map(stem, kept)))
    # ほかの語が 1 つだけだと、頭（person）だけで半分に届いて当たりになる
    return terms if parts or len(terms) < 2 else list(dict.fromkeys([*origins, *terms]))


def camel_names(terms: Sequence[str], texts: Iterable[str]) -> dict[str, list[str]]:
    """大文字でつないだ名前（`NotesApp`）のうち、大文字の境で分けると問いの語が出てくるものを、文から拾う。

    分けた部品を索引に入れると、`git` の問いに GitHub の主張が全部当たるので、当たりの無い問いでだけ拾う。

    Args:
        terms: 問いの語（`search_terms` の結果）。
        texts: 名前を拾う文。合う名前のありえない問いでは読まない。

    Returns:
        問いの語から、その語を部品に持つ名前（索引に入れる語の形）への対応。問いが 1 語なら部品の 1 つ、
        2 語以上なら隣り合う 2 語の並びが合うものだけを入れる（`notes app` に AppBoard は当たらない）。
    """
    cut: Callable[[Iterable[str]], Iterable[tuple[str, ...]]] = pairwise if len(terms) > 1 else zip
    # 1 字の部品（`LaTeX` の X）は名前の切れ端なので、1 字だけの問いには当てない
    wanted = {run for run in cut(terms) if all(map(_PART.fullmatch, run)) and len("".join(run)) > 1}
    found: dict[str, list[str]] = {}
    for name in dict.fromkeys(_CASED.findall("\n".join(texts))) if wanted else ():
        if _HUMP.search(name):
            runs = wanted.intersection(cut(search_terms(_HUMP.sub(" ", name))))
            for term in {term for run in runs for term in run}:
                found.setdefault(term, []).append(stem(_folded(name)))
    return found


def stem(word: str) -> str:
    """英字だけの語の、複数形・過去形・-ing・-ation などの語尾を落とす（configure と configuration が当たるように）。

    辞書は使わないので、別の語が同じ形になることもある。索引と問いに同じ形で当てるので、当たりが少し
    広がるだけで、語そのもので探して見つからなくなることは無い。2 回当てると形が変わるので、1 回だけ使う。

    Args:
        word: 区切った語。

    Returns:
        語尾を落とした語。3 字以下の語・英字だけでない語・落とすと短すぎるか、よくある語になる語は元のまま。
    """
    if word in _ODD:
        return _ODD[word]
    if len(word) < 4 or not (word.isascii() and word.isalpha()):
        return word
    if word.endswith(("ss", "eed", "us", "is")):
        return word
    for tail, put in _TAILS:
        base = word.removesuffix(tail) + put
        if not word.endswith(tail) or len(base) < 3 or base in _STOP or not _VOWEL.search(base):
            continue
        # repeated・floating の at は語尾ではない（create と creation も、creat にそろう）
        if tail.startswith("at") and base[-1] in "eo":
            continue
        doubled = len(base) > 3 and base[-1] == base[-2] and base[-1] not in "lsz"
        if (tail in ("ing", "ings", "ed") and doubled) or base[:-1] in _ONE_L:
            return base[:-1]
        return base
    return word


def _url_parts(url: str) -> list[str]:
    """URL を、探し直すときの語に分ける。

    どの URL にもある部品（ホスト名の `www` と最後の `com`）と、末尾の `.git` は外す。つないだ 1 語は、
    そのまま書いた主張が無いときに探し直すので当たらないが、数に入れておく。部品のちょうど半分
    （`https://github.com/acme` の `github`）しか重ならない主張を、当たりにしないため。

    Args:
        url: `https://` を除いた URL。

    Returns:
        つないだ 1 語と、部品の語。
    """
    host, _, path = url.removeprefix("www.").removesuffix(".git").partition("/")
    # 点の無いホスト名（`localhost`）は、外すと名前が残らない
    names = host.rpartition(".")[0] or host
    return [_joined(url), *_PART.findall(names), *_PART.findall(path)]


def claim_index(text: str, about: Iterable[Entity | NewEntity]) -> str:
    """主張の、全文検索用のコピーを、本文と対象の名前・別名から作る。

    覚えるとき・別名を足して作り直すとき・取り込むときに、同じ作り方にする。

    Args:
        text: 主張の本文。
        about: 主張の対象。既にある対象は、足す別名を足したあとの形。

    Returns:
        索引に入れる語を空白でつないだもの。
    """
    names = [
        name
        for entity in about
        for name in (
            (entity.name, *entity.aliases) if isinstance(entity, Entity) else (entity.name,)
        )
    ]
    return index_text(text, names)


def index_text(text: str, names: Iterable[str]) -> str:
    """主張の、全文検索用のコピーを作る。

    Args:
        text: 主張の本文。
        names: その主張の対象の名前と別名。本文に名前が出てこない主張も、名前で探せるようにする。

    Returns:
        索引に入れる語を空白でつないだもの。
    """
    return " ".join(token for part in (text, *names) for token in index_tokens(part))


def _folded(text: str) -> str:
    """全角半角と大文字小文字をそろえ、アクセントを落とす（`modèle` と `modele` を同じ語にする）。

    Args:
        text: 本文か問い。

    Returns:
        そろえた文字列。日本語の濁点とハングルは変わらない。
    """
    name = normalize_name(text)
    # 日本語の濁点まで分けて戻すのは遅いので、落とす印が無ければ分けない
    if _accented().search(name):
        name = _ACCENTS.sub("", unify(name, "NFD"))
    return unify(name, "NFC")


@functools.cache
def _accented() -> re.Pattern[str]:
    """分けるとアクセントが出てくる字（é・ü・й など）と、アクセントの印に当たる形を作る。"""
    chars = (
        char
        for char in map(chr, range(0x1F000))
        if _ACCENTS.search(unicodedata.normalize("NFD", char))
    )
    return re.compile(f"[{''.join(chars)}]")


def _pairs(run: str) -> list[str]:
    """ひと続きを、隣り合う 2 文字ずつに区切る。

    Args:
        run: 英数字以外の文字のひと続き。

    Returns:
        2 文字の組。1 文字しか無ければ空。
    """
    return [run[i : i + 2] for i in range(len(run) - 1)]


def _joined(word: str) -> str:
    """記号を決まった英数字の並びに置き換えて、1 語にする。

    Args:
        word: 英数字と、それをつなぐ記号。

    Returns:
        英数字だけの 1 語。記号が無ければ元のまま。
    """
    return "".join(_JOINERS.get(char, char) for char in word)
