"""PyPI の説明（README.md）と、MCP の公式の一覧に出す server.json が、そのまま公開できる形かを確かめる。"""

import json
import re
from importlib.metadata import version
from pathlib import Path

REPO = Path(__file__).parents[2]
README = (REPO / "README.md").read_text()
OURS = re.compile(
    r"https://(?:github\.com/shogo-hs/relkb/blob|raw\.githubusercontent\.com/shogo-hs/relkb)/main/([^#]*)"
)


def targets() -> list[str]:
    """README.md のリンクと画像の行き先を、書いてある順に返す。

    Returns:
        行き先の並び。ページの中の見出しへのリンク（# で始まる物）は除く。
    """
    found = re.findall(r'\]\(([^)\s]+)\)|(?:src|href)="([^"]+)"', README)
    return [target for pair in found if not (target := "".join(pair)).startswith("#")]


def test_every_link_and_image_opens_outside_github() -> None:
    # PyPI は README.md だけを載せるので、リポジトリの中の相対の行き先は開かない
    assert [target for target in targets() if not target.startswith("https://")] == []


def test_links_to_our_files_point_at_files_that_exist() -> None:
    files = [match[1] for target in targets() if (match := OURS.match(target))]

    assert "docs/connect.md" in files
    assert [file for file in files if not (REPO / file).is_file()] == []


def test_the_registry_can_tell_that_the_package_is_ours() -> None:
    server = json.loads((REPO / "server.json").read_text())

    # 公式の一覧は、PyPI の説明の中のこの行で、名前と配布物の持ち主が同じかを確かめる
    assert re.findall(r"<!-- mcp-name: (\S+) -->", README) == [server["name"]]
    assert [package["identifier"] for package in server["packages"]] == ["relkb"]
    # 一覧は 100 字を超える説明を断る
    assert len(server["description"]) <= 100


def test_the_listing_has_the_same_version_as_the_package() -> None:
    server = json.loads((REPO / "server.json").read_text())

    # pyproject.toml の版を上げたら、server.json の 2 か所も同じ版にする（ADR 0046）
    assert [server["version"], server["packages"][0]["version"]] == [version("relkb")] * 2
