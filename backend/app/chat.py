from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from backend.app import audit
from backend.app.codex import CodexAppServer
from backend.app.events import EventBuffer
from backend.app.settings import Settings


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(slots=True)
class Message:
    id: str
    role: Literal["user", "assistant"]
    content: str
    status: str
    created_at: str = field(default_factory=_now)


@dataclass(slots=True)
class ChatSession:
    id: str
    codex_thread_id: str | None
    messages: list[Message] = field(default_factory=list)
    message_bytes: int = 0
    active_turn_id: str | None = None
    latest_turn_id: str | None = None
    last_access: float = field(default_factory=time.monotonic)
    idempotency: dict[str, tuple[str, str]] = field(default_factory=dict)
    created_at: str = field(default_factory=_now)


@dataclass(slots=True)
class ChatTurn:
    id: str
    session_id: str
    status: str
    events: EventBuffer
    codex_turn_id: str | None = None
    started_at: str = field(default_factory=_now)
    cancel_requested: bool = False
    limit_exceeded: bool = False
    error_message: str | None = None
    runner: asyncio.Task[None] | None = None
    operation: audit.Operation | None = None


class ChatConflictError(RuntimeError):
    pass


class ChatLimitError(RuntimeError):
    pass


class ChatNotFoundError(RuntimeError):
    pass


class ChatService:
    def __init__(self, codex: CodexAppServer, config: Settings) -> None:
        self._codex = codex
        self._config = config
        self._sessions: dict[str, ChatSession] = {}
        self._turns: dict[str, ChatTurn] = {}
        self._thread_to_session: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._creating = 0
        self._interrupt_tasks: set[asyncio.Task[None]] = set()
        codex.add_notification_handler(self._handle_notification)

    def prune(self) -> None:
        now = time.monotonic()
        for session in list(self._sessions.values()):
            if (
                session.active_turn_id is None
                and now - session.last_access >= self._config.chat_session_ttl_seconds
            ):
                self._sessions.pop(session.id)
                if session.codex_thread_id:
                    self._thread_to_session.pop(session.codex_thread_id, None)
                for turn_id, turn in list(self._turns.items()):
                    if turn.session_id == session.id:
                        self._turns.pop(turn_id)

    async def create_session(self) -> ChatSession:
        async with self._lock:
            self.prune()
            if len(self._sessions) + self._creating >= self._config.chat_max_sessions:
                raise ChatLimitError(
                    "Chatセッション数の上限です。既存のセッションが期限切れになるまでお待ちください。"
                )
            self._creating += 1
        try:
            thread_id = await self._request_session_thread()
            async with self._lock:
                session = ChatSession(id=str(uuid4()), codex_thread_id=thread_id)
                self._sessions[session.id] = session
                self._thread_to_session[thread_id] = session.id
                return session
        finally:
            async with self._lock:
                self._creating -= 1

    def get_session(self, session_id: str) -> ChatSession:
        self.prune()
        try:
            session = self._sessions[session_id]
        except KeyError as exc:
            raise ChatNotFoundError("Chat session was not found") from exc
        session.last_access = time.monotonic()
        return session

    def get_turn(self, turn_id: str) -> ChatTurn:
        self.prune()
        try:
            return self._turns[turn_id]
        except KeyError as exc:
            raise ChatNotFoundError("Chat turn was not found") from exc

    async def snapshot(self, session_id: str, key: str | None = None) -> dict[str, Any]:
        async with self._lock:
            session = self.get_session(session_id)
            turn = self._turns.get(session.latest_turn_id or "")
            return {
                **self.serialize_session(session),
                "messages": [self.serialize_message(item) for item in session.messages],
                "turn": self.serialize_turn(turn) if turn else None,
                "sequence": turn.events.sequence if turn else 0,
                "accepted_turn_id": session.idempotency[key][1]
                if key in session.idempotency
                else None,
            }

    async def send_message(self, session_id: str, content: str, key: str | None = None) -> ChatTurn:
        async with self._lock:
            session = self.get_session(session_id)
            encoded = content.encode()
            digest = hashlib.sha256(encoded).hexdigest()
            if key is not None and key in session.idempotency:
                previous, turn_id = session.idempotency[key]
                if previous != digest:
                    raise ChatConflictError("同じ送信識別子で異なる質問は送信できません。")
                audit.emit("chat.replay", "replayed", turn_id=turn_id, operation_id=turn_id)
                return self._turns[turn_id]
            if session.active_turn_id:
                raise ChatConflictError("A turn is already running for this session")
            if len(session.messages) + 2 > self._config.chat_max_messages or (
                session.message_bytes + len(encoded) >= self._config.chat_max_bytes
            ):
                raise ChatLimitError(
                    "Chatの保存上限に達しました。新しいセッションを開始してください。"
                )
            if session.latest_turn_id:
                # Keep metadata for idempotency; discard replay data for older turns.
                self._turns[session.latest_turn_id].events.discard_replay()
            user_message = Message(
                id=str(uuid4()), role="user", content=content, status="completed"
            )
            assistant_message = Message(
                id=str(uuid4()), role="assistant", content="", status="streaming"
            )
            session.messages.extend((user_message, assistant_message))
            session.message_bytes += len(encoded)
            turn = ChatTurn(
                id=str(uuid4()),
                session_id=session_id,
                status="queued",
                events=EventBuffer(self._config.sse_event_buffer_size),
            )
            turn.operation = audit.Operation(
                "chat.turn", {"turn_id": turn.id, "operation_id": turn.id}
            )
            turn.operation.record("accepted")
            self._turns[turn.id] = turn
            session.active_turn_id = session.latest_turn_id = turn.id
            if key is not None:
                session.idempotency[key] = (digest, turn.id)
            turn.runner = asyncio.create_task(
                self._start_turn(turn, user_message.content), name=f"chat-turn-{turn.id}"
            )
            return turn

    async def cancel_turn(self, turn_id: str) -> None:
        async with self._lock:
            turn = self.get_turn(turn_id)
            if turn.status not in {"queued", "running"}:
                return
            turn.cancel_requested = True
        await self._interrupt(turn)

    async def _interrupt(self, turn: ChatTurn) -> None:
        async with self._lock:
            if turn.status not in {"queued", "running"} or not turn.codex_turn_id:
                return
            session = self.get_session(turn.session_id)
            thread_id, turn_id = session.codex_thread_id, turn.codex_turn_id
        if thread_id:
            await self._codex.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    def _schedule_interrupt(self, turn: ChatTurn) -> None:
        async def interrupt():
            try:
                await self._interrupt(turn)
            except Exception:
                # Keep waiting for a terminal notification after an interrupt failure.
                pass

        task = asyncio.create_task(interrupt())
        self._interrupt_tasks.add(task)
        task.add_done_callback(self._interrupt_tasks.discard)

    async def _start_turn(self, turn: ChatTurn, content: str) -> None:
        workspace = str(self._config.test_chat_workspace)
        try:
            async with self._lock:
                session = self.get_session(turn.session_id)
                thread_id = session.codex_thread_id
                if turn.cancel_requested:
                    await self._finish_turn(turn, "cancelled")
                    return
            if not thread_id:
                thread_id = await self._request_session_thread()
                async with self._lock:
                    if turn.status not in {"queued", "running"}:
                        return
                    session.codex_thread_id = thread_id
                    self._thread_to_session[thread_id] = session.id
                    if turn.cancel_requested:
                        await self._finish_turn(turn, "cancelled")
                        return
            result = await self._codex.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": content}],
                    "cwd": workspace,
                    "approvalPolicy": "never",
                    "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                },
            )
            async with self._lock:
                if turn.status not in {"queued", "running"}:
                    return
                turn.codex_turn_id = result["turn"]["id"]
                if turn.status == "queued":
                    turn.status = "running"
                    await turn.events.publish("turn.started", {"turn_id": turn.id})
                if turn.cancel_requested:
                    self._schedule_interrupt(turn)
        except asyncio.CancelledError:
            raise
        except Exception:
            async with self._lock:
                await self._fail_turn(turn, "Codexで回答を開始できませんでした。")

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        async with self._lock:
            if method == "app_server/disconnected":
                for turn in tuple(self._turns.values()):
                    if turn.status in {"queued", "running"}:
                        await self._fail_turn(turn, "Codex App Serverとの接続が切断されました。")
                self._thread_to_session.clear()
                for session in self._sessions.values():
                    session.codex_thread_id = None
                return
            session = self._sessions.get(self._thread_to_session.get(params.get("threadId"), ""))
            if not session or not session.active_turn_id:
                return
            turn = self._turns[session.active_turn_id]
            codex_turn_id = params.get("turnId") or params.get("turn", {}).get("id")
            if turn.codex_turn_id and codex_turn_id and turn.codex_turn_id != codex_turn_id:
                return
            if method == "turn/started":
                turn.codex_turn_id = codex_turn_id
                if turn.status == "queued":
                    turn.status = "running"
                    await turn.events.publish("turn.started", {"turn_id": turn.id})
            elif method == "item/agentMessage/delta":
                delta = params.get("delta", "")
                if isinstance(delta, str) and delta and not turn.limit_exceeded:
                    delta_bytes = len(delta.encode())
                    if session.message_bytes + delta_bytes > self._config.chat_max_bytes:
                        turn.limit_exceeded = True
                        turn.cancel_requested = True
                        self._schedule_interrupt(turn)
                    else:
                        session.messages[-1].content += delta
                        session.message_bytes += delta_bytes
                        await turn.events.publish(
                            "message.delta", {"turn_id": turn.id, "delta": delta}
                        )
            elif method in {"item/started", "item/completed"}:
                item_type = params.get("item", {}).get("type")
                if item_type and item_type not in {"reasoning", "agentMessage", "userMessage"}:
                    event_type = (
                        "activity.started" if method.endswith("started") else "activity.completed"
                    )
                    await turn.events.publish(
                        event_type, {"turn_id": turn.id, "activity": item_type}
                    )
            elif method == "turn/completed":
                status = params.get("turn", {}).get("status")
                if turn.limit_exceeded:
                    await self._fail_turn(
                        turn, "Chatの保存上限に達しました。新しいセッションを開始してください。"
                    )
                elif status == "completed":
                    await self._finish_turn(turn, "completed")
                elif status == "interrupted":
                    await self._finish_turn(turn, "cancelled")
                else:
                    await self._fail_turn(turn, "Codexの回答生成に失敗しました。")
            elif method == "error" and not params.get("willRetry", False):
                await self._fail_turn(turn, "Codexの回答生成中にエラーが発生しました。")

    async def _finish_turn(self, turn: ChatTurn, status: str) -> None:
        if turn.status in {"completed", "failed", "cancelled"}:
            return
        turn.status = status
        session = self.get_session(turn.session_id)
        session.active_turn_id = None
        session.messages[-1].status = status
        if turn.operation:
            turn.operation.finish(
                status,
                error_code=("CHAT_LIMIT" if turn.limit_exceeded else "CODEX_TURN_FAILED")
                if status == "failed"
                else None,
            )
        event_type = f"turn.{status}"
        payload = {"turn_id": turn.id, "status": status}
        if turn.error_message:
            payload["message"] = turn.error_message
        await turn.events.publish(event_type, payload)

    async def _fail_turn(self, turn: ChatTurn, message: str) -> None:
        if turn.status in {"completed", "failed", "cancelled"}:
            return
        turn.error_message = message
        await self._finish_turn(turn, "failed")

    async def shutdown(self) -> None:
        tasks = [
            turn.runner for turn in self._turns.values() if turn.runner and not turn.runner.done()
        ]
        tasks.extend(self._interrupt_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for turn in self._turns.values():
            if turn.operation and not turn.operation.finished:
                turn.operation.finish("interrupted", error_code="OPERATION_INTERRUPTED")

    async def _request_session_thread(self) -> str:
        await self._codex.ensure_connected()
        workspace = str(self._config.test_chat_workspace)
        result = await self._codex.request(
            "thread/start",
            {
                "cwd": workspace,
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "ephemeral": True,
                "serviceName": self._config.codex_client_name,
                "developerInstructions": (
                    "This smoke-test thread is strictly read-only. Do not modify files, "
                    "run commands requiring additional permissions, or use network access."
                ),
            },
        )
        return result["thread"]["id"]

    @staticmethod
    def serialize_session(session: ChatSession) -> dict[str, Any]:
        return {
            "id": session.id,
            "status": "running" if session.active_turn_id else "idle",
            "created_at": session.created_at,
        }

    @staticmethod
    def serialize_message(message: Message) -> dict[str, Any]:
        return {
            "id": message.id,
            "role": message.role,
            "content": message.content,
            "status": message.status,
            "created_at": message.created_at,
        }

    @staticmethod
    def serialize_turn(turn: ChatTurn) -> dict[str, Any]:
        return {
            "id": turn.id,
            "session_id": turn.session_id,
            "status": turn.status,
            "error_message": turn.error_message,
            "turn_id": turn.id,
            "events_url": f"/api/turns/{turn.id}/events",
            "started_at": turn.started_at,
        }
