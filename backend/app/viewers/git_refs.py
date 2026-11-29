from __future__ import annotations

import re
from uuid import UUID

from backend.app.repositories.git_objects import GitObjectError, ObjectGit, full_sha


class GitRefError(RuntimeError):
    pass


def generation_ref(job_id: UUID) -> str:
    return f"refs/repospec/generation/{job_id}"


def viewer_revision_ref(viewer_id: UUID, revision: int) -> str:
    if revision < 1:
        raise ValueError("revision must be positive")
    return f"refs/repospec/viewers/{viewer_id}/revisions/{revision}"


class ViewerGitRefs:
    def __init__(self, git_executable: str = "git"):
        self.git = ObjectGit(git_executable)

    async def create(self, repository: str, ref: str, commit_sha: str):
        await self.git.require_commit(repository, commit_sha)
        await self._run(repository, "update-ref", ref, full_sha(commit_sha), "0" * 40)

    async def delete(self, repository: str, ref: str, *, missing_ok: bool = True):
        previous = await self.resolve(repository, ref)
        if previous is None:
            if not missing_ok:
                raise GitRefError("Git ref is missing")
            return
        await self._run(repository, "update-ref", "-d", ref, previous)

    async def delete_viewer(self, repository: str, viewer_id: UUID):
        prefix = f"refs/repospec/viewers/{viewer_id}/revisions/"
        raw = await self._run(repository, "for-each-ref", "--format=%(refname)", prefix)
        for ref in raw.decode().splitlines():
            await self.delete(repository, ref)

    async def reconcile(self, repository: str, expected: set[str]) -> list[str]:
        raw = await self._run(repository, "for-each-ref", "--format=%(refname)", "refs/repospec/")
        stale = [ref for ref in raw.decode().splitlines() if ref not in expected]
        for ref in stale:
            await self.delete(repository, ref, missing_ok=False)
        return stale

    async def resolve(self, repository: str, ref: str) -> str | None:
        if ref != "HEAD" and not re.fullmatch(r"refs/repospec/[a-z0-9/-]+", ref):
            raise GitRefError("Invalid managed ref")
        try:
            raw = await self.git.run(repository, ["rev-parse", "--verify", "--quiet", ref], 64)
        except GitObjectError as exc:
            if exc.returncode == 1:
                return None
            raise GitRefError("Git ref lookup failed") from exc
        return full_sha(raw.decode().strip())

    async def restore(self, repository: str, expected: dict[str, str]):
        # Validate every existing ref before creating missing refs; never retarget.
        missing = []
        for ref, sha in expected.items():
            full_sha(sha)
            current = await self.resolve(repository, ref)
            if current is not None and current != sha:
                raise GitRefError("Git ref commit mismatch")
            await self.git.require_commit(repository, sha)
            if current is None:
                missing.append((ref, sha))
        for ref, sha in missing:
            await self.create(repository, ref, sha)

    async def _run(self, repository: str, *args: str) -> bytes:
        try:
            return await self.git.run(repository, list(args))
        except GitObjectError as exc:
            raise GitRefError("Git ref operation failed") from exc
