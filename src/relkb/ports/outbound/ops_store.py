"""操作の記録と手順の保存先への出入り口。主張の保存先（store.py）とは別の保存先。"""

from collections.abc import Sequence
from typing import Protocol

from relkb.domain.entities.operations import (
    Failure,
    NewOp,
    NewProcedure,
    NewRun,
    NewStep,
    Op,
    Procedure,
    Run,
    Seen,
    Step,
    StepTally,
    Vocab,
)


class OpsStore(Protocol):
    """ユースケースが操作の記録の保存先に求める読み書き。書き込みは、全部入るか、どれも入らない。"""

    def vocab(self) -> list[Vocab]:
        """登録済みの語彙を全部返す。

        Returns:
            語彙。種類・名前の順。
        """
        ...

    def add_vocab(self, entries: Sequence[Vocab]) -> None:
        """語彙を足す。

        Args:
            entries: 検査を通った語彙。まだ無い名前か、同じ種類でパターン（raw）が空のまま登録された名前。
                後のものは、渡した中身に置き換える。
        """
        ...

    def add_run(
        self, run: NewRun, ops: Sequence[NewOp], *, used: int | None = None, used_ok: bool = False
    ) -> tuple[int, int]:
        """1 回の実行と、その操作を入れる。操作は渡した順に「次はこれ」でつなぐ。

        Args:
            run: 実行。
            ops: 検査を通った操作。保存先に既にある trace の操作は飛ばす。
            used: この実行で引いた手順の id。渡すと、その手順の引いた日時を run の最初の操作の日時にする。
            used_ok: 真なら、引いて通った日時も同じにする（used が要る）。

        Returns:
            作った run の id と、入れた操作の数。
        """
        ...

    def extend_run(self, run_id: int, ops: Sequence[NewOp], *, reached: bool) -> int:
        """既にある実行に操作を足し、時刻の順に「次はこれ」でつなぐ。

        前の部分を後から足したら、実行の操作の番号（seq）を時刻の順に 1 から振り直し、始まりの日時を
        いちばん早い操作に合わせる。後ろに足しただけなら、前からある番号は変えない。操作の id は変えない。

        Args:
            run_id: 実行の id。
            ops: 検査を通った操作。順番（seq）は呼ぶ側が続きから振る。既にある trace の操作は飛ばす。
            reached: 真なら、実行をゴールに着いたことにする。偽なら変えない（一度着いた実行は戻さない。
                1 つの業務が複数のセッションにまたがると、完了の操作は最後の続きにある）。

        Returns:
            入れた操作の数。
        """
        ...

    def known_traces(self, traces: Sequence[str]) -> set[str]:
        """渡した trace のうち、保存先に既にあるものを返す。

        Args:
            traces: 重複を弾く鍵。1 回の取り込みの上限（ops_rules.MAX_OPS）まで。

        Returns:
            既にある trace。
        """
        ...

    def runs(
        self, *, task: str | None = None, env: str | None = None, limit: int | None = None
    ) -> list[Run]:
        """実行を、新しい順に返す。

        Args:
            task: 業務で絞る。
            env: 環境で絞る。
            limit: 取る件数の上限。None なら全部。

        Returns:
            最初の操作の日時の新しい順（同じなら id の大きい順）。
        """
        ...

    def ops(self, run_id: int) -> list[Op]:
        """ある実行の操作を、順番どおりに返す。

        Args:
            run_id: 実行の id。

        Returns:
            操作。順番（seq）の小さい順。無い run なら空。
        """
        ...

    def op(self, op_id: int) -> Op | None:
        """操作を 1 件、id で読む。

        Args:
            op_id: 操作の id。

        Returns:
            操作。無い id なら None。
        """
        ...

    def failures(self, *, task: str | None = None, env: str | None = None) -> list[Failure]:
        """ダメだった操作を、環境と名前の組ごとに数える。配られた操作（origin=shared）は数えない。

        Args:
            task: 業務で絞る。
            env: 環境で絞る。

        Returns:
            回数の多い順（同じなら環境・名前の順）。
        """
        ...

    def seen(self, *, task: str | None = None, env: str | None = None) -> list[Seen]:
        """操作が通った・ダメだった回数と最後の日時を、環境と名前の組ごとに返す。配られた操作は数えない。

        Args:
            task: 業務で絞る。
            env: 環境で絞る。

        Returns:
            環境・名前の順。
        """
        ...

    def add_procedure(
        self,
        procedure: NewProcedure,
        steps: Sequence[NewStep],
        *,
        state: str = "pending",
        decided_at: str | None = None,
        replaces: int | None = None,
    ) -> int:
        """手順を、ステップの列と一緒に作る。

        Args:
            procedure: 手順。
            steps: 検査を通ったステップ。渡した順が手順の順になる。
            state: 作るときの状態。直して採るときは adopted で作る。
            decided_at: 決めた日時。state が pending でなければ渡す。
            replaces: 置き換える手順の id。渡すと、古い方の置き換え先をこの手順にする。

        Returns:
            作った手順の id。
        """
        ...

    def add_shared(
        self, procedure: NewProcedure, steps: Sequence[NewStep], ops: Sequence[NewOp]
    ) -> int:
        """配られた手順を、その操作と一緒に未の手順として作る。全部入るか、どれも入らない。

        配られた操作は実行していないので、実行（Run）を作らず、操作を run につながない。

        Args:
            procedure: 手順。
            steps: ステップ。ops は、渡した ops の中の順番（seq）で指す。
            ops: 配られた操作（origin=shared）。trace は保存先に無いものにする。

        Returns:
            作った手順の id。
        """
        ...

    def run_of(self, op_id: int) -> Run | None:
        """操作が属する実行を返す。

        Args:
            op_id: 操作の id。

        Returns:
            実行。無い id か、配られた操作なら None。
        """
        ...

    def procedures(
        self, ids: Sequence[int] | None = None, *, task: str | None = None, state: str | None = None
    ) -> list[Procedure]:
        """手順を読む。

        Args:
            ids: 読む手順の id。None なら絞らない。
            task: 業務で絞る。
            state: 状態で絞る。

        Returns:
            作った日時の新しい順（同じなら id の大きい順）。
        """
        ...

    def steps(self, procedure_id: int) -> list[Step]:
        """手順のステップを、手順の順に返す。

        Args:
            procedure_id: 手順の id。

        Returns:
            ステップ。元になった操作の id つき。無い手順なら空。
        """
        ...

    def decide(
        self,
        procedure_id: int,
        *,
        state: str,
        at: str,
        claims: Sequence[int] | None = None,
        recheck_days: int | None = None,
    ) -> None:
        """手順の採否を決める。

        Args:
            procedure_id: 手順の id。
            state: adopted か dropped。
            at: 決めた日時。
            claims: 根拠にした主張の id。None なら変えない。
            recheck_days: 再確認の間隔。None なら変えない。
        """
        ...

    def step_tallies(self, *, task: str | None = None) -> list[StepTally]:
        """採用済みの手順の同じ名前のステップを、業務の実行でたどった回数を数える。

        ステップの元の操作と同じ名前の操作が出た、同じ業務の実行の数を回数にする。元の操作が無いか、
        当たる実行が無いステップは 1 回と数える。置き換えられた手順のステップと、ダメだった・要らなかった
        ステップは数えない。

        Args:
            task: 業務で絞る。

        Returns:
            回数の多い順（同じなら名前の順）。
        """
        ...

    def search_procedures(self, terms: Sequence[str], limit: int) -> list[int]:
        """全文検索で当たった手順の id を、得点の高い順に返す。

        Args:
            terms: 問いの語。どれか 1 つが入っていれば当たる。
            limit: 取る件数の上限。

        Returns:
            手順の id。同点は id の小さい順。語が無ければ空。
        """
        ...

    def close(self) -> None:
        """保存先を閉じる。"""
        ...
