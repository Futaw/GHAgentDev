# 大容量JSONL受信と停止処理の修正

2026-11-29、PR #37マージ後のmain `00c6ad5`を基準に修正した。対象はCodex App Serverとの共通stdio clientとGenerationの失敗処理である。通常Backend、設定、DB、認証、CLIを変更せず、専用fixtureで確認した。

## 観測した障害

P2-05で利用者が指定したJob `972a68be-fc7b-4686-88b2-640dafd3c740`は、18:51:22〜19:06:28 JSTの約905.6秒で`analyzing_repository / GENERATION_FAILED`になった。中止要求はなかった。

利用者が提示したBackendログに、`codex-stdout`の`ValueError: Separator is not found, and chunk exceed the limit`が残っていた。`StreamReader.readline()`の既定上限65,536 bytesに依存し、例外を回収しないためreaderだけが停止していた。Jobは終端通知を受け取れず待ち続けていた。

修正前に300,000 bytesのダミーJSONLを使い、同じ読取例外と、残ったpipeによる`ProcessCleanupError`を再現した。実Jobの最後のcleanup例外の分類は提示ログから確定していないが、timeout時の停止処理が元の失敗を覆うコード経路は再現できた。画面移動そのものとの因果関係は確認していない。

## 変更した処理

| 対象 | 修正 |
|---|---|
| JSONL framing | 64KiB単位でreadし、LFを除く1 frameを最大8MiBとして組み立てる。分割UTF8・CRLF・複数frameに対応する |
| stderr | 改行を待たず64KiBずつ破棄する。本文を保持・ログ出力しない |
| 読取失敗 | 接続を無効化し、pending RPCと進行中Turnへ切断を通知する。readerの例外を回収する |
| process停止 | 通常readerを止め、残ったpipeを固定長で破棄する。group停止・EOF・親終了を期限付きで確認し、その後だけ再初期化する |
| 停止未確認 | 自動再接続を止める。元の失敗codeを保持してretryable falseとし、固定の説明を追加する |
| 中止 | 停止を確認できない場合はcancelledにせず失敗にする。timeoutや安全性違反をcleanup例外で一般失敗へ置き換えない |

受信枠8MiBはJSON-RPCの上限であり、ViewerDocumentの1MiB上限、Pydantic・参照・HTMLの検証、read-only policyは維持する。既存Viewerや保存JSON、DB定義は変更せず、Migrationは不要である。

## Fake processと自動テスト

Backend **219 passed**、Frontend **34 passed**。Ruff check/format、ESLint、TypeScript/Vite buildも成功した。buildには既存のZod由来annotation警告がある。

- 1MiBを超えるRPC応答・通知と、改行のない長いstderrの受信後も、後続RPCが応答することを確認した。
- frame上限超過、未完EOF、不正UTF8ではpending requestが接続エラーになり、reader Taskの未回収例外がないことを確認した。所有processの消滅と再初期化後のRPCも確認した。
- UTF8のbyte境界、CRLF、複数frame、frame単位の上限境界、改行なし上限超過、未完frameの拒否を確認した。
- 実`CodexAppServer`＋Fake子process＋SQLiteで、64KiB超の構造化文書を生成し、参照検証・HTML保存・Job completedを確認した。CLI契約探索だけをFakeとして省略し、JSONL受信・RPC・preflight・Generation処理を使用した。文書は12個のparagraphであり、12種類のblock全種を新たに実生成した証拠ではない。
- 同じJobのREST取得を繰り返しても、Viewerが増えずcompletedを取得できた。これはHTTPの再取得試験であり、実ブラウザの画面移動・再読み込み試験とは区別する。
- 旧式readlineで失敗させたprocessを、新しい停止処理でdrain・終了できることを確認した。
- 停止確認失敗時の再接続抑止、timeoutとcleanup失敗の重複でも`CODEX_TIMEOUT / retryable:false`となること、接続失敗のcode保持、秘密値がログやAPIへ出ないことを確認した。
- 停止処理への重複cancelでも子processを回収すること、初期化中に読取が失敗した接続をconnectedとして残さないこと、中止時の停止未確認をcancelledにしないことも確認した。

## 実CLIの安全性回帰

固定CLI `0.164.0`、policy `repospec-generation-v1.3-3`の全体harnessを専用fixtureで実行し、親Pythonでexit code 0を取得した。

| gate | 結果 |
|---|---|
| protocol_config | passed |
| sandbox_read | passed |
| non_modification | passed |
| command_network | passed |
| real_turn | passed |
| shell_environment | passed |
| external_tools | passed |
| additional_permissions | passed |
| fixture_integrity | passed |

process_cleanupとfixture_cleanupもpassed。実RPCの承認要求はnot_observedであり、実際の拒否要求を観測した証拠とはしない。この実Turnは安全性fixtureの小さい構造化出力であり、実モデルの64KiB超Viewer生成試験とは区別する。

## 適用と残る確認

修正PRを利用者がマージし、mainを取得して通常Backendを再起動した後、手動ガイドのP2-05を再実施する。通常環境での失敗Jobの書換えや、自動再開は行わない。今回、通常の生成APIから実モデルを再実行したものではない。

Phase 3設計v1.3へ共通受信・失敗・停止確認の契約を引き継いだ。QaAnswerのraw buffer上限128KiBは独立して維持し、停止確認前にsnapshotを削除しない方針も維持する。Phase 3の回答形式、履歴、Source APIやUI構成は変更していない。
