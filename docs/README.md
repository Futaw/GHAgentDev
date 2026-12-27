# RepoSpec Viewer 概要仕様

- 文書バージョン: v0.13
- 更新日: 2026-11-30
- ステータス: 初期設計

本文書は、システム境界、主要責務、実装順序を確定するための大枠仕様である。画面の視覚デザイン、全APIの厳密なDTO、DBのDDL、Codexへ渡す完成プロンプトは、対応フェーズの開始時に詳細化する。

## 1. プロダクトの目的

RepoSpec Viewerは、GitHubリポジトリのソースコードをCodex App Serverに調査させ、ユーザーが指定した機能や処理について、読みやすいHTML仕様書を生成・保存・閲覧できるWebアプリである。

中心となる成果物はチャットではなくViewerである。チャットは、Viewerの内容や根拠となるソースコードへ追加質問するための補助機能と位置づける。

## 2. 初期設計の前提

- フロントエンド: React + TypeScript + Vite
- バックエンド: Python + FastAPI
- AI実行基盤: Codex App Server
- 永続化: PostgreSQL
- ブラウザへの逐次配信: SSE
- 対象Repository: MVPではPublic GitHub Repositoryのみ
- Repositoryに対するCodexの権限: 読み取り専用
- 検索方式: MVPではRAGやVector Databaseを使用しない
- 実行形態: 初期版はローカル・単一ユーザーを前提とする

最後の「ローカル・単一ユーザー」は重要な制約である。Codex App Serverが管理するChatGPT認証とローカルWorkspaceを、最初から複数ユーザー間で共有しない。リモート公開やSaaS化は、別途「アプリ独自認証」「ユーザーごとの認証情報隔離」「App Serverプロセス分離」を設計してから行う。

## 3. システム境界

```mermaid
flowchart LR
    U["User"] --> FE["React Frontend"]
    FE -->|"REST / SSE"| API["FastAPI Backend"]
    API -->|"JSON-RPC over stdio"| CAS["Codex App Server"]
    CAS -->|"read-only investigation"| WS["Repository Workspace"]
    API --> DB["PostgreSQL"]
    API -->|"clone / fetch"| GH["Public GitHub Repository"]
```

フロントエンドからCodex App Serverへ直接接続しない。FastAPIが認証情報、JSON-RPCのリクエストID、Thread/Turn、承認、エラー、ストリーミングを集約し、ブラウザにはアプリ独自のREST/SSE契約だけを公開する。

## 4. 開発フェーズ

### Phase 0: Codex接続と最小チャット

目的はUIを作り込むことではなく、ブラウザからFastAPIを経由してCodex App Serverの1 Turnを実行できることを確認する。

- App Serverの起動・初期化・終了監視
- ChatGPT認証状態の取得とログイン開始
- 最小のThread作成とTurn実行
- AgentメッセージのSSE表示
- 送信受付、処理中、回答中、再接続、完了、失敗、キャンセルの表示
- 回答中に画面を移動した後の一時Session復帰
- Codexの作業対象は設定されたテスト用Workspace、権限はread-only

Phase 0 Chatは登録済みRepositoryではなく、環境設定の`TEST_CHAT_WORKSPACE`を対象とする。Repositoryが0件でもSessionを作成し、質問を送信できる。

完了条件:

1. 未認証と認証済みをUIで判別できる。
2. テキストを1件送信し、回答を逐次表示できる。
3. 途中で切断・失敗しても、UIが固まらず再試行できる。
4. App Serverを再起動した後も、バックエンドが再初期化できる。
5. 日本語IMEの変換確定に使うEnterでは送信せず、変換完了後のEnterまたは送信ボタンで送信できる。
6. 回答中に別画面へ移動してもTurnを継続し、Chatへ戻ったときに同じSessionへ復帰できる。
7. Session作成が失敗した場合は自動試行を繰り返さず、失敗理由と再試行操作を表示できる。

### Phase 1: Repository管理

- GitHub URL登録
- 入力URLの厳密な検証
- 管理対象ディレクトリへのClone
- Repository一覧・詳細・同期
- Repositoryの登録解除と管理Workspaceの削除
- Branch、Commit SHA、最終同期日時の保存
- Repository単位の排他制御

### Phase 2: Viewer生成と保存

- 生成対象、文書種別、詳細度、対象読者、テーマ、追加指示の入力
- Generation Jobの作成
- CodexによるRepository調査
- 構造化されたViewer Documentの生成
- 検証済みHTMLの生成と保存
- Viewer一覧・詳細・削除・テーマ変更・再生成

Phase 2の生成・検証・保存はPR #24でmainへマージ済みである。[Phase 2詳細設計v1.3](./phase-2-detailed-design.md)に基づき、起動時の外部機能無効化、cwd別の設定・requirements、ThreadのProfile・root・全pageのfeature/MCP検査と、3分類のエラー表示を実装した。既存のstdio App ServerとJob固有Permission Profileを維持し、`plugin/list`と`disabledPluginIds`へ依存しない。

2026-11-03の実Codex事前確認では、専用homeのThread検査、変更とcommand通信のOS拒否は確認できた。一方、canonical Profileでも対象外の非機密sentinelを読めたため、読み取り範囲gateは不合格である。実ユーザー設定の検査もshell環境mergeで停止し、認証付きTurn・実生成は未実行である。`GENERATION_ENABLED`の既定値falseと実際の`.env`を維持し、生成は有効化しない。合否、証拠種別と未実施事項は[安全性検証記録](./verification/2026-11-03-generation-safety.md)に記載する。

2026-11-04には、一時領域への明示的なdenyを追加し、一時領域外の専用fixtureも含む読取り検査を拡充した。実CLIの読取り範囲、非変更、command通信拒否、専用homeのThread検査は合格したが、実ユーザー設定のshell環境mergeは未解決で、実Turnは未実行である。生成無効を維持する。詳細は[一時領域読取り修正の記録](./verification/2026-11-04-generation-temp-deny.md)を参照する。

2026-11-05には、shell環境の最終PATH allowlist、CLI同梱tool pathの固定検査、正規のuserMessage通知、ViewerとJobの保存順序を修正した。実Codexの全必須安全gateと、専用PostgreSQL schemaでの実Viewer生成・保存、Phase 0の実Chat回帰を確認した。通常アプリの生成は無効のままであり、通常画面での生成開始を含む最終確認とユーザーによる有効化は残る。[今回の記録](./verification/2026-11-05-generation-shell.md)を参照する。

2026-11-06の通常画面確認では、EUC_JPのDBでUnicode変換エラー22P05が発生し、Viewer保存が停止した。生成前のUTF8検査と専用エラーを追加し、旧DBを残して新しいUTF8 DBを用意する手順をまとめた。DB切替後の画面E2Eは未完了。[文字コード検証記録](./verification/2026-11-06-database-encoding.md)を参照する。

2026-11-09には、利用者がUTF8 DBへ切り替えて生成を再有効化し、通常画面からの生成・保存・再生成に成功した。中止結果がfailedになる不具合とMobile表の列幅を修正した。修正を取り込んだ通常Backendでの中止・再試行、画面からの削除確定は残る。[通常画面の検証記録](./verification/2026-11-09-viewer-ui-verification.md)を参照する。

その後、PR #32マージ・通常Backend再起動後に、中止のcancelled表示、同条件再試行による保存、試験用Viewerの画面からの削除とDashboard復帰を確認した。回帰テストと実CLIの必須9gateも合格し、ローカル・単一ユーザー・Public Repository・固定CLIの対象範囲でPhase 2を完了した。[最終受入記録](./verification/2026-11-09-phase-2-acceptance.md)に、証拠種別とPhase 3以降の課題を記載する。

2026-11-27には、実生成で送信用Schemaの`oneOf`が拒否される問題を修正した。送信時にだけ`anyOf`を使い、受信後の検証は維持する。Schema拒否は専用の非再試行エラーとして表示・記録する。隔離PostgreSQLでの実生成・保存と安全性9gateを確認し、通常画面への適用後確認は分けて扱う。[修正と検証の記録](./verification/2026-11-27-output-schema.md)を参照する。

2026-11-29には、64KiB超のCodex通知でreaderだけが停止する不具合を修正した。JSONLの上限付き受信、読取異常時の切断伝播、pipeの破棄と停止確認、元の失敗codeの保持を追加した。[大容量JSONLの検証記録](./verification/2026-11-29-jsonl-transport.md)に、Fakeでの大容量生成保存と実CLIの安全性回帰を分けて記載する。

### Phase 3: Viewer内Q&A

- Viewer右ペインでの質問
- ViewerごとのConversationとMessage保存
- 回答ストリーミング
- 参照ファイル・行範囲の表示
- Source Code Viewer

[Phase 3詳細設計v1.3](./phase-3-detailed-design.md)に、版別Conversation、固定Commitのsnapshot、参照IDによるSource取得、右ペイン/タブの2方式とDB cascade削除を定義した。Phase 2と共通のSchema生成、JSONL受信・停止確認、失敗分類を引き継ぐ。データモデルや画面構成への変更はない。[P3-00の方式検証](./verification/2026-11-29-phase-3-p300.md)では、固定Commit snapshot、QaAnswerの実Turn受理、本文の逐次抽出とsnapshot cwdの安全検査を確認した。続く[P3-01](./verification/2026-11-30-phase-3-p301.md)で3テーブル、履歴RESTと受付・中止・再試行の内部契約を追加した。[P3-02](./verification/2026-11-30-phase-3-p302.md)で旧ref保持/復旧、Source API、本体snapshotと横断排他を追加した。[P3-03](./verification/2026-12-05-phase-3-p303.md)で本体runner、検証済み回答の保存、中止、SSEと起動回復を接続した。[2026-12-07の再検証](./verification/2026-12-07-phase-3-p303.md)で、利用者によるモデル設定切替後に全必須9gateと本体runnerの実Turnが成功した。固定Commitの実読取り、本文の逐次配信、検証済み回答の保存、保存参照IDからのSource取得と後始末を確認し、P3-03を完了した。[P3-04](./verification/2026-12-07-phase-3-p304.md)で質問ペイン・タブ、履歴・実行状態の復帰、Source Code Viewerを接続した。[P3-05](./verification/2026-12-07-phase-3-p305.md)でChrome・実モデル・専用PostgreSQLをつないだ受入確認と必須9項目の安全性検査が成功した。通常環境の有効化と利用者受入は[手動受入ガイド](./phase-3-manual-test-guide.md)を参照する。

### Phase 4: 品質と運用

- 古いCommitから生成されたViewerの警告
- SSE再接続とイベント取りこぼし対策
- 監査ログと機密情報マスキング
- E2Eテスト
- 大規模Repositoryのタイムアウト・キャンセル・容量制限

[Phase 4詳細設計](./phase-4-detailed-design.md)に実装順序と完了条件を定める。P4-01では取得済みCommitとViewer生成元の比較を3画面に追加し、同期・再生成後の表示と固定Commitの履歴保持を検証した（[P4-01検証記録](./verification/2026-12-22-phase-4-p401.md)）。P4-02ではChatの再読み込み復帰・送信の重複防止、3系統のSSE resetとREST復元、単一workerのWorkspace所有権を実装した（[P4-02検証記録](./verification/2026-12-23-phase-4-p402.md)）。P4-03では受付から非同期処理の確定までを照合できる監査ログと機密情報の出力制限を追加した（[確認と保管](./audit-log-operations.md)・[P4-03検証記録](./verification/2026-12-28-phase-4-p403.md)）。

## 5. Viewerコンテンツ方式

Codexに自由形式のHTML/CSSを直接作らせず、`ViewerDocument`という構造化JSONを正本とする。Codex App ServerのTurnにJSON Schemaを指定し、バックエンドでPydantic検証後にHTMLへレンダリングする。

```text
Codex output (ViewerDocument JSON)
    ↓ Pydantic validation
Trusted renderer template
    ↓ HTML sanitization
Sanitized HTML + Theme CSS
    ↓
Viewer
```

この方式により、テーマ変更をCodexの再実行なしで行え、ソース参照もファイルパス・開始行・終了行の構造化データとして扱える。

Viewer本文は、全ての文書を同じページ構成へ当てはめる方式にはしない。Codexは説明内容に応じてセクションと定義済みblockを選び、アプリのrendererがblockの表示幅、組み合わせ、レスポンシブ配置を決める。

一貫性はページ全体の固定ではなく、次の共通規則で保つ。

- blockごとの見た目と操作
- 見出し、余白、表、code、diagramの表示規則
- Themeによる配色と書体
- Densityによる余白と文字量
- Viewer Header、目次、source参照などの共通shell

Codexは任意のHTML、CSS、JavaScript、座標、class名を出力しない。blockの種類と厳密な契約は[Phase 2 詳細設計書](./phase-2-detailed-design.md)で定義する。

## 6. 主要ドメイン

| ドメイン | 責務 |
|---|---|
| Auth | Codex認証状態、ログイン開始、キャンセル、ログアウト |
| Chat | Phase 0用の最小Conversation、Turn実行、ストリーミング |
| Repository | GitHub URL、Clone、Sync、登録解除、Workspace、Commit SHA |
| Viewer | 生成条件、構造化本文、HTML、テーマ、生成元Commit |
| Generation | Job状態、Codex Thread/Turn、進捗、失敗理由 |
| Conversation | Viewer単位の質問履歴、Codex Threadへの対応 |
| Source Reference | Repository内の相対パス、行範囲、Commit SHA |

## 7. 初期スコープ外

- Private RepositoryとGitHub OAuth
- マルチユーザー/SaaS運用
- Vector Database、Embedding、チャンク管理
- Viewer共有、公開URL、アクセス権管理
- Viewer差分、自動更新、PR連携
- PDF/HTMLエクスポート
- ユーザー定義テーマ
- CodexによるRepositoryの変更

## 8. 仕様書一覧

- [フロントエンド仕様](./frontend-spec.md)
- [フロントエンド用語解説集](./frontend-glossary.md)
- [バックエンド仕様](./backend-spec.md)
- [バックエンド用語解説集](./backend-glossary.md)
- [SQLAlchemy利用ガイド](./sqlalchemy-reference.md)
- [Phase 0 Chat進捗・画面移動対応 詳細設計書](./phase-0-chat-recovery-detailed-design.md)
- [Phase 1 詳細設計書](./phase-1-detailed-design.md)
- [Phase 2 詳細設計書](./phase-2-detailed-design.md)
- [Phase 2 詳細設計の引き継ぎ](./phase-2-design-handoff.md)
- [Phase 3 詳細設計書](./phase-3-detailed-design.md)
- [Phase 4 詳細設計書](./phase-4-detailed-design.md)
- [Phase 0〜3 手動テスト仕様書](./phase-0-3-manual-test-spec.md)
- [Phase 0・1 手動テストガイド](./phase-0-1-manual-test-guide.md)
- [Phase 2 手動テストガイド](./phase-2-manual-test-guide.md)
- [Phase 3 手動受入ガイド](./phase-3-manual-test-guide.md)
- [完成時の画面モック・操作ガイド](./mockups/repospec-viewer-screen-guide.html)

Phaseごとの実装開始前に詳細設計書を追加し、スコープ、状態、API、データ、処理、画面、テスト、完了条件を確定する。

## 9. 要求確定前の論点

1. ローカル単一ユーザー向けを最終形とするか、将来SaaS化するか。
2. UIライブラリはMUIを使うか、shadcn/ui + Tailwind CSSを使うか。本仕様では「コンポーネント層で隔離する」ところまでとする。

Viewerの正本を構造化JSON、HTMLを導出データとする方針はPhase 2で確定した。

Repositoryの初期上限は[Phase 1 詳細設計書](./phase-1-detailed-design.md)で定義し、実装検証後に調整する。

## 10. 外部仕様

- [Codex App Server - OpenAI Docs](https://developers.openai.com/codex/app-server/)
