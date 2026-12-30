import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.app.generation.runner import GenerationRunError, GenerationRunner, TurnCapture
from backend.app.generation.security import GenerationSecurityError


@pytest.mark.parametrize(
    "status,requested,expected",
    [
        ("interrupted", True, asyncio.CancelledError),
        ("interrupted", False, GenerationRunError),
        ("failed", True, GenerationRunError),
    ],
)
async def test_only_requested_interruption_is_cancellation(status, requested, expected):
    job_id = uuid4()
    store = SimpleNamespace(is_cancel_requested=AsyncMock(return_value=requested))
    codex = SimpleNamespace(
        connected=True, security_epoch=1, request=AsyncMock(), discard_connection=AsyncMock()
    )
    runner = object.__new__(GenerationRunner)
    runner.store = store
    runner.codex = codex
    capture = TurnCapture(
        thread_id="thread",
        job_id=job_id,
        turn_id="turn",
        completed=asyncio.get_running_loop().create_future(),
    )
    runner.captures = {"thread": capture}
    runner.inspections = {job_id: SimpleNamespace(thread_id="thread")}
    await runner._handle_notification(
        "turn/completed",
        {
            "threadId": "thread",
            "turn": {"id": "turn", "status": status, "items": []},
        },
    )
    with pytest.raises(expected):
        await capture.completed
    await runner._stop_job(job_id)
    codex.request.assert_not_awaited()
    codex.discard_connection.assert_not_awaited()
    if status == "interrupted":
        store.is_cancel_requested.assert_awaited_once_with(job_id)
    else:
        store.is_cancel_requested.assert_not_awaited()


async def test_cancel_does_not_hide_unexpected_tool_or_unconfirmed_stop():
    job_id = uuid4()
    codex = SimpleNamespace(
        connected=True, security_epoch=1, request=AsyncMock(), discard_connection=AsyncMock()
    )
    runner = object.__new__(GenerationRunner)
    runner.store = SimpleNamespace(is_cancel_requested=AsyncMock(return_value=True))
    runner.codex = codex
    capture = TurnCapture(
        thread_id="thread",
        job_id=job_id,
        turn_id="turn",
        completed=asyncio.get_running_loop().create_future(),
    )
    runner.captures = {"thread": capture}
    runner.inspections = {job_id: SimpleNamespace(thread_id="thread")}
    await runner._handle_notification(
        "turn/completed",
        {
            "threadId": "thread",
            "turn": {"id": "turn", "status": "interrupted", "items": [{"type": "mcpToolCall"}]},
        },
    )
    with pytest.raises(GenerationSecurityError):
        await capture.completed
    assert capture.terminal_status is None
    await runner._stop_job(job_id)
    codex.request.assert_awaited_once()
    codex.discard_connection.assert_awaited_once()
    runner.store.is_cancel_requested.assert_not_awaited()


async def test_cancel_with_unconfirmed_stop_is_failed_not_cancelled(tmp_path, capsys):
    from backend.app.codex.process import ProcessCleanupError
    from backend.app.settings import Settings

    job_id = uuid4()
    store = SimpleNamespace(
        set_running=AsyncMock(return_value=True),
        require_utf8=AsyncMock(),
        get_job=AsyncMock(
            return_value=SimpleNamespace(
                commit_sha="fixture", status="running", repository_id=uuid4()
            )
        ),
        mark_terminal=AsyncMock(return_value=True),
    )
    codex = SimpleNamespace(add_notification_handler=lambda handler: None)
    runner = GenerationRunner(
        codex,
        store,
        Settings(database_url="sqlite+aiosqlite:///:memory:", test_chat_workspace=tmp_path),
    )
    runner.refs = SimpleNamespace(
        resolve=AsyncMock(return_value="fixture"), create=AsyncMock(), delete=AsyncMock()
    )
    runner._generate = AsyncMock(side_effect=asyncio.CancelledError())
    runner._stop_job = AsyncMock(side_effect=ProcessCleanupError({"status": "failed"}))
    with pytest.raises(asyncio.CancelledError):
        await runner.execute(job_id, tmp_path, "https://github.com/example/repo")
    terminal = store.mark_terminal.call_args
    assert terminal.args[1] == "failed"
    assert terminal.kwargs["error_code"] == "CODEX_UNAVAILABLE"
    assert terminal.kwargs["retryable"] is False
    events = await runner.event_buffer(job_id).wait_after(0, 0)
    assert "job.failed" in [event.event_type for event in events]
    assert "job.cancelled" not in [event.event_type for event in events]
    import json

    assert any(
        json.loads(line).get("classification") == "ProcessCleanupError"
        for line in capsys.readouterr().out.splitlines()
    )
