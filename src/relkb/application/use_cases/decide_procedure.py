"""手順の採否を決める。採る・捨てる・直して採る（新しい手順を作って置き換える）。"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from relkb.application.services.checks import open_claim
from relkb.application.services.op_inputs import OpReader
from relkb.application.services.replies import Clock, Reply, local_now, rejection, zone_of
from relkb.application.use_cases.remember import PROCEDURE_RECHECK_DAYS
from relkb.application.use_cases.write_procedure import compared, comparison_lines
from relkb.domain.entities.operations import STATES, NewProcedure, NewStep, Procedure
from relkb.domain.services.ops_rules import decision_problems, step_problems
from relkb.domain.services.procedures import procedure_index, recheck_due, step_overlap
from relkb.domain.services.rules import Problem, Rejected, refuse
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.ops_store import OpsStore
from relkb.ports.outbound.store import Store


@dataclass(frozen=True)
class DecideRequest:
    """「採否を決める」の入力。"""

    # 手順の id（p3）
    id: str
    # adopted か dropped
    state: str
    # 直して採るときの新しいステップの列。各要素は {name, skill か body, result, ops}
    steps: Sequence[Mapping[str, object]] | None = None
    # 根拠にした主張の id（c12）。None なら変えない
    claims: Sequence[str] | None = None
    # 再確認の間隔（日数）。採るときだけ使う
    recheck_days: int | None = None


class DecideProcedure:
    """「採否を決める」のユースケース。"""

    def __init__(
        self,
        store: OpsStore,
        claims: Store,
        clock: Clock = local_now,
        keep: Callable[[], str] = lambda: "",
    ) -> None:
        """使う保存先を受け取る。

        Args:
            store: 操作の記録の保存先。
            claims: 主張の保存先。根拠にした主張が有効かを確かめる。
            clock: 今の日時を返す関数。
            keep: 採否を決めたあとに、保存先の控えを取る関数。取れなければ知らせる文を、取れれば空を返す。
        """
        self._store = store
        self._claims = claims
        self._clock = clock
        self._keep = keep

    def __call__(self, request: DecideRequest) -> Reply:
        """手順の採否を決めて、控えを取る。控えを取れなくても、決めたことは変えずに、返事で知らせる。

        Args:
            request: 入力。

        Returns:
            採否を決めた返事。控えを取れなければ、それを知らせる 1 行を足す。
        """
        reply = self._decide(request)
        if reply.ok and (warning := self._keep()):
            return replace(reply, text=f"{reply.text}\n⚠ {warning}")
        return reply

    def _decide(self, request: DecideRequest) -> Reply:
        """手順の採否を決める。steps を渡したら、新しい手順を採用済みで作って置き換える。

        置き換えた古い手順は、状態を変えずに置き換え先を持って残る（どの一覧にも出ず、どの集計にも数えない）。

        Args:
            request: 入力。

        Returns:
            変えた状態と、採ったときは根拠と再確認の期限、外れた根拠。断るときは理由の名前と直し方。
        """
        now = self._clock()
        try:
            reader = OpReader(now.date())
            number = reader.ref(request.id, "p")
            claims = (
                tuple(dict.fromkeys(reader.claim_id(c) for c in request.claims))
                if request.claims is not None
                else None
            )
            steps = reader.steps(request.steps) if request.steps is not None else None
            reader.problems += decision_problems(request.state, request.recheck_days)
            if steps is not None and request.state != "adopted":
                reader.problems.append(
                    Problem("bad_value", tr("steps は直して採るとき（state=adopted）に渡す"))
                )
            reader.check()
            old = self._live(number)
            self._check_claims(old, claims, request.state)
            if steps is not None:
                self._check_steps(old, steps)
        except Rejected as rejected:
            return rejection(rejected)
        days = request.recheck_days
        at = to_stamp(now)
        if request.state == "dropped":
            # view=steps は、一度は採った版かを間隔の有無で、いつ退いたかを決めた日時で見る（retired_since）。
            # 捨てるときは間隔を入れず、捨て直しても日時を進めない
            days = None
            if old.state == "dropped":
                at = old.decided_at or at
        elif days is None and old.recheck_days is None:
            days = PROCEDURE_RECHECK_DAYS
        if steps is None:
            self._store.decide(old.id, state=request.state, at=at, claims=claims, recheck_days=days)
            return Reply(ok=True, text="\n".join(self._decided(old, old.id, request.state)))
        new_id = self._store.add_procedure(
            NewProcedure(
                task=old.task,
                made_at=at,
                claims=old.claims if claims is None else claims,
                recheck_days=old.recheck_days if days is None else days,
                search_index=procedure_index(old.task, steps),
            ),
            steps,
            state="adopted",
            decided_at=at,
            replaces=old.id,
        )
        before = [step.name for step in self._store.steps(old.id)]
        after = [step.name for step in steps]
        lines = [
            tr(
                t"p{old.id} を直して p{new_id} として採用した（p{old.id} は p{new_id} に置き換えた。",
                t"ステップの一致 {step_overlap(before, after):.0%}）",
            ),
            *self._decided(old, new_id, "adopted")[1:],
        ]
        others = compared(self._store, old.task, after, new_id)
        if others:
            lines += comparison_lines(others)[:1]
        return Reply(ok=True, text="\n".join(lines))

    def _live(self, number: int) -> Procedure:
        """置き換えられていない手順を読む。

        Args:
            number: 手順の id。

        Returns:
            手順。

        Raises:
            Rejected: 無い（not_found）か、既に置き換えられている（already_replaced）とき。
        """
        found = self._store.procedures([number])
        if not found:
            raise refuse("not_found", tr(t"p{number} という手順は無い"))
        if found[0].replaced_by is not None:
            raise refuse(
                "already_replaced",
                tr(
                    t"p{number} は p{found[0].replaced_by} に置き換えられている。p{found[0].replaced_by} について決める"
                ),
            )
        return found[0]

    def _check_claims(self, old: Procedure, claims: Sequence[int] | None, state: str) -> None:
        """根拠にする主張が、どれも有効かを確かめる（ADR 0017）。

        claims を省いて採るときは、手順が今持っている根拠を引き継ぐので、それも確かめる。捨てるときは、
        渡された分だけを確かめる。

        Args:
            old: 決める手順。
            claims: 渡された根拠の主張の id。None なら渡されていない。
            state: 決める状態。

        Raises:
            Rejected: 無い主張（not_found）か、閉じた主張（already_closed）があるとき。引き継ぐ根拠なら、
                当てはまる主張を全部挙げ、手順の今の根拠を全部見せて、claims を渡し直す案内を添える
                （閉じた 1 件だけを見せると、渡し直したときにほかの有効な根拠が黙って落ちる）。
        """
        if claims is not None:
            for claim in claims:
                open_claim(self._claims, claim)
            return
        if state != "adopted":
            return
        problems: list[Problem] = []
        for claim in old.claims:
            try:
                open_claim(self._claims, claim)
            except Rejected as rejected:
                problems += [
                    Problem(p.reason, tr(t"p{old.id} が根拠にしている {p.advice}"))
                    for p in rejected.problems
                ]
        if problems:
            current = tr("、").join(f"c{claim}" for claim in old.claims)
            last = problems[-1]
            problems[-1] = Problem(
                last.reason,
                tr(
                    t"{last.advice}。p{old.id} の今の根拠は {current}。claims に、残す根拠と置き換え先を",
                    "全部渡し直す（根拠を外すなら claims に空のリストを渡す）",
                ),
            )
            raise Rejected(problems)

    def _check_steps(self, old: Procedure, steps: Sequence[NewStep]) -> None:
        """直したステップを確かめる。指せる操作は、同じ業務の実行の操作。

        Args:
            old: 直す手順。
            steps: 新しいステップ。

        Raises:
            Rejected: ステップの不備があるとき。
        """
        op_ids = {
            op.id for run in self._store.runs(task=old.task) for op in self._store.ops(run.id)
        }
        problems = step_problems(steps, op_ids)
        if problems:
            raise Rejected(problems)

    def _decided(self, old: Procedure, number: int, state: str) -> list[str]:
        """決めたあとの手順を読み直して、返事の行にする。

        Args:
            old: 決める前の手順（直して採ったときは、置き換えた元の手順）。
            number: 決めたあとの手順の id。
            state: 決めた状態。

        Returns:
            決めた状態の 1 行と、採ったときは根拠と再確認の期限の 1 行。前の根拠から外れたものがあれば、その
            1 行（claims は丸ごと置き換えるので、足すつもりで新しい根拠だけを渡しても気づけるようにする）。
        """
        (procedure,) = self._store.procedures([number])
        lines = [tr(t"p{number} を「{tr(STATES[state])}」にした")]
        if state == "adopted":
            basis = tr("、").join(f"c{c}" for c in procedure.claims) or tr("無し")
            due = recheck_due(procedure, zone_of(self._clock))
            lines.append(
                tr(t"根拠: {basis} / 再確認の間隔 {procedure.recheck_days} 日（期限 {due}）")
                if due
                else tr(t"根拠: {basis} / 再確認の期限なし")
            )
        removed = tr("、").join(f"c{c}" for c in old.claims if c not in procedure.claims)
        if removed:
            lines.append(tr(t"外した根拠: {removed}"))
        return lines
