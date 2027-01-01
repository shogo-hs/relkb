# 使っているアプリをつなぐ

[English](connect.md) | [README](../README.ja.md) | [relkb を動かす](operations.ja.md)

Claude Code・Codex・Cursor・VS Code・Claude Desktop は、どれも同じつなぎ方です。アプリが `relkb mcp` を実行します。サーバーの起動も、常駐の登録も、合言葉のコピーも要りません。記録は 1 つで、あるアプリが覚えたことを、ほかのアプリからも探せます。

`relkb setup` を実行していて、使うのが Claude Code だけなら、もうつながっています。このページの作業は要りません。

## 貼る前に

1. relkb を入れます。[uv](https://docs.astral.sh/uv/) と git が要ります。Linux と macOS で動きます。Windows では WSL の中に入れます。アプリを Windows 側で開くなら、設定は[Windows のアプリから WSL の relkb を使う](#windows-のアプリから-wsl-の-relkb-を使う)の形で書きます。

   ```bash
   uv tool install git+https://github.com/shogo-hs/relkb
   ```

2. コマンドのフルパスを調べます。デスクトップから開いたアプリは、`relkb` という名前だけでは見つけられないことが多いためです。

   ```bash
   echo "$(uv tool dir --bin)/relkb"
   ```

3. 下から、使っているアプリの設定を貼ります。`/home/you/.local/bin/relkb` は、2 で出たパスに書き換えてください。ファイルにほかのサーバーの設定があれば、`relkb` の所だけを足します。`RELKB_LANG` は relkb のメッセージの言語です。`ja` を外すと英語になり、エージェントが書く主張も英語になることがあります。

4. [いつ relkb を使うかを、エージェントに伝えます](#いつ使うかをエージェントに伝える)。

## Claude Code

端末で実行します。パスの書き換えは要りません。

```bash
claude mcp add --scope user --env RELKB_LANG=ja --transport stdio relkb -- "$(uv tool dir --bin)/relkb" mcp
```

つながったかは、`claude mcp list` で分かります。

## Codex

`~/.codex/config.toml` に足します。Codex のアプリと IDE の拡張も同じファイルを読みます。書き換えたら、開き直してください。

```toml
[mcp_servers.relkb]
command = "/home/you/.local/bin/relkb"
args = ["mcp"]
env = { RELKB_LANG = "ja" }
startup_timeout_sec = 60
```

`startup_timeout_sec` を書かないと、Codex は起動を 10 秒しか待ちません。主張が数千件になると、足りないことがあります。

## Cursor

`~/.cursor/mcp.json` に足して、アプリを開き直します（公式の文書では、アプリの名前が Grok Build に変わっています。ファイルは同じです）。

```json
{
  "mcpServers": {
    "relkb": {
      "type": "stdio",
      "command": "/home/you/.local/bin/relkb",
      "args": ["mcp"],
      "env": { "RELKB_LANG": "ja" }
    }
  }
}
```

## VS Code

`~/.copilot/mcp-config.json` に足します。VS Code の Copilot が、どのワークスペースでも読むファイルです。

```json
{
  "mcpServers": {
    "relkb": {
      "type": "stdio",
      "command": "/home/you/.local/bin/relkb",
      "args": ["mcp"],
      "env": { "RELKB_LANG": "ja" },
      "tools": ["*"]
    }
  }
}
```

## Claude Desktop

`claude_desktop_config.json` に足して、Claude Desktop を完全に終了してから開き直します。ファイルは、macOS では `~/Library/Application Support/Claude/`、Linux では `~/.config/Claude/` にあります。

```json
{
  "mcpServers": {
    "relkb": {
      "command": "/home/you/.local/bin/relkb",
      "args": ["mcp"],
      "env": { "RELKB_LANG": "ja" }
    }
  }
}
```

## Windows のアプリから WSL の relkb を使う

Windows 側で開いたアプリは、WSL の中のコマンドを直接は実行できません。上の設定の代わりに、`wsl.exe` を通して実行させます。

```json
{
  "mcpServers": {
    "relkb": {
      "command": "wsl.exe",
      "args": ["--exec", "env", "RELKB_LANG=ja", "/home/you/.local/bin/relkb", "mcp"]
    }
  }
}
```

- `env` に書いた設定は WSL の中に届かないので、`RELKB_LANG` などは、上の例のように `args` に書きます。
- 設定のファイルは Windows 側に置きます。このページの `~` は `C:\Users\<ユーザー名>` に読み替えてください。Claude Desktop のファイルは `%APPDATA%\Claude\` にあります。
- Codex でも、`command` と `args` に同じ値を書き、`env` の行を消します。`startup_timeout_sec` は残してください。VS Code では、`"type"` と `"tools"` の行も残します。
- 既定でない WSL に入れたなら、`args` の先頭に `"--distribution", "<WSL の名前>"` を足します。

WSL の中で動かすアプリ（WSL の端末で開いた Claude Code など）には、上の設定をそのまま使います。

## ほかのアプリ

手元のコマンドを実行してつなぐ（stdio の）サーバーに対応している MCP クライアントなら、コマンドに 2 で出たパス、引数に `mcp`、環境変数 `RELKB_LANG` に `ja` を設定します。

## いつ使うかをエージェントに伝える

relkb が自分から動くことはなく、探すのも書き込むのもエージェントです。[手で設定する](operations.ja.md#手で設定する)の 3 にある 3 項目を、エージェントへの指示に足してください。Claude Code なら `~/.claude/CLAUDE.md`、Codex なら `~/.codex/AGENTS.md` です。

あとは、エージェントに何か調べさせ、新しいセッションか別のアプリで、同じことを聞いてみてください。

## 裏で起きること

- 最初に開いたアプリが、relkb のサーバーを裏で起動します。数秒かかり、記録が増えると長くなります。ほかのアプリは同じサーバーを使うので、もっと早くつながります。
- サーバーは `127.0.0.1` だけで、空いているポートを使って待ち受けます。最後のアプリを閉じると、数秒で止まります（主張が数千件あると、もう少しかかります）。
- `relkb serve` を自分で起動するか、常駐させていれば、アプリはそのサーバーを使います。裏のサーバーが動いていれば、譲って止まります。
- サーバーが落ちたら、次の要求のときに起動し直します。途中で切れたツールの呼び出しは、もう書き込まれているかもしれないので、送り直しません。先に確かめるように、エージェントにエラーで知らせます。
- 言語などの `RELKB_` で始まる設定は、サーバーを起動したアプリの物が効くので、どのアプリにも同じ `env` を書いてください。サービスにしているなら、代わりにサービスの設定が効きます。
- データの置き場の控えを取る、戻す、移すときと、`relkb import` や `relkb merge` を実行するときは、先に `relkb mcp` を使うアプリを全部閉じ、[relkb が止まったことを確かめて](operations.ja.md#relkb-を止める)ください。開いたままのアプリは、サーバーをまた起動します。
- relkb を更新したあとと、設定を変えたあとは、[relkb を再起動します](operations.ja.md#relkb-を再起動する)。`relkb setup` を実行したなどで、サービスにもしているなら、アプリを開き直すだけでは足りません。サービスも再起動してください。

つながらないときは、端末で `relkb mcp` を実行し、下の 1 行を貼って Enter を押します。`serverInfo` を含む返事が出れば relkb は動いているので、アプリの設定のパスを確かめてください。出なければ、返事に理由が書いてあります。サーバーのメッセージは、[データの置き場](operations.ja.md#データの置き場)の `mcp.log` に残ります。サービスにしているなら、[サービスのログ](operations.ja.md#常駐させる)に残ります。

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}
```

`relkb mcp` は、Linux の Claude Code と Codex で試しました。Cursor・VS Code・Claude Desktop の設定は、2026 年 12 月の各アプリの公式の文書に合わせたものです。Windows のアプリから `wsl.exe` を通す設定は、まだ試していません。
