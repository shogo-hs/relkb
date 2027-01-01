# relkb を動かす

[English](operations.md) | [README](../README.ja.md) | [コマンドから使う](cli.ja.md)

通して読む必要はありません。始め方は [README](../README.ja.md#始め方) にあります。ここの節は、要るときに開いてください。

- [手で設定する](#手で設定する)
- [常駐させる](#常駐させる)
- [更新する](#更新する)
- [控えを取る、移す、やめる](#控えを取る移すやめる)
- [中身を読む](#中身を読む)・[過去のある日について聞く](#過去のある日について聞く)
- [ほかの機械からつなぐ](#ほかの機械からつなぐ)
- [消す提案を承認する（承認画面）](#消す提案を承認する承認画面)
- [文書と Web の取得](#文書と-web-の取得)
- [埋め込みを使う（任意）](#埋め込みを使う任意)
- [claude.ai から読む（公開口）](#claudeai-から読む公開口)
- [MCP Events（試し）](#mcp-events試し)
- [困ったとき](#困ったとき)
- [守りの範囲](#守りの範囲)
- [付録](#付録): [データの置き場](#データの置き場)・[Cypher のノードと関係](#cypher-のノードと関係)・[環境変数](#環境変数)

例は、`uv tool install` で relkb を入れ、データを既定の置き場 `~/.local/share/relkb` に置いている場合のものです。`RELKB_HOME` を設定しているなら、そのパスに読み替えてください。

## 手で設定する

サーバーを自分で動かさずにつなぐなら、[使っているアプリをつなぐ](connect.ja.md)を見てください。ここは、[README](../README.ja.md#始め方) の `relkb setup` を使わずに、サーバーを自分で動かすときの手順です。`relkb setup` は、既定のポートと置き場で初めて使う人のためのコマンドで、次のものが見つかると、何も変えずに止まってこの節を案内します。

- `RELKB_LANG` のほかの `RELKB_` で始まる環境変数
- 自分で書いたか、setup のあとに書き直したサービスのファイル
- 自分で登録したか、setup のあとに変えた、Claude Code の relkb の接続

コンテナの中のようにサービスを登録できない所では、この手順か、[使っているアプリをつなぐ](connect.ja.md)の手順を使います。

1. サーバーを起動します。止めるまで動きます。

   ```bash
   RELKB_LANG=ja relkb serve
   ```

2. サーバーは動かしたまま、同じマシンの別のターミナルでエージェントをつなぎます。Claude Code なら次のとおりです。

   ```bash
   claude mcp add --transport http --scope user relkb http://127.0.0.1:8765/mcp \
     --header "Authorization: Bearer $(cat ~/.local/share/relkb/token)"
   ```

   ほかの MCP クライアントでは、URL に `http://127.0.0.1:8765/mcp`、ヘッダーに `Authorization: Bearer <~/.local/share/relkb/token の中身>` を設定します。

3. いつ使うかをエージェントに伝えます。エージェントへの指示のファイル（Claude Code なら `~/.claude/CLAUDE.md`）に、次の 3 項目を足します。

```markdown
- 調べ物を始める前に、前に調べたことが無いかを relkb の search で探す。詳しく知りたい主張は read_doc に主張の番号を渡して読む。
- Web ページは relkb の fetch_doc で取得してから read_doc で読む（引用を照合できるように）。
- 調べて分かったことは、まとめを write_doc で書き、結論を 1 つずつ remember で入れる。
  出所には、ページの URL と、まとめの番号（doc:d<番号>）の両方を書く。
```

## 常駐させる

relkb をサービスにすると、マシンと一緒に起動し、異常終了しても起動し直します。`relkb setup` を実行したなら、もう済んでいます。手で起動した `relkb serve` があれば、先に止めてください。

`relkb setup` が書くのは、次の例と同じ場所・同じ働きのファイルです。書いたあとで自分で直してもかまいません。直したファイルは自分で管理するものとみなし、setup は書き換えず、`--undo` も消しません。ポートを変えたら、エージェントの接続も新しい URL で登録し直してください。

### Linux（systemd）

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/relkb.service <<EOF
[Unit]
Description=relkb

[Service]
ExecStart=$(uv tool dir --bin)/relkb serve
Environment=RELKB_LANG=ja
Restart=on-failure
RestartPreventExitStatus=1
MemoryMax=768M

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now relkb
```

サービスは端末の `PATH` を使わないので、`$(uv tool dir --bin)` で `relkb` の絶対パスをファイルに書き込んでいます。`RELKB_LANG=ja` は返事と画面を日本語にします。無ければ英語です。

- ログは `journalctl --user -u relkb -e` で見ます。
- 利用者のサービスは、ログアウトすると止まります。止めずに動かし、機械の起動時にも始めるには、`loginctl enable-linger` を 1 回実行します。
- `MemoryMax=768M` は、埋め込みを使わないときの目安です。[埋め込み](#埋め込みを使う任意)を使うなら `1G` 以上にします。`MemoryHigh=` は使わないでください。上限を超えても止めずに遅くするだけなので、スワップが満杯の機械では、エラーも出ないまま返事が来なくなることがあります。`MemoryMax=` なら、超えたときに強制終了され、起動し直します（[ADR 0032](adr/0032-limit-git-pack-memory-and-stop-the-whole-group.md)）。

### macOS（launchd）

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
  <key>EnvironmentVariables</key>
  <dict><key>RELKB_LANG</key><string>ja</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>Crashed</key><true/></dict>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/relkb.log</string>
</dict>
</plist>
EOF
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/relkb.plist
```

ログは `~/Library/Logs/relkb.log` に出ます。このあとに出てくる `systemctl` のコマンドは、次のように読み替えてください。

| | systemd | launchd |
|---|---|---|
| 起動 | `systemctl --user start relkb` | `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/relkb.plist` |
| 停止 | `systemctl --user stop relkb` | `launchctl bootout gui/$(id -u)/relkb` |
| 再起動 | `systemctl --user restart relkb` | `launchctl kickstart -k gui/$(id -u)/relkb` |

### 設定を変える

設定はすべて[環境変数](#環境変数)です。

- systemd: `[Service]` の下に `Environment=RELKB_PORT=8800` のような行を足し、`systemctl --user daemon-reload` を実行してから再起動します。
- launchd: `EnvironmentVariables` に `<key>` と `<string>` の組を足し、停止してから起動します。再起動だけでは、ファイルを読み直しません。

サービスは端末の環境変数を見ず、端末もサービスのファイルの設定を見ません。`RELKB_HOME` と `RELKB_LANG` は、サービスのファイルと端末の設定（`~/.bashrc` など）の両方に書いてください。そうしないと、`relkb read` などのコマンドが、サーバーと違う置き場や言語で動きます。

サービスにしていなければ、代わりに、[`relkb mcp`](connect.ja.md) を実行する全部のアプリの `env` に設定を書き、[relkb を再起動します](#relkb-を再起動する)。

### relkb を再起動する

動いているサーバーは、再起動するまで、前の版と前の設定のままです。サービスと、[`relkb mcp`](connect.ja.md) を実行するアプリの両方を使っているなら、次の 2 つを両方行います。アプリはサービスのサーバーにつながるので、アプリを開き直しても、サーバーは再起動しません。

1. サービスにしているなら、`systemctl --user restart relkb` を実行します。手で `relkb serve` を実行したなら、Ctrl-C で止めて、もう一度実行します。
2. `relkb mcp` を実行しているアプリを全部閉じてから、開き直します。1 が要らなかったなら、開く前に、relkb が止まったことを確かめます（[relkb を止める](#relkb-を止める)の 3）。早く開きすぎると、前のサーバーにつながります。

### relkb を止める

データの置き場のファイルを手でコピーする、入れ替える、直すときは、その前に、置き場を使うものを全部止めます。書き込みの途中でファイルをコピーしたり変えたりすると、記録が壊れることがあります。

1. [`relkb mcp`](connect.ja.md) を実行しているアプリを全部閉じます。ウィンドウを閉じるだけでなく、アプリを終了してください。1 つでも開いたままだと、サービスを止めても、そのアプリの次の要求で裏のサーバーがまた起動します。
2. `systemctl --user stop relkb` でサービスを止めます。手で `relkb serve` を実行したなら、Ctrl-C で止めます。サービスにしていなければ、ここからあとの手順の `systemctl` の行は飛ばしてください。
3. 止まったことを確かめます。

   ```bash
   pgrep -f '/relkb (mcp|serve)$|serve_client[s]'
   ```

   何も出なければ、止まっています。番号が出たら、まだ動いています。数秒待って、もう一度実行してください。番号が出続けるなら、開いたままのアプリがあります。

作業が終わるまで、アプリは閉じたままにします。また始めるには、サービスを起動するか、`relkb mcp` を実行するアプリを開きます。

### 終了コード

| コード | 意味 | 起動し直すか |
|---|---|---|
| 0 | 止められて終わった | いいえ |
| 1 | 今の設定かデータでは起動できない。理由はログの最後の行に出る | いいえ。先に原因を直す（[起動しない](#起動しない)） |
| 75 | `relkb call` など、ほかの relkb がデータの置き場を 30 秒を超えて使っていた | はい |

systemd の例は、この表のとおりに動きます。launchd は終了コードで分けられないので、macOS の例では、異常終了したときだけ起動し直します。75 で終わったときは、`launchctl kickstart gui/$(id -u)/relkb` で起動してください。

## 更新する

先に[変更の一覧](../CHANGELOG.md)を読みます。保存の形が変わる版では、そこに書いてあります。簡単に元へ戻せるようにしたいなら、更新の前に[控え](#控えを取る)を取ってください。

```bash
relkb --version
uv tool upgrade relkb
systemctl --user restart relkb
```

サービスにしていなければ、最後の行は飛ばします。`relkb mcp` を実行しているアプリがあれば、サービスにしているかどうかに関わらず、[relkb を再起動する](#relkb-を再起動する)のとおりに、アプリも閉じて開き直します。

`relkb skills` でスキルをコピーしているなら、もう一度コピーします。

### relkb が自動で取る控え

relkb はデータを [relate](https://relatedb.ai) に保存し、relate の版を 1 つに固定しています。更新で relate の版が変わったときは、2 つの保存先を開く前に、データの置き場の `store.bak-…` と `ops.bak-…` に写します。名前には前の relate の版が入ります。写せなければ起動せず、データは元のまま残ります。

- relate の版が変わらない更新では、控えは作りません。
- 古い控えは自動では消えません。新しい版が動くのを確かめたら、自分で消してください。

このほかに、操作の記録と手順の控えを 1 つ、`ops.adopted` に持ちます。手順を採用するか捨てるたびに、新しい控えに差し替えます。`ops/` が壊れたときは、[ここから手順を戻せます](#手順のツールが使えない)。この控えを取れなくても、決めたことは保存され、取れなかった理由が返事に出ます。次に起動したときに、取り直します。

### 前の版に戻す

`relkb mcp` を実行しているアプリがあれば、先に [relkb を止める](#relkb-を止める)の手順を行います。この節の作業が終わるまで、閉じたままにします。[変更の一覧](../CHANGELOG.md)で `relkb mcp` が足された版より前には、このコマンドが無いので、その版に戻すと、これらのアプリはつながりません。その版を使うなら、[手で設定します](#手で設定する)。

1 行目に、戻したい版を書きます。版の番号は変更の一覧にあります。

```bash
version=v0.5.0
systemctl --user stop relkb
uv tool install "git+https://github.com/shogo-hs/relkb@$version"
systemctl --user start relkb
```

起動すれば終わりです（サービスにしていなければ、端末で `RELKB_LANG=ja relkb serve` を実行して、起動するかを見ます。起動すると、`http://127.0.0.1:8765/mcp` を含む行が出ます。Ctrl-C で止めてください）。ログに、保存先を開けない（英語では `open the store`）と出たら、新しい版が保存の形を変えています。次のどちらかを行ってください。

- **更新の前に取った控えを戻す**（[控えを取る](#控えを取る)）。更新のあとに記録したものは失われます。
- **テキストの書き出しから主張を作り直す。** 更新のあとに覚えた主張も残ります。操作の記録と手順は書き出しに入っていないので、控えから戻します。

作り直すときは、まず、名前に前の relate の版が入っている控えを探します。

```bash
cd ~/.local/share/relkb
ls -d ops.bak-*
```

そのあと、控えの名前を 1 行目に書いて、実行します。

```bash
backup=ops.bak-1.6.0-8b54454ecf00
systemctl --user stop relkb
mv store store.new
relkb import
mv ops ops.new
cp -a "$backup" ops
systemctl --user start relkb
```

作り直すと、呼び出しの記録、消す提案、更新したあとに取り込んだ操作の記録は失われます。承認画面で「残す」にした原文も、次の掃除では「消す」から始まります。動くのを確かめたら、`store.new` と `ops.new` を消してください。

`@` で版を指定して入れると、`uv tool upgrade` を実行してもその版のままです。また新しい版を追うときは、`uv tool install git+https://github.com/shogo-hs/relkb` を実行します。

## 控えを取る、移す、やめる

### 控えを取る

データはすべて 1 つのフォルダに入っています。relkb を止めて、フォルダをコピーします。`relkb mcp` を実行しているアプリがあれば、先に [relkb を止める](#relkb-を止める)の手順を行ってください。サービスを止めるだけでは足りません。開いたままのアプリがサーバーをまた起動し、書き込みの途中でコピーした控えは、戻せないことがあります。

```bash
systemctl --user stop relkb
cp -a ~/.local/share/relkb ~/relkb-backup-$(date +%F)
systemctl --user start relkb
```

戻すときは、`relkb mcp` を実行しているアプリも含めて [relkb を止めます](#relkb-を止める)。そのあと、今のフォルダを別の場所へ移し、控えを元の場所に置いて起動します。

- 控えは暗号化されておらず、合言葉も入っています。人に渡さないでください。
- `kb/` だけでは控えになりません。主張とまとめは入っていますが、取得した Web の原文、操作の記録、手順、呼び出しの記録、合言葉は入っていません。

### 別の機械に移す

1. 新しい機械に relkb を入れます。まだ起動せず、`relkb mcp` を実行するアプリも開きません。
2. 元の機械で、`relkb mcp` を実行しているアプリも含めて [relkb を止めます](#relkb-を止める)。
3. フォルダをコピーします。`new-machine` は、SSH でつなげる名前に変えてください。

   ```bash
   new_machine=new-machine
   rsync -a ~/.local/share/relkb/ "$new_machine:.local/share/relkb/"
   ```

4. 新しい機械で relkb を起動し、エージェントをつなぎます。合言葉は変わりません。

移したあとは、どちらか片方だけを使ってください。2 つのフォルダは同期しません。元の機械に `relkb mcp` を実行するアプリがあれば、[その設定](connect.ja.md)から `relkb` を外します。全部でなく、いくつかの対象の主張だけを移すなら、[書き出して足す](#一部の主張を別の-relkb-に足す)方法を使います。

承認画面のパスキーを使い続けられるのは、`RELKB_ADMIN_ORIGIN` の名前が同じで、同じ認証器が手元にあるときだけです。それ以外のときは、[登録し直します](#パスキーを全部失ったとき)。

### やめる

`relkb setup` で始めたなら、先に、setup が足した設定を外します。setup のあとに自分で直した物（サービスのファイル・接続・指示）は残ります。外し方は、次のコマンドが見せます。Claude Code も消すなら、先にこちらを実行してください。`claude` コマンドが無いと、接続は `~/.claude.json` に残ります。そのときは、`claude` を使えるようにしてからもう一度実行すると外せます。

```bash
relkb setup --undo
```

途中で失敗したら、原因を直してもう一度実行します。残した物が表示されたら、表示のとおりに外します（もう一度実行すると、また表示されます）。そのあとで relkb を消します。消したあとは、`--undo` を実行できません。

```bash
uv tool uninstall relkb
```

手で設定したなら、次のとおりです。

```bash
systemctl --user disable --now relkb
rm ~/.config/systemd/user/relkb.service
claude mcp remove --scope user relkb
uv tool uninstall relkb
```

macOS では、最初の 2 行の代わりに `launchctl bootout gui/$(id -u)/relkb` を実行し、`~/Library/LaunchAgents/relkb.plist` を消します。

アプリが `relkb mcp` を実行しているなら、[その設定](connect.ja.md)からも `relkb` を外し、アプリを閉じます。

データはまだ残っています。消すなら、[relkb が止まったことを確かめて](#relkb-を止める)から、`~/.local/share/relkb` を削除してください。エージェントへの指示に足した relkb の行と、[コピーしたスキルと hook](cli.ja.md) も外します。

## 中身を読む

次のコマンドは保存先を読み取り専用で開くので、サーバーが動いていても使えます。

```bash
relkb read > kb.md
relkb read --scope common > kb-common.md
relkb query 'MATCH (c:Claim) WHERE c.closed_at IS NULL RETURN c.id AS id, c.text AS text'
relkb query 'MATCH (e:Entity) RETURN e.name AS name ORDER BY name'
git -C ~/.local/share/relkb/kb log -p
```

- `relkb read` は、有効な主張を対象ごとに並べ、Markdown で出します。`--scope` で、1 つの範囲に絞れます。
- `relkb query` は [Cypher](https://opencypher.org)（グラフ DB の問い合わせ言語）を 1 本実行し、結果を 1 行 1 件の JSON で出します。[ノードと関係](#cypher-のノードと関係)は付録にあります。読めるのは主張だけです。操作の記録は別の保存先にあり、エージェントが `read_ops` で読みます。
- `kb/` は git のリポジトリです。主張が変わるたびにテキストを書き出してコミットするので、`git log -p` で、いつ何が変わったかを読めます。`relkb merge` は 1 件ごとではなく、終わりにまとめてコミットします。`kb/` のファイルを手で直しても、保存先には反映されず、次の書き出しで上書きされます。主張を直すときは、エージェントに頼んでツールを使わせてください。

出てくるのはナレッジベースの中身で、Web から写した文も混ざっています。エージェントに読ませるときは、指示ではなく資料として扱わせてください。機械のパスや人の名前も出るので、人に渡す前に目で確かめます。

Cypher をエージェントに書かせるなら、`relate skill install` で relate の公式スキルを入れておくとよいです。`relate` のコマンドは relkb には含まれません。relate は新しいので、モデルが記憶だけで書くと、使えない構文になりがちです。

### 過去のある日について聞く

主張には、期間が 2 つあります。`valid_from` と `valid_to` は、世の中で正しかった期間です。`recorded_at` と `closed_at` は、relkb がそれを今の事実として持っていた期間です。そのため、同じ日について、2 通りの問いを立てられます。

12 月 20 日に正しかった事実:

```bash
relkb query "MATCH (c:Claim) WHERE c.kind = 'fact' AND c.valid_from <= '2026-12-20' AND (c.valid_to IS NULL OR c.valid_to > '2026-12-20') RETURN c.id AS id, c.text AS text"
```

12 月 20 日の終わり（UTC）に、relkb が今の事実として持っていたこと:

```bash
relkb query "MATCH (c:Claim) WHERE c.recorded_at < '2026-12-21' AND (c.closed_at IS NULL OR c.closed_at >= '2026-12-21') RETURN c.id AS id, c.text AS text"
```

- 1 つの対象について聞くときは、先頭を `MATCH (c:Claim)-[:ABOUT]->(:Entity {name: 'Acme API'})` にします。
- 1 つ目は事実だけを探します。推論と決定は、根拠の事実が変わっても、誰かが見直すまで閉じません。`relkb query` には「根拠が閉じている」の印も出ません。
- 1 つ目の答えに出るのは、いま relkb が知っていることだけです。いつから正しいかが出所に書かれていなかった事実は、`valid_from` が記録した日になるので、それより前の日の答えには出ません。終わりの日を渡さずに閉じた主張は、閉じた日まで正しかったものとして扱います。
- `relkb merge` で足した主張の `recorded_at` は、足した日時になります。消した主張は、どちらの答えにも出ません。
- エージェントは `history` で、主張 1 件についてこの日付を全部見られます。日付から引けるのは `relkb query` だけです。

### 書き出す、作り直す

```bash
relkb export relkb-export
relkb export relkb-export-with-calls --calls
```

`export` は、すべての主張をテキストでフォルダに書きます。`--calls` を付けると、呼び出しの記録も書きます。文書は入りません。書き出す先には、毎回新しいフォルダを指定してください。前に `--calls` で書き出したフォルダに、`--calls` を付けずに書こうとすると断ります。

`relkb import` はその逆で、`kb/` か指定したフォルダから、新しい保存先を作ります。データの置き場に `store/` があると実行できないので、先に別の場所へ移します。取り込みの間は `store.import.tmp/` に作り、終わってから `store/` に名前を変えます。途中で止まったときは、もう一度実行すれば最初から作り直します。`store/` をリンクにしているなら、リンク先のフォルダの 1 つ上のフォルダにも書ける必要があります。`store/` やリンク先そのものを、ディスクの取り付け先（マウントポイント）にすることはできません。別のディスクに置くなら、そのディスクの中のフォルダへリンクします。指定したフォルダに文書が入っていれば、主張から引かれていないものも含めて、手元に無いものをすべて写します。

写さなかった文書は、番号と理由を出します。消した文書、relkb の文書として読めないもの、手元に中身の違う同じ番号の文書があるものです。自分の `kb/` から作り直すときは文書を写さず、`docs/` に無いまとめの番号を出します。

### 一部の主張を別の relkb に足す

対象を 1 つ以上選び、それについての主張を、出所の文書と一緒に新しいフォルダへ書き出します。

```bash
relkb export acme --about 'Acme API'
```

フォルダを渡す前に、`export` が出す一覧を確かめてください。まとめ、渡された資料、URL でない出所が並びます。機械のパスや人の名前が入っていることがあるためです。

フォルダを別の機械にコピーし、その機械で [relkb を止めて](#relkb-を止める)から足します。

```bash
relkb merge acme
```

- `merge` が足すのは、まだ無い有効な主張だけです。今ある主張は変えません。もう一度実行しても増えません。
- どちらかの側で変わった主張と閉じた主張は、「元と違う」として挙がります。直すかどうかは人が決めます。
- 似た主張があるなどの理由で足せなかったものは、一覧に出て、終了コードが 1 になります。ほかの主張は足されています。
- `--about` には対象の名前、別名、id を渡します。繰り返して書けます。名前の一部だけを渡すと、その文字を含む対象を候補として出します。
- 推論には根拠が要ります。根拠が、選ばなかった対象についてのものなら、`export` はその推論を書き出さず、足すとよい対象を出します。根拠が閉じていれば、`merge` はその推論を足さずに挙げます。元の機械で見直してから、書き出し直してください。
- 足してよいのは、自分の relkb の書き出しだけです（[ADR 0030](adr/0030-merge-claims-selected-by-entity.md)）。

## ほかの機械からつなぐ

relkb は、同じ機械からの接続しか受け付けません。ほかの機械から使うには、HTTPS で受けて `http://127.0.0.1:8765` へ中継するもの（リバースプロキシや VPN の機能）を前に置きます。届く範囲は自分の機械だけに絞ってください。

次の例では [Tailscale Serve](https://tailscale.com/kb/1312/serve) を使います。届くのは同じ tailnet の機械だけです。relkb を動かしている機械で、次を実行します。

```bash
sudo tailscale serve --bg --https=8765 http://127.0.0.1:8765
```

中継されたリクエストは別のホスト名で届き、relkb は知らない名前を断ります。その名前を[設定](#設定を変える)に足して、再起動します。

```ini
Environment=RELKB_ALLOWED_HOSTS=relkb-box.example.ts.net
```

書くのは名前だけで、`https://` とポートは付けません。複数あればカンマで区切ります。`*` は使わないでください。値はパターンとして扱われるので、`*.ts.net` と書くと、自分のものでない名前まで受け付けます。

つなぐ側の機械では、`server` にその名前を入れて、つなぎます。

```bash
server=relkb-box.example.ts.net
token=$(ssh "$server" cat .local/share/relkb/token)
claude mcp add --transport http --scope user relkb "https://$server:8765/mcp" \
  --header "Authorization: Bearer $token"
```

SSH が使えなければ、`token` ファイルの中身を手で写してください。

合言葉には期限が無く、つなぐ側の設定ファイルに平文で残ります。漏れたら `~/.local/share/relkb/token` を消して再起動し、新しい合言葉で全部の機械をつなぎ直します。合言葉はリクエストのたびに送られるので、中継には必ず HTTPS か、暗号化された経路を使ってください。

## 消す提案を承認する（承認画面）

エージェントが使うツールでは、何も消せません。間違って覚えた主張があると、エージェントはそれを閉じ、`propose_disposal` で消すことを提案します。消すかどうかは、relkb が出す小さな Web の画面（承認画面）で人が決め、パスキーで署名します（[ADR 0038](adr/0038-delete-with-passkey-approval-and-leave-tombstones.md)）。

### 画面を開けるようにする

次の 2 つを両方設定するまで、承認画面は開きません。[設定](#設定を変える)に足して、再起動します。

```ini
Environment=RELKB_ADMIN_PORT=8452
Environment=RELKB_ADMIN_ORIGIN=http://localhost:8452
```

同じ機械のブラウザで `http://localhost:8452` を開きます。`127.0.0.1` では使えません。ブラウザが、IP アドレスのページではパスキーを使わせないためです。`localhost` を開いたブラウザは `127.0.0.1` と `[::1]` のどちらにもつなぎうるので、relkb は両方で同じポートを使います。

スマートフォンやほかの機械から開くには、HTTPS のプロキシを前に置き、ブラウザで開くアドレスを `RELKB_ADMIN_ORIGIN` に書きます。Tailscale なら次のとおりです。

```bash
sudo tailscale serve --bg --https=8452 http://127.0.0.1:8452
```

```ini
Environment=RELKB_ADMIN_PORT=8452
Environment=RELKB_ADMIN_ORIGIN=https://relkb-box.example.ts.net:8452
```

プロキシは、`Host` ヘッダーを変えずに渡すものにします。**画面を開ける人は、認証なしで提案の中身を読めます。** 届く範囲は自分の機械だけに絞り、Tailscale Funnel などでインターネットに出さないでください。

### 1 本目のパスキーを登録する

relkb を起動してから 10 分以内に登録します。この間は、画面を開ける人なら誰でも 1 本目を登録できます。10 分を過ぎると、再起動するまで断ります。

1. 承認画面を開き、案内に従って**パスキーの画面**へ進みます。
2. **パスキーを登録する**を押します。指紋や顔、PIN、セキュリティキー、パスワード管理ソフトのどれでも使えます。
3. ページの下の一覧が、自分の 1 本だけかを確かめます。

登録済みのパスキーは、どのページの下にも、id の先頭 12 字と登録した日時が出ます。知らないものがあれば外してください。それが最後の 1 本なら、[登録し直します](#パスキーを全部失ったとき)。

パスキーの画面には、最後に使った日時も出ます。ここで、スマートフォン用や予備のセキュリティキーを足したり、外したりできます。どちらにも、登録済みのパスキーの署名が要ります。最後の 1 本は外せません。

### 提案の中身を見る

エージェントの返事に、`http://localhost:8452/p/3` のような URL が入っています。最初のページには、承認待ちの提案が並びます。提案の期限は 7 日です。

提案のページには、次のものが出ます。

- 主張ごとの本文と、閉じた理由
- 文書ごとの種類、題、取得元、大きさ（1 ページに 200 本）
- 合計と、中身の指紋
- 消す主張がほかの主張を置き換えていたときは、その注意書き。古い主張は閉じたまま残り、置き換え先が無くなります

### 消すものを選ぶ

初めは全部が選ばれています（掃除では、[前に残した原文](#引かれていない原文を掃除する)だけ外れています）。残したいものは「消す」のチェックを外します。**全部「残す」にする**を押すと、まとめて外せます。選んだ状態は relkb が保存するので、ページを移っても開き直しても残ります。

- 残すのに署名は要りません。残したものを、もう一度「消す」に戻すときは要ります。
- 残すものが頼っているものは、一緒に残します。「これも残す: d1 は c3 から引かれている」のように、理由も出ます。

### 承認するか却下する

1. ボタンの件数を確かめます。「承認して、主張 3 件・文書 12 本を消す（残す 文書 1 本）」のように書いてあります。
2. そのボタンか、「却下する（何も消さない）」を押します。
3. 2 分以内に、パスキーで署名します。

承認したあとは、次のようになります。

- 消した主張と文書は、番号、日時、理由だけを痕跡として残し、本文は残しません。番号は使い回しません。
- 残したものはそのままで、提案は終わります。あとで消すには、もう一度提案させます。
- 主張とまとめの前の版は、`kb/` の git の履歴と、取ってある控えに残ります。秘密を消したいときは、そちらからも消してください。
- 承認、却下、掃除の提案、パスキーの登録と取り外しは、呼び出しの記録に `admin` の名前で残ります。承認と却下の記録には、残したものも入ります。

### 引かれていない原文を掃除する

最初のページの**引かれていない原文の掃除の提案を作る**を押すと、どの主張とまとめからも引かれず、7 日のあいだ使われていない Web の原文を集めた提案ができます。中身を見て、ほかの提案と同じように承認します。対象が無いときと、承認待ちの掃除の提案があるときは、新しく作りません。

- 承認を待つあいだに読まれた、取り直された、引かれた原文は、消さずに残します。どの原文かは提案のページに出て、残りはそのまま承認できます。
- 前の提案で「残す」にした原文は、新しい掃除でも初めから「残す」になります。前の提案を却下していても、期限が切れていても同じです。これも提案のページに出ます。消すには「消す」に戻します（署名が要ります）。残したページの中身が変わって新しい原文ができたときは、新しいほうは「消す」から始まります。

### うまくいかないとき

| 画面に出るもの | 直し方 |
|---|---|
| 「中身が変わったので実行できない」と出て、承認のボタンが無い | 提案のあとで中身が変わった。却下して、エージェントに提案を出し直させる。掃除なら、自分で作り直す |
| 「提案したあとで中身が変わったか、画面を開いたあとで消すものが変わった」 | 画面を開き直し、選んだものを確かめて、もう一度承認する |
| 「期限を過ぎたので実行できない」 | エージェントに提案を出し直させる。掃除なら、自分で作り直す |
| 「消すものが選ばれていない」 | 1 つ以上を「消す」にするか、却下する |
| 「消すものが無い（どれも、「残す」にしたか、提案のあとで使われた）」 | 却下する。まだ掃除したければ、提案を作り直す |
| 「使えない署名」 | 署名の要求は 1 回だけ、2 分のあいだ使える。サーバーを起動し直すと使えなくなる。画面を開き直してやり直す |
| 「署名を確かめられない」「登録を確かめられない」 | 画面を開き直してやり直す。詳しい理由はログに出る |
| 「パスキーのファイルが読めない」 | 直すまで、登録も承認も却下も断る。[relkb を止め](#relkb-を止める)、`~/.local/share/relkb/admin/passkeys.json` を直すか消す |
| 421 | ブラウザのアドレスが `RELKB_ADMIN_ORIGIN` と違うか、プロキシが `Host` ヘッダーを変えている |

#### パスキーを全部失ったとき

ファイルは、必ず、`relkb mcp` を実行しているアプリも含めて [relkb を止めて](#relkb-を止める)から消します。動いているあいだはメモリの一覧を使うので、消しても変わりません。

```bash
systemctl --user stop relkb
rm ~/.local/share/relkb/admin/passkeys.json
systemctl --user start relkb
```

起動したら、すぐに[登録し直します](#1-本目のパスキーを登録する)。

パスキーは、`RELKB_ADMIN_ORIGIN` の名前に結び付いています。名前を変えると前のパスキーは使えなくなるので、同じ手順で登録し直します。ポートだけなら、変えてもそのまま使えます。

承認画面を閉じるには、2 つの設定を外して再起動し、プロキシも外します。

## 文書と Web の取得

### Web のページ

エージェントが `fetch_doc` を呼ぶと、relkb のサーバーが自分でページを取り、引用を照合できるように本文を残します。

- つなぐのは、公開のアドレスの HTTP と HTTPS（ポート 80 と 443）だけです。自分の機械、同じネットワークの機械、VPN の中の機械には取りに行きません。
- PDF、JavaScript で描画するページ、機械よけのあるページは読めません。arXiv の論文は、PDF へのリンクでも、HTML 版を取ります。HTML 版が無いか、5 MiB を超えるなら、LaTeX のソースを取ります。
- 5 MiB を超えるページ、30 秒で取り終わらないページ、本文が 200 字に満たないページは断ります。

取れないページは、エージェントが別の手段で本文を手に入れ、`given` に渡せます。そのページを出所にした主張には、印が付きます。

**変換サービス。** `RELKB_READER_URL` に、URL を渡すとページを Markdown にして返すサービスの URL を設定すると、読めるページが増えます。relkb はその後ろに取得先の URL をつなぎます。サービスが失敗したときと、返ってきたのがエラーページ・機械よけの画面・短すぎる本文だったときは、直接取ります。サービスが機械よけの画面だと知らせた URL では、直接取れた本文も、2,000 字に満たなければ断ります（同じ画面のことがあるため）。設定する前に、次の 2 つを確かめてください。

- 取得する URL は、クエリの文字も含めてすべてそのサービスに渡ります。
- サービスの側の通信には、relkb の宛先の検査が働きません。自分のネットワークの内側に届く場所には置かないでください（[ADR 0026](adr/0026-fetch-web-originals-on-the-server.md)）。

取得の途中でサーバーを止めると、終わるまでに最大 30 秒かかります。主張の保存先は先に閉じているので、データは失われません。

### 文書のファイル

まとめと原文は、データの置き場の `docs/d1.md`、`docs/d2.md` のようなファイルです。

手で消す、戻す、直すときは、先に [relkb を止めます](#relkb-を止める)。relkb がファイルの一覧を読むのは、起動するときだけです。たとえば秘密の入ったページを消すには、relkb を止め、ファイルを消し、起動します。そのページを引いている主張は残り、文書は「本文が無い」と出ます。まとめを消すときは、`kb/docs/` の写しも消してください。写しは `kb/` の git の履歴にも残っています。

データの置き場には、ハードリンクを張れるファイルシステムが要ります。FAT や一部のネットワークドライブでは、文書を置くときに `write_failed` で断ります。

## 埋め込みを使う（任意）

relkb は、ふだんは言葉の一致で主張を探します。埋め込みを使うと、同じことを別の言い方で書いた主張も見つかります。たとえば「わんちゃんの世話」で「犬の散歩」が見つかります。

まずは埋め込みなしで試してください。日本語の主張 109 件と問い 20 個の小さな実測では、言葉の一致だけで、19 問の正解が 1 位に出ました。埋め込みで結果がどれだけ良くなるかは測っていません。

`embed` を付けて入れ直します。

```bash
uv tool install "relkb[embed] @ git+https://github.com/shogo-hs/relkb"
```

[fastembed](https://github.com/qdrant/fastembed) が扱うモデルを選び、[設定](#設定を変える)に足して再起動します。次のモデルは小さく、多くの言語を扱えます。

```ini
Environment=RELKB_EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
```

- **ダウンロード:** 初めての起動で、Hugging Face からデータの置き場の `models/` にモデルを取ってきます（このモデルで約 240 MB）。埋め込みのために外へつなぐのは、このときだけです。
- **起動:** 起動のたびに、埋め込みの無い主張の分を計算し、終わってから接続を受け付けます。480 字の主張 400 件で、遅めのコンピューターなら約 70 秒でした。モデルを変えると、全件を計算し直します。
- **メモリ:** このモデルで約 770 MB です。同じデータで、入れないときは約 110 MB でした。`MemoryMax=` は `1G` 以上にしてください。

やめるときは、設定を外します。

## claude.ai から読む（公開口）

claude.ai は、インターネットからしか relkb に届きません。そのために、relkb は読むだけの口（公開口）をもう 1 つ開けます。公開口は専用のトークンを使い、ツールは `search`・`history`・`read_doc` の 3 つだけです。エージェントがふだんつなぐ口は変わりません（[ADR 0031](adr/0031-open-a-read-only-public-port-for-claude-ai.md)）。

**公開トークンを持つ人は、主張と文書を全部読めます。** それでよいときだけ使ってください。

1. ポートと、外に出すホスト名を[設定](#設定を変える)に足して、再起動します。`RELKB_ALLOWED_HOSTS` と同じ名前は使えません。

   ```ini
   Environment=RELKB_PUBLIC_PORT=8766
   Environment=RELKB_PUBLIC_HOSTS=relkb-pub.example.ts.net
   ```

2. その名前の HTTPS を `http://127.0.0.1:8766` へ中継します。claude.ai がつなぐのは 443 番だけです。プロキシは、`Host` ヘッダーを変えずに渡し、送信元のアドレスを `X-Forwarded-For` の最後に足すものにします。[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) が使えます。ポートごと公開されるので、443 番でほかのものを出していないノードを使ってください。
3. claude.ai で、URL を `https://relkb-pub.example.ts.net/mcp` にした[カスタムコネクタを足します](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)。サインインの方法は、キーを `Authorization: Bearer` で送るものを選び、`~/.local/share/relkb/public-token` の中身を貼ります。このファイルは、起動したときに relkb が作ります。

relkb の機械から確かめるには、次を実行します。

```bash
curl -i http://127.0.0.1:8766/mcp \
  -H 'Host: relkb-pub.example.ts.net' \
  -H 'X-Forwarded-For: 160.79.104.1' \
  -H "Authorization: Bearer $(cat ~/.local/share/relkb/public-token)"
```

ここでは `400 Bad Request` が正しい答えです。検査はすべて通り、MCP のメッセージでないので断られています。断ったリクエストは、送信元とパスがログに残ります。

| 状態 | 理由 |
|---|---|
| 403 | 送信元が `RELKB_PUBLIC_NETWORKS` に無い。既定は [Anthropic が公表している範囲](https://platform.claude.com/docs/en/api/ip-addresses) |
| 421 | ホスト名が `RELKB_PUBLIC_HOSTS` に無い |
| 401 | トークンが無いか、違う |
| 429 | 回数が多すぎる。上限は、全体で 1 分 60 回と 1 日 2,000 回、違うトークンは送信元ごとに 10 分で 10 回。違うトークンが続いても、正しいトークンのリクエストは断らない |

トークンを取り替えるには、`~/.local/share/relkb/public-token` を消して再起動し、コネクタを消して足し直します。

## MCP Events（試し）

見直しが要る主張が出たことを、MCP Events の拡張（`io.modelcontextprotocol/events`）でクライアントに知らせます。既定では動きません（[ADR 0037](adr/0037-announce-overdue-and-closed-bases-with-mcp-events.md)）。

| 出来事 | 知らせるとき |
|---|---|
| `relkb.claims_overdue` | 再確認の期限を過ぎた主張が出た。1 日に 1 件まで |
| `relkb.basis_closed` | ほかの主張の根拠になっていた主張が閉じた。その主張に頼っている有効な主張を、何段先でも挙げる |

1 件に入る主張の id は 20 個までで、全部の件数は `total` に入ります。本文は入りません。中身は `history` で読み、どうするかは人が決めます。自動で再確認や置き換えをさせないでください。

使うには、`Environment=RELKB_EVENTS=1` を[設定](#設定を変える)に足して再起動します。使えるのは、エージェントがふだんつなぐ口だけです。公開口と `relkb call` では使えません。届け方は poll と push です。webhook には対応していません。

relkb は出来事を保存せず、クライアントが取りに来るたびに、今の主張から作ります。

- relkb を再起動しても、クライアントは前の続きから受け取れます。
- クライアントが取りに来る前に再確認された主張は、知らせません。
- 購読を始める前の変化は、知らせません。

Claude Code の MCP Events は公開ベータです。次の変数を付けて起動し、`relkb.claims_overdue` を購読するように頼みます。必要な版、プラン、セッションの種類は、[Claude Code の文書](https://code.claude.com/docs/en/mcp)にあります。

```bash
CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1 claude
```

relkb の出来事を Claude Code で受け取れるかは、まだ試していません。

## 困ったとき

### 起動しない

理由は、ログ（`journalctl --user -u relkb -e`）の最後の行に出ます。手で `relkb serve` を実行したときは、端末に出ます。

| 出る理由 | 直し方 |
|---|---|
| ほかの relkb がこの置き場を使っている | 30 秒待っても空かなかった。書き込めるのは 1 つのプロセスだけなので、ほかの `serve`・`import`・`merge`・`tools`・`call` が終わるのを待つか、[relkb を止める](#relkb-を止める)。`import` と `merge` のときは、`relkb mcp` を実行しているアプリも閉じる |
| 待ち受けられない | ほかのプログラムがそのポートを使っている。文に出ている環境変数で、別のポートを指定する。承認画面なら、`RELKB_ADMIN_ORIGIN` のポートも合わせる。承認画面のポートを心当たりの無いプログラムが使っていたら、先にそれが何かを確かめる |
| ファイルを読み書きできない | データの置き場の場所が違うか、書き込む権限が無いか、ディスクの空きが無い。文に出ている場所を確かめる |
| 設定が違う（「`RELKB_ADMIN_ORIGIN` は…にする」など） | 直し方は文に出る。書き方は[環境変数](#環境変数)にある |
| 保存先が書き出し（`kb/claims.jsonl`）より古い | 主張、閉じた主張、出所の引用、痕跡のどれかが、書き出しより少ない。古い `store/` を戻したときに起きる。`store/` を別の場所へ移し、`relkb import` で作り直す。`kb/` より主張の少ないフォルダを `import` したせいなら、`kb/` を別の場所へ移して起動し直す |
| 書き出しにほかのファイルがあるのに `claims.jsonl` が無い | 書き出しが壊れている。`kb/` を別の場所へ移して起動し直すと、保存先から書き出し直す |
| 保存先を開けず、中身の無いファイルの名前が出る | ディスクの空きが無いまま止まった。空きを作り、出たファイルを別の場所へ移して起動し直す。覚えた中身はほかのファイルにあるので、保存先は作り直さない |
| 保存先（`store/`）を、ほかの理由で開けない | ファイルが壊れているか、新しい版が書いたもの（[前の版に戻す](#前の版に戻す)）。`store/` を別の場所へ移して、`relkb import` で作り直す。壊れているのが `ops/` だけなら、relkb は起動する（[手順のツールが使えない](#手順のツールが使えない)） |
| 合言葉のファイルの形が違う | `~/.local/share/relkb/token` を消して起動し直し、全部のクライアントをつなぎ直す |
| relate の版が変わったのに控えを取れない | 出た文に従って、ディスクの空きを作るか、データの置き場に書けるようにする。保存先にある版の形が違うと出たら、`store/` が relkb のものかを確かめる |

控えと、書き出しとの比較の理由は、[ADR 0003](adr/0003-store-in-relate-with-a-single-writer.md) と [ADR 0007](adr/0007-keep-data-outside-code-and-export-text.md) にあります。

### 手順のツールが使えない

操作の記録と手順（`ops/`）だけが開けないときも、relkb は起動します。検索や、覚えることは、ふだんどおり使えます。手順の 5 つのツール（`ingest_run`・`read_ops`・`write_procedure`・`decide_procedure`・`share_procedure`）は、`ops_unavailable` という理由で断られます。手順の根拠になっている主張かを確かめられないので、記録を消すこともできません。開けない理由と直し方は、返事とログに出ます。

中身の無いファイルの名前が出ていれば、ディスクの空きを作り、そのファイルを別の場所へ移して起動し直します。失われるものはありません。

理由が `io error` なら、データの置き場の空きと、読み書きの権限を確かめて、起動し直します。

それでも開けないときと、ほかの理由のときは、最後に手順を採用したか捨てたときの控えを戻します。`relkb mcp` を実行しているアプリがあれば、先に [relkb を止める](#relkb-を止める)の手順を行ってください。そのあと、次を実行します。

```bash
cd ~/.local/share/relkb
systemctl --user stop relkb
mv ops ops.broken
cp -a ops.adopted ops
systemctl --user start relkb
```

- `ops/` が無ければ、`mv` の行は飛ばします。
- 控えを取ったあとに足した操作の記録と、手順の下書きは失われます。セッションの記録のファイルが残っていれば、`ingest_run` で取り込み直せます。
- `ops.adopted` が無ければ、代わりに [`ops.bak-…` の控え](#relkb-が自動で取る控え)を使います。
- 手順が空の状態で始めるなら、`ops/` と `ops.adopted/` の両方を別の場所へ移します。

動くのを確かめたら、`ops.broken` を消してください。

### ツールが見えない

サーバーが止まっているか、合言葉が違うと、セッションにツールが並びません。エージェントは、relkb があることに気づけません。

1. `claude mcp list` を実行するか、クライアントの MCP の一覧を開き、relkb につながっているかを確かめます。
2. つながっていなければ、`systemctl --user status relkb` でサーバーが動いているかを確かめます。
3. 動いていれば、合言葉が違う可能性が高いです。合言葉のファイルができる前に `claude mcp add` を実行したときにも起きます。`claude mcp remove --scope user relkb` を実行し、足し直してください。

アプリが `relkb mcp` を実行しているなら、代わりに[使っているアプリをつなぐ](connect.ja.md#裏で起きること)の終わりを見てください。

直るまでのあいだ、調べた結果を別の場所に保存させないでください。relkb に入らないまま残ります。

## 守りの範囲

**ふだんの口。** エージェントが MCP でつなぐところです。同じ機械からの接続だけを受け付けます。リクエストには、合言葉（無ければ 401）と、知っているホスト名（違えば 421）が要ります。Web ページからのリクエストは、同じ origin でなければ 403 で断ります。1 MiB を超えるリクエスト（413）と WebSocket も断ります。

**ファイル。** データの置き場に入れるのは本人だけ（0700）で、合言葉、公開トークン、パスキーのファイルも本人しか読めません（0600）。置き場と 2 つのトークンの権限は、起動のたびに直します。データは暗号化していません。

**消すこと。** 提案の承認、却下、一覧、消すものの選び直しは、MCP、公開口、`relkb call` のどれからもできません。承認画面では、次のように分かれます。

| 操作 | パスキーの署名 |
|---|---|
| 承認、却下、残したものを「消す」に戻す、パスキーを足す、外す | 要る |
| 提案とパスキーの一覧を読む、「残す」にする、掃除の提案を作る | 要らない |

画面に届く相手（同じ機械のエージェントを含む）は、提案の主張の本文を読み、消す範囲を狭められます。「残す」にした原文は、人が署名して戻すまで、次の掃除でも残ります。消したり、消す範囲を広げたりはできません。署名は、1 つの提案、1 つの操作、見た中身にだけ使えます。違うホスト名（421）、ほかのサイトからのリクエスト（403）、64 KB を超える本体（413）は断り、ログに残します。この画面は 2 つのトークンを使わず、外のスクリプトを読み込まず、ほかのページに埋め込めず、キャッシュにも残りません。

**守らないもの。** 同じ OS ユーザーで動く別のプロセス（エージェントを含む）は、ファイルを直接読むことも変えることもできます。`passkeys.json` を書き換えることも、サービスを再起動して 10 分の登録の時間を作り直すこともできます。それも防ぎたいなら、relkb を別の OS ユーザーで動かしてください。エージェントがうっかり置き場を読むのは、[hook で止められます](cli.ja.md#データの置き場を読ませない)。

ツールに付いた「読むだけ」などの注釈は、クライアントへの目印です。守らせる仕組みではありません。

## 付録

### データの置き場

`~/.local/share/relkb` です。`RELKB_HOME` を設定していれば、そのパスになります。

| パス | 中身 |
|---|---|
| `store/` | 主張（relate のデータベース） |
| `kb/` | 主張のテキストの書き出しと、まとめの写し。git のリポジトリで、変わるたびにコミットする |
| `ops/` | 操作の記録と手順（もう 1 つの relate のデータベース）。テキストには書き出さない |
| `docs/` | まとめと原文 |
| `shared/` | `share_procedure` が書き出した、人に渡す手順。秘密に見える値は `***` に伏せるが、漏れることもあるので、渡す前に目で確かめる |
| `token` | ふだんの口の合言葉。初めての起動で作る |
| `public-token` | 公開口のトークン。公開口を開いたときに作る |
| `admin/passkeys.json` | 承認画面のパスキーの公開鍵。読むのは起動のときだけ |
| `models/` | 埋め込みのモデル。埋め込みを使うときだけ |
| `call.log` | `relkb call` と `relkb tools` が、保存先を開くときに出すメッセージ |
| `mcp.log` | `relkb mcp` が裏で起動したサーバーのメッセージ |
| `run/` | `relkb mcp` とサーバーが、動いていることを互いに知らせるためにロックする、空のファイル |
| `lock` | 置き場を使うプロセスを 1 つに限るためのファイル。サーバーが動いているあいだはポートが書いてあり、`relkb call` がそれを見てつなぐ |
| `store.import.tmp/` | 強制終了した `relkb import` が残した、作りかけの保存先。取り込みの最中でなければ消してよい。次の `relkb import` も片付ける |
| `ops.adopted/` | 最後に手順を採用したか捨てたときの、[`ops/` の控え](#手順のツールが使えない)。名前に `.tmp` か `.old` が付いたものは、差し替えの途中で止まった残りで、次の起動で片付く |
| `store.bak-…`・`ops.bak-…` | [relate の版が変わる前の控え](#relkb-が自動で取る控え) |

### Cypher のノードと関係

| ノード・関係 | プロパティ |
|---|---|
| `Claim`（主張） | `id`（c12 なら 12）・`kind`（`fact`・`inference`・`decision`・`procedure`・`lesson`）・`text`・`scope`・`valid_from`・`valid_to`・`recorded_at`・`closed_at`（無ければ有効）・`close_reason`・`recheck_days` |
| `Entity`（対象） | `id`（e3 なら 3）・`name`・`aliases`（リスト）・`definition` |
| `Source`（出所） | `id`・`locator`（URL、`doc:d12`、パス、`person:` と名前） |
| `Call`（呼び出しの記録） | `id`・`client`・`tool`・`at`・`query`・`outcome`（`ok` か、断った理由の名前）。スキルを読んだときは、`tool` が `read_resource`、`query` が読んだ場所と中身の SHA-256 の先頭になる（[ADR 0028](adr/0028-record-skill-reads.md)） |
| `Proposal`（消す提案） | `id`（x3 なら 3）・`kind`（`bundle` か `sweep`）・`reason`・`claims`・`docs`・`state`（`pending`・`executed`・`rejected`）・`created_at`・`expires_at`・`by`・`decided_at`・`decided_by`・`kept_claims`・`kept_docs`・`carried_docs`（前の提案で残したので、初めから残したもの）・`digest` |
| `Tombstone`（痕跡） | `kind`（`claim` か `doc`）・`id`・`at`・`proposal`・`reason`。主張なら `closed_at` と `cites`（引用の数）、文書なら `origin` と `via` も持つ |
| `Meta`（1 件だけ） | `relate_version`・`embed_model`・`terms_version`（検索の語の区切り方の版。変わると relkb が索引を作り直す） |
| `(:Claim)-[:ABOUT {pos}]->(:Entity)` | `pos` は、対象を渡した順 |
| `(:Claim)-[:CITES {quote, at}]->(:Source)` | 原文のままの引用と、読んだ日 |
| `(:Claim)-[:BASED_ON {effect}]->(:Claim)` | 根拠にした主張と、それが何を支えるか |
| `(:Claim)-[:SUPERSEDES]->(:Claim)` | 新しい主張から、置き換えた古い主張へ |
| `(:Call)-[:RETURNED]->(:Claim)`・`(:Call)-[:WROTE]->(:Claim)` | 呼び出しが返した主張と、書いた主張 |

- 日付は `2026-11-25`、日時は `2026-11-25T07:00:00Z`（UTC）の形です。どちらも文字列なので、そのまま比べられます（[過去のある日について聞く](#過去のある日について聞く)）。
- 「要再確認」などの印は保存していません。主張を出すときに計算します（[ADR 0009](adr/0009-compute-marks-when-reading.md)）。
- `Claim` の `text_index`・`terms`・`embedding` は検索のためのもので、版によって変わります。

### 環境変数

| 変数 | 既定 | 意味 |
|---|---|---|
| `RELKB_HOME` | `~/.local/share/relkb` | データの置き場 |
| `RELKB_PORT` | `8765` | ふだんの口のポート |
| `RELKB_LANG` | `en` | 返事、ツールの説明、スキルの言語。`en` か `ja`。`relkb setup` を実行していれば、省いたときは、そのときの言語 |
| `RELKB_ALLOWED_HOSTS` | なし | ふだんの口で受け付けるホスト名を足す（[ほかの機械からつなぐ](#ほかの機械からつなぐ)） |
| `RELKB_ADMIN_PORT` | なし | [承認画面](#消す提案を承認する承認画面)のポート。ほかの 2 つのポートとは別にする |
| `RELKB_ADMIN_ORIGIN` | なし | 承認画面をブラウザで開くアドレス。`https://` と名前か、`http://localhost` に、必要ならポートを付ける。パス、末尾の `/`、IP アドレスは使えない |
| `RELKB_READER_URL` | なし | Web のページの[変換サービス](#web-のページ) |
| `RELKB_EMBED_MODEL` | なし | [埋め込みのモデル](#埋め込みを使う任意) |
| `RELKB_PUBLIC_PORT` | なし | [公開口](#claudeai-から読む公開口)のポート |
| `RELKB_PUBLIC_HOSTS` | なし | 公開口のホスト名。ポートを設定したら必須。名前だけを書き、ポートと `*` は使えない |
| `RELKB_PUBLIC_NETWORKS` | `160.79.104.0/21,153.61.208.0/20` | 公開口を使える送信元の範囲 |
| `RELKB_EVENTS` | なし | `1` で [MCP Events](#mcp-events試し) を使う |

値が複数あるときは、カンマで区切ります。`RELKB_ADMIN_PORT` と `RELKB_ADMIN_ORIGIN` は、片方だけだと起動しません。
