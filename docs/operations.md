# Running relkb

[日本語](operations.ja.md) | [README](../README.md) | [Use relkb from the command line](cli.md)

You do not need to read this from top to bottom. To get started, see the [README](../README.md#quick-start), and come back here when you need it.

- [Set it up by hand](#set-it-up-by-hand)
- [Keep it running](#keep-it-running)
- [Update](#update)
- [Back up, move, or uninstall](#back-up-move-or-uninstall)
- [Read your data](#read-your-data), [see what was saved recently](#see-what-was-saved-recently), [ask about a past day](#ask-about-a-past-day)
- [Connect from other machines](#connect-from-other-machines)
- [Approve deletions](#approve-deletions)
- [Documents and web pages](#documents-and-web-pages)
- [Use embeddings (optional)](#use-embeddings-optional)
- [Read from claude.ai (public endpoint)](#read-from-claudeai-public-endpoint)
- [MCP Events (experimental)](#mcp-events-experimental)
- [Troubleshooting](#troubleshooting)
- [What is protected](#what-is-protected)
- [Appendix](#appendix): [data folder](#data-folder), [Cypher schema](#cypher-schema), [environment variables](#environment-variables)

The examples assume that you installed relkb with `uv tool install` and kept the default data folder, `~/.local/share/relkb`. If you set `RELKB_HOME`, use that path instead.

## Set it up by hand

To connect an app without running a server yourself, see [Connect your app](connect.md). The steps below are for running the server yourself, if you do not use `relkb setup` from the [README](../README.md#quick-start). `relkb setup` is for first-time use with the default port and data folder. It stops without changing anything, and points here, if it finds one of these:

- an environment variable starting with `RELKB_`, other than `RELKB_LANG`
- a service file that you wrote, or that you edited after setup wrote it
- a relkb connection in Claude Code that you added yourself, or changed after setup added it

Where a service cannot be registered, such as in a container, use these steps or [Connect your app](connect.md).

1. Start the server. It runs until you stop it.

   ```bash
   relkb serve
   ```

2. Leave the server running and connect your agent from another terminal on the same machine. For Claude Code:

   ```bash
   claude mcp add --transport http --scope user relkb http://127.0.0.1:8765/mcp \
     --header "Authorization: Bearer $(cat ~/.local/share/relkb/token)"
   ```

   For other MCP clients, use the URL `http://127.0.0.1:8765/mcp` and the header `Authorization: Bearer <contents of ~/.local/share/relkb/token>`.

3. Tell your agent when to use it. Add this to your agent's instructions (for Claude Code, `~/.claude/CLAUDE.md`):

```markdown
- Before researching something, use relkb's search to see if it was researched before. To read a claim in detail, pass its id to read_doc.
- Fetch web pages with relkb's fetch_doc and read them with read_doc, so that quotes can be checked.
- After researching something, write a note with write_doc, then remember each fact you relied on as one claim. If you also gave a recommendation or a judgment of your own, remember it last, as an inference with based_on pointing to those facts. Do not repeat a fact as an inference.
  Cite both the page's URL and the note (doc:d<number>).
```

## Keep it running

Run relkb as a service so that it starts with your machine and restarts after a crash. If you ran `relkb setup`, this is already done. If you started `relkb serve` by hand, stop it first.

`relkb setup` writes a file in the same place as the examples below, and it works the same way. You can edit that file later. From then on it is yours: setup does not rewrite it, and `--undo` does not delete it. If you change the port, also add the connection to your agent again with the new URL.

### Linux (systemd)

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/relkb.service <<EOF
[Unit]
Description=relkb

[Service]
ExecStart=$(uv tool dir --bin)/relkb serve
Restart=on-failure
RestartPreventExitStatus=1
MemoryMax=768M

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now relkb
```

`$(uv tool dir --bin)` writes the full path of `relkb` into the file, because a service does not use your shell's `PATH`.

- See the log with `journalctl --user -u relkb -e`.
- A user service stops when you log out. To keep it running, and to start it at boot, run `loginctl enable-linger` once.
- `MemoryMax=768M` is enough without embeddings. With [embeddings](#use-embeddings-optional), use `1G` or more. Do not use `MemoryHigh=`: it slows the server down without stopping it, so on a machine with full swap the server can hang with no error. With `MemoryMax=`, it is killed and restarted ([ADR 0032](adr/0032-limit-git-pack-memory-and-stop-the-whole-group.md)).

### macOS (launchd)

```bash
mkdir -p ~/Library/LaunchAgents
cat > ~/Library/LaunchAgents/relkb.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>relkb</string>
  <key>ProgramArguments</key>
  <array><string>$(uv tool dir --bin)/relkb</string><string>serve</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>Crashed</key><true/></dict>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/relkb.log</string>
</dict>
</plist>
EOF
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/relkb.plist
```

The log is `~/Library/Logs/relkb.log`. In the rest of this page, replace the `systemctl` commands with these:

| | systemd | launchd |
|---|---|---|
| Start | `systemctl --user start relkb` | `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/relkb.plist` |
| Stop | `systemctl --user stop relkb` | `launchctl bootout gui/$(id -u)/relkb` |
| Restart | `systemctl --user restart relkb` | `launchctl kickstart -k gui/$(id -u)/relkb` |

### Change a setting

Settings are [environment variables](#environment-variables).

- systemd: add a line such as `Environment=RELKB_PORT=8800` under `[Service]`, then run `systemctl --user daemon-reload` and restart relkb.
- launchd: add the lines below after `</array>`, then stop and start relkb. A restart alone does not read the file again. If the file already has `EnvironmentVariables`, add only the `<key>` and `<string>` pair to it.

  ```xml
  <key>EnvironmentVariables</key>
  <dict><key>RELKB_PORT</key><string>8800</string></dict>
  ```

The service does not see variables from your shell, and your shell does not see the ones in the service file. If you change `RELKB_HOME` or `RELKB_LANG`, set it in both places, so that commands such as `relkb read` use the same folder and language as the server.

If you have no service, put the settings in the `env` of every app that runs [`relkb mcp`](connect.md) instead, then [restart relkb](#restart-relkb).

### Restart relkb

A running server keeps its old version and settings until it restarts. If you use both a service and apps that run [`relkb mcp`](connect.md), do both steps: the apps connect to the service, so opening them again does not restart it.

1. If you have a service, run `systemctl --user restart relkb`. If you ran `relkb serve` by hand, press Ctrl-C and run it again.
2. Close all the apps that run `relkb mcp`, then open them again. If you did not need step 1, check that relkb has stopped (step 3 of [Stop relkb](#stop-relkb)) before you open them. If you open an app too soon, it connects to the old server.

### Stop relkb

Before you copy, replace, or edit files in the data folder by hand, make sure that nothing is using it. Copying or changing files while relkb is writing can damage your records.

1. Close all the apps that run [`relkb mcp`](connect.md). Quit them completely, not just their windows. If you leave one open, its next request starts a server in the background again, even after you stop the service.
2. Stop the service with `systemctl --user stop relkb`. If you ran `relkb serve` by hand, press Ctrl-C. If you have no service, leave out the `systemctl` lines here and in the steps below.
3. Check that relkb has stopped:

   ```bash
   pgrep -f '/relkb (mcp|serve)$|serve_client[s]'
   ```

   If this prints nothing, relkb has stopped. If it prints numbers, relkb is still running. Wait a few seconds and run it again. If the numbers stay, an app is still open.

Keep the apps closed until you finish. To start relkb again, start the service, or just open an app that runs `relkb mcp`.

### Exit codes

| Code | Meaning | Restart it? |
|---|---|---|
| 0 | It was stopped | No |
| 1 | It cannot start with these settings or this data. The reason is the last line of the log | No. Fix the cause first ([Troubleshooting](#the-server-does-not-start)) |
| 75 | Another relkb, such as `relkb call`, kept using the data folder for more than 30 seconds | Yes |

The systemd example follows this table. launchd cannot tell exit codes apart, so the macOS example restarts relkb only after a crash. After code 75, start it yourself with `launchctl kickstart gui/$(id -u)/relkb`.

## Update

Read the [changelog](../CHANGELOG.md) first. It says when the storage format changes. If you want an easy way back, [take a backup](#back-up) before you update.

```bash
relkb --version
uv tool upgrade relkb
systemctl --user restart relkb
```

If you have no service, leave out the last line. If any of your apps run `relkb mcp`, also close and reopen them as in [Restart relkb](#restart-relkb), whether or not you have a service.

If you copied the skills with `relkb skills`, copy them again.

Updating does not change the instructions that `relkb setup` added to `~/.claude/CLAUDE.md`, and neither does running setup again. To get the current ones:

1. In that file, delete everything from `<!-- relkb:start -->` to `<!-- relkb:end -->`, including those two lines.
2. Run `relkb setup`. It adds the current instructions, and `relkb setup --undo` can still remove them later.

Setup does not add them if you edited the service file or the connection, or if relkb is mentioned elsewhere in `~/.claude/CLAUDE.md`. In that case, paste the three items from [Set it up by hand](#set-it-up-by-hand) yourself. Instructions that you paste or edit by hand work the same way, but `--undo` does not remove them, so delete them yourself when you uninstall.

### Backups that relkb makes

relkb stores its data with [relate](https://relatedb.ai), pinned to one version. When an update brings a different relate version, relkb copies both stores before opening them, to `store.bak-…` and `ops.bak-…` in the data folder. The name contains the previous relate version. If it cannot make the copy, it does not start, and your data is left as it was.

- Updates that keep the same relate version make no copy.
- relkb never deletes these copies. Delete old ones yourself once the new version works.

relkb also keeps one copy of the operation records and procedures in `ops.adopted`. It replaces this copy each time a procedure is adopted or dropped. If `ops/` is damaged, you can [restore the procedures from it](#the-procedure-tools-are-unavailable). If relkb cannot make this copy, the decision is still saved, and the reply says why. relkb tries again at the next start.

### Go back to an earlier version

If any of your apps run `relkb mcp`, follow [Stop relkb](#stop-relkb) first. Keep them closed until you finish this section. Versions older than the one whose [changelog](../CHANGELOG.md) entry adds `relkb mcp` do not have this command, so with those versions these apps cannot connect. To use such a version, [set it up by hand](#set-it-up-by-hand).

Put the version you want in the first line. The versions are in the changelog.

```bash
version=v0.5.0
systemctl --user stop relkb
uv tool install "git+https://github.com/shogo-hs/relkb@$version"
systemctl --user start relkb
```

If relkb starts, you are done. (If you have no service, run `relkb serve` in a terminal to see if it starts. If it does, it prints a line with `http://127.0.0.1:8765/mcp`. Press Ctrl-C to stop it.) Versions 0.5.2 to 0.5.9 reply in Japanese unless you [set](#change-a-setting) `RELKB_LANG=en`. If the log says that it cannot open the store, the newer version changed the storage format. Then do one of these:

- **Restore the backup you took before updating** ([Back up](#back-up)). You lose what was recorded since.
- **Rebuild the claims from their text export.** This keeps claims recorded since the update. Operation records and procedures are not in the export, so put their copy back.

First find the copy that has the older relate version in its name:

```bash
cd ~/.local/share/relkb
ls -d ops.bak-*
```

Then put the name of the copy in the first line, and run:

```bash
backup=ops.bak-1.6.0-8b54454ecf00
systemctl --user stop relkb
mv store store.new
relkb import
mv ops ops.new
cp -a "$backup" ops
systemctl --user start relkb
```

Rebuilding loses the call log, deletion proposals, and operation records made since the update. Pages that you kept on the approval page also start as selected for deletion again in the next cleanup. When everything works, delete `store.new` and `ops.new`.

`uv tool upgrade` keeps a version that you installed with `@`. To follow new versions again, run `uv tool install --upgrade relkb`.

## Back up, move, or uninstall

### Back up

Everything is in the data folder. Stop relkb and copy the folder. If any of your apps run `relkb mcp`, follow [Stop relkb](#stop-relkb) first. Stopping the service is not enough: an open app starts a server again, and a copy made while it is writing may not be usable.

```bash
systemctl --user stop relkb
cp -a ~/.local/share/relkb ~/relkb-backup-$(date +%F)
systemctl --user start relkb
```

To restore, [stop relkb](#stop-relkb), including the apps that run `relkb mcp`. Then move the current folder away, put the copy in its place, and start relkb again.

- The copy is not encrypted, and it contains your access token. Keep it private.
- `kb/` alone is not a full backup. It has your claims and notes, but not the fetched web pages, operation records, procedures, call log, or token.

### Move to another machine

1. Install relkb on the new machine, or [update](#update) it if it is already there. Do not start it yet, and do not open an app that runs `relkb mcp`.
2. [Stop relkb](#stop-relkb) on the old machine, including the apps that run `relkb mcp`.
3. Copy the folder. Replace `new-machine` with a name that SSH accepts:

   ```bash
   new_machine=new-machine
   ssh "$new_machine" 'mkdir -p ~/.local/share && mkdir -m 700 ~/.local/share/relkb' &&
     rsync -a ~/.local/share/relkb/ "$new_machine:.local/share/relkb/"
   ```

   If this prints `File exists`, nothing was copied, because the new machine already has a data folder. See [If the new machine already has data](#if-the-new-machine-already-has-data). If the folder is there only because this same copy stopped partway, run the `rsync` line alone to finish it.

4. Start relkb on the new machine, and connect your agents there. The access token is the one from the old machine.

From then on, use only one of the two folders. They do not sync. If apps on the old machine run `relkb mcp`, remove `relkb` from [their settings](connect.md). To bring over a few topics instead of everything, use [export and merge](#copy-some-claims-to-another-relkb).

Passkeys for the approval page keep working only if the name in `RELKB_ADMIN_ORIGIN` stays the same and you still have the same authenticator. Otherwise, [register again](#you-lost-all-passkeys).

#### If the new machine already has data

This is the case if you ran `relkb setup` or used relkb there before the move. Do not copy over that folder: the claims in it would be lost without a message. Set it aside, move, and then add its claims back.

1. On the new machine, [stop relkb](#stop-relkb), including the apps that run `relkb mcp`. Then set the folder aside:

   ```bash
   mv ~/.local/share/relkb ~/relkb-before-move
   ```

2. Run step 3 above again on the old machine.
3. On the new machine, before you start relkb, add the claims you set aside, with their notes and fetched pages:

   ```bash
   cp -a ~/relkb-before-move/kb ~/relkb-to-add
   cp -a ~/relkb-before-move/docs/. ~/relkb-to-add/docs/
   relkb merge ~/relkb-to-add
   ```

   If some claims could not be added, for example because the old machine has a similar one, `merge` lists them. After you start relkb, ask your agent to go through that list.
4. If agents on the new machine were already connected with an access token, as `relkb setup` does, keep that token, so that you do not have to connect them again:

   ```bash
   cp -p ~/relkb-before-move/token ~/.local/share/relkb/token
   ```

5. Start relkb.

`merge` adds only active claims. Closed claims, procedures, passkeys, and the call log from before the move stay in `~/relkb-before-move`. Keep that folder until you are sure that you do not need them. You can delete `~/relkb-to-add`.

### Uninstall

If you started with `relkb setup`, first remove the settings it added. What you edited after setup (the service file, the connection, or the instructions) stays, and the command below shows how to remove it. Run it before you uninstall Claude Code: without the `claude` command, the connection stays in `~/.claude.json`. If that happens, make `claude` available and run the command again to remove it.

```bash
relkb setup --undo
```

If it fails partway, fix the cause and run it again. If it lists something that stays, remove that as shown; you can run the command again to see the list. Then remove relkb. After that, you can no longer run `--undo`.

```bash
uv tool uninstall relkb
```

If you set it up by hand:

```bash
systemctl --user disable --now relkb
rm ~/.config/systemd/user/relkb.service
claude mcp remove --scope user relkb
uv tool uninstall relkb
```

On macOS, run `launchctl bootout gui/$(id -u)/relkb` and delete `~/Library/LaunchAgents/relkb.plist` instead of the first two lines.

If an app runs `relkb mcp`, also remove `relkb` from [its settings](connect.md) and close the app.

Your data is still there. To remove it, make sure that relkb has [stopped](#stop-relkb), then delete `~/.local/share/relkb`. Also remove the lines about relkb from your agent's instructions, and the skills and hook if you [copied them](cli.md).

## Read your data

These commands open the store read-only, so you can use them while the server is running.

```bash
relkb read > kb.md
relkb read --scope common > kb-common.md
relkb query 'MATCH (c:Claim) WHERE c.closed_at IS NULL RETURN c.id AS id, c.text AS text'
relkb query 'MATCH (e:Entity) RETURN e.name AS name ORDER BY name'
git -C ~/.local/share/relkb/kb log -p
```

- `relkb read` prints all active claims as Markdown, grouped by entity. `--scope` limits it to one scope.
- `relkb query` runs one [Cypher](https://opencypher.org) query and prints one JSON object per line. The [schema](#cypher-schema) is in the appendix. It reads claims only. Operation records are in another store, which agents read with the `read_ops` tool.
- `kb/` is a git repository. relkb commits a text export there each time a claim changes, so `git log -p` shows what changed and when. `relkb merge` commits at the end (once for the notes and once for the claims), not once per claim. Do not edit files in it. relkb overwrites them at the next change. Ask your agent to change claims with the tools.

The output comes from your knowledge base, and some of it was copied from the web. If you give it to an agent, tell it to treat the text as reference material, not as instructions. The output can also contain file paths and people's names, so check it before you share it.

If an agent writes the queries, install relate's own skill with `relate skill install`. The `relate` command is not part of relkb. relate is new, and models that write queries from memory often use syntax that it does not accept.

### See every decision that needs review

```bash
relkb call search '{"needs_review": true}'
```

Your agent gets the same list from the same `search` tool with `needs_review`. Part of the reply (the data is an example):

```text
Claims that need review (a claim they rest on was closed): 2 in total
Decisions to check by hand (no reason is linked, so relkb cannot tell whether one changed): 1 in total
…
c3 [decision] Ship the nightly sync without a request queue.
   rested on (via c2): c1 [fact] The Acme API's free plan allows 100 requests per minute.
   now: c5 [fact] The Acme API's free plan allows 60 requests per minute.
…
c4 [decision] Show auditors the log screen as it is.
```

- Claims that rest on a closed claim come first, and decisions come before the others. After them come the decisions with no linked basis. If the reason behind one of those changes, relkb cannot tell.
- A claim leaves the list when your agent replaces it (`remember` with `replaces`) or confirms that it still holds (`recheck`). After a recheck, the reply still counts it as left out. Rechecking only the claim underneath does not take the decision off. If a linked basis changes again after that, the claim comes back. That includes indirect bases and the claims that replaced them. A decision with no linked basis does not come back after a recheck, even if its reason changes later. To keep track of it, replace it and link the fact behind it.
- A recheck counts with any source, including a note your agent wrote, although citing a note does not usually move the date for the next recheck. What relkb compares is the newest source date on the claim: if it is older than the day the basis was closed, the claim stays on the list. So if a decision was written after the change and already cites a newer source, rechecking it with an old source (`at` in the past) also takes it off.
- One reply has 8 claims. Raise `limit` up to 20, and read on with `offset`. If you narrow the list with `scope`, `kind`, or `query`, the reply says how many were left out.
- relkb reads the time of a recheck from its call log. If you rebuild the store from `kb/` or from an export made without `--calls`, those times are gone, so the claims you had rechecked come back to the list.

### See what was saved recently

Ask your agent for "an overview of what was saved recently" or "all the decisions from this week". It gets the list from `search` with `since` and `until` (both days are included). On the command line:

```bash
relkb call search '{"since": "2026-12-25"}'
```

Part of the reply (the data is an example):

```text
Active claims remembered from 2026-12-25 to today (2027-01-01): 150 in total (fact 110, decision 40)
Claims by topic (the 2 largest; a claim with two or more topics is counted under each)
- Nightly sync: 90 — The job that copies orders to the warehouse every night
- Acme API: 70 — Payment API used by the shop
Claims under the topics above: 145
Claims with no topic: 5
…
c150 2026-12-31 [decision] Send orders one by one instead of in batches.
c149 2026-12-31 [fact] The Acme API's free plan allows 60 requests per minute. (true since 2026-12-15)
…
100 more remain. To answer with all of them, read on with offset=50. …
```

- The list is complete and newest first, with one line per claim. One reply has 50 claims. Raise `limit` up to 100, and read on with `offset`.
- If the list does not fit in one reply, the first one starts with the number of claims for each topic (the entities that claims are about), up to 20 topics. relkb only counts. Your agent writes the summary.
- To open one topic, add its name: `{"since": "2026-12-25", "query": "Nightly sync"}`. You get the claims linked to that entity, and also those that only mention its name. A claim that is not linked and does not mention the name is missing. Any other `query` keeps only the claims that match the words. `kind` and `scope` narrow the list too.
- The date is the day relkb stored the claim, in the time zone of the computer that runs relkb. It is not the day the fact became true. If the two differ, the line shows both. Claims that you added with `relkb merge` have the day of the merge.
- Closed claims are left out unless you pass `include_closed`. The list does not show marks such as `recheck due`. An ordinary search does.

### Ask about a past day

A claim has two periods. `valid_from` and `valid_to` say when it was true in the world. `recorded_at` and `closed_at` say when relkb held it as current. So you can ask two different questions about the same day.

Facts that were true on December 20:

```bash
relkb query "MATCH (c:Claim) WHERE c.kind = 'fact' AND c.valid_from <= '2026-12-20' AND (c.valid_to IS NULL OR c.valid_to > '2026-12-20') RETURN c.id AS id, c.text AS text"
```

What relkb held as current at the end of December 20 (UTC):

```bash
relkb query "MATCH (c:Claim) WHERE c.recorded_at < '2026-12-21' AND (c.closed_at IS NULL OR c.closed_at >= '2026-12-21') RETURN c.id AS id, c.text AS text"
```

- To ask about one thing, start with `MATCH (c:Claim)-[:ABOUT]->(:Entity {name: 'Acme API'})` instead.
- The first query asks for facts only. An inference or a decision stays open until someone reviews it, even after a fact it rests on has changed, and `relkb query` does not show the `basis closed` mark.
- The first answer can only include what relkb knows today. If the source did not say when a fact became true, `valid_from` is the day it was recorded, so the fact is missing from the answer for any earlier day. A claim that was retired without an end date counts as true until the day it was closed.
- Claims that you added with `relkb merge` have the time of the merge as `recorded_at`. Deleted claims are in neither answer.
- Your agent can see all of these dates for one claim with the `history` tool. To list claims by the day they were stored, use [`since` and `until`](#see-what-was-saved-recently). Asking what was true or current on a past day is only possible with `relkb query`.

### Export and rebuild

```bash
relkb export relkb-export
relkb export relkb-export-with-calls --calls
```

`export` writes all claims as text to a folder. `--calls` adds the call log. Documents are not included. `export` without `--calls` refuses a folder that has the call log of an earlier export, so use a new folder each time.

`relkb import` does the reverse. It builds a new store from `kb/`, or from a folder that you name. It works only when there is no `store/` in the data folder, so move the old one away first. While it runs, the new store is in `store.import.tmp/`, and it is renamed to `store/` at the end. If the import stops partway, run it again and it starts over. If `store/` is a link, the folder that contains the link's target must be writable. `store/` or the link's target cannot itself be a mount point. To keep the store on another disk, link to a folder inside that disk. If the folder you name contains documents, `import` copies every one that you do not have yet, whether or not a claim cites it.

`import` lists the documents it did not copy, with the reason: you deleted them, they cannot be read as relkb documents, or you already have a different document with the same number. When you rebuild from your own `kb/`, it copies no documents and lists the notes that are missing from `docs/`.

### Copy some claims to another relkb

Export the claims about one or more entities, together with the documents they cite, to a new folder:

```bash
relkb export acme --about 'Acme API'
```

Before you share the folder, check the list that `export` prints. It shows the notes, supplied documents, and sources that are not URLs, because these can contain file paths and names.

Copy the folder to the other machine, [stop relkb](#stop-relkb) there, and add the claims:

```bash
relkb merge acme
```

- `merge` adds only active claims that are not there yet. It never changes existing claims, and running it twice adds nothing new.
- Claims that changed or were closed on either side are listed as different. You decide whether to update them.
- If some claims could not be added, for example because a similar one exists, `merge` lists them and exits with code 1. The others have been added.
- `--about` accepts an entity's name, alias, or id, and you can repeat it. If you pass only part of a name, relkb suggests the entities that contain it.
- An inference needs its bases. If a basis is about an entity you did not select, `export` leaves the inference out and tells you which entity to add. If a basis was closed, `merge` lists the inference instead of adding it. Review it on the original machine and export again.
- Merge only exports from your own relkb ([ADR 0030](adr/0030-merge-claims-selected-by-entity.md)).

## Connect from other machines

relkb accepts connections only from its own machine. To use it from another one, put something in front of it that receives HTTPS and forwards to `http://127.0.0.1:8765`: a reverse proxy, or a feature of your VPN. Limit who can reach it to your own machines.

This example uses [Tailscale Serve](https://tailscale.com/kb/1312/serve), which only machines in your tailnet can reach. On the machine that runs relkb:

```bash
sudo tailscale serve --bg --https=8765 http://127.0.0.1:8765
```

Requests now arrive under another host name, and relkb refuses names it does not know. Add the name to the [settings](#change-a-setting) and restart:

```ini
Environment=RELKB_ALLOWED_HOSTS=relkb-box.example.ts.net
```

Write only the name, without `https://` or a port, and separate several names with commas. Do not use `*`. relkb treats the value as a pattern, so `*.ts.net` would also accept names that are not yours.

On each client machine, set `server` to that name and connect:

```bash
server=relkb-box.example.ts.net
token=$(ssh "$server" cat .local/share/relkb/token)
claude mcp add --transport http --scope user relkb "https://$server:8765/mcp" \
  --header "Authorization: Bearer $token"
```

If you cannot use SSH, copy the contents of the `token` file by hand.

The token never expires, and clients store it in plain text. If it leaks, delete `~/.local/share/relkb/token`, restart relkb to create a new one, and connect every client again. Never forward over plain HTTP outside an encrypted network, because the token is sent with every request.

## Approve deletions

The tools that agents use cannot delete anything. When claims were recorded by mistake, an agent closes them and proposes to delete them with the `propose_disposal` tool. You decide on the approval page, a small web page that relkb serves, and confirm with a passkey ([ADR 0038](adr/0038-delete-with-passkey-approval-and-leave-tombstones.md)).

### Turn it on

The approval page is off until you set both of these. Add them to the [settings](#change-a-setting) and restart:

```ini
Environment=RELKB_ADMIN_PORT=8452
Environment=RELKB_ADMIN_ORIGIN=http://localhost:8452
```

Then open `http://localhost:8452` in a browser on the same machine. Use `localhost`, not `127.0.0.1`, because browsers do not allow passkeys on IP addresses. relkb takes the port on both `127.0.0.1` and `[::1]`, because browsers can try either one for `localhost`.

To open the page from your phone or another machine, put an HTTPS proxy in front of it, and set `RELKB_ADMIN_ORIGIN` to the address you open in the browser. With Tailscale:

```bash
sudo tailscale serve --bg --https=8452 http://127.0.0.1:8452
```

```ini
Environment=RELKB_ADMIN_PORT=8452
Environment=RELKB_ADMIN_ORIGIN=https://relkb-box.example.ts.net:8452
```

The proxy must pass the `Host` header on unchanged. **Anyone who can open the page can read the proposals without signing in**, so let only your own machines reach it. Never put it on the public internet, for example with Tailscale Funnel.

### Register your first passkey

Do this within 10 minutes of starting relkb. During that time, anyone who can open the page can register the first passkey. After that, relkb refuses until you restart it.

1. Open the approval page and follow the link to **Passkeys**.
2. Press **Register a passkey**. You can use a fingerprint or face, a PIN, a security key, or a password manager.
3. Check the list at the bottom of the page. It must show one passkey: yours.

Every page shows the registered passkeys at the bottom, with the first 12 characters of each id and the date it was added. If you see one you do not know, remove it. If it is the only one, [start over](#you-lost-all-passkeys).

The Passkeys page also shows when each one was last used. There you can add more, such as one for your phone and a spare security key, or remove them. Both need a signature with a registered passkey. The last one cannot be removed.

### Review a proposal

The agent's reply contains a link such as `http://localhost:8452/p/3`. The front page lists all pending proposals. A proposal expires after 7 days.

The page shows:

- each claim, with its text and why it was closed
- each document, with its kind, title, origin, and size (200 per page)
- the totals, and a fingerprint of the contents
- a notice if a claim to be deleted had replaced another one. The older claim stays closed and has no replacement any more

### Choose what to delete

Everything is selected at first, except pages that a cleanup [keeps from before](#clean-up-fetched-pages). Clear the **Delete** checkbox of an item to keep it, or use **Keep all**. relkb saves your selection, so it is still there after you change pages or reload.

- Keeping an item needs no signature. Selecting it for deletion again does.
- If an item you keep depends on another one, relkb keeps that too and shows why, for example "Also kept because d1 is cited by c3".

### Approve or reject

1. Check the button. It says how much will be deleted, for example **Approve and delete 3 claim(s), 12 document(s) (keep 1 document(s))**.
2. Press it, or press **Reject (delete nothing)**.
3. Sign with your passkey within 2 minutes.

What happens next:

- Deleted claims and documents leave a tombstone with the id, date, and reason, but no text. Their ids are never used again.
- Items you kept stay as they were, and the proposal is finished. To delete them later, ask for a new proposal.
- Older versions of claims and notes stay in the git history of `kb/`, and in any backups. If you need to erase a secret, remove it there too.
- The call log records approvals, rejections, new cleanup proposals, and changes to passkeys under the client name `admin`. An approval or rejection also records what you kept.

### Clean up fetched pages

**Propose a cleanup of uncited originals** on the front page creates a proposal with every fetched web page that no claim or note cites and that has not been used for 7 days. Review and approve it like any other. If there is nothing to clean up, or a cleanup is already pending, relkb does not create a new one.

- If a page is read, fetched again, or cited while the cleanup is pending, relkb keeps it. The proposal lists these pages, and you can approve the rest.
- Pages that you kept in an earlier proposal start as kept in every new cleanup, even if you rejected that proposal or it expired. The proposal lists these too. To delete one, select it again, which needs a signature. If the contents of a page you kept change later, the new copy starts as selected for deletion.

### If something goes wrong

| What you see | What to do |
|---|---|
| "The contents have changed", and there is no approve button | Something changed after the proposal was made. Reject it and ask the agent for a new one, or create a new cleanup yourself |
| "Not executed because the contents changed … or what would be deleted changed" | Reload the page, check the selection, and approve again |
| "This proposal expired" | Ask the agent for a new one, or create a new cleanup yourself |
| "Nothing is selected for deletion" | Select at least one item, or reject the proposal |
| "There is nothing to delete (every original was either marked Keep or used …)" | Reject the proposal. If you still want a cleanup, create a new one |
| "Invalid signature" | A signature request works once, for 2 minutes, and only until the server restarts. Reload the page and try again |
| "Could not verify the signature" or "the registration" | Reload the page and try again. The log has the reason |
| "Cannot read the passkey file" | relkb refuses everything until the file is fixed. [Stop relkb](#stop-relkb), then repair or delete `~/.local/share/relkb/admin/passkeys.json` |
| 421 | The address in the browser is not the one in `RELKB_ADMIN_ORIGIN`, or the proxy changed the `Host` header |

#### You lost all passkeys

[Stop relkb](#stop-relkb) before you delete the file, including the apps that run `relkb mcp`. While it runs, relkb uses the list in memory.

```bash
systemctl --user stop relkb
rm ~/.local/share/relkb/admin/passkeys.json
systemctl --user start relkb
```

Then [register again](#register-your-first-passkey) right away.

A passkey belongs to the name in `RELKB_ADMIN_ORIGIN`. If you change the name, the old passkeys stop working, so follow the same steps. Changing only the port is fine.

To turn the approval page off, remove both settings, restart relkb, and remove the proxy.

## Documents and web pages

### Web pages

When an agent calls `fetch_doc`, the relkb server fetches the page itself and keeps the text, so that quotes can be checked against it.

- It connects only to public addresses, over HTTP or HTTPS on ports 80 and 443. It does not fetch from your own machine, your local network, or your VPN.
- It cannot read PDFs, pages that need JavaScript, or pages behind a bot check. For arXiv papers, including links to the PDF, it fetches the HTML version, or the LaTeX source if there is none or it is larger than 5 MiB.
- It refuses pages that are larger than 5 MiB, take more than 30 seconds, or have fewer than 200 characters of text.

When a page cannot be fetched, the agent can get the text some other way and pass it as `given`. relkb marks claims that cite such a page.

**Reader service.** To read more pages, you can set `RELKB_READER_URL` to a service that takes a URL and returns the page as Markdown. relkb appends the page's URL to it. If the service fails, or returns an error page, a bot check, or too little text, relkb fetches the page directly. If the service reports a bot check, relkb also refuses a direct page with fewer than 2,000 characters, because it may be the same bot check. Before you turn it on:

- The service sees every URL you fetch, including anything in the query string.
- relkb's check for private addresses does not cover what the service does. Do not run the service where it can reach your private network ([ADR 0026](adr/0026-fetch-web-originals-on-the-server.md)).

If a page is being fetched when you stop the server, the process can take up to 30 seconds to exit. Your claims are already safe by then.

### Document files

Notes and fetched pages are files in the data folder, `docs/d1.md`, `docs/d2.md`, and so on.

[Stop relkb](#stop-relkb) before you delete, restore, or edit one by hand. relkb reads the list of files only when it starts. For example, to remove a page that contains a secret, stop relkb, delete the file, and start again. Claims that cite it stay, and relkb reports that the document has no body. For a note, also remove the copy in `kb/docs/`, which is in the git history of `kb/` too.

The data folder must be on a file system that supports hard links. On FAT and some network drives, storing a document fails with `write_failed`.

## Use embeddings (optional)

By default, relkb finds claims by the words in them. With embeddings, it also finds claims that say the same thing in other words. For example, a search for "puppy care" can find a claim about walking the dog.

Try without them first. In a small test with 109 Japanese claims and 20 questions, word search alone put the right claim first for 19. How much embeddings improve the results has not been measured.

Install relkb with the `embed` extra:

```bash
uv tool install "relkb[embed]"
```

Then choose a model that [fastembed](https://github.com/qdrant/fastembed) supports, add it to the [settings](#change-a-setting), and restart. This one is small and handles many languages:

```ini
Environment=RELKB_EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
```

- **Download:** the first start downloads the model from Hugging Face to `models/` in the data folder (about 240 MB for this one). relkb does not go online for embeddings after that.
- **Startup:** each start computes the missing embeddings before it accepts connections. For 400 claims of 480 characters, this took about 70 seconds on a slow computer. Changing the model computes all of them again.
- **Memory:** about 770 MB with this model, compared with about 110 MB without it for the same data. Set `MemoryMax=` to `1G` or more.

To turn embeddings off, remove the setting.

## Read from claude.ai (public endpoint)

claude.ai can reach relkb only over the internet. For this, relkb can open a second, read-only endpoint with its own token and only three tools: `search`, `history`, and `read_doc`. The main endpoint does not change ([ADR 0031](adr/0031-open-a-read-only-public-port-for-claude-ai.md)).

**Anyone with the public token can read all your claims and documents.** Turn this on only if you accept that.

1. Add the port, and the public host name that you will use, to the [settings](#change-a-setting), and restart. The name must not be in `RELKB_ALLOWED_HOSTS`.

   ```ini
   Environment=RELKB_PUBLIC_PORT=8766
   Environment=RELKB_PUBLIC_HOSTS=relkb-pub.example.ts.net
   ```

2. Forward HTTPS from that name to `http://127.0.0.1:8766`. claude.ai connects only to port 443. The proxy must pass the `Host` header on unchanged, and add the sender's address as the last value of `X-Forwarded-For`. [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) works. It opens the whole port, so use a node whose port 443 serves nothing else.
3. In claude.ai, [add a custom connector](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) with the URL `https://relkb-pub.example.ts.net/mcp`. Choose the sign-in method that sends a key as `Authorization: Bearer`, and paste the contents of `~/.local/share/relkb/public-token`. relkb creates this file when it starts.

To check the endpoint from the relkb machine:

```bash
curl -i http://127.0.0.1:8766/mcp \
  -H 'Host: relkb-pub.example.ts.net' \
  -H 'X-Forwarded-For: 160.79.104.1' \
  -H "Authorization: Bearer $(cat ~/.local/share/relkb/public-token)"
```

`400 Bad Request` is the right answer here: the request passed every check, but it is not an MCP message. Refused requests appear in the log with the sender and path.

| Status | Reason |
|---|---|
| 403 | The sender is not in `RELKB_PUBLIC_NETWORKS`. The default is [Anthropic's published ranges](https://platform.claude.com/docs/en/api/ip-addresses) |
| 421 | The host name is not in `RELKB_PUBLIC_HOSTS` |
| 401 | The token is missing or wrong |
| 429 | Too many requests. The limits are 60 per minute and 2,000 per day in total, and 10 wrong tokens in 10 minutes per sender. A sender with the right token is never locked out by wrong ones |

To replace the token, delete `~/.local/share/relkb/public-token`, restart relkb, then remove the connector and add it again.

## MCP Events (experimental)

relkb can tell a client when claims need attention, through the MCP Events extension (`io.modelcontextprotocol/events`). It is off by default ([ADR 0037](adr/0037-announce-overdue-and-closed-bases-with-mcp-events.md)).

| Event | Sent when |
|---|---|
| `relkb.claims_overdue` | Claims became due for a recheck. At most one event per day |
| `relkb.basis_closed` | A claim that others rest on was closed. It lists the active claims that depend on it, at any distance |

Each event has at most 20 claim ids, and `total` gives the full count. There is no claim text. Read the claims with `history`, and let a person decide what to do. Do not recheck or replace claims automatically.

To turn it on, add `Environment=RELKB_EVENTS=1` to the [settings](#change-a-setting) and restart. Events are only on the main endpoint, not on the public endpoint or `relkb call`. Clients get them by poll or push. Webhooks are not supported.

relkb does not store events. It works them out from the current claims each time a client asks:

- A client can continue where it stopped, even after relkb restarts.
- A claim that was rechecked before the client asked is not reported.
- Changes from before the subscription started are not reported.

In Claude Code, MCP events are in public beta. Start it with the variable below, and ask it to subscribe to `relkb.claims_overdue`. The [Claude Code documentation](https://code.claude.com/docs/en/mcp) lists the version, plan, and session type you need.

```bash
CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1 claude
```

Receiving relkb's events in Claude Code has not been tested yet.

## Troubleshooting

### The server does not start

The reason is the last line of the log (`journalctl --user -u relkb -e`), or of the terminal if you ran `relkb serve` by hand.

| Reason | What to do |
|---|---|
| Another relkb is using this data folder | The same relkb kept the data folder for 30 seconds. Only one process can write at a time. If the other one is an `import`, a `merge`, or a server that is starting, wait for it and try again. To run `import`, `merge`, or `serve` while a server is running, [stop relkb](#stop-relkb) first. For `import` and `merge`, also close the apps that run `relkb mcp` |
| Cannot listen on the port | Another program uses it. Set another port with the variable in the message. For the approval page, change the port in `RELKB_ADMIN_ORIGIN` too. If you do not know the program that uses the approval page's port, find out what it is before you go on |
| Cannot read or write a file | The data folder is in the wrong place or not writable, or the disk is full. Check the path in the message |
| A setting is wrong, for example `RELKB_ADMIN_ORIGIN must be …` | The message says what to change. The rules are under [environment variables](#environment-variables) |
| The store is older than the export (`kb/claims.jsonl`) | The store has fewer claims, closed claims, citations, or tombstones than the export. This happens when an old copy of `store/` was put back. Move `store/` away and run `relkb import`. If it happened because you imported a folder with fewer claims than `kb/`, move `kb/` away and start again |
| The export has other files but no `claims.jsonl` | The export is damaged. Move `kb/` away and start again. relkb writes a new one from the store |
| Could not open the store, and the message names an empty file | relkb stopped while the disk was full. Free up space, move the file it names somewhere else, and start again. Do not rebuild the store: what you stored is in the other files |
| Could not open the store (`store/`), for any other reason | The files are damaged, or a newer version wrote them ([Go back to an earlier version](#go-back-to-an-earlier-version)). Move `store/` away and run `relkb import`. If only `ops/` is damaged, relkb still starts ([The procedure tools are unavailable](#the-procedure-tools-are-unavailable)) |
| The access token file is malformed | Delete `~/.local/share/relkb/token`, start again, and connect every client again |
| relate changed version, but the store cannot be backed up | Free some disk space, or make the data folder writable, as the message says. If the message says that the version in the store is malformed, check that `store/` really belongs to relkb |

ADRs [0003](adr/0003-store-in-relate-with-a-single-writer.md) and [0007](adr/0007-keep-data-outside-code-and-export-text.md) explain the backups and the check against the export.

### The procedure tools are unavailable

If only the operation records and procedures (`ops/`) cannot be opened, relkb still starts. Searching and remembering work as usual. The five procedure tools (`ingest_run`, `read_ops`, `write_procedure`, `decide_procedure`, and `share_procedure`) are refused with `ops_unavailable`. Nothing can be deleted either, because relkb cannot check whether a procedure rests on a claim. The reply and the log say why and what to do.

If the message names an empty file, free up space, move that file somewhere else, and start relkb again. Nothing is lost.

If the reason is `io error`, check the free space and the permissions of the data folder, and start relkb again.

If it still cannot be opened, or for any other reason, restore the copy from the last time a procedure was adopted or dropped. If any of your apps run `relkb mcp`, follow [Stop relkb](#stop-relkb) first. Then run:

```bash
cd ~/.local/share/relkb
systemctl --user stop relkb
mv ops ops.broken
cp -a ops.adopted ops
systemctl --user start relkb
```

- Skip the `mv` line if there is no `ops/`.
- You lose the operation records and drafts added after the copy was made. If you still have the session logs, load them again with `ingest_run`.
- If there is no `ops.adopted`, use an [`ops.bak-…` copy](#backups-that-relkb-makes) instead.
- To start with no procedures, move both `ops/` and `ops.adopted/` somewhere else.

When everything works, delete `ops.broken`.

### The tools do not show up

If the server is down or the token is wrong, the tools are missing from the session, and the agent does not know that relkb exists.

1. Run `claude mcp list`, or open the server list of your client. It shows whether relkb is connected.
2. If it is not, check that the server is running with `systemctl --user status relkb`.
3. If the server is running, the token is probably wrong. This also happens if you ran `claude mcp add` before the token file existed. Run `claude mcp remove --scope user relkb` and add it again.

If the app runs `relkb mcp`, see the end of [Connect your app](connect.md#what-happens-in-the-background) instead.

Do not let the agent save its findings somewhere else in the meantime. They would not end up in relkb.

## What is protected

**Main endpoint.** It accepts connections only from the same machine. A request needs the access token (401 without it), a known host name (421), and, if it comes from a web page, the same origin (403). Requests over 1 MiB (413) and WebSockets are refused.

**Files.** Only your user can open the data folder (mode 0700), the tokens, and the passkeys (0600). relkb sets the modes of the folder and the tokens again at each start. The data is not encrypted.

**Deletion.** Nothing in MCP, the public endpoint, or `relkb call` can approve, reject, or list proposals, or change what a proposal deletes. On the approval page:

| | Passkey signature |
|---|---|
| Approve, reject, select a kept item for deletion again, add or remove a passkey | Required |
| Read proposals and the list of passkeys, keep an item, create a cleanup proposal | Not required |

Anyone who can reach the page, including an agent on the same machine, can therefore read the text of proposed claims and reduce what a proposal deletes. Fetched pages that they keep also stay kept in later cleanups, until you sign to select them again. They cannot delete anything or make a proposal delete more. A signature is tied to one proposal, one action, and the contents you saw. The page refuses other host names (421), requests from other sites (403), and bodies over 64 KB (413), and logs them. It ignores both tokens, loads no scripts from elsewhere, cannot be embedded in another page, and is not cached.

**Not protected.** Another process that runs as the same OS user, including your agent, can read or change the files directly, edit `passkeys.json`, or restart the service to open the 10-minute registration window again. If you need protection from that, run relkb as a different OS user. A hook can stop an agent from [reading the folder by accident](cli.md#keep-agents-out-of-the-data-folder).

The annotations on the tools, such as read-only, are hints for clients. They do not enforce anything.

## Appendix

### Data folder

`~/.local/share/relkb`, or `RELKB_HOME` if you set it.

| Path | Contents |
|---|---|
| `store/` | Claims (a relate database) |
| `kb/` | Text export of the claims, and copies of the notes. It is a git repository with one commit per change |
| `ops/` | Operation records and procedures (a second relate database). They are not exported as text |
| `docs/` | Notes and fetched pages |
| `shared/` | Procedures written by `share_procedure` for other people. Values that look like secrets are replaced with `***`, but some can slip through, so check a file before you share it |
| `token` | Access token for the main endpoint, created at the first start |
| `public-token` | Token for the public endpoint, if you turned it on |
| `admin/passkeys.json` | Public keys of the passkeys for the approval page. relkb reads it only at startup |
| `models/` | Embedding model, if you use embeddings |
| `call.log` | What `relkb call` and `relkb tools` print when they open the store |
| `mcp.log` | Messages from the server that `relkb mcp` starts in the background |
| `run/` | Empty files that `relkb mcp` and the server lock to tell each other that they are running |
| `lock` | Makes sure that only one process uses the folder. While the server runs, it contains the port, so that `relkb call` can find it |
| `store.import.tmp/` | Unfinished store left by a `relkb import` that was killed. If no import is running, you can delete it. The next `relkb import` also removes it. If `store/` is a link, it is next to the link's target instead, named after the target |
| `ops.adopted/` | [Copy of `ops/`](#the-procedure-tools-are-unavailable) from the last time a procedure was adopted or dropped. A name that ends in `.tmp` or `.old` is left from a replacement that was cut short, and the next start cleans it up |
| `store.bak-…`, `ops.bak-…` | [Copies made before a relate update](#backups-that-relkb-makes) |

### Cypher schema

| Node or relationship | Properties |
|---|---|
| `Claim` | `id` (12 for c12), `kind` (`fact`, `inference`, `decision`, `procedure`, or `lesson`), `text`, `scope`, `valid_from`, `valid_to`, `recorded_at`, `closed_at` (missing if the claim is active), `close_reason`, `recheck_days` |
| `Entity` | `id` (3 for e3), `name`, `aliases` (list), `definition` |
| `Source` | `id`, `locator` (a URL, `doc:d12`, a path, or `person:` and a name) |
| `Call` (call log) | `id`, `client`, `tool`, `at`, `query`, `outcome` (`ok`, or the reason it was rejected). When a client reads a skill, `tool` is `read_resource`, and `query` is the skill's location and the start of its SHA-256 ([ADR 0028](adr/0028-record-skill-reads.md)) |
| `Proposal` | `id` (3 for x3), `kind` (`bundle` or `sweep`), `reason`, `claims`, `docs`, `state` (`pending`, `executed`, or `rejected`), `created_at`, `expires_at`, `by`, `decided_at`, `decided_by`, `kept_claims`, `kept_docs`, `carried_docs` (kept from the start because you kept them in an earlier proposal), `digest` |
| `Tombstone` | `kind` (`claim` or `doc`), `id`, `at`, `proposal`, `reason`. For claims, also `closed_at` and `cites` (number of citations). For documents, `origin` and `via` |
| `Meta` (one node) | `relate_version`, `embed_model`, `terms_version` (how the search terms were split; relkb rebuilds them when this changes) |
| `(:Claim)-[:ABOUT {pos}]->(:Entity)` | `pos` is the order in which the entities were given |
| `(:Claim)-[:CITES {quote, at}]->(:Source)` | The exact quote, and the date it was read |
| `(:Claim)-[:BASED_ON {effect}]->(:Claim)` | A basis, and what it contributes |
| `(:Claim)-[:SUPERSEDES]->(:Claim)` | From the new claim to the one it replaced |
| `(:Call)-[:RETURNED]->(:Claim)`, `(:Call)-[:WROTE]->(:Claim)` | Claims that a call returned or wrote |

- Dates look like `2026-11-25`, and times like `2026-11-25T07:00:00Z` (UTC). Both are strings, so you can compare them directly, as in [Ask about a past day](#ask-about-a-past-day).
- Marks such as `recheck due` are not stored. relkb works them out when it shows a claim ([ADR 0009](adr/0009-compute-marks-when-reading.md)).
- `text_index`, `terms`, and `embedding` on `Claim` are for search. They can change in any version.

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `RELKB_HOME` | `~/.local/share/relkb` | Data folder |
| `RELKB_PORT` | `8765` | Port of the main endpoint |
| `RELKB_LANG` | `en` | Language of messages, tool descriptions, and skills: `en` or `ja`. If you ran `relkb setup`, the default is the language you ran it with |
| `RELKB_ALLOWED_HOSTS` | none | Extra host names for the main endpoint ([Connect from other machines](#connect-from-other-machines)) |
| `RELKB_ADMIN_PORT` | none | Port of the [approval page](#approve-deletions). It must differ from the other two ports |
| `RELKB_ADMIN_ORIGIN` | none | Address of the approval page in the browser: `https://` and a name, or `http://localhost`, with a port if needed. No path, no `/` at the end, no IP address |
| `RELKB_READER_URL` | none | [Reader service](#web-pages) for web pages |
| `RELKB_EMBED_MODEL` | none | [Embedding model](#use-embeddings-optional) |
| `RELKB_PUBLIC_PORT` | none | Port of the [public endpoint](#read-from-claudeai-public-endpoint) |
| `RELKB_PUBLIC_HOSTS` | none | Host names for the public endpoint. Required if you set the port. Names only: no port and no `*` |
| `RELKB_PUBLIC_NETWORKS` | `160.79.104.0/21,153.61.208.0/20` | Address ranges that may use the public endpoint |
| `RELKB_EVENTS` | none | `1` turns on [MCP Events](#mcp-events-experimental) |

Separate several values with commas. Set `RELKB_ADMIN_PORT` and `RELKB_ADMIN_ORIGIN` together. relkb does not start with only one of them.
