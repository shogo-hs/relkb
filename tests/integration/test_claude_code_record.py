import json
import time
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.outbound.claude_code_record import ClaudeCodeRecord
from relkb.ports.outbound.record_reader import RecordError

from .conftest import response


def use(id_: str, name: str, at: str, **given: Any) -> dict[str, Any]:
    block = {"type": "tool_use", "id": id_, "name": name, "input": given}
    return {"type": "assistant", "timestamp": at, "message": {"content": [block]}}


def result(id_: str, content: Any, *, error: bool = False) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": id_, "content": content, "is_error": error}
    return {"type": "user", "message": {"content": [block]}}


def write(path: Path, rows: list[Any]) -> str:
    path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows))
    return str(path)


def test_reads_calls_in_order_with_their_results(tmp_path: Path) -> None:
    heredoc = "python3 - <<'PY'\nprint(1)\nPY"
    source = write(
        tmp_path / "s.jsonl",
        [
            use("t1", "Bash", "2026-11-28T09:23:01.739Z", command="cd /w && git add notes/a.md"),
            result("t1", "ok"),
            use("t2", "Write", "2026-11-28T09:24:00Z", file_path="notes/b.md", content="長い中身"),
            result("t2", [{"type": "text", "text": "書いた"}]),
            use("t3", "Bash", "2026-11-28T09:25:00Z", command=heredoc),
            result("t3", "Exit code 2\nNo such file\n", error=True),
            use("t4", "Agent", "2026-11-28T09:26:00Z", description="調べる"),
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "止めた"}]}},
        ],
    )

    calls = ClaudeCodeRecord().read(source)

    assert not any(c.waiting for c in calls)
    assert [(c.position, c.tool, c.trace) for c in calls] == [
        (1, "Bash", "t1"),
        (2, "Write", "t2"),
        (3, "Bash", "t3"),
        (4, "Agent", "t4"),
    ]
    first, written, failed, agent = calls
    assert (first.command, first.target, first.ok, first.at) == (
        "cd /w && git add notes/a.md",
        "notes/a.md",
        True,
        "2026-11-28T09:23:01Z",
    )
    # シェル（Bash・PowerShell）以外はコマンドを持たない
    assert (written.command, written.target, written.ok, written.reason) == (
        "",
        "notes/b.md",
        True,
        "",
    )
    # heredoc の中身も落とさない
    assert failed.command == heredoc
    assert (failed.ok, failed.reason) == (False, "No such file（Exit code 2）")
    assert (agent.ok, agent.reason, agent.target) == (False, "結果が記録に無い（途中で止めた）", "")


def test_only_calls_of_the_last_response_wait_for_their_results(tmp_path: Path) -> None:
    at = "2026-11-28T09:00:00Z"
    side = {**use("s1", "Bash", at, command="ls"), "isSidechain": True}
    rows = [
        *response("m1", use("t1", "Bash", at, command="ls a"), use("t2", "Bash", at)),
        result("t2", "ok"),
        *response("m2", *(use(id_, "Bash", at, command="ls b") for id_ in ("t3", "t4", "t5"))),
        result("t4", "ok"),
        # 呼び出した係の行は、後ろの応答に数えない
        side,
    ]

    calls = ClaudeCodeRecord().read(write(tmp_path / "s.jsonl", rows))

    # t1 は、後ろに別の応答があるので途中で止めたもの。順番は、待っている呼び出しも数える
    assert [(c.position, c.trace, c.ok, c.waiting) for c in calls] == [
        (1, "t1", False, False),
        (2, "t2", True, False),
        (3, "t3", False, True),
        (4, "t4", True, False),
        (5, "t5", False, True),
    ]


def test_lines_without_a_message_id_are_separate_responses(tmp_path: Path) -> None:
    rows = [use(id_, "Bash", "2026-11-28T09:00:00Z", command="ls") for id_ in ("t1", "t2")]

    calls = ClaudeCodeRecord().read(write(tmp_path / "s.jsonl", rows))

    assert [(c.trace, c.waiting) for c in calls] == [("t1", False), ("t2", True)]


def test_skips_broken_lines_and_sidechains(tmp_path: Path) -> None:
    side = use("s1", "Bash", "2026-11-28T09:00:00Z", command="ls")
    side["isSidechain"] = True
    source = write(
        tmp_path / "s.jsonl",
        [
            "{書きかけ",
            "",
            "[1, 2]",
            {"type": "user", "message": {"content": "文字だけ"}},
            side,
            use("t1", "Read", "2026-11-28T09:01:00Z", file_path="a.py"),
            result("t1", "中身"),
        ],
    )

    assert [c.trace for c in ClaudeCodeRecord().read(source)] == ["t1"]


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ("ls -la src/relkb", "src/relkb"),
        ("cat README.md", "README.md"),
        ("cd /repo && pytest tests/unit -q", "tests/unit"),
        ("cd /repo; uv run mypy .", ""),
        ("git status", ""),
        ("grep -n 'a b' 'docs/x y.md'", "docs/x y.md"),
        # 閉じていない引用符でも落ちない
        ("echo 'oops docs/a.md", "docs/a.md"),
        ("grep -f=pats.txt src/a.py", "src/a.py"),
        ("cd /a", "/a"),
        ("cd /a;", ""),
        ("cd /a &&", ""),
        ("cd /a; cat b.md", "b.md"),
        # cd だけ（飛ばしたあとに cd だけが残る場合も）でも落ちない
        ("cd", ""),
        ("cd /a; cd", ""),
        ("cd /a ; cat b.md", "b.md"),
        # 1 行目だけを見る
        ("python3 - <<'PY'\nopen('x/y.txt')\nPY", ""),
    ],
)
def test_target_is_the_first_file_like_argument(tmp_path: Path, command: str, target: str) -> None:
    source = write(
        tmp_path / "s.jsonl", [use("t", "Bash", "2026-11-28T09:00:00Z", command=command)]
    )
    assert ClaudeCodeRecord().read(source)[0].target == target


def test_a_long_first_line_does_not_hang(tmp_path: Path) -> None:
    # 区切りの無い長い語を丸ごと分けると、時間が長さの 2 乗で延びる（100 万字で 20 秒を超える）
    command = "cat a.md " + "x" * 1_000_000
    path = write(
        tmp_path / "s.jsonl",
        [use("t1", "Bash", "2026-11-28T03:00:00Z", command=command), result("t1", "ok")],
    )
    started = time.process_time()

    [call] = ClaudeCodeRecord().read(path)

    assert (call.command, call.target) == (command, "a.md")
    assert time.process_time() - started < 2


def test_reason_keeps_text_when_exit_line_is_alone(tmp_path: Path) -> None:
    source = write(
        tmp_path / "s.jsonl",
        [
            use("a", "Bash", "2026-11-28T09:00:00Z", command="false"),
            result("a", "Exit code 1", error=True),
            use("b", "Bash", "2026-11-28T09:00:00Z", command="x"),
            result("b", "  hook に止められた  ", error=True),
        ],
    )
    assert [c.reason for c in ClaudeCodeRecord().read(source)] == [
        "Exit code 1",
        "hook に止められた",
    ]


def test_only_message_lines_are_read(tmp_path: Path) -> None:
    called, answered = use("t1", "Bash", "2026-11-28T09:00:00Z", command="ls"), result("t1", "ok")
    # api-request-blob は API に送った会話をまるごと写す。同じ呼び出しと結果を含む
    blob = {
        "type": "api-request-blob",
        "message": {
            "role": "user",
            "content": called["message"]["content"] + answered["message"]["content"],
        },
    }
    other = use("t2", "Bash", "2026-11-28T09:01:00Z", command="pwd")
    source = write(
        tmp_path / "s.jsonl",
        [called, answered, blob, {**other, "type": "attachment"}, {**other, "type": None}],
    )

    calls = ClaudeCodeRecord().read(source)

    assert [(c.position, c.trace, c.ok) for c in calls] == [(1, "t1", True)]


def test_missing_file_is_a_record_error(tmp_path: Path) -> None:
    with pytest.raises(RecordError, match="読めない"):
        ClaudeCodeRecord().read(str(tmp_path / "none.jsonl"))


def test_odd_entries_are_read_without_failing(tmp_path: Path) -> None:
    nameless = {"type": "tool_use", "input": {"command": "ls"}}
    source = write(
        tmp_path / "s.jsonl",
        [
            {"type": "assistant", "message": "文字のメッセージ"},
            {"type": "assistant", "timestamp": "いつか", "message": {"content": [nameless]}},
            use("m", "mcp__x__run", "2026-11-28T09:00:00Z", command="rm -r /"),
            result(
                "m",
                [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}],
                error=True,
            ),
            use("e", "Bash", "2026-11-28T09:00:00Z", command="x"),
            result("e", "Exit code 2\nline1\nline2", error=True),
        ],
    )

    odd, mcp, exit_ = ClaudeCodeRecord().read(source)

    assert (odd.tool, odd.trace, odd.at, odd.command) == ("", "", "", "")
    # シェルでないツールは、入力に command があってもコマンドを持たない
    assert (mcp.command, mcp.reason) == ("", "a\nb")
    assert exit_.reason == "line1\nline2（Exit code 2）"


def test_powershell_keeps_its_command(tmp_path: Path) -> None:
    source = write(
        tmp_path / "s.jsonl",
        [use("p", "PowerShell", "2026-11-28T09:00:00Z", command="Get-Content src/a.py")],
    )

    (call,) = ClaudeCodeRecord().read(source)

    assert (call.tool, call.command, call.target) == (
        "PowerShell",
        "Get-Content src/a.py",
        "src/a.py",
    )


def test_missing_parts_become_empty(tmp_path: Path) -> None:
    bare = {"type": "tool_use", "id": "b", "name": "Bash", "input": "壊れた入力"}
    source = write(
        tmp_path / "s.jsonl",
        [
            {"type": "assistant", "message": {"content": [bare]}},
            result("b", None, error=True),
            use("c", "Bash", "2026-11-28T09:00:00Z"),
            result("c", [{"type": "text"}], error=True),
        ],
    )

    bare_call, no_command = ClaudeCodeRecord().read(source)

    assert (bare_call.command, bare_call.at, bare_call.reason) == ("", "", "")
    assert (no_command.command, no_command.reason) == ("", "")


def test_half_of_a_surrogate_pair_does_not_stop_the_reading(tmp_path: Path) -> None:
    source = write(
        tmp_path / "s.jsonl",
        [
            use("t1", "Bash", "2026-11-28T09:23:01Z", command="echo 😀 \ud83d"),
            result("t1", "途中で切れた \ud83d", error=True),
            "[" * 200_000,
        ],
    )

    (call,) = ClaudeCodeRecord().read(source)

    assert (call.command, call.reason) == ("echo 😀 ?", "途中で切れた ?")
