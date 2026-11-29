"""Bounded, isolated Git object/ref commands. Never checkout or filter content."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from backend.app.codex.process import close_process

MAX_BLOB = 2_097_152
MAX_TREE = 16_777_216


class GitObjectError(RuntimeError):
    def __init__(self, reason: str, returncode: int | None = None):
        super().__init__(reason)
        self.reason, self.returncode = reason, returncode


def full_sha(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise GitObjectError("invalid_commit")
    return value


def checked_path(value: str) -> str:
    if (
        not value
        or len(value) > 500
        or "\\" in value
        or any(unicodedata.category(c).startswith("C") for c in value)
        or any(p in {"", ".", ".."} or p.casefold() == ".git" for p in value.split("/"))
    ):
        raise GitObjectError("invalid_path")
    return unicodedata.normalize("NFC", value).casefold()


def source_lines(blob: bytes) -> list[str]:
    if b"\0" in blob or blob.startswith(b"version https://git-lfs.github.com/spec/v1"):
        raise GitObjectError("unsupported_blob")
    try:
        text = blob.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise GitObjectError("unsupported_blob") from exc
    if not text:
        return []
    parts = text.split("\n")
    # Strip CR only from CRLF, never reinterpret a lone CR/Unicode line separator.
    lines = [part.removesuffix("\r") for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    oid: str

    @property
    def regular(self) -> bool:
        return self.mode in {"100644", "100755"} and self.kind == "blob"


class ObjectGit:
    def __init__(self, executable: str = "git", seconds: float = 10):
        self.executable, self.seconds = executable, seconds

    async def run(self, repository: str | Path, args: list[str], limit: int = MAX_TREE) -> bytes:
        try:
            async with asyncio.timeout(self.seconds):
                return await self._run(repository, args, limit)
        except TimeoutError:
            raise
        except OSError as exc:
            raise GitObjectError("command_unavailable") from exc

    async def _run(self, repository: str | Path, args: list[str], limit: int) -> bytes:
        environment = {
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
        }
        spawn = asyncio.create_task(
            asyncio.create_subprocess_exec(
                self.executable,
                "--no-replace-objects",
                "-C",
                str(repository),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "credential.helper=",
                "-c",
                "protocol.allow=never",
                "-c",
                "gc.auto=0",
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
                    raise GitObjectError("output_limit")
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
                raise GitObjectError("command_failed", process.returncode)
            return stdout
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            cleanup = asyncio.create_task(close_process(process))
            cancelled_during_cleanup = False
            while True:
                try:
                    await asyncio.shield(cleanup)
                    break
                except asyncio.CancelledError:
                    cancelled_during_cleanup = True
            if cancelled_during_cleanup:
                raise asyncio.CancelledError

    async def require_commit(self, repository, sha: str) -> None:
        if (await self.run(repository, ["cat-file", "-t", full_sha(sha)], 32)).strip() != b"commit":
            raise GitObjectError("invalid_commit")

    async def tree(self, repository, sha: str) -> dict[bytes, TreeEntry]:
        raw = await self.run(repository, ["ls-tree", "-r", "-z", full_sha(sha)])
        if raw and not raw.endswith(b"\0"):
            raise GitObjectError("invalid_tree")
        result = {}
        for row in raw.split(b"\0")[:-1]:
            meta, path = row.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split()
            if path in result:
                raise GitObjectError("invalid_tree")
            result[path] = TreeEntry(mode, kind, full_sha(oid))
        return result

    async def blob(self, repository, entry: TreeEntry, maximum: int = MAX_BLOB) -> bytes:
        maximum = min(maximum, MAX_BLOB)
        if not entry.regular:
            raise GitObjectError("unsupported_blob")
        size = await self.size(repository, entry.oid)
        if size > maximum:
            raise GitObjectError("blob_limit")
        blob = await self.run(repository, ["cat-file", "blob", entry.oid], maximum)
        if len(blob) != size:
            raise GitObjectError("blob_size_mismatch")
        return blob

    async def size(self, repository, oid: str) -> int:
        raw = await self.run(repository, ["cat-file", "-s", full_sha(oid)], 32)
        if re.fullmatch(rb"[0-9]+\n", raw) is None:
            raise GitObjectError("invalid_object")
        return int(raw)
