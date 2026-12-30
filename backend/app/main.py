from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from backend.app import audit
from backend.app.api.conversation_routes import router as conversation_router
from backend.app.api.repository_routes import router as repository_router
from backend.app.api.routes import router
from backend.app.api.source_routes import router as source_router
from backend.app.api.viewer_routes import router as viewer_router
from backend.app.auth import AuthService
from backend.app.chat import ChatConflictError, ChatLimitError, ChatNotFoundError, ChatService
from backend.app.codex import (
    CodexAppServer,
    CodexConnectionError,
    CodexRpcError,
    CodexTimeoutError,
)
from backend.app.conversations.errors import QaError
from backend.app.conversations.runner import QaRunner
from backend.app.conversations.service import ConversationService
from backend.app.conversations.store import ConversationStore
from backend.app.db import Database
from backend.app.generation.runner import GenerationRunner
from backend.app.generation.security import GenerationSecurityError
from backend.app.generation.service import (
    GenerationAlreadyRunningError,
    GenerationDisabledError,
    GenerationJobNotFoundError,
    GenerationService,
    IdempotencyKeyReusedError,
    InvalidViewerOptionError,
    ViewerBusyError,
    ViewerChangedError,
    ViewerDeleteError,
    ViewerNotFoundError,
)
from backend.app.generation.store import GenerationDatabaseEncodingError, GenerationStore
from backend.app.public_errors import public_detail
from backend.app.repositories import (
    DatabaseUnavailableError,
    RepositoryAlreadyRegisteredError,
    RepositoryBusyError,
    RepositoryDeleteError,
    RepositoryInUseError,
    RepositoryNotFoundError,
    RepositoryOperationRunner,
    RepositoryService,
)
from backend.app.repositories.git import GitClient
from backend.app.repositories.store import RepositoryStore
from backend.app.repositories.url import InvalidGitHubUrlError
from backend.app.repositories.workspace import WorkspaceResolver
from backend.app.settings import Settings
from backend.app.sources.errors import SourceError
from backend.app.sources.service import SourceService
from backend.app.sources.snapshot import SnapshotService
from backend.app.sources.store import SourceStore
from backend.app.streaming import StreamLimiter
from backend.app.worker_guard import single_worker


def create_app(config: Settings | None = None, codex: CodexAppServer | None = None) -> FastAPI:
    app_settings = config or Settings()
    codex_client = codex or CodexAppServer(app_settings)
    database = Database(app_settings.database_url)
    workspace = WorkspaceResolver(app_settings.workspace_root)
    operation_runner = RepositoryOperationRunner()
    repository_store = RepositoryStore(database.sessions)
    git_client = GitClient(
        app_settings.git_executable,
        workspace,
        app_settings.git_clone_timeout_seconds,
        app_settings.git_sync_timeout_seconds,
        app_settings.git_max_repository_bytes,
        app_settings.git_max_file_count,
    )
    repository_service = RepositoryService(
        repository_store, git_client, workspace, operation_runner
    )
    generation_store = GenerationStore(database.sessions)
    generation_runner = GenerationRunner(codex_client, generation_store, app_settings)
    generation_service = GenerationService(
        generation_store,
        repository_service,
        operation_runner,
        generation_runner,
        app_settings,
    )
    conversation_store = ConversationStore(database.sessions)
    source_service = SourceService(
        SourceStore(database.sessions), workspace, operation_runner, app_settings
    )
    snapshot_service = SnapshotService(workspace, operation_runner, app_settings)
    qa_runner = QaRunner(
        codex_client,
        conversation_store,
        app_settings,
        snapshot_service,
        source_service,
        operation_runner,
        generation_runner.semaphore,
    )
    conversation_service = ConversationService(
        conversation_store,
        operation_runner,
        app_settings,
        execution=qa_runner,
        revision_check=source_service.verify_revision,
    )

    @asynccontextmanager
    async def run_lifespan(app: FastAPI):
        cleanup_task: asyncio.Task[None] | None = None
        qa_cleanup_task: asyncio.Task[None] | None = None
        app.state.settings = app_settings
        app.state.codex = codex_client
        app.state.auth_service = AuthService(codex_client, app_settings)
        app.state.chat_service = ChatService(codex_client, app_settings)
        app.state.stream_limiter = StreamLimiter(app_settings.sse_max_connections)
        app.state.database = database
        app.state.repository_service = repository_service
        app.state.generation_store = generation_store
        app.state.generation_service = generation_service
        app.state.conversation_service = conversation_service
        app.state.source_service = source_service
        app.state.snapshot_service = snapshot_service
        app.state.qa_runner = qa_runner
        workspace.prepare()
        recovery = await qa_runner.recover()
        if not recovery["blocked"]:
            await codex_client.start()
        try:
            recovered_repos = await repository_service.recover_interrupted()
            recovered_jobs = await generation_service.recover_interrupted()
            recovered_turns = await conversation_store.recover_interrupted()
            await conversation_store.mark_recovery_unconfirmed(recovery["blocked"])
            for identity in recovery["blocked"]:
                audit.emit(
                    "qa.recovery",
                    "blocked",
                    turn_id=identity,
                    operation_id=identity,
                    error_code="CLEANUP_UNCONFIRMED",
                )
            audit.emit(
                "startup.interrupted_work",
                "blocked" if recovery["blocked"] else "completed",
                count=recovered_repos + recovered_jobs + recovered_turns,
                error_code="CLEANUP_UNCONFIRMED" if recovery["blocked"] else None,
            )
            if not recovery["blocked"]:
                await generation_service.reconcile_refs()
            try:
                await generation_store.cleanup_terminal(app_settings.generation_job_retention_days)
            except SQLAlchemyError:
                audit.emit("generation.cleanup", "failed", error_code="DATABASE_UNAVAILABLE")
            cleanup_task = asyncio.create_task(
                _generation_cleanup_loop(generation_store, app_settings),
                name="generation-job-cleanup",
            )

            async def prune_qa_events():
                while True:
                    await asyncio.sleep(30)
                    qa_runner.prune()
                    generation_runner.prune()
                    app.state.chat_service.prune()

            qa_cleanup_task = asyncio.create_task(prune_qa_events(), name="qa-event-cleanup")
            yield
        finally:
            if qa_cleanup_task:
                qa_cleanup_task.cancel()
                await asyncio.gather(qa_cleanup_task, return_exceptions=True)
            if cleanup_task:
                cleanup_task.cancel()
                await asyncio.gather(cleanup_task, return_exceptions=True)
            await operation_runner.shutdown()
            await app.state.chat_service.shutdown()
            try:
                await codex_client.stop()
            finally:
                await database.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with audit.protected_logging():
            startup = audit.Operation("startup.recovery", {})
            startup.record("started")
            try:
                with single_worker(workspace.root):
                    async with run_lifespan(app):
                        startup.finish(
                            "completed" if not qa_runner.blocked else "blocked",
                            error_code="CLEANUP_UNCONFIRMED" if qa_runner.blocked else None,
                        )
                        yield
            except Exception:
                if startup.finished:
                    audit.emit("runtime.warning", "failed", error_code="TASK_FAILED")
                else:
                    startup.finish("failed", error_code="OPERATION_INTERRUPTED")
                raise

    app = FastAPI(title="RepoSpec Viewer API", version="0.1.0", lifespan=lifespan)
    app.state.stream_limiter = StreamLimiter(app_settings.sse_max_connections)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Trace-ID"],
    )
    app.include_router(router)
    app.include_router(repository_router)
    app.include_router(viewer_router)
    app.include_router(conversation_router)
    app.include_router(source_router)

    @app.exception_handler(QaError)
    @app.exception_handler(SourceError)
    async def qa_error_handler(request: Request, exc: QaError) -> JSONResponse:
        from backend.app.conversations.errors import ERRORS as qa_errors
        from backend.app.sources.errors import ERRORS as source_errors

        errors = qa_errors if isinstance(exc, QaError) else source_errors
        if exc.code not in errors:
            return _problem(
                request, 500, "Request failed", "処理に失敗しました。", "INTERNAL_ERROR", False
            )
        status, detail, retryable = errors[exc.code]
        return _problem(request, status, exc.code, detail, exc.code, retryable)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        if "/sources/" in request.url.path or request.url.path.startswith(
            ("/api/chat/", "/api/turns/", "/api/generation-jobs/", "/api/viewer-turns/")
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.add_middleware(audit.AuditMiddleware)

    @app.exception_handler(GenerationSecurityError)
    async def generation_security_handler(
        request: Request, exc: GenerationSecurityError
    ) -> JSONResponse:
        audit.emit(
            "safety.check",
            "failed",
            error_code="CODEX_SANDBOX_UNSUPPORTED",
            classification=exc.args[0] if exc.args else None,
        )
        return _problem(
            request,
            503,
            "Generation safety check failed",
            "Codexの安全設定を確認できないため、生成を開始しませんでした。",
            "CODEX_SANDBOX_UNSUPPORTED",
            False,
        )

    @app.exception_handler(GenerationDatabaseEncodingError)
    async def generation_database_encoding_handler(
        request: Request, exc: GenerationDatabaseEncodingError
    ) -> JSONResponse:
        audit.emit("generation.error", "failed", error_code="DATABASE_ENCODING_UNSUPPORTED")
        return _problem(
            request,
            503,
            "Database encoding unsupported",
            "Viewer生成にはUTF8のPostgreSQLデータベースが必要です。接続先を確認してください。",
            "DATABASE_ENCODING_UNSUPPORTED",
            False,
        )

    @app.exception_handler(GenerationDisabledError)
    async def generation_disabled_handler(
        request: Request, exc: GenerationDisabledError
    ) -> JSONResponse:
        return _problem(
            request, 503, "Generation disabled", public_detail(exc), "GENERATION_DISABLED", False
        )

    @app.exception_handler(ViewerNotFoundError)
    async def viewer_not_found_handler(request: Request, exc: ViewerNotFoundError) -> JSONResponse:
        return _problem(
            request, 404, "Viewer not found", public_detail(exc), "VIEWER_NOT_FOUND", False
        )

    @app.exception_handler(GenerationJobNotFoundError)
    async def generation_job_not_found_handler(
        request: Request, exc: GenerationJobNotFoundError
    ) -> JSONResponse:
        return _problem(
            request,
            404,
            "Generation job not found",
            public_detail(exc),
            "GENERATION_JOB_NOT_FOUND",
            False,
        )

    @app.exception_handler(GenerationAlreadyRunningError)
    async def generation_running_handler(
        request: Request, exc: GenerationAlreadyRunningError
    ) -> JSONResponse:
        return _problem(
            request,
            409,
            "Generation already running",
            public_detail(exc),
            "GENERATION_ALREADY_RUNNING",
            True,
        )

    @app.exception_handler(ViewerBusyError)
    async def viewer_busy_handler(request: Request, exc: ViewerBusyError) -> JSONResponse:
        return _problem(request, 409, "Viewer busy", public_detail(exc), "VIEWER_BUSY", True)

    @app.exception_handler(ViewerChangedError)
    async def viewer_changed_handler(request: Request, exc: ViewerChangedError) -> JSONResponse:
        return _problem(request, 409, "Viewer changed", public_detail(exc), "VIEWER_CHANGED", True)

    @app.exception_handler(IdempotencyKeyReusedError)
    async def idempotency_handler(request: Request, exc: IdempotencyKeyReusedError) -> JSONResponse:
        return _problem(
            request,
            409,
            "Idempotency key reused",
            public_detail(exc),
            "IDEMPOTENCY_KEY_REUSED",
            False,
        )

    @app.exception_handler(InvalidViewerOptionError)
    async def invalid_viewer_option_handler(
        request: Request, exc: InvalidViewerOptionError
    ) -> JSONResponse:
        return _problem(
            request,
            422,
            "Invalid viewer option",
            public_detail(exc),
            "INVALID_VIEWER_OPTION",
            False,
        )

    @app.exception_handler(ViewerDeleteError)
    async def viewer_delete_handler(request: Request, exc: ViewerDeleteError) -> JSONResponse:
        return _problem(
            request, 500, "Viewer deletion failed", public_detail(exc), "VIEWER_DELETE_FAILED", True
        )

    @app.exception_handler(InvalidGitHubUrlError)
    async def invalid_github_url_handler(
        request: Request, exc: InvalidGitHubUrlError
    ) -> JSONResponse:
        return _problem(
            request, 422, "Invalid GitHub URL", public_detail(exc), "INVALID_GITHUB_URL", False
        )

    @app.exception_handler(RepositoryAlreadyRegisteredError)
    async def duplicate_repository_handler(
        request: Request, exc: RepositoryAlreadyRegisteredError
    ) -> JSONResponse:
        extra = {"repository_id": str(exc.repository_id)} if exc.repository_id else None
        return _problem(
            request,
            409,
            "Repository already registered",
            public_detail(exc),
            "REPOSITORY_ALREADY_REGISTERED",
            False,
            extra,
        )

    @app.exception_handler(RepositoryNotFoundError)
    async def repository_not_found_handler(
        request: Request, exc: RepositoryNotFoundError
    ) -> JSONResponse:
        return _problem(
            request, 404, "Repository not found", public_detail(exc), "REPOSITORY_NOT_FOUND", False
        )

    @app.exception_handler(RepositoryBusyError)
    async def repository_busy_handler(request: Request, exc: RepositoryBusyError) -> JSONResponse:
        return _problem(
            request, 409, "Repository busy", public_detail(exc), "REPOSITORY_BUSY", True
        )

    @app.exception_handler(RepositoryInUseError)
    async def repository_in_use_handler(
        request: Request, exc: RepositoryInUseError
    ) -> JSONResponse:
        return _problem(
            request, 409, "Repository in use", public_detail(exc), "REPOSITORY_IN_USE", False
        )

    @app.exception_handler(RepositoryDeleteError)
    async def repository_delete_handler(
        request: Request, exc: RepositoryDeleteError
    ) -> JSONResponse:
        return _problem(
            request, 500, "Repository deletion failed", public_detail(exc), "DELETE_FAILED", True
        )

    @app.exception_handler(DatabaseUnavailableError)
    @app.exception_handler(SQLAlchemyError)
    async def database_unavailable_handler(request: Request, _exc: Exception) -> JSONResponse:
        return _problem(
            request,
            503,
            "Database unavailable",
            "データベースへ接続できません。しばらく待って再試行してください。",
            "DATABASE_UNAVAILABLE",
            True,
        )

    @app.exception_handler(ChatNotFoundError)
    async def not_found_handler(request: Request, exc: ChatNotFoundError) -> JSONResponse:
        return _problem(
            request, 404, "Resource not found", public_detail(exc), "RESOURCE_NOT_FOUND", False
        )

    @app.exception_handler(ChatLimitError)
    async def chat_limit_handler(request: Request, exc: ChatLimitError) -> JSONResponse:
        return _problem(request, 429, "Chat limit", public_detail(exc), "CHAT_LIMIT", True)

    @app.exception_handler(ChatConflictError)
    async def conflict_handler(request: Request, exc: ChatConflictError) -> JSONResponse:
        return _problem(
            request, 409, "Turn already running", public_detail(exc), "TURN_CONFLICT", True
        )

    @app.exception_handler(CodexConnectionError)
    async def unavailable_handler(request: Request, exc: CodexConnectionError) -> JSONResponse:
        reason = str(exc).lower()
        classification = (
            "process_exited"
            if any(word in reason for word in ("exited", "closed", "stopped"))
            else "unavailable"
        )
        audit.emit(
            "codex.connection",
            "failed",
            error_code="CODEX_UNAVAILABLE",
            classification=classification,
        )
        return _problem(
            request,
            503,
            "Codex App Server is unavailable",
            "Codex App Serverへ接続できません。しばらく待って再試行してください。",
            "CODEX_UNAVAILABLE",
            True,
        )

    @app.exception_handler(CodexTimeoutError)
    async def timeout_handler(request: Request, exc: CodexTimeoutError) -> JSONResponse:
        audit.emit("codex.rpc", "failed", error_code="CODEX_TIMEOUT", classification="timeout")
        return _problem(
            request,
            504,
            "Codex App Server timed out",
            "Codex App Serverからの応答がタイムアウトしました。しばらく待って再試行してください。",
            "CODEX_TIMEOUT",
            True,
        )

    @app.exception_handler(CodexRpcError)
    async def rpc_error_handler(request: Request, exc: CodexRpcError) -> JSONResponse:
        code = "AUTH_REQUIRED" if exc.code == -32000 else "CODEX_TURN_FAILED"
        detail = (
            "Codexの認証が必要です。ログイン状態を確認してください。"
            if code == "AUTH_REQUIRED"
            else "Codexで処理を開始できませんでした。しばらく待って再試行してください。"
        )
        return _problem(request, 502, "Codex request failed", detail, code, True)

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
        return _problem(
            request,
            exc.status_code,
            "HTTP error",
            "リクエストを処理できませんでした。",
            "HTTP_ERROR",
            False,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        _exc: RequestValidationError,
    ) -> JSONResponse:
        return _problem(
            request,
            422,
            "Validation error",
            "入力内容を確認してください。",
            "VALIDATION_ERROR",
            False,
        )

    return app


async def _generation_cleanup_loop(store: GenerationStore, settings: Settings) -> None:
    while True:
        await asyncio.sleep(24 * 60 * 60)
        try:
            await store.cleanup_terminal(settings.generation_job_retention_days)
        except SQLAlchemyError:
            audit.emit("generation.cleanup", "failed", error_code="DATABASE_UNAVAILABLE")


def _problem(
    request: Request,
    status_code: int,
    title: str,
    detail: str,
    code: str,
    retryable: bool,
    extra: dict[str, object] | None = None,
) -> JSONResponse:
    request.state.audit_code = code
    trace_id = _trace_id(request)
    return JSONResponse(
        status_code=status_code,
        media_type="application/problem+json",
        content={
            "type": f"https://repospec.local/problems/{code.lower().replace('_', '-')}",
            "title": title,
            "status": status_code,
            "detail": detail,
            "code": code,
            "retryable": retryable,
            "trace_id": trace_id,
            **(extra or {}),
        },
    )


def _trace_id(request: Request) -> str:
    return request.state.trace_id


audit.protect_server_logs()
try:
    app = create_app()
except Exception:
    audit.emit("startup.recovery", "failed", error_code="INTERNAL_ERROR")
    raise RuntimeError("Backend configuration unavailable") from None
