"""やめる。置き換え先なしで主張を閉じる。消さないので、履歴でたどれる（ADR 0004）。"""

from relkb.application.services.checks import Reader, open_claim, record_rejection
from relkb.application.services.replies import Caller, Clock, Reply, dependents_line, local_now
from relkb.domain.entities.records import NewCall
from relkb.domain.services.freshness import all_dependents
from relkb.domain.services.rules import Problem, Rejected, length_problems, refuse
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.publisher import Publisher
from relkb.ports.outbound.store import Store


class RetireClaim:
    """「やめる」のユースケース。"""

    def __init__(self, store: Store, publisher: Publisher, clock: Clock = local_now) -> None:
        """使う保存先と書き出し先を受け取る。

        Args:
            store: 保存先。
            publisher: テキストの書き出し先。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._publisher = publisher
        self._clock = clock

    def __call__(
        self,
        caller: Caller,
        claim_id: str,
        reason: str,
        *,
        valid_to: str | None = None,
        was_wrong: bool = False,
    ) -> Reply:
        """主張を閉じる。新しい内容に変わったのなら、これではなく覚えるの replaces を使う。

        Args:
            caller: 呼んだ相手。
            claim_id: 閉じる主張の id（`c12` の形）。
            reason: 閉じる理由。
            valid_to: 正しくなくなった日（この日は、もう正しくない）。None なら今日（valid_from のほうが後なら、その日）。
            was_wrong: 最初から誤りだったなら真。valid_to は無視し、正しかった期間を空にする。

        Returns:
            閉じた主張と、それを根拠にしていた主張。断るときは、理由の名前と直し方。
        """
        now = self._clock()

        def call(outcome: str) -> NewCall:
            # どの主張を閉じようとしたかを、断ったときも残す
            return NewCall(caller.client, "retire", to_stamp(now), claim_id, outcome)

        try:
            reader = Reader(now.date())
            number = reader.claim_id(claim_id)
            # 最初から誤りだった主張は valid_to を使わないので、読めない値でも断らない
            end = reader.day(None if was_wrong else valid_to)
            if not reason.strip():
                reader.problems.append(Problem("no_reason", tr("reason に、閉じる理由を書く")))
            reader.problems += length_problems(reasons=[reason.strip()])
            reader.check()
            claim = open_claim(self._store, number)
            # 日付が先に変わる場所で覚えた主張は、valid_from がここの今日より後のことがある
            if was_wrong or (valid_to is None and end < claim.valid_from):
                end = claim.valid_from
            elif end < claim.valid_from:
                raise refuse(
                    "bad_date",
                    tr(
                        t"valid_to は、主張の valid_from（{claim.valid_from}）以降にする。",
                        "最初から誤りだったのなら was_wrong を真にする",
                    ),
                )
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)

        self._store.retire(
            number, at=to_stamp(now), reason=reason.strip(), valid_to=end, call=call("ok")
        )
        # 保存先に入れたあとで書き出す。書き出しに失敗しても、閉じたことは変わらない
        warning = self._publisher.publish(
            self._store.snapshot(with_calls=False), f"retire c{number}"
        )
        if was_wrong:
            lines = [tr(t"c{number} を閉じた（最初から誤り。正しかった期間は無い）")]
            if claim.supersedes is not None:
                # 誤った主張で置き換えられた古い主張は、閉じたまま戻らない
                lines.append(
                    tr(
                        t"c{number} が置き換えていた c{claim.supersedes} は閉じたまま。",
                        "そちらが今も正しいなら、覚え直す",
                    )
                )
        else:
            lines = [tr(t"c{number} を閉じた（{end} から正しくない）")]
        lines += dependents_line(number, all_dependents(number, self._store.dependents))
        return Reply(ok=True, text="\n".join(lines + ([warning] if warning else [])))
