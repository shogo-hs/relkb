"""見直しの一覧（search の needs_review）の返事を組み立てる（ADR 0045）。"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from relkb.application.services.replies import flat, headline, wrap
from relkb.domain.entities.records import Claim
from relkb.domain.services.freshness import Reached
from relkb.i18n import tr


@dataclass(frozen=True)
class ReviewList:
    """絞り込んだあとの、見直しの一覧。"""

    # 見直しが要る主張と、その閉じた根拠
    changed: Sequence[tuple[Claim, Sequence[Reached]]]
    # 理由の事実がつながっていない決定
    unlinked: Sequence[Claim]
    # つながっていないが、書いたあとに再確認したので並べない決定の件数
    settled: int
    # query・scope・kind で外れた件数
    left_out: int


def render_review(
    rows: ReviewList,
    claims: Mapping[int, Claim],
    now: Callable[[int], Claim | None],
    offset: int,
    limit: int,
) -> list[str]:
    """見直しの一覧の 1 ページぶんの行を作る。

    件数は、どのページでも最初に両方出す。続きを読まなくても、調べられない決定が残っていると分かるようにする。

    Args:
        rows: 見直しの一覧。
        claims: 主張の id から主張への対応。
        now: 閉じた主張の id から、置き換えた先の有効な主張を返す口。無ければ None。
        offset: 飛ばす件数。
        limit: 返す件数の上限。

    Returns:
        件数、見直しが要る主張（変わった前提と今の事実つき）、理由の事実がつながっていない決定、
        並べなかった物の件数、続きがあるかの知らせ。
    """
    changed = rows.changed[offset : offset + limit]
    start = max(0, offset - len(rows.changed))
    unlinked = rows.unlinked[start : start + limit - len(changed)]
    total, end = len(rows.changed) + len(rows.unlinked), offset + len(changed) + len(unlinked)
    lines = [
        tr(t"見直しが要る主張（前提にした主張が閉じた）: 全部で {len(rows.changed)} 件"),
        tr(
            t"要確認の決定（理由の事実がつながっておらず、前提が変わったかを調べられない）: 全部で {len(rows.unlinked)} 件"
        ),
    ]
    if end > offset:
        lines.append(tr(t"ここに出すのは、合わせて {total} 件のうち {offset + 1}〜{end} 件目"))
    elif total:
        lines.append(tr("これより後は無い"))
    if changed:
        lines.append(
            tr(
                "見直しが要る主張。中身を直すなら remember の replaces（based_on に今の事実をつなぐ）、",
                "今のままでよいと確かめたら recheck。どちらかをすると、この一覧から消える",
            )
        )
        lines += wrap(
            [line for claim, closed in changed for line in _changed(claim, closed, claims, now)]
        )
    if unlinked:
        lines.append(
            tr(
                "要確認の決定。前提が変わっていないとは言えないので、人に答えるときは、名前（多ければ件数）を挙げて要確認と伝える。",
                "理由の事実を search で確かめ、つなぐなら remember の replaces と based_on、",
                "今のままでよいなら recheck",
            )
        )
        lines += wrap([headline(claim) for claim in unlinked])
    if rows.settled:
        lines.append(
            tr(
                t"ほかに、理由の事実はつながっていないが、書いたあとに recheck した決定が {rows.settled} 件ある",
                "（そのあと前提が変わっても、ここには出ない）",
            )
        )
    if rows.left_out:
        lines.append(
            tr(
                t"ほかに {rows.left_out} 件が、query・scope・kind に合わずに外れた（省くと全部出る）"
            )
        )
    if end < total and end > offset:
        lines.append(
            tr(t"続きがある（offset={end} で次を読む）")
            if end < len(rows.changed)
            else tr(
                t"続きがある。残りは要確認の決定だけ（offset={end} で次を読む。絞るなら query・scope）"
            )
        )
    return lines


def _changed(
    claim: Claim,
    closed: Sequence[Reached],
    claims: Mapping[int, Claim],
    now: Callable[[int], Claim | None],
) -> list[str]:
    """見直しが要る主張 1 件の行を作る。

    Args:
        claim: 見直しが要る主張。
        closed: その閉じた根拠。
        claims: 主張の id から主張への対応。
        now: 閉じた主張の id から、置き換えた先の有効な主張を返す口。無ければ None。

    Returns:
        主張の行と、閉じた根拠ごとに、前提だった主張と今の主張の行。
    """
    lines = [headline(claim)]
    for claim_id, via in closed:
        old, new = claims[claim_id], now(claim_id)
        through = "" if via is None else tr(t"（c{via} 経由）")
        lines.append(tr(t"   前提だった{through}: {headline(old)}"))
        lines.append(
            tr(t"   今は: {headline(new)}")
            if new is not None
            else tr(t"   今は: 置き換えた主張は無い（閉じた理由: {flat(old.close_reason or '')}）")
        )
    return lines
