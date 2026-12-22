"""操作の記録と手順が守る決まり（ADR 0005 と同じく、ツールのコードで守らせる）。

記録は機械が取り込むので、長い値は断らずに切る（呼び出しの記録の `rules.clipped` と同じ扱い）。
ステップと手順はエージェントが書くので、決まりに反すれば断る。
"""

import re
from collections import Counter
from collections.abc import Sequence, Set
from dataclasses import replace

from relkb.domain.entities.operations import (
    OP_KINDS,
    ORIGINS,
    RESULTS,
    STATES,
    VOCAB_KINDS,
    NewOp,
    NewStep,
    Vocab,
)
from relkb.domain.services.rules import MAX_NAME, MAX_REASON, MAX_RECHECK_DAYS, Problem, shown
from relkb.i18n import tr

# 長さと件数の上限（仮の値）。コマンドは入力の守りとして置く。実測の最長（heredoc で python の処理を
# 渡したもの、13,849 字）の数倍にする
MAX_COMMAND = 50000
MAX_TARGET = 2000
MAX_BODY = 4000
MAX_NOTE = 500
MAX_PATTERN = 500
# 1 回の取り込みで入れる操作の数。実測で 1 セッション 116 件
MAX_OPS = 2000
# 1 本の手順のステップの数。業務の段階の粒度で、実測 11〜12 件
MAX_STEPS = 100
# 1 回で足す語彙の数
MAX_VOCAB = 100
_CUT = "…"
# 中に繰り返しか選択を持つかっこを、さらに繰り返す形（`(a+)+`・`(\w+ ?)+`・`(a|a)+`）。当てる文字列が短くても、
# 当たらないときに試す組み合わせが字数の指数で増えて固まる。固まらない `(\w+ )+` も断る（`.*` で書ける）。
# ponytail: かっこの入れ子（`((a+)b?)+` など）は拾わない。拾うには正規表現を構文で読むか、別のプロセスで
# 時間の上限を付けて当てる。外の人のパターンは受け取らないので（sharing.load）、当たるのは自分で登録したものだけ
_NESTED = re.compile(r"\([^()]*[+*{|][^()]*\)[+*{]")


def clip_op(op: NewOp) -> NewOp:
    """取り込む操作の長い値を上限で切る。

    記録は機械が書いたものなので、長いコマンドや長いエラーで取り込み全体を断らない。

    Args:
        op: 記録から読んだ操作。

    Returns:
        対象・コマンド・ダメだった理由を上限で切り、切ったものの末尾に「…」を付けたもの。
        コマンドを切ったときは、元の字数を cut_from に入れる（切ったコマンドはそのままでは実行できない）。
    """
    cut = len(op.command) > MAX_COMMAND
    return replace(
        op,
        target=_clip(op.target, MAX_TARGET),
        command=_clip(op.command, MAX_COMMAND),
        cut_from=len(op.command) if cut else op.cut_from,
        reason=_clip(op.reason, MAX_REASON),
    )


def _clip(value: str, limit: int) -> str:
    """値を上限の字数に切る。

    Args:
        value: 切る値。
        limit: 上限の字数。

    Returns:
        上限までならそのまま。超えれば、「…」を含めて上限の字数にしたもの。
    """
    return value if len(value) <= limit else value[: limit - len(_CUT)] + _CUT


def name_problems(label: str, value: str) -> list[Problem]:
    """名前（業務・環境・操作・ステップ・語彙）の形の不備を返す。

    Args:
        label: 欄の名前（直し方に出す）。
        value: 名前。

    Returns:
        空・複数行・前後に空白・120 字超えなら不備。よければ空。
    """
    if not value.strip():
        return [Problem("bad_value", tr(t"{label} を渡す（空にしない）"))]
    if len(value.splitlines()) > 1 or value != value.strip() or len(value) > MAX_NAME:
        return [Problem("bad_value", tr(t"{label} は 1 行・{MAX_NAME} 字までにする"))]
    return []


def known_problems(
    label: str, value: str, kinds: Sequence[str], vocab: Set[Vocab]
) -> list[Problem]:
    """名前が、決まった種類の語彙として登録されているかを確かめる。

    揃っていない名前を入れると、環境ごと・業務ごとの回数が割れるので、登録の無い名前は断る。

    Args:
        label: 欄の名前（直し方に出す）。
        value: 名前。
        kinds: 当てはまってよい語彙の種類。
        vocab: 登録済みの語彙。

    Returns:
        登録が無ければ unknown_name。よければ空。
    """
    if any(entry.name == value and entry.kind in kinds for entry in vocab):
        return []
    wanted = tr("・").join(kinds)
    return [
        Problem(
            "unknown_name",
            tr(
                t"{label} の {shown(value)} は語彙（{wanted}）に無い。",
                "read_ops(view=vocab) で登録済みの名前を見るか、vocab で登録してから渡す",
            ),
        )
    ]


def op_problems(ops: Sequence[NewOp], vocab: Set[Vocab]) -> list[Problem]:
    """取り込む操作の列の不備を返す。

    Args:
        ops: 切ったあとの操作。
        vocab: 登録済みの語彙（この呼び出しで足すものを含む）。

    Returns:
        不備。同じ不備は 1 つにまとめ、最初の操作の番号と残りの件数を添える
        （116 件の 1 件ずつに出すと返事が長くなる）。
    """
    found: list[Problem] = []
    if not ops:
        found.append(
            Problem("empty_run", tr("取り込む操作が 1 件も無い。from と to の範囲を確かめる"))
        )
    if len(ops) > MAX_OPS:
        found.append(
            Problem("too_long", tr(t"1 回で取り込む操作は {MAX_OPS} 件まで。from と to で分ける"))
        )
    seen: dict[Problem, list[int]] = {}
    for op in ops:
        for problem in _one_op(op, vocab):
            seen.setdefault(problem, []).append(op.seq)
    for problem, seqs in seen.items():
        rest = tr(t"ほか {len(seqs) - 1} 件") if len(seqs) > 1 else ""
        found.append(replace(problem, advice=tr(t"{seqs[0]} 番目の操作{rest}: {problem.advice}")))
    traces = [trace for trace, count in Counter(op.trace for op in ops).items() if count > 1]
    found += [Problem("bad_value", tr(t"trace が重なっている: {shown(trace)}")) for trace in traces]
    return found


def _one_op(op: NewOp, vocab: Set[Vocab]) -> list[Problem]:
    """操作 1 件の不備を返す。

    Args:
        op: 操作。
        vocab: 登録済みの語彙。

    Returns:
        不備（操作の番号は付けない。まとめるのは呼ぶ側）。
    """
    found = name_problems(tr("操作の名前"), op.name)
    if not found:
        found += known_problems(tr("操作の名前"), op.name, OP_KINDS, vocab)
    if op.origin not in ORIGINS:
        found.append(Problem("bad_value", tr(t"origin は {tr('・').join(ORIGINS)} のどれかにする")))
    if not op.trace.strip():
        found.append(Problem("bad_value", tr("trace（重複を弾く鍵）が空")))
    return found


def step_problems(steps: Sequence[NewStep], op_ids: Set[int]) -> list[Problem]:
    """手順のステップの列の不備を返す。

    Args:
        steps: ステップ。
        op_ids: 元にしてよい操作の id（手順を作る run の操作）。

    Returns:
        不備。入力だけで分かるものを全部（ステップの番号つき）。
    """
    found: list[Problem] = []
    if not steps:
        found.append(Problem("bad_value", tr("steps に、ステップを 1 件以上渡す")))
    if len(steps) > MAX_STEPS:
        found.append(
            Problem(
                "too_long",
                tr(t"ステップは 1 本の手順に {MAX_STEPS} 件まで。業務の段階の粒度にまとめる"),
            )
        )
    for number, step in enumerate(steps, start=1):
        found += [
            replace(problem, advice=tr(t"{number} 番目のステップ: {problem.advice}"))
            for problem in _one_step(step, op_ids)
        ]
    return found


def _one_step(step: NewStep, op_ids: Set[int]) -> list[Problem]:
    """ステップ 1 件の不備を返す。

    Args:
        step: ステップ。
        op_ids: 元にしてよい操作の id。

    Returns:
        不備。
    """
    found = name_problems("name", step.name)
    if bool(step.skill.strip()) == bool(step.body.strip()):
        found.append(
            Problem(
                "bad_value",
                tr("skill（既存のスキルの名前）か body（やること）の、どちらか一方だけを渡す"),
            )
        )
    if step.skill.strip():
        found += name_problems("skill", step.skill)
    if len(step.body) > MAX_BODY:
        found.append(Problem("too_long", tr(t"body は {MAX_BODY} 字まで。ステップを分ける")))
    if step.result not in RESULTS:
        found.append(Problem("bad_value", tr(t"result は {tr('・').join(RESULTS)} のどれかにする")))
    missing = [f"o{i}" for i in dict.fromkeys(step.ops) if i not in op_ids]
    if missing:
        found.append(
            Problem(
                "not_found",
                tr(
                    t"ops の {tr('、').join(missing)} は、この run（直して採るときは、同じ業務の run）の操作に無い"
                ),
            )
        )
    return found


def vocab_problems(entries: Sequence[Vocab]) -> list[Problem]:
    """これから登録する語彙の不備を返す。

    Args:
        entries: 語彙。

    Returns:
        不備。入力だけで分かるものを全部。
    """
    found: list[Problem] = []
    if len(entries) > MAX_VOCAB:
        found.append(Problem("too_long", tr(t"vocab は 1 回で {MAX_VOCAB} 件まで")))
    for entry in entries:
        found += name_problems(tr("語彙の name"), entry.name)
        if entry.kind not in VOCAB_KINDS:
            found.append(
                Problem(
                    "bad_value", tr(t"語彙の kind は {tr('・').join(VOCAB_KINDS)} のどれかにする")
                )
            )
        # 長すぎる raw は、下の too_long だけで断る（形を調べる時間が、長さの 2 乗で延びる）
        if len(entry.raw) <= MAX_PATTERN and not _compiles(entry.raw):
            found.append(
                Problem(
                    "bad_value",
                    tr(
                        t"語彙 {shown(entry.name)} の raw が正規表現として読めないか、",
                        "繰り返すかっこの中に、繰り返しか選択（|）を持つ（(a+)+ や (a|b)+ の形。",
                        "長いコマンドで固まりうるので .* で書く）",
                    ),
                )
            )
        if len(entry.raw) > MAX_PATTERN or len(entry.note) > MAX_NOTE:
            found.append(
                Problem(
                    "too_long",
                    tr(t"語彙の raw は {MAX_PATTERN} 字、note は {MAX_NOTE} 字までにする"),
                )
            )
    names = [name for name, count in Counter(e.name for e in entries).items() if count > 1]
    found += [Problem("bad_value", tr(t"語彙の name が重なっている: {shown(n)}")) for n in names]
    return found


def _compiles(pattern: str) -> bool:
    """パターンが正規表現として読めて、固まりうる形を持たないかを返す。

    Args:
        pattern: 語彙の raw。

    Returns:
        読めて、`(a+)+` の形（繰り返しか選択を含むかっこを、さらに繰り返す）が無ければ真。
    """
    try:
        re.compile(pattern)
    except re.error:
        return False
    return _NESTED.search(pattern) is None


def decision_problems(state: str, recheck_days: int | None) -> list[Problem]:
    """手順の採否の入力の不備を返す。

    Args:
        state: 決める状態。
        recheck_days: 再確認の間隔（日）。

    Returns:
        不備。pending には戻せない（決めたものを未に戻すと、取りこぼしの数が数えられなくなる）。
    """
    found: list[Problem] = []
    if state not in STATES or state == "pending":
        found.append(Problem("bad_value", tr("state は adopted か dropped にする")))
    if recheck_days is not None and not (
        type(recheck_days) is int and 1 <= recheck_days <= MAX_RECHECK_DAYS
    ):
        found.append(
            Problem("bad_value", tr(t"recheck_days は 1〜{MAX_RECHECK_DAYS} の整数にする"))
        )
    return found
