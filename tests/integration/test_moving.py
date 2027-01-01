"""別のマシンへの引っ越し。docs/operations に書いてあるコマンドを取り出し、上から順に流す。"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from relkb.adapters.home import Home, open_knowledge_base
from relkb.adapters.outbound.doc_folder import DocFiles
from relkb.adapters.outbound.kb_folder import read_snapshot

from .conftest import CALLER, FakeClock, fact, original

DOCS = Path(__file__).parents[2] / "docs"
PAGES = [
    ("operations.md", "### Move to another machine"),
    ("operations.ja.md", "### 別の機械に移す"),
]
URL = "https://acme.example/limits"
QUOTE = "無料のプランは 1 分に 120 回まで呼べる"

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync が無い")


@pytest.fixture
def machines(tmp_path: Path, clock: FakeClock) -> tuple[Path, Path]:
    """主張が 1 件ずつある、引っ越し元と移し先のホーム。移し先の主張は、まとめと原文を引く。"""
    old, new = tmp_path / "old", tmp_path / "new"
    with_data(old, clock, "引っ越し元で覚えた主張", "old-token")
    kb = open_knowledge_base(data(new), clock)
    original(kb, URL, QUOTE)
    assert kb.write_doc(CALLER, "上限のまとめ", QUOTE).ok
    sources = [{"locator": place, "quote": QUOTE} for place in (URL, "doc:d2")]
    assert kb.remember(CALLER, fact("移し先で先に覚えた主張", sources=sources)).ok
    kb.close()
    data(new).token_file.write_text("new-token", encoding="utf-8")
    # ssh の代わりに、移し先のホームでコマンドを流す。rsync もこれを使う
    tools = tmp_path / "bin"
    tools.mkdir()
    fake = tools / "ssh"
    fake.write_text(f'#!/bin/sh\nshift\ncd "{new}" && HOME="{new}" exec sh -c "$*"\n')
    fake.chmod(0o755)
    (tools / "relkb").symlink_to(Path(sys.executable).with_name("relkb"))
    return old, new


def data(root: Path) -> Home:
    return Home(root / ".local/share/relkb")


def with_data(root: Path, clock: FakeClock, text: str, token: str) -> None:
    kb = open_knowledge_base(data(root), clock)
    assert kb.remember(CALLER, fact(text)).ok
    kb.close()
    data(root).token_file.write_text(token, encoding="utf-8")


def commands(page: str, heading: str) -> list[str]:
    """引っ越しの節にある bash のコマンドを、書いてある順に返す。"""
    text = (DOCS / page).read_text(encoding="utf-8")
    section = re.split(r"^### ", text.split(heading + "\n")[1], flags=re.MULTILINE)[0]
    return re.findall(r"```bash\n(.*?)```", section, flags=re.DOTALL)


def run(root: Path, command: str) -> subprocess.CompletedProcess[str]:
    path = f"{root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RELKB_", "RSYNC_"))}
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", command],
        env={**env, "HOME": str(root), "PATH": path, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=False,
    )


def claims(root: Path) -> list[str]:
    """開き直した relkb で有効な主張。"""
    result = run(root, 'relkb query "MATCH (c:Claim) WHERE c.closed_at IS NULL RETURN c.text"')
    return sorted(re.findall(r'"c.text": "(.*?)"', result.stdout))


@pytest.mark.parametrize(("page", "heading"), PAGES, ids=["en", "ja"])
def test_moving_to_an_empty_machine_copies_everything(
    machines: tuple[Path, Path], page: str, heading: str
) -> None:
    old, new = machines
    shutil.rmtree(new / ".local")

    copied = run(old, commands(page, heading)[0])

    assert (copied.returncode, copied.stderr) == (0, "")
    assert claims(new) == ["引っ越し元で覚えた主張"]
    assert data(new).token_file.read_text(encoding="utf-8") == "old-token"
    assert data(new).root.stat().st_mode & 0o777 == data(old).root.stat().st_mode & 0o777


@pytest.mark.parametrize(("page", "heading"), PAGES, ids=["en", "ja"])
def test_moving_does_not_overwrite_claims_on_the_new_machine(
    machines: tuple[Path, Path], page: str, heading: str
) -> None:
    old, new = machines

    copied = run(old, commands(page, heading)[0])

    assert claims(new) == ["移し先で先に覚えた主張"]
    assert copied.returncode == 1
    assert "File exists" in copied.stderr


@pytest.mark.parametrize(("page", "heading"), PAGES, ids=["en", "ja"])
def test_moving_to_a_machine_in_use_keeps_the_claims_of_both(
    machines: tuple[Path, Path], page: str, heading: str
) -> None:
    old, new = machines
    copy, *rest = commands(page, heading)
    run(old, copy)

    # 置き場をよける（移し先）→ コピーする（元）→ 主張を足す・合言葉を残す（移し先）
    steps = [(new, command) for command in rest]
    for root, command in [*steps[:1], (old, copy), *steps[1:]]:
        result = run(root, command)
        assert result.returncode == 0, result.stderr

    assert claims(new) == ["引っ越し元で覚えた主張", "移し先で先に覚えた主張"]
    home = data(new)
    assert home.token_file.read_text(encoding="utf-8") == "new-token"
    # 足した主張の出所は、移した先の原文とまとめを指す
    docs = DocFiles(home.docs)
    assert [docs.body(n) for n in docs.by_origin(URL)] == [QUOTE]
    snapshot = read_snapshot(home.kb)
    added = next(c for c in snapshot.claims if c.text == "移し先で先に覚えた主張")
    places = {s.id: s.locator for s in snapshot.sources}
    notes = [places[c.source] for c in added.cites if places[c.source].startswith("doc:d")]
    assert [docs.body(int(n.removeprefix("doc:d"))) for n in notes] == [QUOTE]
