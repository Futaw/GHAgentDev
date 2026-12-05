ERRORS = {
    "SOURCE_NOT_FOUND": (404, "保存済みのソース参照が見つかりません。", False),
    "SOURCE_COMMIT_UNAVAILABLE": (409, "参照元Commitの保持を確認できませんでした。", False),
    "SOURCE_TOO_LARGE": (413, "ソースまたは応答の容量が上限を超えています。", False),
    "SOURCE_PATH_INVALID": (422, "保存済みソースのpathが不正です。", False),
    "SOURCE_RANGE_INVALID": (422, "ソースの参照行またはpageが不正です。", False),
    "SOURCE_UNSUPPORTED": (422, "このソースの形式は表示できません。", False),
    "SOURCE_TIMEOUT": (504, "ソースの取得がタイムアウトしました。", True),
    "QA_SNAPSHOT_UNSUPPORTED": (
        422,
        "固定Commitの調査用コードを安全に準備できませんでした。",
        False,
    ),
    "QA_SNAPSHOT_TOO_LARGE": (413, "調査用コードの容量または件数が上限を超えています。", False),
}


class SourceError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        self.status, self.detail, self.retryable = ERRORS[code]
        super().__init__(self.detail)
