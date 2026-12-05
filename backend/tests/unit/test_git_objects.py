import asyncio
import os
import sys

import pytest
from pydantic import ValidationError

from backend.app.repositories.git_objects import GitObjectError, ObjectGit, source_lines
from backend.app.settings import Settings


@pytest.mark.parametrize("kind", ["limit", "timeout", "cancel_spawn"])
async def test_bounded_git_command_reaps_owned_process(tmp_path, monkeypatch, kind):
    import backend.app.repositories.git_objects as module

    original = asyncio.create_subprocess_exec
    processes = []

    async def create(*args, **kwargs):
        if kind == "cancel_spawn":
            await asyncio.sleep(0.03)
        process = await original(
            sys.executable,
            "-c",
            "print('x'*1000000)" if kind == "limit" else "import time; time.sleep(30)",
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", create)
    command = ObjectGit(seconds=0.01 if kind == "timeout" else 5)
    if kind == "cancel_spawn":
        task = asyncio.create_task(command.run(tmp_path, [], 64))
        await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(GitObjectError if kind == "limit" else TimeoutError):
            await command.run(tmp_path, [], 64)
    assert processes
    for process in processes:
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)


@pytest.mark.parametrize(
    "values",
    [
        {"viewer_source_max_file_bytes": 2097153},
        {"source_max_lines": 501},
        {"source_max_response_bytes": 262145},
        {"qa_snapshot_max_bytes": 134217729},
        {"qa_snapshot_max_files": 20001},
        {"source_timeout_seconds": float("nan")},
    ],
)
def test_limits_cannot_be_raised_by_configuration(tmp_path, values):
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            test_chat_workspace=tmp_path,
            **values,
        )


def test_lf_line_counting_keeps_non_lf_separators():
    assert source_lines(b"") == []
    assert source_lines(b"a\n") == ["a"]
    assert source_lines(b"a\r\n\n") == ["a", ""]
    assert source_lines("a\u2028b\rc".encode()) == ["a\u2028b\rc"]
