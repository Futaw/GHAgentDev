"""Q&A execution on the shared, pinned read-only Codex transport."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from backend.app import audit
from backend.app.audit import safe_code
from backend.app.codex import CodexConnectionError, CodexRpcError, CodexTimeoutError
from backend.app.codex.errors import classify_turn_error
from backend.app.codex.process import ProcessCleanupError
from backend.app.conversations.answer import MAX_RAW, AnswerItems, output_schema
from backend.app.conversations.errors import QaError
from backend.app.conversations.failures import QaRunError
from backend.app.conversations.prompt import (
    QA_DEVELOPER_INSTRUCTIONS,
    ContextTooLarge,
    build_prompt,
)
from backend.app.conversations.snapshot_ownership import SnapshotOwnership
from backend.app.events import EventBuffer
from backend.app.generation.security import GenerationSecurityError, ReadOnlyPreflight
from backend.app.public_errors import stored_detail
from backend.app.sources.errors import SourceError
from backend.app.viewers.source_validation import SourceReferenceError, SourceReferenceValidator

ALLOWED_ITEMS = {"userMessage", "agentMessage", "reasoning", "plan", "commandExecution"}
TERMINAL = {"completed", "failed", "interrupted"}


@dataclass
class Capture:
    identity: UUID
    thread: str
    inspection: ReadOnlyPreflight
    turn: str | None = None
    terminal: str | None = None
    failure: str | None = None
    pending: list[tuple[str, dict]] = field(default_factory=list)
    pending_bytes: int = 0
    items: AnswerItems = field(default_factory=AnswerItems)
    item_types: dict[str, str] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sealed: bool = False


class QaRunner:
    def __init__(self, codex, store, settings, snapshots, sources, operations, semaphore):
        self.codex, self.store, self.settings = codex, store, settings
        self.snapshots, self.sources, self.operations = snapshots, sources, operations
        self.semaphore = semaphore  # Exactly the Generation concurrency budget.
        self.ownership = SnapshotOwnership(snapshots.workspace)
        self.captures: dict[str, Capture] = {}
        self.tasks: dict[UUID, asyncio.Task] = {}
        self.events: dict[UUID, EventBuffer] = {}
        self.expires: dict[UUID, float] = {}
        self.blocked = False
        self.recovery = None
        codex.add_notification_handler(self._notification)

    async def recover(self):
        self.recovery = await self.ownership.recover()
        self.blocked = bool(self.recovery["blocked"])
        if self.blocked:
            self.codex.block_unconfirmed_snapshot_owner()
            for identity in self.recovery["blocked"]:
                try:
                    turn = await self.store.turn(UUID(identity))
                except QaError:
                    continue  # No surviving DB owner; still block all new model work.
                self.operations.quarantine(turn.repository_id)
        return self.recovery

    async def prepare(self, viewer):
        if self.blocked or not self.codex.connected:
            raise CodexConnectionError("Q&A transport unavailable")
        await self.codex.ensure_generation_contract()
        account = await self.codex.request("account/read", {"refreshToken": False})
        if not account.get("account") and account.get("requiresOpenaiAuth", True):
            raise CodexRpcError(-32000, "Authentication required")
        inspection = ReadOnlyPreflight(self.codex, uuid4())
        await inspection.inspect()
        inspection.assert_current()

    def register(self, identity, task):
        self.tasks[identity] = task
        self.event_buffer(identity)
        task.add_done_callback(lambda _: self.tasks.pop(identity, None))

    def prune(self):
        now = time.monotonic()
        for identity, expires in list(self.expires.items()):
            if now >= expires:
                self.events.pop(identity, None)
                self.expires.pop(identity, None)
        while len(self.expires) > 128:
            identity = next(iter(self.expires))
            self.events.pop(identity, None)
            self.expires.pop(identity, None)

    def event_buffer(self, identity):
        self.prune()
        return self.events.setdefault(identity, EventBuffer(self.settings.qa_event_buffer_size))

    def existing_buffer(self, identity):
        self.prune()
        return self.events.get(identity)

    async def publish(self, identity, kind, **values):
        await self.event_buffer(identity).publish(kind, {"turn_id": str(identity), **values})
        if kind in {"turn.completed", "turn.failed", "turn.cancelled"}:
            self.expires[identity] = time.monotonic() + 600
            self.prune()

    async def phase(self, identity, phase, **values):
        if not await self.store.set_phase(identity, phase, **values):
            raise QaRunError("QA_INTERRUPTED")
        await self.publish(identity, "turn.phase.changed", phase=phase)

    async def cancel_point(self, identity):
        if await self.store.is_cancel_requested(identity):
            raise QaRunError("QA_INTERRUPTED")

    async def cancel_queued(self, turn):
        await self.cancel(turn)

    @staticmethod
    def _assert_save(capture):
        capture.inspection.assert_current()
        if capture.failure:
            raise QaRunError(capture.failure)

    async def cancel(self, turn):
        if turn.status == "cancelled":
            task = self.tasks.get(turn.id)
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if turn.id not in self.expires:
                await self.publish(turn.id, "turn.cancelled")
            return
        capture = next((c for c in self.captures.values() if c.identity == turn.id), None)
        if capture:
            if capture.turn:
                try:
                    await asyncio.wait_for(
                        self.codex.request(
                            "turn/interrupt", {"threadId": capture.thread, "turnId": capture.turn}
                        ),
                        5,
                    )
                    await asyncio.wait_for(capture.ready.wait(), 5)
                except Exception:
                    capture.failure = capture.failure or "QA_INTERRUPTED"
                    capture.ready.set()
            else:
                capture.failure = capture.failure or "QA_INTERRUPTED"
                capture.ready.set()
                # RPC response not yet bound: an interrupt ACK cannot identify this Turn.
                try:
                    await self.codex.discard_connection()
                    await self.codex.wait_transport_cleanup()
                except Exception:
                    pass  # execute/finally retains ownership if cleanup remains unconfirmed.

    async def execute(self, identity: UUID):
        lease = None
        inspection = None
        capture = None
        model_possible = False
        completed = False
        code = "QA_FAILED"
        repository_id = None
        try:
            if not await self.store.set_running(identity):
                return
            await self.publish(identity, "turn.started", status="running")
            await self.phase(identity, "preparing_snapshot")
            turn, conversation, viewer, repository, question = await self.store.execution_context(
                identity
            )
            repository_id = repository.id
            await self.cancel_point(identity)
            self.ownership.record(identity, "preparing")
            lease = await self.snapshots.create(
                identity,
                repository,
                viewer.id,
                conversation.viewer_revision,
                conversation.commit_sha,
            )
            self.ownership.record(identity, "not_started")
            pairs, omitted = await self.store.completed_pairs(conversation.id, turn.turn_number)
            prompt, truncated = build_prompt(conversation, question, pairs, lease.manifest)
            await self.phase(
                identity, "checking_safety", history_truncated_pairs=truncated + omitted
            )
            await self.cancel_point(identity)
            inspection = ReadOnlyPreflight(self.codex, identity, lease.path)
            # Write before thread/start, whose response may be lost while model work continues.
            self.ownership.record(
                identity, "running", getattr(self.codex, "owned_process_pid", None)
            )
            model_possible = True
            async with asyncio.timeout(self.settings.qa_timeout_seconds):
                thread = await inspection.start_thread(
                    developer_instructions=QA_DEVELOPER_INSTRUCTIONS
                )
                capture = Capture(identity, thread, inspection)
                self.captures[thread] = capture
                await self.phase(identity, "answering", codex_thread_id=thread)
                await self.cancel_point(identity)
                await inspection.recheck()
                result = await self.codex.request(
                    "turn/start",
                    {
                        "threadId": thread,
                        "input": [{"type": "text", "text": prompt}],
                        "approvalPolicy": "never",
                        "outputSchema": output_schema(),
                    },
                )
                remote_turn = result.get("turn", {}).get("id")
                if not isinstance(remote_turn, str) or not remote_turn:
                    raise QaRunError("CODEX_TURN_FAILED")
                async with capture.lock:
                    capture.turn = remote_turn
                    pending, capture.pending = capture.pending, []
                    for method, params in pending:
                        if self._turn_id(params) == remote_turn:
                            await self._consume(capture, method, params)
                await self.phase(identity, "answering", codex_turn_id=remote_turn)
                if await self.store.is_cancel_requested(identity):
                    await self.cancel(await self.store.turn(identity))
                await capture.ready.wait()
                async with capture.lock:
                    if capture.failure:
                        raise QaRunError(capture.failure)
                    inspection.assert_current()
                    if capture.terminal != "completed":
                        raise QaRunError("CODEX_TURN_FAILED")
                    await self.phase(identity, "validating_answer")
                    try:
                        answer = capture.items.finish()
                    except (ValueError, TypeError, KeyError) as exc:
                        raise QaRunError("QA_ANSWER_INVALID") from exc
                # Null-phase fallback waits until full validation, not just JSON completion.
                if any(ref.path not in lease.manifest["files"] for ref in answer.source_references):
                    raise QaRunError("SOURCE_REFERENCE_INVALID")
                validator = SourceReferenceValidator(self.settings.git_executable)
                await validator.validate(
                    str(self.snapshots.workspace.repository_path(repository.workspace_key)),
                    conversation.commit_sha,
                    answer.source_references,
                )
                lease.verify()
                await self.sources.verify_revision(viewer)
                await inspection.recheck()
                await self.codex.request("thread/unsubscribe", {"threadId": thread})
                inspection.assert_current()
                await self.phase(identity, "saving_answer")
                if not await self.store.save_answer(
                    identity, answer, lambda: self._assert_save(capture)
                ):
                    raise QaRunError("QA_INTERRUPTED")
                completed = True
                capture.sealed = True
                if not capture.items.emitted:
                    await self.publish(
                        identity,
                        "message.delta",
                        assistant_message_id=str(turn.assistant_message_id),
                        delta=answer.body,
                    )
                await self.publish(
                    identity,
                    "turn.completed",
                    assistant_message_id=str(turn.assistant_message_id),
                )
        except asyncio.CancelledError:
            code = "QA_INTERRUPTED"
        except (TimeoutError, CodexTimeoutError):
            code = "CODEX_TIMEOUT"
        except GenerationSecurityError:
            code = "CODEX_SANDBOX_UNSUPPORTED"
        except ContextTooLarge:
            code = "QA_CONTEXT_TOO_LARGE"
        except QaRunError as exc:
            code = exc.code
        except SourceReferenceError:
            code = "SOURCE_REFERENCE_INVALID"
        except (ValueError, TypeError, KeyError):
            code = "QA_ANSWER_INVALID"
        except SourceError as exc:
            code = exc.code if exc.code.startswith("QA_SNAPSHOT_") else "SOURCE_REFERENCE_INVALID"
        except ProcessCleanupError:
            code = "CODEX_UNAVAILABLE" if model_possible else "QA_SNAPSHOT_UNSUPPORTED"
        except CodexConnectionError:
            code = "CODEX_UNAVAILABLE"
        except CodexRpcError as exc:
            code = (
                "CODEX_OUTPUT_SCHEMA_INVALID"
                if classify_turn_error({"message": str(exc)}) == "invalid_output_schema"
                else "CODEX_TURN_FAILED"
            )
        except Exception:
            # Do not record provider output, prompts, paths, questions or source text.
            audit.emit("qa.error", "failed", turn_id=identity, error_code="QA_FAILED")
        finally:
            # Shielded cleanup also runs during service shutdown while DB/client are alive.
            await asyncio.shield(
                self._finish(
                    identity,
                    repository_id,
                    lease,
                    inspection,
                    capture,
                    model_possible,
                    completed,
                    code,
                )
            )

    async def _finish(
        self, identity, repository_id, lease, inspection, capture, model_possible, completed, code
    ):
        stopped = not model_possible
        try:
            if model_possible:
                safe_terminal = (
                    capture
                    and capture.terminal in TERMINAL
                    and not capture.failure
                    and code != "CODEX_SANDBOX_UNSUPPORTED"
                )
                if completed or safe_terminal:
                    if not completed:
                        try:
                            await self.codex.request(
                                "thread/unsubscribe", {"threadId": capture.thread}
                            )
                        except Exception:
                            await self.codex.discard_connection()
                            await self.codex.wait_transport_cleanup()
                    stopped = True
                else:
                    if capture and capture.turn and self.codex.connected:
                        try:
                            await asyncio.wait_for(
                                self.codex.request(
                                    "turn/interrupt",
                                    {"threadId": capture.thread, "turnId": capture.turn},
                                ),
                                5,
                            )
                        except Exception:
                            pass
                    await self.codex.discard_connection()
                    await self.codex.wait_transport_cleanup()
                    stopped = True
        except Exception:
            audit.emit(
                "qa.cleanup", "unconfirmed", turn_id=identity, error_code="CLEANUP_UNCONFIRMED"
            )
            stopped = False
        if not lease and self.snapshots.workspace.snapshot_path(identity).exists():
            stopped = False  # Interrupted extraction with an unconfirmed Git child.
        if not stopped:
            if model_possible:
                self.ownership.record(
                    identity, "running", getattr(self.codex, "owned_process_pid", None)
                )
            self.blocked = True
            self.codex.block_unconfirmed_snapshot_owner()
            if repository_id:
                self.operations.quarantine(repository_id)
        if not completed:
            # Safety violations beat cancellation. An ACK never proves interrupted completion.
            if capture and capture.failure == "CODEX_SANDBOX_UNSUPPORTED":
                code = capture.failure
            if code == "CODEX_SANDBOX_UNSUPPORTED":
                audit.emit("safety.check", "failed", turn_id=identity, error_code=code)
            requested = await self.store.is_cancel_requested(identity)
            cancelled = bool(
                stopped
                and requested
                and capture
                and capture.terminal == "interrupted"
                and not capture.failure
                and code != "CODEX_SANDBOX_UNSUPPORTED"
            )
            if await self.store.finish(
                identity,
                "cancelled" if cancelled else "failed",
                code=None if cancelled else code,
                stopped=stopped,
            ):
                if cancelled:
                    await self.publish(identity, "turn.cancelled")
                else:
                    saved = await self.store.turn(identity)
                    await self.publish(
                        identity,
                        "turn.failed",
                        error={
                            "code": safe_code(saved.error_code),
                            "detail": stored_detail(saved.error_message, "qa"),
                            "retryable": saved.error_retryable,
                            "trace_id": str(identity),
                        },
                    )
        if inspection and inspection.thread_id:
            self.captures.pop(inspection.thread_id, None)
        if lease and stopped:
            try:
                await self.ownership.release(identity, lease)
            except Exception:
                audit.emit("qa.cleanup", "failed", turn_id=identity, error_code="CLEANUP_DEFERRED")
        elif not lease:
            # Successful extraction cleanup leaves no root; preparing evidence can be removed.
            path = self.snapshots.workspace.snapshot_path(identity)
            if not path.exists():
                self.ownership._path(identity).unlink(missing_ok=True)

    @staticmethod
    def _turn_id(params):
        return params.get("turnId") or params.get("turn", {}).get("id")

    async def _notification(self, method, params):
        if method in {"app_server/disconnected", "app_server/server_request_rejected"}:
            for capture in list(self.captures.values()):
                capture.failure = (
                    "CODEX_SANDBOX_UNSUPPORTED"
                    if method.endswith("server_request_rejected")
                    else (capture.failure or "CODEX_UNAVAILABLE")
                )
                capture.ready.set()
            return
        capture = self.captures.get(params.get("threadId"))
        if not capture or capture.sealed:
            return
        async with capture.lock:
            try:
                capture.inspection.assert_current()
                if not self._turn_id(params):
                    return
                # Hold only needed agent text and fixed metadata, never command/reasoning output.
                clean = {"turnId": self._turn_id(params)}
                if method in {"item/started", "item/completed"}:
                    item = params.get("item", {})
                    clean["item"] = {
                        k: item[k]
                        for k in ("id", "type", "phase", "text")
                        if k in item and (k != "text" or item.get("type") == "agentMessage")
                    }
                elif method == "item/agentMessage/delta":
                    clean.update(itemId=params.get("itemId"), delta=params.get("delta"))
                elif method == "turn/completed":
                    turn = params.get("turn", {})
                    clean["turn"] = {
                        "id": self._turn_id(params),
                        "status": turn.get("status"),
                        "classification": classify_turn_error(turn.get("error")),
                        "items": [{"type": item.get("type")} for item in turn.get("items", [])],
                    }
                else:
                    return
                if capture.turn is None:
                    import json

                    capture.pending_bytes += len(json.dumps(clean, ensure_ascii=False).encode())
                    if len(capture.pending) >= 1024 or capture.pending_bytes > MAX_RAW * 4:
                        raise ValueError("early_notification_limit")
                    capture.pending.append((method, clean))
                elif self._turn_id(clean) == capture.turn:
                    await self._consume(capture, method, clean)
            except GenerationSecurityError:
                capture.failure = "CODEX_SANDBOX_UNSUPPORTED"
                capture.ready.set()
            except (ValueError, TypeError, KeyError, AttributeError):
                capture.failure = capture.failure or "QA_ANSWER_INVALID"
                capture.ready.set()

    async def _consume(self, capture, method, params):
        if capture.sealed:
            return
        item_type = params.get("item", {}).get("type")
        if method in {"item/started", "item/completed"}:
            item_id = params["item"].get("id")
            if not isinstance(item_id, str) or not item_id or len(item_id) > 255:
                raise ValueError("invalid_item_id")
            if item_id in capture.item_types and capture.item_types[item_id] != item_type:
                raise ValueError("item_type_changed")
            if item_id not in capture.item_types and len(capture.item_types) >= 256:
                raise ValueError("item_limit")
            capture.item_types[item_id] = item_type
        invalid = method in {"item/started", "item/completed"} and item_type not in ALLOWED_ITEMS
        if method == "turn/completed":
            if len(params["turn"]["items"]) > 256:
                raise ValueError("item_limit")
            invalid |= any(
                item.get("type") not in ALLOWED_ITEMS for item in params["turn"]["items"]
            )
        if invalid:
            self.codex.security_epoch += 1
            capture.failure = "CODEX_SANDBOX_UNSUPPORTED"
            capture.ready.set()
            return
        if capture.terminal:
            if method != "turn/completed":
                capture.failure = capture.failure or "QA_ANSWER_INVALID"
            return
        delta = capture.items.event(method, params)
        if delta and not capture.failure:
            turn = await self.store.turn(capture.identity)
            if not turn.cancel_requested_at:
                await self.publish(
                    capture.identity,
                    "message.delta",
                    assistant_message_id=str(turn.assistant_message_id),
                    delta=delta,
                )
        if method == "turn/completed":
            capture.terminal = params["turn"]["status"]
            if capture.terminal not in TERMINAL:
                capture.failure = "CODEX_TURN_FAILED"
            elif capture.terminal == "failed":
                capture.failure = (
                    "CODEX_OUTPUT_SCHEMA_INVALID"
                    if params["turn"]["classification"] == "invalid_output_schema"
                    else "CODEX_TURN_FAILED"
                )
            capture.ready.set()
