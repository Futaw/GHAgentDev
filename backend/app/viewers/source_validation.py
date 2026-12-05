from __future__ import annotations

from backend.app.repositories.git_objects import (
    GitObjectError,
    ObjectGit,
    checked_path,
    source_lines,
)
from backend.app.viewers.document import SourceReference


class SourceReferenceError(RuntimeError):
    pass


class SourceReferenceValidator:
    def __init__(self, git_executable: str = "git", max_blob_bytes: int = 2_097_152):
        self.git = ObjectGit(git_executable)
        self.max_blob_bytes = min(max_blob_bytes, 2_097_152)

    async def validate(self, repository: str, commit_sha: str, references: list[SourceReference]):
        try:
            await self.git.require_commit(repository, commit_sha)
            tree = await self.git.tree(repository, commit_sha)
            for reference in references:
                checked_path(reference.path)
                entry = tree.get(reference.path.encode())
                if not entry or not entry.regular:
                    raise SourceReferenceError("Source reference is not a regular tracked file")
                blob = await self.git.blob(repository, entry, self.max_blob_bytes)
                lines = source_lines(blob)
                if (
                    reference.start_line < 1
                    or reference.end_line < reference.start_line
                    or reference.end_line > len(lines)
                ):
                    raise SourceReferenceError("Source reference line range is outside the blob")
        except SourceReferenceError:
            raise
        except Exception as exc:
            raise SourceReferenceError("Source path or Git object could not be validated") from exc

    @staticmethod
    def _validate_path(value: str) -> None:
        try:
            checked_path(value)
        except GitObjectError as exc:
            raise SourceReferenceError("Invalid source path") from exc
