from __future__ import annotations

import asyncio
import json
from urllib.parse import quote
from uuid import UUID

from pydantic import ValidationError

from backend.app.repositories.git_objects import (
    GitObjectError,
    ObjectGit,
    checked_path,
    full_sha,
    source_lines,
)
from backend.app.repositories.url import normalize_github_url
from backend.app.sources.errors import SourceError
from backend.app.viewers.document import SourceReference
from backend.app.viewers.git_refs import GitRefError, ViewerGitRefs, viewer_revision_ref

LANGUAGES = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "jsx",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".json": "json",
    ".md": "markdown",
    ".html": "html",
    ".css": "css",
    ".sql": "sql",
    ".sh": "bash",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".cpp": "cpp",
}


class SourceService:
    def __init__(self, store, workspace, operations, settings):
        self.store, self.workspace, self.operations, self.settings = (
            store,
            workspace,
            operations,
            settings,
        )
        self.git = ObjectGit(settings.git_executable, settings.source_timeout_seconds)
        self.refs = ViewerGitRefs(settings.git_executable)

    async def read(
        self, kind: str, identity: UUID, reference_id: str, revision: int | None, page: int
    ) -> bytes:
        try:
            async with asyncio.timeout(self.settings.source_timeout_seconds):
                repository_id = await self.store.repository_id(kind, identity)
                async with self.operations.git_objects_lock(repository_id):
                    # Reload after waiting: deletion/regeneration must not return stale context.
                    context = await self.store.context(kind, identity, reference_id, revision)
                    if context.repository_id != repository_id:
                        raise SourceError("SOURCE_NOT_FOUND")
                    if not self.workspace.is_valid_repository(context.workspace_key):
                        raise SourceError("SOURCE_COMMIT_UNAVAILABLE")
                    path = self.workspace.repository_path(context.workspace_key)
                    try:
                        full_sha(context.commit)
                        if (
                            await self.refs.resolve(
                                str(path), viewer_revision_ref(context.viewer_id, context.revision)
                            )
                            != context.commit
                        ):
                            raise SourceError("SOURCE_COMMIT_UNAVAILABLE")
                        await self.git.require_commit(path, context.commit)
                    except (GitObjectError, GitRefError) as exc:
                        raise SourceError("SOURCE_COMMIT_UNAVAILABLE") from exc
                    try:
                        checked_path(context.reference.get("path", ""))
                    except (GitObjectError, TypeError) as exc:
                        raise SourceError("SOURCE_PATH_INVALID") from exc
                    try:
                        reference = SourceReference.model_validate(context.reference, strict=True)
                    except ValidationError as exc:
                        raise SourceError("SOURCE_RANGE_INVALID") from exc
                    tree = await self.git.tree(path, context.commit)
                    entry = tree.get(reference.path.encode())
                    if entry is None:
                        raise SourceError("SOURCE_NOT_FOUND")
                    blob = await self.git.blob(
                        path, entry, self.settings.viewer_source_max_file_bytes
                    )
                    lines = source_lines(blob)
                    if reference.end_line > len(lines):
                        raise SourceError("SOURCE_RANGE_INVALID")
                    start, end = (
                        max(1, reference.start_line - 20),
                        min(len(lines), reference.end_line + 20),
                    )
                    size = self.settings.source_max_lines
                    page_count = (end - start + size) // size
                    if page < 0 or page >= page_count:
                        raise SourceError("SOURCE_RANGE_INVALID")
                    start += page * size
                    end = min(end, start + size - 1)
                    canonical = normalize_github_url(context.github_url).canonical_url
                    github = (
                        canonical
                        + "/blob/"
                        + context.commit
                        + "/"
                        + "/".join(quote(p, safe="") for p in reference.path.split("/"))
                        + f"#L{reference.start_line}-L{reference.end_line}"
                    )
                    suffix = (
                        "." + reference.path.rsplit(".", 1)[-1].lower()
                        if "." in reference.path
                        else ""
                    )
                    payload = dict(
                        reference_id=reference_id,
                        repository_id=str(context.repository_id),
                        commit_sha=context.commit,
                        path=reference.path,
                        reference_start_line=reference.start_line,
                        reference_end_line=reference.end_line,
                        start_line=start,
                        end_line=end,
                        total_lines=len(lines),
                        page=page,
                        page_count=page_count,
                        lines=[{"number": n, "text": lines[n - 1]} for n in range(start, end + 1)],
                        language=LANGUAGES.get(suffix, "text"),
                        github_url=github,
                    )
                    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
                    if len(raw) > self.settings.source_max_response_bytes:
                        raise SourceError("SOURCE_TOO_LARGE")
                    return raw
        except TimeoutError as exc:
            raise SourceError("SOURCE_TIMEOUT") from exc
        except GitObjectError as exc:
            code = (
                "SOURCE_TOO_LARGE"
                if exc.reason in {"blob_limit", "output_limit"}
                else "SOURCE_UNSUPPORTED"
                if exc.reason == "unsupported_blob"
                else "SOURCE_COMMIT_UNAVAILABLE"
            )
            raise SourceError(code) from exc

    async def verify_revision(self, viewer) -> None:
        # Caller holds the Repository operation lock; this never creates a ref.
        async with self.operations.git_objects_lock(viewer.repository_id):
            repository = await self.store_repository(viewer.repository_id)
            if not self.workspace.is_valid_repository(repository.workspace_key):
                raise SourceError("SOURCE_COMMIT_UNAVAILABLE")
            path = self.workspace.repository_path(repository.workspace_key)
            try:
                full_sha(viewer.commit_sha)
                if (
                    await self.refs.resolve(
                        str(path), viewer_revision_ref(viewer.id, viewer.content_revision)
                    )
                    != viewer.commit_sha
                ):
                    raise SourceError("SOURCE_COMMIT_UNAVAILABLE")
                await self.git.require_commit(path, viewer.commit_sha)
            except (GitObjectError, GitRefError) as exc:
                raise SourceError("SOURCE_COMMIT_UNAVAILABLE") from exc

    async def store_repository(self, identity):
        from backend.app.repositories.models import RepositoryModel

        async with self.store.sessions() as session:
            repository = await session.get(RepositoryModel, identity)
            if repository is None:
                raise SourceError("SOURCE_NOT_FOUND")
            return repository
