from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from backend.app.conversations.models import ConversationModel, MessageModel, ViewerTurnModel
from backend.app.generation.models import ViewerModel
from backend.app.repositories.models import RepositoryModel
from backend.app.sources.errors import SourceError


@dataclass(frozen=True)
class SourceContext:
    repository_id: UUID
    workspace_key: str
    github_url: str
    viewer_id: UUID
    revision: int
    commit: str
    reference: dict


class SourceStore:
    def __init__(self, sessions):
        self.sessions = sessions

    async def repository_id(self, kind: str, identity: UUID) -> UUID:
        async with self.sessions() as session:
            if kind == "viewer":
                query = select(ViewerModel.repository_id).where(ViewerModel.id == identity)
            else:
                query = (
                    select(ViewerTurnModel.repository_id)
                    .join(MessageModel)
                    .where(
                        MessageModel.id == identity,
                        MessageModel.role == "assistant",
                        ViewerTurnModel.status == "completed",
                        ViewerTurnModel.assistant_message_id == MessageModel.id,
                    )
                )
            result = await session.scalar(query)
            if result is None:
                raise SourceError("SOURCE_NOT_FOUND")
            return result

    async def context(
        self, kind: str, identity: UUID, reference_id: str, revision: int | None
    ) -> SourceContext:
        async with self.sessions() as session:
            if kind == "viewer":
                viewer = await session.get(ViewerModel, identity)
                if viewer is None:
                    raise SourceError("SOURCE_NOT_FOUND")
                if viewer.content_revision != revision:
                    from backend.app.conversations.errors import QaError

                    raise QaError("VIEWER_CHANGED")
                saved_revision, commit = viewer.content_revision, viewer.commit_sha
                document = viewer.content_json
            else:
                row = (
                    await session.execute(
                        select(MessageModel, ViewerTurnModel, ConversationModel, ViewerModel)
                        .join(ViewerTurnModel, ViewerTurnModel.id == MessageModel.turn_id)
                        .join(
                            ConversationModel,
                            ConversationModel.id == ViewerTurnModel.conversation_id,
                        )
                        .join(ViewerModel, ViewerModel.id == ConversationModel.viewer_id)
                        .where(
                            MessageModel.id == identity,
                            MessageModel.role == "assistant",
                            ViewerTurnModel.status == "completed",
                            ViewerTurnModel.assistant_message_id == MessageModel.id,
                            ViewerTurnModel.repository_id == ViewerModel.repository_id,
                        )
                    )
                ).first()
                if row is None:
                    raise SourceError("SOURCE_NOT_FOUND")
                message, _, conversation, viewer = row
                saved_revision, commit = conversation.viewer_revision, conversation.commit_sha
                document = message.answer_json
            references = document.get("source_references", []) if isinstance(document, dict) else []
            if not isinstance(references, list):
                raise SourceError("SOURCE_NOT_FOUND")
            matches = [r for r in references if isinstance(r, dict) and r.get("id") == reference_id]
            if len(matches) != 1:
                raise SourceError("SOURCE_NOT_FOUND")
            repository = await session.get(RepositoryModel, viewer.repository_id)
            if repository is None:
                raise SourceError("SOURCE_NOT_FOUND")
            return SourceContext(
                repository.id,
                repository.workspace_key,
                repository.canonical_github_url,
                viewer.id,
                saved_revision,
                commit,
                matches[0],
            )
