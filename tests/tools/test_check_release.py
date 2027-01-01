"""公開の workflow（publish.yml）と tools/check_release.py が、載せてはいけない版を載せる前に止めることを確かめる。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # pre-commit が連れてくる

REPO = Path(__file__).parents[2]
SCRIPT = REPO / "tools" / "check_release.py"
WORKFLOW = REPO / ".github" / "workflows" / "publish.yml"
NAME = "io.github.acme/relkb"
REVIEWER = {"type": "User", "reviewer": {"login": "someone"}}


def check(cwd: Path, *args: str, given: str = "") -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603  引数はこのテストが決めた値だけ
        [sys.executable, str(SCRIPT), *args], cwd=cwd, input=given, capture_output=True, text=True
    )
    return done.returncode, done.stdout.strip()


def jobs() -> dict[str, Any]:
    text = WORKFLOW.read_text(encoding="utf-8") if WORKFLOW.is_file() else "jobs: {}"
    found: dict[str, Any] = yaml.safe_load(text)["jobs"]
    return found


def commands(job: str) -> list[str]:
    return [step["run"] for step in jobs().get(job, {}).get("steps", []) if "run" in step]


@pytest.fixture
def release(tmp_path: Path) -> Path:
    """版 1.2.3 として、そのまま公開できるリポジトリ。"""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "relkb"\nversion = "1.2.3"\n')
    (tmp_path / "README.md").write_text(f"# relkb\n\n<!-- mcp-name: {NAME} -->\n")
    list_as(tmp_path, "1.2.3", "1.2.3")
    return tmp_path


def list_as(root: Path, server: str, package: str) -> None:
    listing = {"name": NAME, "version": server, "packages": [{"version": package}]}
    (root / "server.json").write_text(json.dumps(listing))


def test_a_release_with_matching_versions_passes(release: Path) -> None:
    assert check(release, "versions", "v1.2.3") == (0, "versions: 問題なし")


def test_a_tag_that_differs_from_the_package_is_stopped(release: Path) -> None:
    assert check(release, "versions", "v1.2.4") == (
        1,
        "::error::タグ v1.2.4 と、pyproject.toml の版 1.2.3 が違う",
    )


@pytest.mark.parametrize(("server", "package"), [("1.2.2", "1.2.3"), ("1.2.3", "1.2.2")])
def test_a_listing_left_at_an_old_version_is_stopped(
    release: Path, server: str, package: str
) -> None:
    list_as(release, server, package)

    assert check(release, "versions", "v1.2.3") == (
        1,
        f"::error::server.json の版 {server}・{package} と、pyproject.toml の版 1.2.3 が違う",
    )


def test_a_release_that_the_registry_cannot_take_is_stopped(release: Path) -> None:
    (release / "README.md").write_text("# relkb\n")
    no_name = check(release, "versions", "v1.2.3")
    (release / "server.json").unlink()
    no_listing = check(release, "versions", "v1.2.3")

    assert no_name[0] == 1
    assert NAME in no_name[1]
    assert no_listing == (1, "::error::server.json が無い")


def server(version: str) -> list[str]:
    """最初の要求に、渡した版で返事をする作り物の MCP サーバー。入力が閉じられるまで終わらない。"""
    reply = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"version": version}}})
    code = "import sys; sys.stdin.readline(); print(sys.argv[1], flush=True); sys.stdin.read()"
    return [sys.executable, "-c", code, reply]


def test_a_package_that_starts_passes(release: Path) -> None:
    assert check(release, "start", *server("1.2.3")) == (0, "start: 問題なし")


def test_a_package_that_does_not_start_is_stopped(release: Path) -> None:
    silent = "::error::配布物の MCP サーバーが起動しない（返事: 無し）"

    assert check(release, "start", sys.executable, "-c", "raise SystemExit(1)") == (1, silent)
    # 起動したまま返事をしない物も、待つ時間を過ぎたら止める。子のプロセスが出力を握っていても待ち続けない
    hang = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'])"
    assert check(release, "start", "--wait", "2", sys.executable, "-c", hang) == (1, silent)


def test_a_package_that_starts_as_another_version_is_stopped(release: Path) -> None:
    assert check(release, "start", *server("1.2.2")) == (
        1,
        "::error::起動した版 1.2.2 と、pyproject.toml の版 1.2.3 が違う",
    )


@pytest.mark.parametrize(
    ("environment", "code"),
    [
        ({"protection_rules": [{"type": "required_reviewers", "reviewers": [REVIEWER]}]}, 0),
        ({"protection_rules": [{"type": "required_reviewers", "reviewers": []}]}, 1),
        ({"protection_rules": [{"type": "branch_policy"}]}, 1),
        ({"protection_rules": []}, 1),
        # 環境がまだ無いときの GitHub の返事
        ({"message": "Not Found", "status": "404"}, 1),
        (None, 1),
    ],
)
def test_the_workflow_first_stops_when_nobody_has_to_approve(
    tmp_path: Path, environment: dict[str, Any] | None, code: int
) -> None:
    # workflow に書いてある最初のコマンドを、作り物の gh でそのまま流す
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps(environment) if environment else "")
    gh = tmp_path / "gh"
    gh.write_text(f'#!/bin/sh\ncat "{answer}"\n')
    gh.chmod(0o755)

    done = subprocess.run(  # noqa: S603  流すのは、このリポジトリの workflow のコマンドだけ
        ["bash", "-e", "-c", next(iter(commands("check")), "exit 99")],  # noqa: S607
        cwd=REPO,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "acme/relkb",
        },
        capture_output=True,
        text=True,
    )

    assert done.returncode == code
    assert ("承認する人が設定されていない" in done.stdout) == (code == 1)


def test_nothing_is_published_before_the_checks_and_the_approval() -> None:
    order = {name: (job.get("needs"), job.get("environment")) for name, job in jobs().items()}

    assert order == {"check": (None, None), "pypi": ("check", "pypi"), "registry": ("pypi", None)}
    checks = [name for run in commands("check") for name in ("versions", "start") if name in run]
    assert checks == ["versions", "start"]


def test_no_password_is_kept_for_publishing() -> None:
    # 公開のジョブだけが、その実行に限った証明（OIDC）を受け取れる。ほかの権限は持たない
    allowed = {name: job["permissions"] for name, job in jobs().items() if name != "check"}

    assert allowed == {"pypi": {"id-token": "write"}, "registry": {"id-token": "write"}}
    assert "id-token" not in jobs()["check"]["permissions"]
    assert "--trusted-publishing always" in commands("pypi")[0]
    assert "login github-oidc" in commands("registry")[0]
    assert "secrets." not in WORKFLOW.read_text(encoding="utf-8")


def test_a_rerun_skips_what_is_already_published() -> None:
    # 失敗した版を流し直すと、もう載った同じ物は飛ばして、残りから進む
    flags = {job: [word for run in commands(job) for word in run.split()] for job in jobs()}

    assert "--check-url" in flags.get("pypi", [])
    assert "--skip-existing" in flags.get("registry", [])
