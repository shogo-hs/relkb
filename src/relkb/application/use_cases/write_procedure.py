"""手順の下書きを入れる。呼ぶ側のエージェントが記録を読んで書いたステップの列を、1 本の手順にする。"""

from collections.abc import Mapping, Sequence

from relkb.application.services.op_inputs import OpReader
from relkb.application.services.replies import Clock, Reply, local_now, rejection
from relkb.domain.entities.operations import NewProcedure, NewStep
from relkb.domain.services.ops_rules import name_problems, step_problems
from relkb.domain.services.procedures import (
    DIFFERENT_BELOW,
    is_live,
    procedure_index,
    step_overlap,
)
from relkb.domain.services.rules import Rejected, refuse, shown
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.ops_store import OpsStore


def compared(
    store: OpsStore, task: str, names: Sequence[str], skip: int
) -> list[tuple[int, float]]:
    """同じ業務の採用済みの手順と、ステップの列の一致の割合を比べる。

    Args:
        store: 操作の記録の保存先。
        task: 業務の名前。
        names: 比べるステップの名前の列。
        skip: 比べない手順の id（自分自身）。

    Returns:
        （採用済みの手順の id, 一致の割合）の組。割合の高い順（同じなら id の小さい順）。
        置き換えられた手順は比べない。
    """
    pairs = [
        (p.id, step_overlap(names, [step.name for step in store.steps(p.id)]))
        for p in store.procedures(task=task, state="adopted")
        if is_live(p) and p.id != skip
    ]
    return sorted(pairs, key=lambda pair: (-pair[1], pair[0]))


def comparison_lines(pairs: Sequence[tuple[int, float]]) -> list[str]:
    """採用済みとの比べた結果を、返事の行にする。

    Args:
        pairs: compared の結果。

    Returns:
        採用済みが無ければ 1 行。あれば、いちばん近い 3 本までの割合と、いちばん近いものでも 7 割未満なら
        やり方が変わった合図の 1 行。
    """
    if not pairs:
        return [tr("同じ業務の採用済みの手順は無い（比べる相手が無い）")]
    shown_pairs = tr("、").join(tr(t"p{i} と {ratio:.0%}") for i, ratio in pairs[:3])
    lines = [tr(t"採用済みとのステップの一致: {shown_pairs}")]
    if pairs[0][1] < DIFFERENT_BELOW:
        lines.append(
            tr(
                t"どの採用済みとも {DIFFERENT_BELOW:.0%} 未満しか一致しない（やり方が変わったかもしれない）。",
                "read_ops(view=steps) に出るので、採るかを人に聞く",
            )
        )
    else:
        lines.append(
            tr(
                "採用済みとほぼ同じなので、read_ops(view=steps) には出ない。採るなら decide_procedure で決める"
            )
        )
    return lines


class WriteProcedure:
    """「手順の下書きを入れる」のユースケース。"""

    def __init__(self, store: OpsStore, clock: Clock = local_now) -> None:
        """使う保存先を受け取る。

        Args:
            store: 操作の記録の保存先。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._clock = clock

    def __call__(self, task: str, run: str, steps: Sequence[Mapping[str, object]]) -> Reply:
        """手順の下書きを作る。状態は未（pending）で、人が採否を決めるまで引かれない。

        Args:
            task: 業務の名前。run の業務と同じにする。
            run: 元にした実行の id（r12）。ゴールに着いた実行だけを受け付ける。
            steps: 各要素は {name, skill か body, result, ops}。ops はその run の操作の id（o5）。

        Returns:
            作った手順の id と、同じ業務の採用済みとの一致の割合。断るときは理由の名前と直し方。
        """
        now = self._clock()
        try:
            reader = OpReader(now.date())
            run_id = reader.ref(run, "r")
            read = reader.steps(steps)
            reader.problems += name_problems("task", task)
            reader.check()
            self._check(task, run_id, read)
        except Rejected as rejected:
            return rejection(rejected)
        procedure_id = self._store.add_procedure(
            NewProcedure(
                task=task,
                made_at=to_stamp(now),
                claims=(),
                recheck_days=None,
                search_index=procedure_index(task, read),
            ),
            read,
        )
        pairs = compared(self._store, task, [step.name for step in read], procedure_id)
        lines = [
            tr(t"p{procedure_id} を下書きとして作った（ステップ {len(read)} 件。r{run_id} から）")
        ]
        return Reply(ok=True, text="\n".join(lines + comparison_lines(pairs)))

    def _check(self, task: str, run_id: int, steps: Sequence[NewStep]) -> None:
        """実行とステップを、保存先と突き合わせて確かめる。

        Args:
            task: 業務の名前。
            run_id: 実行の id。
            steps: 読んだステップ。

        Raises:
            Rejected: その業務の実行が無い（not_found）、ゴールに着いていない（not_reached）、
                ステップの不備（指した操作がその実行に無いなど）のとき。
        """
        found = [r for r in self._store.runs(task=task) if r.id == run_id]
        if not found:
            raise refuse("not_found", tr(t"業務 {shown(task)} の r{run_id} という実行は無い"))
        if not found[0].reached:
            raise refuse(
                "not_reached",
                tr(
                    t"r{run_id} はゴールに着いていない。着いていない実行からは手順を作らない",
                    "（続きの記録があれば ingest_run の run で足す）",
                ),
            )
        problems = step_problems(steps, {op.id for op in self._store.ops(run_id)})
        if problems:
            raise Rejected(problems)
