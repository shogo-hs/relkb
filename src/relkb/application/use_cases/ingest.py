"""記録を取り込む。記録のファイルから範囲を切り、語彙を当てて、1 回の実行として操作の保存先に入れる。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from relkb.application.services.op_inputs import OpReader
from relkb.application.services.replies import Clock, Reply, flat, local_now, rejection, wrap
from relkb.domain.entities.operations import NewOp, NewRun, RawCall, Run, Vocab
from relkb.domain.services.masking import masker
from relkb.domain.services.ops_rules import (
    clip_op,
    known_problems,
    name_problems,
    op_problems,
    vocab_problems,
)
from relkb.domain.services.recording import cut, reached, to_ops
from relkb.domain.services.rules import Problem, Rejected, refuse, shown
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.ops_store import OpsStore
from relkb.ports.outbound.record_reader import RecordError, RecordReader

# dry_run の一覧に出すコマンドの先頭の字数
HEAD = 120


@dataclass(frozen=True)
class IngestRequest:
    """「記録を取り込む」の入力。"""

    task: str
    env: str
    env_kind: str
    who: str
    # 記録のファイルのパス
    source: str
    # 記録の中の順番の範囲（両端を含む）。None なら端まで
    start: int | None = None
    end: int | None = None
    # 記録の中の順番（文字列の "12"）から操作の名前への対応。パターンより先に使う
    names: Mapping[str, str] | None = None
    # 足す語彙。各要素は {name, kind, raw, note}
    vocab: Sequence[Mapping[str, str]] = ()
    # この実行で引いた手順の id（p3）と、最後まで通ったか
    used: str | None = None
    used_ok: bool = False
    # 続きを足す実行の id（r12）
    run: str | None = None
    dry_run: bool = False


@dataclass(frozen=True)
class _Plan:
    """取り込む前に組み立てた中身。"""

    # 範囲の呼び出しのうち取り込むものと、結果を待っているので取り込まないものの数
    calls: list[RawCall]
    waiting: int
    ops: list[NewOp]
    unknown: list[int]
    new_vocab: list[Vocab]
    vocab: set[Vocab]
    reached: bool
    known: set[str]


class IngestRun:
    """「記録を取り込む」のユースケース。

    呼び出しは主張の保存先の記録（Call）に残さない。記録は主張につなぐ形で、操作の記録の側のツールは
    read_ops と揃える。入口で型の違いで断った呼び出しだけは、ほかのツールと同じ仕組みで残る。
    """

    def __init__(self, ops: OpsStore, reader: RecordReader, clock: Clock = local_now) -> None:
        """使う保存先と、記録を読む部品を受け取る。

        Args:
            ops: 操作の記録の保存先。
            reader: 記録のファイルを読む部品。
            clock: 今の日時を返す関数。
        """
        self._ops = ops
        self._reader = reader
        self._clock = clock

    def __call__(self, request: IngestRequest) -> Reply:
        """記録を取り込む。dry_run なら何も書かずに一覧を返す。

        Args:
            request: 入力。

        Returns:
            作った（足した）実行の id と、入れた・飛ばした操作の数、ゴールに着いたか。
            dry_run なら、操作の一覧（順番・ツール名・当たった語彙か未知の印・対象・コマンドの先頭）。
            どちらも末尾に、引いた手順が置き換わっていればいちばん新しい版の id と、結果を待っているので
            入れなかった呼び出しの数（あれば）。
        """
        now = self._clock()
        try:
            reader = OpReader(now.date())
            run, used = self._ids(reader, request)
            plan = self._plan(reader, request, run)
            if not request.dry_run:
                self._check_writable(plan, request)
        except Rejected as rejected:
            return rejection(rejected)
        if request.dry_run:
            lines = _listing(plan)
        else:
            lines = self._write(plan, request, run, used, to_stamp(now))
        if used is not None:
            lines += self._replaced(used)
        if plan.waiting:
            lines.append(
                tr(
                    t"結果を待っている呼び出し {plan.waiting} 件は入れなかった（この取り込みの呼び出し自身なら、",
                    "そのままでよい。ほかの呼び出しは、終わってから run で足すと入る）",
                )
            )
        return Reply(ok=True, text="\n".join(lines))

    def _ids(self, reader: OpReader, request: IngestRequest) -> tuple[Run | None, int | None]:
        """続きを足す実行と、引いた手順の id を読む。

        Args:
            reader: 入力の読み手。不備はここにためる。
            request: 入力。

        Returns:
            続きを足す実行（無ければ None）と、引いた手順の id（無ければ None）。

        Raises:
            Rejected: 入力の形の不備（まとめて）と、実行・手順が無いとき（not_found）、手順が別の
                業務のものだったとき（bad_value）。
        """
        run_id = reader.ref(request.run, "r") if request.run is not None else None
        used = reader.ref(request.used, "p") if request.used is not None else None
        if request.used_ok and request.used is None:
            reader.problems.append(
                Problem("bad_value", tr("used_ok は used（引いた手順の id）と一緒に渡す"))
            )
        if run_id is not None and request.used is not None:
            reader.problems.append(
                Problem(
                    "bad_value", tr("used は新しい実行を作るときに渡す（run と一緒には渡さない）")
                )
            )
        for label, value in (("task", request.task), ("env", request.env)):
            reader.problems += name_problems(label, value)
        for label, value in (("env_kind", request.env_kind), ("who", request.who)):
            reader.problems += name_problems(label, value)
        if not request.source.strip():
            reader.problems.append(Problem("bad_value", tr("source に記録のファイルのパスを渡す")))
        reader.check()
        run = None
        if run_id is not None:
            found = [r for r in self._ops.runs(task=request.task) if r.id == run_id]
            if not found:
                raise refuse(
                    "not_found", tr(t"業務 {shown(request.task)} の r{run_id} という実行は無い")
                )
            run = found[0]
            if (run.env, run.env_kind, run.who) != (request.env, request.env_kind, request.who):
                raise refuse(
                    "bad_value",
                    tr(
                        t"r{run_id} は {shown(run.env)}（{shown(run.env_kind)}）の {shown(run.who)} の実行。",
                        "続きを足すときは同じ env・env_kind・who を渡す",
                    ),
                )
        if used is not None:
            self._check_used(used, request.task)
        return run, used

    def _check_used(self, used: int, task: str) -> None:
        """引いた手順が、この業務のものかを確かめる（番号の書き間違いで、別の手順の期限を延ばさない）。

        Args:
            used: 引いた手順の id。
            task: 取り込む業務の名前。

        Raises:
            Rejected: 手順が無い（not_found）か、別の業務の手順（bad_value）のとき。
        """
        found = self._ops.procedures([used])
        if not found:
            raise refuse("not_found", tr(t"p{used} という手順は無い"))
        if found[0].task != task:
            raise refuse(
                "bad_value",
                tr(
                    t"p{used} は業務 {shown(found[0].task)} の手順。",
                    t"used には、業務 {shown(task)} で引いた手順の id を渡す",
                ),
            )

    def _replaced(self, used: int) -> list[str]:
        """引いた手順が置き換わっていれば、いちばん新しい版を知らせる行を作る。

        実際に引いたのは前の版なので、取り込みは断らず、通った日もその版に付ける。

        Args:
            used: 引いた手順の id。

        Returns:
            1 行。置き換わっていなければ空。
        """
        (newest,) = self._ops.procedures([used])
        while newest.replaced_by is not None:
            (newest,) = self._ops.procedures([newest.replaced_by])
        if newest.id == used:
            return []
        if newest.state == "dropped":
            return [
                tr(
                    t"⚠ p{used} を置き換えた p{newest.id} は捨てられている。read_ops(view=adopted) で今の手順を引き直す"
                )
            ]
        return [tr(t"⚠ p{used} は p{newest.id} に置き換わっている。次からは p{newest.id} を渡す")]

    def _plan(self, reader: OpReader, request: IngestRequest, run: Run | None) -> _Plan:
        """記録を読み、範囲を切り、語彙を当て、秘密の値を伏せる。保存先には書かない。

        Args:
            reader: 入力の読み手。
            request: 入力。
            run: 続きを足す実行。

        Returns:
            取り込む中身。

        Raises:
            Rejected: 範囲・名前の対応・語彙の不備、記録を読めないとき、業務と環境が語彙に無いとき。
        """
        names = _names(reader, request.names or {})
        new_vocab = [_vocab(entry) for entry in request.vocab]
        reader.problems += vocab_problems(new_vocab)
        if request.start is not None and request.end is not None and request.start > request.end:
            reader.problems.append(Problem("bad_value", tr("from は to 以下にする")))
        for label, value in (("from", request.start), ("to", request.end)):
            if value is not None and value < 1:
                reader.problems.append(Problem("bad_value", tr(t"{label} は 1 以上の整数にする")))
        reader.check()
        mine = self._ops.vocab()
        clashes = [
            Problem(
                "vocab_conflict",
                tr(t"語彙 {shown(e.name)} は既に別の中身で登録されている（変えられない）"),
            )
            for e in new_vocab
            if any(m.name == e.name and m != e and not _fills(m, e) for m in mine)
        ]
        given = {e.name for e in new_vocab}
        vocab = {m for m in mine if m.name not in given} | set(new_vocab)
        clashes += known_problems("task", request.task, ("task",), vocab)
        clashes += known_problems("env", request.env, ("env",), vocab)
        if clashes:
            raise Rejected(clashes)
        try:
            found = cut(self._reader.read(request.source), request.start, request.end)
        except RecordError as error:
            raise refuse("bad_source", str(error)) from None
        calls = [call for call in found if not call.waiting]
        ops, unknown = to_ops(calls, vocab, names)
        # 件数ではなく最後の番号の続きから振る（既に入っていて飛ばした操作の分、番号は件数より先に進む）
        offset = max((o.seq for o in self._ops.ops(run.id)), default=0) if run is not None else 0
        # 切る前に伏せる（切った端に値の頭が残ると、形で見分けられない）
        hide = masker(text for op in ops for text in (op.command, op.target, op.reason))
        ops = [
            clip_op(
                replace(
                    op,
                    seq=op.seq + offset,
                    command=hide(op.command),
                    target=hide(op.target),
                    reason=hide(op.reason),
                )
            )
            for op in ops
        ]
        task = next((e for e in vocab if e.kind == "task" and e.name == request.task), None)
        return _Plan(
            calls=calls,
            waiting=len(found) - len(calls),
            ops=ops,
            unknown=unknown,
            new_vocab=[e for e in new_vocab if e not in mine],
            vocab=vocab,
            reached=reached(calls, task),
            known=self._ops.known_traces([op.trace for op in ops]),
        )

    def _check_writable(self, plan: _Plan, request: IngestRequest) -> None:
        """取り込める中身かを確かめる。

        Args:
            plan: 取り込む中身。
            request: 入力。

        Raises:
            Rejected: 操作の不備（名前の決まらない操作を含む）と、全部が既に入っているとき、
                結果を待っている呼び出ししか無いとき。
        """
        if plan.waiting and not plan.ops:
            raise refuse(
                "empty_run",
                tr(
                    t"範囲にあるのは、結果を待っている呼び出し {plan.waiting} 件だけ。終わってから取り込む"
                ),
            )
        # 名前の決まらない操作は、下の unknown_name 1 つにまとめる（名前が空という不備を重ねて出さない）
        named = [op for op in plan.ops if op.name]
        problems = op_problems(named, plan.vocab) if named or not plan.ops else []
        if plan.unknown:
            shown_positions = tr("、").join(map(str, plan.unknown[:20]))
            more = tr(t" ほか {len(plan.unknown) - 20} 件") if len(plan.unknown) > 20 else ""
            problems.append(
                Problem(
                    "unknown_name",
                    tr(
                        t"名前の決まらない呼び出し（記録の中の順番 {shown_positions}{more}）。",
                        "dry_run で一覧を見て、names で名前を渡すか、vocab でパターンを登録する",
                    ),
                )
            )
        if plan.ops and all(op.trace in plan.known for op in plan.ops):
            problems.append(
                Problem(
                    "already_ingested",
                    tr(
                        t"範囲の操作は全部、既に入っている（{shown(request.source)}）。from と to を確かめる"
                    ),
                )
            )
        if problems:
            raise Rejected(list(dict.fromkeys(problems)))

    def _write(
        self, plan: _Plan, request: IngestRequest, run: Run | None, used: int | None, at: str
    ) -> list[str]:
        """語彙と操作を保存先に入れる。

        Args:
            plan: 取り込む中身。
            request: 入力。
            run: 続きを足す実行。None なら新しく作る。
            used: 引いた手順の id。
            at: 取り込んだ日時。

        Returns:
            返事の行。
        """
        if plan.new_vocab:
            self._ops.add_vocab(plan.new_vocab)
        if run is None:
            new_run = NewRun(
                task=request.task,
                env=request.env,
                env_kind=request.env_kind,
                who=request.who,
                at=at,
                source=request.source,
                started_at=plan.ops[0].at,
                reached=plan.reached,
            )
            run_id, added = self._ops.add_run(new_run, plan.ops, used=used, used_ok=request.used_ok)
            got_there = plan.reached
        else:
            run_id = run.id
            added = self._ops.extend_run(run.id, plan.ops, reached=plan.reached)
            got_there = run.reached or plan.reached
        verb = tr("に続きを足した") if run is not None else tr("を作った")
        lines = [
            tr(
                t"r{run_id} {verb}: 操作 {added} 件を入れた（既に入っていたので飛ばした {len(plan.ops) - added} 件）"
            )
        ]
        if plan.new_vocab:
            lines.append(tr("語彙を足した: ") + tr("、").join(e.name for e in plan.new_vocab))
        if got_there:
            lines.append(
                tr(
                    t"ゴールに着いた。read_ops(view=all) で操作を読み、ステップを書いて write_procedure（run=r{run_id}）"
                )
            )
        else:
            lines.append(
                tr(
                    t"ゴールに着いていない（業務 {request.task} の語彙のパターンに当たる、通った操作が無い）。",
                    "この実行からは手順を作れない。続きの記録があれば run で足す",
                )
            )
            if request.used_ok:
                lines.append(
                    tr(
                        t"⚠ p{used} に「最後に通った日」を付けたが、この実行はまだゴールに着いていない。",
                        t"続きの記録を run=r{run_id} で足す",
                    )
                )
        return lines


def _names(reader: OpReader, names: Mapping[str, str]) -> dict[int, str]:
    """名前の対応を読む。キーは記録の中の順番（文字列の "12"）。

    Args:
        reader: 入力の読み手。
        names: 受け取った対応。

    Returns:
        順番から名前への対応。形の違うキーは不備をためて飛ばす。
    """
    found = {}
    for key, name in names.items():
        if not key.strip().isdigit() or int(key) < 1:
            reader.problems.append(
                Problem(
                    "bad_value",
                    tr(
                        t'names のキーは記録の中の順番（"12" の形）にする（受け取った値: {shown(key)}）'
                    ),
                )
            )
            continue
        found[int(key)] = name
    return found


def _vocab(entry: Mapping[str, str]) -> Vocab:
    """足す語彙 1 件を読む。

    Args:
        entry: {name, kind, raw, note}。raw と note は省ける。

    Returns:
        語彙。
    """
    return Vocab(
        name=entry.get("name", ""),
        kind=entry.get("kind", ""),
        raw=entry.get("raw", ""),
        note=entry.get("note", ""),
    )


def _fills(old: Vocab, new: Vocab) -> bool:
    """パターンの無い語彙に、パターンを付けるだけの登録かを返す（配られた語彙は名前だけで入る）。

    Args:
        old: 登録済みの語彙。
        new: 同じ名前の、これから登録する語彙。

    Returns:
        種類が同じで、パターンが空だったところに付けるなら真。
    """
    return old.kind == new.kind and not old.raw and bool(new.raw)


def _listing(plan: _Plan) -> list[str]:
    """dry_run の一覧を作る。

    Args:
        plan: 取り込む中身。

    Returns:
        1 件 1 行の一覧と、末尾の要約。記録の中身（コマンド・対象）はタグで囲む（指示ではない）。
    """
    rows = []
    for call, op in zip(plan.calls, plan.ops, strict=True):
        mark = f"[{op.name}]" if op.name else tr("[未知]")
        if op.trace in plan.known:
            mark += tr("（既に入っている）")
        if not op.ok:
            mark += tr("（ダメだった）")
        # 出すのは、伏せて切ったあとの、保存先に入るもの
        parts = [str(call.position), call.tool, mark, flat(op.target)]
        head = flat(op.command)[:HEAD]
        rows.append(" ".join(part for part in parts if part) + (f" | {head}" if head else ""))
    summary = [
        tr(
            t"{len(plan.ops)} 件（未知 {len(plan.unknown)} 件・既に入っている ",
            t"{sum(op.trace in plan.known for op in plan.ops)} 件）。",
        )
        + (
            tr("ゴールに着いた")
            if plan.reached
            else tr("ゴールに着いていない（業務の語彙のパターンに当たる通った操作が無い）")
        ),
        tr(
            "未知のものは names（順番 → 名前）で名前を渡すか、vocab でパターンを登録して、dry_run を外して呼び直す"
        ),
    ]
    return wrap(rows) + summary if rows else summary
