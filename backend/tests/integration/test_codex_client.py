import asyncio
from pathlib import Path

import pytest

from backend.app.codex import CodexAppServer, CodexConnectionError, CodexTimeoutError
from backend.app.settings import Settings

FAKE_SERVER = Path(__file__).parents[1] / "fixtures" / "fake_app_server.py"


def make_settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        codex_executable=str(FAKE_SERVER),
        test_chat_workspace=Path.cwd(),
        codex_request_timeout_seconds=2,
        codex_restart_delay_seconds=0.05,
        sse_heartbeat_seconds=0.05,
    )


@pytest.mark.asyncio
async def test_handshake_requests_and_notifications() -> None:
    client = CodexAppServer(make_settings())
    received: list[tuple[str, dict]] = []

    async def collect(method: str, params: dict) -> None:
        received.append((method, params))

    client.add_notification_handler(collect)
    await client.start()
    try:
        account = await client.request("account/read", {"refreshToken": False})
        thread = await client.request("thread/start", {})
        await client.request(
            "turn/start",
            {"threadId": thread["thread"]["id"], "input": [{"type": "text", "text": "hello"}]},
        )
        for _ in range(20):
            if any(method == "turn/completed" for method, _ in received):
                break
            await asyncio.sleep(0.01)

        assert client.connected is True
        assert account["account"]["planType"] == "plus"
        assert (
            "item/agentMessage/delta",
            {
                "threadId": "thr_test",
                "turnId": "turn_test",
                "itemId": "item_test",
                "delta": "fake answer",
            },
        ) in received
        assert any(method == "turn/completed" for method, _ in received)
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_restarts_and_reinitializes_after_process_exit() -> None:
    client = CodexAppServer(make_settings())
    await client.start()
    first_pid = client._process.pid  # process identity is the behavior under test
    try:
        with pytest.raises(CodexConnectionError):
            await client.request("test/crash", {})
        for _ in range(100):
            if client.connected and client._process and client._process.pid != first_pid:
                break
            await asyncio.sleep(0.02)
        assert client.connected is True
        assert client._process is not None
        assert client._process.pid != first_pid
        assert (await client.request("account/read"))["account"]["type"] == "chatgpt"
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_request_timeout_is_distinct_from_connection_failure() -> None:
    settings = make_settings()
    client = CodexAppServer(settings)
    await client.start()
    try:
        settings.codex_request_timeout_seconds = 0.01
        with pytest.raises(CodexTimeoutError) as captured:
            await client.request("test/hang", {})
        assert captured.value.method == "test/hang"
        assert client.connected is True
    finally:
        await client.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind, expected",
    [
        ("commandExecution", {"decision": "decline"}),
        ("fileChange", {"decision": "decline"}),
        ("permissions", {"permissions": {}, "scope": "turn"}),
    ],
)
async def test_rejects_schema_shaped_approval_and_reader_keeps_running(kind, expected):
    client = CodexAppServer(make_settings())
    await client.start()
    try:
        response = await client.request("test/approval", {"kind": kind})
        assert response["result"] == expected
        assert client.rejection_count == 1
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_notification_handler_can_request_without_blocking_reader():
    client = CodexAppServer(make_settings())
    finished = asyncio.Event()

    async def handler(method, params):
        if method == "turn/completed":
            await client.request("account/read", {})
            finished.set()

    client.add_notification_handler(handler)
    await client.start()
    try:
        await client.request("turn/start", {})
        await asyncio.wait_for(finished.wait(), 1)
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_failed_validation_cleanup_is_propagated_without_restart(monkeypatch):
    from backend.app.codex.process import CommandTimeout

    async def output(*args, **kwargs):
        raise CommandTimeout({"status": "failed"})

    monkeypatch.setattr("backend.app.codex.client.cli_output", output)
    client = CodexAppServer(make_settings())
    with pytest.raises(CommandTimeout) as caught:
        await client.start()
    assert caught.value.cleanup["status"] == "failed"
    assert client._supervisor_task is None
    await client.stop()


async def test_large_rpc_response_notification_and_stderr_keep_reader_alive(caplog, capsys):
    import logging

    caplog.set_level(logging.DEBUG, logger="backend.app.codex.client")
    client = CodexAppServer(make_settings())
    received = asyncio.Event()

    async def collect(method, params):
        if method == "turn/completed":
            received.set()

    client.add_notification_handler(collect)
    await client.start()
    try:
        result = await client.request("test/large")
        assert result["text"] == '日本語\\"\n' * 70_000
        await asyncio.wait_for(received.wait(), 2)
        assert client.connected
        assert (await client.request("account/read"))["account"]["type"] == "chatgpt"
        assert not client._reader_task.done()
        assert not client._stderr_task.done()
        assert "never-log-sensitive" not in caplog.text + capsys.readouterr().out
    finally:
        await client.stop()


@pytest.mark.parametrize(
    "method,classification",
    [
        ("test/oversize", "frame_too_large"),
        ("test/truncated", "incomplete_frame"),
        ("test/invalid-encoding", "stdout_read_failed"),
    ],
)
async def test_transport_failure_fails_pending_requests_and_reinitializes(
    method, classification, monkeypatch, capsys
):
    from backend.app.codex.process import group_exists

    # Small explicit cap tests the production failure path without allocating 8 MiB.
    monkeypatch.setattr("backend.app.codex.client.MAX_FRAME_BYTES", 4096)
    client = CodexAppServer(make_settings())
    disconnected = asyncio.Event()

    async def observe(method, params):
        if method == "app_server/disconnected":
            disconnected.set()

    client.add_notification_handler(observe)
    await client.start()
    first = client._process
    first_reader = client._reader_task
    try:
        with pytest.raises(CodexConnectionError):
            await asyncio.wait_for(client.request(method), 1)
        await asyncio.wait_for(disconnected.wait(), 1)
        for _ in range(150):
            if client.connected and client._process is not first:
                break
            await asyncio.sleep(0.02)
        assert client.connected
        assert client._process is not first
        assert not group_exists(first.pid)
        assert first_reader.done() and not first_reader.cancelled()
        assert first_reader.exception() is None
        assert not client._pending
        assert (await client.request("account/read"))["account"]["type"] == "chatgpt"
        import json

        output = capsys.readouterr().out
        assert any(
            json.loads(line).get("classification") == classification for line in output.splitlines()
        )
        assert "never-log-sensitive" not in output
    finally:
        await client.stop()


async def test_unconfirmed_cleanup_blocks_reconnect(monkeypatch):
    from backend.app.codex import client as module
    from backend.app.codex.process import ProcessCleanupError

    original = module.close_process

    async def unconfirmed(process):
        await original(process)
        raise ProcessCleanupError({"status": "failed"})

    client = CodexAppServer(make_settings())
    await client.start()
    first = client._process
    monkeypatch.setattr(module, "close_process", unconfirmed)
    try:
        with pytest.raises(ProcessCleanupError):
            await client.discard_connection()
        await asyncio.sleep(0.15)
        assert not client.connected
        assert client._process is first
        assert client._cleanup_failure["status"] == "failed"
    finally:
        monkeypatch.setattr(module, "close_process", original)
        await client.stop()


async def test_cancelling_discard_twice_still_finishes_owned_process_cleanup(monkeypatch):
    from backend.app.codex import client as module
    from backend.app.codex.process import group_exists

    original = module.close_process
    entered = asyncio.Event()

    async def delayed_close(process):
        entered.set()
        await asyncio.sleep(0.05)
        return await original(process)

    settings = make_settings()
    settings.codex_restart_delay_seconds = 5
    client = CodexAppServer(settings)
    await client.start()
    first = client._process
    monkeypatch.setattr(module, "close_process", delayed_close)
    try:
        task = asyncio.create_task(client.discard_connection())
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert client._process is None
        assert not group_exists(first.pid)
        assert client._cleanup_failure is None
    finally:
        await client.stop()


async def test_bad_frame_during_initialize_does_not_publish_connected_state(monkeypatch):
    monkeypatch.setenv("REPOSPEC_FAKE_INIT_OVERSIZE", "1")
    monkeypatch.setattr("backend.app.codex.client.MAX_FRAME_BYTES", 4096)
    settings = make_settings()
    settings.codex_restart_delay_seconds = 5
    client = CodexAppServer(settings)
    await client.start()
    try:
        await asyncio.wait_for(asyncio.gather(client._reader_task, return_exceptions=True), 1)
        await client.wait_transport_cleanup()
        assert not client.connected
        assert client._process is None
        if not client._reader_task.cancelled():
            assert client._reader_task.exception() is None
        assert not client._pending
    finally:
        await client.stop()
