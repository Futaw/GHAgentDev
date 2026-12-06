"""Only fixed safe classifications can reach persistence, SSE or logs."""

FAILURES = {
    "QA_INTERRUPTED": ("質問の処理が中断されました。再試行してください。", True),
    "CODEX_UNAVAILABLE": ("Codexとの接続が切断されました。", True),
    "CODEX_TIMEOUT": ("質問の処理がタイムアウトしました。", True),
    "CODEX_TURN_FAILED": ("Codexで回答を作成できませんでした。", True),
    "CODEX_OUTPUT_SCHEMA_INVALID": ("回答の送信用SchemaをCodexが受理しませんでした。", False),
    "QA_ANSWER_INVALID": ("回答の形式を検証できませんでした。", True),
    "SOURCE_REFERENCE_INVALID": ("回答のソース参照を検証できませんでした。", True),
    "QA_FAILED": ("質問の処理を完了できませんでした。", True),
    "CODEX_SANDBOX_UNSUPPORTED": ("Codexの安全設定を確認できませんでした。", False),
    "QA_SNAPSHOT_UNSUPPORTED": ("調査用コードを安全に準備できませんでした。", False),
    "QA_SNAPSHOT_TOO_LARGE": ("調査用コードの容量または件数が上限を超えています。", False),
    "QA_CONTEXT_TOO_LARGE": ("質問に必要な文書と履歴の量が上限を超えています。", False),
    "DATABASE_ENCODING_UNSUPPORTED": ("Q&AにはUTF8のPostgreSQLデータベースが必要です。", False),
    "VIEWER_CHANGED": ("Viewerの版が変更されたため、回答を保存しませんでした。", True),
}


class QaRunError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        detail, self.retryable = FAILURES[code]
        super().__init__(detail)
