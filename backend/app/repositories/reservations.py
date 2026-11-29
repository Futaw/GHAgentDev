"""Queries run only after the common Repository row lock on admission paths."""

from sqlalchemy import select

from backend.app.conversations.models import ViewerTurnModel
from backend.app.generation.models import GenerationJobModel


async def has_active_operation(session, repository_id):
    for model in (GenerationJobModel, ViewerTurnModel):
        if (
            await session.scalar(
                select(model.id)
                .where(
                    model.repository_id == repository_id, model.status.in_(["queued", "running"])
                )
                .limit(1)
            )
            is not None
        ):
            return True
    return False
