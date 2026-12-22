# RepoSpec Viewer フロントエンド仕様

- 文書バージョン: v0.11
- 更新日: 2026-11-30
- 対象: React + TypeScript + Vite
- ステータス: 概要設計

本文書では画面の役割、主要状態、画面遷移、API利用方針までを定義する。ピクセル単位のデザイン、全コンポーネントのProps、文言の最終確定は対象Phaseで行う。

用語の意味は[フロントエンド用語解説集](./frontend-glossary.md)を参照する。

## 1. 責務

フロントエンドは、Repositoryの登録・同期・削除、Viewerの生成条件入力、生成進捗の可視化、HTML仕様書の閲覧、Viewerに対する追加質問を担当する。

ブラウザはCodex App ServerやGitを直接操作しない。フロントエンドの外部通信先はFastAPIに限定する。

## 2. 技術構成

| 用途 | 採用技術 |
|---|---|
| UI | React, TypeScript |
| Build | Vite |
| Routing | React Router |
| Server state | TanStack Query |
| Form | React Hook Form + Zodを第一候補 |
| Code display | Phase 3はShikiのtokenをReact要素として描画 |
| HTML sanitization | DOMPurifyを多層防御として使用 |
| Test | Vitest, React Testing Library, Playwright |

UIライブラリは未確定とし、画面から直接ライブラリ固有APIを多用せず、`components/ui`層で吸収する。

## 3. 情報設計とルーティング

| Route | 画面 | 提供フェーズ |
|---|---|---|
| `/login` | Codex認証 | Phase 0 |
| `/chat` | 最小チャット検証画面 | Phase 0 |
| `/repositories` | Repository一覧 | Phase 1 |
| `/repositories/new` | Repository登録 | Phase 1 |
| `/repositories/:repositoryId` | Repository Dashboard | Phase 1 |
| `/repositories/:repositoryId/viewers/new` | Viewer作成 | Phase 2 |
| `/jobs/:jobId` | 生成進捗 | Phase 2 |
| `/viewers/:viewerId` | Viewer閲覧 + Q&A | Phase 2/3 |

認証前の保護Routeへのアクセスは`/login`へ戻す。ただし、一時的な認証状態取得失敗は未認証と同一視せず、「再試行」を表示する。

## 4. Phase 0: 最小チャット

### 4.1 Login画面

表示要素:

- プロダクト名
- Codex利用にChatGPT認証が必要であることの説明
- `ChatGPTでログイン`ボタン
- 認証状態: `checking | unauthenticated | authenticating | authenticated | expired | error`
- ログインキャンセル
- エラーと再試行導線

挙動:

1. 画面表示時に認証状態を取得する。
2. ログイン開始APIから受け取った`auth_url`を新しいタブまたはポップアップで開く。
3. 画面はログイン結果イベントを待つ。ポップアップが閉じられた場合も状態を再確認する。
4. 認証成功後は`/chat`へ遷移する。

### 4.2 Chat画面

Phase 0では以下だけを実装する。

- ユーザーメッセージ一覧
- Codex回答一覧
- テキスト入力
- 送信ボタン
- 処理段階と経過時間を示す実行中インジケータ
- 中止ボタン
- エラーと再送信
- App Server接続状態

不要なもの:

- Markdownの高度な装飾
- チャット検索
- 複数Conversation管理UI
- ファイル添付
- モデル選択UI
- 承認ダイアログ

MVPは読み取り専用・承認不要のポリシーで実行し、App Serverから予期しない承認要求が届いた場合はバックエンドが拒否し、画面に実行エラーを表示する。

Phase 0 Chatは環境設定の`TEST_CHAT_WORKSPACE`を対象とし、登録済みRepositoryは参照しない。Repositoryが0件でも利用できることを画面上で説明し、Repository数を理由に入力欄を無効化しない。

### 4.3 Chat入力と送信判定

Chat入力欄は、送信ボタンとキーボードの両方から送信できる。キーボード操作は次のとおりとする。

| 操作 | 動作 |
|---|---|
| IME変換中のEnter | 変換候補の確定に使用し、送信しない |
| IME変換完了後のEnter | 入力内容を送信する |
| Shift + Enter | 改行し、送信しない |
| 送信ボタン | 明示的な送信操作として入力内容を送信する |

`textarea`は`compositionstart`から`compositionend`までをIME変換中として管理する。Reactの再描画を待たずに同じevent sequence内で参照できるよう、変換状態はcomponent内のrefへ保持する。

Enterによる送信は、次の条件を全て満たす場合だけ実行する。

1. `event.key === 'Enter'`
2. `event.shiftKey === false`
3. componentが保持する変換状態が`false`
4. `event.nativeEvent.isComposing === false`
5. `event.nativeEvent.keyCode !== 229`
6. 入力値に空白以外の文字を含み、Sessionが利用可能で、Turn送信中ではない

`keyCode`は非推奨であるため、Enterそのものの判定には使用しない。Composition境界のkeydownで`isComposing`が`false`になるブラウザ差異に対応するため、`229`を送信抑止専用の互換判定として使用する。

IME変換中、Shift + Enter、または送信条件を満たさないEnterでは、送信処理、入力欄のクリア、User Messageの追加を行わない。IME変換中のkeydownでは`preventDefault()`も呼ばず、IMEによる候補確定を妨げない。`compositionend`だけでは送信せず、その後の通常のEnterまたは送信ボタンを利用者の送信操作として扱う。

参考仕様は[UI Events](https://www.w3.org/TR/uievents/)と[MDNのkeydown event](https://developer.mozilla.org/en-US/docs/Web/API/Element/keydown_event)とする。

### 4.4 ストリーミング表示

SSEイベントはバックエンドの内部JSON-RPCをそのまま表示せず、以下のUI向けイベントに変換する。

| Event | UIの処理 |
|---|---|
| `turn.started` | `Codexの処理を開始しています`へ切り替える |
| `message.delta` | 現在のAssistant Messageの末尾へ追記し、`回答を作成しています`へ切り替える |
| `activity.started` | 安全に表示できる作業概要を進捗欄へ表示する |
| `activity.completed` | 完了した作業概要から次の進捗表示へ切り替える |
| `turn.completed` | 入力を再度有効化する |
| `turn.failed` | 復帰可能なエラーと再試行を表示する |
| `heartbeat` | 接続維持にのみ使用し、画面には表示しない |

モデルの非公開の推論内容はUIに表示しない。進捗表示は、Turn状態、計画の公開更新、Itemの開始/完了など、表示用に変換された事実ベースのイベントに限定する。

Message送信APIが`202 Accepted`を返した時点から、進捗領域へ処理段階と経過時間を表示する。30秒を超えた場合は、処理が継続中であることと通常より時間がかかっていることを表示する。完了予定時刻は表示しない。

SSEが一時切断した場合は、回答中の表示を消さずに`進捗表示へ再接続しています`と表示する。同じ`EventSource`の自動再接続では、既存の`Last-Event-ID`を使用する。

### 4.5 画面移動中のSession維持

ChatのSession、Turn、Message、SSEは、認証済みLayoutの子Routeより外側にある`ChatSessionProvider`で管理する。回答中にRepositoriesへ移動してもProviderとSSEを維持し、Chatへ戻った際に同じSessionとTurnを表示する。

P4-02ではタブの`sessionStorage`にsession IDと応答未確認時の送信識別子を保存する。再読み込み後はREST snapshotでメッセージと実行状態を復元し、snapshotのsequenceからSSEを再開する。Backendの再起動や保存期限切れでSessionが失われた場合は明示し、利用者の再試行で新規Sessionを作る。本文と認証情報はStorageへ保存しない。

### 4.6 Session作成エラー

Chatを初めて開いたときのSession作成は1回だけ自動実行する。Session作成が失敗した後は、Reactの再描画、Health polling、Route遷移を契機に自動で再試行しない。

エラー表示はAPIの`Problem Details`を使い、少なくとも次を区別する。

| code | 表示と操作 |
|---|---|
| `CODEX_UNAVAILABLE` | App Serverへ接続できないことを表示し、再試行を提示する |
| `CODEX_TIMEOUT` | Codex要求が時間内に応答しなかったことを表示し、再試行を提示する |
| `CODEX_TURN_FAILED` | Codex要求が失敗したことを表示し、再試行を提示する |
| `NETWORK_ERROR` | Backendへの接続確認と再試行を提示する |

入力欄はSessionが利用可能になるまで無効化し、無効である理由を進捗領域またはエラー領域へ表示する。エラー領域には、Backendログと照合するための`trace_id`も表示する。詳細は[Phase 0 Chat進捗・画面移動対応 詳細設計書](./phase-0-chat-recovery-detailed-design.md)に定める。

## 5. Phase 1: Repository画面

### 5.1 Repository一覧

表示項目:

- Repository名
- GitHub URL
- Default Branch
- Commit SHAの短縮表示
- 最終同期日時
- Viewer数
- Clone/Sync状態
- P4-01: 取得済みCommitと異なるViewer件数、比較不能のViewer件数（該当時）

状態は`pending | cloning | ready | syncing | failed`を識別できる表示にする。

### 5.2 Repository登録

- URLは必須
- `https://github.com/{owner}/{repository}`形式のみ受け付ける
- ブラウザ側検証は利便性向上のために行い、正式な判定はバックエンドの応答に従う
- 登録後はRepository Dashboardへ遷移する

### 5.3 Repository Dashboard

- Repositoryの基本情報
- `最新コードを取得`ボタン
- `Repositoryを削除`ボタン
- `Viewerを作成`ボタン
- Viewer一覧
- Clone/Sync失敗時の詳細と再試行
- P4-01: Viewerごとの生成元・最後に取得したCommit、最終同期日時、一致/不一致/比較不能。同期中や失敗時も保存済みViewer一覧を表示する。

### 5.4 Repository削除

- 削除操作はRepository Dashboardの危険操作領域にだけ表示し、一覧画面には置かない。
- `Repositoryを削除`を押すと確認ダイアログを開く。
- ダイアログには、アプリの登録情報とローカルの管理Workspaceが削除され、GitHub上のRepositoryは削除されないことを明記する。
- CloneまたはSync中、およびViewerなどの関連データが存在する場合は削除ボタンを無効化する。
- 削除できない理由と、関連データを先に削除する必要があることをボタン付近に表示する。
- 削除成功後はRepository一覧へ遷移し、完了メッセージを表示する。
- 削除失敗時はDashboardと確認ダイアログを維持し、再試行できるエラーを表示する。

## 6. Phase 2: Viewer作成と閲覧

### 6.1 Viewer作成フォーム

| 項目 | 種別 | 初期値 |
|---|---|---|
| Document Type | select | `functional_spec` |
| Detail Level | select | `standard` |
| Target Audience | select | `engineer` |
| Theme | select + preview | `technical-light` |
| Density | select + preview | `comfortable` |
| Request | textarea, required | なし |
| Additional Instruction | textarea, optional | なし |

送信成功時はGeneration Jobを作成し、`/jobs/:jobId`へ遷移する。二重送信を防止し、バックエンドのvalidation errorを各項目へ対応づけて表示する。

送信失敗時は入力を保持し、既存のProblem Detailsから`code / detail / trace_id`を表示する。`GENERATION_DISABLED`は生成無効、`CODEX_UNAVAILABLE`はCodex未接続、`CODEX_SANDBOX_UNSUPPORTED`は安全設定確認失敗として区別し、固定の「Viewer生成を開始できませんでした。」だけを表示しない。生成無効・安全設定確認失敗は自動再試行せず、接続失敗も利用者の明示操作で再試行する。再生成・Job再試行にも適用する。文言とAPIの分類は[Phase 2詳細設計16.2](./phase-2-detailed-design.md#162-viewer作成フォーム)に従う。この表示改善は次の実装修正で行う。

### 6.2 Generation Progress

- Job全体の状態: `queued | running | completed | failed | cancelled`
- 現在のフェーズ
- 完了済みフェーズ
- 安全に表示できる対象ファイルパス
- 開始日時と経過時間
- 中止
- 失敗理由と再試行

完了イベント受信後はViewerへ自動遷移できる。自動遷移しない場合にも`Viewerを開く`導線を残す。

### 6.3 Viewer画面

Viewer画面は共通Header、目次、本文領域を持つ。ただし、本文を1つの固定レイアウトへ当てはめない。構造化されたblockの種類と情報量に応じて、rendererが全幅または複数列の配置を決める。

Phase 2のDesktop構成は次のとおり。

```text
+----------------------------------------------------------------+
| Viewer Header                                                  |
+------------------+---------------------------------------------+
| Table of contents| HTML Document                               |
|                  | Typed blocks / source references            |
+------------------+---------------------------------------------+
```

Phase 3でAsk Codexを追加するときは、広い画面では右ペイン、狭い画面では文書/質問タブに切り替える。Viewer Headerにはタイトル、Repository、Branch、Commit SHA、文書種別、詳細度、対象読者、テーマ、表示密度、作成日時を表示する。

P4-01ではViewer現在版と最後に取得したRepository Commitが異なる場合、または比較不能の場合にHeader下で警告する。同期中・取得失敗も併記する。取得済みCommitはGitHub上の現在値を保証しない。画面の再表示・フォーカス復帰、同期完了・生成完了時の再取得で警告を更新する。詳細は[Phase 4詳細設計3章](./phase-4-detailed-design.md#3-古いviewerの警告)を参照する。

blockの1列・2列表示はviewportではなくViewer本文containerの幅で切り替える。Phase 3で右ペインを追加して本文containerが狭くなった場合も、rendererのHTMLを変更せず1列表示へ切り替える。

主要操作は次のとおり。

- 再生成
- 表示設定変更（Theme / Density）
- 削除
- GitHubを開く

### 6.4 HTML表示の安全性

- バックエンドで作成・サニタイズされたHTMLだけを表示する
- フロントエンドでDOMPurifyを追加適用する
- `script`, `style`, `iframe`, `object`, `embed`, form系要素、`on*`イベント属性は許可しない
- テーマはアプリが持つCSS class/CSS variablesで適用する
- 外部リンクは別タブで開き、`noopener noreferrer`を付与する
- Repository内ソース参照は通常のHTMLリンクではなく、構造化参照IDからアプリ内操作に変換する

Viewerのblock種類、配置規則、ThemeとDensityの責務は[Phase 2 詳細設計書](./phase-2-detailed-design.md)を参照する。完成時の画面モックは生成結果の一例であり、本文の固定構成を定めるものではない。

## 7. Phase 3: Viewer内Q&AとSource Code Viewer

### 7.1 Ask Codex

- Viewerを開いた時に現在版の履歴、旧版Conversation一覧、実行中Turnを取得する
- 質問はViewer ID、content_revision、生成元Commitに紐づける
- 再生成成功後は新しい版のConversationへ切り替え、旧版の履歴は閲覧のみとする
- 回答本文とソース参照を別々の要素として表示する
- 本文はplain textとして逐次表示し、参照はBackend検証後に確定する
- 再読み込みやSSE再送不能時はRESTで履歴・実行状態を復元する
- 回答中もViewer本文のスクロールと閲覧を妨げない
- 新しいRepository Commitが存在する場合は、質問対象がViewer Commitであることを明示する

幅1,280px以上は右ペイン、それ未満は文書/質問タブの2方式を使う。Tablet専用Drawerは追加しない。入力にはPhase 0と同じIME送信抑止を適用する。詳細な状態、Query key、API、SSE、中止・再試行は[Phase 3詳細設計](./phase-3-detailed-design.md)に定める。P3-04で質問履歴とSource Code Viewerを接続した。BackendはP3-01/02に続き、P3-03のrunner・SSEまで接続した。[P3-03の実Turn再検証](./verification/2026-12-07-phase-3-p303.md)で本文配信・確定保存・Source取得を確認した。通常設定では新規質問・再試行を無効にし、履歴と保存済みソース参照を閲覧できる。

### 7.2 Source Code Viewer

- Repository内相対パス
- Commit SHA
- 行番号
- シンタックスハイライト
- 参照範囲の強調
- 指定行への自動スクロール
- GitHub上の対応するCommit/行への導線

表示要求には保存済みの参照IDを使い、任意のCommit・path・行範囲を送信しない。参照元のデータに`..`や絶対pathがあれば要求を送信せず、Backendでも保存済み参照のpathを検証する。

Viewer本文の参照と旧版を含むQ&A参照に同じDialogを使う。Viewer ID・expected revision、または確定assistant Message IDと参照IDを渡し、その保持Commitのblobだけを取得する。前後contextとEOF調整はBackendで行い、初回は1応答で表示する。長い参照だけpageを切り替える。回答中も保存済み参照を開ける。Source表示にはShikiを遅延loadし、tokenからReact要素を組み立てる。未対応言語では行番号付きplain textを表示する。取得上限、行範囲、focus管理は[Phase 3詳細設計10・11章](./phase-3-detailed-design.md#10-source-code-api)に定める。

## 8. 状態管理

### 8.1 TanStack Queryで管理する状態

- 認証状態
- Repository一覧・詳細
- Viewer一覧・詳細
- Theme一覧
- Conversation履歴
- Generation Job状態

Phase 0 ChatのSession作成POSTは、自動再試行するMutationとして管理しない。Session、実行中Turn、Message、SSE接続は`ChatSessionProvider`がメモリ上で管理する。

### 8.2 ローカルUI state

- Form入力中の値
- Q&Aタブ選択、ペインの折りたたみ、Dialogの開閉
- Viewerの目次選択
- Source Code Viewerの選択範囲
- ストリーミング中の未確定テキスト

SSEで受信したデルタはキャッシュに直接混ぜず、ストリーム完了後に正式データを再取得してTanStack Queryのキャッシュを更新する。

## 9. APIクライアント方針

- OpenAPIからTypeScript型を生成する
- `fetch` wrapperでBase URL、JSON parse、Problem Details形式のエラーを統一処理する
- mutationは二重送信を防止する
- 自動再試行はGETと安全な接続復旧に限定する
- POSTの再試行にはIdempotency Keyを使う
- SSEはEvent IDを保持し、再接続で`Last-Event-ID`を送信する。P4-02ではChat・Generation・Q&Aで重複排除、欠番・reset検知、REST状態復元を行う。Q&Aの未確定本文はresetで破棄する。
- Generation Jobは`queued / running`の間、SSE接続中も5秒間隔のREST取得で永続状態を確認する

## 10. エラー表示

| 種別 | UI |
|---|---|
| 入力不備 | 対象項目直下に表示 |
| 認証切れ | 作業中の入力を可能な限り保持してログイン導線を表示 |
| App Server停止 | 接続エラーと再接続を表示 |
| 利用上限 | 一般エラーと区別し、時間を置いて再試行するよう案内 |
| SSE切断 | 自動再接続中と表示し、失敗時はJob/Turn状態をRESTで再取得 |
| Generation受付失敗 | 生成無効・Codex未接続・安全設定確認失敗をcodeとtrace IDで区別し、入力を保持 |
| Generation失敗 | `error_retryable=true`の場合だけ保存済み条件での再試行を提供 |
| Codexの送信Schema拒否 | `CODEX_OUTPUT_SCHEMA_INVALID`とtrace ID、アプリ修正が必要な説明を表示。同条件再試行は提示しない |
| 削除失敗 | Viewerを一覧から消さずエラーを表示 |
| Repository削除失敗 | Dashboardを維持し、GitHub上のRepositoryは変更されていないことを伝えて再試行を案内 |

## 11. アクセシビリティとレスポンシブ

- 全ての操作はキーボードで実行可能にする
- ストリーミング更新は`aria-live="polite"`を使い、デルタごとの過剰な読み上げを防ぐ
- 進捗は色だけでなく文字とアイコンで区別する
- Dialogは開いたときにfocusを移し、閉じたときに元の操作へ戻す
- 768px未満ではViewerとChatを同時に固定表示しない

## 12. テスト方針

### Unit / Component

- ログイン状態ごとの表示
- IME変換中のEnterで送信せず、入力内容を保持すること
- Composition境界で`isComposing = false`かつ`keyCode = 229`のEnterを送信しないこと
- `compositionend`後の通常Enter、送信ボタンで1回だけ送信すること
- Shift + Enterで送信せず、改行操作を妨げないこと
- Session作成失敗後に自動再試行せず、明示的な再試行だけを受け付けること
- 子Routeを移動した後に同じChat Sessionと実行中Turnを表示すること
- Turnの処理段階、経過時間、遅延案内、再接続状態を表示すること
- Viewer作成フォームのvalidation
- SSE event reducerの順序性と重複排除
- ソース参照のパス検証
- Theme / Density切り替え
- blockの組み合わせとレスポンシブ表示
- Repository削除の確認、キャンセル、成功、失敗

### E2E

1. 日本語IMEで入力し、変換確定では送信せず、確定後のEnterで1回だけ送信できる。
2. Repositoryが0件でもチャットを送信し、進捗と逐次回答を表示できる。
3. 回答中に別画面へ移動し、Chatへ戻ったときに同じSessionとTurnを表示できる。
4. Session作成失敗時に自動再試行せず、App Server復旧後の明示的な再試行で利用可能になる。
5. Repositoryを登録し、Clone完了後にDashboardを表示できる。
6. Viewerを生成し、進捗画面から生成済みViewerへ遷移できる。
7. Viewerへ質問し、参照をクリックしてSource Code Viewerを開ける。
8. Repository削除を確認すると一覧へ戻り、キャンセルするとDashboardに留まる。

## 13. 想定ディレクトリ

```text
src/
  app/
    router/
    providers/
  components/
    ui/
    layout/
  features/
    auth/
    chat/
    repositories/
    generation/
    viewers/
    source-code/
  lib/
    api/
    sse/
    validation/
  styles/
    themes/
  test/
```
