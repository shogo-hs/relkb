"""Claude Code のセッションの記録（1 行 1 件の JSON）を読む。"""

import json
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any

from relkb.domain.entities.operations import RawCall
from relkb.domain.services.ops_rules import MAX_COMMAND
from relkb.domain.value_objects.dates import to_stamp
from relkb.i18n import tr
from relkb.ports.outbound.record_reader import RecordError

# ツールの入力のうち、対象として使うもの（先に見つかったもの）
_TARGET_KEYS = ("file_path", "notebook_path", "path", "url")
# 入力の command にシェルのコマンドを持つツール。ほかのツールの command は、シェルのコマンドとは限らない
_SHELLS = frozenset({"Bash", "PowerShell"})
_EXIT = re.compile(r"Exit code (-?[0-9]+)")
# 対象に見えるコマンドの引数: パスか、拡張子の付いた名前
_LOOKS_LIKE_FILE = re.compile(r"/|\.[0-9A-Za-z]{1,8}$")
# 会話の行の種類。ほかの種類（API に送った会話をまるごと写す api-request-blob など）は読まない
_MESSAGE_TYPES = frozenset({"user", "assistant"})


class ClaudeCodeRecord:
    """Claude Code の記録のファイル（`~/.claude/projects/<フォルダ>/<セッション>.jsonl`）を読む。"""

    def read(self, source: str) -> list[RawCall]:
        """記録のファイルを読み、ツールの呼び出しを順に返す。

        読めない行（書きかけの最後の行など）は飛ばす。読むのは会話の行（user・assistant）だけで、
        ほかの種類の行は飛ばす（api-request-blob は送った会話を写すので、読むと同じ呼び出しを 2 回数える）。
        調査係などの記録（isSidechain）は入れない（呼び出した側の 1 回の呼び出しとして残る）。

        Args:
            source: 記録のファイルのパス。

        Returns:
            ツールの呼び出し。結果が記録に無い呼び出しは、記録のいちばん最後の応答のものなら結果を
            待っているもの（取り込みを呼んだ呼び出し自身など）、それより前なら途中で止めた（ダメだった）
            ものにする。

        Raises:
            RecordError: ファイルが無い・読めないとき。
        """
        try:
            lines = Path(source).expanduser().read_bytes().split(b"\n")
        except OSError as error:
            raise RecordError(
                tr(t"記録のファイル（{source}）を読めない（{error.strerror}）")
            ) from None
        uses: list[tuple[dict[str, Any], str, object]] = []
        results: dict[str, tuple[bool, str]] = {}
        response: object = None
        for number, line in enumerate(lines):
            entry = _entry(line)
            if entry is None or entry.get("isSidechain") or entry.get("type") not in _MESSAGE_TYPES:
                continue
            if entry["type"] == "assistant":
                # 1 つの応答に並んだ呼び出しは別々の行に書かれ、同じ id を持つ（無ければ 1 行を 1 つの応答とみなす）
                response = _message(entry).get("id") or number
            for block in _blocks(entry):
                if block.get("type") == "tool_use":
                    uses.append((block, str(entry.get("timestamp", "")), response))
                elif block.get("type") == "tool_result":
                    results[str(block.get("tool_use_id"))] = (
                        bool(block.get("is_error")),
                        _text(block.get("content")),
                    )
        return [
            _call(position, block, at, results, last=used_in == response)
            for position, (block, at, used_in) in enumerate(uses, 1)
        ]


def _entry(line: bytes) -> dict[str, Any] | None:
    """記録の 1 行を読む。

    Args:
        line: 1 行。

    Returns:
        JSON のオブジェクト。空行・読めない行・オブジェクトでない行は None。
    """
    try:
        value = json.loads(line) if line.strip() else None
        if b"\\ud" in line.lower():
            # 絵文字の途中で切られた文字列には、対の片方だけのサロゲートが残る。UTF-8 で書けないので ? にする
            value = json.loads(json.dumps(value, ensure_ascii=False).encode(errors="replace"))
    except ValueError, RecursionError:
        return None
    return value if isinstance(value, dict) else None


def _message(entry: dict[str, Any]) -> dict[str, Any]:
    """記録の 1 行のメッセージを返す。

    Args:
        entry: 記録の 1 行。

    Returns:
        メッセージ。辞書でなければ空。
    """
    message = entry.get("message")
    return message if isinstance(message, dict) else {}


def _blocks(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """記録の 1 行のメッセージの中身（ブロックの列）を返す。

    Args:
        entry: 記録の 1 行。

    Returns:
        辞書のブロック。中身が文字列だけのメッセージは空。
    """
    content = _message(entry).get("content")
    return (
        [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    )


def _text(content: object) -> str:
    """ツールの結果の中身を文字列にする。

    Args:
        content: 文字列か、`{type: text, text}` のブロックの列。

    Returns:
        文字のブロックを改行でつないだもの。画像などは入れない。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _call(
    position: int,
    block: dict[str, Any],
    at: str,
    results: dict[str, tuple[bool, str]],
    *,
    last: bool,
) -> RawCall:
    """ツールの呼び出し 1 件を、結果と合わせて読む。

    Args:
        position: 記録の中の順番。
        block: tool_use のブロック。
        at: その行の日時。
        results: 呼び出しの id から（ダメだったか, 結果の文）への対応。
        last: 記録のいちばん最後の応答の呼び出しか。

    Returns:
        呼び出し。
    """
    tool = str(block.get("name", ""))
    raw_input = block.get("input")
    given = raw_input if isinstance(raw_input, dict) else {}
    command = str(given.get("command", "")) if tool in _SHELLS else ""
    trace = str(block.get("id", ""))
    failed, text = results.get(trace, (True, tr("結果が記録に無い（途中で止めた）")))
    return RawCall(
        position=position,
        tool=tool,
        command=command,
        target=_target(given, command),
        ok=not failed,
        reason=_reason(text) if failed else "",
        at=_stamp(at),
        trace=trace,
        waiting=last and trace not in results,
    )


def _target(given: dict[str, Any], command: str) -> str:
    """呼び出しの対象を抜く。

    Args:
        given: ツールの入力。
        command: シェルのコマンド（ほかのツールは空）。

    Returns:
        入力のパス・URL か、コマンドの 1 行目の引数のうち、最初のパスか拡張子の付いた名前。抜けなければ空。
    """
    for key in _TARGET_KEYS:
        value = given.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    # shlex は、区切りの無い長い語で、長さの 2 乗の時間がかかる
    first = command.strip().split("\n", 1)[0][:MAX_COMMAND]
    try:
        words = shlex.split(first)
    except ValueError:
        words = first.split()
    return next(
        (w for w in _after_cd(words)[1:] if not w.startswith("-") and _LOOKS_LIKE_FILE.search(w)),
        "",
    )


def _after_cd(words: list[str]) -> list[str]:
    """コマンドの頭の `cd <フォルダ> &&`（と `;`）を飛ばす。どこで打ったかであって、何に対してかではない。

    Args:
        words: コマンドの 1 行目を語に分けたもの。

    Returns:
        cd のあとの語。
    """
    while words and words[0] == "cd":
        if len(words) > 2 and words[2] in ("&&", ";"):
            words = words[3:]
        elif len(words) > 1 and words[1].endswith(";"):
            words = words[2:]
        else:
            break
    return words


def _reason(text: str) -> str:
    """ダメだった結果の文から、理由を作る。

    1 行目が「Exit code 2」だけの結果は、それだけでは何が起きたかが分からないので、続きを先に置く。

    Args:
        text: 結果の文。

    Returns:
        理由。終了コードの行は末尾に括弧で付ける。前後の空白は落とす。上限で切るのは取り込みの検査。
    """
    head, _, rest = text.strip().partition("\n")
    exit_code = _EXIT.fullmatch(head.strip())
    if exit_code is None or not rest.strip():
        return text.strip()
    return tr(t"{rest.strip()}（Exit code {exit_code[1]}）")


def _stamp(value: str) -> str:
    """記録の日時を、保存する形（UTC の秒まで）にそろえる。

    Args:
        value: 記録の日時（`2026-11-28T09:23:01.739Z` の形）。

    Returns:
        そろえた日時。読めなければ空（検査はしない。順番は記録の並びで決まる）。
    """
    try:
        return to_stamp(datetime.fromisoformat(value))
    except ValueError:
        return ""
