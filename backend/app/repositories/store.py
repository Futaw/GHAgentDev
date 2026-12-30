from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app import audit
from backend.app.generation.models import GenerationJobModel, ViewerModel
from backend.app.repositories.models import RepositoryModel, RepositoryStatus
from backend.app.repositories.reservations import has_active_operation
from backend.app.viewers.freshness import freshness_expression


class DuplicateRepositoryError(RuntimeError):
    def __init__(self, repository_id: UUID | None = None) -> None:
        super().__init__("Repository is already registered")
        self.repository_id = repository_id


class RepositoryStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def create(self, repository: RepositoryModel) -> RepositoryModel:
        async with self.sessions() as session:
            session.add(repository)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                existing = await session.scalar(
                    select(RepositoryModel).where(
                        RepositoryModel.canonical_github_url == repository.canonical_github_url
                    )
                )
                raise DuplicateRepositoryError(existing.id if existing else None) from exc
            return repository

    async def list(self) -> list[RepositoryModel]:
        async with self.sessions() as session:
            result = await session.scalars(
                select(RepositoryModel).order_by(RepositoryModel.updated_at.desc())
            )
            return list(result)

    async def with_viewer_counts(
        self, repository_id: UUID | None = None
    ) -> list[tuple[RepositoryModel, int, int, int]]:
        freshness = freshness_expression()
        counts = (
            select(
                ViewerModel.repository_id,
                func.count(ViewerModel.id).label("total"),
                func.count().filter(freshness == "outdated").label("outdated"),
                func.count().filter(freshness == "unknown").label("unknown"),
            )
            .join(RepositoryModel, RepositoryModel.id == ViewerModel.repository_id)
            .group_by(ViewerModel.repository_id)
        )
        if repository_id is not None:
            counts = counts.where(ViewerModel.repository_id == repository_id)
        counts = counts.subquery()
        statement = (
            select(
                RepositoryModel,
                func.coalesce(counts.c.total, 0),
                func.coalesce(counts.c.outdated, 0),
                func.coalesce(counts.c.unknown, 0),
            )
            .outerjoin(counts, counts.c.repository_id == RepositoryModel.id)
            .order_by(RepositoryModel.updated_at.desc())
        )
        if repository_id is not None:
            statement = statement.where(RepositoryModel.id == repository_id)
        async with self.sessions() as session:
            result = await session.execute(statement)
            return [(model, total, outdated, unknown) for model, total, outdated, unknown in result]

    async def get(self, repository_id: UUID) -> RepositoryModel | None:
        async with self.sessions() as session:
            return await session.get(RepositoryModel, repository_id)

    async def get_by_url(self, canonical_url: str) -> RepositoryModel | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(RepositoryModel).where(RepositoryModel.canonical_github_url == canonical_url)
            )

    async def has_active_generation(self, repository_id: UUID) -> bool:
        async with self.sessions() as session:
            return await has_active_operation(session, repository_id)

    async def delete(self, repository_id: UUID) -> bool:
        async with self.sessions() as session:
            result = await session.execute(
                delete(RepositoryModel).where(RepositoryModel.id == repository_id)
            )
            await session.commit()
            return result.rowcount == 1

    async def begin_operation(
        self,
        repository_id: UUID,
        expected: Collection[RepositoryStatus],
        new_status: RepositoryStatus,
    ) -> RepositoryModel | None:
        async with self.sessions() as session:
            repository = await session.scalar(
                select(RepositoryModel).where(RepositoryModel.id == repository_id).with_for_update()
            )
            if repository is None or repository.status not in {item.value for item in expected}:
                await session.rollback()
                return None
            if await has_active_operation(session, repository_id):
                await session.rollback()
                return None
            repository.status = new_status.value
            repository.last_error_code = None
            repository.last_error_message = None
            repository.updated_at = datetime.now(UTC)
            await session.commit()
            return repository

    async def prepare_delete(
        self, repository_id: UUID
    ) -> tuple[RepositoryModel | None, str | None]:
        """Lock and validate a repository, then remove only terminal job history."""
        async with self.sessions() as session:
            repository = await session.scalar(
                select(RepositoryModel).where(RepositoryModel.id == repository_id).with_for_update()
            )
            if repository is None:
                return None, "not_found"
            if repository.status not in {
                RepositoryStatus.READY.value,
                RepositoryStatus.FAILED.value,
            }:
                return repository, "busy"
            if await has_active_operation(session, repository_id):
                return repository, "busy"
            viewer = await session.scalar(
                select(ViewerModel.id).where(ViewerModel.repository_id == repository_id).limit(1)
            )
            if viewer is not None:
                return repository, "in_use"
            await session.execute(
                delete(GenerationJobModel).where(
                    GenerationJobModel.repository_id == repository_id,
                    GenerationJobModel.status.in_(["completed", "failed", "cancelled"]),
                )
            )
            await session.commit()
            return repository, None

    async def mark_ready(
        self,
        repository_id: UUID,
        default_branch: str,
        commit_sha: str,
    ) -> None:
        now = datetime.now(UTC)
        async with self.sessions() as session:
            result = await session.execute(
                update(RepositoryModel)
                .where(
                    RepositoryModel.id == repository_id,
                    RepositoryModel.status.in_(
                        [
                            RepositoryStatus.CLONING.value,
                            RepositoryStatus.SYNCING.value,
                        ]
                    ),
                )
                .values(
                    status=RepositoryStatus.READY.value,
                    default_branch=default_branch,
                    latest_commit_sha=commit_sha,
                    last_synced_at=now,
                    last_error_code=None,
                    last_error_message=None,
                    updated_at=now,
                )
            )
            await session.commit()
            if result.rowcount == 1:
                audit.terminal(repository_id, "completed")

    async def mark_failed(self, repository_id: UUID, code: str, message: str) -> None:
        async with self.sessions() as session:
            await session.execute(
                update(RepositoryModel)
                .where(RepositoryModel.id == repository_id)
                .values(
                    status=RepositoryStatus.FAILED.value,
                    last_error_code=code,
                    last_error_message=message[:500],
                    updated_at=datetime.now(UTC),
                )
            )
            await session.commit()
            audit.terminal(
                repository_id,
                "interrupted" if code == "OPERATION_INTERRUPTED" else "failed",
                error_code=code,
            )

    async def recover_interrupted(self) -> int:
        async with self.sessions() as session:
            result = await session.execute(
                update(RepositoryModel)
                .where(
                    RepositoryModel.status.in_(
                        [
                            RepositoryStatus.PENDING.value,
                            RepositoryStatus.CLONING.value,
                            RepositoryStatus.SYNCING.value,
                        ]
                    )
                )
                .returning(RepositoryModel.id)
                .values(
                    status=RepositoryStatus.FAILED.value,
                    last_error_code="OPERATION_INTERRUPTED",
                    last_error_message="処理が中断されました。再試行してください。",
                    updated_at=datetime.now(UTC),
                )
            )
            ids = list(result.scalars())
            await session.commit()
        for identity in ids:
            audit.emit(
                "repository.recovery",
                "interrupted",
                repository_id=identity,
                error_code="OPERATION_INTERRUPTED",
            )
        return len(ids)
