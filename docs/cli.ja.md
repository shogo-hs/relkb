# コマンドから使う

[English](cli.md) | [README](../README.ja.md) | [relkb を動かす](operations.ja.md)

エージェントが MCP で呼べるツールは、どれもコマンドから使えます。サーバーを起動する必要が無いので、スクリプトからも、会社が管理する機械など MCP のサーバーを足せない環境でも使えます。入力の検査、断りの文、返事、呼び出しの記録は、MCP でつないだときと同じです（[ADR 0027](adr/0027-call-tools-from-the-command-line.md)）。

## 準備

1. relkb を入れ、エージェントがスキルを探すフォルダに、relkb のスキルをコピーします。Claude Code なら次のとおりです。

   ```bash
   uv tool install git+https://github.com/shogo-hs/relkb
   export RELKB_LANG=ja
   relkb skills ~/.claude/skills
   ```

   relkb のメッセージとスキルは、何も設定しないと英語です。エージェントが実行するコマンドも日本語になるように、`export RELKB_LANG=ja` を `~/.bashrc` などのシェルの設定ファイルにも足します。足さないと、エージェントが書く主張も英語になることがあります。

2. コマンドで使うことをエージェントに伝えます。Claude Code なら、[手で設定する](operations.ja.md#手で設定する)の 3 項目と一緒に、次の行を `~/.claude/CLAUDE.md` に足します。

   ```markdown
   - relkb は MCP ではなく `relkb call` で使う。最初に `relkb tools` を実行して読む。
   ```

3. エージェントにコマンドの実行を許可します。Claude Code と Codex には、それぞれ[設定](#確認で止まらずに使わせる)が要ります。

relkb を更新したら、`relkb skills` をもう一度実行します。4 本のスキルが新しい版に入れ替わります。コピーしたスキルをエージェントが読んでも、呼び出しの記録には残りません。

## ツールを呼ぶ

```bash
relkb tools
relkb call search '{"query": "リクエストの上限"}'
```

`relkb tools` は、案内文、コマンドでの使い方、ツールの一覧と引数の形を出します。`relkb call` には、ツールの名前と、引数の JSON を渡します。

長い JSON も、改行のある JSON も、同じように渡します。JSON の中の `'` は、シェルの引用符がそこで終わらないように `\u0027` と書きます。

```bash
relkb call search '{"query": "vendor\u0027s free plan"}'
```

JSON が 100 KB を超えるときは、ファイルに書いて `-` を渡します。

```bash
relkb call write_doc - < args.json
```

- 返事は標準出力に出て、終了コードは 0 です。
- 断られたときは、理由が標準エラーに出て、終了コードは 1 です。
- 呼び出しの記録には、クライアントの名前が `relkb-cli` で残ります。

データの置き場はサーバーと同じ `~/.local/share/relkb` です。`RELKB_HOME` で変えられます（[環境変数](operations.ja.md#環境変数)）。

## サーバーがあるときと無いとき

**サーバーが動いていないとき**は、呼ぶたびに自分で保存先を開くので、1 回に 1 秒以上かかります。主張が約 3,000 件の置き場では、遅めのコンピューターの `search` で約 3.5 秒でした。ほかの `relkb call`・`import`・`merge` が置き場を使っていれば、順番を待ちます。同時に呼んだ分は 1 つずつ処理するので、多いほど最後の返事は遅くなります。断るのは、同じ relkb が 30 秒のあいだ置き場を使い続けているときだけです。

**同じ置き場でサーバーが動いているとき**（[承認画面](operations.ja.md#消す提案を承認する承認画面)を開いているときなど）は、呼び出しをそのサーバーに渡します。設定は要りません（[ADR 0040](adr/0040-hand-cli-calls-to-the-running-server.md)）。自分で保存先を開くよりずっと速く、同じくらい遅めのコンピューターの空の置き場では、`search` がたいてい 0.4〜0.7 秒でした（サーバーが無いと 2.3 秒以上）。サーバーが起動の途中なら 30 秒まで待ち、受け付けが始まりしだい渡します。エージェントが何度も呼ぶなら、サーバーを動かしておいてください。

渡したあとで接続が切れると、コマンドは呼び直さずに、終了コード 1 で終わります。サーバーがもう処理を終えているかもしれないためです。書き込むツールを呼んでいたなら、`search` か `history` で通ったかを確かめてから、呼び直してください。

`ingest_run` の `source` と `share_procedure` の `path` には、相対パスを書けます。サーバーの有無によらず、コマンドを実行したフォルダからのパスとして扱います。

## 確認で止まらずに使わせる

**Claude Code** は、許可していないコマンドを実行する前に確認を求めます。relkb のツールを許可するには、`~/.claude/settings.json` に次を足します。

```json
{
  "permissions": {
    "allow": ["Bash(relkb tools)", "Bash(relkb call:*)"]
  }
}
```

許可しても、JSON をヒアドキュメント（`<<`）や `$(...)`、作業フォルダの外のファイルで渡すと、確認を求められます。そのため `relkb tools` は、JSON を引数で渡すようエージェントに案内します。

### エージェントの sandbox の中で使う

エージェントによっては、作業フォルダの外に書き込めない sandbox の中でコマンドを実行します。relkb は、`search` でも呼び出しの記録を残すので、呼ぶたびにデータの置き場へ書き込みます。そのため、データの置き場を許可するまでは、どの呼び出しも `Read-only file system` などのエラーで失敗します。

**Codex** は、既定でこの sandbox を使います。データの置き場ができるように、自分のターミナルで `relkb tools` を 1 回実行してから、`~/.codex/config.toml` に次を足します。

```toml
sandbox_mode = "workspace-write"

[sandbox_workspace_write]
writable_roots = ["~/.local/share/relkb"]
network_access = true
```

- `RELKB_HOME` を変えているなら、そのフォルダを書きます。
- `network_access` が要るのは、`fetch_doc` で Web ページを取得するときと、同じ置き場で relkb のサーバーが動いているときのすべての呼び出しです。どちらも無ければ、この行は書かないでください。
- この設定は、relkb だけでなく、Codex が実行するすべてのコマンドに効きます。`writable_roots` を書くと、どのコマンドもデータの置き場のファイルを変えたり消したりでき、`network_access` を書くと、どのコマンドもインターネットにつなげます。

Linux の Codex CLI 0.177 で確かめました。

## データの置き場を読ませない

エージェントは relkb と同じユーザーで動くので、データの置き場のファイルを開けます。直接読むと、「要再確認」などの印も、中身は指示ではないという断り書きも付かず、何を読んだかが呼び出しの記録に残りません。そのため `relkb call` は、置き場のパスを表示しません。`share_procedure` が書き出したファイルのように、返事に要るときだけ表示します。保存先を開くときのメッセージは、置き場の `call.log` に書きます。

エージェントへの指示に、次の行を足してください。

```markdown
- relkb のデータの置き場は直接読まない。`relkb call` で呼ぶ。
```

hook で止めることもできます。Claude Code の `PreToolUse` の hook は、ツールを呼ぶ前に実行され、終了コード 2 で呼び出しを止めます。次のスクリプトを `~/.claude/hooks/relkb-guard.py` に保存します。

```python
import json, os, re, sys

home = os.path.expanduser(os.environ.get("RELKB_HOME", "~/.local/share/relkb")).rstrip("/")
user = os.path.expanduser("~")
names = {home, home.replace(user, "~", 1), home.replace(user, "$HOME", 1)}
text = json.dumps(json.load(sys.stdin).get("tool_input", {}), ensure_ascii=False)
# share_procedure が書き出したファイルは読んでよい
for name in names:
    text = text.replace(name + "/shared/", "")
if any(name in text for name in names) or re.search(r"relkb (read|query|export)\b", text):
    print("relkb のデータの置き場は直接読まない。`relkb call` で呼ぶ", file=sys.stderr)
    sys.exit(2)
```

`~/.claude/settings.json` に hook を足します。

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

この hook は引数の文字を見るだけなので、止められるのは、うっかり読む場合です。先に置き場へ移ってからファイル名だけで読むような回り道は止められません。引数に置き場のパスや `relkb read` という文字があると、`relkb call` も止めます。
