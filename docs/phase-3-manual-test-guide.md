# Phase 3 手動受入ガイド

Viewerの質問、確定回答の保存、版ごとの履歴とソース参照を確認する。固定CLIと通常の権限設定で安全性検査を済ませ、通常のQ&Aを有効にする前に、使い捨て環境で下記を実施する。

## 使い捨て環境

リポジトリルートで実行する。macOSのPostgreSQL 17、ローカルChrome、既存のCodex認証を使う。認証情報やユーザー設定はコピーしない。以下は新規のローカルクラスタと、このクラスタだけにある2つのDBを使用する。

```sh
fixture=$(mktemp -d /private/tmp/repospec-p305.XXXXXX)
pg_bin=/Library/PostgreSQL/17/bin

"$pg_bin/initdb" -D "$fixture/pg" -U fixture -A trust -E UTF8 --locale=C
"$pg_bin/pg_ctl" -D "$fixture/pg" -l "$fixture/pg.log" \
  -o "-k $fixture -p 55439 -c listen_addresses=''" -w start
"$pg_bin/createdb" -h "$fixture" -p 55439 -U fixture repospec_qa_test_p305_live
"$pg_bin/createdb" -h "$fixture" -p 55439 -U fixture repospec_qa_test_p305
qa_url="postgresql+asyncpg://fixture@localhost:55439/repospec_qa_test_p305?host=$fixture"
live_url="postgresql+asyncpg://fixture@localhost:55439/repospec_qa_test_p305_live?host=$fixture"

DATABASE_URL="$live_url" .venv/bin/alembic upgrade head
QA_TEST_DATABASE_URL="$qa_url" .venv/bin/pytest -q \
  backend/tests/integration/test_conversations.py backend/tests/integration/test_sources.py \
  backend/tests/integration/test_qa_migration.py backend/tests/integration/test_qa_runner.py
npm --prefix frontend run build
.venv/bin/python -m backend.scripts.verify_generation_sandbox --timeout 120
.venv/bin/python -m backend.scripts.verify_phase3_runner --timeout 120
```

安全性検査の失敗や判定不能は個別に記録する。各ゲートの証拠と後始末を確認してから、使い捨てBackendを起動する。

```sh
.venv/bin/python -m backend.scripts.verify_phase3_browser "$fixture"
```

このプロセスは質問を有効にして、同一オリジンで本番ビルドとAPIを配信する。別のターミナルで、上記の一時ディレクトリを変数 `fixture` に指定したうえでブラウザ検証を実行できる。

```sh
npm install --prefix "$fixture/browser" --no-save playwright-core
P305_PLAYWRIGHT_CORE="$fixture/browser/node_modules/playwright-core" \
  P305_CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  node frontend/scripts/verify-phase3-browser.cjs
```

ブラウザで手動確認する場合は [検証Viewer](http://127.0.0.1:8175/viewers/10000000-0000-4000-8000-000000000002) を開く。初期ViewerはCommit A（`FIXTURE_VALUE = 42`）、管理GitのHEADはCommit B（`FIXTURE_VALUE = 99`）で準備される。

1. 質問を送信し、受付・本文の逐次表示を確認する。回答中に文書参照を開き、Commit Aのソースを表示できることを確認する。
2. 回答中に再読み込みし、質問と進捗が復元されることを確認する。確定後は回答と保存参照が値42を示すことを確認する。
3. 次の質問を回答中に中止し、確定回答が保存されないことを確認する。明示再試行し、同じ版の履歴に別の質問実行が追加されることを確認する。
4. 再生成を開始し、ジョブの完了後にViewerを開く。現在版の履歴は空で、旧版は閲覧専用かつソースは値42を示す。新版に質問すると回答と参照が値99を示す。
5. サーバーを正常停止して同じ引数に `--disabled` を追加して再起動する。ブラウザスクリプトにも `--disabled` を渡し、送信が無効で両版の保存済み履歴と参照が開けることを確認する。

確認後はBackendを正常停止し、Codexの子プロセス、Gitのsnapshot、ソケットの後始末を確認する。一時クラスタを `"$pg_bin/pg_ctl" -D "$fixture/pg" -m fast -w stop` で止め、作成した一時ディレクトリを削除する。

## 通常環境での利用者受入

検証記録の結果を確認し、利用者が通常環境の `QA_ENABLED` を有効にしてBackendを再起動する。通常環境で質問・中止・再試行・再生成後履歴を確認する。ソースと回答が対象版のCommitを示すこと、画面の再読み込みで確定回答が復元することを確認する。検証には変更や削除を行ってよいViewerを選ぶ。モデル側の安全条件を確認できない場合は有効化を保留する。
