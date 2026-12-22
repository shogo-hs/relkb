"""手順を配る。採用済みの手順をファイルに書き出し（out）、相手がくれたファイルを下書きとして取り込む（in）。

ファイルの形と検査は services/sharing.py。書き出すときは主張の保存先と操作の記録の保存先の 2 つを読み、
取り込むときは操作の記録の保存先にだけ書く（根拠の主張は、相手の主張として見せるだけで覚えない）。
"""

from collections.abc import Sequence
from dataclasses import dataclass, fields, replace

from relkb.application.services.op_inputs import OpReader
from relkb.application.services.replies import Clock, Reply, flat, local_now, rejection, wrap
from relkb.application.services.sharing import (
    MAX_FILE,
    Shared,
    SharedClaim,
    dump,
    load,
    masked,
    vocab_conflicts,
)
from relkb.domain.entities.operations import NewOp, NewProcedure, NewStep, Op, Seen
from relkb.domain.entities.records import Claim
from relkb.domain.services.procedures import is_live, procedure_index
from relkb.domain.services.rules import Problem, Rejected, refuse
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.ops_store import OpsStore
from relkb.ports.outbound.shared_files import SharedFileError, SharedFiles
from relkb.ports.outbound.store import Store

# 配られた操作の trace の頭。作った人の trace をそのまま入れると、自分に配ったときに自分の記録とぶつかる
SHARED_TRACE = "shared:"
_NEW_OP_FIELDS = tuple(field.name for field in fields(NewOp))


@dataclass(frozen=True)
class ShareRequest:
    """share_procedure の入力。"""

    direction: str
    # out で書き出す手順の id（p12）
    id: str | None = None
    # in で読むファイルのパス
    path: str | None = None


class ShareProcedure:
    """「手順を配る」のユースケース。"""

    def __init__(
        self, ops: OpsStore, claims: Store, files: SharedFiles, clock: Clock = local_now
    ) -> None:
        """使う保存先と、ファイルの置き場を受け取る。

        Args:
            ops: 操作の記録の保存先。
            claims: 主張の保存先（根拠にした主張の本文と出所を読む）。
            files: 配るファイルの置き場。
            clock: 今の日時を返す関数。
        """
        self._ops = ops
        self._claims = claims
        self._files = files
        self._clock = clock

    def __call__(self, request: ShareRequest) -> Reply:
        """手順を書き出すか、取り込む。

        Args:
            request: 入力。

        Returns:
            out は書いたファイルのパス、in は作った手順の id と、取り込んだ側の記録との突き合わせ。
            direction が out・in でないとき、out に id が無い・in に path が無いとき、out の手順が
            無い・採用済みでないとき、in のファイルが読めない・形が違う・語彙が食い違う・既に取り込んだ
            ときは拒否。
        """
        reader = OpReader(self._clock().date())
        procedure_id = 0
        if request.direction == "out" and request.id is not None:
            procedure_id = reader.ref(request.id, "p")
        elif request.direction != "in" or request.path is None:
            reader.problems.append(
                Problem(
                    "bad_value",
                    tr("direction=out なら id（例: p3）、direction=in なら path を渡す"),
                )
            )
        try:
            reader.check()
            if request.direction == "out":
                return self._out(procedure_id)
            return self._in(request.path or "")
        except Rejected as rejected:
            return rejection(rejected)

    def _out(self, procedure_id: int) -> Reply:
        """採用済みの手順を、ファイルに書き出す。

        Args:
            procedure_id: 手順の id。

        Returns:
            書いたファイルのパスと、入れたものの数。

        Raises:
            Rejected: 手順が無い・置き換えられた（not_found）、採用済みでない（not_adopted）、
                書けない（write_failed）とき。
        """
        found = [p for p in self._ops.procedures([procedure_id]) if is_live(p)]
        if not found:
            raise refuse(
                "not_found", tr(t"p{procedure_id} という手順は無い（置き換えられたものを含む）")
            )
        procedure = found[0]
        if procedure.state != "adopted":
            raise refuse(
                "not_adopted", tr(t"p{procedure_id} は採用済みでない。配れるのは採用済みの手順だけ")
            )
        steps = self._ops.steps(procedure_id)
        ops = [self._ops.op(i) for i in dict.fromkeys(i for s in steps for i in s.ops)]
        kept = [op for op in ops if op is not None]
        claims = [c for c in self._claims.claims(procedure.claims) if c.closed_at is None]
        shared = masked(self._shared(procedure.task, steps, kept, claims))
        try:
            path = self._files.write(f"p{procedure_id}.json", dump(shared))
        except SharedFileError as error:
            raise refuse("write_failed", str(error)) from None
        skipped = len(procedure.claims) - len(claims)
        lines = [
            tr(t"p{procedure_id} を書き出した: {path}"),
            tr(t"ステップ {len(steps)} 件・操作 {len(kept)} 件・根拠の主張 {len(claims)} 件")
            + (tr(t"（閉じた・無い主張 {skipped} 件は入れていない）") if skipped else ""),
            tr(
                "渡す前に、ファイルの中を人が目で確かめる。秘密に見える値は *** に伏せたが、漏れはありうる。",
                "コマンドのパスや機械の名前はそのまま入る",
            ),
            tr("このファイルを相手に渡す。相手は share_procedure(direction=in, path=…) で取り込む"),
        ]
        return Reply(ok=True, text="\n".join(lines))

    def _shared(
        self, task: str, steps: Sequence[NewStep], ops: Sequence[Op], claims: Sequence[Claim]
    ) -> Shared:
        """書き出す中身を作る。

        Args:
            task: 業務の名前。
            steps: 手順のステップ（ops は操作の id）。
            ops: 元の操作（記録の順）。
            claims: 根拠にした、有効な主張。

        Returns:
            配る中身。ステップの ops はファイルの中の順番（1 から）、環境と作った人はいちばん最初の
            操作の実行のもの（操作が無ければ空）。語彙とダメだった記録は、手順の操作の名前のものだけで、
            ダメだった記録は、この業務の実行のものに限る（よその業務の理由の文を渡さない）。
        """
        position = {op.id: n for n, op in enumerate(ops, 1)}
        run = self._ops.run_of(ops[0].id) if ops else None
        names = {op.name for op in ops}
        locators = self._claims.locators([cite.source for c in claims for cite in c.cites])
        return Shared(
            task=task,
            who=run.who if run else "",
            env=run.env if run else "",
            env_kind=run.env_kind if run else "",
            # Step のまま入れると、保存先の id と注まで書き出す
            steps=tuple(
                NewStep(
                    s.name,
                    s.skill,
                    s.body,
                    s.result,
                    tuple(position[i] for i in s.ops if i in position),
                )
                for s in steps
            ),
            ops=tuple(
                NewOp(**{**{f: getattr(op, f) for f in _NEW_OP_FIELDS}, "seq": position[op.id]})
                for op in ops
            ),
            # パターンは相手が受け取らない（load）ので、書き出さない
            vocab=tuple(replace(e, raw="") for e in self._ops.vocab() if e.name in names),
            claims=tuple(
                SharedClaim(
                    text=c.text,
                    sources=tuple(dict.fromkeys(locators[cite.source] for cite in c.cites)),
                )
                for c in claims
            ),
            failures=tuple(f for f in self._ops.failures(task=task) if f.name in names),
        )

    def _in(self, path: str) -> Reply:
        """相手がくれたファイルを読み、配られた操作と、未の手順を作る。

        Args:
            path: ファイルのパス。

        Returns:
            作った手順の id、取り込んだ側の記録との突き合わせ、渡された根拠と相手のダメだった記録。

        Raises:
            Rejected: 読めない（read_failed）、形が違う（bad_file ほか）、語彙が食い違う
                （vocab_conflict）、既に取り込んだ（already_shared）とき。
        """
        try:
            text = self._files.read(path, MAX_FILE).decode("utf-8")
        except SharedFileError as error:
            raise refuse("read_failed", str(error)) from None
        except UnicodeDecodeError:
            raise refuse("bad_file", tr(t"{path} は UTF-8 のテキストでない")) from None
        shared = load(text)
        mine = self._ops.vocab()
        conflicts = vocab_conflicts(mine, shared.vocab)
        if conflicts:
            raise Rejected(conflicts)
        ops = [replace(op, trace=SHARED_TRACE + op.trace) for op in shared.ops]
        if ops and self._ops.known_traces([op.trace for op in ops]):
            raise refuse("already_shared", tr(t"{path} の操作は既に取り込んである"))
        known = {entry.name for entry in mine}
        new_vocab = [entry for entry in shared.vocab if entry.name not in known]
        self._ops.add_vocab(new_vocab)
        now = to_stamp(self._clock())
        draft = NewProcedure(shared.task, now, (), None, procedure_index(shared.task, shared.steps))
        procedure_id = self._ops.add_shared(draft, shared.steps, ops)
        lines = [
            tr(t"p{procedure_id} を未の手順として作った（配られた手順。操作 {len(ops)} 件）"),
            tr("採るかは人が決める（read_ops の view=steps で読む）"),
        ]
        if new_vocab:
            lines.append(
                tr(
                    "相手の語彙は名前だけを足した。自分の記録に自動で当てるなら、ingest_run の vocab に",
                    "同じ名前・種類で raw（パターン）を付けて渡す",
                )
            )
        return Reply(
            ok=True, text="\n".join(lines + wrap(self._matched(shared) + _received(shared)))
        )

    def _matched(self, shared: Shared) -> list[str]:
        """取り込んだ側の記録で、ステップの元の操作が通るかを突き合わせる（read_ops の check と同じ集計）。

        Args:
            shared: 読んだ中身。

        Returns:
            ステップごとに、取り込んだ側のどこかの環境で最後にダメだった操作の行と、取り込んだ側に
            記録の無い操作の行（「分からない」。通るとは言わない）。
        """
        names = {op.seq: op.name for op in shared.ops}
        seen: dict[str, list[Seen]] = {}
        for s in self._ops.seen():
            seen.setdefault(s.name, []).append(s)
        reasons = {(f.env, f.name): f.reason for f in self._ops.failures()}
        lines = [tr("突き合わせ（この保存先の記録で、ステップの元の操作が通るか）:")]
        for seq, step in enumerate(shared.steps, 1):
            head = f"   {seq}. {flat(step.name)}: "
            for name in dict.fromkeys(names[i] for i in step.ops):
                records = seen.get(name, [])
                if not records:
                    lines.append(tr(t"{head}{flat(name)} は分からない（記録が無い）"))
                lines += [
                    tr(
                        t"{head}⚠ {flat(name)} は {flat(s.env)} で最後にダメだった",
                        t"（{flat(reasons.get((s.env, name), ''))}）",
                    )
                    for s in records
                    if _failed_last(s)
                ]
        if len(lines) == 1:
            lines.append(tr("   どのステップの元の操作も、この保存先の記録では最後に通っている"))
        return lines


def _failed_last(seen: Seen) -> bool:
    """その環境での、その名前の操作のいちばん新しい結果がダメだったかを返す。

    Args:
        seen: 環境と名前の組の回数と最後の日時。

    Returns:
        ダメだった日時が通った日時より新しい（通ったことが無い）なら真。
    """
    return seen.last_failed is not None and (
        seen.last_ok is None or seen.last_failed > seen.last_ok
    )


def _received(shared: Shared) -> list[str]:
    """渡された根拠と、作った人の環境でダメだった記録の行を作る。どちらも保存しない（資料として見せる）。

    Args:
        shared: 読んだ中身。

    Returns:
        行。根拠は、こちらでも使うなら出所を確かめて remember で覚える。
    """
    lines = []
    if shared.claims:
        lines.append(
            tr("渡された根拠（こちらの主張ではない。使うなら出所を確かめて remember で覚える）:")
        )
        lines += [
            tr(t"   {flat(claim.text)}（出所: {tr('、').join(map(flat, claim.sources))}）")
            for claim in shared.claims
        ]
    if shared.failures:
        lines.append(tr("作った人の記録でダメだった操作:"))
        lines += [
            tr(t"   {flat(f.env)} {flat(f.name)}: ✗{f.times} 回 / {flat(f.reason)}")
            for f in shared.failures
        ]
    return lines
