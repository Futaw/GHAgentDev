# 監査ログの確認と保管

対象はローカルで単一workerとして動かすBackend。アプリが出す監査記録は標準出力の1行1 JSONで、時刻はUTC。起動時は `uvicorn backend.app.main:app --workers 1 --no-access-log` を使う。開発用のリロード、HTTPデバッグ、中継サーバーの生アクセスログは無効にする。

## 失敗した操作を調べる

1. ブラウザのネットワーク欄で該当リクエストの応答ヘッダー `X-Trace-ID` を確認する。HTTPエラーの `trace_id` も同じ値になる。セッション情報や応答本文を丸ごと共有しない。
2. その値で `trace_id` を検索し、`event`、`outcome`、`http_status`、`error_code`、`duration_ms` を順に確認する。必要に応じて固定分類の `classification`、処理段階の `stage`、許可されたSQLSTATEを参照する。時刻は `timestamp`。単発の通知の所要時間は0。
3. 非同期処理で `accepted` が出たら、同じ `operation_id` の終端を探す。Viewer生成はJob、Q&AとChatはアプリ内TurnのUUIDを使う。認証とClone・Syncは受付ごとにUUIDを発行する。HTTP応答とバックグラウンド処理の出力順は前後し得る。
4. 中止・再取得・再試行のHTTP要求にはそれぞれ別のリクエストIDが付く。元の処理は受付時のIDを引き継ぐ。保存済みJob・Q&Aのエラー本文にある `trace_id` は既存のJob/Turn IDなので、ログの `operation_id` で検索する。再起動時は `startup` の記録から `job_id`、`turn_id`、`repository_id` で照合する。Repositoryの同期は時刻とRepository IDも確認する。
5. `failed` は失敗、`cancelled` は中止確定、`interrupted` は中断、`unconfirmed` は終端未確認、`blocked` は安全のための処理制限を示す。終端が欠けた場合もRESTの保存状態を確認する。停止を確認できない処理の作業領域や固定refを手作業で削除しない。

主なイベント例は以下のとおり。

| 操作 | 照合するevent |
| --- | --- |
| ログイン・認証状態変更 | `auth.login`、`auth.result`、`auth.state`、`auth.cancel`、`auth.logout` |
| Chat | `chat.send`、`chat.turn`、`chat.cancel`、`chat.replay` |
| Repository | `repository.register`、`repository.clone`、`repository.sync`、`repository.sync_work`、`repository.workspace_delete`、`repository.record_delete` |
| Viewer | `viewer.generate`、`viewer.regenerate`、`generation.job`、`generation.cancel`、`generation.retry`、`viewer.delete` |
| Q&A | `qa.send`、`qa.turn`、`qa.cancel`、`qa.retry` |
| 起動・復旧・安全検査 | `startup.recovery`、`repository.recovery`、`generation.recovery`、`qa.recovery`、`safety.check` |

`stream.reset` はSSEをREST取得へ切り替える通知。接続上限、終端、バッファ消失、範囲外の分類とJob/Turn IDを記録する。本文や再送カーソルは記録しない。

## 機密情報の扱い

- 記録する項目・値を [audit.py](../backend/app/audit.py) に限定する。任意の例外本文、URL、リクエスト本文、Cookie、認証情報、DB接続先、質問・回答、生成物、ソース、ローカルパス、Git/Codexの生出力、外部のログイン・Thread・Turn IDは捨てる。Backendの稼働中は単一プロセスの標準logging出力を抑え、警告は固定分類に変換する。SQLのパラメーターも非表示にする。
- `X-Trace-ID` は相関専用の非機密値を使う。推奨はランダムUUID。英数字・ハイフン・下線の1〜128文字を1つだけ受け付け、欠落、重複、不正な形式、既知の認証用接頭辞は新しいUUIDに置換する。形式に合う任意の文字列を機密と自動判別することはできない。ログインID、ユーザー名、メールアドレス等を設定しない。
- 問い合わせの共有は、該当のイベントと照合に必要なIDだけに絞る。端末の全履歴、DB、環境変数、ログの一括添付は避ける。

## 保存・監視・削除

既定ではBackendが標準出力へ書き、保存先・ローテーションは起動元が管理する。保存する場合は次の設定を収集側で有効にする。

- 専用の例示先はmacOSの `~/Library/Logs/RepoSpecViewer/`。Repository、Workspace、共有・同期フォルダから外し、実行ユーザーを所有者にする。ディレクトリは0700、ファイルは0600、作成時は `umask 077`。読み取りを本人に限定する。
- 1世代10 MiB、現行を含め最大5世代、最長30日。容量と期限の先に達した条件で削除する。低頻度でも期限を超えないよう日次で確認し、停止中の古い世代も対象にする。単純なファイルへの追記では上限を保証できない。
- 起動時に `startup.recovery`、試験用のヘルス取得で新しいJSON行を確認する。標準エラーの固定警告 `audit.write_failed`、収集先の空き容量、最終更新時刻、収集プロセスの終了を監視する。出力失敗時も業務処理は継続し、プロセス内の `write_failures` を加算する。両出力が失われた場合は外側の監視が必要になる。
- 警告時は欠落時間帯を記録し、権限、ディスク容量、収集先の接続を復旧する。テスト用の要求で書き込み再開を確認し、欠落中のJob/TurnはRESTで照合する。成功した操作をログ補完目的で再実行しない。
- 削除時は収集を停止して対象の所有者・期間とファイル名を確認し、期限に達した監査ファイルだけを削除する。収集を再開し、残る世代数・権限・新規記録を確認する。漏洩を疑う場合は共有を止め、保存先と転送先へのアクセスを制限し、対象期間を特定する。

単一ユーザー向けの調査用ログとして扱う。永続配送、改ざん耐性、外部バックアップ、プロセス停止中の記録は保証しない。
