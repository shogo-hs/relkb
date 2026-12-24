"""履歴を見る。主張 1 件の詳しい中身と置き換えの経緯、または対象 1 件とその主張の一覧を返す。"""

import re
from collections.abc import Sequence, Set
from datetime import tzinfo

from relkb.application.services.checks import record_rejection
from relkb.application.services.quotes import Texts
from relkb.application.services.replies import (
    Caller,
    Clock,
    Reply,
    definition,
    flat,
    headline,
    local_now,
    newest_first,
    period,
    wrap,
    zone_of,
)
from relkb.domain.entities.records import Claim, NewCall
from relkb.domain.services.freshness import confirmed_on, recheck_due
from relkb.domain.services.rules import Rejected, refuse, shown
from relkb.domain.value_objects.dates import to_stamp
from relkb.domain.value_objects.names import normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocReader
from relkb.ports.outbound.store import Store

MAX_ABOUT = 30
# 主張 1 件に並べる出所の数。recheck のたびに出所が増えるので、長く使う主張ほど返事が伸びる
MAX_SOURCES = 10
_ID = re.compile(r"([ce])([1-9][0-9]{0,8})")


class ShowHistory:
    """「履歴を見る」のユースケース。"""

    def __init__(self, store: Store, docs: DocReader, clock: Clock = local_now) -> None:
        """使う保存先と文書の置き場を受け取る。

        Args:
            store: 保存先。
            docs: 文書の置き場。まとめへの引用を確かめた日に数えないために、出所の種類を見る。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._clock = clock

    def __call__(self, caller: Caller, item_id: str) -> Reply:
        """主張か対象の 1 件を、経緯と一緒に返す。呼び出しと、返した主張を記録する。

        Args:
            caller: 呼んだ相手。
            item_id: 主張の id（`c12`）か、対象の id（`e3`）。

        Returns:
            主張なら詳しい中身と置き換えの経緯。対象なら定義と、その対象についての主張。
            id の形が違うときと、その id のものが無いときは拒否。
        """
        stamp = to_stamp(self._clock())

        def call(outcome: str) -> NewCall:
            # どの id を見ようとしたかを、探した言葉の欄に残す
            return NewCall(caller.client, "history", stamp, item_id, outcome)

        try:
            match = _ID.fullmatch(normalize_name(item_id))
            if match is None:
                raise refuse(
                    "bad_value",
                    tr(
                        t"id は、主張なら c12、対象なら e3 の形で渡す（受け取った値: {shown(item_id)}）"
                    ),
                )
            number = int(match[2])
            content, returned = self._claim(number) if match[1] == "c" else self._entity(number)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        self._store.log_call(call("ok"), returned)
        return Reply(ok=True, text="\n".join(wrap(content)))

    def _claim(self, claim_id: int) -> tuple[list[str], list[int]]:
        """主張 1 件の詳しい中身と経緯を作る。

        Args:
            claim_id: 主張の id。

        Returns:
            返事の行と、本文を返した主張の id（その主張・根拠・置き換えの経緯）。消した主張なら、消した日時と
            理由の 1 行だけ（本文は残していない）で、返した主張は無い。

        Raises:
            Rejected: その id の主張が無く、消した痕跡も無いとき（not_found）。
        """
        found = self._store.claims([claim_id])
        if not found:
            return _purged(self._store, claim_id), []
        claim = found[0]
        entities = {entity.id: entity for entity in self._store.entities()}
        locators = self._store.locators([cite.source for cite in claim.cites])
        bases = {basis.id: basis for basis in self._store.claims([b.claim for b in claim.based_on])}
        chain = self._store.claims(self._store.lineage(claim_id))

        notes = Texts(self._docs).notes(locators)
        lines = [headline(claim), "   " + " / ".join(_facts(claim, notes, zone_of(self._clock)))]
        if claim.closed_at is not None:
            lines.append(
                tr(t"   閉じた日時 {claim.closed_at} / 理由: {flat(claim.close_reason or '')}")
            )
        if claim.about:
            names = tr("、").join(tr(t"{entities[i].name}（e{i}）") for i in claim.about)
            lines.append(tr(t"   対象: {names}"))
        cites = newest_first(claim.cites)
        lines += [
            tr(t"   出所: {flat(locators[cite.source])} 「{flat(cite.quote)}」（{cite.at}）")
            for cite in cites[:MAX_SOURCES]
        ]
        if len(cites) > MAX_SOURCES:
            lines.append(tr(t"   出所: ほか {len(cites) - MAX_SOURCES} 件"))
        lines += [
            tr(
                t"   根拠: {headline(bases[basis.claim])}",
                t"{tr('（閉じた）') if bases[basis.claim].closed_at is not None else ''}",
                t" → 何に効いたか: {flat(basis.effect)}",
            )
            for basis in claim.based_on
        ]
        dependents = self._store.dependents(claim_id)
        if dependents:
            listed = tr("、").join(f"c{dependent}" for dependent in dependents)
            lines.append(tr(t"   これを根拠にしている主張: {listed}"))
        if len(chain) > 1:
            lines += self._chain_lines(chain)
        returned = dict.fromkeys([claim_id, *bases, *(version.id for version in chain)])
        return lines, list(returned)

    def _chain_lines(self, chain: Sequence[Claim]) -> list[str]:
        """置き換えの経緯の行を作る。長くて切れた側には、続きの読み方を付ける。

        付けないと、出ている分で全部なのか、切られたのかを区別できない。

        Args:
            chain: 返す経緯。新しい順。

        Returns:
            見出し、新しい方の続きの知らせ、1 件 1 行の経緯、古い方の続きの知らせ。
        """
        lines = [tr("   置き換えの経緯（新しい順）:")]
        newest = self._store.lineage(chain[0].id)[0]
        if newest != chain[0].id:
            lines.append(tr(t"     これより新しい版がある（history c{newest}）"))
        zone = zone_of(self._clock)
        lines += [f"     {_timeline(version, zone)}" for version in chain]
        if chain[-1].supersedes is not None:
            lines.append(tr(t"     これより古い版がある（history c{chain[-1].supersedes}）"))
        return lines

    def _entity(self, entity_id: int) -> tuple[list[str], list[int]]:
        """対象 1 件の定義と、その対象についての主張の一覧を作る。

        Args:
            entity_id: 対象の id。

        Returns:
            返事の行と、返した主張の id。

        Raises:
            Rejected: その id の対象が無いとき（not_found）。
        """
        zone = zone_of(self._clock)
        found = [entity for entity in self._store.entities() if entity.id == entity_id]
        if not found:
            raise refuse("not_found", tr(t"e{entity_id} という対象は無い"))
        # 「まだある」かを知るために、返す分より 1 件多く取る
        ids = self._store.claims_about(entity_id, MAX_ABOUT + 1)
        claims = self._store.claims(ids[:MAX_ABOUT])
        more = len(ids) > MAX_ABOUT
        # 上限で切ったときに「30 件」と書くと、全部で 30 件に読める
        count = tr(t"{MAX_ABOUT} 件より多い") if more else tr(t"{len(claims)} 件")
        lines = [
            definition(found[0]),
            tr(t"この対象についての主張（閉じたものも含む。新しい順）: {count}"),
            *(f"  {_timeline(claim, zone)}" for claim in claims),
        ]
        if more:
            lines.append(
                tr(
                    t"  新しい {MAX_ABOUT} 件だけを出した。ほかは search に対象の名前を渡して探す",
                    "（閉じたものも探すなら include_closed=true も渡す）",
                )
            )
        return lines, ids[:MAX_ABOUT]


def _purged(store: Store, claim_id: int) -> list[str]:
    """消した主張の痕跡を、1 行にする（ADR 0038）。

    Args:
        store: 保存先。
        claim_id: 主張の id。

    Returns:
        `c12 は 2026-12-20T07:00:00Z に取り消した（理由: …、提案 x3）` の 1 行。

    Raises:
        Rejected: その id の痕跡も無いとき（not_found）。
    """
    gone = [t for t in store.tombstones() if t.kind == "claim" and t.id == claim_id]
    if not gone:
        raise refuse("not_found", tr(t"c{claim_id} という主張は無い"))
    proposal = "" if gone[0].proposal is None else tr(t"、提案 x{gone[0].proposal}")
    return [
        tr(t"c{claim_id} は {gone[0].at} に取り消した（理由: {flat(gone[0].reason)}{proposal}）")
    ]


def _facts(claim: Claim, notes: Set[int], zone: tzinfo | None) -> list[str]:
    """主張の日付・範囲・再確認の間隔を並べる。

    Args:
        claim: 主張。
        notes: まとめである出所の id（確かめた日に数えない）。
        zone: 時計のタイムゾーン（記録した日と valid_from を比べる）。

    Returns:
        正しい期間・知った日時・範囲と、有効な主張なら再確認（間隔・確かめた日・次の期限）。
    """
    facts = [
        tr(t"正しい期間 {period(claim, zone)}"),
        tr(t"知った日時 {claim.recorded_at}"),
        tr(t"範囲 {flat(claim.scope)}"),
    ]
    if claim.closed_at is not None:
        # 閉じた主張は確かめ直さないので、期限を出さない
        return facts
    if claim.recheck_days is None:
        facts.append(tr("再確認の期限なし"))
    else:
        facts.append(
            tr(
                t"再確認 {claim.recheck_days} 日ごと",
                t"（確かめた日 {confirmed_on(claim, notes)}、次の期限 {recheck_due(claim, notes)}）",
            )
        )
    return facts


def _timeline(claim: Claim, zone: tzinfo | None) -> str:
    """主張を、正しかった期間つきの 1 行で書く。

    Args:
        claim: 主張。
        zone: 時計のタイムゾーン（記録した日と valid_from を比べる）。

    Returns:
        `c1 2026-11-12〜2026-11-20 本文（閉じた 日時。理由: …）` の形。有効な主張には、閉じた日時と理由は付かない。
    """
    line = f"c{claim.id} {period(claim, zone)} {flat(claim.text)}"
    if claim.closed_at is None:
        return line
    return tr(t"{line}（閉じた {claim.closed_at}。理由: {flat(claim.close_reason or '')}）")
