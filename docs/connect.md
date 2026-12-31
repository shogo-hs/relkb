# Connect your app

[日本語](connect.ja.md) | [README](../README.en.md) | [Running relkb](operations.md)

Claude Code, Codex, Cursor, VS Code, and Claude Desktop all connect the same way: the app runs `relkb mcp`. You do not need to start a server, register a service, or copy an access token. The apps share the same records: what one app stores, the others can find.

If you ran `relkb setup` and only use Claude Code, it is already connected, and you do not need this page.

## Before you paste

1. Install relkb. You need [uv](https://docs.astral.sh/uv/) and git, on Linux or macOS. On Windows, install it inside WSL. If you open your app on the Windows side, write the setting as in [Windows apps with relkb in WSL](#windows-apps-with-relkb-in-wsl).

   ```bash
   uv tool install git+https://github.com/shogo-hs/relkb
   ```

2. Find the full path of the command. Apps that you open from the desktop often cannot find `relkb` by its name alone.

   ```bash
   echo "$(uv tool dir --bin)/relkb"
   ```

3. Paste the setting for your app below. Replace `/home/you/.local/bin/relkb` with the path from step 2. If the file already has other servers, add only the `relkb` part. `RELKB_LANG` is the language of relkb's messages: `en` or `ja`.

4. [Tell your agent when to use relkb](#tell-your-agent-when-to-use-it).

## Claude Code

Run this in a terminal. You do not need to replace the path.

```bash
claude mcp add --scope user --env RELKB_LANG=en --transport stdio relkb -- "$(uv tool dir --bin)/relkb" mcp
```

`claude mcp list` shows whether it is connected.

## Codex

Add this to `~/.codex/config.toml`. The Codex app and the IDE extension read the same file. Restart them after you edit it.

```toml
[mcp_servers.relkb]
command = "/home/you/.local/bin/relkb"
args = ["mcp"]
env = { RELKB_LANG = "en" }
startup_timeout_sec = 60
```

Codex gives a server 10 seconds to start unless you set `startup_timeout_sec`. That can be too short once you have thousands of claims.

## Cursor

Add this to `~/.cursor/mcp.json`, then restart the app. (Its documentation now calls the app Grok Build. The file is the same.)

```json
{
  "mcpServers": {
    "relkb": {
      "type": "stdio",
      "command": "/home/you/.local/bin/relkb",
      "args": ["mcp"],
      "env": { "RELKB_LANG": "en" }
    }
  }
}
```

## VS Code

Add this to `~/.copilot/mcp-config.json`, the file that Copilot in VS Code reads for all your workspaces.

```json
{
  "mcpServers": {
    "relkb": {
      "type": "stdio",
      "command": "/home/you/.local/bin/relkb",
      "args": ["mcp"],
      "env": { "RELKB_LANG": "en" },
      "tools": ["*"]
    }
  }
}
```

## Claude Desktop

Add this to `claude_desktop_config.json`, then quit Claude Desktop completely and open it again. The file is in `~/Library/Application Support/Claude/` on macOS and in `~/.config/Claude/` on Linux.

```json
{
  "mcpServers": {
    "relkb": {
      "command": "/home/you/.local/bin/relkb",
      "args": ["mcp"],
      "env": { "RELKB_LANG": "en" }
    }
  }
}
```

## Windows apps with relkb in WSL

An app that you open on the Windows side cannot run a command inside WSL directly. Instead of the settings above, have it go through `wsl.exe`:

```json
{
  "mcpServers": {
    "relkb": {
      "command": "wsl.exe",
      "args": ["--exec", "env", "RELKB_LANG=en", "/home/you/.local/bin/relkb", "mcp"]
    }
  }
}
```

- Settings in `env` do not reach WSL, so put `RELKB_LANG` and any others in `args`, as above.
- The settings file is on the Windows side. Read `~` on this page as `C:\Users\<your name>`. The Claude Desktop file is in `%APPDATA%\Claude\`.
- For Codex, use the same values for `command` and `args`, and delete the `env` line. Keep `startup_timeout_sec`. For VS Code, also keep the `"type"` and `"tools"` lines.
- If relkb is not in your default WSL distribution, put `"--distribution", "<its name>"` at the start of `args`.

Apps that run inside WSL, such as Claude Code in a WSL terminal, use the settings above as they are.

## Other apps

In any other MCP client that can run a local command (a stdio server), set the command to the path from step 2, the argument to `mcp`, and the environment variable `RELKB_LANG` to `en`.

## Tell your agent when to use it

relkb does nothing on its own: your agent does the searching and the writing. Add the three items in step 3 of [Set it up by hand](operations.md#set-it-up-by-hand) to your agent's instructions, such as `~/.claude/CLAUDE.md` for Claude Code or `~/.codex/AGENTS.md` for Codex.

Then ask your agent to look something up. In a new session, or in another app, ask about it again.

## What happens in the background

- The first app that you open starts a relkb server in the background. This takes a few seconds, and longer as your records grow. The other apps use the same server, so they connect faster.
- The server listens on `127.0.0.1` only, on a free port, and stops a few seconds after the last app closes (longer when you have thousands of claims).
- If you start `relkb serve` yourself, or run it as a service, the apps use that server instead. The background server makes way for it.
- If the server crashes, the next request starts it again. A tool call that was cut off is not sent twice, because it may already have been stored. Your agent gets an error that tells it to check first.
- The language and the other `RELKB_` settings come from the app that started the server, so give every app the same `env`. If you run a service, its own settings apply instead.
- Before you back up, restore, or move the data folder, or run `relkb import` or `relkb merge`, close all the apps that use `relkb mcp` and [check that relkb has stopped](operations.md#stop-relkb). An app that stays open starts the server again.
- After you update relkb or change a setting, [restart relkb](operations.md#restart-relkb). If you also run it as a service, for example because you ran `relkb setup`, opening the apps again is not enough: restart the service too.

If an app does not connect, run `relkb mcp` in a terminal, paste the line below, and press Enter. A reply that contains `serverInfo` means that relkb works, so check the path in the app's setting. Otherwise, the reply says what is wrong. The server's messages are in `mcp.log` in the [data folder](operations.md#data-folder) or, if you run a service, in [its log](operations.md#keep-it-running).

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}
```

We tested `relkb mcp` with Claude Code and Codex on Linux. The settings for Cursor, VS Code, and Claude Desktop follow each app's documentation as of December 2026. We have not yet tested the `wsl.exe` setting for Windows apps.
