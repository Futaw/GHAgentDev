"""Minimal crash-recovery evidence outside the model-readable snapshot root."""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import UUID

from backend.app.repositories.workspace import UnsafeWorkspaceError
from backend.app.sources.errors import SourceError
from backend.app.sources.snapshot import SnapshotLease


class SnapshotOwnership:
    def __init__(self, workspace):
        self.workspace = workspace
        self.root = workspace.root / "qa-snapshot-owners"

    def _path(self, identity: UUID) -> Path:
        if self.root.is_symlink():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        self.root.mkdir(mode=0o700, exist_ok=True)
        path = self.root / f"{identity}.json"
        if path.is_symlink():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        return path

    def record(self, identity: UUID, state: str, pid: int | None = None) -> None:
        path = self._path(identity)
        temporary = path.with_suffix(".tmp")
        if temporary.is_symlink():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        # fsync before model submission: after a crash, unknown evidence blocks execution.
        with os.fdopen(
            os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w"
        ) as file:
            json.dump({"state": state, "process_group": pid}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        descriptor = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    async def release(self, identity: UUID, lease: SnapshotLease) -> None:
        self.record(identity, "stopped")
        await lease.release(stopped=True)
        self._path(identity).unlink()

    @staticmethod
    def _stopped(value: dict) -> bool:
        if value.get("state") in {"not_started", "stopped"}:
            return True
        pid = value.get("process_group")
        if value.get("state") != "running" or type(pid) is not int or pid <= 1:
            return False
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            pass
        # A live, possibly reused PID is never killed or treated as proof of stop.
        return False

    async def recover(self) -> dict:
        roots = self.workspace.snapshots_root
        if roots.is_symlink() or not roots.is_dir() or self.root.is_symlink():
            raise SourceError("QA_SNAPSHOT_UNSUPPORTED")
        identities = set()
        for path in [*roots.iterdir(), *(self.root.iterdir() if self.root.exists() else [])]:
            try:
                identity = UUID(path.stem if path.suffix in {".json", ".tmp"} else path.name)
            except ValueError:
                continue
            identities.add(identity)
        recovered, blocked = [], []
        for identity in sorted(identities, key=str):
            try:
                path = self._path(identity)
                if path.stat().st_size > 1024:
                    raise ValueError("invalid_owner")
                value = json.loads(path.read_text())
                snapshot = self.workspace.snapshot_path(identity)
                if not isinstance(value, dict) or not self._stopped(value):
                    raise ValueError("unconfirmed_owner")
                if snapshot.exists():
                    await SnapshotLease(snapshot, {}).release(stopped=True)
                path.unlink()
                path.with_suffix(".tmp").unlink(missing_ok=True)
                recovered.append(str(identity))
            except (ValueError, OSError, SourceError, UnsafeWorkspaceError):
                blocked.append(str(identity))
        return {"recovered": recovered, "blocked": blocked}
