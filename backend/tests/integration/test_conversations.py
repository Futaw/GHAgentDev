"""SQLite by default; explicit QA_TEST_DATABASE_URL runs on a disposable PG DB."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.app.api.conversation_routes import router
from backend.app.conversations.errors import QaError
from backend.app.conversations.models import ConversationModel, MessageModel, ViewerTurnModel
from backend.app.conversations.service import ConversationService
from backend.app.conversations.store import ConversationStore, canonical_hash
from backend.app.generation.models import ViewerModel
from backend.app.main import create_app
from backend.app.orm import Base
from backend.app.repositories.models import RepositoryModel
from backend.app.repositories.service import RepositoryOperationRunner
from backend.app.settings import Settings


class FakeExecution:
    def __init__(self):
        self.semaphore = asyncio.Semaphore(0)
        self.prepared = 0
        self.executed = []
        self.cancelled = []

    async def prepare(self, viewer):
        self.prepared += 1

    async def execute(self, turn_id):
        self.executed.append(turn_id)

    async def cancel(self, turn):
        self.cancelled.append(turn.id)


@pytest.fixture
async def qa(tmp_path):
    url = os.environ.get("QA_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'qa.db'}"
    if not url.startswith("sqlite"):
        assert make_url(url).database.startswith("repospec_qa_test_"), "disposable DB required"
    engine = create_async_engine(url)
    if engine.dialect.name == "sqlite":
        event.listen(
            engine.sync_engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON")
        )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    repository = RepositoryModel(
        id=uuid4(),
        owner="example",
        name="fixture",
        canonical_github_url="https://github.com/example/fixture",
        workspace_key=str(uuid4()),
        status="ready",
        latest_commit_sha="b" * 40,
        created_at=now,
        updated_at=now,
    )
    viewer = ViewerModel(
        id=uuid4(),
        repository_id=repository.id,
        title="日本語Viewer",
        summary="fixture",
        document_type="technical_guide",
        detail_level="standard",
        target_audience="engineer",
        theme_slug="editorial",
        density="compact",
        content_json={"text": "旧本文"},
        sanitized_html="<p>fixture</p>",
        request="説明してください",
        additional_instruction=None,
        commit_sha="a" * 40,
        renderer_version="fixture",
        content_revision=1,
        created_at=now,
        updated_at=now,
    )
    async with sessions() as session:
        session.add(repository)
        await session.flush()
        session.add(viewer)
        await session.commit()
    operations = RepositoryOperationRunner()
    runtime = FakeExecution()
    store = ConversationStore(sessions)
    settings = Settings(
        _env_file=None,
        database_url=url,
        test_chat_workspace=tmp_path,
        workspace_root=tmp_path / "workspaces",
        qa_enabled=True,
    )
    svc = ConversationService(store, operations, settings, runtime)
    try:
        yield svc, viewer, sessions, engine
    finally:
        await operations.shutdown()
        await engine.dispose()


async def finish(svc, turn, status="cancelled", retryable=True):
    now = datetime.now(UTC)
    async with svc.store.sessions() as session:
        await session.execute(
            update(ViewerTurnModel)
            .where(ViewerTurnModel.id == turn.id)
            .values(
                status=status,
                current_phase="done",
                completed_at=now,
                error_code="QA_FAILED" if status == "failed" else None,
                error_message="固定の説明" if status == "failed" else None,
                error_retryable=retryable if status == "failed" else None,
            )
        )
        if status == "completed":
            session.add(
                MessageModel(
                    id=turn.assistant_message_id,
                    turn_id=turn.id,
                    role="assistant",
                    content="確定回答",
                    answer_json={
                        "body": "確定回答",
                        "source_references": [],
                        "limitations": ["fixture"],
                    },
                    created_at=now,
                )
            )
        await session.commit()
    # Finish the gate-waiting Fake task, keeping RepositoryOperationRunner real.
    svc.execution.semaphore.release()
    await asyncio.gather(*list(svc.operations._tasks.values()))


async def test_context_reuse_revision_and_idempotency(qa):
    svc, viewer, sessions, _ = qa
    first, replay = await svc.send(viewer.id, 1, "  日本語の質問  ", "first")
    assert not replay and first.turn_number == 1
    conversation = await svc.store.conversation(first.conversation_id)
    assert conversation.commit_sha == "a" * 40  # HEAD is B; Viewer context stays A.
    assert conversation.context_hash == canonical_hash(conversation.context_json)
    assert set(conversation.context_json) == {
        "title",
        "request",
        "additional_instruction",
        "document_type",
        "detail_level",
        "target_audience",
        "content_json",
    }
    assert await svc.store.question(first.id) == "日本語の質問"
    await finish(svc, first, "completed")
    second, _ = await svc.send(viewer.id, 1, "追加質問", "second")
    assert second.conversation_id == first.conversation_id and second.turn_number == 2
    await finish(svc, second)
    async with sessions() as session:
        await session.execute(
            update(ViewerModel)
            .where(ViewerModel.id == viewer.id)
            .values(content_revision=2, content_json={"text": "新本文"}, commit_sha="b" * 40)
        )
        await session.commit()
    svc.settings.qa_enabled = False
    original, replay = await svc.send(viewer.id, 1, "日本語の質問", "first")
    assert replay and original.id == first.id
    with pytest.raises(QaError, match="使用済み"):
        await svc.send(viewer.id, 1, "別内容", "first")
    with pytest.raises(QaError) as caught:
        await svc.send(viewer.id, 1, "旧版の新規質問", "other")
    assert caught.value.code == "VIEWER_CHANGED"
    svc.settings.qa_enabled = True
    third, _ = await svc.send(viewer.id, 2, "新版", "first")
    assert third.conversation_id != first.conversation_id and third.turn_number == 1
    assert (await svc.store.conversation(first.conversation_id)).context_json["content_json"] == {
        "text": "旧本文"
    }
    assert len(await svc.store.messages([first.id])) == 1


async def test_disabled_even_when_flag_true_without_runtime_and_no_side_effects(qa):
    svc, viewer, sessions, _ = qa
    for flag, runtime in [(False, svc.execution), (True, None)]:
        svc.settings.qa_enabled, svc.execution = flag, runtime
        with pytest.raises(QaError) as caught:
            await svc.send(viewer.id, 1, "質問", str(uuid4()))
        assert caught.value.code == "QA_DISABLED"
    async with sessions() as session:
        for model in [ConversationModel, ViewerTurnModel, MessageModel]:
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_cancel_retry_terminal_stability_and_recovery(qa):
    svc, viewer, sessions, _ = qa
    first, _ = await svc.send(viewer.id, 1, "質問", "one")
    cancelled = await svc.cancel(first.id)
    assert cancelled.status == "cancelled" and cancelled.current_phase == "done"
    at = cancelled.cancel_requested_at
    assert (await svc.cancel(first.id)).cancel_requested_at.replace(tzinfo=UTC) == at.replace(
        tzinfo=UTC
    )
    await finish(svc, first)
    second, replay = await svc.retry(first.id, "retry")
    assert not replay and second.retry_of_turn_id == first.id
    assert second.conversation_id == first.conversation_id and second.turn_number == 2
    assert await svc.store.question(second.id) == "質問"
    assert (await svc.retry(first.id, "retry"))[1]
    async with sessions() as session:
        await session.execute(
            update(ViewerTurnModel)
            .where(ViewerTurnModel.id == second.id)
            .values(
                status="running",
                current_phase="answering",
                started_at=datetime.now(UTC),
                codex_thread_id="private-thread",
                codex_turn_id="private-turn",
            )
        )
        await session.commit()
    running = await svc.cancel(second.id)
    assert running.status == "running" and svc.execution.cancelled == [second.id]
    assert await svc.store.recover_interrupted() == 1
    assert await svc.store.recover_interrupted() == 0
    recovered = await svc.store.turn(second.id)
    assert recovered.status == "failed" and recovered.error_code == "QA_INTERRUPTED"
    assert (await svc.store.messages([second.id]))[second.id][0].role == "user"
    await finish(svc, second, "failed", retryable=False)
    with pytest.raises(QaError) as caught:
        await svc.retry(second.id, "forbidden")
    assert caught.value.code == "QA_RETRY_NOT_ALLOWED"


async def test_history_pagination_pairs_active_and_ownership(qa):
    svc, viewer, sessions, _ = qa
    turns = []
    for number in range(4):
        turn, _ = await svc.send(viewer.id, 1, f"質問{number}", str(number))
        turns.append(turn)
        if number < 3:
            await finish(svc, turn, "completed")
    _, conv, rows, active, cursor = await svc.store.history(viewer.id, None, 3, 1)
    assert [r.turn_number for r in rows] == [2] and cursor == 2
    assert active.id == turns[-1].id
    messages = await svc.store.messages([r.id for r in rows])
    assert {m.role for m in messages[rows[0].id]} == {"user", "assistant"}
    _, _, older, _, cursor = await svc.store.history(viewer.id, conv.id, cursor, 20)
    assert [r.turn_number for r in older] == [1] and cursor is None
    other = ViewerModel(
        id=uuid4(),
        **{
            c.name: getattr(viewer, c.name) for c in ViewerModel.__table__.columns if c.name != "id"
        },
    )
    async with sessions() as session:
        session.add(other)
        await session.commit()
    with pytest.raises(QaError) as caught:
        await svc.store.history(other.id, conv.id, None, 20)
    assert caught.value.code == "CONVERSATION_NOT_FOUND"
    assert (await svc.store.history(other.id, None, None, 20))[1] is None


async def test_schedule_failure_and_readiness_failure_do_not_leave_active(qa, monkeypatch):
    svc, viewer, sessions, _ = qa

    async def fail_prepare(viewer):
        raise RuntimeError("fixture preflight failure")

    monkeypatch.setattr(svc.execution, "prepare", fail_prepare)
    with pytest.raises(RuntimeError):
        await svc.send(viewer.id, 1, "質問", "prepare")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ViewerTurnModel)) == 0

    async def ready(viewer):
        pass

    monkeypatch.setattr(svc.execution, "prepare", ready)

    def fail_schedule(*args, **kwargs):
        raise RuntimeError("fixture schedule failure")

    monkeypatch.setattr(svc.operations, "schedule", fail_schedule)
    turn, _ = await svc.send(viewer.id, 1, "質問", "schedule")
    assert turn.status == "failed" and turn.error_code == "QA_INTERRUPTED"
    assert (await svc.send(viewer.id, 1, "質問", "schedule"))[0].id == turn.id


async def test_partial_index_checks_cascade_and_repository_restrict(qa):
    svc, viewer, sessions, _ = qa
    first, _ = await svc.send(viewer.id, 1, "質問", "one")
    async with sessions() as session:
        clone = ViewerTurnModel(
            **{c.name: getattr(first, c.name) for c in ViewerTurnModel.__table__.columns}
        )
        clone.id, clone.assistant_message_id, clone.idempotency_key, clone.turn_number = (
            uuid4(),
            uuid4(),
            "two",
            2,
        )
        session.add(clone)
        with pytest.raises(IntegrityError):
            await session.commit()
    async with sessions() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                delete(RepositoryModel).where(RepositoryModel.id == viewer.repository_id)
            )
            await session.commit()
    await finish(svc, first)
    retried, _ = await svc.retry(first.id, "retry")
    await finish(svc, retried)
    async with sessions() as session:
        await session.execute(delete(ViewerTurnModel).where(ViewerTurnModel.id == first.id))
        await session.commit()
        assert (await session.get(ViewerTurnModel, retried.id)).retry_of_turn_id is None
        await session.execute(delete(ViewerModel).where(ViewerModel.id == viewer.id))
        await session.commit()
        for model in [ConversationModel, ViewerTurnModel, MessageModel]:
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert await session.get(RepositoryModel, viewer.repository_id)


async def test_postgres_concurrent_reservation_same_and_different_keys(qa):
    svc, viewer, _, engine = qa
    if engine.dialect.name != "postgresql":
        pytest.skip("real PostgreSQL row locks require explicit disposable DB")

    async def reserve(key):
        return await svc.store.reserve(viewer.id, 1, viewer.commit_sha, key, "a" * 64, "質問")

    result = await asyncio.gather(reserve("one"), reserve("one"))
    assert result[0][0].id == result[1][0].id
    assert sorted(r[1] for r in result) == [False, True]
    await svc.store.request_cancel(result[0][0].id)
    result = await asyncio.gather(reserve("two"), reserve("three"), return_exceptions=True)
    assert sum(isinstance(r, QaError) and r.code == "REPOSITORY_BUSY" for r in result) == 1


async def test_api_disabled_history_validation_and_private_fields(qa):
    svc, viewer, _, _ = qa
    # create_app supplies the real exception handlers. No lifespan/Codex/normal DB startup.
    app = create_app(svc.settings)
    app.state.conversation_service = ConversationService(svc.store, svc.operations, svc.settings)
    assert router.routes
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        prefix = f"/api/viewers/{viewer.id}"
        assert (await client.get(prefix + "/messages")).json()["conversation"] is None
        response = await client.post(
            prefix + "/messages",
            json={"content": "質問", "expected_viewer_revision": 1},
            headers={"Idempotency-Key": "one"},
        )
        assert response.status_code == 503 and response.json()["code"] == "QA_DISABLED"
        for body in [
            {"content": " ", "expected_viewer_revision": 1},
            {"content": "質問", "expected_viewer_revision": 1, "cwd": "secret"},
        ]:
            assert (
                await client.post(
                    prefix + "/messages", json=body, headers={"Idempotency-Key": "one"}
                )
            ).status_code == 422
        for query in ["limit=0", "limit=51", "before_turn_number=0"]:
            assert (await client.get(prefix + "/messages?" + query)).status_code == 422
        first, _ = await svc.send(viewer.id, 1, "質問", "one")
        replay = await client.post(
            prefix + "/messages",
            json={"content": "質問", "expected_viewer_revision": 1},
            headers={"Idempotency-Key": "one"},
        )
        assert replay.status_code == 200 and replay.json()["id"] == str(first.id)
        for path in [prefix + "/messages", f"/api/viewer-turns/{first.id}"]:
            response = await client.get(path)
            assert response.status_code == 200
            for secret in [
                "context_json",
                "context_hash",
                "request_hash",
                "codex_thread_id",
                "codex_turn_id",
                "answer_json",
                "assistant_message_id",
            ]:
                assert secret not in response.text
        assert (
            await client.post(f"/api/viewer-turns/{first.id}/cancel", json={"unknown": True})
        ).status_code == 422
        assert (await client.post(f"/api/viewer-turns/{first.id}/cancel")).json()[
            "status"
        ] == "cancelled"


@pytest.mark.parametrize(
    "values",
    [
        {"status": "invalid"},
        {"current_phase": "invalid"},
        {"status": "completed"},
        {"status": "failed", "current_phase": "done", "completed_at": datetime.now(UTC)},
        {"turn_number": 0},
        {"history_truncated_pairs": -1},
    ],
)
async def test_database_rejects_inconsistent_turn_state(qa, values):
    svc, viewer, sessions, _ = qa
    turn, _ = await svc.send(viewer.id, 1, "質問", "one")
    async with sessions() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                update(ViewerTurnModel).where(ViewerTurnModel.id == turn.id).values(**values)
            )
            await session.commit()


async def test_same_commit_new_revision_and_conversation_cursor(qa):
    svc, viewer, sessions, _ = qa
    first, _ = await svc.send(viewer.id, 1, "質問", "one")
    await finish(svc, first)
    async with sessions() as session:
        await session.execute(
            update(ViewerModel).where(ViewerModel.id == viewer.id).values(content_revision=2)
        )
        await session.commit()
    second, _ = await svc.send(viewer.id, 2, "質問", "one")
    assert first.conversation_id != second.conversation_id
    _, rows, cursor = await svc.store.list_conversations(viewer.id, None, 1)
    assert [row.viewer_revision for row in rows] == [2] and cursor == 2
    _, rows, cursor = await svc.store.list_conversations(viewer.id, cursor, 1)
    assert [row.viewer_revision for row in rows] == [1] and cursor is None
    assert rows[0].commit_sha == viewer.commit_sha
    with pytest.raises(QaError) as caught:
        await svc.retry(first.id, "old-retry")
    assert caught.value.code == "QA_RETRY_NOT_ALLOWED"


async def test_api_acceptance_with_fake_adapter_and_unknown_ids(qa):
    svc, viewer, _, _ = qa
    app = create_app(svc.settings)
    app.state.conversation_service = svc
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        url = f"/api/viewers/{viewer.id}/messages"
        response = await client.post(
            url,
            json={"expected_viewer_revision": 1, "content": "  質問  "},
            headers={"Idempotency-Key": "one"},
        )
        assert response.status_code == 202
        identity = response.json()["id"]
        assert response.headers["Location"] == f"/api/viewer-turns/{identity}"
        assert response.json()["user_message"]["content"] == "質問"
        assert response.json()["assistant_message"] is None
        response = await client.post(
            url,
            json={"expected_viewer_revision": 1, "content": "質問"},
            headers={"Idempotency-Key": "one"},
        )
        assert response.status_code == 200 and response.json()["id"] == identity
        assert (
            await client.post(
                url,
                json={"expected_viewer_revision": 1, "content": "別の質問"},
                headers={"Idempotency-Key": "one"},
            )
        ).json()["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert (await client.get(f"/api/viewer-turns/{uuid4()}")).json()[
            "code"
        ] == "VIEWER_TURN_NOT_FOUND"
        assert (await client.get(f"/api/viewers/{uuid4()}/messages")).json()[
            "code"
        ] == "VIEWER_NOT_FOUND"


async def test_reservation_rechecks_repository_and_active_generation(qa):
    from backend.app.generation.models import GenerationOperation
    from backend.app.generation.service import GenerationService

    svc, viewer, sessions, _ = qa
    async with sessions() as session:
        await session.execute(
            update(RepositoryModel)
            .where(RepositoryModel.id == viewer.repository_id)
            .values(status="syncing")
        )
        await session.commit()
    with pytest.raises(QaError) as caught:
        await svc.send(viewer.id, 1, "質問", "sync")
    assert caught.value.code == "REPOSITORY_BUSY"
    async with sessions() as session:
        await session.execute(
            update(RepositoryModel)
            .where(RepositoryModel.id == viewer.repository_id)
            .values(status="ready")
        )
        job = GenerationService._new_job(
            viewer.repository_id,
            "job",
            "a" * 64,
            {
                "request": "fixture",
                "additional_instruction": None,
                "document_type": "technical_guide",
                "detail_level": "standard",
                "target_audience": "engineer",
                "theme_slug": "editorial",
                "density": "compact",
            },
            commit_sha="b" * 40,
            operation=GenerationOperation.CREATE,
        )
        session.add(job)
        await session.commit()
    with pytest.raises(QaError) as caught:
        await svc.send(viewer.id, 1, "質問", "generation")
    assert caught.value.code == "REPOSITORY_BUSY"
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ConversationModel)) == 0


async def test_app_startup_recovers_active_turn_without_codex_resume(qa):
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, _, _ = qa
    turn, _ = await svc.send(viewer.id, 1, "質問", "one")
    await svc.operations.shutdown()
    codex = StructuredCodex({})
    app = create_app(svc.settings, codex)
    async with app.router.lifespan_context(app):
        recovered = await app.state.conversation_service.store.turn(turn.id)
        assert recovered.status == "failed" and recovered.error_code == "QA_INTERRUPTED"
        assert recovered.error_retryable is True
        assert recovered.codex_thread_id is None and recovered.codex_turn_id is None


@pytest.mark.parametrize(
    "content,valid",
    [
        (" 日本語 ", True),
        ("  " + "a" * 8000 + "  ", True),
        ("😀" * 8000, True),
        ("a" * 8001, False),
        ("", False),
        (" \n ", False),
        (123, False),
        (None, False),
    ],
)
def test_question_input_limits_after_trimming(content, valid):
    from pydantic import ValidationError

    from backend.app.api.conversation_schemas import QuestionRequest

    if valid:
        question = QuestionRequest(expected_viewer_revision=1, content=content)
        assert question.content == content.strip()
    else:
        with pytest.raises(ValidationError):
            QuestionRequest(expected_viewer_revision=1, content=content)
