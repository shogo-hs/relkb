"""覚えた日で絞った一覧（search の since・until）の返事を組み立てる（ADR 0048）。"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from relkb.application.services.replies import flat, wrap
from relkb.domain.entities.records import KINDS, Claim, Entity
from relkb.i18n import tr

PAGE = 50
MAX_PAGE = 100
# 1 行に出す本文の長さ。全文は history か、言葉での検索で読む
_CLIP = 120
# 概要に並べる話題の数と、話題の説明の長さ
_TOPICS = 20
_DEFINITION = 60


@dataclass(frozen=True)
class RecentList:
    """絞り込んだあとの、覚えた日の一覧。"""

    # 覚えた日（使う人のタイムゾーンの日付）と主張。新しい順
    rows: Sequence[tuple[str, Claim]]
    # 最初の日と最後の日。None か空なら、その側は絞っていない
    since: str | None
    until: str | None
    # 閉じた主張も並べるか
    with_closed: bool
    # 期間には入るが、query に当たらずに外れた件数
    unmatched: int
    # 対象の番号と対象。話題ごとの件数に使う。query で絞ったときは None
    topics: Mapping[int, Entity] | None
    # query が話題の名前だったとき、その対象が付いておらず、本文に名前が出るだけの件数。ほかは None
    untagged: int | None


def render_recent(listed: RecentList, today: date, offset: int, limit: int) -> list[str]:
    """覚えた日で絞った一覧の 1 ページぶんの行を作る。

    Args:
        listed: 覚えた日の一覧。
        today: 今日。
        offset: 飛ばす件数。
        limit: 返す件数の上限。

    Returns:
        件数と種類ごとの内訳（どのページにも出す）、1 ページに収まらなければ話題ごとの件数（最初のページだけ）、
        主張の行、続きがあるかの知らせ。
    """
    rows = listed.rows
    page = rows[offset : offset + limit]
    end = offset + len(page)
    lines = [_total(listed, today)]
    if listed.untagged is not None:
        tagged = len(rows) - listed.untagged
        lines.append(
            tr(
                t"この話題の対象が付いた {tagged} 件と、付いていないが本文に名前が出る {listed.untagged} 件"
            )
        )
    if listed.topics is not None and not offset and end < len(rows):
        lines += _overview([claim for _, claim in rows], listed.topics)
    if page:
        lines.append(
            tr(
                t"新しい順に {offset + 1}〜{end} 件目。日付は覚えた日。要再確認などの印は、この一覧には付かない。",
                "見るには、日付を渡さずに言葉で search する。… で切れた本文の全文は history で読む",
            )
        )
        lines += wrap([_row(day, claim) for day, claim in page])
    elif rows:
        lines.append(tr("これより後は無い"))
    if listed.unmatched:
        lines.append(
            tr(t"この期間のほかの {listed.unmatched} 件は、query に当たらない（省くと全部出る）")
        )
    if page and end < len(rows):
        lines.append(
            tr(
                t"まだ {len(rows) - end} 件ある。全部を答えるなら、offset={end} で次を読む。",
                "絞るなら kind・scope・query を一緒に渡す",
            )
        )
    return lines


def _total(listed: RecentList, today: date) -> str:
    """期間と、全体の件数と、種類ごとの内訳の行を作る。

    Args:
        listed: 覚えた日の一覧。
        today: 今日。

    Returns:
        1 行。閉じた主張を除いたかどうかも分かる形で書く。
    """
    since = listed.since or tr("最初")
    until = listed.until or tr(t"今日（{today.isoformat()}）")
    kinds = Counter(claim.kind for _, claim in listed.rows)
    parts = tr("・").join(f"{tr(KINDS[kind])} {n}" for kind, n in kinds.most_common())
    total = len(listed.rows)
    line = (
        tr(t"{since} から {until} までに覚えた主張（閉じた物も含む）: 全部で {total} 件")
        if listed.with_closed
        else tr(t"{since} から {until} までに覚えた有効な主張: 全部で {total} 件")
    )
    return line + (tr(t"（{parts}）") if parts else "")


def _overview(claims: Sequence[Claim], topics: Mapping[int, Entity]) -> list[str]:
    """話題（対象）ごとの件数を、多い順に並べる。

    Args:
        claims: 一覧に入る主張の全部。
        topics: 対象の番号と対象。

    Returns:
        話題の行と、並べなかった話題・話題の無い主張の件数。足すと全体の件数になる形で書く。
    """
    counts = Counter(i for claim in claims for i in set(claim.about))
    if not counts:
        return [tr("どの主張にも話題（対象）が付いていないので、話題ごとの件数は出せない")]
    top = [i for i, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:_TOPICS]]
    shown = set(top)
    covered = sum(not shown.isdisjoint(claim.about) for claim in claims)
    bare = sum(not claim.about for claim in claims)
    others, other_claims = len(counts) - len(top), len(claims) - covered - bare
    lines = [
        tr(
            t"話題ごとの件数（多い順に {len(top)} 個。2 つ以上の話題に入る主張は、それぞれで数える）"
        ),
        *wrap([_topic_row(topics[i], counts[i]) for i in top]),
        tr(t"上の話題のどれかに入る主張: {covered} 件"),
    ]
    if others:
        lines.append(tr(t"ほかの {others} 個の話題だけに入る主張: {other_claims} 件"))
    if bare:
        lines.append(tr(t"話題の無い主張: {bare} 件"))
    lines.append(tr("1 つの話題の中身を読むには、同じ日付と一緒に、話題の名前を query に渡す"))
    return lines


def _topic_row(topic: Entity, count: int) -> str:
    """話題 1 つの行を作る。

    Args:
        topic: 話題（対象）。
        count: その話題に入る主張の件数。

    Returns:
        名前と件数。短い説明があれば添える。
    """
    about = flat(topic.definition)
    if len(about) > _DEFINITION:
        about = about[:_DEFINITION] + "…"
    return tr(t"- {flat(topic.name)}: {count} 件") + (f" — {about}" if about else "")


def _row(day: str, claim: Claim) -> str:
    """主張 1 件の行を作る。

    Args:
        day: 覚えた日。
        claim: 主張。

    Returns:
        id・覚えた日・種類・本文の先頭。正しくなった日が覚えた日と違えば添える。
    """
    text = flat(claim.text)
    if len(text) > _CLIP:
        text = text[:_CLIP] + "…"
    began = tr(t"（{claim.valid_from} から正しい）") if claim.valid_from != day else ""
    closed = tr("（閉じた）") if claim.closed_at is not None else ""
    return f"c{claim.id} {day} [{tr(KINDS[claim.kind])}] {text}{began}{closed}"
