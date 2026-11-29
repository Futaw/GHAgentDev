from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.orm import Base

ACTIVE = ("queued", "running")
TERMINAL = ("completed", "failed", "cancelled")


class ConversationModel(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("viewer_id", "viewer_revision", name="uq_conversations_viewer_revision"),
        CheckConstraint("viewer_revision >= 1", name="ck_conversations_revision"),
        CheckConstraint("next_turn_number >= 1", name="ck_conversations_next_turn"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    viewer_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("viewers.id", ondelete="CASCADE"))
    viewer_revision: Mapped[int] = mapped_column(Integer)
    commit_sha: Mapped[str] = mapped_column(String(64))
    context_json: Mapped[dict] = mapped_column(JSON)
    context_hash: Mapped[str] = mapped_column(String(64))
    next_turn_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ViewerTurnModel(Base):
    __tablename__ = "viewer_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "turn_number", name="uq_viewer_turns_number"),
        UniqueConstraint("conversation_id", "idempotency_key", name="uq_viewer_turns_idempotency"),
        CheckConstraint("turn_number >= 1", name="ck_viewer_turns_number"),
        CheckConstraint("history_truncated_pairs >= 0", name="ck_viewer_turns_history"),
        CheckConstraint(
            "status IN ('queued','running','completed','failed','cancelled')",
            name="ck_viewer_turns_status",
        ),
        CheckConstraint(
            "current_phase IN ('queued','preparing_snapshot','checking_safety','answerin"
            "g','validating_answer','saving_answer','done')",
            name="ck_viewer_turns_phase",
        ),
        CheckConstraint(
            "(status IN ('queued','running') AND completed_at IS NULL AND current_phase "
            "<> 'done') OR (status IN ('completed','failed','cancelled') AND "
            "completed_at IS NOT NULL AND current_phase = 'done')",
            name="ck_viewer_turns_terminal",
        ),
        CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL AND error_message IS NOT NULL"
            " AND error_retryable IS NOT NULL) OR (status <> 'failed' AND error_code IS "
            "NULL AND error_message IS NULL AND error_retryable IS NULL)",
            name="ck_viewer_turns_error",
        ),
        Index(
            "uq_viewer_turns_active_repository",
            "repository_id",
            unique=True,
            postgresql_where=text("status IN ('queued','running')"),
            sqlite_where=text("status IN ('queued','running')"),
        ),
        Index("ix_viewer_turns_conversation_number", "conversation_id", "turn_number"),
        Index("ix_viewer_turns_status_updated", "status", "updated_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    repository_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("repositories.id", ondelete="RESTRICT")
    )
    conversation_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    turn_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    current_phase: Mapped[str] = mapped_column(String(32))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    retry_of_turn_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("viewer_turns.id", ondelete="SET NULL")
    )
    assistant_message_id: Mapped[UUID] = mapped_column(Uuid, unique=True)
    codex_thread_id: Mapped[str | None] = mapped_column(String(255))
    codex_turn_id: Mapped[str | None] = mapped_column(String(255))
    history_truncated_pairs: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(500))
    error_retryable: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MessageModel(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("turn_id", "role", name="uq_messages_turn_role"),
        CheckConstraint("role IN ('user','assistant')", name="ck_messages_role"),
        CheckConstraint(
            "(role = 'user' AND answer_json IS NULL) OR "
            "(role = 'assistant' AND answer_json IS NOT NULL)",
            name="ck_messages_answer",
        ),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    turn_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("viewer_turns.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    answer_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
