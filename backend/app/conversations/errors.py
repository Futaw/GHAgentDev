"""Fixed public classifications only. No provider errors or user text."""

ERRORS = {
    "QA_DISABLED": (503, "Q&Aは準備中のため、新しい質問と再試行は利用できません。", False),
    "VIEWER_NOT_FOUND": (404, "Viewerが見つかりません。", False),
    "CONVERSATION_NOT_FOUND": (404, "このViewerの質問履歴が見つかりません。", False),
    "VIEWER_TURN_NOT_FOUND": (404, "質問の実行記録が見つかりません。", False),
    "VIEWER_CHANGED": (409, "Viewerの版が更新されました。再取得してください。", True),
    "REPOSITORY_BUSY": (409, "Repositoryの別の処理が実行中です。", True),
    "IDEMPOTENCY_KEY_REUSED": (409, "Idempotency-Keyは別の操作で使用済みです。", False),
    "QA_RETRY_NOT_ALLOWED": (409, "この質問は再試行できません。", False),
}


class QaError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        self.status, self.detail, self.retryable = ERRORS[code]
        super().__init__(self.detail)
