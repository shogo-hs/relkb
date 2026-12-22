"""再確認する。主張が今も正しいと確かめたときに、出所を足して確かめた日を進める。"""

from collections.abc import Mapping

from relkb.application.services.checks import Reader, check_docs, open_claim, record_rejection
from relkb.application.services.quotes import Texts, check_quotes
from relkb.application.services.replies import Caller, Clock, Reply, local_now
from relkb.domain.entities.records import NewCall
from relkb.domain.services.documents import locator_problems
from relkb.domain.services.freshness import confirmed_on, is_overdue, recheck_due
from relkb.domain.services.rules import Problem, Rejected, length_problems
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocStore
from relkb.ports.outbound.publisher import Publisher
from relkb.ports.outbound.store import Store


class RecheckClaim:
    """「再確認する」のユースケース。"""

    def __init__(
        self, store: Store, publisher: Publisher, docs: DocStore, clock: Clock = local_now
    ) -> None:
        """使う保存先と書き出し先を受け取る。

        Args:
            store: 保存先。
            publisher: テキストの書き出し先。
            docs: 文書の置き場。出所の `doc:d12` が今ある文書を指すかと、引用が本文にあるかを確かめる。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._publisher = publisher
        self._docs = docs
        self._clock = clock

    def __call__(self, caller: Caller, claim_id: str, source: Mapping[str, str]) -> Reply:
        """主張に出所を足す。本文は変えない（中身が変わっていたら、覚えるの replaces を使う）。

        Args:
            caller: 呼んだ相手。
            claim_id: 確かめた主張の id（`c12` の形）。
            source: 確かめるのに使った出所。{locator, quote, at}。quote は原文のまま。at を省くと今日。

        Returns:
            確かめた日と次の期限。断るときは、理由の名前と直し方。
        """
        now = self._clock()

        def call(outcome: str) -> NewCall:
            # どの主張を確かめようとしたかを、断ったときも残す
            return NewCall(caller.client, "recheck", to_stamp(now), claim_id, outcome)

        try:
            reader = Reader(now.date())
            number = reader.claim_id(claim_id)
            (cite,) = reader.citations([source])
            if not (cite.locator and cite.quote.strip()):
                reader.problems.append(
                    Problem(
                        "no_source",
                        tr(
                            "source に、確かめるのに使った出所（locator）と、",
                            "そこからの原文のままの引用（quote）を付ける",
                        ),
                    )
                )
            reader.problems += length_problems(quotes=[cite.quote], locators=[cite.locator])
            reader.problems += locator_problems([cite.locator])
            reader.check()
            before = open_claim(self._store, number)
            check_docs(self._docs, [cite])
            check_quotes(self._docs, [cite], now.tzinfo)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)

        self._store.add_citation(number, cite, call("ok"))
        # 保存先に入れたあとで書き出す。書き出しに失敗しても、足した出所は変わらない
        warning = self._publisher.publish(
            self._store.snapshot(with_calls=False), f"recheck c{number}"
        )
        claim = self._store.claims([number])[0]
        locators = self._store.locators([c.source for c in claim.cites])
        notes = Texts(self._docs).notes(locators)
        due = recheck_due(claim, notes)
        deadline = tr(t"次の期限 {due}") if due is not None else tr("再確認の期限は無い")
        confirmed = confirmed_on(claim, notes)
        lines = [tr(t"c{number} を再確認した（確かめた日 {confirmed}。{deadline}）")]
        overdue = is_overdue(claim, now.date(), notes)
        from_note = any(
            locators[c.source] == cite.locator for c in claim.cites if c.source in notes
        )
        if from_note:
            # まとめの引用を数えるのは、出所がまとめだけの主張に、初めて引くまとめを足したときだけ
            notes_only = all(c.source in notes for c in before.cites)
            first_note = notes_only and all(
                locators[c.source] != cite.locator for c in before.cites
            )
            lines.append(_note_advice(notes_only, first_note, overdue))
        elif overdue:
            lines.append(
                tr("期限を過ぎたままなので、要再確認の印は消えない。at に、確かめ直した日を渡す")
            )
        return Reply(ok=True, text="\n".join(lines + ([warning] if warning else [])))


def _note_advice(notes_only: bool, first_note: bool, overdue: bool) -> str:
    """まとめを出所にした recheck の返事に添える文を作る（#70）。

    Args:
        notes_only: 足す前の主張の出所がまとめだけか。
        first_note: そのうえで、初めて引くまとめを足したか（このまとめの引用は、最初に引いた日で数える）。
        overdue: 足したあとも期限を過ぎているか。

    Returns:
        数えたなら、今の実物を確かめたかはサーバーに分からないこと（期限を過ぎたままなら、その理由と直し方も）。
        数えなかったなら、その理由と、その主張で効く直し方。
    """
    primary = tr("原文（URL など）・コマンドの出力・人の発言を読み直して recheck する")
    retry = tr(t"{primary}か、測り直した結果を新しいまとめに書き、それを出所に recheck する")
    lost = tr("要再確認の印は消えない。") if overdue else ""
    if not notes_only:
        return tr(
            t"{lost}まとめ以外の出所がある主張では、まとめへの引用は確かめた日に数えない。{primary}"
        )
    if not first_note:
        return tr(t"{lost}同じまとめを引き直しただけでは、確かめた日は進まない。{retry}")
    late = (
        tr(
            "期限を過ぎたままなので、要再確認の印は消えない（このまとめは、今回の引用の日で数えた。",
            t"同じまとめを引き直しても進まない）。{retry}。",
        )
        if overdue
        else ""
    )
    return late + tr(
        "今回の出所もまとめだけで、今の実物を確かめたかはサーバーには分からない。",
        "原文（URL など）・コマンドの出力・人の発言で確かめられるなら、それも recheck で足す",
    )
