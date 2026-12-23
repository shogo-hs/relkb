<p align="center"><img src="docs/assets/banner.png" alt="relkb"></p>

# relkb

**A knowledge base for AI agents. For every fact, it keeps where it came from, when it was true, and what was built on it.**

[Quick start](#quick-start) | [Docs](docs/operations.md) | [Changelog](CHANGELOG.md) | [日本語](README.md)

Your agent looks something up, and most of it is gone by the next session. `CLAUDE.md`, notes files, and built-in memory carry the text over, but not where it came from. When a number in them changes, nobody can say when it was true, what the source was, or which decisions relied on it.

relkb stores what your agent learns as a knowledge graph of short **claims**. Your agent uses it over [MCP](https://modelcontextprotocol.io) or [from the command line](docs/cli.md). Every claim keeps three things that notes lose:

- **Where it came from.** A source and a word-for-word quote. For web pages and stored documents, relkb checks that the quote is really there.
- **When it was true.** The dates the fact was true and, separately, the dates your agent believed it. The two differ whenever your agent finds out late. An old claim is closed, never overwritten, so you can look up both for any past day. Each fact also has the day it was last checked, and a date to check it again.
- **What rests on it.** An inference must be linked to the claims behind it, and a decision can be. When a fact is replaced, everything built on it is flagged.

![A fact changes, and the claims that rest on it are flagged](docs/assets/stale.gif)

A 2-minute introduction (with sound and captions; the voice is synthetic):

https://github.com/user-attachments/assets/72064221-7f89-4c29-ba13-fd0993418d2f

## What it looks like

In November, your agent reads a docs page and remembers three claims:

| | Claim | Rests on |
|---|---|---|
| c1 fact | The Acme API's free plan allows 100 requests per minute. | the docs page |
| c2 inference | The nightly sync sends 80 requests per minute, so it fits in Acme's free plan. | c1 |
| c3 decision | Ship the nightly sync without a request queue. | c2 (decided by Dana) |

On December 15, Acme lowers the limit to 60. Nobody tells your agent. But c1 was due for a recheck on December 20, so when a search returns it on December 22, it is marked `recheck due`. The agent fetches the page again, sees the new limit, and replaces c1 with a new claim, c4. From then on, a search about the sync returns this (real output, shortened; the data is an example):

```text
c3 [decision] Ship the nightly sync without a request queue.
   100% match / from 2026-11-20 / entities: Acme API / sources: person:Dana
   ⚠ basis closed: c1 (via c2) (use history to see what happened, then review this claim)
c2 [inference] The nightly sync sends 80 requests per minute, so it fits in Acme's free plan.
   66% match / from 2026-11-20 / entities: Acme API / sources: https://docs.acme.example/rate-limits
   ⚠ basis closed: c1 (use history to see what happened, then review this claim)
```

Nobody had to remember that the decision depended on a rate limit.

The old claim is still there. This is what `history` shows for c4 (also shortened):

```text
c4 [fact] The Acme API's free plan allows 60 requests per minute.
   valid from 2026-12-15 / recorded at 2026-12-22T09:00:00Z / checked on 2026-12-22, next due 2027-01-21
   source: https://docs.acme.example/rate-limits "From 2026-12-15, the free plan allows 60 requests per minute."
   replacement history (newest first):
     c4 from 2026-12-15 The Acme API's free plan allows 60 requests per minute.
     c1 2026-11-20 to 2026-12-15 The Acme API's free plan allows 100 requests per minute. (closed at 2026-12-22T09:00:00Z; reason: Acme lowered the limit)
```

The limit changed on December 15, but your agent found out on December 22. relkb keeps both dates, so a question about the days in between has two answers:

| On December 20 | Free plan limit | |
|---|---|---|
| What was true | 60 per minute | c4 |
| What your agent believed | 100 per minute | c1 |

Say your agent had raised the sync to 90 requests per minute that day. That would have broken the real limit, but you could see why: the agent still believed it was 100. To list everything for a past day, run [one `relkb query` command](docs/operations.md#ask-about-a-past-day).

## Quick start

You need [uv](https://docs.astral.sh/uv/) and git, on Linux or macOS (on Windows, use WSL). uv installs Python 3.14 for you.

**1. Install and start the server.** It listens on `127.0.0.1` only and runs until you stop it.

```bash
uv tool install git+https://github.com/shogo-hs/relkb
RELKB_LANG=en relkb serve
```

relkb's messages are in Japanese by default, and `RELKB_LANG=en` switches them to English.

**2. Connect your agent.** Leave the server running and open another terminal. For Claude Code:

```bash
claude mcp add --transport http --scope user relkb http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $(cat ~/.local/share/relkb/token)"
```

For other MCP clients, use the URL `http://127.0.0.1:8765/mcp` and the header `Authorization: Bearer <contents of ~/.local/share/relkb/token>`.

You can also skip the server and MCP. With [`relkb call`](docs/cli.md), your agent runs the same tools as commands.

**3. Tell your agent when to use it.** relkb never writes on its own. Add this to your agent's instructions (for Claude Code, `~/.claude/CLAUDE.md`):

```markdown
- Before researching something, search relkb. To read a claim in detail, pass its id to read_doc.
- Fetch web pages with relkb's fetch_doc and read them with read_doc, so that quotes can be checked.
- After researching something, write a note with write_doc, then remember each conclusion as one claim.
  Cite both the page's URL and the note (doc:d<number>).
```

Now ask your agent to look something up. In a new session, ask about it again.

Already have notes? Tell your agent which ones to move. A guide from the server tells it which parts become claims, and what to cite as their source.

To keep the server running in the background, see [Keep it running](docs/operations.md#keep-it-running).

## How it works

```mermaid
flowchart LR
  A["Agent sessions<br/>(any number)"] -- "MCP or<br/>command line" --> S["relkb<br/>checks every write"]
  S -- "claims and how they connect" --> DB[("graph database")]
  S -- "web pages and notes" --> D[("documents")]
  S -- "text export, committed on every change" --> G[("git history")]
  S -- "fetches pages" --> W["Web"]
```

**Facts you can trust**

- **relkb reads the source itself.** It fetches the page, keeps the text, and checks the quote against it. When a page changes, relkb keeps both versions and tells your agent which claims quoted a line that is gone. Numbers in a claim that do not appear in the source are marked. If the quote is not on the page, the claim is refused:

  ```text
  rejected: quote_not_found
  quote_not_found: No single line of the original(s) (doc:d1) contains the quote from https://docs.acme.example/rate-limits (or there is no body). Read the document again with read_doc, then call again with a word-for-word quote from a single line
  ```

- **Facts expire.** Each fact has a recheck interval. After that, search marks the fact `recheck due`, and marks everything that rests on it `basis recheck due`, until someone reads the source again.
- **Marks reach every level.** Facts and inferences are kept apart. When a claim is replaced or closed, the `basis closed` mark reaches every claim above it, however many steps away. A decision that cites no person is marked `not confirmed by a person`, so you can tell what you decided from what your agent assumed.
- **"It changed" is not "we were wrong".** A claim that changed keeps the dates it was true. A claim that was wrong from the start is closed as never true.
- **Only you can delete.** For a claim recorded by mistake, an agent can only propose deleting it. You approve that with a passkey.

**Made for agents**

- **MCP or the command line.** Every tool works both ways, with the same checks and the same replies. [`relkb call`](docs/cli.md) needs no running server, so it also works in scripts and on a computer where you cannot add MCP servers. While a server is running, the commands go through it, so you can use both at once.
- **Short answers first.** Search returns claims of one paragraph and says so when nothing matches. When a claim is not enough, `read_doc` opens the page or note behind it at the quoted line.
- **The server enforces the rules.** A call that breaks a rule is refused with the reason and the fix. The guides on what to record and how to choose sources also come from the server, as skills over MCP, so updating relkb updates them for every agent.
- **No duplicates under another name.** Each claim is linked to what it is about, shown as `entities` in the output above. An entity has a definition and a list of other names, and a search under any of them finds the claim. relkb refuses a claim that is almost the same as an active one, and shows the agent what is already there.
- **One server for all your agents.** Any number of sessions and MCP clients can use it at the same time, including [from your other machines](docs/operations.md#connect-from-other-machines). As soon as one session stores a claim, the others can find it. A claim can have a scope, such as a project name, so that a search can stay within one project.

**Yours to inspect and move**

- **You can read all of it.** `relkb read` prints every active claim as Markdown, and `relkb query` runs Cypher over all of them, closed ones included. relkb also records which client searched for what, what it got back, and what it wrote.
- **The text is always there.** Every change to a claim is a commit in a local git repository. If the database ever breaks, relkb can [rebuild your claims from that text](docs/operations.md#export-and-rebuild).
- **You can take part of it with you.** [Copy the current claims about one topic](docs/operations.md#copy-some-claims-to-another-relkb) to a relkb on another machine, with their sources and documents, or [read yours from claude.ai](docs/operations.md#read-from-claudeai-public-endpoint).

## It can also record how a task was done

The steps that got a task done, and the ones that failed, are rarely written down. relkb can keep them as a procedure for next time.

After a task, your agent loads the log of its Claude Code session into relkb: every command, and whether it worked. From the log, it writes a short procedure with one step per stage, and keeps the steps that failed and why. You decide whether to adopt a new procedure. The next time that task comes up, the agent looks up the adopted one instead of starting from trial and error.

Procedures age like facts. Each one shows when it last worked, and is marked when it is overdue for a check or when a claim it rests on is closed. You can also share a procedure as a file. relkb masks the passwords and keys it recognizes.

## Is it for you?

It fits if you have an AI agent, such as Claude Code, do research or work on long-running projects, and you want answers you can trace. Store what can change and what someone may ask about later: versions, limits, prices, findings, and decisions with their reasons.

It does not fit if you want one of these:

- **A replacement for `CLAUDE.md` or built-in memory.** Keep rules, preferences, and work in progress there. relkb stores only what your agent decides to write, with a source, and a claim is seen only when someone searches for it.
- **A document search engine.** You cannot list or search documents. You open one from a claim that cites it.

## Tools

Your agent can call each tool over MCP, or as `relkb call <tool> '<arguments as JSON>'`.

| | Tool | What it does |
|---|---|---|
| Claims | `search` | Find claims. Call it before researching |
| | `remember` | Store a claim, or replace an old one |
| | `recheck` | Confirm a claim with a fresh quote |
| | `retire` | Close a claim that has no replacement |
| | `history` | Show one claim's sources, bases, and past versions, or all claims about one thing |
| | `propose_disposal` | Propose deleting claims that were recorded by mistake |
| Documents | `fetch_doc` | Fetch a web page and keep its text |
| | `write_doc` / `read_doc` / `edit_doc` | Write, read, and edit notes |
| Procedures | `ingest_run` / `read_ops` | Load a finished session's log, and read it |
| | `write_procedure` / `decide_procedure` / `share_procedure` | Draft, adopt, and share a procedure |

The guides that the server hands out are four skills: [writing-claims](src/relkb/adapters/inbound/skills/en/writing-claims/SKILL.md), [keeping-documents](src/relkb/adapters/inbound/skills/en/keeping-documents/SKILL.md), [migrating-documents](src/relkb/adapters/inbound/skills/en/migrating-documents/SKILL.md), and [recording-operations](src/relkb/adapters/inbound/skills/en/recording-operations/SKILL.md).

## Your data

- Everything is in one folder, `~/.local/share/relkb` (change it with `RELKB_HOME`). Copy the folder to back it up. Delete it to remove everything.
- relkb sends no telemetry. It never calls a language model, so it needs no API key, and search works without [embeddings](docs/operations.md#use-embeddings-optional). The server goes online only to fetch a page your agent asked for, and to download a model if you turn embeddings on.
- The token in that folder is what lets a client connect. Do not commit it.
- Messages are in Japanese by default. For English, set `RELKB_LANG=en` for the server and in your shell. Your claims stay in whatever language they were written in.

To uninstall, run `uv tool uninstall relkb` and remove the server from your client.

## Status

relkb is pre-1.0 and maintained by one person, who uses it every day. The storage format can change between minor versions, and the [changelog](CHANGELOG.md) says so when it does. Storage uses [relate](https://relatedb.ai), an embedded graph database, pinned to one version.

## Learn more

- [docs/operations.md](docs/operations.md): run it as a service, connect from other machines, approve deletions, read your data, fix problems
- [docs/cli.md](docs/cli.md): use it from the command line
- [docs/adr/](docs/adr/README.md): design decisions and their reasons (in Japanese)
- [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md)

## License

[MIT](LICENSE)
