"""Production Q&A lifecycle on disposable DB/Git with explicit Fake transport."""

import asyncio
import json
import os
import time

import httpx
import pytest
from sqlalchemy import update

from backend.app.conversations.runner import QaRunner
from backend.app.generation.models import ViewerModel
from backend.app.main import create_app
from backend.app.repositories.service import RepositoryBusyError
from backend.tests.fixtures.qa_codex import QaCodex
from backend.tests.integration.test_conversations import qa  # noqa: F401
from backend.tests.integration.test_sources import sources  # noqa: F401


@pytest.fixture
async def runtime(sources):  # noqa: F811
    svc, viewer, repo, path, commit, _, _, source, snapshot, _ = sources
    codex = QaCodex(viewer.content_json["source_references"][0])
    runner = QaRunner(
        codex, svc.store, svc.settings, snapshot, source, svc.operations, asyncio.Semaphore(1)
    )
    svc.execution = runner
    svc.settings.qa_timeout_seconds = 5
    return svc, viewer, repo, path, commit, codex, runner, source


async def run(runtime, mode="normal", key="one"):
    svc, viewer, _, _, _, codex, runner, _ = runtime
    codex.mode = mode
    svc.settings.qa_timeout_seconds = 0.15 if mode in {"ack_only", "stop_unknown"} else 5
    turn, replay = await svc.send(viewer.id, 1, "質問", key)
    task = runner.tasks[turn.id]
    await asyncio.wait_for(asyncio.shield(task), 5)
    return await svc.store.turn(turn.id), runner.events[turn.id]


async def all_events(buffer):
    return await buffer.wait_after(0, 0.001)


@pytest.mark.parametrize("mode", ["normal", "null"])
async def test_completed_fixed_commit_atomic_and_source(runtime, mode):
    svc, viewer, repo, path, commit, codex, runner, source = runtime
    before = (path / "main.py").read_bytes()
    turn, buffer = await run(runtime, mode)
    assert turn.status == "completed", turn.error_code
    rows = (await svc.store.messages([turn.id]))[turn.id]
    assert len(rows) == 2
    assistant = next(m for m in rows if m.role == "assistant")
    assert assistant.id == turn.assistant_message_id
    events = await all_events(buffer)
    assert (
        "".join(e.payload["delta"] for e in events if e.event_type == "message.delta")
        == assistant.content
    )
    assert events[0].payload["status"] == "running"
    assert events[-1].event_type == "turn.completed"
    assert "SECRET" not in json.dumps([e.payload for e in events])
    assert codex.thread_params["ephemeral"] and codex.thread_params["approvalPolicy"] == "never"
    assert codex.turn_params["outputSchema"]["additionalProperties"] is False
    assert not list(runner.snapshots.workspace.snapshots_root.iterdir())
    assert not list(runner.ownership.root.iterdir())
    assert (path / "main.py").read_bytes() == before
    raw = json.loads(await source.read("message", assistant.id, "src-main", None, 0))
    assert raw["commit_sha"] == commit and raw["lines"][0]["text"] == "old first"
    if mode == "null":
        assert sum(e.event_type == "message.delta" for e in events) == 1
    else:
        assert sum(e.event_type == "message.delta" for e in events) > 1
    second, _ = await run(runtime, key="two")
    assert second.status == "completed" and second.conversation_id == turn.conversation_id
    assert len(set(codex.phases)) == 2 and second.codex_thread_id != turn.codex_thread_id
    prompt = codex.turn_params["input"][0]["text"]
    assert (
        assistant.content
        in json.loads(prompt.split("\n", 1)[1])["completed_history"][0]["answer"]["body"]
    )


@pytest.mark.parametrize(
    "mode,code",
    [
        ("bad_ref", "SOURCE_REFERENCE_INVALID"),
        ("excluded_ref", "SOURCE_REFERENCE_INVALID"),
        ("duplicate", "QA_ANSWER_INVALID"),
        ("malformed", "QA_ANSWER_INVALID"),
        ("ambiguous", "QA_ANSWER_INVALID"),
        ("raw_limit", "QA_ANSWER_INVALID"),
        ("incomplete", "QA_ANSWER_INVALID"),
        ("mismatch", "QA_ANSWER_INVALID"),
        ("unknown_tool", "CODEX_SANDBOX_UNSUPPORTED"),
        ("approval", "CODEX_SANDBOX_UNSUPPORTED"),
        ("epoch", "CODEX_SANDBOX_UNSUPPORTED"),
        ("schema_rejected", "CODEX_OUTPUT_SCHEMA_INVALID"),
        ("unsolicited_interrupt", "CODEX_TURN_FAILED"),
        ("disconnect", "CODEX_UNAVAILABLE"),
        ("ack_only", "CODEX_TIMEOUT"),
        ("unsubscribe_failed", "QA_FAILED"),
    ],
)
async def test_failure_never_saves_and_cleans(runtime, mode, code):
    svc, _, _, _, _, codex, runner, _ = runtime
    turn, buffer = await run(runtime, mode)
    assert turn.status == "failed" and turn.error_code == code
    assert len((await svc.store.messages([turn.id]))[turn.id]) == 1
    events = await all_events(buffer)
    assert events[-1].event_type == "turn.failed"
    assert "sensitive-provider-error" not in json.dumps([e.payload for e in events])
    assert not list(runner.snapshots.workspace.snapshots_root.iterdir())
    if mode in {"schema_rejected", "unknown_tool", "approval", "epoch"}:
        assert not turn.error_retryable


async def test_running_cancel_requires_interrupted_terminal(runtime):
    svc, viewer, _, _, _, codex, runner, _ = runtime
    codex.mode = "wait"
    turn, _ = await svc.send(viewer.id, 1, "中止", "cancel")
    task = runner.tasks[turn.id]
    await codex.started.wait()
    await svc.cancel(turn.id)
    await task
    saved = await svc.store.turn(turn.id)
    assert saved.status == "cancelled" and saved.error_code is None
    assert len((await svc.store.messages([turn.id]))[turn.id]) == 1


async def test_unknown_stop_retains_snapshot_and_reservation(runtime):
    svc, viewer, repo, _, _, codex, runner, _ = runtime
    turn, _ = await run(runtime, "stop_unknown")
    assert turn.error_code == "CODEX_TIMEOUT" and not turn.error_retryable
    assert runner.blocked and codex.blocked
    assert runner.snapshots.workspace.snapshot_path(turn.id).is_dir()
    assert (await runner.ownership.recover())["blocked"] == [str(turn.id)]
    with pytest.raises(RepositoryBusyError):
        async with svc.operations.exclusive(repo.id):
            pass
    # Fake has no real process. Explicit test teardown, never an execution stop claim.
    runner.ownership.record(turn.id, "stopped")
    assert (await runner.ownership.recover())["recovered"] == [str(turn.id)]


async def test_queued_cancel_releases_shared_slot_without_model(runtime):
    svc, viewer, repo, _, _, codex, runner, _ = runtime
    await runner.semaphore.acquire()
    turn, _ = await svc.send(viewer.id, 1, "queued", "queued")
    assert turn.status == "queued"
    await svc.cancel(turn.id)
    assert not codex.turn_count and turn.id not in runner.tasks
    runner.semaphore.release()
    assert not svc.operations._tasks
    assert (await svc.store.turn(turn.id)).status == "cancelled"


@pytest.mark.parametrize("race", ["cancel", "revision", "epoch", "database"])
async def test_save_guard_and_transaction_rollback(runtime, race):
    svc, _, _, _, _, codex, runner, _ = runtime
    save = svc.store.save_answer

    async def injected(identity, answer, safety_check):
        if race == "cancel":
            await svc.store.request_cancel(identity)
        elif race == "revision":
            async with svc.store.sessions() as session, session.begin():
                await session.execute(update(ViewerModel).values(content_revision=2))
        elif race == "epoch":
            codex.security_epoch += 1
        elif race == "database":
            count = 0

            def fail_after_flush():
                nonlocal count
                count += 1
                if count == 2:
                    raise RuntimeError("DB failure")

            safety_check = fail_after_flush
        return await save(identity, answer, safety_check)

    svc.store.save_answer = injected
    turn, _ = await run(runtime)
    assert turn.status == "failed"
    assert len((await svc.store.messages([turn.id]))[turn.id]) == 1


async def test_sse_reset_cursor_expiry_and_rest(runtime):
    svc, viewer, _, _, _, _, runner, _ = runtime
    app = create_app(svc.settings)
    app.state.conversation_service = svc
    app.state.qa_runner = runner
    turn, _ = await run(runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fixture"
    ) as client:
        url = f"/api/viewer-turns/{turn.id}/events"
        for value in ["-1", "1.0", "１", "", "nan"]:
            assert (await client.get(url, params={"after": value})).status_code == 422
        assert (await client.get(url, headers={"Last-Event-ID": "-1"})).status_code == 422
        response = await client.get(url)
        assert "event: stream.reset" in response.text and "terminal" in response.text
        assert "id:" not in response.text
        restored = (await client.get(f"/api/viewer-turns/{turn.id}")).json()
        assert restored["status"] == "completed" and restored["assistant_message"]["id"] == str(
            turn.assistant_message_id
        )
        assert "codex_thread_id" not in restored
    runner.expires[turn.id] = time.monotonic() - 1
    assert runner.existing_buffer(turn.id) is None


async def test_startup_recovery_no_resume_or_unverified_delete(runtime):
    svc, viewer, _, _, _, codex, runner, _ = runtime
    await runner.semaphore.acquire()
    turn, _ = await svc.send(viewer.id, 1, "queued", "recover")
    task = runner.tasks[turn.id]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    path = runner.snapshots.workspace.snapshot_path(turn.id)
    path.mkdir()
    runner.ownership.record(turn.id, "running", os.getpgrp())
    report = await runner.recover()
    await svc.store.recover_interrupted()
    await svc.store.mark_recovery_unconfirmed(report["blocked"])
    assert report["blocked"] == [str(turn.id)] and path.exists()
    assert not codex.turn_count and codex.blocked
    assert not (await svc.store.turn(turn.id)).error_retryable
    runner.ownership.record(turn.id, "not_started")
    assert (await runner.ownership.recover())["recovered"] == [str(turn.id)]
    runner.semaphore.release()


async def test_postgres_save_cancel_row_lock_race(runtime):
    svc, viewer, _, _, _, _, runner, _ = runtime
    async with svc.store.sessions() as session:
        if session.bind.dialect.name != "postgresql":
            pytest.skip("PostgreSQL row-lock race")
    from backend.app.conversations.answer import QaAnswer

    await runner.semaphore.acquire()
    turn, _ = await svc.send(viewer.id, 1, "競合", "save-cancel")
    task = runner.tasks[turn.id]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert await svc.store.set_running(turn.id)
    answer = QaAnswer(
        schema_version="1.0", body="検証済み", source_references=[], limitations=["fixture"]
    )
    await asyncio.wait_for(
        asyncio.gather(
            svc.store.save_answer(turn.id, answer, lambda: None), svc.store.request_cancel(turn.id)
        ),
        5,
    )
    saved = await svc.store.turn(turn.id)
    messages = (await svc.store.messages([turn.id]))[turn.id]
    assistants = [m for m in messages if m.role == "assistant"]
    if saved.status == "completed":
        assert len(assistants) == 1 and assistants[0].id == turn.assistant_message_id
    else:
        assert saved.status == "running" and saved.cancel_requested_at and not assistants
        await svc.store.finish(turn.id, "failed", code="QA_INTERRUPTED")
    runner.semaphore.release()


async def test_unconfirmed_git_extraction_retains_root_and_reservation(runtime):
    svc, viewer, repo, _, _, codex, runner, _ = runtime
    from backend.app.codex.process import ProcessCleanupError

    async def interrupted(identity, *args):
        runner.snapshots.workspace.snapshot_path(identity).mkdir()
        raise ProcessCleanupError({"status": "failed"})

    runner.snapshots.create = interrupted
    turn, _ = await run(runtime)
    assert turn.error_code == "QA_SNAPSHOT_UNSUPPORTED" and not turn.error_retryable
    assert not codex.turn_count and runner.blocked
    with pytest.raises(RepositoryBusyError):
        async with svc.operations.exclusive(repo.id):
            pass
    assert (await runner.ownership.recover())["blocked"] == [str(turn.id)]
    # Only a Fake Git operation ran. Explicit teardown of this test-owned fixture.
    runner.ownership.record(turn.id, "stopped")
    assert (await runner.ownership.recover())["recovered"] == [str(turn.id)]


async def test_qa_audit_correlates_after_commit_without_question_or_answer(runtime, capsys):
    from backend.app import audit

    token = audit.trace.set("qa-submit-test")
    try:
        turn, _ = await run(runtime)
    finally:
        audit.trace.reset(token)
    assert turn.status == "completed"
    output = capsys.readouterr()
    raw = output.out + output.err
    assert "SECRET" not in raw and "old first" not in raw and "質問" not in raw
    records = [json.loads(line) for line in output.out.splitlines()]
    decoded = json.dumps(records, ensure_ascii=False)
    assert "質問" not in decoded and "日本語" not in decoded
    assert "SECRET" not in decoded and "old first" not in decoded
    rows = [row for row in records if row["event"] == "qa.turn"]
    assert [row["outcome"] for row in rows] == ["accepted", "completed"]
    for row in rows:
        assert row["trace_id"] == "qa-submit-test"
        assert row["turn_id"] == row["operation_id"] == str(turn.id)
        assert row["conversation_id"] == str(turn.conversation_id)
        assert row["viewer_id"] == str(runtime[1].id)
        assert turn.codex_thread_id not in str(row)
