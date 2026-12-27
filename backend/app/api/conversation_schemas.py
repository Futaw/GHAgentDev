from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.app.audit import safe_code
from backend.app.conversations.models import ConversationModel, MessageModel, ViewerTurnModel
from backend.app.public_errors import stored_detail


class QuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_viewer_revision: int = Field(ge=1)
    content: str = Field(min_length=1, max_length=8000)

    @field_validator("content", mode="before")
    @classmethod
    def normalized_content(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("question_type")
        value = value.strip()
        if not 1 <= len(value) <= 8000 or len(value.encode()) > 32768:
            raise ValueError("question_limit")
        return value


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConversationSummary(BaseModel):
    id: UUID
    viewer_revision: int
    commit_sha: str
    created_at: datetime
    last_message_at: datetime
    read_only: bool

    @classmethod
    def from_model(cls, model: ConversationModel, current_revision: int):
        return cls(
            id=model.id,
            viewer_revision=model.viewer_revision,
            commit_sha=model.commit_sha,
            created_at=model.created_at,
            last_message_at=model.updated_at,
            read_only=model.viewer_revision != current_revision,
        )


class ConversationListResponse(BaseModel):
    items: list[ConversationSummary]
    next_before_revision: int | None


class MessageResponse(BaseModel):
    id: UUID
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime
    source_references: list[dict] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)

    @classmethod
    def from_model(cls, message: MessageModel):
        answer = message.answer_json or {}
        return cls(
            id=message.id,
            role=message.role,
            content=message.content,
            created_at=message.created_at,
            source_references=answer.get("source_references", []),
            limitations=answer.get("limitations", []),
        )


class TurnError(BaseModel):
    code: str
    detail: str
    retryable: bool
    trace_id: UUID


class ViewerTurnResponse(BaseModel):
    id: UUID
    conversation_id: UUID
    turn_number: int
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    current_phase: str
    user_message: MessageResponse
    assistant_message: MessageResponse | None
    retry_of_turn_id: UUID | None
    history_truncated_pairs: int
    cancel_requested_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    error: TurnError | None

    @classmethod
    def from_model(cls, turn: ViewerTurnModel, messages: list[MessageModel]):
        by_role = {message.role: message for message in messages}
        error = (
            None
            if turn.error_code is None
            else TurnError(
                code=safe_code(turn.error_code),
                detail=stored_detail(turn.error_message, "qa"),
                retryable=turn.error_retryable,
                trace_id=turn.id,
            )
        )
        return cls(
            id=turn.id,
            conversation_id=turn.conversation_id,
            turn_number=turn.turn_number,
            status=turn.status,
            current_phase=turn.current_phase,
            user_message=MessageResponse.from_model(by_role["user"]),
            assistant_message=MessageResponse.from_model(by_role["assistant"])
            if turn.status == "completed" and "assistant" in by_role
            else None,
            retry_of_turn_id=turn.retry_of_turn_id,
            history_truncated_pairs=turn.history_truncated_pairs,
            cancel_requested_at=turn.cancel_requested_at,
            created_at=turn.created_at,
            started_at=turn.started_at,
            completed_at=turn.completed_at,
            error=error,
        )


class HistoryResponse(BaseModel):
    viewer_revision: int
    commit_sha: str
    conversation: ConversationSummary | None
    turns: list[ViewerTurnResponse]
    active_turn: ViewerTurnResponse | None
    next_before_turn_number: int | None
