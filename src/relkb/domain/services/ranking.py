"""似ている度合いと、順位の足し合わせ。"""

import functools
import sys
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence

from relkb.domain.services.tokenize import query_tokens
from relkb.domain.value_objects.names import normalize_name

# 順位の足し合わせ（RRF）の定数。公式文書が示す値
_RRF_K = 60
# 問いの語のこの割合以上を含む主張を「当たり」にする（ADR 0023）
MIN_MATCH = 0.5


def dice(left: str, right: str) -> float:
    """2 つの名前の、文字 2 つの組の重なり（Dice 係数）を返す。

    Args:
        left: 比べる文。
        right: 比べる相手の文。

    Returns:
        共通する組の数 × 2 ÷ 両方の組の数の合計。0〜1 で、1 が同じ。空白は無視する。
    """
    a, b = _pairs(left), _pairs(right)
    if not a or not b:
        return float(squash(left) == squash(right))
    return 2 * len(a & b) / (len(a) + len(b))


@functools.lru_cache(maxsize=20_000)
def compared(text: str) -> tuple[str, tuple[str, ...]]:
    """主張の本文を、同じか・似ているかを比べる形にする。

    1 件覚えるたびに、同じ範囲の有効な主張の全部と比べるので、本文ごとに 1 回だけ作って覚えておく。同じ語は
    1 つの文字列を使い回して、覚えておく分を小さくする。

    Args:
        text: 主張の本文。

    Returns:
        `squash` の結果と、`query_tokens` の結果。
    """
    return squash(text), tuple(map(sys.intern, query_tokens(text)))


def word_dice(left: set[str], right: Collection[str]) -> float:
    """2 つの文の、語の重なり（Dice 係数）を返す。同じことを言う主張かを見分けるのに使う。

    語は `query_tokens` の区切り（日本語などは 2 文字の組、英数字は 1 語）。文字 2 つの組（`dice`）で比べると、
    英語は文字の種類が少ないので、長い文どうしは無関係でも似ていることになる。

    Args:
        left: 比べる文の語。
        right: 比べる相手の文の語（同じ語は 1 つだけ）。

    Returns:
        共通する語の数 × 2 ÷ 両方の語の数の合計。0〜1 で、1 が同じ。どちらも空なら 0。
    """
    total = len(left) + len(right)
    return 2 * len(left.intersection(right)) / total if total else 0.0


def split_by_match(
    ids: Sequence[int], rates: Mapping[int, float], sure: Collection[int]
) -> tuple[list[int], list[int]]:
    """主張を、当たりとそれ以外に分ける（ADR 0023）。どちらの中も渡された順のまま。

    Args:
        ids: 主張の id（問いに合う順）。
        rates: 主張の id から、問いの語のうちその主張に入っている割合。
        sure: 割合によらず当たりにする主張の id（問いが出所の場所と一致した主張）。

    Returns:
        当たり（割合が MIN_MATCH 以上か、sure に入る）の id と、それ以外の id。
    """
    hits: list[int] = []
    rest: list[int] = []
    for claim in ids:
        (hits if claim in sure or rates[claim] >= MIN_MATCH else rest).append(claim)
    return hits, rest


def fuse(*rankings: Sequence[int]) -> list[int]:
    """いくつかの順位のリストを、1 ÷（60 ＋ 順位）の合計で 1 つに並べ直す（RRF）。

    Args:
        *rankings: 上から順に並んだ id のリスト（全文検索とベクトル検索の結果）。

    Returns:
        合計の大きい順の id。同点は id の小さい順（relate は同点の並びを決めていないため）。
    """
    scores: defaultdict[int, float] = defaultdict(float)
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] += 1 / (_RRF_K + rank)
    return sorted(scores, key=lambda item: (-scores[item], item))


def name_likeness(left: str, right: str) -> float:
    """2 つの名前の似ている度合いを返す。名寄せの候補を選ぶのに使う。

    Args:
        left: 比べる名前。
        right: 比べる相手の名前。

    Returns:
        記号と空白を落とすと一致するなら 1。ほかは Dice 係数。「C++」と「C#」は 1 になるが、
        候補として見せるだけで、同じ対象にはしない。
    """
    bare = _bare(left)
    return 1.0 if bare and bare == _bare(right) else dice(left, right)


def squash(text: str) -> str:
    """全角半角と大文字小文字をそろえ、空白を全部落とす。

    Args:
        text: 元の文。

    Returns:
        空白の無い文字列。同じ本文かどうかは、この結果で比べる。
    """
    return "".join(normalize_name(text).split())


def _pairs(text: str) -> set[str]:
    """文に出てくる、隣り合う 2 文字の組を集める。

    Args:
        text: 元の文。

    Returns:
        2 文字の組の集まり。
    """
    squashed = squash(text)
    return {squashed[i : i + 2] for i in range(len(squashed) - 1)}


def _bare(text: str) -> str:
    """全角半角と大文字小文字をそろえ、文字と数字のほか（記号と空白）を落とす。

    Args:
        text: 元の文。

    Returns:
        文字と数字だけの文字列。
    """
    return "".join(char for char in normalize_name(text) if char.isalnum())
