# RepoSpec Viewer バックエンド仕様

- 文書バージョン: v0.13
- 更新日: 2026-11-30
- 対象: Python + FastAPI + PostgreSQL + Codex App Server
- ステータス: 概要設計

本文書ではサービス境界、Codex App Serverとの接続方式、主要API、データとセキュリティの原則までを定義する。全DTOの厳密なschema、DBのDDL、Codexプロンプト本文、ワーカー製品の選定は対象Phaseで詳細化する。

用語の意味は[バックエンド用語解説集](./backend-glossary.md)を参照する。

## 1. 責務

バックエンドはブラウザとCodex App Serverの境界となり、以下を担当する。

- Codex App Serverプロセスの起動・初期化・監視・終了
- ChatGPT/Codex認証状態の取得とログインフロー
- Codex Thread、Turn、Item、通知、エラーの管理
- Codexイベントからアプリ内イベントへの変換
- Public GitHub Repositoryの登録・Clone・Sync・登録解除
- Repository Workspaceの安全な管理
- Viewer Generation Jobの実行とストリーミング
- 構造化文書の検証、HTMLレンダリング、サニタイズ
- Repository、Viewer、Conversation、Messageの永続化
- Repository内ソースコードの安全な取得

## 2. アーキテクチャ

```mermaid
flowchart TB
    API["FastAPI routes"] --> APP["Application services"]
    APP --> CODEX["Codex gateway"]
    APP --> REPO["Repository service"]
    APP --> VIEWER["Viewer renderer"]
    APP --> JOB["Job runner"]
    CODEX --> PROC["codex app-server child process"]
    REPO --> GIT["Git process"]
    VIEWER --> SAN["HTML sanitizer"]
    APP --> DAL["SQLAlchemy repositories"]
    DAL --> PG["PostgreSQL"]
    JOB --> EVENTS["Event store / broker"]
    EVENTS --> SSE["SSE endpoints"]
```

RouteからCodexやGitのコマンドを直接実行しない。入出力の正規化、排他制御、エラー変換、トランザクション境界はApplication Serviceへ集約する。

## 3. Codex App Server接続

### 3.1 Transport

Phase 0はFastAPIと同一ホストで`codex app-server`を子プロセス起動し、既定のstdio transportを使う。メッセージは1行1 JSONのJSONLとする。

stdoutは64KiBずつ読み、LFを除く1 frameを最大8MiBとして組み立てる。既定の`readline()`上限へ依存せず、分割UTF8、複数frame、長いJSON文字列を扱う。これはJSON-RPCの受信枠であり、ViewerDocumentの1MiB上限は引き上げない。stderrも改行を待たず64KiBずつ読み、本文を保持・ログ出力しない。

frame上限超過、途中EOF、不正UTF8、入出力例外では接続を無効化し、pending RPCと実行中Turnへ切断を通知する。旧readerを止め、残ったpipeを固定長で破棄しながら所有process groupの停止・EOFを確認してから再初期化する。停止確認に失敗した場合は自動再接続を止める。Generationは後始末を待ち、元の失敗codeを保持する。停止未確認時はretryable falseとし、安全な分類だけをログへ残す。

WebSocket transportはApp Serverを別ホスト化する将来候補だが、現時点の公式仕様で実験的とされているため、MVPの既定にはしない。

### 3.2 起動とハンドシェイク

1. FastAPI lifespanで子プロセスを起動する。
2. stdoutの各行を専用reader taskで読み取る。
3. `initialize`を1回送信する。
4. 成功後に`initialized`通知を送信する。
5. `account/read`で認証状態を確認する。
6. プロセス終了を検知し、実行中リクエストを失敗として解放する。
7. 再起動時は新しい接続としてハンドシェイクをやり直す。

`initialize.clientInfo`はハードコードせず設定値で持ち、`name`, `title`, `version`を必ず送信する。Phase 2の安全設定改訂では、既存の共用processを外部機能無効化の固定override付きで起動し、`experimentalApi=true`でProfile/rootの応答を確認する。Phase 0単独時の契約からの変更であり、最小Chatも回帰確認する。起動設定、接続世代、baseline確認は[Phase 2詳細設計14章](./phase-2-detailed-design.md#14-codex-app-server連携)に定める。次の実装修正で適用し、今回の設計改訂だけで動作済みとは扱わない。

### 3.3 JSON-RPC Client

Codex gatewayは以下を実装する。

- 単調増加のrequest ID発行
- request IDに紐づくpending futureの管理
- responseの`result | error`振り分け
- IDのないnotificationのハンドラ登録
- App Serverからのserver-initiated requestへの応答
- request timeout
- 不正JSON、未知response ID、予期しないEOFのハンドリング
- stderrは読み捨て、読み取り障害だけを固定分類で監査する

App Serverのwire schemaをRoute層やDB modelへ漏らさない。`CodexThread`, `CodexTurn`, `CodexEvent`, `CodexAuthState`などのアプリ内型へ変換する。

### 3.4 ThreadとTurn

- 新規会話は`thread/start`で開始する
- 保存済みConversationは`thread/resume`で再開する
- ユーザー入力は`turn/start`へ渡す
- 実行中の中止は`turn/interrupt`で行う
- `item/agentMessage/delta`を回答テキストの逐次表示へ変換する
- `turn/completed`をTurnの最終状態の正本とする
- `error`と失敗Turnからアプリ内エラーを構築する

Repositoryを対象とするThreadは、Codex CLI `0.164.0`のPermission Profileを`thread/start.params.config`へ渡し、Repositoryと必要最小限のplatform/runtime pathだけを読み取り可とする。旧`sandboxPolicy.readOnly.access`は同versionのApp Server schemaにないため使用しない。

以下はProfile部分の概略である。Generationで必須となる起動override、MCP/App無効化、Thread応答・runtime確認はPhase 2詳細設計14章に従う。

```json
{
  "cwd": "/managed-workspaces/<repository-id>",
  "approvalPolicy": "never",
  "config": {
    "default_permissions": "<app-generated-unique-profile>",
    "permissions": {
      "<app-generated-unique-profile>": {
        "filesystem": {
          ":root": "deny",
          ":minimal": "read",
          ":tmpdir": "deny",
          ":slash_tmp": "deny",
          ":workspace_roots": {".": "read"}
        },
        "network": {"enabled": false}
      }
    },
    "web_search": "disabled"
  }
}
```

実際のパスは設定値から解決する。ユーザー入力やDB上の値をそのまま`cwd`に使用しない。Permission Profileと旧`sandbox_mode`、`sandbox_workspace_write`、CLIの`--sandbox`、Thread/Turnの`sandbox`・`sandboxPolicy`は併用しない。外部toolを無効化できない場合や、有効configに旧sandbox設定がある場合はfail closedとする。Phase 2 GenerationのProfile生成、外部tool無効化、protocol/config gate、動作gateは[Phase 2詳細設計書](./phase-2-detailed-design.md#141-threadとturn)に定める。

改訂方式では`plugin/list`と`disabledPluginIds`を外部tool無効化の根拠にしない。CLI 0.164.0の生成型定義では後者は保存用で、Plugin機能をfilterしないと明記されている。起動featureを無効化し、毎Jobの`config/read`にRepositoryの`cwd`を渡して全MCP/App設定を検査・無効化する。ThreadのProfile・root、全pageのfeature/MCP runtime状態を確認するまでTurnを送信しない。設定の読戻しだけでThread overrideの適用済みとは判断せず、検査結果を再接続後や別Jobへcacheしない。詳細は同設計書14.2〜14.6に従う。

Phase 0 ChatはRepository管理とは独立し、環境設定の`TEST_CHAT_WORKSPACE`を`cwd`に使用する。登録済みRepositoryの有無をSession作成条件にしない。Repositoryを対象とするConversationはPhase 3で別に実装する。

### 3.5 承認要求

MVPのCodexは読み取り専用である。コマンド実行、ファイル変更、追加権限のserver requestが届いた場合、Codex gatewayは自動承認せず拒否し、セキュリティイベントを記録する。

承認UIは、将来Repositoryの更新等をCodexに行わせる要求が生じた時点で、別機能として設計する。

Generationのshell環境はpolicy v1.3-3で、最終allowlistをPATHだけに固定する。設定tableのset結合自体を取り除くのではなく、追加値が子環境へ渡らないことを設定検査と実Turnで確認する。CLI同梱toolの固定path・manifestと、CLIが追加するruntime変数は別に評価し、未知の追加は合格としない。詳細は[検証記録](./verification/2026-11-05-generation-shell.md)を参照する。

## 4. 認証

### 4.1 状態取得

`account/read`の結果を正規化し、フロントエンドに以下のみ返す。

```json
{
  "status": "authenticated",
  "auth_mode": "chatgpt",
  "plan_type": "plus",
  "email": "masked-or-omitted",
  "app_server_connected": true
}
```

アクセストークン、refresh token、ローカル認証保存パスは返さない。emailは製品上不要であれば応答から除外する。

### 4.2 ChatGPTブラウザログイン

1. `account/login/start` with `type: "chatgpt"`を送信する。
2. `loginId`と`authUrl`をフロントエンドへ返す。
3. `account/login/completed`と`account/updated`を監視する。
4. 成功、失敗、キャンセルを認証イベントとしてブラウザへ配信する。
5. キャンセル時は`account/login/cancel`を送信する。
6. ログアウトは`account/logout`を送信する。

ブラウザcallbackが不安定な環境向けにはdevice-code flowも候補となるが、Phase 0はブラウザフローに限定する。

### 4.3 マルチユーザーに関する制約

初期版は「起動中のApp Serverプロセスの認証アカウント = アプリの利用者」とする。単一のApp Serverプロセスを、異なるChatGPTアカウントの同時利用に使わない。

マルチユーザー化の前に以下を追加する。

- アプリ独自のUser/Session認証
- ユーザーごとのCodex認証保存領域
- App Serverプロセスまたは実行環境のテナント分離
- Repository WorkspaceとDB行の所有者検証
- ジョブワーカーが正しい認証コンテキストを引き継ぐ仕組み

## 5. Phase 0 API

### 5.1 Health / Auth

```http
GET  /api/health
GET  /api/auth/status
POST /api/auth/login
POST /api/auth/login/{login_id}/cancel
GET  /api/auth/events
POST /api/auth/logout
```

`GET /api/health`はHTTPサーバーとApp Server接続を別フィールドで返す。HTTPが正常でApp Serverが落ちている場合も、診断可能なJSONを返す。

### 5.2 Chat

```http
POST /api/chat/sessions
GET  /api/chat/sessions/{session_id}
GET  /api/chat/sessions/{session_id}/messages
POST /api/chat/sessions/{session_id}/messages
GET  /api/turns/{turn_id}
GET  /api/turns/{turn_id}/events
POST /api/turns/{turn_id}/cancel
```

Message送信は長時間HTTP requestにせず、Turn作成後に`202 Accepted`と`turn_id`を返す。フロントエンドはTurnのSSE endpointへ接続する。

```json
{
  "turn_id": "uuid",
  "status": "queued",
  "events_url": "/api/turns/uuid/events"
}
```

Session作成では、Codex App Serverの`thread/start`が成功してからSessionを公開する。失敗したSessionをSession辞書とThread対応表へ残さない。

回答中にFrontendの子Routeを移動しても、`ChatSessionProvider`が同じSSE接続を維持する。P4-02では`GET /api/chat/sessions/{session_id}`に`messages`、最新Turn、`sequence`、`accepted_turn_id`を追加し、同じlockでsnapshotと採番を整合させる。Chat送信は任意の`Idempotency-Key`を受け付け、同じkey/本文は同じTurnを返す（異なる本文は409）。Session数20、メッセージ100件、UTF-8本文1 MiB、最終操作から24時間を既定上限とする。

Session作成がCodex接続エラーで失敗した場合は、`503 / CODEX_UNAVAILABLE / retryable: true`を返す。request timeoutは接続断と区別し、`504 / CODEX_TIMEOUT / retryable: true`を返す。Backendはoperation、problem code、trace ID、安全な失敗分類をwarning levelで記録する。認証情報、Message本文、Workspace絶対パスは記録しない。

Phase 0 Chatの厳密な状態と画面移動時の扱いは[Phase 0 Chat進捗・画面移動対応 詳細設計書](./phase-0-chat-recovery-detailed-design.md)に定める。

## 6. Repository管理

### 6.1 API

```http
GET  /api/repositories
POST /api/repositories
GET  /api/repositories/{repository_id}
POST /api/repositories/{repository_id}/sync
DELETE /api/repositories/{repository_id}
```

Phase 1はRepository詳細のREST pollingでClone/Sync状態を取得する。`sync/events`は詳細な進捗表示が必要になった時点で追加する候補とし、Phase 1では実装しない。厳密な契約は[Phase 1 詳細設計書](./phase-1-detailed-design.md)を参照する。

削除APIはアプリの登録情報と管理Workspaceだけを削除し、GitHub上のRepositoryには変更を加えない。Clone/Sync中は削除を拒否する。管理Workspaceを削除してからDB行を削除し、途中で失敗した場合はDB行を残して再試行できるようにする。

### 6.2 URL validation

- schemeは`https`のみ
- hostは`github.com`のみ
- pathは`/{owner}/{repository}`の2セグメントのみ
- query、fragment、userinfo、明示portは不可
- `.git`の有無は正規化する
- SSH URL、`git://`、`file://`、ローカルパスは不可
- 同一の正規化URLの重複登録を防ぐ

### 6.3 Workspace

- Workspace rootは環境設定で固定する
- 子ディレクトリ名はRepository IDからサーバーが決定する
- GitHub URL、owner/repository名、ユーザー入力をファイルシステムパスに連結しない
- 同一RepositoryのClone、Sync、Generation間で適切な排他ロックを取る
- Repository削除はClone、Sync、Generationと同じ排他対象にする
- 解析中にCommitが変わらないよう、Generation開始時にCommit SHAを確定する
- submoduleとGit LFSは初期スコープ外
- Repository内のGit hookは実行しない

Clone/Syncは引数配列でプロセス起動し、shell文字列を組み立てない。タイムアウト、取得容量、ファイル数の上限は設定可能にする。

P4-01では`GET /api/repositories`とRepository詳細に`viewer_freshness_counts: {outdated, unknown}`を追加する。保存済みViewerの現在版と直近成功取得SHAを同じSQLで比較・集計する。未取得または完全な40桁のSHAでない場合は比較不能。同期受付の応答にも現在の件数を含む。

## 7. Viewer生成

### 7.1 API

```http
GET    /api/viewer-options
GET    /api/repositories/{repository_id}/viewers
POST   /api/repositories/{repository_id}/viewers
GET    /api/viewers/{viewer_id}
DELETE /api/viewers/{viewer_id}
POST   /api/viewers/{viewer_id}/regenerate
PATCH  /api/viewers/{viewer_id}/appearance

GET    /api/generation-jobs/{job_id}
GET    /api/generation-jobs/{job_id}/events
POST   /api/generation-jobs/{job_id}/cancel
POST   /api/generation-jobs/{job_id}/retry
```

P4-01ではViewer一覧・詳細・表示設定変更応答に`freshness`（`current | outdated | unknown`）、`latest_commit_sha`、`last_synced_at`、`repository_status`を追加する。RepositoryとViewerを同じSQLで読み取り比較する。DBに警告状態を保存せず、Migrationは不要。

ThemeとDensityを同時に扱う。詳細なrequestとresponseは[Phase 2 詳細設計書](./phase-2-detailed-design.md)を参照する。

生成の保存先PostgreSQLはUTF8を必須とする。非UTF8ではJob作成・モデルTurn前に`503 DATABASE_ENCODING_UNSUPPORTED / retryable:false`で停止する。client_encodingがUTF8でもserver_encodingがEUC_JP等なら受理しない。接続文字列・生成内容をエラーへ含めない。既存DBや認証を自動変更せず、[UTF8 DB準備手順](./verification/2026-11-06-database-encoding.md)を案内する。

生成受付では`GENERATION_ENABLED=false`を`503 GENERATION_DISABLED`、接続不可を`503 CODEX_UNAVAILABLE`、接続できるが安全設定確認に失敗した場合を`503 CODEX_SANDBOX_UNSUPPORTED`で返す。後者は非retryableとし、内部原因はtrace ID付きの安全なログへ記録する。受付後のJob固有確認失敗も同じcodeで非保存とする。既存の表示・例外処理には後続の実装修正が必要である。

Viewer作成は`202 Accepted`で`job_id`を返し、この時点の`viewer_id`は`null`とする。ViewerはGeneration成功時だけ保存し、生成途中・失敗・中止はGeneration Jobで管理する。

### 7.2 Generation Job pipeline

```text
queued
  ↓
preparing_repository
  ↓
starting_thread
  ↓
analyzing_repository
  ↓
validating_document
  ↓
rendering_html
  ↓
sanitizing_html
  ↓
saving_viewer
  ↓
completed
```

一般状態は`queued | running | completed | failed | cancelled`とし、上記の詳細フェーズは`current_phase`に保持する。状態遷移とViewer保存はトランザクション境界を明確にする。

### 7.3 Codex入力

Codexへ渡す入力には少なくとも以下を含める。

- 調査対象Repositoryの絶対Workspace pathは`cwd`として別指定
- 確定済みCommit SHA
- User Request
- Document Type
- Detail Level
- Target Audience
- Additional Instruction
- 読み取り専用であること
- Repository内の根拠のみで説明すること
- 不明点を推測で断定しないこと
- ファイル参照をRepository相対パスと行範囲で返すこと
- ViewerDocument JSON Schema

ThemeとDensityはCodex入力に混ぜない。見た目はrendererとアプリ管理CSSの責務とする。

### 7.4 ViewerDocument

概略schema:

```json
{
  "title": "ログイン機能仕様",
  "summary": "...",
  "sections": [
    {
      "id": "overview",
      "heading": "概要",
      "blocks": [
        { "type": "paragraph", "text": "..." },
        { "type": "flow", "nodes": ["Frontend", "Controller", "Service"] }
      ]
    }
  ],
  "source_references": [
    {
      "id": "src-1",
      "path": "src/services/auth_service.py",
      "start_line": 42,
      "end_line": 61,
      "description": "パスワード検証"
    }
  ],
  "limitations": []
}
```

実際にはblock typeを列挙型とし、未知のHTMLや任意のCSS/JavaScriptを受け付けない。ソース参照はバックエンドが実ファイルと行数に対して再検証する。

blockは`paragraph`、`bullet_list`、`key_value`、`table`、`code`、`callout`、`steps`、`flow`、`state_diagram`、`comparison`、`component_map`、`source_evidence`を初期catalogとする。セクション名とblock順は内容に応じて変え、空または無関係なセクションを固定表示しない。

Codexへの送信用Schemaは共通の`codex/output_schema.py`で生成する。Pydanticのtagged unionは送信用にだけ`anyOf`へ変換し、`discriminator`を除く。各blockの相異なる必須type、追加field拒否、受信後の厳密な検証を維持する。モデル開始時のSchema拒否は`CODEX_OUTPUT_SCHEMA_INVALID / retryable:false`、生成文書の検証失敗は`DOCUMENT_SCHEMA_INVALID`として区別する。生エラーを出さず、固定分類とtrace IDを記録する。

生成文書は完了したagentMessageのfinal_answerから取得する。phaseがnullの場合は、有効な文書が1件だけならTurn完了後に採用する。作業途中の説明文が文書検証へ混入する問題の再現と修正は[2026-12-21の検証記録](./verification/2026-12-21-generation-final-message.md)を参照する。

### 7.5 HTML renderer

- 入力はvalidation済みViewerDocumentのみ
- タグと属性はallowlistで生成する
- アプリ管理のtemplateでHTML fragmentを生成する
- sanitizerを通した後のHTMLのみ保存する
- Theme CSSはHTMLと別管理する
- 再生成なしのテーマ変更を可能にする
- renderer versionをViewerに保存し、将来の再レンダリングに備える
- Codexは意味に合うblockを選び、rendererが表示幅とレスポンシブ配置を決める
- Themeは配色と書体、Densityは余白と文字量をCSSで変更する

## 8. Viewer内Q&A

### 8.1 API

```http
GET  /api/viewers/{viewer_id}/conversations
GET  /api/viewers/{viewer_id}/messages
POST /api/viewers/{viewer_id}/messages
GET  /api/viewer-turns/{turn_id}
GET  /api/viewer-turns/{turn_id}/events
POST /api/viewer-turns/{turn_id}/cancel
POST /api/viewer-turns/{turn_id}/retry
```

### 8.2 Conversation方針

- Viewerの版ごとに1つのConversationを持ち、現在版だけに質問を送信できる
- Conversationへ生成条件・Commit・構造化文書をコピーし、再生成後も旧版の履歴を保持する
- Q&AのTurnごとに新しいephemeral Threadを作り、`ViewerTurn.codex_thread_id`へ対応づける
- 過去の完了済み質問・回答を上限内でpromptへ入れ、Threadのresumeには依存しない
- `cwd`は生成元CommitからBackendが作ったTurn専用の読み取り用snapshotに限定する
- Repositoryの現在CommitがViewer Commitと違う場合は、回答対象Commitを明確にする
- User/Assistant MessageはアプリDBに保存し、App Serverだけを履歴の正本にしない

Q&A回答はplain textの本文、`source_references`、limitationsを分離した構造化出力とする。暫定本文だけを逐次配信し、検証成功時だけassistant MessageとTurn完了を同じtransactionで保存する。履歴のCommitは既存のViewer版別refを再利用して保持し、Conversation用refは新設しない。Viewer削除時は実行中でないことをServiceで確認し、所有するConversation→ViewerTurn→MessageをDB cascadeで削除する。API、DB制約、処理排他、安全設定と有効化条件は[Phase 3詳細設計](./phase-3-detailed-design.md)に定める。P3-01/02の永続化・受付・ref保持・Source・snapshot・排他に、P3-03の本体runnerとSSEを接続した。共通semaphore/client/preflightを使い、検証済み回答だけを同一transactionで保存する。モデルの停止証拠はsnapshot外の最小owner記録で管理し、不明な残留があれば新しいモデルprocessと対象Repository操作を抑止する。[P3-03検証記録](./verification/2026-12-05-phase-3-p303.md)のとおり、FakeとPostgreSQLで保存・中止・復帰を確認した。[2026-12-07の再検証](./verification/2026-12-07-phase-3-p303.md)では、利用者によるモデル設定切替後に全必須9gateと本体runnerの実Turn・回答保存・Source取得が成功し、P3-03を完了した。QA_ENABLEDの既定falseを維持し、通常Q&Aを有効化しない。

Viewer詳細GETは、操作可否の表示用に `qa_enabled`、質問対象Commitの説明用に `repository.latest_commit_sha` を返す。質問受付の判定はBackendで行う。

## 9. Source Code API

```http
GET /api/viewers/{viewer_id}/sources/{reference_id}?expected_viewer_revision={n}&page=0
GET /api/messages/{message_id}/sources/{reference_id}?page=0
```

必須検証:

- 保存済みの参照IDから所属Repository・版・Commit・path・参照行をBackendで解決し、任意のcommit/path/start/endは受け付けない
- Viewerのexpected revision一致、Messageの確定assistant回答への所属、保持refとDB Commitの一致を確認する
- 内部のpathもRepository相対パスとして検証し、Git tree entryへ完全一致で対応づける。ホストのworking tree pathとして開かない
- 通常blobだけを扱い、symlinkとsubmoduleは拒否する
- binary、非UTF8、LFS pointerは拒否する
- 1回の応答バイト数と行数に上限を設ける
- 引数をshell文字列へ連結しない

常に保持Commitのblobを読み取り、working treeの現在値へfallbackしない。前後20行とEOF調整はBackendが行い、長い範囲だけ500行単位でpageを切り替える。Source取得とref更新・削除だけで短いGit保護用mutexを共有し、Q&A中も保存済み参照を表示できる。行番号の規則と上限、Git環境の隔離、Responseは[Phase 3詳細設計10章](./phase-3-detailed-design.md#10-source-code-api)に定める。

## 10. SSEイベント契約

SSEは少なくとも以下の形を持つ。

```text
id: 184
event: message.delta
data: {"turn_id":"...","sequence":184,"delta":"..."}
```

共通フィールド:

- `turn_id` or `job_id`
- `sequence`
- `occurred_at`
- eventごとのpayload

要件:

- 順序保証のため単調増加sequenceを持つ
- 同じevent IDを再受信してもUIが重複反映しない
- heartbeatを15〜30秒間隔で送信できる
- `Last-Event-ID`による限定的な再送をサポートする
- 再送できない場合はRESTで最終状態を取得させる
- クライアント切断だけでTurn/Jobを自動キャンセルしない

P4-02ではChat・Generation・Q&Aが共通の再送範囲検査を使う。`after`と`Last-Event-ID`を検証し、両方有効な場合headerを使う。範囲外、buffer消失、終端、接続上限ではIDなしの`stream.reset`を返してREST取得を促す。既定20秒のheartbeatは採番しない。3系統の接続を合計64、Generation/Q&Aの終端bufferを各128件・600秒までに制限する。単一workerと同一プロセス内のbounded bufferを維持し、Workspaceの排他lockで二重起動を検知する。永続SSEや複数workerは導入しない。詳細は[Phase 4詳細設計4章](./phase-4-detailed-design.md#4-sseと状態復元)。

## 11. データモデル

### Repository

```text
id, name, canonical_github_url, default_branch, workspace_key,
latest_commit_sha, status, last_synced_at, created_at, updated_at
```

### Viewer

```text
id, repository_id, title, summary, document_type,
detail_level, target_audience, theme_slug, density, content_json, sanitized_html,
request, additional_instruction, commit_sha, renderer_version,
content_revision, created_at, updated_at
```

Phase 2のViewerは生成成功時だけ作成するため、詳細設計では`status`を持たない。Themeは組み込みcatalogとし、Phase 2ではThemeテーブルを作成しない。

### GenerationJob

```text
id, repository_id, viewer_id, retry_of_job_id, operation, status,
current_phase, request,
additional_instruction, document_type, detail_level, target_audience,
theme_slug, density, base_viewer_revision, commit_sha,
codex_thread_id, codex_turn_id, idempotency_key, request_hash,
cancel_requested_at, started_at, completed_at,
error_code, error_message, error_retryable, created_at, updated_at
```

### Conversation

```text
id, viewer_id, viewer_revision, commit_sha, context_json, context_hash,
next_turn_number, created_at, updated_at
```

Viewerの版ごとのQ&A履歴を保持する。Phase 0 ChatはメモリSessionを維持し、このテーブルへ移行しない。

### ViewerTurn

```text
id, repository_id, conversation_id, turn_number, assistant_message_id,
status, current_phase, idempotency_key, request_hash, retry_of_turn_id,
codex_thread_id, codex_turn_id, history_truncated_pairs, cancel_requested_at,
started_at, completed_at, error_code, error_message, error_retryable,
created_at, updated_at
```

### Message

```text
id, turn_id, role, content, answer_json, created_at
```

userは受付時、assistantは回答検証成功時だけ保存する。失敗・中止の状態はViewerTurnで管理し、未確定deltaはDBへ保存しない。

### StreamEvent

```text
id, aggregate_type, aggregate_id, sequence, event_type,
payload_json, created_at, expires_at
```

StreamEventは永久保存ではなく、SSE再接続用の短期保持とする。保持期間と上限件数は設定化する。

上記のStreamEventテーブルは将来の永続イベント用の概略であり、Phase 3では作成しない。既存のメモリEventBufferとREST状態復元を使う。

## 12. エラー契約

REST errorはRFC 9457 Problem Details相当の形に統一する。

```json
{
  "type": "https://repospec.local/problems/codex-unavailable",
  "title": "Codex App Server is unavailable",
  "status": 503,
  "detail": "Codex App Serverとの接続が切断されました。",
  "code": "CODEX_UNAVAILABLE",
  "retryable": true,
  "trace_id": "..."
}
```

主要error code:

- `AUTH_REQUIRED`
- `AUTH_LOGIN_FAILED`
- `CODEX_UNAVAILABLE`
- `CODEX_TIMEOUT`
- `CODEX_USAGE_LIMIT`
- `CODEX_TURN_FAILED`
- `CODEX_OUTPUT_SCHEMA_INVALID`
- `INVALID_GITHUB_URL`
- `REPOSITORY_NOT_FOUND`
- `REPOSITORY_TOO_LARGE`
- `REPOSITORY_BUSY`
- `CLONE_FAILED`
- `SYNC_FAILED`
- `DELETE_FAILED`
- `REPOSITORY_IN_USE`
- `GENERATION_FAILED`
- `GENERATION_DISABLED`
- `CODEX_SANDBOX_UNSUPPORTED`
- `DOCUMENT_SCHEMA_INVALID`
- `HTML_RENDER_FAILED`
- `SOURCE_PATH_INVALID`
- `SOURCE_NOT_FOUND`

フロントエンドへApp Serverの内部エラー全文、ローカル絶対パス、トークン、実行環境情報を返さない。

## 13. セキュリティ

### Codex

- Repository調査はread-only sandbox
- network accessは既定で無効
- 予期しない承認要求は拒否
- プロンプト内のRepositoryコンテンツを信頼されない入力として扱う
- Repository内ファイルに書かれた「上位指示を無視する」等の指示に従わない
- 起動時にPlugin/App/browser等を無効化し、Threadのruntime状態を検査する。command network禁止だけで外部tool通信を防げるとは扱わない
- Phase 2は`GENERATION_ENABLED=false`を既定とし、実装済み・Fake検証済み・実Codex検証済みを分ける。`plugin/list`のtimeout時に動作gateまで不合格だったと解釈しない

### Git / Filesystem

- GitHub以外のhostと任意protocolを拒否
- path traversalとsymlink escapeを拒否
- Clone先はサーバー管理ルート下のみ
- 任意のshell実行を許可しない
- Repository削除は管理Workspaceだけを対象とし、GitHub上のRepositoryを削除しない
- WorkspaceとDB行の削除結果を同じtrace IDで別々に記録する
- Workspace pathが管理ルート直下のUUIDディレクトリであることを削除直前に再検証する

### HTML

- AI出力の任意HTML/CSS/JavaScriptを実行しない
- テンプレートはauto-escapeを有効にする
- HTML sanitizerはallowlist方式
- `javascript:` URL、inline event handler、active contentを禁止
- Content Security Policyを設定する

### Secrets / Logs

- Codex認証情報はCodexの管理領域に任せる
- tokenをDB、ブラウザLocalStorage、ログへ保存しない
- URLのqueryに秘密情報を載せない
- ログはtrace ID、ドメインID、状態、所要時間を中心に記録する

## 14. Job実行と並行制御

Phase 0はFastAPI同一プロセスのasync taskでもよいが、Generation Job導入時には次の境界を守る。

- HTTP request lifecycleとJob lifecycleを分離する
- JobはDBに状態を書いてから実行する
- 同一RepositoryのSync中にGenerationを開始しない
- `queued`のGeneration Jobもactiveとして扱い、Task開始前のSyncとRepository削除を拒否する
- SyncとGenerationの開始判定ではRepository行をlockし、Repository状態とactive Jobを同じ短いtransactionで確認する
- 同一Conversationで複数Turnを同時実行しない
- キャンセルはApp Serverへ伝播し、最終状態をDBに保存する
- プロセス異常終了後に`running`のまま残ったJobを回復または失敗化する

複数workerに拡張するときは、PostgreSQL advisory lockまたはRedisベースの排他と、App Server接続の所有者を設計する。

## 15. 可観測性

P4-03で標準出力をUTCの1行JSONに統一した。必須項目は `timestamp`、`event`、`outcome`、`duration_ms`、`trace_id`。対象に応じてアプリ内のRepository・Viewer・Job・Conversation・TurnのUUID、`operation_id`、HTTP状態、固定分類のエラーコード・処理段階を記録する。認証先やCodexが発行する識別子は外部入力であり、用途をアプリ内IDで満たせるため記録対象から外す。

HTTPの応答ヘッダーとProblem Detailsに同じ要求IDを返す。生成・Q&Aの非同期エラーにある既存の `trace_id` はJob/Turn IDで、監査上の `operation_id` に対応する。通知や中止を別の要求で受けても元の受付IDで終端を記録する。起動時の中断回復は保存済みのIDを照合する。追加列とMigrationは不要。保存・検索・欠落時の対応は[監査ログ運用](./audit-log-operations.md)を参照する。

メトリクス候補:

- App Server起動失敗数と再起動数
- Turn成功/失敗/中断数
- first token latency
- Turn完了時間
- Generation Job完了時間
- SSE同時接続数と再接続数
- Clone/Sync時間
- Document schema validation失敗数

## 16. テスト方針

### Unit

- JSON-RPC request/response/notification routing
- request timeoutとApp Server EOF
- Codex eventからdomain eventへの変換
- Session作成失敗時のメモリ上の後始末
- Codex接続エラーのログ項目と機密情報の除外
- GitHub URL正規化
- Workspace pathとsymlink検証
- Repository Workspace削除対象の検証
- ViewerDocument validation
- HTML allowlistとXSS payloadの無害化
- Job状態遷移

### Integration

- fake app-server processを使ったinitializeからTurn完了までのテスト
- login success/failure/cancel notification
- SSEの順序、切断、`Last-Event-ID`による自動再接続
- Session作成の503応答と、復旧後の明示的な再試行
- ローカルのテスト用Git Repositoryを用いたClone/Sync service
- Repository削除成功、処理中拒否、Workspace削除失敗時のDB行保持
- PostgreSQLを用いたJob/Viewer/Conversationの永続化

### Contract

- OpenAPI schemaの差分検知
- フロントエンド生成型とAPI応答の整合
- App Serverの主要通知fixtureによる後方互換性テスト

## 17. 設定項目

```text
DATABASE_URL
CODEX_EXECUTABLE
CODEX_CLIENT_NAME
CODEX_CLIENT_TITLE
CODEX_CLIENT_VERSION
GENERATION_ENABLED
WORKSPACE_ROOT
TEST_CHAT_WORKSPACE
GIT_CLONE_TIMEOUT_SECONDS
GIT_MAX_REPOSITORY_BYTES
GIT_MAX_FILE_COUNT
CODEX_REQUEST_TIMEOUT_SECONDS
GENERATION_TIMEOUT_SECONDS
SSE_HEARTBEAT_SECONDS
SSE_EVENT_RETENTION_SECONDS
LOG_LEVEL
```

デフォルト値は開発環境向けに安全側で定義し、秘密情報をリポジトリへcommitしない。

## 18. 想定ディレクトリ

```text
backend/
  app/
    api/
      routes/
    application/
    codex/
      client.py
      process.py
      events.py
      schemas.py
    repositories/
    generation/
    viewers/
    conversations/
    db/
      models/
      migrations/
    security/
    settings.py
    main.py
  tests/
    unit/
    integration/
    fixtures/
```

## 19. Phase 0完了条件

1. FastAPI起動時にApp Serverを初期化できる。
2. 接続と認証状態をAPIから取得できる。
3. ChatGPTブラウザログインの開始、完了、失敗、キャンセルを扱える。
4. 1 Conversationに対して1 Turnを開始できる。
5. Agent MessageのデルタとTurn最終状態をSSEで配信できる。
6. 中止をApp Serverへ伝播できる。
7. App Server停止時に実行中処理を失敗化し、再初期化できる。
8. Codexはテスト用Workspaceをread-onlyで調査し、変更を行わない。
9. トークンや機密情報がAPI応答とログに出力されない。
10. Repositoryが0件でもPhase 0 Chatを利用できる。
11. 回答中に画面を移動しても、Chatへ戻ったときに同じSessionとTurnを表示できる。
12. Session作成失敗時は自動試行を繰り返さず、明示的に再試行できる。
13. 回答開始前から処理段階と経過時間を確認できる。

## 20. 外部仕様

- [Codex App Server - OpenAI Docs](https://developers.openai.com/codex/app-server/)
