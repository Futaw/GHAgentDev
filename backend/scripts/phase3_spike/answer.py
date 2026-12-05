"""P3-00 import compatibility; production now owns the validated implementation."""

from backend.app.conversations.answer import (  # noqa: F401
    MAX_RAW,
    AnswerItems,
    QaAnswer,
    output_schema,
    unique_pairs,
    validate,
)
