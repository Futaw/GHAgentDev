# Phase 4 詳細設計：品質と運用

- 状態: 設計承認済み、P4-01・P4-02マージ済み、P4-03実装済み（レビュー対象）。P4-04以降は未実装
- 調査対象: main `48f383e`、2026-12-22
- 正本: [概要](./README.md)、[Frontend](./frontend-spec.md)、[Backend](./backend-spec.md)、[Phase 0復帰](./phase-0-chat-recovery-detailed-design.md)、[Phase 1](./phase-1-detailed-design.md)、[Phase 2](./phase-2-detailed-design.md)、[Phase 3](./phase-3-detailed-design.md)
- 本書はPhase 4の実装時の具体化案である。既存仕様との相違は該当実装PRで関連文書も更新する。既存のViewer本文、版別履歴、保持refと固定Commitを変更・破棄しない。

## 1. 目的と境界

ローカル単一ユーザー・Backend単一workerの運用で、取得済みコードとの差、切断時の状態、操作の失敗理由、処理上限を利用者が把握できるようにする。対象は古いViewerの警告、Chat/生成/Q&AのSSE復帰、監査、E2E、大規模Repository対策の5項目。Private Repository認証、複数worker、外部公開、Codexの書込み権限、RAGは対象外。AI出力のSchema・参照・HTML検査とread-only方針を維持する。

## 2. 調査結果と残課題

| 対象 | `48f383e` の観測 | 課題 |
| --- | --- | --- |
| Commit | Repositoryに`latest_commit_sha`、Viewerに生成元`commit_sha`があり、Viewer詳細とQ&Aは両者を参照する。Q&Aに不一致案内がある | 一覧とDashboardを含む共通の比較・不明時・更新規則がない。最新はGitHubのリアルタイム値ではなく最後の成功取得値 |
| SSE | `EventBuffer`は単調sequence・件数上限を持つ。Chatと生成に`Last-Event-ID`、Q&Aには範囲外/消失時`stream.reset`、sequence検査とREST復元がある | Chatはメモリsessionで再読込後に復元できず、Chat/生成の共通欠落検出が不足。生成画面はREST pollingを併用。各経路の競合や再起動の横断検証が必要 |
| 起動回復 | Repository/生成/Q&Aの中断状態回復とQ&A snapshot所有者検査が存在する | 終端・残留の表示と停止未確認時の扱いを横断検証する。ChatのメモリはBackend再起動で消える |
| 監査 | request trace ID、RPC分類ログ、Repository削除の段階ログ等がある | 全操作の一貫した構造化項目、非同期処理の相関、出力経路・保持・漏洩回帰を整える。現行`basicConfig`だけでは保存期間を保証しない |
| 規模 | Clone 300秒、Sync 120秒、Repository 1 GiB/100,000 tracked files、生成900秒、Q&A 300秒、snapshot 128 MiB/20,000 entries/60秒、blob 2 MiBが既定。Git出力制限と一部の取消処理あり | Clone/Syncの容量・件数検査は取得後で、途中のディスク使用量を制限しない。Syncはreset/clean後に検査する。Gitの各コマンドtimeoutは操作全体のdeadlineではない。実上限付近の負荷・子孫停止は未実証 |
| 検証 | [P3-05](./verification/2026-12-07-phase-3-p305.md)は使い捨て環境で実Codex受入を記録。通常DB移行・Q&A有効化はWORKLOGに記録 | [手動仕様書](./phase-0-3-manual-test-spec.md#9-結果の記録)の各結果欄は空で、通常画面の質問・中止・再試行・再生成後履歴の各合否は確認できない。P3-05の強制SSE切断、実モデルのクラッシュ回復等も未実施。別の実施記録があれば照合する |

過去のFake、実PostgreSQL、実CLI、実Turn、ブラウザの各証拠はそれぞれの環境と対象を超えて一般化しない。特に小さく設定した上限の境界試験は実規模の成功を意味しない。

## 3. 古いViewerの警告

### 3.1 比較と表示

Backendが同一Repositoryの保存済み`latest_commit_sha`と対象Viewerの現在版`commit_sha`を完全SHAで比較する。結果は `current`（一致）、`outdated`（不一致）、`unknown`（いずれか未取得または比較不能）。不一致は祖先関係を意味しないため「取得済みのCommitと異なります」と表示し、未取得を一致扱いしない。表示する最新値は「最後に取得したCommit」であり、リモートの現在値の保証ではない。短縮SHAは表示用、比較は完全値。

| 画面 | 表示と操作 |
| --- | --- |
| Repository一覧 | ViewerがあるRepositoryに不一致件数と不明件数を表示。0件は警告なし。処理中/失敗は既存状態と併記 |
| Dashboard | 各Viewerに状態と生成元SHA、取得済みSHA、最終成功同期時刻。不明は確認不能と表示。既存の同期・Viewer操作を使う |
| Viewer | 現在版の文書近くに不一致/不明を表示し、両SHAとDashboardおよび既存の再生成導線を示す。Q&Aは選択した履歴のCommitを引き続き表示 |

同期開始中は最後の成功値を表示し「同期中」とする。失敗後も最後の成功値を残し、取得失敗を明示する。同期成功後はRepository・Viewer詳細・一覧のqueryを無効化し再取得、別タブや外部更新には画面復帰時の再取得を行う。再生成は既存の受理時Commit固定と保存CASを維持し、成功後のみ現在版と警告を再取得する。失敗・中止では旧版を維持する。旧ConversationとそのSourceは各版の固定Commitを使い、警告の変更でrefや履歴を更新しない。

### 3.2 APIと競合

`GET /api/repositories`とRepository詳細・同期受付に`viewer_freshness_counts: {outdated, unknown}`、`GET /api/repositories/{id}/viewers`の各要素および`GET /api/viewers/{id}`と表示設定変更応答に`freshness: current|outdated|unknown`を追加する。Viewerの応答には`latest_commit_sha`、`last_synced_at`、`repository_status`も含め、比較対象と表示状態を同一読み取りで取得する。未取得・無効SHAは`unknown`。既存フィールドを削除しない。集計はDBのjoin/条件付き集計で行いN+1を避ける。比較に使うRepository SHAとViewer SHAは同一応答の整合した読み取りから導出し、リストの集計も同様にする。通知は読み取り時の導出値であり専用列・Migrationは不要。複数リクエスト間の同時更新は次回再取得で解消する。

## 4. SSEと状態復元

### 4.1 正本と保証

| 対象 | 正本 | 再送不能・Backend再起動 |
| --- | --- | --- |
| Chat | Backendプロセス内session snapshot。リロードを越えるがプロセス再起動を越えない | 同一プロセスならREST snapshotで復元。消失時は明示し新規sessionを利用者が開始。過去回答の永続性は保証しない |
| Generation | DBのJob/Viewer | RESTで状態を置換。起動回復後は中断の失敗状態を表示、勝手に再実行しない |
| Q&A | DBのTurn/Message/Conversation | RESTで状態と確定回答を置換。未検証の暫定本文は破棄。停止未確認の安全ブロックを維持 |

SSEは表示更新の補助であり、切断だけで処理を中止しない。配送は少なくとも一度を想定し、完全な一度だけの配送や切断中の全delta再現は保証しない。確定結果は上表の正本で確認する。ログやブラウザStorageに質問・回答を保存しない。

### 4.2 接続契約

各実行単位ごとに独立した単調sequenceと`id`、`occurred_at`を付ける。`Last-Event-ID`と初回`after`はJavaScript安全整数範囲の非負ASCII整数として検証し、両方指定時は有効なheaderを優先、どちらも検証する。保持範囲外、buffer消失、cursorが未来、終端をRESTで確認すべき場合は`stream.reset`（理由の固定列挙、本文なし、idなし）を送り接続を終了する。遅い読者の送信途中にも範囲を再検査する。heartbeatは20秒を基本にし、heartbeat自体はcursorを進めない。3系統の同時接続は合計64を上限とし、上限到達時は`capacity` resetでRESTに切り替える。Generation/Q&Aの終端bufferは最長600秒・各128件まで保持する。接続数とbufferは有限にし、遅い接続を切ってもJobは継続する。

Frontendは同一実行単位のsequenceを保持し、重複を無視、欠番・不正値・resetでstreamを閉じRESTを取得する。古い非同期応答は実行IDとリクエスト世代で破棄し、RESTの状態を古いイベントで巻き戻さない。終端取得後は接続を閉じる。SSEの一時切断から2秒以内に再接続できない場合、または75秒間heartbeat/イベントを受け取れない場合はREST復元へ切り替える。ChatのREST取得は10秒deadline、最大5回の指数backoffと明示再試行を用意する。Generation/Q&Aは2回のGET再試行と5秒polling、明示再取得を維持する。Q&Aの未確定本文はresetで破棄し、確定回答と混ぜない。生成はイベントを状態更新の合図として使い、DBから取得する。再接続不能でも終端まで適度なpollingを継続する。

### 4.3 Chatの再読み込み

タブ単位の`sessionStorage`にはランダムなsession IDと応答未確認の送信識別子のみ保存し、本文・cursor・認証情報は保存しない。認証失効・未認証時は保存IDを除去する。既存`GET /api/chat/sessions/{session_id}`を拡張し、`messages`、最新の`turn`（終端状態を含む）、`sequence`、`accepted_turn_id`を返す。`Idempotency-Key` headerの照合で送信済みTurnを確認する。従来フィールドは維持する。snapshotの本文とcursorは同一lock下で取得し、取得後は`after=cursor`から購読する。取得と購読の間にbufferが溢れた場合はresetから再取得する。snapshotへの反映とイベント採番の順序を同一の同期境界で固定する。受信済みのeventをsnapshotへ重ねない。

サーバー側には既定で最大20 session、1 session当たり100メッセージ・本文合計1 MiB（UTF-8）、最終操作から24時間のTTLを設け、active中は勝手に削除しない。上限到達時は送信を拒否し、新規sessionへの移行を案内する。これらは実装時に設定可能な範囲を検証し、応答途中で上限に達した場合も部分回答を完了扱いにしない。超過時は明示的な制限エラーとし無制限に蓄積しない。リロード直前に送信応答を失った場合の二重送信を防ぐため、Chat受付にタブ単位の一時idempotency keyとrequest hashを導入し、同一key・同一要求は同じTurnを返し、異なる要求は409とする。keyは本文を含まずactive要求中だけsessionStorageに保持する。応答喪失後の再読込ではsnapshotを先に取得し、未受付なら利用者が同じ内容を明示的に再入力して再試行する。内容が違う場合は409とし、新規送信を選べるようにする。GETが404/期限切れなら保存IDを除去し、再開不能を説明する。Backend再起動後の会話復元を保証するにはDBへの会話保存が別途必要であり、今回の要件には含めない。

### 4.4 永続イベントと複数worker

短時間切断はbounded buffer、欠落は正本のREST復元で足りる。現行要件は全delta履歴やBackend再起動を越えたChat保持を求めないため`StreamEvent`永続化は導入しない。永続化には本文漏洩、保存期間、原子的採番とDB負荷の追加コストがある。再起動を越えた全イベントの再生や監査証拠としてのイベント履歴が必要になれば別設計で採用を判断する。

単一workerを明示し、起動設定と運用手順で複数workerを禁止する。POSIXの管理Workspace直下の`.backend.lock`に排他的ファイルlockを保持し、同じWorkspaceを使用するBackendの同時起動を拒否する。プロセス終了時はlockを解放する。別のWorkspaceで同じDBを使用する構成や旧コード・非協調プロセスの検知は対象外であり、1 workerと専用Workspace/DBの運用が必要である。プロセス内buffer、Task、semaphore、Codex所有権だけでは複数workerの安全は保証できない。複数worker化には共有イベント・分散排他・所有権/lease・起動回復とfencingを別途設計し、単なるworker数変更を認めない。

## 5. 監査ログと機密情報

P4-03ではアプリ内のJob・Turn UUIDを相関キーとし、再起動時も保存済みIDから中断を追えるため永続trace列を追加しない。外部のThread・Turn IDや認証プロバイダーのIDは出力しない。書込み失敗時は固定警告とカウンターで欠落を示し、操作自体の成否は保存結果で判定する。[運用手順](./audit-log-operations.md)と[検証記録](./verification/2026-12-28-phase-4-p403.md)を参照。

主要操作（認証状態変更、Repository登録/Clone/Sync/削除、Viewer生成/再生成/削除、Q&A受付/中止/再試行、起動回復、安全検査失敗）について受付・終端・失敗を固定event名でJSON一行にする。UTC時刻、event、outcome、duration、検証済みtrace ID、必要なdomain ID、固定分類のerror codeをallowlistで出力する。非同期処理は受付時のtrace IDをJob/Turnに引き継ぎ、後続RESTのrequest trace IDとoperation IDを区別する。trace IDは既存の長さ・文字種検証を全経路で統一し、外部入力を無検証でログに入れない。既存Job/TurnのIDを相関キーとして使い、永続trace IDが必要な処理に限ってnullable列をMigrationで追加する案。既存行はIDによる照合にfallbackする。

許可項目以外は記録しない。token、認証ヘッダー、Cookie、DB URL、環境変数、prompt、質問・回答、生成文書、ソース本文、Git stderr、JSON-RPC raw、ローカル絶対path、例外文字列を出さない。URLや任意文字列の正規表現置換だけに依存せず、第三者ライブラリ・access log・例外ログも経路別に抑止/安全化し、既知の非機密sentinelで検査する。機密を識別できない場合は値全体を破棄する。APIエラーも固定文言とtrace IDを返す。

ローカル既定は標準出力への構造化ログで、プロセス自身は無制限のログファイルを作らない。保存する場合の推奨設定はOS側の権限制限付きローテーション、10 MiB×5世代、最長30日（到達した方で削除）。これは運用側の設定が必要であり、stdoutだけでは保存容量・期間は保証されない。ログ設置先、容量不足・書込み失敗の検知と削除手順を運用ガイドに記す。監査ログへの書込み失敗で成功を偽らず、過度に機密を出さない固定警告を出す。改ざん防止・法令上の監査証跠や集中収集は対象外。

## 6. 大規模Repositoryとリソース管理

既定値は2章を出発点とし、測定前に上限を引き上げない。tracked files、Git object、作業tree、snapshot、一時領域それぞれの計測対象を区別する。現状の取得後検査は転送中のハード上限ではないことをUIと運用ガイドに明記する。

Cloneは管理下のstagingで実行し、時間・容量の監視を行い超過時にプロセスグループ停止、停止確認後のみ安全なstagingを削除する。監視頻度の間やGit内部書込み中の瞬間的超過はあり得るため、厳密な物理上限は専用filesystem/quotaまたはOS制限を前提とし、確保できない環境ではハード上限を保証しない。ディスク空き不足は安全な失敗とする。Syncは既存refと履歴を維持し、fetch後の対象Commitを検証してから公開状態を切り替える方式を設計する。失敗時にDBのSHAと作業treeの不整合を隠さず、復旧可能な状態へ遷移する。既存の固定refを削除・pruneせず、移行時に実データを書き換えない。作業中の一時領域も合算監視する。

操作全体のdeadlineと各Git commandのdeadlineを区別し、上限・取消・通信切断・Backend停止の各経路で所有する子孫process、pipe、staging/snapshotを回収する。停止を証明できない場合は削除せず安全ブロックと固定分類で報告する。生成・Q&Aは既存の共通semaphore、read-only snapshot、Schema/HTML検証と保存CASを維持。明示的な中止APIがないClone/Syncに、画面離脱を中止として扱うことはしない。利用者向け中止の追加は安全な停止と再開手順を同時に実装できる場合に限る。測定結果からtimeout/容量の変更を提案し、通常環境の設定は許可なく変更しない。

## 7. 状態遷移と互換性

既存のRepository、Generation Job、ViewerTurnの状態とterminal CASを維持する。警告は保存状態ではなく導出値。SSE接続状態は`接続中 → 再接続中 → REST復元中 → 接続中/終端`、REST失敗時は`復元待ち`として再試行可能にする。接続状態はJob/Turn状態を変更しない。Backend再起動時、既存の回復処理で未完了処理を失敗化し、停止未確認の対象をブロックする。既存Viewer・履歴・refと整合しない状態を自動修復として削除しない。

API追加は後方互換フィールドを基本とし、cursor不正は422、Chat idempotency衝突は409、制限到達は固定codeとretryableを明示する。制限値や追加schemaは実装PRでOpenAPIとFrontend型を同時更新する。Migrationが必要な場合はnullable追加、旧行互換、rollbackとバックアップ手順を示し、通常DBへの適用は別途利用者の許可を得る。

## 8. テストと受入

- Unit/contract: SHA一致・不一致・欠損、画面3箇所、同期/再生成成功・失敗・中止、旧版固定参照、API互換。SSEの重複/欠番/範囲外/未来cursor/無効header/遅い読者/terminal競合、snapshotと購読間の競合、Chat二重送信。ログの全出力経路でsentinel非漏洩を確認する。
- Integration: 非機密の使い捨てGit fixture、Fake App Server、専用PostgreSQLで3種類の切断・再接続・再読込・REST失敗・再起動、cancelと保存競合、repository排他、未停止残留、安全ブロック、旧版refとSourceを検証する。通常DBに接続しない。
- ブラウザE2E: Phase 0〜3の主要操作と警告、画面移動/再読込、生成・Q&Aの中止と再試行、A→B同期後もA参照、再生成後のA/B履歴、横幅・キーボードを自動化する。ネットワーク遮断・イベント欠落・Backend再起動は試験専用processに限定し、観測できた項目だけ合格とする。Mock/Fakeと実Codexの結果を分離する。
- 実Codex: 固定CLI・モデル・安全設定で既存の必須安全gateを再実行し、非機密fixtureで生成・Q&A・固定参照を確認する。強制切断、再起動、中止等は実際に観測した場合のみ合格。認証やCLI設定の変更、通常DB・.envの変更は事前許可を得る。
- 規模: 小さい設定値で直下/境界/超過、ディスク不足、timeout、取消、子孫・一時領域回収を自動試験。別途、使い捨ての代表的大規模fixtureでClone/Sync/生成/Q&Aの経過時間、peak disk/RSS、ファイル数、OS、CLI、timeoutとcleanupを記録する。128 MiB/20,000 entries等の実上限到達を試せない場合は未実施とする。数値目標は環境と実測を踏まえレビューで確定し、暫定上限を性能保証にしない。
- 全試験で対象commit、環境、結果、証拠、skip/未観測、所有process消滅と一時ファイル削除を記録する。停止未確認時は証拠を保全し理由を記す。通常画面の手動テスト14項目は既存記録を探し、なければ利用者確認または安全な試験用データで実施し、未確認を合格にしない。

## 9. 実装順序とPR

各PRはmainから新規branch、独立テスト、設計・運用文書更新とレビューを経る。後続は先行のマージ後に着手する。

| 順 | PR | 内容・受入条件 |
| --- | --- | --- |
| P4-01 | 古いViewer警告 | 3画面、3状態、同期/再生成の再取得、A/Bと旧版保護のテスト（PR #52マージ済み） |
| P4-02 | SSE/Chat復帰 | 共通reset/順序・REST復元、Chat snapshot/idempotency、3経路と再起動の競合試験（マージ済み） |
| P4-03 | 監査 | 固定項目のJSON、非同期の相関、保管運用、非機密sentinel試験。既存UUIDを利用してMigration不要（実装済み・レビュー対象） |
| P4-04 | 規模と後始末 | 時間・容量監視、Sync整合、取消/停止証明、測定と運用上の限界。固定ref保護 |
| P4-05 | E2E・最終受入 | 自動回帰、使い捨て実Codex・実規模測定、通常画面結果照合、運用手順と未確認事項記録 |

規模対策の実装方式、ログ保持の運用先、Chatの再起動後非永続性、単一worker運用、実規模測定の環境・目標はレビュー時に確認する。性能・安全性の根拠が揃わない機能は未完了として残す。

## 10. 完了条件

1. 警告の一致/不一致/不明と同期・再生成の全遷移が3画面で正しく、旧版Q&A/Source/refが維持される。
2. 3経路で順序・重複・欠落・切断・REST復元・終端・再起動を検証し、Chatの同一プロセス内リロードと再起動後の消失を正しく表示する。
3. 主要操作の安全な相関ログ、機密sentinelの非漏洩、保持運用と障害時の対応を検証する。
4. 容量/時間/件数境界、異常終了・中止・リソース回収、実規模の測定結果と制限を記録する。保証できない物理上限を保証と表示しない。
5. 自動試験と実Codex・ブラウザ受入を別々に記録し、未実施・未観測・判定不能を成功に含めない。固定CLIの安全gate、read-only、Schema/参照/HTML検証を維持する。
6. Phase 0〜3の完了条件、とくに通常画面のPhase 3各受入項目について証拠を確認する。未確認が残ればプロジェクト全体は完了としない。
7. Migration・設定・ログ・単一worker・復旧・保守手順がレビューされ、既存データ保護と検証プロセス/一時ファイルの後始末を確認する。全実装PRは利用者がレビュー・マージする。
