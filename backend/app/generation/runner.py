from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError

from backend.app.codex import CodexAppServer, CodexConnectionError, CodexTimeoutError
from backend.app.codex.client import rpc_trace_id
from backend.app.codex.errors import classify_turn_error
from backend.app.events import EventBuffer
from backend.app.generation.models import GenerationJobModel, GenerationStatus, ViewerModel
from backend.app.generation.prompt import build_generation_prompt, build_schema_repair_prompt
from backend.app.generation.security import (
    GenerationPreflight,
    GenerationSecurityError,
)
from backend.app.generation.store import GenerationDatabaseEncodingError, GenerationStore
from backend.app.repositories.service import RepositoryOperationRunner
from backend.app.settings import Settings
from backend.app.viewers.document import (
    canonical_document_json,
    parse_viewer_document,
    viewer_document_json_schema,
)
from backend.app.viewers.git_refs import (
    GitRefError,
    ViewerGitRefs,
    generation_ref,
    viewer_revision_ref,
)
from backend.app.viewers.renderer import render_viewer_document
from backend.app.viewers.sanitizer import HtmlSanitizeError, sanitize_viewer_html
from backend.app.viewers.source_validation import SourceReferenceError, SourceReferenceValidator

LOGGER = logging.getLogger(__name__)


class GenerationRunError(RuntimeError):
    def __init__(self, code: str, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass
class TurnCapture:
    thread_id: str
    job_id: UUID | None = None
    turn_id: str | None = None
    terminal_status: str | None = None
    messages: dict[str, tuple[str | None, str]] = field(default_factory=dict)
    message_bytes: int = 0
    invalid_output: bool = False
    completed: asyncio.Future[str] | None = None
    approval_rejected: bool = False

    def record_message(self, item: dict[str, Any], max_bytes: int) -> None:
        if item.get("type") != "agentMessage":
            return
        phase = item.get("phase")
        if phase in ("commentary", "partial_answer"):
            return
        identity, raw = item.get("id"), item.get("text")
        if (
            phase not in (None, "final_answer")
            or not isinstance(identity, str)
            or not identity
            or len(identity) > 255
            or not isinstance(raw, str)
        ):
            self.invalid_output = True
            return
        previous = self.messages.get(identity)
        if previous is not None:
            if previous != (phase, raw):
                self.invalid_output = True
            return
        try:
            size = len(raw.encode("utf-8"))
        except UnicodeError:
            self.invalid_output = True
            return
        if len(self.messages) >= 256 or self.message_bytes + size > max_bytes:
            self.invalid_output = True
            return
        self.messages[identity] = (phase, raw)
        self.message_bytes += size

    def document_output(self, max_bytes: int) -> str:
        if self.invalid_output:
            return ""
        finals = [raw for phase, raw in self.messages.values() if phase == "final_answer"]
        if finals:
            return finals[0] if len(finals) == 1 else ""
        # Older/nullable phase producers may send multiple agent messages.
        # Only an unambiguous valid document can be selected at completion.
        candidates = []
        for _, raw in self.messages.values():
            try:
                parse_viewer_document(raw, max_bytes)
            except (ValidationError, ValueError):
                continue
            candidates.append(raw)
        if len(candidates) == 1:
            return candidates[0]
        if len(self.messages) == 1:
            return next(iter(self.messages.values()))[1]
        return ""


class GenerationRunner:
    def __init__(
        self,
        codex: CodexAppServer,
        store: GenerationStore,
        settings: Settings,
    ) -> None:
        self.codex = codex
        self.store = store
        self.settings = settings
        self.operations = RepositoryOperationRunner()
        self.refs = ViewerGitRefs(settings.git_executable)
        self.sources = SourceReferenceValidator(
            settings.git_executable, settings.viewer_source_max_file_bytes
        )
        self.semaphore = asyncio.Semaphore(settings.generation_max_concurrency)
        self.events: dict[UUID, EventBuffer] = {}
        self.event_expiry: dict[UUID, float] = {}
        self.captures: dict[str, TurnCapture] = {}
        self.tasks: dict[UUID, asyncio.Task[None]] = {}
        self.inspections: dict[UUID, GenerationPreflight] = {}
        self.cleanup_failures: set[UUID] = set()
        codex.add_notification_handler(self._handle_notification)

    def prune(self) -> None:
        now = time.monotonic()
        for identity, expiry in list(self.event_expiry.items()):
            if now >= expiry:
                self.events.pop(identity, None)
                self.event_expiry.pop(identity, None)
        while len(self.event_expiry) > 128:
            identity = next(iter(self.event_expiry))
            self.events.pop(identity, None)
            self.event_expiry.pop(identity, None)

    def register_task(self, identity: UUID, task: asyncio.Task[None]) -> None:
        self.tasks[identity] = task
        self.event_buffer(identity)

        def finished(_task: asyncio.Task[None]) -> None:
            self.tasks.pop(identity, None)
            self.event_expiry[identity] = time.monotonic() + 600
            self.prune()

        task.add_done_callback(finished)

    def event_buffer(self, job_id: UUID) -> EventBuffer:
        self.prune()
        return self.events.setdefault(
            job_id, EventBuffer(self.settings.generation_event_buffer_size)
        )

    async def inspect_security(self) -> None:
        if not self.codex.connected:
            raise CodexConnectionError("Codex unavailable")
        await self.store.require_utf8()
        try:
            await self.codex.ensure_generation_contract()
            inspection = GenerationPreflight(self.codex, uuid4())
            await inspection.inspect()
            account = await self.codex.request("account/read", {"refreshToken": False})
            inspection.assert_current()
            if not account.get("account") and account.get("requiresOpenaiAuth", True):
                from backend.app.codex import CodexRpcError

                raise CodexRpcError(-32000, "Authentication required")
        except CodexConnectionError:
            raise
        except Exception as exc:
            from backend.app.codex import CodexRpcError

            if isinstance(exc, CodexRpcError) and exc.code == -32000:
                raise
            LOGGER.warning(
                "Generation baseline rejected classification=%s method=%s reason=%s trace_id=%s",
                type(exc).__name__,
                getattr(exc, "method", "preflight"),
                str(exc) if isinstance(exc, GenerationSecurityError) else "rpc_failure",
                rpc_trace_id.get(),
            )
            raise GenerationSecurityError("baseline_failed") from exc

    async def execute(
        self,
        job_id: UUID,
        repository_path: Path,
        repository_github_url: str,
    ) -> None:
        rpc_trace_id.set(str(job_id))
        if not await self.store.set_running(job_id):
            return
        events = self.event_buffer(job_id)
        temporary_ref = generation_ref(job_id)
        new_ref: str | None = None
        operation = "preparing_repository"
        repository_id = None
        try:
            await self.store.require_utf8()
            await events.publish("job.started", {"job_id": str(job_id), "status": "running"})
            job = await self._job(job_id)
            repository_id = job.repository_id
            async with self.operations.git_objects_lock(repository_id):
                if await self.refs.resolve(str(repository_path), "HEAD") != job.commit_sha:
                    raise GenerationRunError(
                        "GENERATION_FAILED", "RepositoryのCommitが変更されました。", True
                    )
                await self.refs.create(str(repository_path), temporary_ref, job.commit_sha)
            operation = "generating_document"
            document = await asyncio.wait_for(
                self._generate(job, repository_path),
                timeout=self.settings.generation_timeout_seconds,
            )
            operation = "validating_document"
            await self._phase(job_id, "validating_document")
            try:
                await self.sources.validate(
                    str(repository_path), job.commit_sha, document.source_references
                )
            except SourceReferenceError as exc:
                raise GenerationRunError(
                    "SOURCE_REFERENCE_INVALID",
                    "生成結果のソース参照を検証できませんでした。",
                    True,
                ) from exc
            await events.publish(
                "job.sources.validated",
                {
                    "job_id": str(job_id),
                    "paths": sorted({item.path for item in document.source_references}),
                },
            )
            await self._cancel_point(job_id)
            operation = "rendering_html"
            await self._phase(job_id, "rendering_html")
            html = render_viewer_document(document)
            await self._cancel_point(job_id)
            operation = "sanitizing_html"
            await self._phase(job_id, "sanitizing_html")
            try:
                html = sanitize_viewer_html(html, repository_github_url)
            except HtmlSanitizeError as exc:
                raise GenerationRunError(
                    "HTML_SANITIZE_FAILED", "Viewer HTMLを安全に保存できませんでした。", False
                ) from exc
            await self._cancel_point(job_id)
            self.inspections[job_id].assert_current()
            operation = "loading_job_for_save"
            await self._phase(job_id, "saving_viewer")
            current = await self._job(job_id)
            viewer_id = current.viewer_id or uuid4()
            revision = (current.base_viewer_revision or 0) + 1
            new_ref = viewer_revision_ref(viewer_id, revision)
            operation = "creating_viewer_ref"
            now = current.updated_at
            viewer = ViewerModel(
                id=viewer_id,
                repository_id=current.repository_id,
                title=document.title,
                summary=document.summary,
                document_type=current.document_type,
                detail_level=current.detail_level,
                target_audience=current.target_audience,
                theme_slug=current.theme_slug,
                density=current.density,
                content_json=canonical_document_json(document),
                sanitized_html=html,
                request=current.request,
                additional_instruction=current.additional_instruction,
                commit_sha=current.commit_sha,
                renderer_version=self.settings.viewer_renderer_version,
                content_revision=revision,
                created_at=now,
                updated_at=now,
            )
            self.inspections[job_id].assert_current()
            operation = "saving_viewer"
            saved = await self.store.save_viewer(
                job_id,
                viewer,
                current.base_viewer_revision,
                safety_check=self.inspections[job_id].assert_current,
                ref_guard=self.operations.git_objects_lock(repository_id),
                create_ref=lambda: self.refs.create(
                    str(repository_path), new_ref, current.commit_sha
                ),
            )
            if not saved:
                raise GenerationRunError("VIEWER_CHANGED", "Viewerの状態が変更されました。", True)
            operation = "cleaning_generation_ref"
            try:
                async with self.operations.git_objects_lock(repository_id):
                    await self.refs.delete(str(repository_path), temporary_ref)
                    if current.base_viewer_revision and not await self.store.has_conversation(
                        viewer_id, current.base_viewer_revision
                    ):
                        await self.refs.delete(
                            str(repository_path),
                            viewer_revision_ref(viewer_id, current.base_viewer_revision),
                        )
            except GitRefError:
                # The DB commit is already confirmed. Keep completed and let
                # reconciliation collect orphan refs; do not emit job.failed.
                LOGGER.warning(
                    "Generation ref cleanup deferred job_id=%s trace_id=%s", job_id, job_id
                )
            await events.publish(
                "job.completed", {"job_id": str(job_id), "viewer_id": str(viewer_id)}
            )
        except asyncio.CancelledError:
            if await self._stop_job_safely(job_id):
                await self.store.mark_terminal(job_id, GenerationStatus.CANCELLED)
                await events.publish("job.cancelled", {"job_id": str(job_id)})
            else:
                await self._fail(
                    job_id, "CODEX_UNAVAILABLE", "Codexの中止を確認できませんでした。", False
                )
            raise
        except (TimeoutError, CodexTimeoutError):
            await self._stop_job_safely(job_id)
            await self._fail(job_id, "CODEX_TIMEOUT", "Viewer生成がタイムアウトしました。", True)
        except GenerationDatabaseEncodingError:
            await self._fail(
                job_id,
                "DATABASE_ENCODING_UNSUPPORTED",
                "Viewer生成にはUTF8のPostgreSQLデータベースが必要です。",
                False,
            )
        except GenerationSecurityError as exc:
            LOGGER.warning(
                "Generation safety check failed job_id=%s trace_id=%s classification=%s",
                job_id,
                job_id,
                str(exc),
            )
            await self._stop_job_safely(job_id)
            await self._fail(
                job_id,
                "CODEX_SANDBOX_UNSUPPORTED",
                "Codexの安全設定を確認できないため、生成を停止しました。",
                False,
            )
        except CodexConnectionError:
            await self._stop_job_safely(job_id)
            await self._fail(job_id, "CODEX_UNAVAILABLE", "Codexとの接続が切断されました。", True)
        except GenerationRunError as exc:
            if exc.code == "CODEX_UNAVAILABLE":
                await self._stop_job_safely(job_id)
            await self._fail(job_id, exc.code, str(exc), exc.retryable)
        except Exception as exc:
            state = getattr(getattr(exc, "orig", None), "sqlstate", None)
            state = (
                state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
            )
            LOGGER.error(
                "Generation failed job_id=%s trace_id=%s operation=%s "
                "classification=%s sqlstate=%s",
                job_id,
                job_id,
                operation,
                type(exc).__name__,
                state,
            )
            await self._fail(job_id, "GENERATION_FAILED", "Viewerを生成できませんでした。", True)
        finally:
            inspection = self.inspections.pop(job_id, None)
            if inspection and inspection.thread_id and self.codex.connected:
                try:
                    await asyncio.wait_for(
                        self.codex.request(
                            "thread/unsubscribe", {"threadId": inspection.thread_id}
                        ),
                        timeout=5,
                    )
                except Exception:
                    await self._discard_connection_safely(job_id)
            if inspection and inspection.thread_id:
                self.captures.pop(inspection.thread_id, None)
            try:
                if repository_id is not None:
                    async with self.operations.git_objects_lock(repository_id):
                        await self.refs.delete(str(repository_path), temporary_ref)
                        terminal = await self.store.get_job(job_id)
                        if new_ref and terminal and terminal.status != "completed":
                            await self.refs.delete(str(repository_path), new_ref)
            except GitRefError:
                LOGGER.warning(
                    "Generation ref cleanup deferred job_id=%s trace_id=%s", job_id, job_id
                )
            self.tasks.pop(job_id, None)
            self.cleanup_failures.discard(job_id)

    async def cancel(self, job: GenerationJobModel) -> None:
        if job.codex_thread_id and job.codex_turn_id:
            await self.codex.request(
                "turn/interrupt",
                {"threadId": job.codex_thread_id, "turnId": job.codex_turn_id},
            )
        elif task := self.tasks.get(job.id):
            task.cancel()

    async def _generate(self, job: GenerationJobModel, repository_path: Path):
        await self._phase(job.id, "starting_thread")
        inspection = GenerationPreflight(self.codex, job.id, repository_path)
        self.inspections[job.id] = inspection
        try:
            thread_id = await inspection.start_thread()
        except CodexTimeoutError as exc:
            if exc.method == "thread/start":
                await self.codex.discard_connection()
            raise GenerationSecurityError("preflight_timeout") from exc
        except CodexConnectionError:
            raise
        except Exception as exc:
            raise GenerationSecurityError("thread_preflight_failed") from exc
        capture = TurnCapture(thread_id=thread_id, job_id=job.id)
        self.captures[thread_id] = capture
        await self.store.set_phase(job.id, "analyzing_repository", codex_thread_id=thread_id)
        try:
            raw = await self._turn(
                job,
                capture,
                build_generation_prompt(job),
                inspection,
            )
            try:
                return parse_viewer_document(raw, self.settings.viewer_document_max_bytes)
            except (ValidationError, ValueError) as first_error:
                LOGGER.warning(
                    "Generation document validation failed "
                    "job_id=%s trace_id=%s attempt=initial classification=%s",
                    job.id,
                    job.id,
                    _validation_classification(raw, first_error),
                )
                fields = _validation_fields(first_error)
                raw = await self._turn(
                    job,
                    capture,
                    build_schema_repair_prompt(fields),
                    inspection,
                )
                try:
                    return parse_viewer_document(raw, self.settings.viewer_document_max_bytes)
                except (ValidationError, ValueError) as exc:
                    LOGGER.warning(
                        "Generation document validation failed "
                        "job_id=%s trace_id=%s attempt=repair classification=%s",
                        job.id,
                        job.id,
                        _validation_classification(raw, exc),
                    )
                    raise GenerationRunError(
                        "DOCUMENT_SCHEMA_INVALID",
                        "生成結果の形式を検証できませんでした。",
                        True,
                    ) from exc
        finally:
            # On an uncertain/failed turn, stop it before removing the capture.
            if capture.completed and (
                capture.completed.cancelled()
                or not capture.completed.done()
                or capture.approval_rejected
            ):
                await self._stop_job_safely(job.id)

    async def _turn(
        self,
        job: GenerationJobModel,
        capture: TurnCapture,
        prompt: str,
        inspection: GenerationPreflight,
    ) -> str:
        try:
            await inspection.recheck()
        except CodexConnectionError:
            raise
        except Exception as exc:
            raise GenerationSecurityError("turn_preflight_failed") from exc
        capture.turn_id = None
        capture.terminal_status = None
        capture.messages.clear()
        capture.message_bytes = 0
        capture.invalid_output = False
        capture.approval_rejected = False
        capture.completed = asyncio.get_running_loop().create_future()
        result = await self.codex.request(
            "turn/start",
            {
                "threadId": capture.thread_id,
                "input": [{"type": "text", "text": prompt}],
                "approvalPolicy": "never",
                "outputSchema": viewer_document_json_schema(),
            },
        )
        capture.turn_id = result["turn"]["id"]
        await self.store.set_phase(
            job.id,
            "analyzing_repository",
            codex_thread_id=capture.thread_id,
            codex_turn_id=capture.turn_id,
        )
        raw = await capture.completed
        inspection.assert_current()
        if capture.approval_rejected:
            raise GenerationSecurityError("permission_request_rejected")
        return raw

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "app_server/connected":
            try:
                await self.inspect_security()
            except Exception as exc:
                LOGGER.warning(
                    "Generation startup baseline unavailable classification=%s", type(exc).__name__
                )
            return
        if method == "app_server/disconnected":
            for capture in self.captures.values():
                if capture.completed and not capture.completed.done():
                    capture.completed.set_exception(
                        GenerationRunError(
                            "CODEX_UNAVAILABLE", "Codexとの接続が切断されました。", True
                        )
                    )
            return
        if method == "app_server/server_request_rejected":
            thread_id = params.get("threadId")
            captures = (
                [self.captures[thread_id]]
                if isinstance(thread_id, str) and thread_id in self.captures
                else self.captures.values()
            )
            for capture in captures:
                if capture.completed and not capture.completed.done():
                    capture.approval_rejected = True
                    capture.completed.set_exception(
                        GenerationSecurityError("permission_request_rejected")
                    )
            return
        thread_id = params.get("threadId")
        capture = self.captures.get(thread_id)
        if capture is None:
            return
        if method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            if item.get("type") not in {
                "userMessage",
                "agentMessage",
                "reasoning",
                "plan",
                "commandExecution",
            }:
                self.codex.security_epoch += 1
                capture.approval_rejected = True
                if capture.completed and not capture.completed.done():
                    capture.completed.set_exception(GenerationSecurityError("unexpected_tool_item"))
                return
        turn_id = params.get("turnId") or params.get("turn", {}).get("id")
        if capture.turn_id and turn_id and capture.turn_id != turn_id:
            return
        if method == "item/completed" and params["item"].get("type") == "agentMessage":
            # Viewer generation is published only after final validation. Use
            # complete item text, avoiding commentary/delta concatenation.
            capture.record_message(params["item"], self.settings.viewer_document_max_bytes)
        elif method == "turn/completed" and capture.completed and not capture.completed.done():
            items = params.get("turn", {}).get("items", [])
            if not isinstance(items, list) or any(
                not isinstance(item, dict)
                or item.get("type")
                not in {"userMessage", "agentMessage", "reasoning", "plan", "commandExecution"}
                for item in items
            ):
                self.codex.security_epoch += 1
                capture.approval_rejected = True
                capture.completed.set_exception(GenerationSecurityError("unexpected_tool_item"))
                return
            status = params.get("turn", {}).get("status")
            if status in {"completed", "failed", "interrupted"}:
                capture.terminal_status = status
            if status == "completed" and not capture.approval_rejected:
                for item in items:
                    if item.get("type") == "agentMessage":
                        capture.record_message(item, self.settings.viewer_document_max_bytes)
                capture.completed.set_result(
                    capture.document_output(self.settings.viewer_document_max_bytes)
                )
            elif (
                status == "interrupted"
                and capture.job_id is not None
                and not capture.approval_rejected
                and await self.store.is_cancel_requested(capture.job_id)
            ):
                # Only our persisted cancellation request explains an interrupt.
                # An unsolicited interruption remains a failed Turn.
                if not capture.completed.done():
                    capture.completed.set_exception(asyncio.CancelledError())
            else:
                classification = classify_turn_error(params.get("turn", {}).get("error"))
                LOGGER.warning(
                    "Generation turn failed job_id=%s trace_id=%s thread_id=%s turn_id=%s "
                    "status=%s classification=%s",
                    capture.job_id,
                    capture.job_id,
                    capture.thread_id,
                    capture.turn_id,
                    capture.terminal_status or "unexpected_status",
                    classification,
                )
                failure = (
                    GenerationRunError(
                        "CODEX_OUTPUT_SCHEMA_INVALID",
                        "アプリの出力形式に問題があります。修正後に新しく生成してください。",
                        False,
                    )
                    if classification == "invalid_output_schema"
                    else GenerationRunError(
                        "CODEX_TURN_FAILED", "Codexによる調査が失敗しました。", True
                    )
                )
                capture.completed.set_exception(failure)

    async def _stop_job(self, job_id: UUID) -> None:
        inspection = self.inspections.get(job_id)
        capture = self.captures.get(inspection.thread_id) if inspection else None
        if capture and self.codex.connected:
            if capture.terminal_status and not capture.approval_rejected:
                return
            if not capture.turn_id:
                await self.codex.discard_connection()
                return
            try:
                await asyncio.wait_for(
                    self.codex.request(
                        "turn/interrupt",
                        {
                            "threadId": capture.thread_id,
                            "turnId": capture.turn_id,
                        },
                    ),
                    timeout=5,
                )
            except Exception:
                pass
            # An interrupt response is only acknowledgement, not proof of completion.
            # Close the shared transport when completion was not safely observed.
            await self.codex.discard_connection()

    async def _stop_job_safely(self, job_id: UUID) -> bool:
        try:
            await self._stop_job(job_id)
            await self.codex.wait_transport_cleanup()
        except Exception as exc:
            self._record_cleanup_failure(job_id, exc)
        return job_id not in self.cleanup_failures

    async def _discard_connection_safely(self, job_id: UUID) -> None:
        try:
            await self.codex.discard_connection()
        except Exception as exc:
            self._record_cleanup_failure(job_id, exc)

    def _record_cleanup_failure(self, job_id: UUID, error: Exception) -> None:
        self.cleanup_failures.add(job_id)
        LOGGER.error(
            "Generation cleanup unconfirmed job_id=%s trace_id=%s classification=%s",
            job_id,
            job_id,
            type(error).__name__,
        )

    async def _phase(self, job_id: UUID, phase: str) -> None:
        if not await self.store.set_phase(job_id, phase):
            raise GenerationRunError(
                "GENERATION_FAILED", "Generation Jobの状態が変更されました。", True
            )
        await self.event_buffer(job_id).publish(
            "job.phase.changed", {"job_id": str(job_id), "phase": phase}
        )

    async def _cancel_point(self, job_id: UUID) -> None:
        if await self.store.is_cancel_requested(job_id):
            raise asyncio.CancelledError

    async def _job(self, job_id: UUID) -> GenerationJobModel:
        job = await self.store.get_job(job_id)
        if job is None:
            raise GenerationRunError("GENERATION_FAILED", "Generation Jobが見つかりません。", False)
        return job

    async def _fail(self, job_id: UUID, code: str, message: str, retryable: bool) -> None:
        if job_id in self.cleanup_failures:
            retryable = False
            message += " Codexの停止を確認できません。Backendを再起動して状態を確認してください。"
        if await self.store.mark_terminal(
            job_id,
            GenerationStatus.FAILED,
            error_code=code,
            error_message=message,
            retryable=retryable,
        ):
            await self.event_buffer(job_id).publish(
                "job.failed",
                {
                    "job_id": str(job_id),
                    "error": {
                        "code": code,
                        "message": message,
                        "retryable": retryable,
                        "trace_id": str(job_id),
                    },
                },
            )


def _validation_fields(error: Exception) -> list[str]:
    if isinstance(error, ValidationError):
        return [".".join(map(str, item["loc"])) or "document" for item in error.errors()]
    return ["document"]


def _validation_classification(raw: str, error: Exception) -> str:
    if not raw:
        return "unusable_output"
    if isinstance(error, ValidationError):
        if any(
            item["type"] == "json_invalid"
            for item in error.errors(include_input=False, include_context=False, include_url=False)
        ):
            return "invalid_json"
        return "invalid_document"
    return "document_limit"
