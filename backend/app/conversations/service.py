from __future__ import annotations

import asyncio
from typing import Protocol
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from backend.app import audit
from backend.app.conversations.errors import QaError
from backend.app.conversations.models import ViewerTurnModel
from backend.app.conversations.store import ConversationStore, canonical_hash
from backend.app.generation.models import ViewerModel
from backend.app.repositories.service import RepositoryOperationRunner
from backend.app.settings import Settings


class QaExecution(Protocol):
    """Readiness and execution lifecycle, sharing Generation's semaphore."""

    semaphore: asyncio.Semaphore

    async def prepare(self, viewer: ViewerModel) -> None: ...
    async def execute(self, turn_id: UUID) -> None: ...
    async def cancel(self, turn: ViewerTurnModel) -> None: ...


class ConversationService:
    def __init__(
        self,
        store: ConversationStore,
        operations: RepositoryOperationRunner,
        settings: Settings,
        execution: QaExecution | None = None,
        revision_check=None,
    ):
        self.store, self.operations, self.settings = store, operations, settings
        self.execution = execution
        self.revision_check = revision_check

    async def send(
        self, viewer_id: UUID, revision: int, content: str, key: str, retry_of: UUID | None = None
    ):
        # Validate internal callers too; public request schema rejects unknown fields.
        content = content.strip()
        if not 1 <= len(content) <= 8000 or len(content.encode()) > 32768:
            raise ValueError("invalid_question")
        if not 1 <= len(key) <= 128 or revision < 1:
            raise ValueError("invalid_admission")
        digest = canonical_hash(
            dict(
                operation="retry" if retry_of else "send",
                viewer_id=str(viewer_id),
                expected_viewer_revision=revision,
                content=content,
                retry_of_turn_id=str(retry_of) if retry_of else None,
            )
        )
        existing = await self.store.idempotent(viewer_id, revision, key, digest)
        if existing:
            return existing, True
        viewer = await self.store.viewer(viewer_id)
        if viewer.content_revision != revision:
            raise QaError("QA_RETRY_NOT_ALLOWED" if retry_of else "VIEWER_CHANGED")
        if retry_of:
            original = await self.store.turn(retry_of)
            if not (
                original.status == "cancelled"
                or original.status == "failed"
                and original.error_retryable
            ):
                raise QaError("QA_RETRY_NOT_ALLOWED")
        # Normal deployment stays disabled until the Phase 3 acceptance checks pass.
        if not self.settings.qa_enabled or self.execution is None:
            raise QaError("QA_DISABLED")
        await self.store.require_utf8()
        try:
            async with self.operations.exclusive(viewer.repository_id):
                await self.execution.prepare(viewer)
                turn, replay = await self.store.reserve(
                    viewer_id,
                    revision,
                    viewer.commit_sha,
                    key,
                    digest,
                    content,
                    retry_of,
                    revision_check=self.revision_check,
                )
        except IntegrityError:
            existing = await self.store.idempotent(viewer_id, revision, key, digest)
            if existing:
                return existing, True
            raise QaError("REPOSITORY_BUSY") from None
        if replay:
            return turn, True
        op = audit.begin(
            "qa.turn",
            turn.id,
            turn_id=turn.id,
            conversation_id=turn.conversation_id,
            repository_id=turn.repository_id,
            viewer_id=viewer_id,
        )
        try:
            task = self.operations.schedule(
                turn.repository_id,
                lambda: self.execution.execute(turn.id),
                gate=self.execution.semaphore,
                should_run=lambda: self.store.is_queued(turn.id),
            )
            op.watch(task)
            if hasattr(self.execution, "register"):
                self.execution.register(turn.id, task)
        except Exception:
            await self.store.fail_active(
                turn.id, "QA_INTERRUPTED", "質問の処理を開始できませんでした。再試行してください。"
            )
            # The accepted question remains queryable; no fake queued success.
            turn = await self.store.turn(turn.id)
        return turn, False

    async def retry(self, turn_id: UUID, key: str):
        original = await self.store.turn(turn_id)
        conversation = await self.store.conversation(original.conversation_id)
        return await self.send(
            conversation.viewer_id,
            conversation.viewer_revision,
            await self.store.question(original.id),
            key,
            retry_of=original.id,
        )

    async def cancel(self, turn_id: UUID):
        turn = await self.store.request_cancel(turn_id)
        if self.execution is not None:
            if turn.status == "running":
                await self.execution.cancel(turn)
            elif turn.status == "cancelled" and hasattr(self.execution, "cancel_queued"):
                await self.execution.cancel_queued(turn)
        return turn
