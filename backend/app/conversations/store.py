from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app import audit
from backend.app.conversations.errors import QaError
from backend.app.conversations.models import (
    ACTIVE,
    ConversationModel,
    MessageModel,
    ViewerTurnModel,
)
from backend.app.generation.models import GenerationJobModel, ViewerModel
from backend.app.generation.store import GenerationStore
from backend.app.repositories.models import RepositoryModel


def canonical_hash(value: dict) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class ConversationStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def require_utf8(self) -> None:
        await GenerationStore(self.sessions).require_utf8()

    async def viewer(self, identity: UUID) -> ViewerModel:
        async with self.sessions() as session:
            model = await session.get(ViewerModel, identity)
            if model is None:
                raise QaError("VIEWER_NOT_FOUND")
            return model

    async def turn(self, identity: UUID) -> ViewerTurnModel:
        async with self.sessions() as session:
            model = await session.get(ViewerTurnModel, identity)
            if model is None:
                raise QaError("VIEWER_TURN_NOT_FOUND")
            return model

    async def conversation(self, identity: UUID) -> ConversationModel:
        async with self.sessions() as session:
            model = await session.get(ConversationModel, identity)
            if model is None:
                raise QaError("CONVERSATION_NOT_FOUND")
            return model

    async def question(self, turn_id: UUID) -> str:
        async with self.sessions() as session:
            return (
                await session.scalars(
                    select(MessageModel.content).where(
                        MessageModel.turn_id == turn_id, MessageModel.role == "user"
                    )
                )
            ).one()

    async def idempotent(self, viewer_id: UUID, revision: int, key: str, digest: str):
        async with self.sessions() as session:
            turn = await session.scalar(
                select(ViewerTurnModel)
                .join(ConversationModel)
                .where(
                    ConversationModel.viewer_id == viewer_id,
                    ConversationModel.viewer_revision == revision,
                    ViewerTurnModel.idempotency_key == key,
                )
            )
            return self.match(turn, digest)

    @staticmethod
    def match(turn: ViewerTurnModel | None, digest: str):
        if turn and turn.request_hash != digest:
            raise QaError("IDEMPOTENCY_KEY_REUSED")
        return turn

    async def reserve(
        self,
        viewer_id: UUID,
        revision: int,
        commit: str,
        key: str,
        digest: str,
        content: str,
        retry_of: UUID | None = None,
        *,
        revision_check=None,
    ):
        now = datetime.now(UTC)
        async with self.sessions() as session, session.begin():
            # Unlocked lookup obtains only the immutable Repository identity.
            repository_id = await session.scalar(
                select(ViewerModel.repository_id).where(ViewerModel.id == viewer_id)
            )
            if repository_id is None:
                raise QaError("VIEWER_NOT_FOUND")
            repository = await session.get(RepositoryModel, repository_id, with_for_update=True)
            viewer = await session.get(ViewerModel, viewer_id, with_for_update=True)
            if viewer is None:
                raise QaError("VIEWER_NOT_FOUND")
            conversation = await session.scalar(
                select(ConversationModel)
                .where(
                    ConversationModel.viewer_id == viewer_id,
                    ConversationModel.viewer_revision == revision,
                )
                .with_for_update()
            )
            if conversation:
                existing = await session.scalar(
                    select(ViewerTurnModel).where(
                        ViewerTurnModel.conversation_id == conversation.id,
                        ViewerTurnModel.idempotency_key == key,
                    )
                )
                if self.match(existing, digest):
                    return existing, True
            if viewer.content_revision != revision or viewer.commit_sha != commit:
                raise QaError("QA_RETRY_NOT_ALLOWED" if retry_of else "VIEWER_CHANGED")
            if retry_of:
                original = await session.get(ViewerTurnModel, retry_of, with_for_update=True)
                if (
                    not original
                    or not conversation
                    or original.conversation_id != conversation.id
                    or not (
                        original.status == "cancelled"
                        or original.status == "failed"
                        and original.error_retryable
                    )
                ):
                    raise QaError("QA_RETRY_NOT_ALLOWED")
            active_qa = await session.scalar(
                select(ViewerTurnModel.id)
                .where(
                    ViewerTurnModel.repository_id == repository_id,
                    ViewerTurnModel.status.in_(ACTIVE),
                )
                .limit(1)
            )
            active_generation = await session.scalar(
                select(GenerationJobModel.id)
                .where(
                    GenerationJobModel.repository_id == repository_id,
                    GenerationJobModel.status.in_(ACTIVE),
                )
                .limit(1)
            )
            if not repository or repository.status != "ready" or active_qa or active_generation:
                raise QaError("REPOSITORY_BUSY")
            if revision_check:
                await revision_check(viewer)
            if not conversation:
                context = deepcopy(
                    {
                        name: getattr(viewer, name)
                        for name in (
                            "title",
                            "request",
                            "additional_instruction",
                            "document_type",
                            "detail_level",
                            "target_audience",
                            "content_json",
                        )
                    }
                )
                conversation = ConversationModel(
                    id=uuid4(),
                    viewer_id=viewer_id,
                    viewer_revision=revision,
                    commit_sha=viewer.commit_sha,
                    context_json=context,
                    context_hash=canonical_hash(context),
                    next_turn_number=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(conversation)
                await session.flush()
            turn = ViewerTurnModel(
                id=uuid4(),
                repository_id=repository_id,
                conversation_id=conversation.id,
                turn_number=conversation.next_turn_number,
                status="queued",
                current_phase="queued",
                idempotency_key=key,
                request_hash=digest,
                retry_of_turn_id=retry_of,
                assistant_message_id=uuid4(),
                history_truncated_pairs=0,
                created_at=now,
                updated_at=now,
            )
            conversation.next_turn_number += 1
            conversation.updated_at = now
            session.add(turn)
            await session.flush()
            session.add(
                MessageModel(
                    id=uuid4(),
                    turn_id=turn.id,
                    role="user",
                    content=content,
                    answer_json=None,
                    created_at=now,
                )
            )
            return turn, False

    async def list_conversations(self, viewer_id: UUID, before: int | None, limit: int):
        viewer = await self.viewer(viewer_id)
        async with self.sessions() as session:
            query = select(ConversationModel).where(ConversationModel.viewer_id == viewer_id)
            if before is not None:
                query = query.where(ConversationModel.viewer_revision < before)
            rows = list(
                await session.scalars(
                    query.order_by(ConversationModel.viewer_revision.desc()).limit(limit + 1)
                )
            )
            return (
                viewer,
                rows[:limit],
                rows[limit - 1].viewer_revision if len(rows) > limit else None,
            )

    async def history(
        self, viewer_id: UUID, conversation_id: UUID | None, before: int | None, limit: int
    ):
        viewer = await self.viewer(viewer_id)
        async with self.sessions() as session:
            if conversation_id:
                conversation = await session.get(ConversationModel, conversation_id)
                if conversation is None or conversation.viewer_id != viewer_id:
                    raise QaError("CONVERSATION_NOT_FOUND")
            else:
                conversation = await session.scalar(
                    select(ConversationModel).where(
                        ConversationModel.viewer_id == viewer_id,
                        ConversationModel.viewer_revision == viewer.content_revision,
                    )
                )
            if conversation is None:
                return viewer, None, [], None, None
            query = select(ViewerTurnModel).where(
                ViewerTurnModel.conversation_id == conversation.id
            )
            if before is not None:
                query = query.where(ViewerTurnModel.turn_number < before)
            rows = list(
                await session.scalars(
                    query.order_by(ViewerTurnModel.turn_number.desc()).limit(limit + 1)
                )
            )
            cursor = rows[limit - 1].turn_number if len(rows) > limit else None
            active = await session.scalar(
                select(ViewerTurnModel).where(
                    ViewerTurnModel.conversation_id == conversation.id,
                    ViewerTurnModel.status.in_(ACTIVE),
                )
            )
            return viewer, conversation, list(reversed(rows[:limit])), active, cursor

    async def messages(self, turn_ids: list[UUID]) -> dict[UUID, list[MessageModel]]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(MessageModel).where(MessageModel.turn_id.in_(turn_ids))
            )
            result: dict[UUID, list[MessageModel]] = {}
            for row in rows:
                result.setdefault(row.turn_id, []).append(row)
            return result

    async def is_queued(self, turn_id: UUID) -> bool:
        turn = await self.turn(turn_id)
        return turn.status == "queued" and turn.cancel_requested_at is None

    async def request_cancel(self, turn_id: UUID):
        now = datetime.now(UTC)
        async with self.sessions() as session, session.begin():
            # Lock order matches acceptance and final answer persistence.
            identity = (
                await session.execute(
                    select(
                        ViewerTurnModel.repository_id,
                        ConversationModel.viewer_id,
                        ViewerTurnModel.conversation_id,
                    )
                    .join(ConversationModel)
                    .where(ViewerTurnModel.id == turn_id)
                )
            ).first()
            if identity is None:
                raise QaError("VIEWER_TURN_NOT_FOUND")
            await session.get(RepositoryModel, identity[0], with_for_update=True)
            await session.get(ViewerModel, identity[1], with_for_update=True)
            await session.get(ConversationModel, identity[2], with_for_update=True)
            turn = await session.get(ViewerTurnModel, turn_id, with_for_update=True)
            if turn is None:
                raise QaError("VIEWER_TURN_NOT_FOUND")
            if turn.status not in ACTIVE:
                return turn
            if turn.cancel_requested_at is None:
                turn.cancel_requested_at = now
            queued = turn.status == "queued"
            if queued:
                turn.status, turn.current_phase, turn.completed_at = "cancelled", "done", now
            turn.updated_at = now
        if queued:
            audit.terminal(turn_id, "cancelled")
        return turn

    async def fail_active(self, turn_id: UUID, code: str, detail: str) -> bool:
        async with self.sessions() as session, session.begin():
            now = datetime.now(UTC)
            result = await session.execute(
                update(ViewerTurnModel)
                .where(ViewerTurnModel.id == turn_id, ViewerTurnModel.status.in_(ACTIVE))
                .values(
                    status="failed",
                    current_phase="done",
                    completed_at=now,
                    updated_at=now,
                    error_code=code,
                    error_message=detail,
                    error_retryable=True,
                )
            )
        if result.rowcount == 1:
            audit.terminal(turn_id, "failed", error_code=code)
        return result.rowcount == 1

    async def recover_interrupted(self) -> int:
        async with self.sessions() as session, session.begin():
            now = datetime.now(UTC)
            result = await session.execute(
                update(ViewerTurnModel)
                .where(ViewerTurnModel.status.in_(ACTIVE))
                .returning(ViewerTurnModel.id)
                .values(
                    status="failed",
                    current_phase="done",
                    completed_at=now,
                    updated_at=now,
                    error_code="QA_INTERRUPTED",
                    error_message="質問の処理が中断されました。再試行してください。",
                    error_retryable=True,
                )
            )
            ids = list(result.scalars())
        for identity in ids:
            audit.emit(
                "qa.recovery",
                "interrupted",
                turn_id=identity,
                operation_id=identity,
                error_code="QA_INTERRUPTED",
            )
        return len(ids)

    async def execution_context(self, turn_id: UUID):
        async with self.sessions() as session:
            turn = await session.get(ViewerTurnModel, turn_id)
            if turn is None:
                raise QaError("VIEWER_TURN_NOT_FOUND")
            conversation = await session.get(ConversationModel, turn.conversation_id)
            viewer = await session.get(ViewerModel, conversation.viewer_id)
            repository = await session.get(RepositoryModel, turn.repository_id)
            if viewer is None or repository is None or viewer.repository_id != turn.repository_id:
                raise QaError("VIEWER_NOT_FOUND")
            question = (
                await session.scalars(
                    select(MessageModel.content).where(
                        MessageModel.turn_id == turn.id, MessageModel.role == "user"
                    )
                )
            ).one()
            return turn, conversation, viewer, repository, question

    async def completed_pairs(self, conversation_id: UUID, before_number: int):
        async with self.sessions() as session:
            conditions = (
                ViewerTurnModel.conversation_id == conversation_id,
                ViewerTurnModel.turn_number < before_number,
                ViewerTurnModel.status == "completed",
            )
            total = await session.scalar(
                select(func.count()).select_from(ViewerTurnModel).where(*conditions)
            )
            turns = list(
                await session.scalars(
                    select(ViewerTurnModel)
                    .where(*conditions)
                    .order_by(ViewerTurnModel.turn_number.desc())
                    .limit(10)
                )
            )
            turns.reverse()
            rows = await self.messages([turn.id for turn in turns])
            pairs = []
            for turn in turns:
                roles = {row.role: row for row in rows.get(turn.id, [])}
                if (
                    set(roles) != {"user", "assistant"}
                    or roles["assistant"].id != turn.assistant_message_id
                ):
                    raise ValueError("incomplete_persisted_pair")
                pairs.append(
                    dict(question=roles["user"].content, answer=roles["assistant"].answer_json)
                )
            return pairs, total - len(pairs)

    async def is_cancel_requested(self, turn_id: UUID) -> bool:
        return (await self.turn(turn_id)).cancel_requested_at is not None

    async def mark_recovery_unconfirmed(self, identities):
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(ViewerTurnModel)
                .where(
                    ViewerTurnModel.id.in_([UUID(x) for x in identities]),
                    ViewerTurnModel.status == "failed",
                )
                .values(
                    error_retryable=False,
                    error_message="中断前の実行停止を確認できないため、新しい処理を開始しません。",
                )
            )

    async def set_running(self, turn_id: UUID) -> bool:
        now = datetime.now(UTC)
        async with self.sessions() as session, session.begin():
            result = await session.execute(
                update(ViewerTurnModel)
                .where(
                    ViewerTurnModel.id == turn_id,
                    ViewerTurnModel.status == "queued",
                    ViewerTurnModel.cancel_requested_at.is_(None),
                )
                .values(
                    status="running",
                    current_phase="preparing_snapshot",
                    started_at=now,
                    updated_at=now,
                )
            )
            return result.rowcount == 1

    async def set_phase(self, turn_id: UUID, phase: str, **values) -> bool:
        allowed = {"codex_thread_id", "codex_turn_id", "history_truncated_pairs"}
        if set(values) - allowed:
            raise ValueError("invalid_phase_values")
        async with self.sessions() as session, session.begin():
            result = await session.execute(
                update(ViewerTurnModel)
                .where(ViewerTurnModel.id == turn_id, ViewerTurnModel.status == "running")
                .values(current_phase=phase, updated_at=datetime.now(UTC), **values)
            )
            return result.rowcount == 1

    async def finish(
        self, turn_id: UUID, status: str, *, code: str | None = None, stopped: bool = True
    ) -> bool:
        from backend.app.conversations.failures import FAILURES

        if status not in {"failed", "cancelled"} or status == "failed" and code not in FAILURES:
            raise ValueError("invalid_terminal")
        detail, retryable = FAILURES[code] if code else (None, None)
        if not stopped:
            status = "failed"
            code = code or "CODEX_UNAVAILABLE"
            detail = FAILURES[code][0] + " 実行停止を確認できないため、新しい処理を開始しません。"
            retryable = False
        now = datetime.now(UTC)
        async with self.sessions() as session, session.begin():
            result = await session.execute(
                update(ViewerTurnModel)
                .where(ViewerTurnModel.id == turn_id, ViewerTurnModel.status.in_(ACTIVE))
                .values(
                    status=status,
                    current_phase="done",
                    completed_at=now,
                    updated_at=now,
                    error_code=code,
                    error_message=detail,
                    error_retryable=retryable,
                )
            )
        if result.rowcount == 1:
            audit.terminal(turn_id, status, error_code=code)
        return result.rowcount == 1

    async def save_answer(self, turn_id: UUID, answer, safety_check) -> bool:
        async with self.sessions() as session, session.begin():
            identity = (
                await session.execute(
                    select(
                        ViewerTurnModel.repository_id,
                        ConversationModel.viewer_id,
                        ViewerTurnModel.conversation_id,
                    )
                    .join(ConversationModel)
                    .where(ViewerTurnModel.id == turn_id)
                )
            ).first()
            if identity is None:
                return False
            await session.get(RepositoryModel, identity[0], with_for_update=True)
            viewer = await session.get(ViewerModel, identity[1], with_for_update=True)
            conversation = await session.get(ConversationModel, identity[2], with_for_update=True)
            turn = await session.get(ViewerTurnModel, turn_id, with_for_update=True)
            if turn is None or turn.status != "running" or turn.cancel_requested_at is not None:
                return False
            if (
                viewer is None
                or viewer.content_revision != conversation.viewer_revision
                or viewer.commit_sha != conversation.commit_sha
                or viewer.repository_id != turn.repository_id
            ):
                from backend.app.conversations.failures import QaRunError

                raise QaRunError("VIEWER_CHANGED")
            safety_check()
            now = datetime.now(UTC)
            session.add(
                MessageModel(
                    id=turn.assistant_message_id,
                    turn_id=turn.id,
                    role="assistant",
                    content=answer.body,
                    answer_json=answer.model_dump(),
                    created_at=now,
                )
            )
            turn.status, turn.current_phase = "completed", "done"
            turn.completed_at = turn.updated_at = conversation.updated_at = now
            await session.flush()
            safety_check()
        audit.terminal(turn_id, "completed")
        return True
