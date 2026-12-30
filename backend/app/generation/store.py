from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, exists, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app import audit
from backend.app.conversations.models import ConversationModel
from backend.app.generation.models import GenerationJobModel, GenerationStatus, ViewerModel
from backend.app.repositories.models import RepositoryModel, RepositoryStatus
from backend.app.repositories.reservations import has_active_operation
from backend.app.viewers.freshness import freshness_expression


class GenerationReservationError(RuntimeError):
    pass


class GenerationDatabaseEncodingError(RuntimeError):
    """A fixed classification; never include connection details or stored text."""


class GenerationStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def require_utf8(self) -> None:
        async with self.sessions() as session:
            dialect = session.get_bind().dialect.name
            if dialect == "sqlite":  # Isolated tests; SQLite text is Unicode.
                return
            if (
                dialect != "postgresql"
                or await session.scalar(text("SHOW server_encoding")) != "UTF8"
            ):
                raise GenerationDatabaseEncodingError("generation_database_requires_utf8")

    async def get_viewer(self, viewer_id: UUID) -> ViewerModel | None:
        async with self.sessions() as session:
            return await session.get(ViewerModel, viewer_id)

    async def list_viewers_with_repository(
        self, repository_id: UUID
    ) -> list[tuple[ViewerModel | None, RepositoryModel, str]]:
        async with self.sessions() as session:
            result = await session.execute(
                select(ViewerModel, RepositoryModel, freshness_expression())
                .select_from(RepositoryModel)
                .outerjoin(ViewerModel, ViewerModel.repository_id == RepositoryModel.id)
                .where(RepositoryModel.id == repository_id)
                .order_by(ViewerModel.updated_at.desc())
            )
            return [(viewer, repository, freshness) for viewer, repository, freshness in result]

    async def get_viewer_with_repository(
        self, viewer_id: UUID
    ) -> tuple[ViewerModel, RepositoryModel, str] | None:
        async with self.sessions() as session:
            result = await session.execute(
                select(ViewerModel, RepositoryModel, freshness_expression())
                .join(RepositoryModel, RepositoryModel.id == ViewerModel.repository_id)
                .where(ViewerModel.id == viewer_id)
            )
            row = result.one_or_none()
            return tuple(row) if row is not None else None

    async def get_job(self, job_id: UUID) -> GenerationJobModel | None:
        async with self.sessions() as session:
            return await session.get(GenerationJobModel, job_id)

    async def get_idempotent_job(self, repository_id: UUID, key: str) -> GenerationJobModel | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(GenerationJobModel).where(
                    GenerationJobModel.repository_id == repository_id,
                    GenerationJobModel.idempotency_key == key,
                )
            )

    async def has_active_job(self, repository_id: UUID) -> bool:
        async with self.sessions() as session:
            return await has_active_operation(session, repository_id)

    async def has_active_viewer_job(self, viewer_id: UUID) -> bool:
        async with self.sessions() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            GenerationJobModel.viewer_id == viewer_id,
                            GenerationJobModel.status.in_(["queued", "running"]),
                        )
                    )
                )
            )

    async def is_queued(self, job_id: UUID) -> bool:
        async with self.sessions() as session:
            return (
                await session.scalar(
                    select(GenerationJobModel.id).where(
                        GenerationJobModel.id == job_id,
                        GenerationJobModel.status == GenerationStatus.QUEUED.value,
                        GenerationJobModel.cancel_requested_at.is_(None),
                    )
                )
            ) is not None

    async def create_job(self, job: GenerationJobModel) -> GenerationJobModel:
        async with self.sessions() as session:
            repository = await session.scalar(
                select(RepositoryModel)
                .where(RepositoryModel.id == job.repository_id)
                .with_for_update()
            )
            if repository is None or repository.status != RepositoryStatus.READY.value:
                raise GenerationReservationError("Repository is not ready")
            if await has_active_operation(session, job.repository_id):
                raise GenerationReservationError("Repository operation is already active")
            if job.viewer_id is not None:
                viewer = await session.get(ViewerModel, job.viewer_id, with_for_update=True)
                if (
                    viewer is None
                    or viewer.repository_id != job.repository_id
                    or viewer.content_revision != job.base_viewer_revision
                ):
                    raise GenerationReservationError("Viewer has changed")
            session.add(job)
            await session.commit()
            return job

    async def set_running(self, job_id: UUID) -> bool:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            result = await session.execute(
                update(GenerationJobModel)
                .where(
                    GenerationJobModel.id == job_id,
                    GenerationJobModel.status == GenerationStatus.QUEUED.value,
                    GenerationJobModel.cancel_requested_at.is_(None),
                )
                .values(
                    status=GenerationStatus.RUNNING.value,
                    current_phase="preparing_repository",
                    started_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
            return result.rowcount == 1

    async def set_phase(self, job_id: UUID, phase: str, **values: object) -> bool:
        values.update(current_phase=phase, updated_at=datetime.now(UTC))
        async with self.sessions() as session:
            result = await session.execute(
                update(GenerationJobModel)
                .where(
                    GenerationJobModel.id == job_id,
                    GenerationJobModel.status == GenerationStatus.RUNNING.value,
                )
                .values(**values)
            )
            await session.commit()
            return result.rowcount == 1

    async def request_cancel(self, job_id: UUID) -> GenerationJobModel | None:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            job = await session.get(GenerationJobModel, job_id, with_for_update=True)
            if job is None:
                return None
            queued = job.status == GenerationStatus.QUEUED.value
            if queued:
                job.cancel_requested_at = now
                job.status = GenerationStatus.CANCELLED.value
                job.completed_at = now
            elif job.status == GenerationStatus.RUNNING.value and job.cancel_requested_at is None:
                job.cancel_requested_at = now
            job.updated_at = now
            await session.commit()
            if queued:
                audit.terminal(job_id, "cancelled")
            return job

    async def is_cancel_requested(self, job_id: UUID) -> bool:
        async with self.sessions() as session:
            value = await session.scalar(
                select(GenerationJobModel.cancel_requested_at).where(
                    GenerationJobModel.id == job_id
                )
            )
            return value is not None

    async def mark_terminal(
        self,
        job_id: UUID,
        status: GenerationStatus,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
        retryable: bool | None = None,
    ) -> bool:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            result = await session.execute(
                update(GenerationJobModel)
                .where(
                    GenerationJobModel.id == job_id,
                    GenerationJobModel.status.in_(["queued", "running"]),
                )
                .values(
                    status=status.value,
                    completed_at=now,
                    updated_at=now,
                    error_code=error_code,
                    error_message=error_message[:500] if error_message else None,
                    error_retryable=retryable,
                )
            )
            await session.commit()
            if result.rowcount == 1:
                audit.terminal(job_id, status.value, error_code=error_code)
            return result.rowcount == 1

    async def save_viewer(
        self,
        job_id: UUID,
        viewer: ViewerModel,
        base_revision: int | None,
        *,
        safety_check: Callable[[], None] | None = None,
        ref_guard=None,
        create_ref: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            await session.get(RepositoryModel, viewer.repository_id, with_for_update=True)
            if base_revision is not None:
                await session.get(ViewerModel, viewer.id, with_for_update=True)
            job = await session.get(GenerationJobModel, job_id, with_for_update=True)
            if (
                job is None
                or job.status != GenerationStatus.RUNNING.value
                or job.cancel_requested_at is not None
            ):
                return False
            async with ref_guard if ref_guard is not None else nullcontext():
                if create_ref:
                    await create_ref()
                if safety_check:
                    safety_check()
                if base_revision is None:
                    session.add(viewer)
                    # The Job FK must not be updated before its Viewer exists.
                    # Both writes stay in this transaction and roll back together.
                    await session.flush()
                else:
                    result = await session.execute(
                        update(ViewerModel)
                        .where(
                            ViewerModel.id == viewer.id,
                            ViewerModel.content_revision == base_revision,
                        )
                        .values(
                            title=viewer.title,
                            summary=viewer.summary,
                            content_json=viewer.content_json,
                            sanitized_html=viewer.sanitized_html,
                            commit_sha=viewer.commit_sha,
                            renderer_version=viewer.renderer_version,
                            content_revision=base_revision + 1,
                            updated_at=now,
                        )
                    )
                    if result.rowcount != 1:
                        await session.rollback()
                        return False
                job.viewer_id = viewer.id
                job.status = GenerationStatus.COMPLETED.value
                job.current_phase = "completed"
                job.completed_at = now
                job.updated_at = now
                await session.flush()
                if safety_check:
                    safety_check()
                await session.commit()
                audit.terminal(job_id, "completed", viewer_id=viewer.id)
                return True

    async def update_appearance(
        self, viewer_id: UUID, theme_slug: str | None, density: str | None
    ) -> ViewerModel | None:
        values: dict[str, object] = {"updated_at": datetime.now(UTC)}
        if theme_slug is not None:
            values["theme_slug"] = theme_slug
        if density is not None:
            values["density"] = density
        async with self.sessions() as session:
            result = await session.execute(
                update(ViewerModel).where(ViewerModel.id == viewer_id).values(**values)
            )
            await session.commit()
            return await session.get(ViewerModel, viewer_id) if result.rowcount else None

    async def delete_viewer(
        self, viewer_id: UUID, *, ref_guard=None, delete_refs=None, restore_refs=None
    ) -> bool:
        async with self.sessions() as session:
            repository_id = await session.scalar(
                select(ViewerModel.repository_id).where(ViewerModel.id == viewer_id)
            )
            if repository_id is None:
                return False
            repository = await session.get(RepositoryModel, repository_id, with_for_update=True)
            viewer = await session.get(ViewerModel, viewer_id, with_for_update=True)
            if viewer is None:
                return False
            if (
                repository is None
                or repository.status not in {"ready", "failed"}
                or await has_active_operation(session, repository_id)
            ):
                raise GenerationReservationError("Repository operation is active")
            async with ref_guard if ref_guard is not None else nullcontext():
                try:
                    if delete_refs:
                        await delete_refs()
                    result = await session.execute(
                        delete(ViewerModel).where(ViewerModel.id == viewer_id)
                    )
                    await session.commit()
                    return result.rowcount == 1
                except BaseException:
                    await session.rollback()
                    if restore_refs:
                        await restore_refs()
                    raise

    async def recover_interrupted(self) -> list[UUID]:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            ids = list(
                await session.scalars(
                    select(GenerationJobModel.id).where(
                        GenerationJobModel.status.in_(["queued", "running"])
                    )
                )
            )
            await session.execute(
                update(GenerationJobModel)
                .where(GenerationJobModel.id.in_(ids))
                .values(
                    status="failed",
                    error_code="OPERATION_INTERRUPTED",
                    error_message="処理が中断されました。再試行してください。",
                    error_retryable=True,
                    completed_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
            return ids

    async def cleanup_terminal(self, retention_days: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        async with self.sessions() as session:
            result = await session.execute(
                delete(GenerationJobModel).where(
                    GenerationJobModel.status.in_(["completed", "failed", "cancelled"]),
                    GenerationJobModel.updated_at < cutoff,
                )
            )
            await session.commit()
            return result.rowcount

    async def retained_refs(self, repository_id, viewer_id=None):
        from backend.app.viewers.git_refs import viewer_revision_ref

        async with self.sessions() as session:
            query = select(ViewerModel).where(ViewerModel.repository_id == repository_id)
            if viewer_id is not None:
                query = query.where(ViewerModel.id == viewer_id)
            viewers = list(await session.scalars(query))
            expected = {
                viewer_revision_ref(v.id, v.content_revision): v.commit_sha for v in viewers
            }
            conversations = await session.scalars(
                select(ConversationModel).where(
                    ConversationModel.viewer_id.in_([v.id for v in viewers])
                )
            )
            for conversation in conversations:
                ref = viewer_revision_ref(conversation.viewer_id, conversation.viewer_revision)
                if ref in expected and expected[ref] != conversation.commit_sha:
                    raise GenerationReservationError("Stored revision Commit mismatch")
                expected[ref] = conversation.commit_sha
            return expected

    async def has_conversation(self, viewer_id, revision):
        async with self.sessions() as session:
            return (
                await session.scalar(
                    select(ConversationModel.id).where(
                        ConversationModel.viewer_id == viewer_id,
                        ConversationModel.viewer_revision == revision,
                    )
                )
                is not None
            )
