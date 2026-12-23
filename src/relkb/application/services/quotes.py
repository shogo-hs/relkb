"""引用を、サーバーにある文書の本文と照合する（ADR 0025）。

照合するのは、`doc:d12` と URL の出所。URL の出所は、取得元にその URL を持つ原文がサーバーに無ければ断る。
人の発言・コマンドの出力・ファイルのパスは照合しない。
"""

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import tzinfo
from itertools import chain, islice

from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import Claim, NewCitation
from relkb.domain.services.documents import (
    MIN_QUOTE,
    doc_locator,
    doc_number,
    quote_in,
    reader_missed,
    stray_numbers,
)
from relkb.domain.services.rules import Problem, Rejected, shown
from relkb.domain.value_objects.dates import stamp_day
from relkb.domain.value_objects.names import clean_line, is_url
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocReader

OFF = "引用が今の文書に無い"
GIVEN = "原文は渡された本文"
NUMBERS = "数値が原文に無い"
NUMBERS_ADVICE = (
    "（出所に挙げていない資料の値なら、その資料を fetch_doc で取り recheck で出所に足す。"
    "誤りなら remember の replaces。原文から計算した値・書き方が違うだけの値なら、そのままでよい）"
)
OLD_NUMBERS = "数値が旧版の原文にしか無い"
OLD_NUMBERS_ADVICE = (
    "（過去の値・版についての主張なら、そのままでよい。今の値の主張なら、最新の原文を read_doc で読み、"
    "変わっていれば remember の replaces）"
)


class Texts:
    """1 回の計算の中で、同じ文書の本文を 1 度しか読まないための口。"""

    def __init__(self, docs: DocReader) -> None:
        """文書の置き場を受け取る。

        Args:
            docs: 文書の置き場。
        """
        self._docs = docs
        self._bodies: dict[int, str | None] = {}

    def meta(self, number: int) -> DocMeta | None:
        """文書の欄を返す。

        Args:
            number: 文書の番号。

        Returns:
            欄。無ければ None。
        """
        return self._docs.meta(number)

    def body(self, number: int) -> str | None:
        """文書の本文を返す。2 回目からは、1 回目に読んだものを返す。

        Args:
            number: 文書の番号。

        Returns:
            本文。本文が無ければ None。
        """
        if number not in self._bodies:
            self._bodies[number] = self._docs.body(number)
        return self._bodies[number]

    def missed(self, number: int) -> bool:
        """変換サービスが返したエラーページなど、本文の取れていない原文かを返す（ADR 0026）。

        文書の欄には書かず、読むたびに本文から決める。

        Args:
            number: 文書の番号。

        Returns:
            取れていなければ真。本文が読めなければ、取れていたかもしれないので偽。
        """
        meta = self.meta(number)
        if meta is None or meta.via != "reader":
            return False
        body = self.body(number)
        return body is not None and reader_missed(body)

    def originals(self, locator: str) -> Iterator[int]:
        """URL の出所の原文の番号を、新しい順に 1 つずつ返す。

        取れていない原文かは本文を読んで決めるので、旧版の要らない呼び手には読ませない。

        Args:
            locator: そろえた出所の場所。

        Returns:
            その URL を取得元に持つ原文の番号。取れていない原文（missed）は数えない。URL でない出所（ファイルの
            パスなど）は空。
        """
        numbers = self._docs.by_origin(locator) if is_url(locator) else []
        return (n for n in numbers if not self.missed(n))

    def notes(self, locators: Mapping[int, str]) -> frozenset[int]:
        """出所のうち、確かめた日に数えない文書の id を返す（まとめと、欄の読めない文書）。

        数えるのは、欄が読めて種類が原文の文書だけ。まとめを引用するだけで、原文を読み直さずに確かめた日を
        進められないようにする。消えた・1 行目が壊れた文書も、まとめだったかもしれないので数えない。

        Args:
            locators: 出所の id から場所への対応。

        Returns:
            `doc:d12` の形で、欄が読めないか種類がまとめのものの id。
        """
        return frozenset(
            source
            for source, locator in locators.items()
            if (number := doc_number(locator)) is not None
            and ((meta := self.meta(number)) is None or meta.kind != "source")
        )


def newest_quotes(claim: Claim) -> dict[int, list[str]]:
    """出所ごとに、日付が最も新しい日の引用を全部返す。

    同じ日の引用が 2 本あれば両方を返す（どちらか 1 本だけを見ると、外れた 1 本を見落とす）。

    Args:
        claim: 主張。

    Returns:
        出所の id から引用への対応。
    """
    by_source: defaultdict[int, list[str]] = defaultdict(list)
    newest: dict[int, str] = {}
    for cite in sorted(claim.cites, key=lambda cite: cite.at, reverse=True):
        if newest.setdefault(cite.source, cite.at) == cite.at:
            by_source[cite.source].append(cite.quote)
    return dict(by_source)


def doc_warnings(texts: Texts, claim: Claim, locators: Mapping[int, str]) -> list[tuple[str, str]]:
    """主張の、文書に関わる印を返す（ADR 0025）。

    「引用が今の文書に無い」は、出所ごとに日付が最も新しい日の引用を全部見て、1 本でも今の本文
    （`doc:d12` はその本文、URL は最も新しい原文の本文）に無いか、本文が無いときに付く。
    「原文は渡された本文」は、URL の原文がどれもエージェントの渡した本文（via=given）のときに付く。
    原文の無い URL と、文書でない出所には付けない。
    「数値が原文に無い」は、本文の数値が出所の原文のどれにも無いときに付く（ADR 0033。stray_in_originals）。
    「数値が旧版の原文にしか無い」は、URL の最も新しい原文には無く、旧版にだけあるときに付く（#71）。

    Args:
        texts: 文書の本文を読む口。
        claim: 有効な主張。
        locators: 出所の id から場所への対応。

    Returns:
        印の名前と、当てはまる出所の場所か数値（読点でつなぐ）の組。「引用が今の文書に無い」「原文は渡された本文」
        「数値が原文に無い」「数値が旧版の原文にしか無い」の順。
    """
    off, given = [], []
    for source, quotes in newest_quotes(claim).items():
        locator = locators[source]
        number = doc_number(locator)
        if number is None:
            originals = texts.originals(locator)
            number = next(originals, None)
            if number is None:
                continue
            metas = map(texts.meta, chain([number], originals))
            if all(meta is not None and meta.via == "given" for meta in metas):
                given.append(locator)
        body = texts.body(number)
        if body is None or not all(quote_in(body, quote) for quote in quotes):
            off.append(locator)
    found = []
    if off:
        found.append((OFF, tr("、").join(" ".join(locator.splitlines()) for locator in off)))
    if given:
        found.append((GIVEN, tr("、").join(given)))
    stray, old = stray_in_originals(
        texts, claim.text, [locators[cite.source] for cite in claim.cites]
    )
    if stray:
        found.append((NUMBERS, tr("、").join(stray)))
    if old:
        found.append((OLD_NUMBERS, tr("、").join(old)))
    return found


def stray_in_originals(
    texts: Texts, text: str, locators: Iterable[str]
) -> tuple[list[str], list[str]]:
    """主張の本文の数値のうち、出所の最新の原文に無いものを、旧版にあるかで分けて返す（ADR 0033）。

    照らすのは、URL の出所の原文と、`doc:d12` のうち原文のもの。まとめ・人の発言・コマンドの出力・
    ファイルのパスは照らさない（まとめはエージェントが書いたもので、根拠にならない）。まず URL ごとの最も新しい
    原文と `doc:d12` の原文で照らし、無かった数値があるときだけ URL の旧版を読んで照らす（#71）。最も新しい
    原文（URL の最新版か `doc:d12` の原文）の本文を読めないものがあれば、そこに無いとは言えないので、どちらも
    知らせない（読めないことは「引用が今の文書に無い」で知らせる）。

    Args:
        texts: 文書の本文を読む口。
        text: 主張の本文。
        locators: そろえた出所の場所。

    Returns:
        どの原文にも無い数値と、旧版の原文にしか無い数値の組。照らせる原文が 1 つも無ければ両方空。
    """
    newest: list[int] = []
    older: list[Iterator[int]] = []
    for locator in dict.fromkeys(locators):
        number = doc_number(locator)
        if number is None:
            originals = texts.originals(locator)
            newest += islice(originals, 1)
            older.append(originals)
        elif (meta := texts.meta(number)) is not None and meta.kind == "source":
            newest.append(number)
    latest = [texts.body(n) for n in dict.fromkeys(newest)]
    readable = [body for body in latest if body is not None]
    if not latest or len(readable) < len(latest):
        return [], []
    missing = stray_numbers(text, readable)
    if not missing:
        return [], []
    rest = dict.fromkeys(chain.from_iterable(older))
    old = [body for n in rest if (body := texts.body(n)) is not None]
    nowhere = stray_numbers(text, [*readable, *old]) if old else missing
    return nowhere, [n for n in missing if n not in nowhere]


def check_quotes(docs: DocReader, cites: Sequence[NewCitation], zone: tzinfo | None) -> None:
    """引用が、サーバーにある文書の本文にあるかを確かめる（remember と recheck。取り込みには当てない）。

    `doc:d12` の引用は、その文書の今の本文の 1 行の中にあること。URL の引用は、その URL の原文があり、どれかの原文の
    1 行の中にあり、引用を含む原文のうち、サーバーが中身を確かめた日（機械のタイムゾーンの日付）が
    引用の日付以降のものがあること。どちらも 10 字以上にする。

    Args:
        docs: 文書の置き場。
        cites: そろえたあとの出所。`doc:d12` の文書があることは、先に確かめておく。
        zone: 「今日」を数えるタイムゾーン（確かめた日をこのタイムゾーンの日付にする）。

    Raises:
        Rejected: 合わない引用があるとき（no_original・quote_not_found・stale_original）。合わない出所を全部挙げる。
    """
    texts = Texts(docs)
    problems: list[Problem] = []
    for cite in cites:
        problem = _check_one(texts, cite, zone)
        if problem is not None:
            problems.append(problem)
    if problems:
        raise Rejected(list(dict.fromkeys(problems)))


def _check_one(texts: Texts, cite: NewCitation, zone: tzinfo | None) -> Problem | None:
    """出所 1 つの引用を照合する。

    Args:
        texts: 文書の本文を読む口。
        cite: 出所。
        zone: 確かめた日を数えるタイムゾーン。

    Returns:
        合わなければ不備。合うか、照合しない出所なら None。
    """
    number = doc_number(cite.locator)
    numbers = [number] if number is not None else list(texts.originals(cite.locator))
    where = shown(" ".join(cite.locator.splitlines()))
    if not numbers:
        if not is_url(cite.locator):
            return None
        return Problem(
            "no_original",
            tr(
                t"{where} の原文がサーバーに無い。先に fetch_doc でその URL を取得してから呼び直す。",
                "サーバーが取れないページは、本文を別の手段で手に入れて fetch_doc の given に渡す",
            ),
        )
    # 照合では空白の続きと見えない字を見分けないので、字数もそろえてから数える（見えない字で下限を満たさせない）
    if len(clean_line(cite.quote)) < MIN_QUOTE:
        return Problem(
            "quote_not_found",
            tr(
                t"{where} の引用は、続く空白を 1 字と数え、見えない字を除いて {MIN_QUOTE} 字以上にする",
                "（短い引用は、本文のどこにでも当たる）",
            ),
        )
    containing = [
        n
        for n in numbers
        if (body := texts.body(n)) is not None and quote_in(body, cite.quote, new=True)
    ]
    if not containing:
        what = (
            tr("今の本文")
            if number is not None
            else tr(t"原文（{tr('、').join(map(doc_locator, numbers))}）")
        )
        return Problem(
            "quote_not_found",
            tr(
                t"{where} の{what}のどの 1 行にも、その引用が無い（本文が無いときも）。read_doc で読み直し、",
                "1 行の中から原文のままの引用で呼び直す",
            ),
        )
    if number is not None:
        return None
    days = [stamp_day(meta.updated_at, zone) for n in containing if (meta := texts.meta(n))]
    if any(day is not None and day >= cite.at for day in days):
        return None
    return Problem(
        "stale_original",
        tr(
            t"{where} の引用を含む原文（{tr('、').join(map(doc_locator, containing))}）は、サーバーが中身を確かめた日が",
            t"引用の日付（{cite.at}）より前。原文を fetch_doc の refresh で取り直してから呼び直す。昔読んだことを記録したいなら、",
            "at に読んだ日を渡す",
        ),
    )
