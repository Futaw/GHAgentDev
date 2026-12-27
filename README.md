# RepoSpec Viewer

GitHub RepositoryのソースコードをCodex App Serverで調査し、読みやすい仕様書として閲覧するためのWebアプリです。Phase 0のReact → FastAPI → Codex App Server接続と最小チャット、およびPhase 1のPublic GitHub Repository管理を実装しています。

## 利用できる機能

- FastAPI起動時の`codex app-server`子プロセス起動と再接続
- ChatGPT認証状態の確認、ブラウザログイン、キャンセル、ログアウトAPI
- 読み取り専用WorkspaceでのThread/Turn開始
- Agent MessageのSSEストリーミング
- Turnの完了、失敗、中止表示
- App Server停止時の診断と自動再初期化
- Public GitHub Repository URLの登録、正規化、重複防止
- 管理Workspaceへの非同期Cloneと状態表示
- Repository一覧、Dashboard、最新コードの取得
- Repositoryの登録解除とローカル管理Workspaceの安全な削除
- Default Branch、Commit SHA、最終同期日時のPostgreSQL保存
- 容量・ファイル数・timeout制限とRepository単位の排他制御

Viewerの生成・保存・再生成・中止・削除を実装し、ローカル環境でPhase 2の完了確認を行いました。[検証結果と対象範囲](docs/verification/2026-11-09-phase-2-acceptance.md)を参照してください。

Phase 3のViewer内Q&AとSource Code Viewerは[詳細設計v1.3](docs/phase-3-detailed-design.md)にまとめています。既存の版別refの再利用、参照IDによるソース表示、2方式の画面構成に加え、Phase 2と共通のSchema・JSONL受信・失敗分類を使います。[P3-00の方式検証](docs/verification/2026-11-29-phase-3-p300.md)は完了し、snapshotとQaAnswerの実Turnを確認しました。[P3-01](docs/verification/2026-11-30-phase-3-p301.md)で永続化と履歴API、受付の内部契約を追加しました。[P3-02](docs/verification/2026-11-30-phase-3-p302.md)ではCommit保持・Source API・snapshot・横断排他を実装しました。実行runnerと画面は未接続で、新規Q&Aは無効のままです。

## 必要な環境

- Python 3.12以上
- Node.js 24
- Codex CLI（`codex`コマンド）
- Codex CLIで利用可能なChatGPTアカウント
- PostgreSQL（Databaseの文字コードはUTF8）

## セットアップ

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp .env.example .env
npm --prefix frontend install
```

`.env`の`DATABASE_URL`に作成済みPostgreSQL Databaseの接続先を、`TEST_CHAT_WORKSPACE`にはCodexが読み取り可能なテスト用ディレクトリを指定します。Phase 0のTurnは`approvalPolicy: never`、`readOnly` sandbox、network無効で実行されます。現在のローカルCLI schemaでは読み取りルートの追加制限を指定できないため、信頼できるローカル・単一ユーザー環境だけで使用してください。

Viewer生成には、PostgreSQLのserver_encodingがUTF8であることが必要です。client_encodingだけの変更では対応できません。既存DBがEUC_JP等の場合は、[旧DBを残してUTF8 DBを用意する手順](docs/verification/2026-11-06-database-encoding.md)を参照してください。

初回起動時とschema更新時はMigrationを明示的に実行します。アプリ起動時には自動Migrationしません。

```bash
source .venv/bin/activate
alembic upgrade head
```

## 起動

ターミナルを2つ開いて、それぞれ次を実行します。

```bash
source .venv/bin/activate
uvicorn backend.app.main:app --workers 1 --no-access-log
```

Backendは監査記録を標準出力にJSONで出します。障害時は応答の `X-Trace-ID` から該当の処理を確認できます。[監査ログの確認と保管](docs/audit-log-operations.md)を参照してください。

`WORKSPACE_ROOT`がRepository内の`.data/workspaces`である場合、`--reload`は付けないでください。CloneしたファイルをUvicornがソースコードの変更として検知し、実行中のCloneを中断するためです。

```bash
npm --prefix frontend run dev
```

ブラウザで`http://localhost:5173`を開きます。API仕様は`http://127.0.0.1:8000/docs`で確認できます。

## テスト

```bash
source .venv/bin/activate
pytest
npm --prefix frontend run lint
npm --prefix frontend test
npm --prefix frontend run build
```

BackendテストはSQLiteとローカルbare Git Repositoryをtest seamとして使用します。Codex App ServerとのJSONL結合テストはfake app-serverを使用するため、ChatGPT認証や外部通信なしで実行できます。PostgreSQL用Migrationは`alembic upgrade head --sql`でも確認できます。

## 仕様書

- [概要仕様](./docs/README.md)
- [バックエンド仕様](./docs/backend-spec.md)
- [フロントエンド仕様](./docs/frontend-spec.md)
- [Phase 0 Chat進捗・画面移動対応 詳細設計書](./docs/phase-0-chat-recovery-detailed-design.md)
- [Phase 1 詳細設計書](./docs/phase-1-detailed-design.md)
- [Phase 0・1 手動テストガイド](./docs/phase-0-1-manual-test-guide.md)
- [Phase 2 手動テストガイド](./docs/phase-2-manual-test-guide.md)
