import contextlib
import os
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import relate

from relkb.adapters.home import Home, KnowledgeBase, open_knowledge_base
from relkb.application.services.replies import Caller, Reply
from relkb.application.use_cases.remember import RememberRequest
from relkb.i18n import set_language

CALLER = Caller(client="test")
SOURCE = {"locator": "docs/handbook.md", "quote": "原文のままの引用"}
# 変換サービスが返したエラーページ。0.5.3 までは、これをサーバーが取れた原文として置いていた（ADR 0026）
ERROR_PAGE = (
    "Title: Forbidden\n\nURL Source: https://example.com/page\n\n"
    "Warning: Target URL returned error 403: Forbidden\n\n"
    "Markdown Content:\n" + "このページを見る権限がありません。\n" * 10
)


class FakeClock:
    """テストが進められる時計。日付がタイムゾーンで変わらないように、正午（UTC）にしている。"""

    def __init__(self) -> None:
        self.now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def fact(text: str, **overrides: object) -> RememberRequest:
    """決まりを全部守った「事実」の入力を作る。テストは、変えたい欄だけを渡す。"""
    values: dict[str, object] = {"kind": "fact", "sources": [SOURCE], "recheck_days": 30}
    return RememberRequest(text=text, **{**values, **overrides})  # type: ignore[arg-type]


def original(
    kb: KnowledgeBase,
    url: str,
    body: str,
    checked: str = "2026-11-25T12:00:00Z",
    via: str = "direct",
) -> None:
    """URL の原文を置き場に置く（URL を出所にした引用は、その URL の原文が無いと断られる）。"""
    kb.docs.create(kind="source", title="ページ", origin=url, via=via, at=checked, body=body)


def response(id_: str, *rows: dict[str, Any]) -> list[dict[str, Any]]:
    """Claude Code の記録の行を、1 つの応答の呼び出しにする（1 件ずつ別の行で、同じ message の id を持つ）。"""
    return [{**row, "message": {**row["message"], "id": id_}} for row in rows]


@contextmanager
def machine_zone(name: str) -> Iterator[None]:
    """機械のタイムゾーンを、中のあいだだけ name にする。"""
    before = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()


@pytest.fixture
def utc_machine() -> Iterator[None]:
    """機械のタイムゾーンを UTC にする（relkb read のように、機械のタイムゾーンで日付にするものを試すとき）。"""
    with machine_zone("UTC"):
        yield


@pytest.fixture
def english() -> Iterator[None]:
    """返事の文を、中のあいだだけ英語にする。"""
    set_language("en")
    yield
    set_language("ja")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    # どのテストも、本物のデータの置き場には触らない（コマンドは RELKB_HOME を見る）
    monkeypatch.setenv("RELKB_HOME", str(tmp_path / "home"))
    # 手元で埋め込みを設定していても、テストは本物のモデルを読み込まない
    monkeypatch.delenv("RELKB_EMBED_MODEL", raising=False)
    # 手元で MCP Events を有効にしていても、テストの常駐には載せない
    monkeypatch.delenv("RELKB_EVENTS", raising=False)
    # 変換サービスを設定していても、テストは外へ取りに行かない
    monkeypatch.delenv("RELKB_READER_URL", raising=False)
    # 承認画面を設定していても、テストの提案の返事に本物の URL を書かない
    monkeypatch.delenv("RELKB_ADMIN_PORT", raising=False)
    monkeypatch.delenv("RELKB_ADMIN_ORIGIN", raising=False)
    # ロックが取れないときは待たずに断る（待つことを確かめるテストは、自分で秒数を入れる）
    monkeypatch.setattr("relkb.adapters.home.LOCK_WAIT_SECONDS", 0)
    # git のフックの中から流されると GIT_INDEX_FILE などが入っていて、テストの git が別の index を読む
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    return Home(tmp_path / "home")


@pytest.fixture
def kb(home: Home, clock: FakeClock) -> Iterator[KnowledgeBase]:
    opened = open_knowledge_base(home, clock)
    yield opened
    # snapshot は前に読んだ主張を使い回す。どのテストの書き込みのあとでも、全部を読み直した中身と同じか
    # （テストが先に閉じていれば比べない）
    with contextlib.suppress(relate.ProgrammingError):
        assert opened.store.snapshot(with_calls=False).claims == tuple(opened.store._claims())
    opened.close()


def reason(reply: Reply) -> str:
    assert reply.ok is False
    # 拒否には、理由の名前ごとに直し方の文が付く
    assert all(
        line.split(": ", 1)[1].strip() for line in reply.text.splitlines()[1:] if ": " in line
    )
    assert "None" not in reply.text
    return reply.text.splitlines()[0]


def claim_count(kb: KnowledgeBase) -> int:
    return len(kb.store.snapshot(with_calls=False).claims)


def last_outcome(kb: KnowledgeBase) -> str:
    return kb.store.snapshot(with_calls=True).calls[-1].outcome


def content(text: str) -> list[str]:
    """返事のうち、タグで囲まれた中身の行を返す。タグの ID が前後で同じことも確かめる。"""
    tagged = re.search(r"<kb_content id=(\w+)>\n(.*)\n</kb_content id=\1>", text, re.DOTALL)
    assert tagged is not None, text
    return tagged[2].splitlines()


def ids(text: str) -> list[str]:
    return [line.split()[0] for line in content(text) if re.match(r"c\d+ ", line)]


def git(folder: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=folder,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()
