"""主張をそのまま信じてよいかの手がかりを、読むときに計算する（ADR 0009）。

確かめた日も期限も保存しない。出所を足せば確かめた日が進み、期限も一緒に動く。
"""

from collections.abc import Callable, Iterable, Sequence, Set
from dataclasses import dataclass
from datetime import date, timedelta

from relkb.domain.entities.records import Claim

_PERSON = "person:"

# 見つけた主張（閉じた根拠・要再確認の根拠・根拠にしている主張）の id と、そこへたどり着くのに通った、
# 起点から見た 1 段目の主張の id（1 段目そのものなら None）
type Reached = tuple[int, int | None]


@dataclass(frozen=True)
class StaleBases:
    """根拠のつながりで見つけた、そのまま頼れない主張。"""

    closed: list[Reached]
    overdue: list[Reached]


def stale_bases(
    claim: Claim,
    fetch: Callable[[Sequence[int]], Sequence[Claim]],
    overdue: Callable[[Claim], bool],
) -> StaleBases:
    """根拠のつながりを何段でもたどり、閉じた主張と、要再確認の主張を返す（ADR 0035）。

    閉じた主張の先はたどらない。見直しはその閉じた主張から始まるので、さらに先の閉じた主張まで並べても、
    どこから見直せばよいかがぼやけるだけになる。要再確認の主張は有効なので、その先もたどる
    （止めると、さらに先の閉じた主張を見落とす）。確かめていない根拠を、確かめたものとして扱わない。

    Args:
        claim: 起点の主張。
        fetch: 主張を id で読む口。無い id は飛ばしてよい。
        overdue: 有効な主張が再確認の期限を過ぎているかを返す口。

    Returns:
        閉じた主張と要再確認の主張を、それぞれ 1 件 1 組で。近い段から、同じ段の中は根拠を持った順。
    """
    return _walk([basis.claim for basis in claim.based_on], {claim.id}, fetch, overdue)


def stale_claims(
    ids: Sequence[int],
    fetch: Callable[[Sequence[int]], Sequence[Claim]],
    overdue: Callable[[Claim], bool],
) -> StaleBases:
    """主張の id の列（手順の根拠など）から始めて、閉じた主張と要再確認の主張を返す（#68）。

    stale_bases と同じくたどるが、列の主張そのものも判定する（1 段目は経由なし）。

    Args:
        ids: 起点にする主張の id。
        fetch: 主張を id で読む口。無い id は飛ばしてよい。
        overdue: 有効な主張が再確認の期限を過ぎているかを返す口。

    Returns:
        stale_bases と同じ形。
    """
    return _walk(list(ids), set(), fetch, overdue)


def _walk(
    start: Sequence[int],
    seen: set[int],
    fetch: Callable[[Sequence[int]], Sequence[Claim]],
    overdue: Callable[[Claim], bool],
) -> StaleBases:
    """根拠のつながりを、start の id から 1 段ずつたどる。

    Args:
        start: 1 段目の主張の id。
        seen: たどらない主張の id（起点の主張）。
        fetch: 主張を id で読む口。
        overdue: 有効な主張が再確認の期限を過ぎているかを返す口。

    Returns:
        閉じた主張と要再確認の主張。
    """
    closed: dict[int, int | None] = {}
    late: dict[int, int | None] = {}
    seen = set(seen)
    frontier: list[Reached] = [(i, None) for i in start]
    while frontier := [(i, via) for i, via in frontier if i not in seen]:
        known = {c.id: c for c in fetch(list(dict.fromkeys(i for i, _ in frontier)))}
        step: list[Reached] = []
        for claim_id, via in frontier:
            if claim_id in seen:
                continue
            # 見つからない id も覚えて、別の経路から届いても読み直さない
            seen.add(claim_id)
            if claim_id not in known:
                continue
            base = known[claim_id]
            if base.closed_at is not None:
                closed[claim_id] = via
                continue
            if overdue(base):
                late[claim_id] = via
            first = claim_id if via is None else via
            step += [(basis.claim, first) for basis in base.based_on]
        frontier = step
    return StaleBases(list(closed.items()), list(late.items()))


def all_dependents(claim_id: int, dependents: Callable[[int], Sequence[int]]) -> list[Reached]:
    """ある主張を根拠にしている有効な主張を、何段でもたどって返す（ADR 0035）。

    Args:
        claim_id: 根拠の側の主張の id。
        dependents: ある主張を直接根拠にしている、有効な主張の id を返す口。

    Returns:
        有効な主張ごとに 1 組。2 段目より先は、通った 1 段目の主張の id を添える。近い段から並ぶ。
    """
    found: dict[int, int | None] = {}
    frontier: list[Reached] = [(d, None) for d in dependents(claim_id)]
    while frontier:
        step: list[Reached] = []
        for dependent, via in frontier:
            if dependent == claim_id or dependent in found:
                continue
            found[dependent] = via
            first = dependent if via is None else via
            step += [(d, first) for d in dependents(dependent)]
        frontier = step
    return list(found.items())


def confirmed_on(claim: Claim, notes: Set[int]) -> str:
    """主張を最後に確かめた日を返す。

    まとめ（エージェントが書いた文書）への引用は数えない（ADR 0025）。まとめを引用するだけで、
    原文を読み直さずに確かめた日を進められないようにする。出所がまとめだけの主張は、まとめごとに最初に引いた日で
    数え、その中で最も新しい日を返す。実測のまとめのように、まとめ自体が最初の記録になる場合があるので数えるが、
    同じまとめを引き直しても、今の実物を確かめたことにはならないので進めない（#70）。新しく測り直して別のまとめに
    書けば進む。

    Args:
        claim: 主張。
        notes: まとめである出所の id。

    Returns:
        出所を読んだ日・言われた日のうち、最も新しい日。
    """
    counted = [cite.at for cite in claim.cites if cite.source not in notes]
    if counted:
        return max(counted)
    first: dict[int, str] = {}
    for cite in claim.cites:
        first[cite.source] = min(first.get(cite.source, cite.at), cite.at)
    return max(first.values())


def recheck_due(claim: Claim, notes: Set[int]) -> str | None:
    """再確認の期限を返す。

    Args:
        claim: 主張。
        notes: まとめである出所の id（確かめた日に数えない）。

    Returns:
        確かめた日 ＋ 再確認の間隔。間隔を持たない主張は None。
    """
    if claim.recheck_days is None:
        return None
    due = date.fromisoformat(confirmed_on(claim, notes)) + timedelta(days=claim.recheck_days)
    return due.isoformat()


def is_overdue(claim: Claim, today: date, notes: Set[int]) -> bool:
    """今日が、再確認の期限を過ぎているかを返す。

    Args:
        claim: 主張。
        today: 今日。
        notes: まとめである出所の id（確かめた日に数えない）。

    Returns:
        期限の日を過ぎていれば真。期限の当日は偽。間隔を持たない主張は偽。
    """
    due = recheck_due(claim, notes)
    return due is not None and today.isoformat() > due


def lacks_person(kind: str, locators: Iterable[str]) -> bool:
    """決定か教訓なのに、人を出所に持たないかを返す。

    決定と教訓は人が言ったことのはずなので、Web や資料だけを出所にしたものは、
    エージェントが自分で決めた・思い込んだものかもしれない。

    Args:
        kind: 主張の種類。
        locators: 主張の出所の場所。

    Returns:
        決定か教訓で、`person:<名前>` の出所が 1 つも無ければ真。名前の無い `person:` は数えない。
    """
    if kind not in ("decision", "lesson"):
        return False
    return not any(
        locator.casefold().startswith(_PERSON) and locator[len(_PERSON) :].strip()
        for locator in locators
    )
