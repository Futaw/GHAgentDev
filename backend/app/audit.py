"""Local, single-worker audit stream. Only fixed fields cross the output boundary."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

trace: ContextVar[str] = ContextVar("request_trace", default="startup")
_TRACE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ENDPOINTS = {
    "health": "http.health",
    "options": "viewer.options",
    "auth_login": "auth.login",
    "auth_login_cancel": "auth.cancel",
    "auth_logout": "auth.logout",
    "auth_status": "auth.status",
    "auth_events": "auth.events",
    "create_chat_session": "chat.session.create",
    "get_chat_session": "chat.session.read",
    "get_chat_messages": "chat.history",
    "send_chat_message": "chat.send",
    "cancel_turn": "chat.cancel",
    "turn_events": "chat.stream",
    "create_repository": "repository.register",
    "sync_repository": "repository.sync",
    "delete_repository": "repository.delete",
    "list_repositories": "repository.list",
    "get_repository": "repository.read",
    "list_viewers": "viewer.list",
    "create_viewer": "viewer.generate",
    "regenerate_viewer": "viewer.regenerate",
    "update_viewer_appearance": "viewer.appearance",
    "delete_viewer": "viewer.delete",
    "get_viewer": "viewer.read",
    "get_generation_job": "generation.read",
    "generation_job_events": "generation.stream",
    "retry_generation_job": "generation.retry",
    "cancel_generation_job": "generation.cancel",
    "send": "qa.send",
    "retry": "qa.retry",
    "cancel": "qa.cancel",
    "events": "qa.stream",
    "history": "qa.history",
    "conversations": "qa.conversations",
    "viewer_source": "source.viewer",
    "message_source": "source.message",
}
_EVENTS = frozenset(_ENDPOINTS.values()) | {
    "http.request",
    "stream.reset",
    "chat.replay",
    "generation.replay",
    "chat.read",
    "qa.read",
    "chat.turn",
    "repository.clone",
    "repository.sync_work",
    "generation.job",
    "qa.turn",
    "auth.state",
    "auth.result",
    "startup.recovery",
    "startup.interrupted_work",
    "generation.recovery",
    "qa.recovery",
    "repository.recovery",
    "safety.check",
    "repository.workspace_delete",
    "repository.record_delete",
    "repository.operation",
    "generation.cleanup",
    "qa.error",
    "qa.cleanup",
    "generation.validation",
    "generation.error",
    "codex.transport",
    "codex.connection",
    "codex.rpc",
    "codex.rejected",
    "codex.notification",
    "runtime.warning",
    "audit.write_failed",
}
_OUTCOMES = {
    "started",
    "accepted",
    "completed",
    "failed",
    "cancelled",
    "interrupted",
    "unconfirmed",
    "authenticated",
    "unauthenticated",
    "disconnected",
    "replayed",
    "blocked",
    "reset",
}
_CODES = frozenset(
    """
INTERNAL_ERROR HTTP_ERROR VALIDATION_ERROR DATABASE_UNAVAILABLE CODEX_UNAVAILABLE CODEX_TIMEOUT
CODEX_TURN_FAILED CODEX_OUTPUT_SCHEMA_INVALID CODEX_SANDBOX_UNSUPPORTED AUTH_REQUIRED AUTH_FAILED
NOT_FOUND CHAT_LIMIT TURN_CONFLICT RESOURCE_NOT_FOUND GENERATION_DISABLED GENERATION_ALREADY_RUNNING
GENERATION_JOB_NOT_FOUND VIEWER_NOT_FOUND VIEWER_BUSY VIEWER_CHANGED VIEWER_DELETE_FAILED
IDEMPOTENCY_KEY_REUSED INVALID_VIEWER_OPTION INVALID_GITHUB_URL REPOSITORY_ALREADY_REGISTERED
REPOSITORY_NOT_FOUND REPOSITORY_BUSY REPOSITORY_IN_USE DELETE_FAILED REPOSITORY_TOO_LARGE
CLONE_FAILED SYNC_FAILED OPERATION_INTERRUPTED QA_INTERRUPTED QA_FAILED QA_DISABLED
QA_ANSWER_INVALID
QA_SNAPSHOT_UNSUPPORTED QA_SNAPSHOT_TOO_LARGE QA_CONTEXT_TOO_LARGE QA_RETRY_NOT_ALLOWED
VIEWER_TURN_NOT_FOUND CONVERSATION_NOT_FOUND SOURCE_NOT_FOUND SOURCE_COMMIT_UNAVAILABLE
SOURCE_TOO_LARGE SOURCE_PATH_INVALID SOURCE_RANGE_INVALID SOURCE_UNSUPPORTED SOURCE_TIMEOUT
SOURCE_REFERENCE_INVALID DATABASE_ENCODING_UNSUPPORTED GENERATION_FAILED DOCUMENT_SCHEMA_INVALID
HTML_SANITIZE_FAILED CLEANUP_UNCONFIRMED CLEANUP_DEFERRED TASK_FAILED CANCEL_REQUESTED
""".split()
)
_CLASSES = frozenset(
    """
process_exited unavailable timeout invalid_output_schema turn_failed invalid_json invalid_document
document_limit unusable_output
frame_too_large incomplete_frame stdout_read_failed stderr_read_failed
stdout_eof invalid_utf8 ProcessCleanupError CodexTimeoutError CodexConnectionError CodexRpcError
inspection_expired permission_request_rejected shell_environment_merge baseline_failed
configuration_changed preflight_timeout thread_preflight_failed turn_preflight_failed
rpc_failure capacity terminal missing cursor_out_of_range transport_failed
""".split()
)
_STAGES = frozenset(
    """
preparing_repository generating_document validating_document rendering_html sanitizing_html
loading_job_for_save creating_viewer_ref saving_viewer cleaning_generation_ref initial repair
startup preparing_snapshot checking_safety answering validating_answer saving_answer
""".split()
)
_RPC_METHODS = frozenset(
    """
initialize account/read account/login/start account/login/cancel account/logout
thread/start thread/unsubscribe turn/start turn/interrupt config/read configRequirements/read
experimentalFeature/list mcpServerStatus/list
""".split()
)
_IDS = {"repository_id", "viewer_id", "conversation_id", "job_id", "turn_id", "operation_id"}
write_failures = 0


def valid_trace(value: object) -> str:
    if (
        type(value) is str
        and _TRACE.fullmatch(value)
        and not value.lower().startswith(
            ("sk-", "ghp_", "github_pat_", "gho_", "ghu_", "ghs_", "ghr_", "bearer_", "xoxb-")
        )
    ):
        return value
    return str(uuid4())


def _uuid(value: object) -> str | None:
    if isinstance(value, UUID):
        return str(value)
    if type(value) is str and len(value) == 36:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def safe_code(code: object) -> str:
    return code if type(code) is str and code in _CODES else "INTERNAL_ERROR"


def emit(event: str, outcome: str, *, trace_id: str | None = None, **fields: object) -> None:
    global write_failures
    if type(event) is not str or event not in _EVENTS:
        return
    if type(outcome) is not str or outcome not in _OUTCOMES:
        return
    record: dict[str, object] = {
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "event": event,
        "outcome": outcome,
        "trace_id": valid_trace(trace_id if trace_id is not None else trace.get()),
        "duration_ms": 0,
    }
    for name, value in fields.items():
        if type(name) is not str:
            continue
        if name in _IDS and (identity := _uuid(value)):
            record[name] = identity
        elif (
            name in {"duration_ms", "count", "http_status"}
            and type(value) is int
            and 0 <= value < 10**15
        ):
            record[name] = value
        elif type(value) is str:
            if name == "rpc_method" and value in _RPC_METHODS:
                record[name] = value
            elif name == "error_code":
                record[name] = safe_code(value)
            elif name == "classification":
                record[name] = value if value in _CLASSES else "other"
            elif name == "stage" and value in _STAGES:
                record[name] = value
            elif name == "sqlstate" and value in {"22P05", "23505", "23503", "40001", "40P01"}:
                record[name] = value
    try:
        line = json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n"
        if sys.stdout.write(line) != len(line):
            raise OSError
        sys.stdout.flush()
    except Exception:
        write_failures += 1
        try:
            sys.stderr.write('{"event":"audit.write_failed","outcome":"failed"}\n')
            sys.stderr.flush()
        except Exception:
            pass


def elapsed(start: float) -> int:
    return max(0, int((time.monotonic() - start) * 1000))


@dataclass
class Operation:
    event: str
    ids: dict[str, object]
    trace_id: str = field(default_factory=lambda: valid_trace(trace.get()))
    start: float = field(default_factory=time.monotonic)
    finished: bool = False

    def record(self, outcome: str, **fields: object) -> None:
        emit(
            self.event,
            outcome,
            trace_id=self.trace_id,
            duration_ms=elapsed(self.start),
            **(self.ids | fields),
        )

    def finish(self, outcome: str, **fields: object) -> None:
        if not self.finished:
            self.finished = True
            self.record(outcome, **fields)

    def watch(self, task: asyncio.Task) -> None:
        def done(completed: asyncio.Task) -> None:
            if not self.finished:
                self.finish(
                    "unconfirmed",
                    error_code="OPERATION_INTERRUPTED" if completed.cancelled() else "TASK_FAILED",
                )

        task.add_done_callback(done)


# Task callbacks keep the correlation alive until completion. Never retain bodies or models.
_inflight: WeakValueDictionary[UUID, Operation] = WeakValueDictionary()


def begin(event: str, identity: UUID, **ids: object) -> Operation:
    operation = Operation(event, {"operation_id": identity, **ids})
    _inflight[identity] = operation
    operation.record("accepted")
    return operation


def terminal(identity: UUID, outcome: str, **fields: object) -> None:
    operation = _inflight.pop(identity, None)
    if operation:
        operation.finish(outcome, **fields)


def endpoint_event(scope: Scope) -> str:
    endpoint = scope.get("endpoint")
    name = getattr(endpoint, "__name__", "")
    if name == "get_turn":
        return "qa.read" if endpoint.__module__.endswith(".conversation_routes") else "chat.read"
    return _ENDPOINTS.get(name, "http.request")


def diagnostic(event: str, identity: UUID | None, **fields: object) -> None:
    operation = _inflight.get(identity) if identity else None
    if operation:
        fields = operation.ids | fields
    emit(event, "failed", trace_id=operation.trace_id if operation else None, **fields)


class AuditMiddleware:
    """Record HTTP results without reading bodies, raw paths, queries or credentials."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        values = Headers(scope=scope).getlist("x-trace-id")
        identity = valid_trace(values[0] if len(values) == 1 else None)
        state = scope.setdefault("state", {})
        state["trace_id"] = identity
        token = trace.set(identity)
        started = time.monotonic()
        status = 0
        outcome = "failed"

        async def respond(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Trace-ID"] = identity
            await send(message)

        try:
            await self.app(scope, receive, respond)
            if status >= 400:
                outcome = "failed"
            elif state.get("audit_replay"):
                outcome = "replayed"
            elif status == 202 or endpoint_event(scope) == "auth.login":
                outcome = "accepted"
            else:
                outcome = "completed"
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        except Exception:
            state["audit_code"] = "INTERNAL_ERROR"
            if status:
                raise RuntimeError("response_stream_interrupted") from None
            await JSONResponse(
                {
                    "type": "https://repospec.local/problems/internal-error",
                    "title": "Request failed",
                    "detail": "処理に失敗しました。",
                    "status": 500,
                    "code": "INTERNAL_ERROR",
                    "trace_id": identity,
                    "retryable": False,
                },
                status_code=500,
                media_type="application/problem+json",
                headers={"Cache-Control": "no-store"},
            )(scope, receive, respond)
        finally:
            try:
                ids = {k: v for k, v in scope.get("path_params", {}).items() if k in _IDS}
                ids.update(state.get("audit_ids", {}))
                emit(
                    endpoint_event(scope),
                    outcome,
                    trace_id=identity,
                    duration_ms=elapsed(started),
                    http_status=status,
                    error_code=state.get("audit_code", "HTTP_ERROR" if status >= 400 else None),
                    **ids,
                )
            finally:
                trace.reset(token)


def protect_server_logs() -> None:
    # Uvicorn may log URLs and lifespan tracebacks outside the ASGI lifespan.
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error", "uvicorn.asgi"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, SuppressRaw) for item in logger.filters):
            logger.addFilter(SuppressRaw())


class SuppressRaw(logging.Filter):
    """Drop third-party messages, request URLs, SQL parameters and tracebacks before formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            emit("runtime.warning", "failed", error_code="INTERNAL_ERROR")
        return False


@contextmanager
def protected_logging() -> Iterator[None]:
    # This Backend is the sole worker. Block even handlers created lazily by drivers.
    # Application audit records go straight to the JSON sink, independent of LOG_LEVEL.
    def fixed_warning(*args: object, **kwargs: object) -> None:
        emit("runtime.warning", "failed", error_code="INTERNAL_ERROR")

    previous = logging.root.manager.disable
    logging.disable(sys.maxsize)
    try:
        with warnings.catch_warnings():
            warnings.showwarning = fixed_warning
            yield
    finally:
        logging.disable(previous)
