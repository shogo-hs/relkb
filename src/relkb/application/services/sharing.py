"""配る手順のファイルの形。書き出すときと読むときに、同じ形と検査を使う。

ファイルは JSON 1 つ。手順・ステップ・元の操作（コマンドの全文）・使った語彙・根拠にした主張の本文と
出所・環境ごとのダメだった回数を持つ。主張と操作の id は入れない（相手の保存先では別のものを指す）。
秘密の値は、書き出す前に伏せる（masked）。
ステップが指す操作は、ファイルの中の操作の順番（1 から）で書く。
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

from relkb.domain.entities.operations import Failure, NewOp, NewStep, Vocab
from relkb.domain.services.masking import masker
from relkb.domain.services.ops_rules import (
    MAX_COMMAND,
    MAX_OPS,
    MAX_TARGET,
    name_problems,
    op_problems,
    step_problems,
    vocab_problems,
)
from relkb.domain.services.rules import (
    MAX_ITEMS,
    MAX_LOCATOR,
    MAX_REASON,
    MAX_TEXT,
    Problem,
    Rejected,
    refuse,
    shown,
    text_length,
)
from relkb.i18n import tr

FORMAT = "relkb-procedure/1"
# 読むファイルの大きさの上限。操作 2,000 件 × コマンド 50,000 字が上限なので、それより小さくは置けない
MAX_FILE = 128 * 1024 * 1024
_OP_KEYS = ("name", "target", "command", "cut_from", "ok", "reason", "at", "changes", "trace")


@dataclass(frozen=True)
class SharedClaim:
    """配る手順が根拠にした主張。本文と出所の場所だけを持つ。"""

    text: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Shared:
    """配る手順 1 本の中身。"""

    task: str
    # 作った人の環境。読んだ側は実行を作らないので、保存先には入れない（どこで作った手順かを示すだけ）
    who: str
    env: str
    env_kind: str
    # ステップの ops は、ops の順番（seq。1 から）
    steps: tuple[NewStep, ...]
    # origin は shared
    ops: tuple[NewOp, ...]
    vocab: tuple[Vocab, ...]
    claims: tuple[SharedClaim, ...]
    failures: tuple[Failure, ...]


def masked(shared: Shared) -> Shared:
    """配る手順の文から、秘密の値を伏せる。取り込みのときに伏せていない、前の版の記録が保存先にある。

    Args:
        shared: 配る手順。

    Returns:
        操作のコマンド・対象・理由、ステップのやること、語彙の注、根拠の本文と出所、ダメだった記録の理由を
        伏せたもの。名前は、ファイルの中で操作と語彙をつなぐので変えない。
    """
    hide = masker(
        [
            *(text for op in shared.ops for text in (op.command, op.target, op.reason)),
            *(step.body for step in shared.steps),
            *(entry.note for entry in shared.vocab),
            *(text for claim in shared.claims for text in (claim.text, *claim.sources)),
            *(failure.reason for failure in shared.failures),
        ]
    )
    return replace(
        shared,
        ops=tuple(
            replace(op, command=hide(op.command), target=hide(op.target), reason=hide(op.reason))
            for op in shared.ops
        ),
        steps=tuple(replace(step, body=hide(step.body)) for step in shared.steps),
        vocab=tuple(replace(entry, note=hide(entry.note)) for entry in shared.vocab),
        claims=tuple(
            SharedClaim(hide(claim.text), tuple(map(hide, claim.sources)))
            for claim in shared.claims
        ),
        failures=tuple(replace(f, reason=hide(f.reason)) for f in shared.failures),
    )


def dump(shared: Shared) -> str:
    """配る手順を、ファイルに書く文字列にする。

    Args:
        shared: 配る手順。

    Returns:
        JSON の文字列。キーの順は決まっていて、同じ中身なら同じ文字列になる。
    """
    body = {
        "format": FORMAT,
        "task": shared.task,
        "who": shared.who,
        "env": shared.env,
        "env_kind": shared.env_kind,
        "steps": [asdict(step) for step in shared.steps],
        "ops": [{key: getattr(op, key) for key in _OP_KEYS} for op in shared.ops],
        "vocab": [asdict(entry) for entry in shared.vocab],
        "claims": [asdict(claim) for claim in shared.claims],
        "failures": [asdict(failure) for failure in shared.failures],
    }
    return json.dumps(body, ensure_ascii=False, indent=1) + "\n"


def load(text: str) -> Shared:
    """配られたファイルの中身を読み、決まりを確かめる。

    Args:
        text: ファイルの中身。

    Returns:
        読んだ手順。操作の origin は shared にし、順番（seq）はファイルの並びで振り直す。語彙のパターン
        （raw）は空にする。

    Raises:
        Rejected: JSON として読めない・形が違う（bad_file）か、中身が決まりに反するとき。
    """
    try:
        body = json.loads(text)
        if not isinstance(body, dict) or body.get("format") != FORMAT:
            raise ValueError
        shared = _parse(body)
        # 書き出し直して同じにならなければ、知らない項目がある（読まずに捨てる項目を残さない）。
        # UTF-8 で書けない字（対の片方だけのサロゲート）も、ここで断る
        if json.loads(dump(shared).encode()) != body:
            raise ValueError
    except ValueError, TypeError, KeyError, AttributeError, RecursionError:
        raise refuse(
            "bad_file",
            tr(t"配られた手順のファイル（{FORMAT}）として読めない。書き出し直してもらう"),
        ) from None
    # 外の人のパターンは受け取らない。当てると取り込みが固まり、全部のツールが止まりうる（ADR 0021）
    shared = replace(shared, vocab=tuple(replace(entry, raw="") for entry in shared.vocab))
    problems = [
        *name_problems("task", shared.task),
        *vocab_problems(shared.vocab),
        *op_problems(shared.ops, set(shared.vocab)),
        *step_problems(shared.steps, {op.seq for op in shared.ops}),
        *_length_problems(shared),
    ]
    if problems:
        raise Rejected(problems)
    return shared


def _length_problems(shared: Shared) -> list[Problem]:
    """取り込みの検査（op_problems など）が見ない値の、長さと件数の不備を返す。

    記録の取り込みは長い値を切って入れる（clip_op）が、配られたファイルは外から来るので、切らずに断る。

    Args:
        shared: 読んだ手順。

    Returns:
        不備。上限の名前ごとに 1 つ。
    """
    limits: list[tuple[str, int, list[float]]] = [
        (tr("操作の対象（target）"), MAX_TARGET, [len(op.target) for op in shared.ops]),
        (tr("操作のコマンド（command）"), MAX_COMMAND, [len(op.command) for op in shared.ops]),
        (tr("操作の理由（reason）"), MAX_REASON, [len(op.reason) for op in shared.ops]),
        (
            tr("根拠の本文（claims.text。半角は 0.5 字と数える）"),
            MAX_TEXT,
            [text_length(c.text) for c in shared.claims],
        ),
        (
            tr("根拠の出所（claims.sources）"),
            MAX_LOCATOR,
            [len(x) for c in shared.claims for x in c.sources],
        ),
        (
            tr("ダメだった記録の理由（failures.reason）"),
            MAX_REASON,
            [len(f.reason) for f in shared.failures],
        ),
    ]
    found = [
        Problem("too_long", tr(t"{label}は {limit} 字まで"))
        for label, limit, lengths in limits
        if max(lengths, default=0) > limit
    ]
    counts = [
        ("claims", MAX_ITEMS, len(shared.claims)),
        ("claims.sources", MAX_ITEMS, max((len(c.sources) for c in shared.claims), default=0)),
        ("failures", MAX_OPS, len(shared.failures)),
    ]
    found += [
        Problem("too_long", tr(t"{label} は {limit} 件まで"))
        for label, limit, count in counts
        if count > limit
    ]
    return found


def vocab_conflicts(mine: Sequence[Vocab], theirs: Sequence[Vocab]) -> list[Problem]:
    """配られた語彙のうち、同じ名前で種類の違うものを返す。

    Args:
        mine: 自分の保存先の語彙。
        theirs: 配られた語彙。

    Returns:
        種類が食い違う名前ごとの vocab_conflict。同じ名前・同じ種類なら自分の語彙をそのまま使う。
    """
    kinds = {entry.name: entry.kind for entry in mine}
    return [
        Problem(
            "vocab_conflict",
            tr(
                t"語彙 {shown(entry.name)} は、こちらでは {kinds[entry.name]}、配られた側では {entry.kind}。",
                "どちらかの名前を変えてから取り込む",
            ),
        )
        for entry in theirs
        if entry.name in kinds and kinds[entry.name] != entry.kind
    ]


def _parse(body: Mapping[str, Any]) -> Shared:
    """JSON のオブジェクトを、配る手順の形にする。

    Args:
        body: ファイルの中身。

    Returns:
        読んだ手順。

    Raises:
        ValueError: 値の型が違うとき（呼ぶ側が bad_file にする）。
    """
    ops = tuple(
        replace(
            NewOp(seq=0, origin="shared", **{key: row[key] for key in _OP_KEYS}),
            seq=seq,
        )
        for seq, row in enumerate(body["ops"], start=1)
    )
    shared = Shared(
        task=body["task"],
        who=body["who"],
        env=body["env"],
        env_kind=body["env_kind"],
        steps=tuple(
            NewStep(
                name=row["name"],
                skill=row["skill"],
                body=row["body"],
                result=row["result"],
                ops=tuple(row["ops"]),
            )
            for row in body["steps"]
        ),
        ops=ops,
        vocab=tuple(Vocab(**row) for row in body["vocab"]),
        claims=tuple(
            SharedClaim(text=row["text"], sources=tuple(row["sources"])) for row in body["claims"]
        ),
        failures=tuple(Failure(**row) for row in body["failures"]),
    )
    _check_types(shared)
    return shared


def _check_types(shared: Shared) -> None:
    """読んだ値の型を確かめる（JSON は数と文字列を取り違えうる）。

    Args:
        shared: 読んだ手順。

    Raises:
        ValueError: 型の違う値があるとき。
    """
    texts = [shared.task, shared.who, shared.env, shared.env_kind]
    texts += [
        v for op in shared.ops for v in (op.name, op.target, op.command, op.reason, op.at, op.trace)
    ]
    texts += [v for s in shared.steps for v in (s.name, s.skill, s.body, s.result)]
    texts += [v for e in shared.vocab for v in (e.name, e.kind, e.raw, e.note)]
    texts += [c.text for c in shared.claims] + [x for c in shared.claims for x in c.sources]
    texts += [v for f in shared.failures for v in (f.env, f.name, f.reason)]
    numbers = [i for s in shared.steps for i in s.ops] + [f.times for f in shared.failures]
    numbers += [op.cut_from for op in shared.ops if op.cut_from is not None]
    flags = [v for op in shared.ops for v in (op.ok, op.changes)]
    if not (
        all(type(v) is str for v in texts)
        and all(type(v) is int for v in numbers)
        and all(type(v) is bool for v in flags)
    ):
        raise ValueError
