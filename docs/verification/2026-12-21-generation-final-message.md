# Viewer生成で最終回答を選択する修正

2026-12-21 JST。通常画面からのViewer生成で `DOCUMENT_SCHEMA_INVALID` が報告された。

## 調査

指定されたJobは `6b20ae74-afb4-4bdd-8f2c-672e209c44da`、対象Commitは `6ff5b36`。開始から約28秒で `analyzing_repository` のままfailedとなり、Viewerは作成されなかった。BackendとCodexは接続済み。利用者が提示した `thread/unsubscribe` のログは後始末の成功を示す。

元Jobの生出力は保存していないため、どの検証条件に違反したかは確定できなかった。生成Runnerが全agentMessageのdeltaを連結していたことを確認し、commentaryの後に正しいViewerDocumentを返すFake Turnで同じエラーを再現した。phaseがnullの場合も再現した。

## 修正

Viewer生成では、完了したagentMessageをItem IDで管理し、commentaryとpartial_answerを除外する。final_answerを選択し、phaseがnullの場合は有効な文書が1件だけなら採用する。複数候補・不正なItem・容量超過は検証失敗とする。文書の厳密な検証、参照検証、修正Turn1回、HTMLの検証と保存順序を維持する。

初回・修正Turnの文書検証失敗を、trace IDと固定分類で記録する。生出力、検証対象の値、秘密情報は記録しない。

## 結果

| 証拠 | 結果 |
| --- | --- |
| Fakeによる結合試験 | 修正前2件失敗、修正後2件成功。commentaryとnull phase、deltaなしの完了Item、修正Turnで回復、複数final・複数null候補の保存拒否とref回収を追加確認。 |
| Backend回帰 | 401 passed、7 PostgreSQL専用skip。ログ分類追加後の生成API suiteは32 passed。Ruff check・formatとGit差分確認も成功。 |
| 実CLI安全検査 | `verify_generation_sandbox --timeout 120` はexit 0。必須9gateすべてpassed、process・fixture cleanupもpassed。 |
| 実Viewer生成 | 専用PostgreSQL 17と非機密Git fixture、固定CLIで生成APIを実行。Job completed、Viewer保存、`values.py` の1行目（値99）の保存参照と対象Commitを確認。実Turnで観測したphaseはfinal_answerのみ。 |
| 後片付け | 専用PostgreSQL停止、所有Codex process groupの消滅、一時ディレクトリ削除を確認。 |

実Viewer生成の起動時にはbaselineのinspection_expiredが1回記録された。生成受付時の再検査と実行前の検査を通過し、実Turnが完了した。既存の安全条件を変更していない。

元Jobの生出力は未確認であり、実Turnのcommentary混在とnull phaseは今回未観測。通常Backendへの修正版の反映と元Jobの再試行はマージ後に行う。
