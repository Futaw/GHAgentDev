import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from backend.app.chat import ChatConflictError, ChatLimitError, ChatNotFoundError, ChatService
from backend.app.main import create_app
from backend.app.streaming import StreamLimiter
from backend.tests.integration.test_codex_client import make_settings


class ControlledCodex:
    def __init__(self):
        self.turn_started = asyncio.Event()
        self.interrupted = asyncio.Event()
        self.calls = 0

    def add_notification_handler(self, _handler):
        pass

    async def ensure_connected(self):
        pass

    async def request(self, method, params):
        if method == "thread/start":
            return {"thread": {"id": str(uuid4())}}
        if method == "turn/start":
            self.calls += 1
            self.turn_started.set()
            return {"turn": {"id": "model-turn"}}
        if method == "turn/interrupt":
            self.interrupted.set()
            return {}
        raise AssertionError(method)


async def notify(service, session, method, **payload):
    await service._handle_notification(
        method, {"threadId": session.codex_thread_id, "turnId": "model-turn", **payload}
    )


async def test_chat_snapshot_cursor_and_lost_response_idempotency(capsys):
    config = make_settings().model_copy(update={"sse_event_buffer_size": 2})
    codex = ControlledCodex()
    service = ChatService(codex, config)
    app = create_app(config)
    app.state.chat_service = service
    app.state.settings = config
    app.state.stream_limiter = StreamLimiter(2)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://fixture"
        ) as client:
            created = await client.post("/api/chat/sessions")
            url = f"/api/chat/sessions/{created.json()['id']}"
            session = service.get_session(created.json()["id"])
            headers = {"Idempotency-Key": "P403_KEY_FIXTURE", "X-Trace-ID": "chat-create-403"}
            posted = await client.post(
                f"{url}/messages", json={"content": "fixture"}, headers=headers
            )
            turn = service.get_turn(posted.json()["turn_id"])
            await turn.runner
            for delta in ["A", "B", "C"]:
                await notify(service, session, "item/agentMessage/delta", delta=delta)
            snap = (await client.get(url, headers=headers)).json()
            assert snap["messages"][-1]["content"] == "ABC"
            assert snap["sequence"] == 4 and snap["turn"]["status"] == "running"
            assert snap["accepted_turn_id"] == turn.id
            events_url = posted.json()["events_url"]
            for cursor in [0, 99]:
                reset = await client.get(events_url, params={"after": cursor})
                assert "cursor_out_of_range" in reset.text and "id:" not in reset.text
            invalid = await client.get(
                events_url, params={"after": "-1"}, headers={"Last-Event-ID": "4"}
            )
            assert invalid.status_code == 422
            assert (
                await client.get(events_url, params={"after": 4}, headers={"Last-Event-ID": "99"})
            ).text.count("stream.reset") == 1
            assert turn.status == "running"
            headers["X-Trace-ID"] = "chat-replay-403"
            replay = await client.post(
                f"{url}/messages", json={"content": "fixture"}, headers=headers
            )
            assert replay.json()["turn_id"] == turn.id and codex.calls == 1
            conflict = await client.post(
                f"{url}/messages", json={"content": "different"}, headers=headers
            )
            assert conflict.status_code == 409
            await notify(
                service, session, "turn/completed", turn={"id": "model-turn", "status": "completed"}
            )
            completed = (await client.get(url)).json()
            assert completed["turn"]["status"] == "completed"
            assert completed["messages"][-1]["status"] == "completed"
            assert len(completed["messages"]) == 2
            assert "terminal" in (await client.get(events_url, params={"after": 4})).text
            captured = capsys.readouterr()
            assert "P403_KEY_FIXTURE" not in captured.out + captured.err
            assert "fixture" not in captured.out + captured.err
            assert "model-turn" not in captured.out + captured.err
            rows = [json.loads(line) for line in captured.out.splitlines()]
            assert any(
                row["event"] == "stream.reset"
                and row["classification"] == "cursor_out_of_range"
                and row["operation_id"] == turn.id
                for row in rows
            )
            lifecycle = [row for row in rows if row["event"] == "chat.turn"]
            assert [row["outcome"] for row in lifecycle] == ["accepted", "completed"]
            assert {row["trace_id"] for row in lifecycle} == {"chat-create-403"}
            assert {row["turn_id"] for row in lifecycle} == {turn.id}
            assert any(
                row["event"] == "chat.replay" and row["trace_id"] == "chat-replay-403"
                for row in rows
            )
            # A new service instance represents a Backend restart, not a browser reload.
            app.state.chat_service = ChatService(codex, config)
            assert (await client.get(url)).status_code == 404
    finally:
        await service.shutdown()


async def test_chat_limits_keep_active_until_terminal_and_prune_expired_sessions():
    config = make_settings().model_copy(
        update={
            "chat_max_sessions": 1,
            "chat_max_messages": 2,
            "chat_max_bytes": 6,
            "chat_session_ttl_seconds": 1,
        }
    )
    codex = ControlledCodex()
    service = ChatService(codex, config)
    try:
        session = await service.create_session()
        turn = await service.send_message(session.id, "abc", "one")
        await turn.runner
        await notify(service, session, "item/agentMessage/delta", delta="123")
        await notify(service, session, "item/agentMessage/delta", delta="4")
        await asyncio.wait_for(codex.interrupted.wait(), 1)
        assert turn.status == "running" and session.messages[-1].content == "123"
        session.last_access -= 2
        service.prune()
        assert service.get_session(session.id) is session
        with pytest.raises(ChatLimitError):
            await service.create_session()
        with pytest.raises(ChatConflictError):
            await service.send_message(session.id, "new")
        await notify(
            service, session, "turn/completed", turn={"id": "model-turn", "status": "interrupted"}
        )
        assert turn.status == "failed" and session.messages[-1].status == "failed"
        with pytest.raises(ChatLimitError):
            await service.send_message(session.id, "new")
        session.last_access -= 2
        service.prune()
        with pytest.raises(ChatNotFoundError):
            service.get_session(session.id)
        assert (await service.create_session()).id != session.id
        assert not service._turns
    finally:
        await service.shutdown()
