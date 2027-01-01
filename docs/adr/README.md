# ADR 一覧

Architecture decision records, written in Japanese. If you need one in English, open an issue.

このプロジェクトの設計判断の記録（Architecture Decision Record）。書き方は `.agents/skills/adr-management/SKILL.md`。

## 決まり

- 形式は `NNNN-short-title.md`（4 桁の連番）。1 本に 1 つの判断だけを書く。
- ステータスは `提案(proposed)` / `承認済み(accepted)` / `却下(rejected)` / `置換済み(superseded)`。
- 既存の判断を置き換えるときは、新しい ADR を足し、新旧の双方にリンクを張る。
- 書いた ADR の本文は、誤りと、古くなった記述（実装が進んで変わった細部）なら直してよい。直したら、その ADR の変更履歴に日付と何を直したかを書く。判断そのものを変えるときは、本文を書き換えずに新しい ADR を足す（2026-11-26 に決めた。それまでは「本文は書き換えない」だったが、小さな直しのたびに ADR が増えると読む量が増えるため）。
- テンプレートから引き継いだ決まり（ADR 0002）の理由は、テンプレートの `docs/adr/` にある。本文では「テンプレート ADR 000N」と呼び、このプロジェクトの ADR 番号と区別する。テンプレートの決まりを外すときは、「テンプレート ADR 000N を採らない」という ADR を足す。

## 一覧

- [0001: ADR で設計判断を記録する](./0001-record-architecture-decisions.md) - 承認済み(accepted)
- [0002: テンプレートの設計の決まりを引き継ぐ](./0002-adopt-template-baseline.md) - 承認済み(accepted)
- [0003: 保存に relate を使い、書き込みを常駐サーバー 1 つに通す](./0003-store-in-relate-with-a-single-writer.md) - 承認済み(accepted)
- [0004: 知識の単位を出所つきの主張にし、消さずに閉じる](./0004-claims-are-closed-not-deleted.md) - 承認済み(accepted)
- [0005: 決まりはツールのコードで守らせ、拒否は理由と直し方を付けて返す](./0005-enforce-rules-in-tool-code.md) - 承認済み(accepted)
- [0006: 全文検索は、文字 1 つ・2 つに区切ったコピーを索引に入れる](./0006-index-japanese-by-character-ngrams.md) - 承認済み(accepted)
- [0007: データはコードの外に置き、テキストの書き出しをデータ用の git にコミットする](./0007-keep-data-outside-code-and-export-text.md) - 承認済み(accepted)
- [0008: 呼び出しの記録にセッションの ID を持たない](./0008-no-session-id-in-call-log.md) - 承認済み(accepted)
- [0009: 古さと確からしさの印は保存せず、読むときに計算して付ける](./0009-compute-marks-when-reading.md) - 承認済み(accepted)
- [0010: MCP のサーバーは、保存先を開いたスレッドで順に処理し、入力の検査を枠組みに任せて理由の名前に直す](./0010-serve-mcp-on-one-thread.md) - 承認済み(accepted)
- [0011: 読むコマンドは保存先を読み取り専用で開き、成果物だけを標準出力に出す](./0011-read-commands-open-read-only.md) - 承認済み(accepted)
- [0012: 対象を同じものとして扱うのは名前が一致したときだけにし、似た名前は候補として返す](./0012-merge-entities-only-by-exact-name.md) - 承認済み(accepted)
- [0013: 埋め込みは任意にし、fastembed で計算して、全文検索の順位に RRF で足し合わせる](./0013-optional-embeddings-with-fastembed.md) - 承認済み(accepted)
- [0014: ほかの機械からは tailscale serve を通してつなぎ、合言葉はそのまま使い、受け付ける Host の名前を設定で足す。ツールに注釈を付ける](./0014-reach-from-other-machines-through-tailscale-serve.md) - 承認済み(accepted)
- [0015: relkb に向く主張の基準を README と案内文に書き、使う側の規約には置き場所の振り分けだけを書く](./0015-what-to-claim.md) - 置換済み(superseded)
- [0016: 主張の書き方を MCP の Skills の拡張でスキルとして配り、基準の正本をそのスキルにする](./0016-serve-the-writing-guide-as-an-mcp-skill.md) - 承認済み(accepted)
- [0017: 操作の記録と手順を、relkb の中のもう 1 つの relate の保存先で持つ](./0017-keep-operations-in-a-second-store.md) - 承認済み(accepted)
- [0018: テキストの書き出しと git は、操作の記録の保存先に当てない](./0018-no-text-export-for-operations.md) - 承認済み(accepted)
- [0019: relate の版が変わったときの控えは、操作の記録の保存先にも取る](./0019-back-up-the-operations-store-on-version-change.md) - 承認済み(accepted)
- [0020: 操作の記録には状態を書き込まず、結果と時刻から導く](./0020-derive-operation-state-from-results.md) - 承認済み(accepted)
- [0021: 操作の記録は、エージェントに 1 件ずつ書かせず、セッションの記録のファイルから取り込む](./0021-ingest-operations-from-session-records.md) - 承認済み(accepted)
- [0022: 手順のステップは業務の段階の粒度にし、やることを呼ぶ側のエージェントが書く](./0022-steps-at-the-grain-of-work-stages.md) - 承認済み(accepted)
- [0023: 探した結果を、問いの語を含む割合で「当たり」とそれ以外に分け、後者は少しだけ返す](./0023-split-search-results-by-match-rate.md) - 承認済み(accepted)
- [0024: 長い文書をデータの置き場のファイルとして持ち、主張の出所からだけたどる](./0024-keep-documents-as-files-reached-from-claims.md) - 承認済み(accepted)
- [0025: 引用をサーバーにある文書と照合し、文書の印を 2 つ足し、まとめへの引用を確かめた日に数えない](./0025-check-quotes-against-documents.md) - 承認済み(accepted)
- [0026: サーバーが Web の原文を取りに行き、宛先・時間・大きさを部品の中で限る](./0026-fetch-web-originals-on-the-server.md) - 承認済み(accepted)
- [0027: MCP でつなげない機械では、ツールをコマンドから同じプロセスの中で呼ぶ](./0027-call-tools-from-the-command-line.md) - 承認済み(accepted)
- [0028: スキルの読み出しも、ツールの呼び出しと同じ記録に残す](./0028-record-skill-reads.md) - 承認済み(accepted)
- [0029: 採用済みの手順に足す・直すだけなら、エージェントが採り、人はあとから見て覆す](./0029-agent-adopts-additions-to-procedures.md) - 承認済み(accepted)
- [0030: 対象で絞って書き出した主張を、中身のある別の保存先に足せるようにする](./0030-merge-claims-selected-by-entity.md) - 承認済み(accepted)
- [0031: claude.ai のコネクタから読むための公開口を、今の口とは別の待ち受けで、読むだけのツール 3 本と固定トークンで開く](./0031-open-a-read-only-public-port-for-claude-ai.md) - 承認済み(accepted)
- [0032: データ用の git の詰め直しのメモリを絞り、時間切れでは git が起こしたプロセスのグループごと止める](./0032-limit-git-pack-memory-and-stop-the-whole-group.md) - 承認済み(accepted)
- [0033: 主張の本文の数値を出所の原文と照らし、無ければ印を付けて remember の返事でも知らせる](./0033-mark-numbers-missing-from-originals.md) - 承認済み(accepted)
- [0034: relkb に番号の版を付け、使う版を進めるたびにリリースを作る](./0034-version-relkb-and-release-on-every-deploy.md) - 承認済み(accepted)
- [0035: 推論は根拠の主張を必ずつなぎ、「根拠が閉じている」の印は根拠を何段でもたどって付ける](./0035-inferences-need-bases-and-marks-follow-every-step.md) - 承認済み(accepted)
- [0036: valid_from が記録した日と同じ事実は、表示で「実際の開始日とは限らない」と添える](./0036-note-facts-whose-valid-from-is-the-recorded-day.md) - 承認済み(accepted)
- [0037: 要再確認になった主張と、根拠が閉じた主張を、MCP Events で知らせる（試し）](./0037-announce-overdue-and-closed-bases-with-mcp-events.md) - 承認済み(accepted)
- [0038: 間違って登録した主張と引かれていない原文を、人がパスキーで承認したときだけ消し、痕跡を残す](./0038-delete-with-passkey-approval-and-leave-tombstones.md) - 承認済み(accepted)
- [0039: 変異テストで、文字列の大文字小文字を変える変異を入れない](./0039-skip-case-changing-string-mutations.md) - 承認済み(accepted)
- [0040: 同じ置き場を relkb serve が開いていれば、relkb call と tools はその serve に委ねる](./0040-hand-cli-calls-to-the-running-server.md) - 承認済み(accepted)
- [0041: 返事・画面・スキルを英語と日本語で出し、日本語の文を鍵にして英訳の表を引く](./0041-speak-english-and-japanese-from-one-catalog.md) - 承認済み(accepted)
- [0042: リリースの前に、前の版からの変更分の変異を最後まで流す](./0042-run-all-changed-mutants-before-a-release.md) - 承認済み(accepted)
- [0043: 始めるための設定を、確かめてから 1 つのコマンドで済ませ、足した物だけを元に戻せるようにする](./0043-set-up-with-one-command-that-asks-first.md) - 承認済み(accepted)
- [0044: MCP クライアントが標準入出力で relkb を起動し、1 つのサーバーを分け合えるようにする](./0044-let-mcp-clients-start-relkb-over-stdio.md) - 承認済み(accepted)
- [0045: 見直しが要る主張と、見直しが要るかを調べられない決定を、search の needs_review で全部挙げる](./0045-list-everything-that-needs-review.md) - 承認済み(accepted)
- [0046: PyPI と MCP の公式の一覧に載せるための、README と server.json の形を決める](./0046-publish-to-pypi-and-the-mcp-registry.md) - 承認済み(accepted)
- [0047: リリースを作ると確かめてから止まり、人が承認したら PyPI と公式の一覧に載せる](./0047-publish-after-a-person-approves.md) - 承認済み(accepted)
- [0048: 覚えた日で絞った主張を、話題ごとの件数と一緒に、search の since・until で全部並べる](./0048-list-claims-by-the-day-they-were-remembered.md) - 承認済み(accepted)
