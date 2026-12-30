"""データ用の git の呼び方（ADR 0032）。"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from relkb.adapters.outbound import kb_folder
from relkb.adapters.outbound.kb_folder import KbFolder
from relkb.domain.entities.records import Snapshot

from .conftest import git


def _folder(tmp_path: Path) -> KbFolder:
    folder = KbFolder(tmp_path / "kb")
    folder.prepare()
    return folder


def _alive(pid: int) -> bool:
    """プロセスが生きているか。終わって回収を待つだけのもの（Z）は生きていないとみなす。

    終わる途中のプロセスの stat を読むと、FileNotFoundError ではなく ProcessLookupError が出ることがある。
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError, ProcessLookupError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _gone(pid: int, within: float = 2.0) -> bool:
    """プロセスが within 秒のうちに止まるかを返す。

    強制で止める合図は届いてから止まるまでが非同期で、_stop_group は孫の終わりを待たない（管を持つ孫を
    待つと返らなくなるため）。合図の直後に 1 回だけ見ると、止まる途中のプロセスを生きていると数える。
    """
    deadline = time.monotonic() + within
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def test_git_limits_pack_memory_and_turns_off_background_maintenance(tmp_path: Path) -> None:
    folder = _folder(tmp_path)

    # 詰め直しの差分探しは 1 スレッド・16 MB まで。コミットのたびの裏の保守は起こさない
    assert folder._git("config", "--get", "pack.threads") == "1\n"
    assert folder._git("config", "--get", "pack.windowMemory") == "16m\n"
    assert folder._git("config", "--get", "maintenance.auto") == "false\n"


def test_failed_git_raises_with_its_error_output(tmp_path: Path) -> None:
    folder = _folder(tmp_path)

    with pytest.raises(subprocess.CalledProcessError) as caught:
        folder._git("rev-parse", "--verify", "no-such-ref")

    assert caught.value.returncode == 128
    assert caught.value.cmd[-3:] == ["rev-parse", "--verify", "no-such-ref"]
    assert caught.value.stdout == ""
    assert caught.value.stderr == "fatal: Needed a single revision\n"


def test_timeout_stops_what_git_started_and_lets_it_clean_up(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    child, flag = tmp_path / "child.pid", tmp_path / "stopped"
    # git が起こした sh が、さらに sleep を起こす（gc が repack と pack-objects を起こすのと同じ形）
    slow = f"!trap 'echo yes > {flag}; exit 0' TERM; sleep 30 & echo $! > {child}; wait"
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        folder._git("-c", f"alias.slow={slow}", "slow", timeout=1)
    elapsed = time.monotonic() - started

    # 孫まで止まり、終わりの合図で片付けが動き、強制で止めるのを待たずに返る
    assert _gone(int(child.read_text()))
    assert flag.read_text() == "yes\n"
    assert elapsed < 1 + kb_folder._STOP_GRACE


def test_timeout_forces_a_group_that_ignores_the_stop_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kb_folder, "_STOP_GRACE", 1)
    folder = _folder(tmp_path)
    child, shell = tmp_path / "child.pid", tmp_path / "shell.pid"
    stubborn = f"!trap '' TERM; echo $$ > {shell}; sleep 30 & echo $! > {child}; wait"
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        folder._git("-c", f"alias.stubborn={stubborn}", "stubborn", timeout=1)
    elapsed = time.monotonic() - started

    # 合図を無視する子と孫も、待ったあとに強制で止まる
    assert _gone(int(shell.read_text()))
    assert _gone(int(child.read_text()))
    assert 2 <= elapsed < 10


def test_a_forced_stop_does_not_leave_locks_that_block_later_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kb_folder, "_STOP_GRACE", 1)
    folder = _folder(tmp_path)
    inside = tmp_path / "kb" / ".git"
    # 前からあるロックは、ほかの git が使っているかもしれない
    (inside / "other.lock").touch()
    # コミットの途中で、終わりの合図に応じないまま強制で止められた git と同じものを残す
    names = "index.lock next-index-1.lock HEAD.lock refs/heads/main.lock"
    stuck = f"!trap '' TERM; cd .git && touch {names}; sleep 30 & wait"

    with pytest.raises(subprocess.TimeoutExpired):
        folder._git("-c", f"alias.stuck={stuck}", "stuck", timeout=1)

    assert [path.name for path in inside.rglob("*.lock")] == ["other.lock"]
    assert folder.sync(Snapshot((), (), ()), "after") == (None, True)
    assert git(tmp_path / "kb", "log", "-1", "--format=%s").strip() == "after"


def test_stopping_a_group_that_already_ended_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 時間切れと合図のすき間でグループが終わっていても、止める処理は例外を出さない
    ended = subprocess.Popen(
        [sys.executable, "-c", "pass"], process_group=0, stdout=subprocess.PIPE, text=True
    )
    ended.wait()
    kb_folder._stop_group(ended)

    monkeypatch.setattr(kb_folder, "_STOP_GRACE", 1)
    stubborn = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
        ],
        process_group=0,
        stdout=subprocess.PIPE,
        text=True,
    )
    killpg = os.killpg

    def vanishes_before_kill(pgid: int, sig: int) -> None:
        # 終わりの合図は無視され、強制で止める直前にグループが終わった、という順を作る
        if sig == signal.SIGKILL:
            killpg(pgid, signal.SIGKILL)
            raise ProcessLookupError

    monkeypatch.setattr(kb_folder.os, "killpg", vanishes_before_kill)
    kb_folder._stop_group(stubborn)

    assert stubborn.returncode == -signal.SIGKILL


def test_sync_drops_takes_a_copy_that_was_staged_but_never_committed(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    folder._git("commit", "--quiet", "--allow-empty", "-m", "start")
    copy = tmp_path / "kb" / "docs" / "d1.md"
    copy.parent.mkdir(exist_ok=True)
    copy.write_text("まとめ\n", encoding="utf-8")
    # 写しを索引に入れたところで落ちた（HEAD には無い）
    folder._git("add", "--", "docs/d1.md")

    assert folder.sync_drops([1], "dispose x1") == (None, 1)

    assert not copy.exists()
    assert folder._git("ls-files", "--", "docs") == ""


def test_the_users_ignore_and_attributes_files_do_not_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 設定のファイルを読ませなくても、既定の場所（~/.config/git/ignore と attributes）は読まれる
    config = tmp_path / "config" / "git"
    config.mkdir(parents=True)
    (config / "ignore").write_text("*.jsonl\n", encoding="utf-8")
    (config / "attributes").write_text("*.jsonl text eol=crlf\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    kb = KbFolder(tmp_path / "kb")
    kb.prepare()

    assert kb.sync(Snapshot((), (), ()), "startup") == (None, True)

    assert "claims.jsonl" in git(tmp_path / "kb", "ls-files").splitlines()
