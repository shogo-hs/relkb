"""英語（`RELKB_LANG=en`）で動かしたとき、エージェントと人が読む文に日本語が残らないことを、通しで確かめる（ADR 0041）。"""

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from relkb.adapters.home import Home, open_knowledge_base
from relkb.adapters.inbound.cli import main
from relkb.adapters.inbound.public import public_mcp
from relkb.adapters.inbound.server import Fetches, build_mcp
from relkb.i18n import set_language

from .conftest import FakeClock
from .test_admin import Authenticator, decide, enroll, running, send, signed

JAPANESE = re.compile(r"[　-ヿ一-鿿＀-￯]")
ORIGINAL = "Rate limits: the free plan allows 100 requests per minute.\nBursts are not supported.\n"
QUOTE = "the free plan allows 100 requests per minute"


@pytest.fixture(autouse=True)
def _english(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("RELKB_LANG", "en")
    set_language("en")
    yield
    set_language("ja")


def converse(home: Home, clock: FakeClock, calls: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """ツールを順に呼び、返事を返す。"""

    async def run() -> list[str]:
        kb = open_knowledge_base(home, clock)
        fetches = Fetches()
        try:
            async with Client(build_mcp(kb, clock, fetches)) as client:
                found = []
                for tool, arguments in calls:
                    result = await client.call_tool(tool, arguments, raise_on_error=False)
                    found.append("\n".join(getattr(c, "text", "") for c in result.content))
                return found
        finally:
            fetches.close()
            kb.close()

    return asyncio.run(run())


def fact(text: str, quote: str = QUOTE, **more: Any) -> tuple[str, dict[str, Any]]:
    source = {"locator": "doc:d1", "quote": quote}
    return "remember", {
        "text": text,
        "kind": "fact",
        "recheck_days": 30,
        "sources": [source],
        **more,
    }


@pytest.mark.parametrize(("build", "least"), [(build_mcp, 20), (public_mcp, 4)])
def test_everything_the_server_hands_out_is_in_english(
    home: Home, clock: FakeClock, build: Any, least: int
) -> None:
    async def run() -> str:
        kb = open_knowledge_base(home, clock)
        fetches = Fetches()
        try:
            texts = []
            async with Client(build(kb, clock, fetches)) as client:
                texts.append(client.instructions or "")
                texts += [tool.model_dump_json() for tool in await client.list_tools()]
                for resource in await client.list_resources():
                    texts.append(resource.model_dump_json())
                    texts += [
                        getattr(item, "text", "")
                        for item in await client.read_resource(resource.uri)
                    ]
            assert len(texts) >= least
            return "\n".join(texts)
        finally:
            fetches.close()
            kb.close()

    assert JAPANESE.findall(asyncio.run(run())) == []


def test_a_claim_lives_and_dies_in_english(home: Home, clock: FakeClock) -> None:
    acme = [{"name": "Acme API", "definition": "The example API"}]
    first = converse(
        home,
        clock,
        [
            ("search", {"query": "Acme rate limit"}),
            ("write_doc", {"title": "Acme API docs", "body": ORIGINAL, "origin": "Acme docs"}),
            fact("The Acme API allows 100 requests per minute.", about=acme),
            fact("The Acme API allows 500 requests per minute.", quote="500 requests per minute"),
            fact("The Acme API allows 100 requests per minute."),
            (
                "remember",
                {
                    "text": "We do not need a request queue for the nightly Acme sync.",
                    "kind": "inference",
                    "sources": [{"locator": "doc:d1", "quote": QUOTE}],
                    "based_on": [{"claim": "c1", "effect": "The sync sends 80 requests a minute"}],
                },
            ),
            ("read_doc", {"claim": "c1"}),
            ("history", {"id": "e1"}),
            ("remember", {"text": "", "kind": "guess", "sources": []}),
            ("remember", {"kind": 3}),
        ],
    )
    clock.now += timedelta(days=40)
    second = converse(
        home,
        clock,
        [
            ("search", {"query": "Acme rate limit"}),
            (
                "edit_doc",
                {"doc": "doc:d1", "new": "x", "append": True},
            ),
            ("retire", {"id": "c1", "reason": "The plan was discontinued"}),
            ("search", {"query": "Acme sync queue"}),
            ("history", {"id": "c2"}),
            ("propose_disposal", {"claims": ["c1"], "reason": "Recorded by mistake"}),
            ("read_ops", {"view": "vocab"}),
            ("read_ops", {"view": "nonsense"}),
            ("search", {"query": "nightly sync", "scope": "sales", "kind": "decision"}),
        ],
    )

    assert first[2].splitlines()[0].startswith("Remembered c1")
    assert first[3].splitlines()[0] == "rejected: quote_not_found"
    assert "recheck due" in second[0]
    assert "basis closed" in second[3]
    assert second[-1].splitlines()[1:] == [
        'The scope "sales" has no active claims',
        'Without the scope "sales" and the kind "decision", 1 claim(s) match '
        "(search again without scope and kind)",
    ]
    assert [reply for reply in [*first, *second] if JAPANESE.search(reply)] == []


def test_read_doc_stays_within_the_limit_with_every_note_in_english(
    home: Home, clock: FakeClock
) -> None:
    # 日本語より長い英語の案内が 2 つ付き、本文が枠の近くまで入る形にする
    widths = range(300, 460, 5)
    bodies = [
        "\n".join(("HIT" if n % 10 == 5 else "") + "x" * width for n in range(80))
        for width in widths
    ]
    calls: list[tuple[str, dict[str, Any]]] = [
        ("write_doc", {"title": f"Long {n}", "body": body}) for n, body in enumerate(bodies)
    ]
    calls += [("read_doc", {"doc": f"d{n + 1}", "find": "HIT"}) for n in range(len(bodies))]

    replies = converse(home, clock, calls)[len(bodies) :]

    lengths = [len(reply) for reply in replies]
    assert 9_800 < max(lengths) <= 10_000
    assert all("more place(s) match" in reply for reply in replies)
    assert all("lines are shown before and after each match" in reply for reply in replies)


@pytest.mark.parametrize(
    "command",
    [[], *([name] for name in ("serve", "read", "query", "call", "tools", "export", "import"))],
)
def test_the_help_is_in_english(command: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main([*command, "--help"])

    assert stopped.value.code == 0
    assert JAPANESE.findall(capsys.readouterr().out) == []


def test_the_commands_answer_in_english(
    home: Home, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    converse(
        home,
        clock,
        [
            ("write_doc", {"title": "Acme API docs", "body": ORIGINAL, "origin": "Acme docs"}),
            fact("The Acme API allows 100 requests per minute."),
        ],
    )

    assert main(["read"]) == 0
    assert main(["tools"]) == 0
    assert main(["call", "search", json.dumps({"query": "Acme"})]) == 0
    assert main(["call", "nonsense", "{"]) == 1
    assert main(["query", "MATCH (c:Claim RETURN c"]) == 1
    shown = capsys.readouterr()

    assert JAPANESE.findall(shown.out + shown.err) == []
    assert JAPANESE.findall((home.kb / "README.md").read_text(encoding="utf-8")) == []


def test_the_approval_page_is_in_english(home: Home, clock: FakeClock) -> None:
    converse(
        home,
        clock,
        [
            ("write_doc", {"title": "Acme API docs", "body": ORIGINAL, "origin": "Acme docs"}),
            fact("The Acme API allows 100 requests per minute."),
            ("retire", {"id": "c1", "reason": "Recorded by mistake"}),
            ("propose_disposal", {"claims": ["c1"], "reason": "Recorded by mistake"}),
        ],
    )
    with running(home, clock, lambda kb: None) as admin:
        pages = [send(admin, "/").text, send(admin, "/passkeys").text]
        key = Authenticator()
        pages.append(enroll(admin, key).text)
        pages += [send(admin, path).text for path in ("/", "/passkeys", "/p/1", "/p/99")]
        pages.append(decide(admin, 1, signed(admin, key, 1, "approve")).text)
        pages.append(send(admin, "/p/1").text)

    assert '<html lang="en">' in pages[0]
    assert [page for page in pages if JAPANESE.search(page)] == []


@pytest.mark.parametrize(
    "record", [None, "broken", "[]", "{}", '{"lang": ["ja"]}', '{"lang": "fr"}']
)
def test_without_the_setting_the_command_speaks_english(
    record: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("RELKB_LANG")
    monkeypatch.setenv("HOME", str(tmp_path))
    # setup の控えが無くても、読めなくても、英語で動く
    if record is not None:
        (tmp_path / ".config").mkdir()
        (tmp_path / ".config/relkb-setup.json").write_text(record)

    with pytest.raises(SystemExit):
        main(["--help"])

    out = capsys.readouterr().out
    assert "A graph knowledge base" in out
    assert JAPANESE.search(out) is None
