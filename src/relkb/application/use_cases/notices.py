"""MCP Events で知らせる出来事を、保存先から読む（Issue #15、ADR 0037）。

出来事は保存しない。購読者が取りに来るたびに、主張の今の状態から計算する（ADR 0009 と同じ考え方）。
知らせるのは日付・主張の id・件数だけで、本文は history で読ませる。
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from relkb.application.services.quotes import Texts
from relkb.application.services.replies import Clock, local_now, zone_of
from relkb.domain.services.freshness import all_dependents, recheck_due
from relkb.domain.value_objects.dates import to_stamp
from relkb.ports.outbound.doc_store import DocReader
from relkb.ports.outbound.store import Store

# 1 件の出来事に載せる主張の id の数。あふれた分は件数だけを知らせる
MAX_IDS = 20


@dataclass(frozen=True)
class OverdueDay:
    """ある日に、初めて要再確認になった主張。"""

    day: str
    claims: list[int]
    total: int


@dataclass(frozen=True)
class ClosedBasis:
    """閉じた主張と、それを何段かで根拠にしている有効な主張。"""

    closed: int
    at: str
    dependents: list[int]
    total: int


class Notices:
    """知らせる出来事を読む。読むだけで、何も書かない。"""

    def __init__(self, store: Store, docs: DocReader, clock: Clock = local_now) -> None:
        """使う保存先を受け取る。

        Args:
            store: 主張の保存先。
            docs: 文書の置き場。期限を数えるとき、まとめの出所を見分けるのに使う。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._clock = clock

    def today(self) -> str:
        """今日（機械のタイムゾーンの日付）を返す。

        Returns:
            `2026-12-20` の形。
        """
        return self._clock().date().isoformat()

    def overdue_between(self, after: str, until: str) -> list[OverdueDay]:
        """指定した日の翌日から until までの各日に、初めて要再確認の印が付いた有効な主張を返す。

        印が付くのは期限の翌日（期限の当日は付かない）なので、その日に合わせる。

        Args:
            after: この日より後だけを見る（`YYYY-MM-DD`）。
            until: この日までを見る。

        Returns:
            主張のある日だけ、古い日から。主張は id の小さい順に MAX_IDS 件まで。
        """
        # ponytail: 全部の主張を 1 回読む。購読者ごとに 1 日 1 回なので足りる。重くなったら期限で絞る口を足す
        snapshot = self._store.snapshot(with_calls=False)
        locators = {source.id: source.locator for source in snapshot.sources}
        notes = Texts(self._docs).notes(locators)
        days: defaultdict[str, list[int]] = defaultdict(list)
        for claim in snapshot.claims:
            if claim.closed_at is not None:
                continue
            due = recheck_due(claim, notes)
            if due is None:
                continue
            marked = (date.fromisoformat(due) + timedelta(days=1)).isoformat()
            if after < marked <= until:
                days[marked].append(claim.id)
        return [
            OverdueDay(day, sorted(ids)[:MAX_IDS], len(ids)) for day, ids in sorted(days.items())
        ]

    def since(self, max_age_ms: int) -> datetime | None:
        """クライアントが求めた古さの限り（max_age_ms）の時点を返す。

        Args:
            max_age_ms: 今からさかのぼる長さ（ミリ秒）。負の値は 0 とみなす。

        Returns:
            今から max_age_ms 前の日時（UTC）。日時で表せないほど古ければ None（限り無し）。
        """
        try:
            # 夏時間のあるタイムゾーンの日時は、引き算を壁の時計で数えるので、UTC に移してから引く
            moment = self._clock().astimezone(UTC) - timedelta(milliseconds=max(0, max_age_ms))
        except OverflowError:
            return None
        return moment

    def day_start(self, day: str) -> datetime:
        """その日の 0 時（印が付いた時刻）を返す。

        機械の時計なら、機械のタイムゾーンでその日の差（夏時間）を数える。差し込んだ時計なら、そのタイムゾーン。

        Args:
            day: `YYYY-MM-DD`。

        Returns:
            タイムゾーンつきの日時。
        """
        midnight = datetime.combine(date.fromisoformat(day), time())
        zone = zone_of(self._clock)
        return midnight.astimezone() if zone is None else midnight.replace(tzinfo=zone)

    def now_stamp(self) -> str:
        """今の日時を `to_stamp` の形で返す（購読を始めた位置にする）。

        Returns:
            UTC の秒までの日時。
        """
        return to_stamp(self._clock())

    def closed_since(
        self, since: str, after_id: int | None, limit: int
    ) -> tuple[list[ClosedBasis], str, bool]:
        """位置から今の秒の手前までに閉じた主張のうち、有効な主張の根拠になっているものを返す。

        位置は「この日時より前に閉じたものは知らせ終えた」の意味。閉じた日時は秒までなので、今の秒に閉じた
        主張は次の poll に回す（poll と書き込みは同じスレッドで順に動くので、今の秒より前の書き込みは終わって
        いる）。閉じた順に id が並ぶとは限らないので、ふだんの位置に id は入れない。根拠にしている主張は、
        poll したときに有効なもの。

        Args:
            since: `to_stamp` の形の日時。
            after_id: 前の poll を件数で切ったとき、since の秒の中で最後に見た主張の id。その秒は、これより大きい
                id だけを読む。切っていなければ None。
            limit: 一度に見る閉じた主張の数。

        Returns:
            知らせる閉じた主張（閉じた順）、次の位置（読み切れば今の日時、件数で切れば `日時|id`）、続きがあるか。
        """
        now = self.now_stamp()
        # 1 件多く読んで、続きがあるかを確かめる（ちょうど limit 件のときに、空の続きを読ませない）
        scanned = self._store.closed_since(since, after_id, now, limit + 1)
        closed = scanned[:limit]
        found = []
        for at, claim_id in closed:
            dependents = [i for i, _ in all_dependents(claim_id, self._store.dependents)]
            if dependents:
                found.append(ClosedBasis(claim_id, at, dependents[:MAX_IDS], len(dependents)))
        if len(scanned) <= limit:
            return found, now, False
        return found, f"{closed[-1][0]}|{closed[-1][1]}", True
