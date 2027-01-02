<p align="center"><img src="https://raw.githubusercontent.com/shogo-hs/relkb/main/docs/assets/banner.png" alt="relkb: a knowledge base for AI agents"></p>

# relkb

**A knowledge base for AI agents. It keeps what your agent finds out, with the source and the dates it was true, so the next session can use it. When a fact such as an API limit changes and your agent updates it, relkb lists the decisions that relied on it, so they can be reviewed.**

Use it over [MCP](https://modelcontextprotocol.io) or [from the command line](https://github.com/shogo-hs/relkb/blob/main/docs/cli.md). relkb keeps its data in one folder on your machine.

[Quick start](#quick-start) | [Connect your app](https://github.com/shogo-hs/relkb/blob/main/docs/connect.md) | [Docs](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md) | [Changelog](https://github.com/shogo-hs/relkb/blob/main/CHANGELOG.md) | [日本語](https://github.com/shogo-hs/relkb/blob/main/README.ja.md)

![An API limit changes, the old fact is replaced, and the inference and the decision that relied on it get a ⚠ asking for review](https://raw.githubusercontent.com/shogo-hs/relkb/main/docs/assets/stale.gif)

> **日本語で使う方へ:** [README.ja.md](https://github.com/shogo-hs/relkb/blob/main/README.ja.md) を読み、そこにあるとおり `RELKB_LANG=ja` を付けて始めてください。このページのコマンドは relkb を英語で設定するので、エージェントが書く記録も英語になることがあります。

## It keeps what notes lose: the source, the dates it was true, and what rests on it

Your agent looks something up, and most of it is gone by the next session. `CLAUDE.md`, notes files, and built-in memory carry the text over, but rarely where it came from. When a limit or a price in them changes, nobody can say how long it was true, what the source was, or which decisions relied on it.

With relkb, your agent writes down what it learns as **claims**: short statements, a paragraph at most. Facts, inferences, and decisions are kept apart, and links between them show which rests on which. Together they form a knowledge graph. Every claim keeps three things:

- **Where it came from.** A source and a word-for-word quote. For web pages and stored documents, relkb checks that the quote is really there.
- **When it was true.** The dates when the fact was true and, separately, when your agent believed it. An old claim is never overwritten. It stays, with an end date and a reason (relkb calls this closing a claim). For any past day, you can look up what was true and what your agent believed.
- **What rests on it.** An inference must name the claims it rests on. For a decision, this is optional. When a fact is replaced, every claim that rests on it, directly or not, is marked in search results with a ⚠ that asks for a review.

relkb does not watch web pages for you. Instead, each fact has a date to check it again. After that date, search marks it `recheck due`, and your agent knows to read the source again.

A 2-minute video introduction (with sound and captions; the voice is synthetic):

https://github.com/user-attachments/assets/72064221-7f89-4c29-ba13-fd0993418d2f

## Example: an API limit changes, and a decision needs another look

In November, your agent reads a docs page and remembers three claims:

| | Claim | Source, and what it rests on |
|---|---|---|
| c1 fact | The Acme API's free plan allows 100 requests per minute. | source: the API docs |
| c2 inference | The nightly sync sends 80 requests per minute, so it fits in Acme's free plan. | rests on c1 |
| c3 decision | Ship the nightly sync without a request queue. | rests on c2; source: Dana |

On December 15, Acme lowers the limit to 60. Nobody tells your agent. But c1 was due for a recheck on December 20, so when a search returns it on December 22, it is marked `recheck due`. The agent fetches the page again, sees the new limit, and replaces c1 with a new claim, c4. From then on, a search about the sync returns this (real output, shortened; the data is an example):

```text
c3 [decision] Ship the nightly sync without a request queue.
   100% match / from 2026-11-20 / entities: Acme API / sources: person:Dana
   ⚠ basis closed: c1 (via c2) (use history to see what happened, then review this claim)
c2 [inference] The nightly sync sends 80 requests per minute, so it fits in Acme's free plan.
   66% match / from 2026-11-20 / entities: Acme API / sources: https://docs.acme.example/rate-limits
   ⚠ basis closed: c1 (use history to see what happened, then review this claim)
```

The ⚠ mark means that c1, which these claims rest on, has been closed, so they need another look. Nobody had to remember that the decision depended on a rate limit.

### You can also ask what was true on a past day

The old claim stays, with the dates it was true and the reason it was closed. The limit changed on December 15, but your agent found out on December 22. relkb keeps both dates, so a question about the days in between has two answers:

| On December 20 | Free plan limit | |
|---|---|---|
| What was true | 60 per minute | c4 |
| What your agent believed | 100 per minute | c1 |

Say your agent had raised the sync to 90 requests per minute that day. That would have broken the real limit, but you could see why: the agent still believed it was 100. To list everything for a past day, run [one `relkb query` command](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#ask-about-a-past-day).

<details>
<summary>What <code>history</code> shows for c4</summary>

Real output, shortened:

```text
c4 [fact] The Acme API's free plan allows 60 requests per minute.
   valid from 2026-12-15 / recorded at 2026-12-22T09:00:00Z / checked on 2026-12-22, next due 2027-01-21
   source: https://docs.acme.example/rate-limits "From 2026-12-15, the free plan allows 60 requests per minute."
   replacement history (newest first):
     c4 from 2026-12-15 The Acme API's free plan allows 60 requests per minute.
     c1 2026-11-20 to 2026-12-15 The Acme API's free plan allows 100 requests per minute. (closed at 2026-12-22T09:00:00Z; reason: Acme lowered the limit)
```

</details>

## Quick start

**Using Codex, Cursor, VS Code, or Claude Desktop?** Go to [Connect your app](https://github.com/shogo-hs/relkb/blob/main/docs/connect.md). One setting makes the app run `relkb mcp`, with no service to register and no token to copy. It works in Claude Code too.

For Claude Code, you can set up everything with one command. You need [uv](https://docs.astral.sh/uv/) and git, on Linux or macOS (on Windows, use WSL). uv installs Python 3.14 for you.

```bash
uv tool install relkb && "$(uv tool dir --bin)/relkb" setup
```

`relkb setup` shows you every change and asks before it makes any. If you answer `y`, it does this:

- Runs the server in the background. It listens on `127.0.0.1` only, and starts again after a crash or a reboot (on macOS, when you log in).
- If you have Claude Code, connects it to the server and adds three items to `~/.claude/CLAUDE.md` that say when to use relkb. relkb does nothing on its own: your agent does the searching and the writing.

Running it again does not add anything twice. It also does not change instructions that an earlier version added; to get the current ones, see [Update](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#update). Setup keeps a list of what it added in `~/.config/relkb-setup.json`. To undo it, run `relkb setup --undo`. That removes only the settings that setup added, and keeps what relkb has stored. The list is deleted once everything is undone.

relkb's messages are in English. For Japanese, follow the [Japanese README](https://github.com/shogo-hs/relkb/blob/main/README.ja.md#始め方), which runs setup with `RELKB_LANG=ja`. relkb then keeps using the language you ran setup with. If you ran setup with version 0.5.9 or earlier and see Japanese messages, run `relkb setup --undo`, then `RELKB_LANG=en relkb setup`. This keeps your claims, but does not translate them.

Now ask your agent to look something up. In a new session, ask about it again.

Already have notes? Tell your agent which ones to move. A guide from the server tells it which parts become claims, and what to cite as their source.

`relkb setup` is for first-time use. To change the port or the data folder, if you have already set relkb up yourself, or to run the server only when you want it, [set it up by hand](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#set-it-up-by-hand). You can also skip the server and MCP: with [`relkb call`](https://github.com/shogo-hs/relkb/blob/main/docs/cli.md), your agent runs the same tools as commands.

## How it works: every write is checked, then stored in a graph

```mermaid
flowchart LR
  A["Agent sessions<br/>(any number)"] -- "MCP or<br/>command line" --> S["relkb<br/>checks every write"]
  S -- "claims and how they connect" --> DB[("graph database")]
  S -- "web pages and notes" --> D[("documents")]
  S -- "text export, committed on every change" --> G[("git history")]
  S -- "fetches pages" --> W["Web"]
```

### Quotes are checked, and old facts are marked

- **relkb reads the source itself.** It fetches the page, keeps the text, and checks the quote against it. If the quote is not on the page, the claim is not stored.
- **Facts expire.** Each fact has the day it was last checked and a recheck interval. After that, search marks it `recheck due` until someone reads the source again.
- **Marks follow every link.** When a claim is replaced or closed, the claims that rest on it are marked `basis closed`, and so are the claims that rest on those.
- **Decisions that need review are in one list.** Ask your agent which decisions rest on something that changed, and relkb gives it [one list](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#see-every-decision-that-needs-review), with the old fact and the current one. Decisions with no linked reason, where relkb cannot tell, are listed separately.
- **"It changed" is not "we were wrong".** A claim that changed keeps the dates it was true. A claim that was wrong from the start is closed as never true.
- **Your decisions stand apart.** A decision that cites no person is marked `not confirmed by a person`.
- **Only you can delete.** For a claim recorded by mistake, an agent can only propose deleting it. You approve that with a passkey.

<details>
<summary>When a quote is missing or a page changes, and other marks</summary>

- A claim whose quote is not on the page is refused with the reason and the fix:

  ```text
  rejected: quote_not_found
  quote_not_found: No single line of the original(s) (doc:d1) contains the quote from https://docs.acme.example/rate-limits (or there is no body). Read the document again with read_doc, then call again with a word-for-word quote from a single line
  ```

- When your agent fetches a page again and it has changed, relkb keeps both versions and says which claims quoted a line that is gone.
- Numbers in a claim that do not appear in the source are marked.
- Everything that rests on an overdue fact is marked too, as `basis recheck due`.

</details>

### All your agents share one memory and one set of rules

- **MCP or the command line.** Every tool works both ways, with the same checks and the same results. [`relkb call`](https://github.com/shogo-hs/relkb/blob/main/docs/cli.md) needs no running server, so it also works in scripts and on a computer where you cannot add MCP servers.
- **One server for all your agents.** Any number of sessions and MCP clients can use it at the same time, including [from your other machines](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#connect-from-other-machines). As soon as one session stores a claim, the others can find it.
- **Short answers first.** Search returns claims of one paragraph. When a claim is not enough, `read_doc` opens the page or note behind it at the quoted line.
- **The server enforces the rules.** A claim with no source, or an inference with no basis, is refused with the reason and the fix. The guides on what to record and how to choose sources also come from the server, as skills over MCP.
- **One entry per thing, whatever it is called.** Each claim is linked to what it is about (Acme API in the example above). That entry has a definition and a list of other names, and a search under any of them finds the claim. relkb refuses a claim worded almost the same as an active one, and shows the agent what is already there.

<details>
<summary>Scopes, using the server and commands together, and updating the guides</summary>

- A claim can have a scope, such as a project name, so that a search can stay within one project.
- When nothing matches, search says so.
- While a server is running, the commands go through it, so you can use both at once.
- Updating relkb also updates the guides for every agent that gets them from the server.

</details>

### You can read all of it, and move it to another machine

- **Nothing is hidden.** `relkb read` prints every active claim as Markdown, and `relkb query` runs Cypher over all of them, closed ones included. relkb also records which client searched for what, what it got back, and what it wrote.
- **Claims are also kept as text.** Whenever a claim changes, relkb exports it as text and commits it to a local git repository. If the database ever breaks, relkb can [rebuild your claims from that text](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#export-and-rebuild).
- **You can take part of it with you.** [Copy the current claims about one topic](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#copy-some-claims-to-another-relkb) to a relkb on another machine, with their sources and documents, or [read yours from claude.ai](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#read-from-claudeai-public-endpoint).

## It can also keep how a task was done, including what failed

The steps that got a task done, and the ones that failed, are rarely written down. relkb can keep them as a procedure for next time.

After a task, your agent loads the log of its Claude Code session into relkb: every command, and whether it worked. From the log, it writes a short procedure with one step per stage, and keeps the steps that failed and why. You decide whether to adopt a new procedure. The next time that task comes up, the agent looks up the adopted one instead of starting from trial and error.

Procedures age like facts. Each one shows when it last worked, and is marked when it is overdue for a check or when a claim it rests on is closed. You can also share a procedure as a file. relkb masks the passwords and keys it recognizes.

## Is it for you?

It fits if you have an AI agent, such as Claude Code, do research or work on long-running projects, and you want answers you can trace. Store what can change and what someone may ask about later: versions, limits, prices, findings, and decisions with their reasons.

It does not fit if you want one of these:

- **A replacement for `CLAUDE.md` or built-in memory.** Keep rules, preferences, and work in progress there. relkb stores only what your agent decides to write, with a source, and a claim is seen only when someone searches for it.
- **A document search engine.** You cannot list or search documents. You open one from a claim that cites it.

## Tools: all of them work over MCP and on the command line

On the command line, call a tool with `relkb call <tool> '<arguments as JSON>'`. The ones used most are `search` to find claims, `remember` to store one, and `fetch_doc` to get a web page.

<details>
<summary>All tools, and the guides that the server hands out</summary>

| | Tool | What it does |
|---|---|---|
| Claims | `search` | Find claims. Call it before researching. With a date, list everything saved since then, with counts by topic |
| | `remember` | Store a claim, or replace an old one |
| | `recheck` | Confirm a claim with a fresh quote |
| | `retire` | Close a claim that has no replacement |
| | `history` | Show one claim's sources, bases, and past versions, or all claims about one thing |
| | `propose_disposal` | Propose deleting claims that were recorded by mistake |
| Documents | `fetch_doc` | Fetch a web page and keep its text |
| | `write_doc` / `read_doc` / `edit_doc` | Write, read, and edit notes |
| Procedures | `ingest_run` / `read_ops` | Load a finished session's log, and read it |
| | `write_procedure` / `decide_procedure` / `share_procedure` | Draft, adopt, and share a procedure |

The guides that the server hands out are four skills: [writing-claims](https://github.com/shogo-hs/relkb/blob/main/src/relkb/adapters/inbound/skills/en/writing-claims/SKILL.md), [keeping-documents](https://github.com/shogo-hs/relkb/blob/main/src/relkb/adapters/inbound/skills/en/keeping-documents/SKILL.md), [migrating-documents](https://github.com/shogo-hs/relkb/blob/main/src/relkb/adapters/inbound/skills/en/migrating-documents/SKILL.md), and [recording-operations](https://github.com/shogo-hs/relkb/blob/main/src/relkb/adapters/inbound/skills/en/recording-operations/SKILL.md).

</details>

## Your data is one folder

- It is `~/.local/share/relkb` (change it with `RELKB_HOME`). To back it up, close the apps that use relkb, stop the server, and copy the folder ([how](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#back-up)). Delete the folder to remove everything.
- relkb sends no telemetry. It never calls a language model, so it needs no API key. Search matches words. To also match different wording, you can add an [embedding model](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#use-embeddings-optional). The server goes online only to fetch a page your agent asked for, and to download that model.
- The token in that folder is what lets a client connect. Do not commit it.
- Messages are in English. For Japanese, set `RELKB_LANG=ja` for the server and in your shell (`relkb setup` remembers the language, so you do not need this after it). Your agent may write claims in the language of the messages, and relkb does not translate them afterwards.

To uninstall, run `relkb setup --undo`, then `uv tool uninstall relkb`. If you set relkb up by hand, [remove those settings too](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md#uninstall).

## Status: before 1.0, and the storage format can still change

relkb is maintained by one person, who uses it every day. The storage format can change between minor versions, and the [changelog](https://github.com/shogo-hs/relkb/blob/main/CHANGELOG.md) says so when it does. Storage uses [relate](https://relatedb.ai), an embedded graph database, pinned to one version.

## Learn more

- [docs/connect.md](https://github.com/shogo-hs/relkb/blob/main/docs/connect.md): settings to paste for Claude Code, Codex, Cursor, VS Code, and Claude Desktop
- [docs/operations.md](https://github.com/shogo-hs/relkb/blob/main/docs/operations.md): run it as a service, connect from other machines, approve deletions, read your data, fix problems
- [docs/cli.md](https://github.com/shogo-hs/relkb/blob/main/docs/cli.md): use it from the command line
- [docs/adr/](https://github.com/shogo-hs/relkb/blob/main/docs/adr/README.md): design decisions and their reasons (in Japanese)
- [CONTRIBUTING.md](https://github.com/shogo-hs/relkb/blob/main/CONTRIBUTING.md) and [SECURITY.md](https://github.com/shogo-hs/relkb/blob/main/SECURITY.md)

## License

[MIT](https://github.com/shogo-hs/relkb/blob/main/LICENSE)

<!-- mcp-name: io.github.shogo-hs/relkb -->
