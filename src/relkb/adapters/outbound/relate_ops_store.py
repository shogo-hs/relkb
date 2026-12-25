"""操作の記録と手順を、relate のもう 1 つの保存先に持つ実装（ports.outbound.ops_store の OpsStore）。"""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, fields, replace
from itertools import pairwise
from typing import Any

from relkb.adapters.outbound.relate_store import RelateConnection, index_terms, relate_terms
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
from relkb.domain.services.procedures import procedure_index
from relkb.domain.value_objects.names import normalize_name

# 番号と重複を弾く鍵（trace）は重ならせない。全文索引は、語に区切ったコピー（search_index）を relate 用に
# 置き換えた欄（terms）に張る（生の文字列に張ると日本語で引けない。ADR 0006。1.4 までの索引 procedure_text は消す）
OPS_SCHEMA = (
    "CREATE CONSTRAINT run_id IF NOT EXISTS FOR (r:Run) REQUIRE r.id IS UNIQUE",
    "CREATE CONSTRAINT op_id IF NOT EXISTS FOR (o:Op) REQUIRE o.id IS UNIQUE",
    "CREATE CONSTRAINT op_trace IF NOT EXISTS FOR (o:Op) REQUIRE o.trace IS UNIQUE",
    "CREATE CONSTRAINT step_id IF NOT EXISTS FOR (s:Step) REQUIRE s.id IS UNIQUE",
    "CREATE CONSTRAINT procedure_id IF NOT EXISTS FOR (p:Procedure) REQUIRE p.id IS UNIQUE",
    "CREATE CONSTRAINT vocab_name IF NOT EXISTS FOR (v:Vocab) REQUIRE v.name IS UNIQUE",
    "DROP INDEX procedure_text IF EXISTS",
    "CREATE FULLTEXT INDEX procedure_terms IF NOT EXISTS FOR (p:Procedure) ON EACH [p.terms]",
)

_PAIR = "UNWIND $rows AS row MATCH (a:{a} {{id: row.a}}), (b:{b} {{id: row.b}}) "
_CREATE = {
    label: f"UNWIND $rows AS row CREATE (n:{label}) SET n = row"
    for label in ("Run", "Op", "Step", "Procedure", "Vocab")
} | {
    "IN_RUN": _PAIR.format(a="Op", b="Run") + "CREATE (a)-[:IN_RUN]->(b)",
    "NEXT": _PAIR.format(a="Op", b="Op") + "CREATE (a)-[:NEXT]->(b)",
    "HAS_STEP": _PAIR.format(a="Procedure", b="Step")
    + "CREATE (a)-[:HAS_STEP {seq: row.seq}]->(b)",
    "FROM_OP": _PAIR.format(a="Step", b="Op") + "CREATE (a)-[:FROM_OP]->(b)",
}
_RUN_FIELDS = tuple(field.name for field in fields(Run))
_OP_FIELDS = tuple(field.name for field in fields(Op))
# 新しい日時のときだけ書き換える（古い記録を後から取り込んでも、引いた日時が戻らない）
_LATER = "CASE WHEN p.{0} IS NULL OR p.{0} < $at THEN $at ELSE p.{0} END"


class RelateOpsStore(RelateConnection):
    """操作の記録と手順の保存先。主張の保存先とは別のフォルダで、テキストへの書き出しをしない。"""

    SCHEMA = OPS_SCHEMA
    FULLTEXT = ("Procedure", "search_index")

    def _resplit(self) -> None:
        """手順の語の並びを、業務の名前とステップから作り直す。"""
        self._rows(
            "UNWIND $rows AS row MATCH (p:Procedure {id: row.id}) SET p.search_index = row.text",
            rows=[
                {"id": row["id"], "text": procedure_index(row["task"], self.steps(row["id"]))}
                for row in self._rows("MATCH (p:Procedure) RETURN p.id AS id, p.task AS task")
            ],
        )

    def vocab(self) -> list[Vocab]:
        """登録済みの語彙を全部返す。

        Returns:
            語彙。種類・名前の順。
        """
        rows = self._rows(
            "MATCH (v:Vocab) RETURN v.name AS name, v.kind AS kind, v.raw AS raw, v.note AS note "
            "ORDER BY kind, name"
        )
        return [Vocab(**row) for row in rows]

    def add_vocab(self, entries: Sequence[Vocab]) -> None:
        """語彙を足す。

        Args:
            entries: 検査を通った語彙。まだ無い名前か、同じ種類でパターン（raw）が空のまま登録された名前。
                後のものは、渡した中身に置き換える。
        """
        rows = [asdict(entry) for entry in entries]
        with self._transaction():
            self._rows(
                "UNWIND $rows AS row MATCH (v:Vocab {name: row.name, kind: row.kind, raw: ''}) DELETE v",
                rows=rows,
            )
            self._create("Vocab", rows)

    def add_run(
        self, run: NewRun, ops: Sequence[NewOp], *, used: int | None = None, used_ok: bool = False
    ) -> tuple[int, int]:
        """1 回の実行と、その操作を入れる。操作は渡した順に「次はこれ」でつなぐ。

        Args:
            run: 実行。
            ops: 検査を通った操作。保存先に既にある trace の操作と、同じ呼び出しの中で 2 回目に出た
                trace の操作は飛ばす。
            used: この実行で引いた手順の id。渡すと、その手順の引いた日時を run の最初の操作の日時にする
                （既にそれより新しい日時を持っていれば変えない）。
            used_ok: 真なら、引いて通った日時も同じにする（used が要る）。

        Returns:
            作った run の id と、入れた操作の数。
        """
        with self._transaction():
            run_id = self._next_id("Run")
            self._create("Run", [{"id": run_id, **asdict(run)}])
            added = self._add_ops(run_id, ops, after=None)
            if used is not None:
                marks = ["used_at", "used_ok_at"] if used_ok else ["used_at"]
                self._rows(
                    "MATCH (p:Procedure {id: $id}) SET "
                    + ", ".join(f"p.{mark} = {_LATER.format(mark)}" for mark in marks),
                    id=used,
                    at=run.started_at,
                )
        return run_id, added

    def extend_run(self, run_id: int, ops: Sequence[NewOp], *, reached: bool) -> int:
        """既にある実行に操作を足し、時刻の順に「次はこれ」でつなぐ。

        Args:
            run_id: 実行の id。
            ops: 検査を通った操作。順番（seq）は呼ぶ側が続きから振る。既にある trace の操作は飛ばす。
            reached: 真なら、実行をゴールに着いたことにする。偽なら変えない（一度着いた実行は戻さない。
                1 つの業務が複数のセッションにまたがると、完了の操作は最後の続きにある）。

        Returns:
            入れた操作の数。
        """
        with self._transaction():
            rows = self._rows(
                "MATCH (o:Op)-[:IN_RUN]->(:Run {id: $id}) "
                "RETURN o.id AS id ORDER BY o.seq DESC LIMIT 1",
                id=run_id,
            )
            if reached:
                self._rows("MATCH (r:Run {id: $id}) SET r.reached = true", id=run_id)
            added = self._add_ops(run_id, ops, after=int(rows[0]["id"]) if rows else None)
            self._sort_by_time(run_id)
        return added

    def _sort_by_time(self, run_id: int) -> None:
        """実行の操作が時刻の順でなければ、番号と「次はこれ」を振り直し、始まりの日時を合わせる。

        後ろに足しただけなら時刻の順なので、何も変えない。同じ時刻の操作は今の順のままにし、日時の
        読めなかった操作は、前の操作と同じ時刻とみなす。トランザクションの中で呼ぶ。

        Args:
            run_id: 実行の id。
        """
        ops = self.ops(run_id)
        times: dict[int, str] = {}
        at = ""
        for op in ops:
            at = times[op.id] = op.at or at
        ordered = sorted(ops, key=lambda op: times[op.id])
        if ordered == ops:
            return
        ids = [op.id for op in ordered]
        self._rows(
            "UNWIND $rows AS row MATCH (o:Op {id: row.id}) SET o.seq = row.seq",
            rows=[{"id": op_id, "seq": seq} for seq, op_id in enumerate(ids, 1)],
        )
        self._rows("MATCH (o:Op)-[n:NEXT]->(:Op) WHERE o.id IN $ids DELETE n", ids=ids)
        self._create("NEXT", [{"a": a, "b": b} for a, b in pairwise(ids)])
        self._rows(
            "MATCH (r:Run {id: $id}) SET r.started_at = $at",
            id=run_id,
            at=next(op.at for op in ordered if op.at),
        )

    def known_traces(self, traces: Sequence[str]) -> set[str]:
        """渡した trace のうち、保存先に既にあるものを返す。

        Args:
            traces: 重複を弾く鍵。

        Returns:
            既にある trace。
        """
        rows = self._rows(
            "MATCH (o:Op) WHERE o.trace IN $traces RETURN o.trace AS trace", traces=list(traces)
        )
        return {row["trace"] for row in rows}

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
        rows = self._rows(
            "MATCH (r:Run) WHERE ($task IS NULL OR r.task = $task) AND ($env IS NULL OR r.env = $env) "
            "RETURN properties(r) AS p ORDER BY r.started_at DESC, r.id DESC"
            + ("" if limit is None else " LIMIT $limit"),
            task=task,
            env=env,
            limit=limit,
        )
        return [Run(**{name: row["p"][name] for name in _RUN_FIELDS}) for row in rows]

    def ops(self, run_id: int) -> list[Op]:
        """ある実行の操作を、順番どおりに返す。

        Args:
            run_id: 実行の id。

        Returns:
            操作。順番（seq）の小さい順。無い run なら空。
        """
        return self._ops("MATCH (o:Op)-[:IN_RUN]->(:Run {id: $id})", id=run_id)

    def op(self, op_id: int) -> Op | None:
        """操作を 1 件、id で読む。

        Args:
            op_id: 操作の id。

        Returns:
            操作。無い id なら None。
        """
        found = self._ops("MATCH (o:Op {id: $id})", id=op_id)
        return found[0] if found else None

    def failures(self, *, task: str | None = None, env: str | None = None) -> list[Failure]:
        """ダメだった操作を、環境と名前の組ごとに数える。配られた操作（origin=shared）は数えない。

        Args:
            task: 業務で絞る。
            env: 環境で絞る。

        Returns:
            回数の多い順（同じなら環境・名前の順）。理由は、組の中でいちばん新しい（日時が同じなら
            id の大きい）操作のもの。
        """
        rows = self._rows(
            "MATCH (o:Op)-[:IN_RUN]->(r:Run) WHERE o.ok = false AND o.origin <> 'shared' "
            "AND ($task IS NULL OR r.task = $task) AND ($env IS NULL OR r.env = $env) "
            "RETURN r.env AS env, o.name AS name, o.reason AS reason ORDER BY o.at, o.id",
            task=task,
            env=env,
        )
        times: Counter[tuple[str, str]] = Counter()
        latest: dict[tuple[str, str], str] = {}
        for row in rows:
            key = (row["env"], row["name"])
            times[key] += 1
            latest[key] = row["reason"]
        ranked = sorted(times, key=lambda key: (-times[key], key))
        return [
            Failure(env=env, name=name, times=times[env, name], reason=latest[env, name])
            for env, name in ranked
        ]

    def seen(self, *, task: str | None = None, env: str | None = None) -> list[Seen]:
        """操作が通った・ダメだった回数と最後の日時を、環境と名前の組ごとに返す。配られた操作は数えない。

        Args:
            task: 業務で絞る。
            env: 環境で絞る。

        Returns:
            環境・名前の順。
        """
        rows = self._rows(
            "MATCH (o:Op)-[:IN_RUN]->(r:Run) WHERE o.origin <> 'shared' "
            "AND ($task IS NULL OR r.task = $task) AND ($env IS NULL OR r.env = $env) "
            "RETURN r.env AS env, o.name AS name, o.ok AS ok, o.at AS at",
            task=task,
            env=env,
        )
        times: Counter[tuple[str, str, bool]] = Counter()
        last: dict[tuple[str, str, bool], str] = {}
        for row in rows:
            key = (row["env"], row["name"], row["ok"])
            times[key] += 1
            last[key] = max(last.get(key, row["at"]), row["at"])
        pairs = sorted({(env, name) for env, name, _ in times})
        return [
            Seen(
                env=env,
                name=name,
                ok_times=times[env, name, True],
                failed_times=times[env, name, False],
                last_ok=last.get((env, name, True)),
                last_failed=last.get((env, name, False)),
            )
            for env, name in pairs
        ]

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
        with self._transaction():
            return self._write_procedure(
                procedure, steps, state=state, decided_at=decided_at, replaces=replaces
            )

    def add_shared(
        self, procedure: NewProcedure, steps: Sequence[NewStep], ops: Sequence[NewOp]
    ) -> int:
        """配られた手順を、その操作と一緒に未の手順として作る。全部入るか、どれも入らない。

        配られた操作は実行していないので、実行（Run）を作らず、操作を run につながない（いちばん新しい
        実行を読む view にも、環境ごとの回数にも出ない）。操作どうしは、渡した順に「次はこれ」でつなぐ。

        Args:
            procedure: 手順。
            steps: ステップ。ops は、渡した ops の中の順番（seq）で指す。
            ops: 配られた操作（origin=shared）。trace は保存先に無いものにする。

        Returns:
            作った手順の id。
        """
        with self._transaction():
            first = self._next_id("Op")
            ids = {op.seq: first + n for n, op in enumerate(ops)}
            self._create("Op", [{**asdict(op), "id": ids[op.seq]} for op in ops])
            chain = [ids[op.seq] for op in ops]
            self._create("NEXT", [{"a": a, "b": b} for a, b in pairwise(chain)])
            mapped = [replace(s, ops=tuple(ids[i] for i in s.ops)) for s in steps]
            return self._write_procedure(procedure, mapped, state="pending", decided_at=None)

    def run_of(self, op_id: int) -> Run | None:
        """操作が属する実行を返す。

        Args:
            op_id: 操作の id。

        Returns:
            実行。無い id か、配られた操作（run につながない）なら None。
        """
        rows = self._rows(
            "MATCH (:Op {id: $id})-[:IN_RUN]->(r:Run) RETURN properties(r) AS p", id=op_id
        )
        return Run(**{name: rows[0]["p"][name] for name in _RUN_FIELDS}) if rows else None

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
        rows = self._rows(
            "MATCH (p:Procedure) WHERE ($ids IS NULL OR p.id IN $ids) "
            "AND ($task IS NULL OR p.task = $task) AND ($state IS NULL OR p.state = $state) "
            "RETURN properties(p) AS p ORDER BY p.made_at DESC, p.id DESC",
            ids=None if ids is None else list(ids),
            task=task,
            state=state,
        )
        return [_procedure(row["p"]) for row in rows]

    def steps(self, procedure_id: int) -> list[Step]:
        """手順のステップを、手順の順に返す。

        Args:
            procedure_id: 手順の id。

        Returns:
            ステップ。元になった操作の id は小さい順（記録の順）。無い手順なら空。
        """
        rows = self._rows(
            "MATCH (:Procedure {id: $id})-[h:HAS_STEP]->(s:Step) "
            "RETURN properties(s) AS p ORDER BY h.seq",
            id=procedure_id,
        )
        sources: defaultdict[int, list[int]] = defaultdict(list)
        for row in self._rows(
            "MATCH (:Procedure {id: $id})-[:HAS_STEP]->(s:Step)-[:FROM_OP]->(o:Op) "
            "RETURN s.id AS step, o.id AS op",
            id=procedure_id,
        ):
            sources[row["step"]].append(row["op"])
        return [
            Step(
                id=p["id"],
                name=p["name"],
                skill=p["skill"],
                body=p["body"],
                result=p["result"],
                note=p["note"],
                ops=tuple(sorted(sources[p["id"]])),
            )
            for p in (row["p"] for row in rows)
        ]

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
        self._rows(
            "MATCH (p:Procedure {id: $id}) SET p.state = $state, p.decided_at = $at, "
            "p.claims = coalesce($claims, p.claims), p.recheck_days = coalesce($days, p.recheck_days)",
            id=procedure_id,
            state=state,
            at=at,
            claims=None if claims is None else list(claims),
            days=recheck_days,
        )

    def step_tallies(self, *, task: str | None = None) -> list[StepTally]:
        """採用済みの手順の同じ名前のステップを、業務の実行でたどった回数を数える。

        採った手順を引いて業務を進めても新しい手順はできないので、手順の本数ではなく実行を数える。ステップの
        元の操作と同じ名前の操作が出た、同じ業務の実行を「たどった」と見る。名前が同じ別の操作も当たるので、
        回数は多めに出ることがある。元の操作が無いか、当たる実行が無いステップ（配られた手順など）は、
        その手順を書いた 1 回と数える。

        採用済みの手順だけを見る（採っていない下書きは引かれず、置き換えられた手順は同じ業務の前の版）。
        ダメだった・要らなかったステップも、次に通らない道なので数えない。名前は全角半角と大文字小文字をそろえて比べる（ステップの列の一致の割合と同じ）。

        Args:
            task: 業務で絞る。

        Returns:
            回数の多い順（同じなら名前の順）。名前はいちばん多く出た書き方（同数なら先に並ぶ方）、
            スキルはいちばん多く指された名前（指したステップが無ければ空）。
        """
        runs: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
        for row in self._rows(
            "MATCH (o:Op)-[:IN_RUN]->(r:Run) WHERE $task IS NULL OR r.task = $task "
            "RETURN DISTINCT r.task AS task, o.name AS name, r.id AS run",
            task=task,
        ):
            runs[row["task"], row["name"]].add(f"r{row['run']}")
        rows = self._rows(
            "MATCH (p:Procedure)-[:HAS_STEP]->(s:Step) WHERE p.state = 'adopted' "
            "AND p.replaced_by IS NULL AND s.result = 'ok' AND ($task IS NULL OR p.task = $task) "
            "OPTIONAL MATCH (s)-[:FROM_OP]->(o:Op) "
            "RETURN p.id AS procedure, p.task AS task, s.id AS step, s.name AS name, "
            "s.skill AS skill, collect(DISTINCT o.name) AS ops",
            task=task,
        )
        names: defaultdict[str, Counter[str]] = defaultdict(Counter)
        skills: defaultdict[str, Counter[str]] = defaultdict(Counter)
        procedures: defaultdict[str, set[int]] = defaultdict(set)
        times: defaultdict[str, set[str]] = defaultdict(set)
        for row in rows:
            key = normalize_name(row["name"])
            names[key][row["name"]] += 1
            procedures[key].add(row["procedure"])
            passed = {run for op in row["ops"] for run in runs.get((row["task"], op), ())}
            times[key] |= passed or {f"s{row['step']}"}
            if row["skill"]:
                skills[key][row["skill"]] += 1
        tallies = [
            StepTally(
                name=_most(names[key]),
                times=len(times[key]),
                skill=_most(skills[key]),
                procedures=tuple(sorted(procedures[key])),
            )
            for key in names
        ]
        return sorted(tallies, key=lambda tally: (-tally.times, tally.name))

    def search_procedures(self, terms: Sequence[str], limit: int) -> list[int]:
        """全文検索で当たった手順の id を、得点の高い順に返す。

        Args:
            terms: 問いの語。どれか 1 つが入っていれば当たる。
            limit: 取る件数の上限。

        Returns:
            手順の id。同点は id の小さい順（relate は同点の並びを決めていない）。語が無ければ空（relate は空の
            問いを断る）。
        """
        if not terms:
            return []
        rows = self._rows(
            "MATCH (p:Procedure) SEARCH p IN (FULLTEXT INDEX procedure_terms FOR $terms LIMIT $limit) "
            "SCORE AS score RETURN p.id AS id, score",
            terms=relate_terms(" ".join(terms)),
            limit=limit,
        )
        return [int(row["id"]) for row in sorted(rows, key=lambda r: (-r["score"], r["id"]))]

    def _write_procedure(
        self,
        procedure: NewProcedure,
        steps: Sequence[NewStep],
        *,
        state: str,
        decided_at: str | None,
        replaces: int | None = None,
    ) -> int:
        """手順とステップを作る。トランザクションの中で呼ぶ。

        Args:
            procedure: 手順。
            steps: ステップ。ops は操作の id。
            state: 状態。
            decided_at: 決めた日時。
            replaces: 置き換える手順の id。

        Returns:
            作った手順の id。
        """
        procedure_id = self._next_id("Procedure")
        first_step = self._next_id("Step")
        self._create(
            "Procedure",
            [
                {
                    **asdict(procedure),
                    "terms": index_terms(procedure.search_index),
                    "id": procedure_id,
                    "state": state,
                    "decided_at": decided_at,
                }
            ],
        )
        step_ids = range(first_step, first_step + len(steps))
        self._create(
            "Step",
            [
                {
                    "id": i,
                    "name": s.name,
                    "skill": s.skill,
                    "body": s.body,
                    "result": s.result,
                    "note": "",
                }
                for i, s in zip(step_ids, steps, strict=True)
            ],
        )
        self._create(
            "HAS_STEP",
            [{"a": procedure_id, "b": i, "seq": seq} for seq, i in enumerate(step_ids, 1)],
        )
        self._create(
            "FROM_OP",
            [
                {"a": i, "b": op}
                for i, s in zip(step_ids, steps, strict=True)
                for op in dict.fromkeys(s.ops)
            ],
        )
        if replaces is not None:
            self._rows(
                "MATCH (p:Procedure {id: $old}) SET p.replaced_by = $new",
                old=replaces,
                new=procedure_id,
            )
        return procedure_id

    def _add_ops(self, run_id: int, ops: Sequence[NewOp], *, after: int | None) -> int:
        """操作を作り、run につなぎ、渡した順に「次はこれ」でつなぐ。トランザクションの中で呼ぶ。

        Args:
            run_id: 実行の id。
            ops: 操作。既にある trace と、この中で 2 回目に出た trace は飛ばす。
            after: 最初の操作の前につなぐ操作の id。None ならつながない。

        Returns:
            入れた操作の数。
        """
        known = self.known_traces([op.trace for op in ops])
        fresh = []
        for op in ops:
            if op.trace not in known:
                known.add(op.trace)
                fresh.append(op)
        first = self._next_id("Op")
        op_ids = list(range(first, first + len(fresh)))
        self._create("Op", [{**asdict(op), "id": i} for i, op in zip(op_ids, fresh, strict=True)])
        self._create("IN_RUN", [{"a": i, "b": run_id} for i in op_ids])
        chain = ([after] if after is not None else []) + op_ids
        self._create("NEXT", [{"a": a, "b": b} for a, b in pairwise(chain)])
        return len(fresh)

    def _ops(self, match: str, **params: object) -> list[Op]:
        """操作を読む。

        Args:
            match: 操作を o として当てる MATCH の句。
            **params: 句に渡す値。

        Returns:
            操作。順番（seq）の小さい順（同じなら id の小さい順）。
        """
        rows = self._rows(f"{match} RETURN properties(o) AS p ORDER BY o.seq, o.id", **params)
        return [Op(**{name: row["p"].get(name) for name in _OP_FIELDS}) for row in rows]

    def _create(self, what: str, rows: Sequence[Mapping[str, object]]) -> None:
        """ノードか関係を、行の数だけ作る。

        Args:
            what: ノードのラベルか、関係の種類。
            rows: 作るものの値。値が None の欄は書かない（relate では「無い」と同じ）。
        """
        if rows:
            self._rows(
                _CREATE[what],
                rows=[{k: v for k, v in row.items() if v is not None} for row in rows],
            )


def _procedure(p: Mapping[str, Any]) -> Procedure:
    """保存先のプロパティから手順を作る。

    Args:
        p: 手順のノードのプロパティ。

    Returns:
        手順。無い欄は None、根拠の主張は空。
    """
    return Procedure(
        id=p["id"],
        task=p["task"],
        state=p["state"],
        made_at=p["made_at"],
        decided_at=p.get("decided_at"),
        used_at=p.get("used_at"),
        used_ok_at=p.get("used_ok_at"),
        claims=tuple(p.get("claims") or ()),
        recheck_days=p.get("recheck_days"),
        replaced_by=p.get("replaced_by"),
    )


def _most(counts: Counter[str]) -> str:
    """いちばん多く出た値を返す。

    Args:
        counts: 値ごとの回数。

    Returns:
        回数の多い値。同数なら並びの先の値。空なら空文字。
    """
    return min(counts, key=lambda value: (-counts[value], value)) if counts else ""
