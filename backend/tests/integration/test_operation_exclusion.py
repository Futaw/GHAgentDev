import asyncio

import pytest

from backend.app.conversations.errors import QaError
from backend.app.generation.models import GenerationOperation
from backend.app.generation.service import GenerationService
from backend.app.generation.store import GenerationReservationError, GenerationStore
from backend.app.repositories.models import RepositoryStatus
from backend.app.repositories.store import RepositoryStore
from backend.tests.integration.test_conversations import qa  # noqa: F401


def generation_job(viewer, key="generation"):
    return GenerationService._new_job(
        viewer.repository_id,
        key,
        "a" * 64,
        dict(
            request="fixture",
            additional_instruction=None,
            document_type="technical_guide",
            detail_level="standard",
            target_audience="engineer",
            theme_slug="editorial",
            density="compact",
        ),
        commit_sha=viewer.commit_sha,
        operation=GenerationOperation.CREATE,
    )


@pytest.mark.parametrize("active", ["qa", "generation", "sync"])
async def test_every_active_kind_blocks_other_admissions_and_deletion(qa, active):  # noqa: F811
    svc, viewer, sessions, _ = qa
    generations = GenerationStore(sessions)
    repositories = RepositoryStore(sessions)
    if active == "qa":
        await svc.store.reserve(viewer.id, 1, viewer.commit_sha, "active", "a" * 64, "質問")
    elif active == "generation":
        await generations.create_job(generation_job(viewer, "active"))
    else:
        assert await repositories.begin_operation(
            viewer.repository_id, {RepositoryStatus.READY}, RepositoryStatus.SYNCING
        )
    with pytest.raises(QaError) as caught:
        await svc.store.reserve(viewer.id, 1, viewer.commit_sha, "new", "b" * 64, "追加質問")
    assert caught.value.code == "REPOSITORY_BUSY"
    with pytest.raises(GenerationReservationError):
        await generations.create_job(generation_job(viewer, "new"))
    assert (
        await repositories.begin_operation(
            viewer.repository_id, {RepositoryStatus.READY}, RepositoryStatus.SYNCING
        )
        is None
    )
    _, conflict = await repositories.prepare_delete(viewer.repository_id)
    assert conflict == "busy"
    with pytest.raises(GenerationReservationError):
        await generations.delete_viewer(viewer.id)


@pytest.mark.parametrize("pair", [("qa", "generation"), ("qa", "sync"), ("generation", "sync")])
async def test_postgres_cross_feature_admission_race(qa, pair):  # noqa: F811
    svc, viewer, sessions, engine = qa
    if engine.dialect.name != "postgresql":
        pytest.skip("requires explicit disposable PostgreSQL")

    async def admit(kind):
        if kind == "qa":
            return await svc.store.reserve(viewer.id, 1, viewer.commit_sha, "one", "a" * 64, "質問")
        if kind == "generation":
            return await GenerationStore(sessions).create_job(generation_job(viewer))
        return await RepositoryStore(sessions).begin_operation(
            viewer.repository_id, {RepositoryStatus.READY}, RepositoryStatus.SYNCING
        )

    results = await asyncio.gather(*(admit(kind) for kind in pair), return_exceptions=True)
    successful = [
        result for result in results if result is not None and not isinstance(result, Exception)
    ]
    assert len(successful) == 1


async def test_cleanup_lock_blocks_new_admission_without_overwriting_terminal(qa):  # noqa: F811
    from backend.app.repositories.service import RepositoryBusyError

    svc, viewer, _, _ = qa
    async with svc.operations.exclusive(viewer.repository_id):
        with pytest.raises(RepositoryBusyError):
            await svc.send(viewer.id, 1, "質問", "cleanup-window")
        assert svc.execution.prepared == 0


@pytest.mark.parametrize("actor", ["qa", "regenerate"])
async def test_postgres_viewer_delete_races_with_admission(qa, actor):  # noqa: F811
    svc, viewer, sessions, engine = qa
    if engine.dialect.name != "postgresql":
        pytest.skip("requires explicit disposable PostgreSQL")

    async def admit():
        if actor == "qa":
            return await svc.store.reserve(viewer.id, 1, viewer.commit_sha, "one", "a" * 64, "質問")
        job = generation_job(viewer)
        job.operation = "regenerate"
        job.viewer_id, job.base_viewer_revision = viewer.id, 1
        return await GenerationStore(sessions).create_job(job)

    results = await asyncio.gather(
        admit(), GenerationStore(sessions).delete_viewer(viewer.id), return_exceptions=True
    )
    assert (
        sum(
            result is not None and result is not False and not isinstance(result, Exception)
            for result in results
        )
        == 1
    )
