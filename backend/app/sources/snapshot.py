"""Turn-owned text snapshots. Call release only after execution is proven stopped."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from backend.app.repositories.git_objects import (
    GitObjectError,
    ObjectGit,
    checked_path,
    source_lines,
)
from backend.app.sources.errors import SourceError
from backend.app.viewers.git_refs import GitRefError, ViewerGitRefs, viewer_revision_ref


@dataclass
class SnapshotLease:
    path: Path
    manifest: dict

    def verify(self) -> None:
        if self.path.parent.is_symlink() or self.path.is_symlink() or not self.path.is_dir():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        actual = set()
        for directory, subdirectories, filenames in os.walk(self.path, followlinks=False):
            if any((Path(directory) / name).is_symlink() for name in subdirectories):
                raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
            for name in filenames:
                path = Path(directory) / name
                key = path.relative_to(self.path).as_posix()
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or key not in self.manifest["files"]
                    or path.stat().st_mode & 0o111
                ):
                    raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
                    blob = file.read(self.manifest["files"][key]["bytes"] + 1)
                if hashlib.sha256(blob).hexdigest() != self.manifest["files"][key]["sha256"]:
                    raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
                actual.add(key)
        if actual != set(self.manifest["files"]):
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")

    async def release(self, *, stopped: bool) -> None:
        if not stopped:
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        # Never follow a substituted root on removal; retain it for explicit recovery.
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        await asyncio.to_thread(shutil.rmtree, self.path)


class SnapshotService:
    def __init__(self, workspace, operations, settings):
        self.workspace, self.operations, self.settings = workspace, operations, settings
        self.git = ObjectGit(settings.git_executable, settings.qa_snapshot_timeout_seconds)
        self.refs = ViewerGitRefs(settings.git_executable)

    async def create(
        self, turn_id: UUID, repository, viewer_id: UUID, revision: int, commit: str
    ) -> SnapshotLease:
        path = self.workspace.snapshot_path(turn_id)
        path.mkdir(mode=0o700)  # Existing paths are never reused or overwritten.
        try:
            async with asyncio.timeout(self.settings.qa_snapshot_timeout_seconds):
                async with self.operations.git_objects_lock(repository.id):
                    if not self.workspace.is_valid_repository(repository.workspace_key):
                        raise SourceError("SOURCE_COMMIT_UNAVAILABLE")
                    source = self.workspace.repository_path(repository.workspace_key)
                    if (
                        await self.refs.resolve(
                            str(source), viewer_revision_ref(viewer_id, revision)
                        )
                        != commit
                    ):
                        raise SourceError("SOURCE_COMMIT_UNAVAILABLE")
                    await self.git.require_commit(source, commit)
                    tree = await self.git.tree(source, commit)
                    if len(tree) > self.settings.qa_snapshot_max_files:
                        raise SourceError("QA_SNAPSHOT_TOO_LARGE")
                    manifest = {"files": {}, "excluded": {}}
                    seen = {}
                    total = 0
                    for raw_path, entry in tree.items():
                        name = raw_path.decode("utf-8", errors="strict")
                        checked_path(name)
                        parts = name.split("/")
                        for count in range(1, len(parts) + 1):
                            prefix = "/".join(parts[:count])
                            key = checked_path(prefix)
                            if key in seen and seen[key] != prefix:
                                raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
                            seen[key] = prefix
                        reason = None
                        if not entry.regular:
                            reason = "non_regular"
                        elif (
                            await self.git.size(source, entry.oid)
                            > self.settings.viewer_source_max_file_bytes
                        ):
                            reason = "blob_limit"
                        else:
                            blob = await self.git.blob(
                                source, entry, self.settings.viewer_source_max_file_bytes
                            )
                            try:
                                source_lines(blob)
                            except GitObjectError:
                                reason = (
                                    "binary"
                                    if b"\0" in blob
                                    else "lfs"
                                    if blob.startswith(
                                        b"version https://git-lfs.github.com/spec/v1"
                                    )
                                    else "non_utf8"
                                )
                        if reason:
                            manifest["excluded"][name] = reason
                            continue
                        total += len(blob)
                        if total > self.settings.qa_snapshot_max_bytes:
                            raise SourceError("QA_SNAPSHOT_TOO_LARGE")
                        target = path / name
                        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        with target.open("xb") as file:
                            file.write(blob)
                        target.chmod(0o600)
                        manifest["files"][name] = {
                            "bytes": len(blob),
                            "sha256": hashlib.sha256(blob).hexdigest(),
                        }
                    lease = SnapshotLease(path, manifest)
                    lease.verify()
                    return lease
        except BaseException as exc:
            if getattr(exc, "cleanup", {}).get("status") != "failed":
                await asyncio.to_thread(shutil.rmtree, path)
            if isinstance(exc, SourceError | asyncio.CancelledError):
                raise
            if isinstance(exc, TimeoutError):
                raise SourceError("QA_SNAPSHOT_UNSUPPORTED") from exc
            if isinstance(exc, GitObjectError | GitRefError | UnicodeDecodeError | OSError):
                code = (
                    "QA_SNAPSHOT_TOO_LARGE"
                    if isinstance(exc, GitObjectError) and exc.reason == "output_limit"
                    else "QA_SNAPSHOT_UNSUPPORTED"
                )
                raise SourceError(code) from exc
            raise

    async def recover(self, *, stopped: bool) -> int:
        # P3-03 must supply process-stop evidence before invoking this at startup.
        if not stopped:
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        count = 0
        root = self.workspace.snapshots_root
        if root.is_symlink() or not root.is_dir():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        for path in root.iterdir():
            try:
                identity = UUID(path.name)
            except ValueError:
                continue
            if str(identity) != path.name or path.is_symlink() or not path.is_dir():
                continue
            if self.workspace.snapshot_path(identity) != path:
                raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
            await asyncio.to_thread(shutil.rmtree, path)
            count += 1
        return count
