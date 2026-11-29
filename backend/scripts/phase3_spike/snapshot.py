"""Disposable fixed-commit snapshot experiment, not a cache or app service."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from backend.app.codex.process import close_process


@dataclass(frozen=True)
class Limits:
    blob: int = 2 * 1024 * 1024
    total: int = 128 * 1024 * 1024
    files: int = 20000
    tree: int = 16 * 1024 * 1024
    seconds: float = 60


class SnapshotError(ValueError):
    pass


def checked_path(path: str) -> str:
    if (
        not path
        or len(path) > 500
        or "\\" in path
        or any(unicodedata.category(c).startswith("C") for c in path)
        or any(p in {"", ".", ".."} or p.casefold() == ".git" for p in path.split("/"))
    ):
        raise SnapshotError("unsafe_path")
    return unicodedata.normalize("NFC", path).casefold()


async def git(repository: Path, args: list[str], limit: int) -> bytes:
    # No ambient Git environment, credentials, user config or hooks.
    environment = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            "/usr/bin/git",
            "--no-replace-objects",
            "-C",
            str(repository),
            "-c",
            "core.hooksPath=/dev/null",
            *args,
            env=environment,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    )
    cancelled = False
    while True:
        try:
            process = await asyncio.shield(spawn)
            break
        except asyncio.CancelledError:
            cancelled = True

    async def read(stream, maximum):
        result = bytearray()
        while chunk := await stream.read(65536):
            if len(result) + len(chunk) > maximum:
                raise SnapshotError("git_output_limit")
            result.extend(chunk)
        return bytes(result)

    tasks = [
        asyncio.create_task(read(process.stdout, limit)),
        asyncio.create_task(read(process.stderr, 65536)),
    ]
    try:
        if cancelled:
            raise asyncio.CancelledError
        stdout, _ = await asyncio.gather(*tasks)
        if await process.wait() != 0:
            raise SnapshotError("git_failed")
        return stdout
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Stop/drain owned group even on timeout, cancellation and output overflow.
        cleanup = asyncio.create_task(close_process(process))
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                continue


async def populate(repository: Path, commit: str, destination: Path, limits: Limits) -> dict:
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise SnapshotError("invalid_commit")
    if (await git(repository, ["cat-file", "-t", commit], 32)).strip() != b"commit":
        raise SnapshotError("not_commit")
    raw = await git(repository, ["ls-tree", "-r", "-z", commit], limits.tree)
    entries = raw.split(b"\0")[:-1]
    if len(entries) > limits.files:
        raise SnapshotError("file_limit")
    manifest = {"files": {}, "excluded": {}}
    seen: dict[str, str] = {}
    total = 0
    for entry in entries:
        metadata, raw_path = entry.split(b"\t", 1)
        path = raw_path.decode("utf-8", errors="strict")
        key = checked_path(path)
        # Check every directory prefix too: Foo/a and foo/b collide on macOS.
        parts = path.split("/")
        for count in range(1, len(parts) + 1):
            prefix = "/".join(parts[:count])
            canonical = checked_path(prefix)
            if canonical in seen and seen[canonical] != prefix:
                raise SnapshotError("path_collision")
            seen[canonical] = prefix
        mode, kind, oid = metadata.decode("ascii").split()
        if re.fullmatch(r"[0-9a-f]{40}", oid) is None:
            raise SnapshotError("invalid_object")
        reason = None
        if mode not in {"100644", "100755"} or kind != "blob":
            reason = "non_regular"
        else:
            size = int(await git(repository, ["cat-file", "-s", oid], 32))
            if size > limits.blob:
                reason = "blob_limit"
            else:
                blob = await git(repository, ["cat-file", "blob", oid], limits.blob)
                if len(blob) != size:
                    raise SnapshotError("blob_size_mismatch")
                try:
                    blob.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    reason = "non_utf8"
                if b"\0" in blob:
                    reason = "binary"
                if blob.startswith(b"version https://git-lfs.github.com/spec/v1"):
                    reason = "lfs"
        if reason:
            manifest["excluded"][path] = reason
            continue
        total += len(blob)
        if total > limits.total:
            raise SnapshotError("total_limit")
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as file:
            file.write(blob)
        target.chmod(0o600)
        digest = hashlib.sha256(blob).hexdigest()
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise SnapshotError("hash_mismatch")
        manifest["files"][path] = {"sha256": digest, "bytes": len(blob), "key": key}
    return manifest


@asynccontextmanager
async def snapshot(
    repository: Path,
    commit: str,
    parent: Path,
    limits: Limits | None = None,
    *,
    cleanup_allowed: Callable[[], bool] | None = None,
):
    limits = limits or Limits()
    # New private directory prevents file/symlink substitution by repository content.
    directory = tempfile.mkdtemp(prefix="qa-snapshot-", dir=parent)
    git_stopped = True
    try:
        destination = await asyncio.to_thread(Path(directory).resolve)
        async with asyncio.timeout(limits.seconds):
            manifest = await populate(repository, commit, destination, limits)
        yield destination, manifest
    except BaseException as exc:
        git_stopped = getattr(exc, "cleanup", {}).get("status") != "failed"
        raise
    finally:
        if git_stopped and (cleanup_allowed is None or cleanup_allowed()):
            shutil.rmtree(directory)
