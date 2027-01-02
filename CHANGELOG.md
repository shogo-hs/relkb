# Changelog

What changes for people who use relkb, by version. How versions are numbered is in [ADR 0034](docs/adr/0034-version-relkb-and-release-on-every-deploy.md) (in Japanese).

Entries before 0.5.0 are in Japanese. Numbers such as #97 in them refer to the private repository where relkb was developed until 0.5.0.

## 0.5.11 - 2027-01-02

You do not need to change anything when you update from 0.5.10. The storage format is the same, and calls to the tools that worked before still work.

**To get the new instructions for your agent:** updating does not change the ones you already have. If you started with `relkb setup`, follow the steps in [Update](docs/operations.md#update). If you pasted them yourself, paste the [three items](docs/operations.md#set-it-up-by-hand) again.

### Changed

- The instructions that tell your agent when to use relkb now also ask it to save its own recommendation, linked to the facts behind it. A later session can then tell you what was concluded and why, not only the facts. In our tests with a smaller model, the recommendation was saved 18 times out of 18, up from 2 out of 18 (one topic, in English and Japanese).
- `relkb merge` is about three times faster when it adds many claims to a large knowledge base (from 3 min 37 s to 1 min 1 s for 420 claims, one run each).

### Fixed

- Many `relkb call` commands run at the same time no longer fail after 30 seconds while the line is still moving. They give up only if the same relkb keeps the data folder for 30 seconds.
- When a question is too long and only its first words are used, the list of recent claims and the list of decisions that need review now say so, as the ordinary search already did.

## 0.5.10 - 2027-01-01

Unless the note about Japanese below applies to you, you do not need to change anything when you update from 0.5.9. The storage format is the same, and calls to the tools that worked before still work. This is the first version prepared for PyPI and the MCP Registry.

**If you use relkb in Japanese without setting `RELKB_LANG`:** messages are now in English by default. Before you update, set `RELKB_LANG=ja` for both the server and your shell. If you started with `relkb setup`, you do not need to: relkb keeps the language you ran it with.<br>
**言語の設定をせずに日本語で使っていた人へ:** 返事・画面・コマンドの文は、既定で英語になります。英語のままだと、エージェントが書く主張も英語になることがあります。日本語で使い続けるには、更新の前に、サーバーとシェルの両方に `RELKB_LANG=ja` を設定してください。`relkb setup` で始めた人は、そのときの言語のままなので、何もしなくてかまいません。

- サーバー（Linux）: `~/.config/systemd/user/relkb.service` の `[Service]` の下に `Environment=RELKB_LANG=ja` を足し、`systemctl --user daemon-reload` を実行します。更新したあとの再起動で効きます。macOS は、[設定を変える](docs/operations.ja.md#設定を変える)のとおりです。
- シェル: `~/.bashrc` などのシェルの設定ファイルに `export RELKB_LANG=ja` を足し、端末を開き直します。
- `relkb skills` でスキルをコピーしているなら、そのあとでもう一度コピーします。

### New

- Your agent can list everything it saved in a period, newest first, with the number of claims on each topic. Ask for "an overview of what I saved recently" or "all recent decisions" and nothing is left out of the list; before, search returned only what happened to match. In `search`, this is `since` and `until`. A request without a period, such as "all decisions about relkb", still uses the ordinary search.
- Your agent can list every decision that needs review in one call, with the fact that changed and the current one, followed by the decisions with no linked reason, where relkb cannot tell. In `search`, this is `needs_review`.
- MCP clients that can run a local command can connect with `relkb mcp`. There is no service to register and no token to copy. It was tested with Claude Code and Codex on Linux; the settings for Cursor, VS Code, and Claude Desktop follow their documentation.
- If only the store of operation records and procedures is damaged, searching and remembering keep working, and the procedures you adopted can be restored from an automatic copy.

### Changed

- Replies, pages, tool descriptions, skills, and command output are in English unless you set `RELKB_LANG=ja` (ADR 0041). You no longer need `RELKB_LANG=en`; leaving it set does no harm.
- Every `relkb` command now uses the language you ran `relkb setup` with, unless `RELKB_LANG` is set. Before, only the server and `relkb setup` itself did.
- The README on the first page is now in English. The Japanese one moved to [README.ja.md](README.ja.md).
- With a running server, storing a claim takes less than half the CPU time (from 860 to 376 ms with about 6,700 claims), so other agents wait less. `relkb merge` is about three times faster on a large knowledge base (45 to 14 seconds for 40 claims, one run each), and it now makes one commit in `kb/` instead of one for each claim.
- When your agent moves existing notes into relkb, smaller models now link more decisions to the facts they were made for, so those decisions are marked for review when a fact changes.

### Fixed

- Moving relkb to another machine by following the documentation no longer wipes what that machine had already stored. The copy stops if a data folder is there, and [the steps](docs/operations.md) show how to keep both.
- `relkb import` can rebuild large knowledge bases, and can be run again if it stops partway.
- Agents can store a new claim even when more than 20 existing claims are worded like it.
- Code samples on web pages that relkb fetches keep their indentation. Pages you already fetched change only when you fetch them again with `refresh`.
- `relkb call` and `relkb tools` no longer time out when you run them while the server is starting.
- `relkb setup` and `relkb setup --undo` no longer stop because of an empty settings folder, and `--undo` keeps telling you what is left until everything is removed.
- `relkb merge` names the claim that stopped it, even if many similar claims were already known to be distinct.

## 0.5.9 - 2026-12-31

You do not need to change anything when you update from 0.5.8. The storage format and the tools' names and arguments are the same. If you already set relkb up by hand, keep that setup: `relkb setup` is only for first-time use.

### New

- `relkb setup` gets a new user started with one command. It runs the server in the background with systemd or launchd. If you have Claude Code, it also connects Claude Code and adds instructions on when to use relkb to `~/.claude/CLAUDE.md`. For other MCP clients, it shows the URL to set and the file that holds the access token. It shows every change and asks before it makes any. If it finds relkb settings that you made yourself, it stops without changing anything. It has not been tried on a real Mac yet.
- `relkb setup --undo` removes the settings that setup added and keeps your data. Settings that you edited after setup stay, and it shows how to remove them. If it stops partway, or cannot find the `claude` command, run it again to remove the rest.

### Changed

- `relkb call` and `relkb tools` are faster while a relkb server is running on the same data folder. On a slow computer with an empty data folder, a `search` went from about 3.1 to 0.65 seconds. Without a server, they take as long as before.
- With a running server and many claims, writing and searching use less CPU time. With about 6,700 claims on a slow computer, `remember` went from about 2.0 to 1.1 seconds and `search` from about 0.53 to 0.27 seconds. The replies are the same. With few claims, or without a server, expect little difference.
- The description of `based_on` in `remember` now tells agents to link a decision to the fact it was made because of, so that the decision is listed for review when that fact changes. In our tests, a smaller model linked far more of its decisions (18 of 20 instead of 1 of 20 in Japanese, 14 of 16 instead of 0 of 16 in English). A larger model linked 7 of 8 before and after.
- The description of `recheck_days` in `remember`, and the error when a fact leaves it out, now suggest 3650 days for facts that will not change later, such as how a specific version behaves or a finished measurement. Agents used to give these 180 days or less, so they were marked `recheck due` for no reason. Claims you already have keep their interval.
- `relkb tools` now tells agents to write the JSON directly in the command and not to copy the skills themselves. Before, agents often stopped at Claude Code's permission prompt even when you had allowed relkb.
- [Use relkb from the command line](docs/cli.md#let-your-agent-run-relkb-without-asking) now has the settings that let Claude Code run relkb without asking, and that let Codex use relkb inside its sandbox.
- The first page of the README, which is in Japanese, now tells English speakers to set `RELKB_LANG=en`. The English README explains why: without it, your agent may write its claims in Japanese too. It also shows how to switch to English if you ran setup without it.

### Fixed

- When an agent's sandbox blocks writing to the data folder, `relkb call` and `relkb tools` now say what to allow, and tell the agent not to switch to another data folder. They used to show only an error such as `Read-only file system`.
- When a sandbox blocks the connection to a running server, `relkb call` and `relkb tools` now say so right away. They used to wait 30 seconds and then say that another relkb was using the data folder.

## 0.5.8 - 2026-12-30

### Fixed

- A git commit that is stopped for taking too long no longer leaves a lock behind that makes every later commit in `kb/` fail.

## 0.5.7 - 2026-12-25

### Changed

- The skill `recording-operations` changed. It now tells the agent to suggest turning a step into a skill or a hook with the kind, the reason, the expected benefit, and the effort, and to note in the step when you decline. If you copied the skills with `relkb skills`, copy them again.
- `read_ops` with `view=repeats` now shows which procedures have each step, and covers only adopted procedures, without the steps that failed or were not needed.

### Fixed

- `read_ops` with `view=repeats` now counts the runs that went through a step. It used to count procedures, so the steps of an adopted procedure never became candidates, however often you used it.

## 0.5.6 - 2026-12-24

### Fixed

- Originals of papers that a note mentions only by arXiv number, such as `2401.00001` or `arXiv:2401.00001v2`, are no longer offered for cleanup as unused.
- The same goes for originals whose URL or arXiv number appears only in the title of a note, or in a source that is not itself a URL, such as `command:curl https://example.com/a` or `arXiv:2401.00001`. `propose_disposal` also refuses these originals while the note or the claim stays.
- `read_ops` with `view=steps` and `q` now compares each draft with every adopted procedure of the same task, not only with those that match `q`. Drafts that are nearly the same as an adopted procedure stay hidden, as they do without `q`.
- `read_ops` with `view=steps` or `view=adopted` no longer fails with only `Error calling tool 'read_ops'` when `q` is empty or has no words to search for, such as `?`. An empty `q` now lists everything, as it does in the other views.

## 0.5.5 - 2026-12-24

### Changed

- The skill `recording-operations` changed. If you copied the skills with `relkb skills`, copy them again.

### Fixed

- Originals whose URL appears in a note are no longer offered for cleanup as unused when the note writes the URL as `[url](url)`, in bold, in a table cell, right before other text or another URL, without `https://` or `www.`, with escapes such as `\_` or `%E6`, or with non-ASCII characters.
- `search` now finds names joined by capitals by their parts. When nothing else matches, `notes app` or `Notes` finds a claim that says `NotesApp`.
- Searching for a source such as `person:Dana`, `command:uptime`, or `arxiv:2401.00001` no longer returns claims that only share the word `person`, `command`, or `arXiv`. Claims that cite the source still come first.
- When a search filtered by `kind` has no matches, the reply now says how many claims match without the filter, as it already did for `scope`. With both filters, it says which to drop.
- When an entity has more than 30 claims, `history` now tells you to add `include_closed=true` to `search` to find the closed ones too.
- `read_doc` now finds text when `find` has extra spaces or a line break around it.
- After an edit far into a line longer than 2,000 characters, the `edit_doc` reply now shows the part that changed instead of the start of the line.
- When `fetch_doc` cuts off the first lines of the contents at 1,000 characters, the reply now says so and gives the position to read on from.
- `fetch_doc` now tries the LaTeX source when an arXiv paper's HTML version is larger than 5 MiB, instead of refusing the paper right away.
- `read_ops` no longer says that there is no vocabulary or no adopted procedure when it is your filters (`q`, `task`, `env`) that leave the list empty. It says that nothing matched, and how many there are without the filters.
- `read_ops` with `view=all` and `q` now searches the operations of every run, newest first, not only the latest run.
- `ingest_run` no longer records calls that are still waiting for a result, such as the `ingest_run` call itself, as failures. It leaves them out and says how many. Calls other than `ingest_run` itself can be added with `run` once they finish.
- The dates that `read_ops` and `decide_procedure` show for operations and procedures, including recheck due dates, now use the machine's time zone. They were taken from UTC and could be off by one day.
- When the procedure you pass in `used` has been replaced, `ingest_run` now tells you which id to pass next time.
- When you add an earlier part of a log to a run with `run`, `ingest_run` now puts the operations in time order and corrects the start time. Runs already out of order are fixed the next time you add to them.

## 0.5.4 - 2026-12-24

**If a deletion proposal is waiting for approval:** after you update, a waiting proposal that includes documents shows "The contents have changed" and can only be rejected (nothing is deleted). Reject it, then create the cleanup again or ask your agent to propose it again. Originals you marked Keep in a cleanup stay kept.<br>
**承認待ちの消す提案がある人へ:** 上げたあと、文書を含む承認待ちの提案は「中身が変わったので実行できない」になり、却下だけができる（何も消えない）。却下して、掃除なら作り直し、それ以外はエージェントに出し直させる。掃除で「残す」にした原文は、作り直しても「残す」のまま。

### Changed

- The first start after the update rebuilds the search index once. With about 6,000 claims, this takes about 8 seconds, and the server does not answer until it is done.
- When a `search` with a `scope` finds no match, the reply now says why: the scope has no active claims, or how many claims match without it.
- Opening a cleanup proposal takes longer, because relkb now checks each time whether the originals are still unused. With about 2,400 originals and 6,000 claims, it takes 1.5 to 2 seconds instead of 0.5 to 1.
- The skills `keeping-documents` and `recording-operations` changed. If you copied the skills with `relkb skills`, copy them again.

### Fixed

- `fetch_doc` no longer stores error pages, bot checks, or empty pages from the reader service (`RELKB_READER_URL`) as originals. It fetches the page directly instead, and accepts `given` if that fails too. Error pages stored by earlier versions no longer count as originals, so the next `fetch_doc` fetches the page again. Pages that a site returns as normal, such as a login screen, still cannot be told apart (ADR 0026). After you delete an error page like this, 0.5.3 and earlier cannot import the exported folder (ADR 0038).
- `read_doc` can now read every part of a very long line. Lines over 2,000 characters used to be cut with no way to read the rest. The reply now gives the `from_line` and the new `from_char` to pass next, and reading from the top returns as much of a long line as fits in one reply.
- `read_doc` with `find` now returns every match in a long line, not only the first. It says how many more places match and where to continue, and `find` can be combined with `from_line` and `from_char` to search from that point on.
- Searching for a URL no longer returns unrelated claims just because they contain `https`. You get the claims that cite or mention that URL or, if there are none, the ones that share a distinctive part of it, such as a paper number or a repository name. `doc:d12` works the same way. A URL in the `q` of `read_ops` no longer matches every procedure that contains `https` either.
- A name or a version is now found on its own when a claim writes it with an owner, a path, an issue number, or a `v`: `notes-app` finds a claim that says `acme/notes-app` or `acme/notes-app#12`, and `1.2.3` finds `v1.2.3` and `tool-v1.2.3`.
- A cleanup proposal is no longer blocked as a whole when some of its originals are read, fetched again, or cited before you approve it. relkb keeps those originals, lists them at the top of the page, and you can approve the rest. Fetching a page again no longer counts as a change when its contents are the same; this also applies to proposals made with `propose_disposal`.
- Originals that you marked Keep on the approval page start as Keep in later cleanups. They used to go back to Delete without notice. To delete one, sign to select it again.
- When a proposal cannot be approved, the reason is also shown at the top of the page, above the list of documents.
- `relkb import` copies every document in the folder. Before, it silently left out the ones that no claim cites. It now lists the documents it did not copy, with the reason.
- `read_ops` with `view=steps` no longer says that the way you do a task may have changed, or suggests dropping the adopted procedure, when the only difference comes from fixes made to that procedure after the draft.
- `decide_procedure` names the claims it removed from the bases of a procedure, and `read_ops` with `view=adopted` shows the current ones. The `claims` you pass replace all the current bases; the tool description and the skill now say so.

## 0.5.3 - 2026-12-23

### Changed

- `search` and `remember` are as fast as they were in 0.4 again; the better English matching in 0.5.0 had slowed them down. With about 6,000 claims, a search now takes about 240 ms instead of 340 ms (the median of 80 searches). The results are the same.

### Fixed

- `read_doc` with `find` or `claim` no longer leaves out the matching line when the lines before it are long. It shows fewer lines around each match instead, and says so.

## 0.5.2 - 2026-12-23

**If you use relkb in English:** messages are now in Japanese by default. Before you update, set `RELKB_LANG=en` for both the server and your shell. If you copied the skills with `relkb skills`, copy them again with it set.<br>
**英語の設定をしていなかった人へ:** 返事・画面・コマンドの文は、既定で日本語になった。0.5.0 で足した `RELKB_LANG=ja` は、残しても外しても変わらない。

### Changed

- Replies, pages, tool descriptions, skills, and command output are in Japanese unless you set `RELKB_LANG=en` (ADR 0041).

## 0.5.1 - 2026-12-23

### Fixed

- Checking a quote, the `find` text of `read_doc`, or the `old` text of `edit_doc` no longer freezes the server when a document repeats the same characters for a very long stretch.
- A quote that ends in `か` no longer counts as found where the document has `が` written as two characters. The same goes for every letter with marks that Unicode can combine into one character.
- `edit_doc` refuses an `old` text that starts or ends inside a ligature such as `ﬁ`, or between a letter and its combining mark, instead of leaving part of the letter behind.

## 0.5.0 - 2026-12-23

The first public version.

**Before you update from 0.4:** replies, pages, and command output are now in English by default. To keep Japanese, set `RELKB_LANG=ja` for both the server and your shell. (0.5.2 made Japanese the default again.)<br>
**0.4 から上げる人へ:** 返事・画面・コマンドの文は、既定で英語になった。日本語のまま使うには、サーバーとシェルの両方に `RELKB_LANG=ja` を設定する（0.5.2 で、既定は日本語に戻った）。

### New

- English and Japanese: tool descriptions, replies, errors, the approval page, the skills, the command help, and the guides. Your claims are never translated (ADR 0041).
- On the first start, `relkb serve` prints the exact command that connects Claude Code.
- `relkb import` also restores the documents in a folder written by `relkb export --about`. A full `relkb export` now says that documents are not included.

### Security

- `ingest_run` masks values that look like passwords, tokens, and keys before it stores commands. `share_procedure` masks them again when it writes a file, no longer includes failures from other tasks, and writes files that only you can read. **Commands ingested by 0.4 or earlier stay unmasked in your data folder, and so do files you shared earlier.**
- The approval page also listens on `[::1]` when it is opened through `localhost`, so another program on the same machine cannot take its place.
- The time limits for registering the first passkey and for signing no longer depend on the wall clock, and other requests can no longer push out a signature you are in the middle of.
- A passkey that could never sign is reported when the server starts, not when you try to approve something.
- `fetch_doc` stops at its deadline even if a page declares an unusual character set or nests elements deeply.
- A shared procedure can no longer bring in patterns that freeze the server.
- A very long run of combining characters, in a request or on a web page, can no longer freeze the server.
- Control characters in requests and claims can no longer change your terminal.

### Better with English text

- Unrelated English claims are no longer rejected as similar. Similarity is now measured by words instead of letter pairs.
- Search matches word forms (`configure` finds `configuration`) and ignores common words such as *the* and *how*. On a test set of 44 English questions, it recognizes the right claim as a match in 33, up from 23. Questions without any Latin letters return the same results as before. The search index of an existing data folder is rebuilt once, the first time the server starts.
- Words with accents or in other alphabets, such as Cyrillic, are searched as whole words, with or without the accents.
- Part of a longer name, such as `GPT-5.2` or `home.py`, is found when nothing matches the whole name.
- A claim can be up to 1,000 characters and a definition up to 240 when written in English. The limits for Japanese and Chinese stay at 500 and 120.
- Quotes match when only the style of quotation marks, dashes, or ligatures differs.
- Numbers in English claims are checked against the source, and English dates are no longer marked as missing numbers.

### Fixed

- Web pages: values in neighbouring table cells no longer run together, sentences are no longer split where the HTML source wraps, pages in windows-1252 or in East Asian encodings with extended characters are read correctly, and pages cut off in transit are refused. Because pages are read differently, fetching a page again may store it as a new version once, even if the page did not change.
- A broken URL in a query or a source no longer causes an error without advice.
- When the data folder or a store cannot be opened, read, or written, relkb gives the reason and the fix in one line. If a full disk left an empty file behind, it names the file to move.
- An error in the middle of an approval no longer clears the page. If it happened after you signed, the page tells you to check whether it already went through.
- A source or a description that starts with a name such as `HTTP/3` is no longer refused as a broken URL.
- Settings that are empty or contain only spaces count as not set. `RELKB_EVENTS` accepts only `1` or `0`.
- `relkb --version` no longer shows the commit of the project it is installed in.
- With embeddings, reading on with `offset` no longer repeats or skips claims.
- Your own git ignore and attributes files no longer affect the history in `kb/`.
- A claim remembered in a time zone where it is already tomorrow can be closed and imported.
- Adding to a run with an overlapping range keeps the operations in order, and `used` refuses a procedure for another task.
- `read_ops` with an operation that does not exist is now refused (`not_found`) instead of answered.

## 0.4.2 - 2026-12-21

- 同じ置き場で `relkb serve` が動いているあいだ（承認画面を開いているときなど）も、`relkb call` と `relkb tools` を使えるようにした（#97、ADR 0040）。今までは 30 秒待って終了コード 1 で終わっていた。serve は今の口のポートを置き場のロックのファイルに書き、`call` と `tools` はそれを読んで serve に HTTP でつなぎ、同じツールを呼ぶ。設定は要らない。serve が居なければ、今までどおり手元で開く。呼び出しの記録の名前は `relkb-cli` のまま。
  - serve に要求を送ったあとで返事を受け取れなかったときは、手元で呼び直さずに 1 で終わり、「通ったかを search や history で確かめてから呼び直す」と出す。serve に委ねたときの要求の本体は 1 MiB まで（超えると `rejected: too_long`）。
  - 環境変数のプロキシ（`HTTP_PROXY` など）は見ずに、127.0.0.1 の serve に直につなぐ。
  - `call ingest_run` の `source` と `call share_procedure` の `path` の相対パスは、叩いたフォルダからの絶対パスにしてから渡す（serve の作業フォルダで読まないように）。残る `source` も絶対パスになる。`~` で始まるパスはそのまま。
- 依存に httpx2（今までは fastmcp を通して入っていたもの）を足した。

## 0.4.1 - 2026-12-21

- 承認画面で、提案の中から消すものを選んで承認できるようにした（ADR 0038）。提案の中身の主張と文書に 1 件ずつ「消す」のチェックが付き、外したものは残す。初めは全部が消すで、何も外さなければ今までと同じ。
  - 選んだ状態はサーバーが持ち、ページを送っても開き直しても残る。「全部「消す」／「残す」にする」と、2 ページ以上あるときの「このページを全部「消す」／「残す」にする」でまとめて選べる。消すものを残すにする（消す範囲を狭める）のに署名は要らない。残すものを消すに戻す（消す範囲を広げる）のは、承認・却下と同じくパスキーの署名が要り、署名はその提案・その対象・そのとき見た画面にだけ使える（署名なしの口に送ると 403）。提案に無いものは足せない。MCP・公開口・`relkb call` には無い。
  - 残すものが頼っているもの（残す主張が出所にしている文書・残すまとめが本文に書いている文書・残す主張が根拠か置き換え元にしている主張）は、理由を出して一緒に残す。
  - 合計・指紋・署名は消すものだけのもの。合計はページの先頭にも出し、承認のボタンに件数を入れる（「承認して、主張 3 件・文書 1,999 本を消す（残す 文書 1 本）」）。置き換えの知らせも、実際に消す主張で数える（置き換え元を残すにすると出る）。チェックを送ってから画面が変わるまで、そのページの入力は止まる。承認を押したあとで選び直したときと、消すものが 1 つも無いときは実行しない。残したものには触らず、提案は実行済みになる。残したものは、承認か却下のときに呼び出しの記録（`x3 残した: 主張 1 件・文書 1 本（c3、d1）`）と提案に残る。
  - ツールの呼び方は変わらない。保存先は、`:Proposal` に残すものの欄（`kept_claims`・`kept_docs`）が増えるだけで、前の版の提案もそのまま読める（PATCH。ADR 0034）。
- 承認画面で断ったときの文（`changed`）に、残すものを選び直したときのことを足した。

## 0.4.0 - 2026-12-20

- 間違って登録した主張と、どの主張からも引かれていない Web の原文を消せるようにした。消すのは、人が承認画面でパスキーの署名をしたときだけで、エージェントは提案しかできない（ADR 0038）。
  - 新しいツール `propose_disposal(claims, docs, reason)` で、閉じた主張（先に retire で閉じる）と、その束だけが引くまとめ・原文を、消すことを提案する。提案は知識を何も変えず、7 日で期限が切れる。束の外から根拠・置き換え・出所・まとめの本文で指されているもの、捨てていない手順の根拠は断る。返事に承認画面の URL（設定していなければ「承認画面が設定されていない」）が載る。今の口と `relkb call` にあり、公開口には無い。
  - 承認画面: 環境変数 `RELKB_ADMIN_PORT` と `RELKB_ADMIN_ORIGIN` を両方設定したときだけ、127.0.0.1 に 3 本目の待ち受けを開く。同じ機械のブラウザから `http://localhost:<ポート>` で開くか、HTTPS の逆プロキシの後ろに置く。承認待ちの一覧・提案の中身（主張の本文・文書の題と大きさ・合計・指紋）・引かれていない原文の掃除の提案・承認と却下がある。パスキーは 1 本も無いときだけ、サーバーが起動してから 10 分の間に署名なしで登録でき、2 本目からと外すときは登録済みのパスキーの署名が要る（最後の 1 本は外せない）。承認画面の GET は認証なしで読めるので、逆プロキシは届く相手を限った口にだけ置く。公開鍵は `$RELKB_HOME/admin/passkeys.json`。手順は docs/operations.ja.md の「消す提案を承認する」。設定しなければ、起動は今までと同じ。
  - 承認・実行・却下・掃除・提案の一覧は、MCP・公開口・`relkb call` のどれにも無い。画面からの操作は、呼び出しの記録に相手の名前 `admin` で残る。
- 消した主張と文書は、本文を残さず痕跡（番号・消した日時・提案・理由など）だけを残す。保存先に `:Tombstone` と `:Proposal` のノード、書き出しに `kb/tombstones.jsonl` が増える（保存先と書き出しの形が変わるので、MINOR を上げた。ADR 0034）。この版で初めて起動すると、空の `tombstones.jsonl` を作ってコミットし、「書き出しが保存先と違っていたので、保存先に合わせて書き直した」と 1 回出る。
- 消した主張と文書の番号は使い回さない。起動時の確かめで比べる数を 4 つ（主張・閉じた主張・出所の引用の数に痕跡の分を足した数と、痕跡の件数）にした。消す前の控えから保存先を戻すと、開かない。
- 消した主張の番号を history に渡すと「c<番号> は <日時> に取り消した（理由: …、提案 …）」の 1 行を返す。消した文書の番号を read_doc に渡すと「その文書は無い」になる。サーバーが取った原文を消したあとも、その URL には `fetch_doc` の `given` を受けない。
- 依存に webauthn 3.0.1（py_webauthn、BSD-3）と starlette（今までは fastmcp を通して入っていたもの）を足した。

## 0.3.7 - 2026-12-20

- MCP Events（`io.modelcontextprotocol/events`）の試しを足した。常駐に環境変数 `RELKB_EVENTS=1` を渡したときだけ、今の口（非公開）に 2 つの出来事を載せる。`relkb.claims_overdue` はその日に初めて「要再確認」の印が付いた主張、`relkb.basis_closed` は根拠にされていた主張が閉じたこと。中身は日付・主張の id・件数だけで、出来事は保存せず購読者が取りに来るたびに保存先から読む。配り方は poll と push（#15、ADR 0037）。公開口と CLI には載せない。既定では何も変わらない。
- 依存に fastmcp-events 4.2.10 を足した。

## 0.3.6 - 2026-12-20

- search・history・`relkb read` の期間の表示で、valid_from が記録した日と同じ事実に「（記録した日と同じ。実際の開始日とは限らない）」と添える。valid_from を省くと記録した日が入るので、前から成り立っていた事実がその日に始まったように見えていた。決定・教訓・手順・推論、置き換えた主張、正しかった期間が空の主張（最初から誤りだった主張・同じ日に閉じた主張）には添えない。記録した日時は、機械のタイムゾーン（夏時間を含む）で日付にする（#72、ADR 0036）。保存先の形とツールの呼び方は変わらない。
- 移し替えのスキルの「valid_from が分からなければ文書の作成日にする」を直した。文書に書いた日が事実の始まった日（リリース日・決めた日・その日の実測）なら valid_from に、前から成り立つ事実を確かめた日なら出所の at に入れ、確かめた日が無ければ文書の作成日を at に入れる。
- fastmcp を 4.2.7 から 4.2.10 に上げた（#77）。ほかに uvicorn 0.57.0・ruff 0.17.7・fastembed 0.10.0（埋め込みを使うときだけ）。

## 0.3.5 - 2026-12-19

- `read_ops(view=adopted)` で、採用済みの手順の根拠の主張に「⚠ 根拠の主張が閉じている」「⚠ 根拠の主張が見つからない」「⚠ 根拠の主張が要再確認」の印を付ける。根拠の主張そのものと、その根拠を何段でもたどった先を見る（見つからないは、手順が直接持つ根拠だけ）。閉じている・見つからないときは、今の根拠の一覧も出す（#68、ADR 0017）。
- 同じ URL の原文を取り直して版が増えたとき、最新の原文に無く旧版にだけある数値を、新しい印「⚠ 数値が旧版の原文にしか無い」で知らせる。過去の値・版についての主張なら正しいので、誤りの印「数値が原文に無い」とは分ける。最新の原文の本文が読めないときは、数値の印をどちらも付けない。`read_doc(claim=...)` は、旧版の原文に当たったら「旧版（最後に確かめた日時 …）で、最新の doc:d18 には無い」と書く（#71、ADR 0033）。
- 出所がまとめだけの主張は、同じまとめを引き直す `recheck` では確かめた日を進めない。まとめごとに最初に引いた日の中で、最も新しい日を確かめた日にする。初めて引くまとめ（測り直して新しく書いたまとめなど）なら進む。`recheck` の返事で、まとめの引用を数えなかった理由とその主張で効く直し方、数えたときは今の実物を確かめたかはサーバーに分からないことを伝える（#70、ADR 0025）。実際に使っている置き場の該当 800 件で、確かめた日が戻る主張は 0 件だった。
- writing-claims のスキルと remember の `valid_from` の説明に、出所に日付があれば渡し、無ければ推し量らずに省く（省くと「少なくとも今日には正しかった」の意味になる）ことと、測った値・しきい値・見立ての分け方を書いた（#72）。
- ツールの呼び方と保存先の形は変わらない。

## 0.3.4 - 2026-12-19

- 探した結果（search）と `relkb read` に「⚠ 根拠が要再確認: c1（c2 経由）」の印を足した。根拠の主張が閉じていなくても、再確認の期限を過ぎていれば、それを何段かで根拠にする主張に印が付く。前は閉じた根拠にしか印が付かず、期限を持たない決定・推論は、根拠の事実が古くなっても無印のまま返っていた。根拠の主張を recheck すると消え、remember の replaces で置き換えるか retire すると「根拠が閉じている」に変わる（#67、ADR 0035）。ツールの呼び方と保存先の形は変わらない。

## 0.3.3 - 2026-12-19

- `decide_procedure` で採る（state=adopted）とき、claims を省くと、手順が今持っている根拠の主張を確かめずに引き継いでいた（直して採るときと、採り直すとき）。今は引き継ぐ根拠も確かめ、閉じた主張・無い主張があれば `already_closed`・`not_found` で断る。当てはまる主張を全部挙げ、「p1 が根拠にしている c1 は既に閉じている。今の有効な主張は c3。p1 の今の根拠は c1、c2。claims に、残す根拠と置き換え先を全部渡し直す」のように、手順の今の根拠と直し方を返す。根拠を外すなら claims に空のリストを渡す。捨てる（dropped）ときは、引き継ぐ根拠を確かめない（#69、ADR 0017）。

## 0.3.2 - 2026-12-17

- relate-db を 1.6.0 から 1.7.0 に上げた。relate の発表では、1.7.0 は大きな保存先（540 万ノード）で開いたあとのメモリが 10.8 GB から 9.0 GB に減るが、実際に使っている置き場のコピー（主張 5,414 件）では減らなかった（検索 1 回のプロセスの最大メモリは 1.6.0 が 345〜347 MB、1.7.0 が 353〜356 MB）。ツールの呼び方・返事・保存先の形は変わらない。検索・文書・手順の結果は、実際に使っている置き場のコピーで流した 39 件の呼び出しで 1.6.0 と同じだった。
- 保存先の形式の版は 9 のまま変わらない。1.7.0 で書いたあとの保存先も、relate の CLI 1.6.0 で読める。開く前の保存先は、置き場に `store.bak-1.6.0-…`・`ops.bak-1.6.0-…` として自動で控えられる。

## 0.3.1 - 2026-12-16

- 推論を別の relkb に移すとき（`export --about` と `merge`、ADR 0030）の不具合を直した。0.3.0 では、根拠が選ばなかった対象にある推論を、根拠を外して書き出していたため、`merge` が「決まりに外れている」として全体を断っていた。今は、そうした推論を書き出しから外し、根拠の対象とともに標準エラーに挙げる（根拠の対象も `--about` に足せば一緒に書き出せる）。
- 根拠が元で閉じている推論（とその上に積んだ推論）は、`merge` が足さずに「元の c1 は元で閉じている（元の c4 に置き換え）」のように理由を挙げる。前は remember の直し方（先に remember で覚える）がそのまま出ていた。

## 0.3.0 - 2026-12-16

- 主張の種類に推論（`inference`）を足した。推論は `based_on` に根拠の主張を 1 件以上つなぐ。つながないと remember が `no_basis` で断る（[ADR 0035](docs/adr/0035-inferences-need-bases-and-marks-follow-every-step.md)）。
- 「⚠ 根拠が閉じている」の印を、根拠を何段でもたどって付けるようにした。2 段目より先は `c1（c2 経由）` のように通った根拠を添える。remember の置き換えと retire の返事の「根拠にしていた主張がある」も同じく何段でもたどる。
- **戻せない変更:** 推論の主張を 1 件でも覚えると、0.2 以前の relkb ではその主張を読めない。

## 0.2.1 - 2026-12-12

- 依存の更新（#57）: fastmcp 4.2.6 → 4.2.7、uvicorn 0.54.0 → 0.56.0、mutmut 3.9.0 → 3.10.0（開発用）。ツールの呼び方・返事・保存先は変わらない。

## 0.2.0 - 2026-12-12

最初のリリース。これより前の変更は git の履歴にある。

- relate-db を 1.5.0 から 1.6.0 に上げた。全文検索が速くなる。検索・文書・手順の結果は、実際に使っている置き場のコピーで流した 29 件の呼び出しで 1.5.0 と同じだった。
- **戻せない変更:** 1.6.0 で最初に開くと、保存先の形式の版が 5 から 9 に上がり、1.5 以前の relate（relkb 0.1.0 を含む）では開けなくなる。開く前の保存先は、置き場に `store.bak-1.5.0-…`・`ops.bak-1.5.0-…` として自動で控えられる。保存先を relate の CLI で読んでいるなら（`relate serve` など）、CLI も 1.6.0 に上げる。
- `relkb --version` で、relkb の版・動いているコミット・relate の版が出る。MCP でつないだときのサーバー情報にも relkb の版が載る。
