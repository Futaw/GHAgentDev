"""Only reviewed application messages may appear in public error details."""

from typing import Literal

from backend.app.conversations.failures import FAILURES

GENERATION_FAILURES = {
    "GENERATION_FAILED": "Viewerを生成できませんでした。",
    "SOURCE_REFERENCE_INVALID": "生成結果のソース参照を検証できませんでした。",
    "HTML_SANITIZE_FAILED": "Viewer HTMLを安全に保存できませんでした。",
    "VIEWER_CHANGED": "Viewerの状態が変更されました。",
    "DOCUMENT_SCHEMA_INVALID": "生成結果の形式を検証できませんでした。",
    "CODEX_UNAVAILABLE": "Codexとの接続が切断されました。",
    "CODEX_OUTPUT_SCHEMA_INVALID": "アプリの出力形式を確認してください。",
    "CODEX_TURN_FAILED": "Codexによる調査が失敗しました。",
}

_GENERATION_DETAILS = frozenset(GENERATION_FAILURES.values()) | {
    "アプリの出力形式に問題があります。修正後に新しく生成してください。",
    "Codexの中止を確認できませんでした。",
    "Viewer生成がタイムアウトしました。",
    "Viewer生成にはUTF8のPostgreSQLデータベースが必要です。",
    "Codexの安全設定を確認できないため、生成を停止しました。",
    "処理を開始できませんでした。",
    "処理が中断されました。再試行してください。",
}
_REPOSITORY_DETAILS = {
    "Repositoryの容量または件数が上限を超えています。",
    "Public Repositoryへアクセスできませんでした。URLと公開状態を確認してください。",
    "Repositoryを取得できませんでした。",
    "最新コードを取得できませんでした。",
    "処理が中断されました。再試行してください。",
}
_QA_DETAILS = {message for message, _ in FAILURES.values()} | {
    "質問の処理を開始できませんでした。再試行してください。",
    "中断前の実行停止を確認できないため、新しい処理を開始しません。",
}


_STORED = {
    "generation": (
        _GENERATION_DETAILS,
        " Codexの停止を確認できません。Backendを再起動して状態を確認してください。",
    ),
    "qa": (_QA_DETAILS, " 実行停止を確認できないため、新しい処理を開始しません。"),
    "repository": (_REPOSITORY_DETAILS, ""),
}


def stored_detail(message: str | None, domain: Literal["generation", "qa", "repository"]) -> str:
    # Older rows may predate the fixed error templates. Never echo unknown text.
    allowed, suffix = _STORED[domain]
    if message and message.removesuffix(suffix) in allowed:
        return message
    return "操作を完了できませんでした。"


_DETAILS = frozenset(
    {
        "A turn is already running for this session",
        "同じ送信識別子で異なる質問は送信できません。",
        "Additional Instructionは4,000文字以下です。",
        "Chat session was not found",
        "Chat turn was not found",
        "Chatの保存上限に達しました。新しいセッションを開始してください。",
        "Chatセッション数の上限です。既存のセッションが期限切れになるまでお待ちください。",
        "Densityが不正です。",
        "Generation Jobが見つかりません。",
        "GitHub URLの形式を確認してください。",
        "Idempotency-Keyは別の操作で使用済みです。",
        "Repositoryが見つかりません。",
        "Repositoryの処理はすでに実行中です。",
        "Repositoryの処理を開始できません。",
        "Repositoryの処理を開始できませんでした。",
        "Repositoryの処理中はViewerを削除できません。",
        "Repositoryの処理中は削除できません。",
        "Repositoryの別の処理が実行中です。",
        "RepositoryまでのGitHub URLを入力してください。",
        "Repositoryを現在利用できません。",
        "Requestは1〜4,000文字で指定してください。",
        "Themeが不正です。",
        "ThemeまたはDensityを指定してください。",
        "Viewerが見つかりません。",
        "Viewerは生成開始後に更新されました。",
        "Viewerを削除できませんでした。",
        "Viewer生成はすでに実行中です。",
        "Viewer生成中は同期できません。",
        "https://github.com/owner/repository 形式で入力してください。",
        "ownerまたはRepository名の形式を確認してください。",
        "security gateが未完了のためViewer生成は無効です。",
        "このJobは再試行できません。",
        "このRepositoryは登録済みです。",
        "管理Workspaceを削除できませんでした。再試行してください。",
        "関連するViewerを先に削除してください。",
    }
)


def public_detail(error: Exception) -> str:
    if len(error.args) == 1 and type(error.args[0]) is str and error.args[0] in _DETAILS:
        return error.args[0]
    return "操作を完了できませんでした。"
