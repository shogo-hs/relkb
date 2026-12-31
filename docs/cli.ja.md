# コマンドから使う

[English](cli.md) | [README](../README.md) | [relkb を動かす](operations.ja.md)

> **In English:** use the commands in [cli.md](cli.md), which set `RELKB_LANG=en`.

エージェントが MCP で呼べるツールは、どれもコマンドから使えます。サーバーを起動する必要が無いので、スクリプトからも、会社が管理する機械など MCP のサーバーを足せない環境でも使えます。入力の検査、断りの文、返事、呼び出しの記録は、MCP でつないだときと同じです（[ADR 0027](adr/0027-call-tools-from-the-command-line.md)）。

## 準備

1. relkb を入れ、エージェントがスキルを探すフォルダに、relkb のスキルをコピーします。Claude Code なら次のとおりです。

   ```bash
   uv tool install git+https://github.com/shogo-hs/relkb
   relkb skills ~/.claude/skills
   ```

2. コマンドで使うことをエージェントに伝えます。Claude Code なら、[手で設定する](operations.ja.md#手で設定する)の 3 項目と一緒に、次の行を `~/.claude/CLAUDE.md` に足します。

   ```markdown
   - relkb は MCP ではなく `relkb call` で使う。最初に `relkb tools` を実行して読む。
   ```

relkb を更新したら、`relkb skills` をもう一度実行します。4 本のスキルが新しい版に入れ替わります。コピーしたスキルをエージェントが読んでも、呼び出しの記録には残りません。

## ツールを呼ぶ

```bash
relkb tools
relkb call search '{"query": "リクエストの上限"}'
```

`relkb tools` は、案内文、コマンドでの使い方、ツールの一覧と引数の形を出します。`relkb call` には、ツールの名前と、引数の JSON を渡します。

引数が長いときは、ファイルに書いて `-` を渡します。

```bash
echo '{"query": "リクエストの上限"}' > args.json
relkb call search - < args.json
```

- 返事は標準出力に出て、終了コードは 0 です。
- 断られたときは、理由が標準エラーに出て、終了コードは 1 です。
- 呼び出しの記録には、クライアントの名前が `relkb-cli` で残ります。

データの置き場はサーバーと同じ `~/.local/share/relkb` です。`RELKB_HOME` で変えられます（[環境変数](operations.ja.md#環境変数)）。

## サーバーがあるときと無いとき

**サーバーが動いていないとき**は、呼ぶたびに自分で保存先を開くので、1 回に 1 秒以上かかります。主張が約 3,000 件の置き場では、遅めのコンピューターの `search` で約 3.5 秒でした。ほかの `relkb call`・`import`・`merge` が置き場を使っていれば、空くのを 30 秒まで待ちます。

**同じ置き場でサーバーが動いているとき**（[承認画面](operations.ja.md#消す提案を承認する承認画面)を開いているときなど）は、呼び出しをそのサーバーに渡します。設定は要りません（[ADR 0040](adr/0040-hand-cli-calls-to-the-running-server.md)）。自分で保存先を開くよりずっと速く、同じくらい遅めのコンピューターの空の置き場では、`search` がたいてい 0.4〜0.7 秒でした（サーバーが無いと 2.3 秒以上）。エージェントが何度も呼ぶなら、サーバーを動かしておいてください。

渡したあとで接続が切れると、コマンドは呼び直さずに、終了コード 1 で終わります。サーバーがもう処理を終えているかもしれないためです。書き込むツールを呼んでいたなら、`search` か `history` で通ったかを確かめてから、呼び直してください。

`ingest_run` の `source` と `share_procedure` の `path` には、相対パスを書けます。サーバーの有無によらず、コマンドを実行したフォルダからのパスとして扱います。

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
