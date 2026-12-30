from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.app.repositories.models import Base, RepositoryModel
from backend.app.settings import Settings


class StructuredCodex:
    generation = 1
    security_epoch = 1
    rejection_count = 0
    connected = True
    last_error = None

    def __init__(self, document: dict[str, object]) -> None:
        self.document = document
        self.fault = "none"
        self.calls = []
        self.cwd_reads = 0
        self.turn_count = 0
        self.discard_count = 0
        self.handlers = []
        self.thread_params: dict[str, object] | None = None
        self.turn_params: dict[str, object] | None = None

    async def ensure_generation_contract(self) -> None:
        pass

    async def discard_connection(self) -> None:
        self.discard_count += 1
        self.security_epoch += 1
        if self.fault == "turn_deadline_cleanup":
            from backend.app.codex.process import ProcessCleanupError

            self.connected = False
            raise ProcessCleanupError({"status": "failed", "secret": "never-log-sensitive"})

    async def wait_transport_cleanup(self) -> None:
        if self.fault == "transport_cleanup":
            from backend.app.codex.process import ProcessCleanupError

            raise ProcessCleanupError({"status": "failed", "secret": "never-log-sensitive"})

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def add_notification_handler(self, handler) -> None:  # type: ignore[no-untyped-def]
        self.handlers.append(handler)

    async def request(self, method: str, params: dict[str, object]):
        self.calls.append((method, params))
        if method == "config/read":
            from backend.app.codex import CodexConnectionError, CodexTimeoutError
            from backend.tests.fixtures.security_config import config_read

            if self.fault == "baseline_timeout":
                raise CodexTimeoutError(method)
            if params.get("cwd"):
                self.cwd_reads += 1
                if self.fault == "config_timeout":
                    raise CodexTimeoutError(method)
                if self.fault == "disconnect":
                    raise CodexConnectionError("fixture disconnect")
            result = config_read()
            if self.fault == "baseline":
                result["config"]["web_search"] = "live"
            if self.fault == "repair_change" and self.turn_count:
                result["layers"][0]["version"] = "changed"
            return result
        if method == "configRequirements/read":
            return {"requirements": None}
        if method == "plugin/list":
            raise AssertionError("Plugin enumeration is forbidden in the generation path")
        if method == "experimentalFeature/list":
            from backend.app.codex.policy import DISABLED_FEATURES

            return {
                "data": [{"name": name, "enabled": False} for name in DISABLED_FEATURES],
                "nextCursor": None,
            }
        if method == "mcpServerStatus/list":
            return {
                "data": [
                    {
                        "name": "external",
                        "runtimeStatus": "disabled",
                        "pluginId": None,
                        "tools": {},
                        "resources": [],
                        "resourceTemplates": [],
                    }
                ],
                "nextCursor": None,
            }
        if method == "account/read":
            return {"account": {"type": "chatgpt"}}

        if method == "thread/start":
            self.thread_params = params
            if self.fault == "thread_timeout":
                from backend.app.codex import CodexTimeoutError

                raise CodexTimeoutError(method)
            if self.fault == "thread_missing":
                return {"thread": {"id": "thread-generation"}}
            return {
                "thread": {"id": "thread-generation"},
                "cwd": params["cwd"],
                "approvalPolicy": "never",
                "instructionSources": [],
                "runtimeWorkspaceRoots": [params["cwd"]],
                "activePermissionProfile": {
                    "id": params["config"]["default_permissions"],
                    "extends": None,
                },
            }
        if method == "turn/start":
            from backend.tests.unit.test_output_schema import assert_output_schema_contract

            assert_output_schema_contract(params["outputSchema"])
            self.turn_count += 1
            self.turn_params = params
            if self.fault == "turn_timeout":
                from backend.app.codex import CodexTimeoutError

                raise CodexTimeoutError(method)
            asyncio.create_task(self._complete())
            return {"turn": {"id": "turn-generation", "status": "inProgress"}}
        if method == "turn/interrupt":
            if self.fault == "cancel_wait":
                await asyncio.gather(
                    *(
                        handler(
                            "turn/completed",
                            {
                                "threadId": "thread-generation",
                                "turn": {
                                    "id": "turn-generation",
                                    "status": "interrupted",
                                    "items": [],
                                },
                            },
                        )
                        for handler in self.handlers
                    )
                )
            return {}
        return {}

    async def _complete(self) -> None:
        if self.fault in {"turn_deadline", "turn_deadline_cleanup", "cancel_wait"}:
            return
        await asyncio.sleep(0)
        raw = json.dumps(
            {} if self.fault == "repair_success" and self.turn_count == 1 else self.document,
            ensure_ascii=False,
        )
        answer_item = {
            "type": "agentMessage",
            "id": "answer-fixture",
            "phase": None if self.fault in {"null_phase", "ambiguous_null"} else "final_answer",
            "text": raw,
        }
        messages = [
            (
                "item/started",
                {
                    "threadId": "thread-generation",
                    "turnId": "turn-generation",
                    "item": {"type": "userMessage", "id": "user-fixture", "content": []},
                },
            ),
            (
                "item/completed",
                {
                    "threadId": "thread-generation",
                    "turnId": "turn-generation",
                    "item": {"type": "userMessage", "id": "user-fixture", "content": []},
                },
            ),
            (
                "item/agentMessage/delta",
                {
                    "threadId": "thread-generation",
                    "turnId": "turn-generation",
                    "itemId": "answer-fixture",
                    "delta": raw,
                },
            ),
            (
                "item/completed",
                {
                    "threadId": "thread-generation",
                    "turnId": "turn-generation",
                    "item": answer_item,
                },
            ),
            (
                "turn/completed",
                {
                    "threadId": "thread-generation",
                    "turn": {
                        "id": "turn-generation",
                        "status": "completed",
                        "items": [{"type": "userMessage", "id": "user-fixture", "content": []}],
                    },
                },
            ),
        ]
        if self.fault in {"commentary", "null_phase"}:
            messages[2:2] = [
                (
                    "item/agentMessage/delta",
                    {
                        "threadId": "thread-generation",
                        "turnId": "turn-generation",
                        "itemId": "commentary-fixture",
                        "delta": "調査しています。",
                    },
                ),
                (
                    "item/completed",
                    {
                        "threadId": "thread-generation",
                        "turnId": "turn-generation",
                        "item": {
                            "type": "agentMessage",
                            "id": "commentary-fixture",
                            "phase": None if self.fault == "null_phase" else "commentary",
                            "text": "調査しています。",
                        },
                    },
                ),
            ]
        if self.fault == "final_without_delta":
            messages.pop(2)
        if self.fault in {"ambiguous_final", "ambiguous_null"}:
            messages.insert(
                -1,
                (
                    "item/completed",
                    {
                        "threadId": "thread-generation",
                        "turnId": "turn-generation",
                        "item": {**answer_item, "id": "second-answer-fixture"},
                    },
                ),
            )
        if self.fault.startswith("reject_"):
            self.rejection_count += 1
            await asyncio.gather(
                *(
                    handler(
                        "app_server/server_request_rejected",
                        {
                            "threadId": "thread-generation",
                            "method": self.fault,
                        },
                    )
                    for handler in self.handlers
                )
            )
        if self.fault == "external_tool":
            await asyncio.gather(
                *(
                    handler(
                        "item/completed",
                        {
                            "threadId": "thread-generation",
                            "item": {"type": "mcpToolCall"},
                        },
                    )
                    for handler in self.handlers
                )
            )
        if self.fault == "epoch":
            self.security_epoch += 1
        if self.fault in {"transport_disconnect", "transport_cleanup"}:
            self.connected = False
            messages = [("app_server/disconnected", {"reason": "Codex transport failed"})]
        if self.fault in {"invalid_output_schema", "turn_failed"}:
            messages = [
                (
                    "turn/completed",
                    {
                        "threadId": "thread-generation",
                        "turn": {
                            "id": "turn-generation",
                            "status": "failed",
                            "items": [],
                            "error": {
                                "message": (
                                    "Invalid schema for response_format 'codex_output_schema': "
                                    "oneOf is not supported for strict schemas. "
                                    "never-log-sensitive-token /private/secret/path"
                                    if self.fault == "invalid_output_schema"
                                    else "never-log-sensitive-provider-error"
                                ),
                                "additionalDetails": "never-log-sensitive-details",
                            },
                        },
                    },
                )
            ]
        for method, params in messages:
            await asyncio.gather(*(handler(method, params) for handler in self.handlers))


async def git(path: Path, *arguments: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "git", "-C", str(path), *arguments, stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await process.communicate()
    assert process.returncode == 0
    return stdout.decode().strip()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "commentary",
        "null_phase",
        "final_without_delta",
        "repair_success",
        "ambiguous_final",
        "ambiguous_null",
        "database_encoding",
        "save_database_error",
        "baseline",
        "baseline_timeout",
        "baseline_disconnected",
        "thread_timeout",
        "config_timeout",
        "disconnect",
        "thread_missing",
        "reject_command",
        "reject_file",
        "reject_permissions",
        "repair_change",
        "external_tool",
        "epoch",
        "turn_timeout",
        "turn_deadline",
        "save_epoch",
        "invalid_output_schema",
        "turn_failed",
        "turn_deadline_cleanup",
        "transport_disconnect",
        "transport_cleanup",
        "large_jsonl",
    ],
)
async def test_generation_api_saves_only_validated_viewer(
    tmp_path: Path, fault: str, monkeypatch, capsys
) -> None:
    from backend.app.main import create_app

    repository_id = uuid4()
    workspace_root = tmp_path / "workspaces"
    repository = workspace_root / "repositories" / str(repository_id)
    repository.mkdir(parents=True)
    await git(repository, "init")
    await git(repository, "config", "user.email", "test@example.com")
    await git(repository, "config", "user.name", "Test")
    (repository / "main.py").write_text("print('fixture')\n")
    await git(repository, "add", "main.py")
    await git(repository, "commit", "-m", "fixture")
    commit = await git(repository, "rev-parse", "HEAD")
    document = {
        "schema_version": "1.0",
        "title": "Fixture Viewer",
        "summary": "Fixture repository viewer.",
        "sections": [
            {
                "id": "overview",
                "heading": "Overview",
                "summary": None,
                "blocks": [
                    {
                        "id": "description",
                        "type": "paragraph",
                        "title": None,
                        "source_reference_ids": ["source-main"],
                        "text": "The fixture prints one line.",
                    }
                ],
            }
        ],
        "source_references": [
            {
                "id": "source-main",
                "path": "main.py",
                "start_line": 1,
                "end_line": 1,
                "description": "Fixture source",
            }
        ],
        "limitations": [],
    }
    codex = StructuredCodex(document if fault != "repair_change" else {})
    codex.fault = fault
    if fault == "baseline_disconnected":
        codex.connected = False
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'generation.db'}"
    engine = create_async_engine(database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with sessions() as session:
        session.add(
            RepositoryModel(
                id=repository_id,
                owner="example",
                name="repo",
                canonical_github_url="https://github.com/example/repo",
                workspace_key=str(repository_id),
                default_branch="main",
                latest_commit_sha=commit,
                status="ready",
                last_synced_at=now,
                last_error_code=None,
                last_error_message=None,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    await engine.dispose()
    settings = Settings(
        database_url=database_url,
        workspace_root=workspace_root,
        test_chat_workspace=tmp_path,
        generation_enabled=True,
        generation_timeout_seconds=0.1 if fault.startswith("turn_deadline") else 900,
    )
    if fault == "large_jsonl":
        import os
        import sys
        from unittest.mock import AsyncMock

        from backend.app.codex import CodexAppServer

        fake = Path(__file__).parents[1] / "fixtures" / "fake_app_server.py"
        settings.codex_executable = str(fake)
        monkeypatch.setenv(
            "PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
        )
        codex = CodexAppServer(settings)
        # Only CLI contract discovery is fake; framing, RPC, preflight and Job are real.
        monkeypatch.setattr(codex, "ensure_generation_contract", AsyncMock())
    app = create_app(settings, codex)  # type: ignore[arg-type]
    if fault == "database_encoding":
        from backend.app.generation.store import GenerationDatabaseEncodingError, GenerationStore

        async def reject_encoding(self):
            raise GenerationDatabaseEncodingError("generation_database_requires_utf8")

        monkeypatch.setattr(GenerationStore, "require_utf8", reject_encoding)
    async with app.router.lifespan_context(app):
        # Match PostgreSQL's FK enforcement instead of relying on SQLite defaults.
        event.listen(
            app.state.database.engine.sync_engine,
            "connect",
            lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"),
        )
        async with app.state.database.engine.connect() as connection:
            await connection.execute(text("PRAGMA foreign_keys=ON"))
        if fault == "save_database_error":
            from sqlalchemy.exc import DBAPIError

            class DriverFailure(Exception):
                sqlstate = "22P05"

            async def fail_save(*args, **kwargs):
                raise DBAPIError(
                    "never-log-sensitive-statement",
                    {"value": "never-log-sensitive-value"},
                    DriverFailure(),
                )

            app.state.generation_store.save_viewer = fail_save
        if fault == "save_epoch":
            original_save = app.state.generation_store.save_viewer

            async def save_with_changed_epoch(*args, **kwargs):
                codex.security_epoch += 1
                return await original_save(*args, **kwargs)

            app.state.generation_store.save_viewer = save_with_changed_epoch
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            payload = {
                "request": "Explain the fixture",
                "document_type": "functional_spec",
                "detail_level": "standard",
                "target_audience": "engineer",
                "theme_slug": "technical-light",
                "density": "comfortable",
                "additional_instruction": None,
            }
            created = await client.post(
                f"/api/repositories/{repository_id}/viewers",
                headers={"Idempotency-Key": "a" * 32},
                json=payload,
            )
            if fault.startswith("baseline") or fault == "database_encoding":
                assert created.status_code == 503
                expected_code = (
                    "CODEX_UNAVAILABLE"
                    if fault == "baseline_disconnected"
                    else "DATABASE_ENCODING_UNSUPPORTED"
                    if fault == "database_encoding"
                    else "CODEX_SANDBOX_UNSUPPORTED"
                )
                assert created.json()["code"] == expected_code
                assert created.json()["retryable"] is (fault == "baseline_disconnected")
                assert created.json()["trace_id"]
                assert not any(method == "turn/start" for method, _ in codex.calls)
                if fault == "database_encoding":
                    assert (
                        await app.state.generation_store.get_idempotent_job(repository_id, "a" * 32)
                        is None
                    )
                return
            assert created.status_code == 202
            job_id = created.json()["id"]
            for _ in range(100):
                detail = await client.get(f"/api/generation-jobs/{job_id}")
                if detail.json()["status"] not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.02)
            await asyncio.gather(*list(app.state.generation_service.runner.tasks.values()))
            if fault in {"commentary", "null_phase", "final_without_delta", "repair_success"}:
                assert detail.json()["status"] == "completed", detail.json()
                assert codex.turn_count == (2 if fault == "repair_success" else 1)
                viewer = await client.get(f"/api/viewers/{detail.json()['viewer_id']}")
                assert viewer.json()["content_json"] == document
                return
            if fault == "large_jsonl":
                assert detail.json()["status"] == "completed", detail.json()
                viewer_id = detail.json()["viewer_id"]
                saved = await client.get(f"/api/viewers/{viewer_id}")
                assert saved.status_code == 200
                content = saved.json()["content_json"]
                assert len(json.dumps(content, ensure_ascii=False).encode()) > 65_536
                assert len(content["sections"][0]["blocks"]) == 12
                assert saved.json()["content_revision"] == 1
                # Leaving/reopening Job HTTP reads does not resubmit or cancel it.
                for _ in range(3):
                    reopened = await client.get(f"/api/generation-jobs/{job_id}")
                    assert reopened.json()["viewer_id"] == viewer_id
                    assert reopened.json()["status"] == "completed"
                assert (
                    len(
                        (await client.get(f"/api/repositories/{repository_id}/viewers")).json()[
                            "items"
                        ]
                    )
                    == 1
                )
                assert codex.connected
                assert not await git(
                    repository, "for-each-ref", "--format=%(refname)", "refs/repospec/generation/"
                )
                return
            if fault != "none":
                assert detail.json()["status"] == "failed", detail.json()
                error = detail.json()["error"]
                expected = {
                    "disconnect": "CODEX_UNAVAILABLE",
                    "turn_timeout": "CODEX_TIMEOUT",
                    "turn_deadline": "CODEX_TIMEOUT",
                    "save_database_error": "GENERATION_FAILED",
                    "invalid_output_schema": "CODEX_OUTPUT_SCHEMA_INVALID",
                    "turn_failed": "CODEX_TURN_FAILED",
                    "turn_deadline_cleanup": "CODEX_TIMEOUT",
                    "transport_disconnect": "CODEX_UNAVAILABLE",
                    "transport_cleanup": "CODEX_UNAVAILABLE",
                    "ambiguous_final": "DOCUMENT_SCHEMA_INVALID",
                    "ambiguous_null": "DOCUMENT_SCHEMA_INVALID",
                }
                assert error["code"] == expected.get(fault, "CODEX_SANDBOX_UNSUPPORTED"), (
                    detail.json()
                )
                assert error["trace_id"] == job_id
                viewers = await client.get(f"/api/repositories/{repository_id}/viewers")
                assert viewers.json()["items"] == []
                output = capsys.readouterr().out
                records = [json.loads(line) for line in output.splitlines()]
                terminal = next(
                    row
                    for row in records
                    if row["event"] == "generation.job"
                    and row["outcome"] == "failed"
                    and row.get("job_id") == job_id
                )
                assert terminal["operation_id"] == job_id
                assert terminal["error_code"] == error["code"]
                assert terminal["trace_id"] == created.headers["X-Trace-ID"]
                assert "never-log-sensitive" not in output
                assert "/private/secret" not in output
                if fault == "save_database_error":
                    assert any(row.get("stage") == "saving_viewer" for row in records)
                    assert any(row.get("sqlstate") == "22P05" for row in records)
                    assert "never-log-sensitive" not in output
                if fault in {"invalid_output_schema", "turn_failed"}:
                    assert error["retryable"] is (fault == "turn_failed")
                    assert any(row.get("job_id") == job_id for row in records)
                    assert any(row.get("operation_id") == job_id for row in records)
                    assert any(row.get("classification") == fault for row in records)
                    events = await app.state.generation_service.runner.event_buffer(
                        UUID(job_id)
                    ).wait_after(0, 0)
                    published = json.dumps([event.payload for event in events])
                    assert "never-log-sensitive" not in output + detail.text + published
                    assert "/private/secret" not in output + detail.text + published
                    assert codex.turn_count == 1
                    assert not await git(
                        repository, "for-each-ref", "--format=%(refname)", "refs/repospec/"
                    )
                if fault in {"turn_deadline_cleanup", "transport_cleanup"}:
                    assert error["retryable"] is False
                    assert "Backendを再起動" in error["message"]
                    assert any(
                        row.get("classification") == "ProcessCleanupError" for row in records
                    )
                    assert "never-log-sensitive" not in output + detail.text
                if fault == "transport_disconnect":
                    assert error["retryable"] is True
                if fault in {"config_timeout", "disconnect", "thread_missing", "thread_timeout"}:
                    assert codex.turn_count == 0
                if fault == "repair_change":
                    assert codex.turn_count == 1
                if fault in {"ambiguous_final", "ambiguous_null"}:
                    assert codex.turn_count == 2
                    assert any(
                        row.get("stage") == "initial"
                        and row.get("classification") == "unusable_output"
                        for row in records
                    )
                    assert any(
                        row.get("stage") == "repair"
                        and row.get("classification") == "unusable_output"
                        for row in records
                    )
                    assert not await git(
                        repository, "for-each-ref", "--format=%(refname)", "refs/repospec/"
                    )
                if fault in {"thread_timeout", "turn_timeout", "turn_deadline"}:
                    assert codex.discard_count >= 1
                return
            assert detail.json()["status"] == "completed", detail.json()
            viewer_id = detail.json()["viewer_id"]
            viewer = await client.get(f"/api/viewers/{viewer_id}")
            assert viewer.status_code == 200
            assert viewer.json()["content_json"]["title"] == "Fixture Viewer"
            assert "data-source-reference-id" in viewer.json()["sanitized_html"]
            assert codex.thread_params is not None
            assert "sandboxPolicy" not in codex.thread_params
            profile = codex.thread_params["config"]
            assert profile["web_search"] == "disabled"  # type: ignore[index]
            assert profile["mcp_servers"]["external"]["enabled"] is False  # type: ignore[index]
            assert codex.turn_params is not None
            assert "disabledPluginIds" not in codex.turn_params
            assert "outputSchema" in codex.turn_params

            same = await client.post(
                f"/api/repositories/{repository_id}/viewers",
                headers={"Idempotency-Key": "a" * 32},
                json=payload,
            )
            assert same.json()["id"] == job_id

            before_html = viewer.json()["sanitized_html"]
            appearance = await client.patch(
                f"/api/viewers/{viewer_id}/appearance",
                json={"theme_slug": "editorial", "density": "compact"},
            )
            assert appearance.status_code == 200
            updated = await client.get(f"/api/viewers/{viewer_id}")
            assert updated.json()["sanitized_html"] == before_html
            assert updated.json()["theme_slug"] == "editorial"
            assert updated.json()["content_revision"] == 1

            assert updated.json()["freshness"] == "current"
            codex.fault = "cancel_wait"
            cancelled_regeneration = await client.post(
                f"/api/viewers/{viewer_id}/regenerate",
                headers={"Idempotency-Key": "regenerate-cancel"},
            )
            cancel_id = cancelled_regeneration.json()["id"]
            for _ in range(100):
                pending = await app.state.generation_store.get_job(UUID(cancel_id))
                if pending.codex_turn_id:
                    break
                await asyncio.sleep(0.02)
            assert pending.codex_turn_id
            cancelled = await client.post(f"/api/generation-jobs/{cancel_id}/cancel")
            assert cancelled.status_code in {200, 202}
            await asyncio.gather(
                *list(app.state.generation_service.runner.tasks.values()), return_exceptions=True
            )
            terminal = await client.get(f"/api/generation-jobs/{cancel_id}")
            assert terminal.json()["status"] == "cancelled"
            assert terminal.json()["error"] is None
            events = await app.state.generation_service.runner.event_buffer(pending.id).wait_after(
                0, 0
            )
            assert "job.cancelled" in [item.event_type for item in events]
            assert "job.failed" not in [item.event_type for item in events]
            assert codex.discard_count == 0
            preserved = await client.get(f"/api/viewers/{viewer_id}")
            assert preserved.json()["content_revision"] == 1
            assert preserved.json()["sanitized_html"] == before_html
            assert not await git(
                repository, "for-each-ref", "--format=%(refname)", "refs/repospec/generation"
            )

            codex.fault = "reject_permissions"
            regenerated = await client.post(
                f"/api/viewers/{viewer_id}/regenerate",
                headers={"Idempotency-Key": "regenerate-failure"},
            )
            assert regenerated.status_code == 202
            await asyncio.gather(*list(app.state.generation_service.runner.tasks.values()))
            failed_regeneration = await client.get(
                f"/api/generation-jobs/{regenerated.json()['id']}"
            )
            assert failed_regeneration.json()["error"]["code"] == "CODEX_SANDBOX_UNSUPPORTED"
            preserved = await client.get(f"/api/viewers/{viewer_id}")
            assert preserved.json()["content_revision"] == 1
            assert preserved.json()["sanitized_html"] == before_html

            codex.fault = "invalid_output_schema"
            schema_rejected = await client.post(
                f"/api/viewers/{viewer_id}/regenerate",
                headers={"Idempotency-Key": "regenerate-schema-failure"},
            )
            assert schema_rejected.status_code == 202
            await asyncio.gather(*list(app.state.generation_service.runner.tasks.values()))
            rejected_job = await client.get(f"/api/generation-jobs/{schema_rejected.json()['id']}")
            assert rejected_job.json()["error"]["code"] == "CODEX_OUTPUT_SCHEMA_INVALID"
            assert rejected_job.json()["error"]["retryable"] is False
            preserved = await client.get(f"/api/viewers/{viewer_id}")
            assert preserved.json()["content_json"] == viewer.json()["content_json"]
            assert preserved.json()["content_revision"] == 1
            assert preserved.json()["sanitized_html"] == before_html

            in_use = await client.delete(f"/api/repositories/{repository_id}")
            assert in_use.status_code == 409
            assert in_use.json()["code"] == "REPOSITORY_IN_USE"
            deleted_viewer = await client.delete(f"/api/viewers/{viewer_id}")
            assert deleted_viewer.status_code == 204
            deleted_repository = await client.delete(f"/api/repositories/{repository_id}")
            assert deleted_repository.status_code == 204
            deleted_job = await client.get(f"/api/generation-jobs/{job_id}")
            assert deleted_job.status_code == 404


@pytest.mark.asyncio
async def test_generation_is_disabled_by_default(tmp_path: Path, monkeypatch) -> None:
    from backend.app.main import create_app

    monkeypatch.delenv("GENERATION_ENABLED", raising=False)

    database_url = f"sqlite+aiosqlite:///{tmp_path / 'disabled.db'}"
    engine = create_async_engine(database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()
    app = create_app(
        Settings(
            _env_file=None,
            database_url=database_url,
            workspace_root=tmp_path / "ws",
            test_chat_workspace=tmp_path,
        ),
        StructuredCodex({}),  # type: ignore[arg-type]
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/api/repositories/{uuid4()}/viewers",
                headers={"Idempotency-Key": "disabled"},
                json={
                    "request": "x",
                    "document_type": "functional_spec",
                    "detail_level": "standard",
                    "target_audience": "engineer",
                    "theme_slug": "technical-light",
                    "density": "comfortable",
                    "additional_instruction": None,
                },
            )
            assert response.status_code == 503
            assert response.json()["code"] == "GENERATION_DISABLED"
