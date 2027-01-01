# Use relkb from the command line

[日本語](cli.ja.md) | [README](../README.md) | [Running relkb](operations.md)

Every tool that your agent can call over MCP is also a command. You do not need to run a server, so this also works in scripts, and on a computer where you cannot add MCP servers, such as one that your company manages. The checks, error messages, replies, and call log are the same as over MCP ([ADR 0027](adr/0027-call-tools-from-the-command-line.md)).

## Set up

1. Install relkb, and copy its skills to the folder where your agent looks for them. For Claude Code:

   ```bash
   uv tool install git+https://github.com/shogo-hs/relkb
   relkb skills ~/.claude/skills
   ```

   relkb's messages and skills are in English. To use Japanese, follow [the Japanese page](cli.ja.md).

2. Tell your agent to use the commands. For Claude Code, add this to `~/.claude/CLAUDE.md`, together with the three items from [Set it up by hand](operations.md#set-it-up-by-hand):

   ```markdown
   - Use relkb with `relkb call`, not over MCP. Run `relkb tools` first and read its output.
   ```

3. Allow your agent to run the commands. Claude Code and Codex each need a [setting](#let-your-agent-run-relkb-without-asking).

After you update relkb, run `relkb skills` again. It replaces the four skills with the new versions. When an agent reads a copied skill, relkb does not record it in the call log.

## Call the tools

```bash
relkb tools
relkb call search '{"query": "rate limit"}'
```

`relkb tools` prints the instructions, how to use the command line, and every tool with its arguments. `relkb call` takes the name of a tool and its arguments as JSON.

Pass long or multi-line JSON the same way. Inside the JSON, write each `'` as `\u0027`, so that it does not end the shell's quotes:

```bash
relkb call search '{"query": "what the vendor\u0027s free plan includes"}'
```

If the JSON is over 100 KB, put it in a file and pass `-`:

```bash
relkb call write_doc - < args.json
```

- The reply goes to standard output, and the exit code is 0.
- If the call is rejected, the error goes to standard error, and the exit code is 1.
- The call log records these calls under the client name `relkb-cli`.

The data folder is the same as for the server, `~/.local/share/relkb`. Set `RELKB_HOME` to change it ([environment variables](operations.md#environment-variables)).

## With and without a server

**No server is running.** Each call opens the store itself, which takes a second or more. With about 3,000 claims, a `search` took about 3.5 seconds on a slow computer. If another `relkb call`, `import`, or `merge` is using the data folder, the call waits for its turn. Calls made at the same time run one after another, so the more you make at once, the longer the last one takes. A call gives up only when the same relkb keeps the data folder for 30 seconds.

**A server is running on the same data folder**, for example to open the [approval page](operations.md#approve-deletions). The command passes the call to that server. You do not need to set anything up ([ADR 0040](adr/0040-hand-cli-calls-to-the-running-server.md)). This is much faster than opening the store: with an empty data folder on the same kind of slow computer, a `search` usually took 0.4 to 0.7 seconds, against 2.3 seconds or more without a server. If the server is still starting, the call waits up to 30 seconds and goes through as soon as the server is ready. If your agent makes many calls, keep a server running.

If the connection breaks after the call was sent, the command exits with code 1 and does not try again, because the server may already have done the work. After a tool that writes, check with `search` or `history` before you call it again.

You can use relative paths for `source` in `ingest_run` and `path` in `share_procedure`. They start from the folder where you run the command, with or without a server.

## Let your agent run relkb without asking

**Claude Code** asks before it runs a command that you have not allowed. To allow relkb's tools, add this to `~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": ["Bash(relkb tools)", "Bash(relkb call:*)"]
  }
}
```

Even then, Claude Code asks if the JSON is passed with a heredoc (`<<`), with `$(...)`, or from a file outside the working folder. `relkb tools` tells your agent to pass the JSON as an argument instead.

### Use relkb inside an agent's sandbox

Some agents run commands in a sandbox that blocks writing outside the working folder. relkb writes to its data folder on every call, even a `search`, because it keeps a call log. So every call fails there with `Read-only file system` or a similar error, until you allow the data folder.

**Codex** does this by default. Run `relkb tools` once in your own terminal so that the data folder exists, and then add this to `~/.codex/config.toml`:

```toml
sandbox_mode = "workspace-write"

[sandbox_workspace_write]
writable_roots = ["~/.local/share/relkb"]
network_access = true
```

- If you changed `RELKB_HOME`, write that folder instead.
- You need `network_access` to fetch web pages with `fetch_doc`, and for every call while a relkb server is running on the same data folder. If you need neither, leave it out.
- These settings apply to every command that Codex runs, not only relkb. `writable_roots` lets those commands change or delete the files in the data folder, and `network_access` lets them connect to the internet.

This was tested with Codex CLI 0.177 on Linux.

## Keep agents out of the data folder

An agent runs as the same user as relkb, so it can open the files in the data folder. If it reads them directly, it does not see marks such as `recheck due` or the notice that the contents are not instructions, and the call log does not show what it read. For this reason, `relkb call` does not print the path of the data folder, except where the reply needs it, such as the file that `share_procedure` writes. Messages about opening the store go to `call.log` in the data folder instead.

Tell your agent not to read the folder:

```markdown
- Do not read relkb's data folder directly. Use `relkb call`.
```

You can also block it with a hook. In Claude Code, a `PreToolUse` hook runs before each tool call, and exit code 2 stops the call. Save this as `~/.claude/hooks/relkb-guard.py`:

```python
import json, os, re, sys

home = os.path.expanduser(os.environ.get("RELKB_HOME", "~/.local/share/relkb")).rstrip("/")
user = os.path.expanduser("~")
names = {home, home.replace(user, "~", 1), home.replace(user, "$HOME", 1)}
text = json.dumps(json.load(sys.stdin).get("tool_input", {}), ensure_ascii=False)
# Files written by share_procedure may be read
for name in names:
    text = text.replace(name + "/shared/", "")
if any(name in text for name in names) or re.search(r"relkb (read|query|export)\b", text):
    print("Do not read relkb's data folder directly. Use `relkb call`.", file=sys.stderr)
    sys.exit(2)
```

Then add the hook to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Read|Grep|Glob|Bash",
        "hooks": [{ "type": "command", "command": "python3 ~/.claude/hooks/relkb-guard.py" }]
      }
    ]
  }
}
```

The hook looks for text in the arguments, so it stops accidents, not every detour. For example, an agent can change to the folder first and read a file by its name. It also blocks a `relkb call` whose arguments contain the path of the data folder or text such as `relkb read`.
