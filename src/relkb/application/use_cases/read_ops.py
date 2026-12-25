"""操作の記録と手順を読む。view ごとに、操作・ダメだった操作・下書き・採用済み・語彙・繰り返しを返す。"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, tzinfo
from functools import cache

from relkb.application.services.op_inputs import OpReader
from relkb.application.services.quotes import Texts
from relkb.application.services.replies import (
    Clock,
    Reply,
    flat,
    local_now,
    overdue_check,
    reached,
    rejection,
    wrap,
    zone_of,
)
from relkb.domain.entities.operations import (
    ORIGINS,
    RESULTS,
    STATES,
    VOCAB_KINDS,
    Failure,
    Op,
    Procedure,
    Run,
    Seen,
    Step,
    StepTally,
    Vocab,
)
from relkb.domain.entities.records import Claim
from relkb.domain.services.freshness import stale_claims
from relkb.domain.services.procedures import (
    DIFFERENT_BELOW,
    REPEAT_TIMES,
    is_live,
    is_overdue,
    recheck_due,
    retired_since,
    step_overlap,
)
from relkb.domain.services.rules import MAX_QUERY, Problem, Rejected, refuse
from relkb.domain.services.tokenize import search_terms
from relkb.domain.value_objects.dates import stamp_day
from relkb.domain.value_objects.names import normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocReader
from relkb.ports.outbound.ops_store import OpsStore
from relkb.ports.outbound.store import Store

VIEWS = ("all", "failed", "steps", "adopted", "vocab", "repeats")
DEFAULT_LIMIT = 20
# 1 回の実行の操作を 1 回で読み切れる数（実測で 1 セッション 116 件）
MAX_LIMIT = 200
# 一覧では、コマンドを先頭のこの字数に切る（全文は op で 1 件ずつ引く）
PREVIEW = 120
# 全文検索で当てる手順の数。絞り込みの前に取る
_SEARCH_FETCH = 500


@dataclass(frozen=True)
class ReadOpsRequest:
    """read_ops の入力。"""

    task: str | None = None
    q: str | None = None
    env: str | None = None
    view: str = "all"
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    op: str | None = None
    check: Sequence[Mapping[str, str]] = ()


class ReadOps:
    """「操作の記録と手順を読む」のユースケース。読むだけで、何も書かない。"""

    def __init__(
        self, store: OpsStore, claims: Store, docs: DocReader, clock: Clock = local_now
    ) -> None:
        """使う保存先を受け取る。

        Args:
            store: 操作の記録の保存先。
            claims: 主張の保存先。採用済みの手順の根拠の主張が、閉じた・見つからない・要再確認かを見るのに使う。
            docs: 文書の置き場。根拠の主張の期限を数えるとき、まとめの出所を見分けるのに使う。
            clock: 今の日時を返す関数。期限と「通ってから何日」を数えるのに使う。
        """
        self._store = store
        self._claims = claims
        self._docs = docs
        self._clock = clock

    def __call__(self, request: ReadOpsRequest) -> Reply:
        """操作の記録か手順を、view に応じた行で返す。op を渡せば操作 1 件の全文、check を渡せば環境ごとの突き合わせを返す。

        Args:
            request: 入力。

        Returns:
            中身の行をタグで囲んだ返事。view が決まった値でないとき、op の id の形が違うとき、
            op と check を両方渡したとき、q が長すぎるとき、op の操作が無いときは拒否。
        """
        today = self._clock().date()
        reader = OpReader(today)
        op_id = reader.ref(request.op, "o") if request.op is not None else None
        pairs = reader.pairs(request.check)
        if request.view not in VIEWS:
            reader.problems.append(
                Problem("bad_value", tr(t"view は {tr('・').join(VIEWS)} のどれかにする"))
            )
        if op_id is not None and pairs:
            reader.problems.append(Problem("bad_value", tr("op と check は一緒に渡さない")))
        if request.q is not None and len(request.q) > MAX_QUERY:
            reader.problems.append(Problem("too_long", tr(t"q は {MAX_QUERY:,} 字までにする")))
        try:
            reader.check()
            if op_id is not None:
                lines = self._op(op_id)
            elif pairs:
                lines = self._check(pairs, today)
            else:
                lines = getattr(self, f"_{request.view}")(request, today)
        except Rejected as rejected:
            return rejection(rejected)
        return Reply(ok=True, text="\n".join(lines))

    def _op(self, op_id: int) -> list[str]:
        """操作 1 件を、コマンドの全文と一緒に返す。

        Args:
            op_id: 操作の id。

        Returns:
            返事の行。

        Raises:
            Rejected: 無い id のとき（not_found）。
        """
        found = self._store.op(op_id)
        if found is None:
            raise refuse("not_found", tr(t"o{op_id} という操作は無い"))
        lines = [
            _op_line(found),
            tr(
                t"   日時 {found.at} / {tr(ORIGINS[found.origin])} / ",
                t"{tr('状態を変える') if found.changes else tr('状態を変えない')} / trace {flat(found.trace)}",
            ),
        ]
        if found.reason:
            lines.append(tr(t"   理由: {flat(found.reason)}"))
        if found.cut_from is not None:
            lines.append(
                tr(
                    t"   コマンドは元の {found.cut_from} 字を上限で切ってある（そのままでは実行できない）"
                )
            )
        if found.command:
            lines += [tr("   コマンド（全文）:"), *found.command.splitlines()]
        return wrap(lines)

    def _check(self, pairs: Sequence[tuple[str, str]], today: date) -> list[str]:
        """操作の名前と環境の組ごとに、その環境で通ったか・ダメだったかを返す（配る前の突き合わせ）。

        Args:
            pairs: （名前, 環境）の組。
            today: 今日。

        Returns:
            1 組 1 行と、最後がダメだった組の理由。記録が無い組は「分からない」（通るとは言わない）。
        """
        seen = {(s.env, s.name): s for s in self._store.seen()}
        reasons = {(f.env, f.name): f.reason for f in self._store.failures()}
        zone = zone_of(self._clock)
        lines = []
        for name, env in pairs:
            found = seen.get((env, name))
            head = f"{flat(name)} @ {flat(env)}"
            if found is None:
                lines.append(tr(t"{head}: 分からない（この環境でのこの操作の記録が無い）"))
                continue
            lines.append(f"{head}: {_tally(found)} / {_freshness(found, today, zone)}")
            if _last_failed(found):
                lines.append(
                    tr(t"   ⚠ この環境では最後にダメだった: {flat(reasons.get((env, name), ''))}")
                )
        return wrap(lines)

    def _all(self, request: ReadOpsRequest, today: date) -> list[str]:
        """いちばん新しい実行の操作を、順番どおりに返す。q があれば、全部の実行から当たる操作を返す。

        Args:
            request: 入力。業務と環境で実行を絞る。q は名前・対象・コマンドに含まれる文字で操作を絞る。
            today: 今日（使わない。view の関数の形をそろえるため）。

        Returns:
            新しい実行から順に、実行の 1 行と、操作 1 件 1 行（ダメだった操作は理由の行つき）。
        """
        needle = normalize_name(request.q or "")
        runs = self._store.runs(task=request.task, env=request.env, limit=None if needle else 1)
        if not runs:
            return [tr("当たる実行は無い")]
        found = [
            (run.id, o)
            for run in runs
            for o in self._store.ops(run.id)
            if needle in normalize_name(f"{o.name} {o.target} {o.command}")
        ]
        if needle and not found:
            return [tr(t"当たる操作は無い（実行 {len(runs)} 本を見た）")]
        totals = Counter(run_id for run_id, _ in found)
        page, more = _page(found, request)
        lines = []
        for run in runs:
            ops = [o for run_id, o in page if run_id == run.id]
            if ops or not needle:
                lines.append(_run_line(run, totals[run.id]))
            for o in ops:
                lines.append(_op_line(o))
                if not o.ok:
                    lines.append(tr(t"   理由: {flat(o.reason)}"))
        return wrap(lines) + more

    def _failed(self, request: ReadOpsRequest, today: date) -> list[str]:
        """ダメだった操作を、環境と名前の組ごとに、回数と鮮度つきで返す。

        Args:
            request: 入力。q は名前に含まれる文字で絞る。
            today: 今日。

        Returns:
            1 組 2 行（回数と鮮度、いちばん新しい理由）。回数の多い順。
        """

        def find(r: ReadOpsRequest) -> list[Failure]:
            needle = normalize_name(r.q or "")
            found = self._store.failures(task=r.task, env=r.env)
            return [f for f in found if needle in normalize_name(f.name)]

        failures = find(request)
        if not failures:
            return _nothing(
                request, find, tr("ダメだった操作は無い"), tr("当たる、ダメだった操作は無い")
            )
        seen = {(s.env, s.name): s for s in self._store.seen(task=request.task, env=request.env)}
        page, more = _page(failures, request)
        zone = zone_of(self._clock)
        lines = []
        for failure in page:
            found = seen[failure.env, failure.name]
            lines.append(
                f"{flat(failure.env)} {flat(failure.name)}: {_tally(found)} / {_freshness(found, today, zone)}"
            )
            lines.append(tr(t"   理由: {flat(failure.reason)}"))
        return wrap(lines) + more

    def _steps(self, request: ReadOpsRequest, today: date) -> list[str]:
        """採否を決めていない手順を、新しい順に返す。

        Args:
            request: 入力。q は手順の全文検索で絞る。
            today: 今日。

        Returns:
            手順ごとの行（ステップの列つき）。
        """
        drafts = self._drafts(request)
        if not drafts:
            return _nothing(
                request,
                self._drafts,
                tr("採否を決めていない手順は無い"),
                tr("当たる、採否を決めていない手順は無い"),
            )
        page, more = _page(drafts, request)
        zone = zone_of(self._clock)
        lines = [
            line for p, s, notes in page for line in _procedure_lines(p, s, today, zone, notes)
        ]
        return wrap(lines) + more

    def _drafts(self, request: ReadOpsRequest) -> list[tuple[Procedure, list[Step], list[str]]]:
        """採否を決めていない手順のうち、一覧に出すものを返す。

        採用済みがある業務の下書きは、採用済みのどれともステップの列が大きく違う（一致の割合が
        DIFFERENT_BELOW 未満）ものだけを、印つきで出す（やり方が変わったかもしれない）。下書きのあとで退いた
        手順（retired_since）と近い下書きも出さない（変わったのは採用済みの側で、下書きは前のやり方のまま）。

        Args:
            request: 入力。

        Returns:
            手順と、そのステップと、印の行の組。新しい順。
        """
        names_of = cache(lambda number: [s.name for s in self._store.steps(number)])
        versions = self._store.procedures(task=request.task)
        adopted: dict[str, list[tuple[Procedure, list[str]]]] = {}
        # 比べる相手は q で絞らない。絞ると、採用済みとほぼ同じ下書きが、比べる相手の無いものとして出る
        for p in self._live(replace(request, q=None), "adopted"):
            adopted.setdefault(p.task, []).append((p, names_of(p.id)))
        shown: list[tuple[Procedure, list[Step], list[str]]] = []
        for p in self._live(request, "pending"):
            steps = self._store.steps(p.id)
            if p.task not in adopted:
                shown.append((p, steps, []))
                continue
            names = [s.name for s in steps]
            best, overlap = max(
                ((a, step_overlap(names, a_names)) for a, a_names in adopted[p.task]),
                key=lambda pair: (pair[1], -pair[0].id),
            )
            if overlap < DIFFERENT_BELOW and not any(
                step_overlap(names, names_of(v.id)) >= DIFFERENT_BELOW
                for v in versions
                if v.task == p.task and retired_since(v, p)
            ):
                shown.append((p, steps, [_differs(best, overlap)]))
        return shown

    def _adopted(self, request: ReadOpsRequest, today: date) -> list[str]:
        """採用済みの手順を、最後に通った日の新しい順に返す。期限を過ぎたものと、根拠の主張が頼れないものに印を付ける。

        Args:
            request: 入力。q は手順の全文検索で絞る。
            today: 今日。

        Returns:
            手順ごとの行（ステップの列つき）。通ったことの無い手順は後ろ（作った日の新しい順）。
        """
        found = sorted(
            self._live(request, "adopted"),
            key=lambda p: (p.used_ok_at or "", p.made_at, p.id),
            reverse=True,
        )
        if not found:
            return _nothing(
                request,
                lambda r: self._live(r, "adopted"),
                tr("採用済みの手順は無い"),
                tr("当たる採用済みの手順は無い"),
            )
        page, more = _page(found, request)
        overdue = overdue_check(today, Texts(self._docs), self._claims.locators)
        zone = zone_of(self._clock)
        lines = [
            line
            for p in page
            for line in _procedure_lines(
                p, self._store.steps(p.id), today, zone, _basis_marks(p, self._claims, overdue)
            )
        ]
        return wrap(lines) + more

    def _vocab(self, request: ReadOpsRequest, today: date) -> list[str]:
        """登録済みの語彙を、種類・名前の順に返す。

        Args:
            request: 入力。q は名前に含まれる文字で絞る。
            today: 今日（使わない）。

        Returns:
            語彙 1 つ 1 行。
        """

        def find(r: ReadOpsRequest) -> list[Vocab]:
            needle = normalize_name(r.q or "")
            return [v for v in self._store.vocab() if needle in normalize_name(v.name)]

        entries = find(request)
        if not entries:
            return _nothing(request, find, tr("登録済みの語彙は無い"), tr("当たる語彙は無い"))
        page, more = _page(entries, request)
        lines = [
            f"[{tr(VOCAB_KINDS[v.kind])}] {flat(v.name)}"
            + (tr(t" / 当てる形: {flat(v.raw)}") if v.raw else "")
            + (f" / {flat(v.note)}" if v.note else "")
            for v in page
        ]
        return wrap(lines) + more

    def _repeats(self, request: ReadOpsRequest, today: date) -> list[str]:
        """REPEAT_TIMES 回以上たどったステップを、回数の多い順に返す（スキルやフックにする候補）。

        Args:
            request: 入力。
            today: 今日（使わない）。

        Returns:
            ステップの名前 1 つ 1 行（持っている手順の id と回数つき）。既にスキルを指しているものは、その
            名前を添える。指していないものがあれば、最後に人への聞き方の 1 行。
        """

        def find(r: ReadOpsRequest) -> list[StepTally]:
            return [t for t in self._store.step_tallies(task=r.task) if t.times >= REPEAT_TIMES]

        tallies = find(request)
        if not tallies:
            return _nothing(
                request,
                find,
                tr(t"{REPEAT_TIMES} 回以上出ているステップは無い"),
                tr(t"当たる、{REPEAT_TIMES} 回以上出ているステップは無い"),
            )
        page, more = _page(tallies, request)
        lines = [
            tr(
                t"{flat(t.name)}（{tr('・').join(f'p{i}' for i in t.procedures)}）: {t.times} 回",
            )
            + (tr(t"（スキル {flat(t.skill)} を指している）") if t.skill else "")
            for t in page
        ]
        ask = tr(
            "スキルやフックにするかは人が決める。手順の本文を読み、種類・理由・見込む効果・手間を添えて聞く"
            "（書き方はスキル recording-operations の「スキルやフックにする」）"
        )
        return wrap(lines) + ([ask] if any(not t.skill for t in page) else []) + more

    def _live(self, request: ReadOpsRequest, state: str) -> list[Procedure]:
        """業務と状態で絞った、置き換えられていない手順を返す。q があれば全文検索で絞る。

        Args:
            request: 入力。空の q は、ほかの見方と同じに、絞らないのと同じに扱う。
            state: 状態。

        Returns:
            作った日時の新しい順。
        """
        found = [p for p in self._store.procedures(task=request.task, state=state) if is_live(p)]
        q = (request.q or "").strip()
        if not q:
            return found
        hits = set(self._store.search_procedures(search_terms(q), _SEARCH_FETCH))
        return [p for p in found if p.id in hits]


def _nothing(
    request: ReadOpsRequest,
    find: Callable[[ReadOpsRequest], Sequence[object]],
    nothing: str,
    missed: str,
) -> list[str]:
    """一覧が空のときの 1 行を返す。

    絞ったせいで空なのに「無い」とだけ返すと、まだ 1 件も無いと読まれ、同じ語彙や手順が別の名前で作り直される。

    Args:
        request: 入力。
        find: 入力で絞った一覧を返す関数。
        nothing: 絞らなくても 1 件も無いときの文。
        missed: 絞ったせいで空のときの文。

    Returns:
        絞らなければ在るときは missed とその件数、無ければ nothing。
    """
    total = len(find(replace(request, task=None, q=None, env=None)))
    return [tr(t"{missed}（絞らなければ {total} 件）") if total else nothing]


def _page[T](items: Sequence[T], request: ReadOpsRequest) -> tuple[Sequence[T], list[str]]:
    """一覧を、offset と limit で切る。

    Args:
        items: 一覧の全部。
        request: 入力。limit は 1〜MAX_LIMIT に、offset は 0 以上に丸める。

    Returns:
        切った一覧と、続きがあるときの知らせの行（付けないと、切られたのか全部なのかを区別できない）。
    """
    limit, offset = max(1, min(request.limit, MAX_LIMIT)), max(0, request.offset)
    rest = len(items) - offset - limit
    more = (
        [tr(t"続きがある（残り {rest} 件。offset={offset + limit} で次を読む）")]
        if rest > 0
        else []
    )
    return items[offset : offset + limit], more


def _run_line(run: Run, total: int) -> str:
    """実行を 1 行で書く。

    Args:
        run: 実行。
        total: 操作の数（q で絞ったあと）。

    Returns:
        `r3 業務 / 環境（種類） / 誰 / 最初の操作の日時 / ゴール / 操作の数` の形。
    """
    goal = tr("ゴールに着いた") if run.reached else tr("ゴールに着いていない")
    return tr(
        t"r{run.id} {flat(run.task)} / {flat(run.env)}（{flat(run.env_kind)}） / {flat(run.who)} / ",
        t"{run.started_at} から / {goal} / 操作 {total} 件",
    )


def _op_line(found: Op) -> str:
    """操作を 1 行で書く。コマンドは先頭 PREVIEW 字まで。

    Args:
        found: 操作。

    Returns:
        `o12 #3 ✓ 名前 対象: コマンド` の形。✓ は通った、✗ はダメだった、－ は配られた（結果を持たない）。
    """
    # 配られた操作は結果を持たない
    mark = tr("－") if found.origin == "shared" else "✓" if found.ok else "✗"
    line = f"o{found.id} #{found.seq} {mark} {flat(found.name)}"
    if found.target:
        line += f" {flat(found.target)}"
    command = flat(found.command)
    if command:
        line += ": " + (command if len(command) <= PREVIEW else command[:PREVIEW] + "…")
    return line


def _tally(found: Seen) -> str:
    """通った回数とダメだった回数を書く。

    Args:
        found: 環境と名前の組の回数。

    Returns:
        `✓5 回・✗2 回` の形。
    """
    return tr(t"✓{found.ok_times} 回・✗{found.failed_times} 回")


def _freshness(found: Seen, today: date, zone: tzinfo | None) -> str:
    """鮮度の 3 列（最後に通った日・最後にダメだった日・最後に通ってから何日）を書く。

    Args:
        found: 環境と名前の組の回数と最後の日時。
        today: 今日。
        zone: 日時を日付にするタイムゾーン（zone_of の返り値。今日と同じもの）。

    Returns:
        `最後に通った 2026-11-28 / 最後にダメ 2026-11-27 / 通ってから 3 日` の形。無い列は「なし」。
    """
    ok = stamp_day(found.last_ok or "", zone)
    failed = stamp_day(found.last_failed or "", zone)
    days = tr(t"{(today - date.fromisoformat(ok)).days} 日") if ok else tr("なし")
    return tr(
        t"最後に通った {ok or tr('なし')} / 最後にダメ {failed or tr('なし')} / 通ってから {days}"
    )


def _last_failed(found: Seen) -> bool:
    """その組の、いちばん新しい結果がダメだったかを返す。

    Args:
        found: 環境と名前の組の回数と最後の日時。

    Returns:
        ダメだった日時が、通った日時より新しい（通ったことが無い）なら真。
    """
    return found.last_failed is not None and (
        found.last_ok is None or found.last_failed > found.last_ok
    )


def _differs(adopted: Procedure, overlap: float) -> str:
    """採用済みと大きく違う下書きに付ける印の行を作る。

    Args:
        adopted: いちばん一致する採用済みの手順。
        overlap: その一致の割合。

    Returns:
        1 行。
    """
    return tr(
        t"   ⚠ 採用済みと大きく違う下書き: いちばん近い p{adopted.id} とも一致は ",
        t"{round(overlap * 100)}%（やり方が変わったなら、この下書きを採って p{adopted.id} を捨てるか、",
        t"p{adopted.id} を直して採るかを人に聞く）",
    )


def _basis_marks(
    procedure: Procedure, claims: Store, overdue: Callable[[Claim], bool]
) -> list[str]:
    """採用済みの手順の根拠の主張が、そのまま頼れるかの印を作る（#68、ADR 0017・0035）。

    手順そのものの期限とは別に見る。手順が昨日通っていても、根拠の値が古いことはある。根拠の主張そのものと、
    その根拠を何段でもたどった先を見る。

    Args:
        procedure: 手順。
        claims: 主張の保存先。
        overdue: 有効な主張が再確認の期限を過ぎているかを返す口。

    Returns:
        「根拠の主張が閉じている」「根拠の主張が見つからない」「根拠の主張が要再確認」の行（この順）。
        見つからないは、手順が直接持つ根拠だけを見る。根拠を持たない手順は空。
    """
    ids = tuple(dict.fromkeys(procedure.claims))
    if not ids:
        return []
    direct = {claim.id: claim for claim in claims.claims(ids)}

    def fetch(wanted: Sequence[int]) -> list[Claim]:
        # 直接の根拠は読んだもの（見つからなかったものも含む）を使い、その先だけを保存先に聞く
        rest = [i for i in wanted if i not in ids]
        return [direct[i] for i in wanted if i in direct] + (claims.claims(rest) if rest else [])

    stale = stale_claims(ids, fetch, overdue)
    missing = [(i, None) for i in ids if i not in direct]
    current = tr("、").join(f"c{i}" for i in ids)
    fix = tr(
        t"根拠を直すなら、decide_procedure の claims に残す根拠と置き換え先を全部渡し直す。今の根拠は {current}"
    )
    lines = []
    if stale.closed:
        lines.append(
            tr(
                t"   ⚠ 根拠の主張が閉じている: {reached(stale.closed)}（history で経緯を見て手順を見直す。{fix}）"
            )
        )
    if missing:
        lines.append(
            tr(t"   ⚠ 根拠の主張が見つからない: {reached(missing)}（主張の保存先に無い。{fix}）")
        )
    if stale.overdue:
        lines.append(
            tr(
                t"   ⚠ 根拠の主張が要再確認: {reached(stale.overdue)}（主張の出所を読み直し、今も正しければ ",
                "recheck、変わっていれば remember の replaces をしてから進める）",
            )
        )
    return lines


def _procedure_lines(
    procedure: Procedure,
    steps: Sequence[Step],
    today: date,
    zone: tzinfo | None,
    notes: Sequence[str],
) -> list[str]:
    """手順 1 本の行を作る。

    Args:
        procedure: 手順。
        steps: その手順のステップ。
        today: 今日。期限を過ぎたかを見るのに使う。
        zone: 日時を日付にするタイムゾーン（zone_of の返り値。今日と同じもの）。
        notes: 手順の行のすぐ下に入れる印の行。

    Returns:
        手順の 1 行（id・状態・業務・鮮度の 3 列）、根拠の主張（あれば）、期限の印、notes、ステップ 1 つに
        つき 1 行と、やること（body）の行。
    """
    made, decided, passed = (
        stamp_day(at or "", zone) or tr("なし")
        for at in (procedure.made_at, procedure.decided_at, procedure.used_ok_at)
    )
    fresh = tr(t"作った {made} / 決めた {decided} / 最後に通った {passed}")
    due = recheck_due(procedure, zone)
    head = f"p{procedure.id} [{tr(STATES[procedure.state])}] {flat(procedure.task)} / {fresh}"
    lines = [head + (tr(t" / 期限 {due}") if due else "")]
    if procedure.claims:
        lines.append(tr(t"   根拠: {tr('、').join(f'c{i}' for i in procedure.claims)}"))
    if is_overdue(procedure, today, zone):
        lines.append(
            tr(
                t"   ⚠ 要再確認（期限 {due} を過ぎた。確かめながら進め、通ったら引いて通ったことを取り込む）"
            )
        )
    lines += notes
    for seq, step in enumerate(steps, 1):
        line = f"   {seq}. {flat(step.name)}"
        if step.skill:
            line += tr(t" → スキル {flat(step.skill)}")
        if step.result != "ok":
            line += tr(t"（{tr(RESULTS[step.result])}）")
        if step.ops:
            line += tr(" / 元の操作 ") + tr("、").join(f"o{i}" for i in step.ops)
        lines.append(line)
        lines += [f"      {text}" for text in step.body.splitlines()]
        if step.note:
            lines.append(tr(t"      注: {flat(step.note)}"))
    return lines
