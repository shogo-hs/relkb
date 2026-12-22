"""記録から読んだ呼び出しに、語彙を当てて操作にする（取り込みの前の処理）。"""

import re
from collections.abc import Mapping, Sequence, Set

from relkb.domain.entities.operations import OP_KINDS, NewOp, RawCall, Vocab

# 1 回の呼び出しが調べることと状態を変えることを両方していたら、状態を変える操作として扱う
_PRIORITY = {kind: rank for rank, kind in enumerate(OP_KINDS)}


# パターンを当てる文字列の上限。呼び出しは 1 件ずつ順に処理する（ADR 0010）ので、書き方の悪いパターンが
# 長いコマンドに当たって固まると、全部のツールが止まる
MAX_MATCHED = 500


def raw_text(call: RawCall) -> str:
    """語彙のパターンを当てる、生の文字列を返す。

    Args:
        call: 呼び出し。

    Returns:
        ツールの名前。コマンドがあれば、空白を挟んでその 1 行目を続ける（`Bash git commit -m …`）。
        500 字（MAX_MATCHED）までで切る。
    """
    first = call.command.split("\n", 1)[0]
    return (f"{call.tool} {first}" if first else call.tool)[:MAX_MATCHED]


def match_vocab(call: RawCall, vocab: Set[Vocab]) -> Vocab | None:
    """呼び出しに当たる操作の語彙を返す。

    Args:
        call: 呼び出し。
        vocab: 登録済みの語彙。パターン（raw）が空の語彙と、操作でない種類（env・task）は当てない。

    Returns:
        パターンが当たった語彙。いくつも当たれば、action・check・read の順、パターンの長い順、
        名前の順で最初のもの。どれも当たらなければ None。
    """
    text = raw_text(call)
    hits = [
        entry
        for entry in vocab
        if entry.kind in _PRIORITY and entry.raw and re.search(entry.raw, text)
    ]
    return min(hits, key=lambda e: (_PRIORITY[e.kind], -len(e.raw), e.name), default=None)


def cut(calls: Sequence[RawCall], start: int | None, end: int | None) -> list[RawCall]:
    """記録の範囲を切り出す。1 つの記録に業務が 2 件入っているときに使う。

    Args:
        calls: 記録の呼び出し。
        start: 最初の順番（含む）。None なら最初から。
        end: 最後の順番（含む）。None なら最後まで。

    Returns:
        範囲の中の呼び出し。
    """
    return [
        call
        for call in calls
        if (start is None or call.position >= start) and (end is None or call.position <= end)
    ]


def to_ops(
    calls: Sequence[RawCall], vocab: Set[Vocab], names: Mapping[int, str]
) -> tuple[list[NewOp], list[int]]:
    """呼び出しを操作にする。

    Args:
        calls: 範囲の中の呼び出し。
        vocab: 登録済みの語彙（この呼び出しで足すものを含む）。
        names: 記録の順番から操作の名前への対応。パターンより先に使う。

    Returns:
        操作（実行の中の順番は 1 から振り直す）と、名前の決まらなかった呼び出しの順番。
        名前の決まらなかった操作は名前が空で、検査（ops_rules.op_problems）が断る。
        状態を変える操作かは、名前の語彙が action かで決める。
    """
    kinds = {entry.name: entry.kind for entry in vocab if entry.kind in _PRIORITY}
    ops, unknown = [], []
    for seq, call in enumerate(calls, start=1):
        matched = match_vocab(call, vocab)
        name = names.get(call.position) or (matched.name if matched else "")
        if not name:
            unknown.append(call.position)
        ops.append(
            NewOp(
                seq=seq,
                name=name,
                target=call.target,
                command=call.command,
                cut_from=None,
                ok=call.ok,
                reason=call.reason,
                at=call.at,
                changes=kinds.get(name) == "action",
                trace=call.trace,
                origin="record",
            )
        )
    return ops, unknown


def reached(calls: Sequence[RawCall], task: Vocab | None) -> bool:
    """実行がゴールに着いたかを、記録から判定する。

    業務の語彙のパターン（raw）は、その業務が片付いたことを示す操作に当てる（タスクを完了にする
    コマンドなど）。取り込みは、その操作が通ったあとに呼ぶ。

    Args:
        calls: 範囲の中の呼び出し。
        task: 業務の語彙。

    Returns:
        業務の語彙のパターンに当たる、通った呼び出しがあれば真。語彙が無いかパターンが空なら偽。
    """
    if task is None or not task.raw:
        return False
    return any(call.ok and re.search(task.raw, raw_text(call)) for call in calls)
