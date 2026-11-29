"""Add version-scoped Q&A history. Downgrade deletes Q&A history only."""

import sqlalchemy as sa

from alembic import op

revision = "20261130_0003"
down_revision = "20261025_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("viewer_id", sa.Uuid(), nullable=False),
        sa.Column("viewer_revision", sa.Integer(), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("context_json", sa.JSON(), nullable=False),
        sa.Column("context_hash", sa.String(length=64), nullable=False),
        sa.Column("next_turn_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(*["id"]),
        sa.ForeignKeyConstraint(["viewer_id"], ["viewers.id"], ondelete="CASCADE"),
        sa.CheckConstraint("next_turn_number >= 1", name="ck_conversations_next_turn"),
        sa.CheckConstraint("viewer_revision >= 1", name="ck_conversations_revision"),
        sa.UniqueConstraint(
            *["viewer_id", "viewer_revision"], name="uq_conversations_viewer_revision"
        ),
    )
    op.create_table(
        "viewer_turns",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repository_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("turn_number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("current_phase", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("retry_of_turn_id", sa.Uuid(), nullable=True),
        sa.Column("assistant_message_id", sa.Uuid(), nullable=False),
        sa.Column("codex_thread_id", sa.String(length=255), nullable=True),
        sa.Column("codex_turn_id", sa.String(length=255), nullable=True),
        sa.Column("history_truncated_pairs", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("error_retryable", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint(*["id"]),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["retry_of_turn_id"], ["viewer_turns.id"], ondelete="SET NULL"),
        sa.UniqueConstraint(*["assistant_message_id"], name=None),
        sa.CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL AND error_message IS NOT NULL"
            " AND error_retryable IS NOT NULL) OR (status <> 'failed' AND error_code IS "
            "NULL AND error_message IS NULL AND error_retryable IS NULL)",
            name="ck_viewer_turns_error",
        ),
        sa.CheckConstraint("history_truncated_pairs >= 0", name="ck_viewer_turns_history"),
        sa.CheckConstraint("turn_number >= 1", name="ck_viewer_turns_number"),
        sa.CheckConstraint(
            "current_phase IN ('queued','preparing_snapshot','checking_safety','answerin"
            "g','validating_answer','saving_answer','done')",
            name="ck_viewer_turns_phase",
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','completed','failed','cancelled')",
            name="ck_viewer_turns_status",
        ),
        sa.CheckConstraint(
            "(status IN ('queued','running') AND completed_at IS NULL AND current_phase "
            "<> 'done') OR (status IN ('completed','failed','cancelled') AND "
            "completed_at IS NOT NULL AND current_phase = 'done')",
            name="ck_viewer_turns_terminal",
        ),
        sa.UniqueConstraint(
            *["conversation_id", "idempotency_key"], name="uq_viewer_turns_idempotency"
        ),
        sa.UniqueConstraint(*["conversation_id", "turn_number"], name="uq_viewer_turns_number"),
    )
    op.create_index(
        "ix_viewer_turns_conversation_number",
        "viewer_turns",
        ["conversation_id", "turn_number"],
        unique=False,
    )
    op.create_index(
        "ix_viewer_turns_status_updated", "viewer_turns", ["status", "updated_at"], unique=False
    )
    op.create_index(
        "uq_viewer_turns_active_repository",
        "viewer_turns",
        ["repository_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued','running')"),
        sqlite_where=sa.text("status IN ('queued','running')"),
    )
    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("answer_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(*["id"]),
        sa.ForeignKeyConstraint(["turn_id"], ["viewer_turns.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "(role = 'user' AND answer_json IS NULL) OR "
            "(role = 'assistant' AND answer_json IS NOT NULL)",
            name="ck_messages_answer",
        ),
        sa.CheckConstraint("role IN ('user','assistant')", name="ck_messages_role"),
        sa.UniqueConstraint(*["turn_id", "role"], name="uq_messages_turn_role"),
    )


def downgrade() -> None:
    op.drop_table("messages")
    op.drop_table("viewer_turns")
    op.drop_table("conversations")
