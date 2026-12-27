"""Git/Source/ref integration; optional disposable PostgreSQL via the P3-01 fixture."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import update

from backend.app.conversations.models import MessageModel
from backend.app.generation.models import ViewerModel
from backend.app.main import create_app
from backend.app.repositories.models import RepositoryModel
from backend.app.repositories.workspace import WorkspaceResolver
from backend.app.sources.errors import SourceError
from backend.app.sources.service import SourceService
from backend.app.sources.snapshot import SnapshotService
from backend.app.sources.store import SourceStore
from backend.app.viewers.git_refs import ViewerGitRefs, viewer_revision_ref
from backend.tests.integration.test_conversations import finish, qa  # noqa: F401
from backend.tests.integration.test_phase3_snapshot_spike import fixture_git


@pytest.fixture
async def sources(qa):  # noqa: F811
    svc, viewer, sessions, engine = qa
    workspace = WorkspaceResolver(svc.settings.workspace_root)
    workspace.prepare()
    async with sessions() as session:
        repository = await session.get(RepositoryModel, viewer.repository_id)
    path = workspace.repository_path(repository.workspace_key)
    path.mkdir()
    fixture_git(path, "init")
    (path / "main.py").write_bytes(
        b"old first\r\nold second\r\n" + b"".join(f"line {n}\n".encode() for n in range(3, 621))
    )
    (path / "executable.sh").write_text("echo data\n")
    (path / "executable.sh").chmod(0o755)
    (path / "link").symlink_to("main.py")
    (path / "binary").write_bytes(b"a\0b")
    (path / "nonutf8").write_bytes(b"\xff")
    (path / "lfs").write_text("version https://git-lfs.github.com/spec/v1\n")
    (path / "unicode.txt").write_bytes("日本語\u2028継続\r文字\n最終\r".encode())
    (path / "empty").write_bytes(b"")
    (path / "literal%2F.txt").write_text("literal percent path\n")
    fixture_git(path, "add", ".")
    fixture_git(path, "commit", "-m", "A")
    commit_a = fixture_git(path, "rev-parse", "HEAD").decode().strip()
    refs = ViewerGitRefs()
    await refs.create(str(path), viewer_revision_ref(viewer.id, 1), commit_a)
    (path / "main.py").write_text("new first\nnew second\n")
    fixture_git(path, "add", "main.py")
    tree = fixture_git(path, "write-tree").decode().strip()
    commit_b = fixture_git(path, "commit-tree", tree, "-m", "unrelated B").decode().strip()
    fixture_git(path, "update-ref", "HEAD", commit_b)
    reference = dict(id="src-main", path="main.py", start_line=1, end_line=2, description="fixture")
    async with sessions() as session:
        await session.execute(
            update(ViewerModel)
            .where(ViewerModel.id == viewer.id)
            .values(commit_sha=commit_a, content_json={"source_references": [reference]})
        )
        await session.execute(
            update(RepositoryModel)
            .where(RepositoryModel.id == repository.id)
            .values(latest_commit_sha=commit_b)
        )
        await session.commit()
    viewer.commit_sha = commit_a
    viewer.content_json = {"source_references": [reference]}
    source = SourceService(SourceStore(sessions), workspace, svc.operations, svc.settings)
    svc.revision_check = source.verify_revision
    snapshot = SnapshotService(workspace, svc.operations, svc.settings)
    return svc, viewer, repository, path, commit_a, commit_b, refs, source, snapshot, engine


async def saved_answer(sources):
    svc, viewer, _, _, _, _, _, _, _, _ = sources
    turn, _ = await svc.send(viewer.id, 1, "質問", "history")
    await finish(svc, turn, "completed")
    async with svc.store.sessions() as session:
        message = await session.get(MessageModel, turn.assistant_message_id)
        message.answer_json = {
            "schema_version": "1.0",
            "body": "確定回答",
            "source_references": viewer.content_json["source_references"],
            "limitations": [],
        }
        await session.commit()
    return turn


async def test_source_commit_fixed_and_available_during_answering(sources):
    svc, viewer, repo, path, commit, _, _, source, _, _ = sources
    turn, _ = await svc.send(viewer.id, 1, "質問", "active")
    started, stop = asyncio.Event(), asyncio.Event()

    async def executing(identity):
        started.set()
        await stop.wait()

    svc.execution.execute = executing
    svc.execution.semaphore.release()
    await asyncio.wait_for(started.wait(), 1)
    try:
        raw = await source.read("viewer", viewer.id, "src-main", 1, 0)
        body = json.loads(raw)
        assert body["commit_sha"] == commit and body["lines"][0]["text"] == "old first"
        assert body["total_lines"] == 620 and body["start_line"] == 1 and body["end_line"] == 22
        assert body["github_url"].endswith(f"/blob/{commit}/main.py#L1-L2")
        assert (path / "main.py").read_text().startswith("new first")
        assert svc.operations._locks[repo.id].locked()
    finally:
        stop.set()
        await asyncio.gather(*list(svc.operations._tasks.values()))
        await svc.store.request_cancel(turn.id)


async def test_source_api_query_contract_and_headers(sources):
    svc, viewer, _, _, _, _, _, source, _, _ = sources
    app = create_app(svc.settings)
    app.state.source_service = source
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        url = f"/api/viewers/{viewer.id}/sources/src-main"
        result = await client.get(url, params={"expected_viewer_revision": 1})
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        assert result.headers["x-content-type-options"] == "nosniff"
        for extra in [{"path": "main.py"}, {"commit": "a" * 40}, {"start": 1}, {"end": 2}]:
            result = await client.get(url, params={"expected_viewer_revision": 1, **extra})
            assert result.status_code == 422 and result.headers["cache-control"] == "no-store"
        assert (await client.get(url)).status_code == 422
        assert (await client.get(url, params={"expected_viewer_revision": 2})).json()[
            "code"
        ] == "VIEWER_CHANGED"
        assert (
            await client.get(url, params={"expected_viewer_revision": 1, "page": -1})
        ).status_code == 422
        assert (await client.get(f"/api/messages/{uuid4()}/sources/src-main")).status_code == 404


async def change_reference(sources, **changes):
    svc, viewer, *_ = sources
    reference = {**viewer.content_json["source_references"][0], **changes}
    async with svc.store.sessions() as session:
        await session.execute(
            update(ViewerModel)
            .where(ViewerModel.id == viewer.id)
            .values(content_json={"source_references": [reference]})
        )
        await session.commit()


@pytest.mark.parametrize(
    "path,code",
    [
        ("../main.py", "SOURCE_PATH_INVALID"),
        ("/main.py", "SOURCE_PATH_INVALID"),
        (".GIT/config", "SOURCE_PATH_INVALID"),
        ("x\\y", "SOURCE_PATH_INVALID"),
        ("a\nb", "SOURCE_PATH_INVALID"),
        ("link", "SOURCE_UNSUPPORTED"),
        ("binary", "SOURCE_UNSUPPORTED"),
        ("nonutf8", "SOURCE_UNSUPPORTED"),
        ("lfs", "SOURCE_UNSUPPORTED"),
        ("empty", "SOURCE_RANGE_INVALID"),
        ("missing", "SOURCE_NOT_FOUND"),
    ],
)
async def test_saved_unsafe_references_are_rejected(sources, path, code):
    _, viewer, _, _, _, _, _, source, _, _ = sources
    await change_reference(sources, path=path, start_line=1, end_line=1)
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 0)
    assert caught.value.code == code


async def test_lf_crlf_unicode_context_paging_and_literal_percent(sources):
    _, viewer, _, _, _, _, _, source, _, _ = sources
    await change_reference(sources, start_line=1, end_line=600)
    first = json.loads(await source.read("viewer", viewer.id, "src-main", 1, 0))
    second = json.loads(await source.read("viewer", viewer.id, "src-main", 1, 1))
    assert first["page_count"] == 2 and len(first["lines"]) == 500
    assert second["start_line"] == 501 and second["end_line"] == 620
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 2)
    assert caught.value.code == "SOURCE_RANGE_INVALID"
    await change_reference(sources, path="unicode.txt", start_line=1, end_line=2)
    body = json.loads(await source.read("viewer", viewer.id, "src-main", 1, 0))
    assert [line["text"] for line in body["lines"]] == ["日本語\u2028継続\r文字", "最終\r"]
    await change_reference(sources, path="literal%2F.txt", start_line=1, end_line=1)
    body = json.loads(await source.read("viewer", viewer.id, "src-main", 1, 0))
    assert body["path"] == "literal%2F.txt" and "literal%252F.txt" in body["github_url"]
    await change_reference(sources, path="executable.sh", start_line=1, end_line=1)
    assert (
        json.loads(await source.read("viewer", viewer.id, "src-main", 1, 0))["lines"][0]["text"]
        == "echo data"
    )


async def test_source_limits_and_git_lock_timeout(sources):
    svc, viewer, repo, _, _, _, _, source, _, _ = sources
    svc.settings.source_max_response_bytes = 100
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 0)
    assert caught.value.code == "SOURCE_TOO_LARGE"
    svc.settings.source_max_response_bytes = 262144
    svc.settings.viewer_source_max_file_bytes = 1
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 0)
    assert caught.value.code == "SOURCE_TOO_LARGE"
    svc.settings.viewer_source_max_file_bytes = 2097152
    svc.settings.source_timeout_seconds = 0.02
    async with svc.operations.git_objects_lock(repo.id):
        with pytest.raises(SourceError) as caught:
            await source.read("viewer", viewer.id, "src-main", 1, 0)
        assert caught.value.code == "SOURCE_TIMEOUT"


async def test_snapshot_fixed_commit_manifest_release_and_recovery(sources):
    svc, viewer, repo, path, commit, _, refs, _, snapshot, _ = sources
    before = fixture_git(path, "for-each-ref")
    turn, _ = await svc.send(viewer.id, 1, "質問", "one")
    assert fixture_git(path, "for-each-ref") == before
    lease = await snapshot.create(turn.id, repo, viewer.id, 1, commit)
    assert lease.path.name == str(turn.id)
    assert (lease.path / "main.py").read_bytes() == fixture_git(path, "show", f"{commit}:main.py")
    assert set(lease.manifest["excluded"]) == {"link", "binary", "nonutf8", "lfs"}
    assert not ((lease.path / "executable.sh").stat().st_mode & 0o111)
    assert not (lease.path / ".git").exists()
    lease.verify()
    with pytest.raises(SourceError):
        await lease.release(stopped=False)
    assert lease.path.exists()
    await lease.release(stopped=True)
    assert not lease.path.exists()
    leftover = await snapshot.create(uuid4(), repo, viewer.id, 1, commit)
    with pytest.raises(SourceError):
        await snapshot.recover(stopped=False)
    assert leftover.path.exists()
    assert await snapshot.recover(stopped=True) == 1
    assert not leftover.path.exists()
    await finish(svc, turn)


@pytest.mark.parametrize(
    "attribute,value,code",
    [
        ("qa_snapshot_max_bytes", 1, "QA_SNAPSHOT_TOO_LARGE"),
        ("qa_snapshot_max_files", 1, "QA_SNAPSHOT_TOO_LARGE"),
        ("qa_snapshot_timeout_seconds", 0.000001, "QA_SNAPSHOT_UNSUPPORTED"),
    ],
)
async def test_snapshot_failure_cleans_partial(sources, attribute, value, code):
    svc, viewer, repo, _, commit, _, _, _, snapshot, _ = sources
    setattr(svc.settings, attribute, value)
    identity = uuid4()
    with pytest.raises(SourceError) as caught:
        await snapshot.create(identity, repo, viewer.id, 1, commit)
    assert caught.value.code == code
    assert not snapshot.workspace.snapshot_path(identity).exists()


def generation_document():
    return dict(
        schema_version="1.0",
        title="Fixture",
        summary="fixture",
        sections=[
            {
                "id": "overview",
                "heading": "Overview",
                "summary": None,
                "blocks": [
                    {
                        "id": "description",
                        "type": "paragraph",
                        "title": None,
                        "source_reference_ids": ["src-main"],
                        "text": "fixture",
                    }
                ],
            }
        ],
        source_references=[
            dict(id="src-main", path="main.py", start_line=1, end_line=2, description="fixture")
        ],
        limitations=[],
    )


async def assert_freshness(app, viewer, expected, latest):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        repository_url = f"/api/repositories/{viewer.repository_id}"
        for response in [await client.get("/api/repositories"), await client.get(repository_url)]:
            assert response.status_code == 200
            body = response.json()
            if "items" in body:
                body = next(
                    item for item in body["items"] if item["id"] == str(viewer.repository_id)
                )
            assert body["viewer_count"] == 1
            assert body["viewer_freshness_counts"] == {
                "outdated": int(expected == "outdated"),
                "unknown": int(expected == "unknown"),
            }
            assert body["latest_commit_sha"] == latest
        listed = await client.get(f"{repository_url}/viewers")
        detail = await client.get(f"/api/viewers/{viewer.id}")
        assert listed.status_code == detail.status_code == 200
        for body in [listed.json()["items"][0], detail.json()]:
            assert body["freshness"] == expected
            assert body["latest_commit_sha"] == latest


@pytest.mark.parametrize("history", [False, True])
async def test_actual_generation_keeps_only_referenced_old_ref_and_gc(sources, history):
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, repo, path, commit_a, commit_b, refs, _, _, _ = sources
    turn = await saved_answer(sources) if history else None
    svc.settings.generation_enabled = True
    codex = StructuredCodex(generation_document())
    app = create_app(svc.settings, codex)
    async with app.router.lifespan_context(app):
        generation = app.state.generation_service
        # The fixture already has B fetched, but its current Viewer still points to A.
        await assert_freshness(app, viewer, "outdated", commit_b)
        async with svc.store.sessions() as session:
            await session.execute(
                update(RepositoryModel)
                .where(RepositoryModel.id == repo.id)
                .values(status="syncing", latest_commit_sha=commit_a)
            )
            await session.commit()
        await assert_freshness(app, viewer, "current", commit_a)
        await app.state.repository_service.store.mark_failed(repo.id, "SYNC_FAILED", "fixture")
        await assert_freshness(app, viewer, "current", commit_a)
        async with svc.store.sessions() as session:
            await session.execute(
                update(RepositoryModel)
                .where(RepositoryModel.id == repo.id)
                .values(status="syncing", latest_commit_sha=None)
            )
            await session.commit()
        await assert_freshness(app, viewer, "unknown", None)
        await app.state.repository_service.store.mark_ready(repo.id, "main", commit_b)
        await assert_freshness(app, viewer, "outdated", commit_b)
        if history:
            codex.fault = "turn_failed"
            failed = await generation.regenerate(viewer.id, "failed-version")
            await generation.runner.tasks[failed.id]
            assert (await generation.get_job(failed.id)).status == "failed"
            await assert_freshness(app, viewer, "outdated", commit_b)
            codex.fault = "cancel_wait"
            cancelled = await generation.regenerate(viewer.id, "cancelled-version")
            for _ in range(100):
                if (await generation.get_job(cancelled.id)).codex_turn_id:
                    break
                await asyncio.sleep(0.02)
            assert (await generation.get_job(cancelled.id)).codex_turn_id
            task = generation.runner.tasks[cancelled.id]
            await generation.cancel(cancelled.id)
            await asyncio.gather(task, return_exceptions=True)
            assert (await generation.get_job(cancelled.id)).status == "cancelled"
            await assert_freshness(app, viewer, "outdated", commit_b)
            preserved = await generation.get_viewer(viewer.id)
            assert (preserved.commit_sha, preserved.content_revision) == (commit_a, 1)
            assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 1)) == commit_a
            codex.fault = "none"
        job = await generation.regenerate(viewer.id, "new-version")
        await generation.runner.tasks[job.id]
        completed = await generation.get_job(job.id)
        assert completed.status == "completed"
        assert (await generation.get_viewer(viewer.id)).content_revision == 2
        await assert_freshness(app, viewer, "current", commit_b)
        assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 2)) == commit_b
        assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 1)) == (
            commit_a if history else None
        )
        fixture_git(path, "reflog", "expire", "--expire=now", "--all")
        fixture_git(path, "gc", "--prune=now")
        if history:
            old = json.loads(
                await app.state.source_service.read(
                    "message", turn.assistant_message_id, "src-main", None, 0
                )
            )
            assert old["commit_sha"] == commit_a and old["lines"][0]["text"] == "old first"
        current = json.loads(
            await app.state.source_service.read("viewer", viewer.id, "src-main", 2, 0)
        )
        assert current["commit_sha"] == commit_b and current["lines"][0]["text"] == "new first"
        assert await generation.reconcile_refs() == 0
        await generation.delete(viewer.id)
        assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 2)) is None
        assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 1)) is None
        async with svc.store.sessions() as session:
            from sqlalchemy import func, select

            from backend.app.conversations.models import ConversationModel, ViewerTurnModel

            for model in [ViewerModel, ConversationModel, ViewerTurnModel, MessageModel]:
                assert await session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("failure", ["git", "database"])
async def test_delete_failure_restores_refs_before_releasing_source_lock(
    sources, monkeypatch, failure
):
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.app.generation.service import ViewerDeleteError
    from backend.app.viewers.git_refs import GitRefError
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, repo, path, commit_a, _, refs, source, _, _ = sources
    await saved_answer(sources)
    app = create_app(svc.settings, StructuredCodex(generation_document()))
    async with app.router.lifespan_context(app):
        generation = app.state.generation_service
        if failure == "git":

            async def fail_delete(repository, identity):
                await refs.delete(repository, viewer_revision_ref(identity, 1))
                raise GitRefError("fixture partial deletion")

            monkeypatch.setattr(generation.runner.refs, "delete_viewer", fail_delete)
        else:
            original = AsyncSession.commit
            fired = False

            async def fail_commit(session):
                nonlocal fired
                if not fired:
                    fired = True
                    raise RuntimeError("fixture commit failure")
                await original(session)

            monkeypatch.setattr(AsyncSession, "commit", fail_commit)
        with pytest.raises(ViewerDeleteError):
            await generation.delete(viewer.id)
        assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 1)) == commit_a
        assert (await svc.store.viewer(viewer.id)).commit_sha == commit_a
        assert (
            json.loads(await source.read("viewer", viewer.id, "src-main", 1, 0))["lines"][0]["text"]
            == "old first"
        )


async def test_reconcile_restores_missing_but_never_retargets_wrong_ref(sources):
    from backend.app.viewers.git_refs import generation_ref
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, _, path, commit_a, commit_b, refs, source, _, _ = sources
    await saved_answer(sources)
    reference = viewer_revision_ref(viewer.id, 1)
    await refs.delete(str(path), reference)
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 0)
    assert caught.value.code == "SOURCE_COMMIT_UNAVAILABLE"
    app = create_app(svc.settings, StructuredCodex(generation_document()))
    async with app.router.lifespan_context(app):
        generation = app.state.generation_service
        assert await refs.resolve(str(path), reference) == commit_a
        await refs.delete(str(path), reference)
        await refs.create(str(path), reference, commit_b)
        stale = generation_ref(uuid4())
        await refs.create(str(path), stale, commit_b)
        assert await generation.reconcile_refs() == 0
        assert await refs.resolve(str(path), reference) == commit_b
        assert await refs.resolve(str(path), stale) == commit_b
        with pytest.raises(SourceError) as caught:
            await source.read("viewer", viewer.id, "src-main", 1, 0)
        assert caught.value.code == "SOURCE_COMMIT_UNAVAILABLE"
        with pytest.raises(SourceError):
            await svc.send(viewer.id, 1, "質問", "must-not-create")


async def test_source_waiting_during_delete_reloads_context(sources, monkeypatch):
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, _, _, _, _, _, _, _, _ = sources
    app = create_app(svc.settings, StructuredCodex(generation_document()))
    async with app.router.lifespan_context(app):
        generation = app.state.generation_service
        entered, resume = asyncio.Event(), asyncio.Event()
        original = generation.runner.refs.delete_viewer

        async def pause(repository, identity):
            await original(repository, identity)
            entered.set()
            await resume.wait()

        monkeypatch.setattr(generation.runner.refs, "delete_viewer", pause)
        deleting = asyncio.create_task(generation.delete(viewer.id))
        await asyncio.wait_for(entered.wait(), 1)
        reading = asyncio.create_task(
            app.state.source_service.read("viewer", viewer.id, "src-main", 1, 0)
        )
        await asyncio.sleep(0.01)
        assert not reading.done()
        resume.set()
        await deleting
        with pytest.raises(SourceError) as caught:
            await reading
        assert caught.value.code == "SOURCE_NOT_FOUND"


@pytest.mark.parametrize(
    "names",
    [
        [b"../escape"],
        [b".git/config"],
        [b"bad\npath"],
        [b"FILE", b"file"],
        ["é".encode(), "e\u0301".encode()],
    ],
)
async def test_snapshot_rejects_unsafe_object_paths_and_collisions(sources, names):
    import subprocess

    _, viewer, repo, path, commit, _, refs, _, snapshot, _ = sources
    oid = fixture_git(path, "rev-parse", f"{commit}:main.py").decode().strip()
    raw = b"".join(b"100644 " + name + b"\0" + bytes.fromhex(oid) for name in names)
    result = await asyncio.to_thread(
        subprocess.run,
        [
            "/usr/bin/git",
            "-C",
            str(path),
            "hash-object",
            "--literally",
            "-w",
            "-t",
            "tree",
            "--stdin",
        ],
        input=raw,
        capture_output=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
    )
    tree = result.stdout.decode().strip()
    bad = fixture_git(path, "commit-tree", tree, "-m", "unsafe").decode().strip()
    await refs.create(str(path), viewer_revision_ref(viewer.id, 2), bad)
    identity = uuid4()
    with pytest.raises(SourceError) as caught:
        await snapshot.create(identity, repo, viewer.id, 2, bad)
    assert caught.value.code == "QA_SNAPSHOT_UNSUPPORTED"
    assert not snapshot.workspace.snapshot_path(identity).exists()


@pytest.mark.parametrize("data", [b"a" * 2097153 + b"\n", b'"' * 140000 + b"\n"])
async def test_real_blob_and_serialized_response_hard_limits(sources, data):
    svc, viewer, _, path, _, _, refs, source, _, _ = sources
    (path / "large").write_bytes(data)
    fixture_git(path, "add", "large")
    fixture_git(path, "commit", "-m", "large fixture")
    commit = fixture_git(path, "rev-parse", "HEAD").decode().strip()
    await refs.delete(str(path), viewer_revision_ref(viewer.id, 1))
    await refs.create(str(path), viewer_revision_ref(viewer.id, 1), commit)
    await change_reference(sources, path="large", start_line=1, end_line=1)
    async with svc.store.sessions() as session:
        await session.execute(
            update(ViewerModel).where(ViewerModel.id == viewer.id).values(commit_sha=commit)
        )
        await session.commit()
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 0)
    assert caught.value.code == "SOURCE_TOO_LARGE"


async def test_snapshot_retains_on_unconfirmed_git_cleanup_and_detects_modification(
    sources, monkeypatch
):
    from backend.app.codex.process import ProcessCleanupError

    _, viewer, repo, _, commit, _, _, _, snapshot, _ = sources
    original = snapshot.git.blob

    async def unconfirmed(*args, **kwargs):
        raise ProcessCleanupError({"status": "failed"})

    monkeypatch.setattr(snapshot.git, "blob", unconfirmed)
    identity = uuid4()
    with pytest.raises(ProcessCleanupError):
        await snapshot.create(identity, repo, viewer.id, 1, commit)
    assert snapshot.workspace.snapshot_path(identity).exists()
    monkeypatch.setattr(snapshot.git, "blob", original)
    assert await snapshot.recover(stopped=True) == 1  # Fake failure; no process was started.
    lease = await snapshot.create(uuid4(), repo, viewer.id, 1, commit)
    (lease.path / "main.py").write_text("changed")
    with pytest.raises(SourceError):
        lease.verify()
    await lease.release(stopped=True)


async def test_message_source_requires_completed_assistant_and_rejects_unknown_query(sources):
    from backend.app.conversations.models import ViewerTurnModel

    svc, viewer, _, _, _, _, _, source, _, _ = sources
    turn = await saved_answer(sources)
    user = next(m for m in (await svc.store.messages([turn.id]))[turn.id] if m.role == "user")
    with pytest.raises(SourceError) as caught:
        await source.read("message", user.id, "src-main", None, 0)
    assert caught.value.code == "SOURCE_NOT_FOUND"
    app = create_app(svc.settings)
    app.state.source_service = source
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        assert (
            await client.get(
                f"/api/messages/{turn.assistant_message_id}/sources/src-main?path=main.py"
            )
        ).status_code == 422
    async with svc.store.sessions() as session:
        await session.execute(
            update(ViewerTurnModel)
            .where(ViewerTurnModel.id == turn.id)
            .values(
                status="failed",
                error_code="QA_FAILED",
                error_message="fixture",
                error_retryable=True,
            )
        )
        await session.commit()
    with pytest.raises(SourceError) as caught:
        await source.read("message", turn.assistant_message_id, "src-main", None, 0)
    assert caught.value.code == "SOURCE_NOT_FOUND"


async def test_shared_validator_accepts_executable_and_uses_lf_line_ranges(sources):
    from backend.app.viewers.document import SourceReference
    from backend.app.viewers.source_validation import SourceReferenceError, SourceReferenceValidator

    _, _, _, path, commit, _, _, _, _, _ = sources
    validator = SourceReferenceValidator()

    def reference(name, end):
        return SourceReference(
            id="source", path=name, start_line=1, end_line=end, description="fixture"
        )

    await validator.validate(
        str(path), commit, [reference("unicode.txt", 2), reference("executable.sh", 1)]
    )
    with pytest.raises(SourceReferenceError):
        await validator.validate(str(path), commit, [reference("unicode.txt", 3)])
    with pytest.raises(SourceReferenceError):
        await validator.validate(str(path), commit, [reference("lfs", 1)])


async def test_git_environment_isolation_and_replace_objects_ignored(sources, monkeypatch):
    from backend.app.repositories.git_objects import ObjectGit

    _, _, _, path, commit_a, commit_b, _, _, _, _ = sources
    monkeypatch.setenv("GIT_DIR", "/nonexistent/fixture-must-not-be-used")
    monkeypatch.setenv("GIT_WORK_TREE", "/nonexistent/fixture-must-not-be-used")
    # ObjectGit never inherits either value. Its fixed environment also disables replace objects.
    reader = ObjectGit()
    assert await reader.run(path, ["rev-parse", "HEAD"]) == (commit_b + "\n").encode()
    fixture_git(path, "replace", commit_a, commit_b)
    tree = await reader.tree(path, commit_a)
    assert (await reader.blob(path, tree[b"main.py"])).startswith(b"old first")


async def test_active_qa_rejects_generation_before_shared_client_preflight(sources, monkeypatch):
    from unittest.mock import AsyncMock

    from backend.app.generation.service import GenerationAlreadyRunningError
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, _, _, _, _, _, _, _, _ = sources
    svc.settings.generation_enabled = True
    app = create_app(svc.settings, StructuredCodex(generation_document()))
    async with app.router.lifespan_context(app):
        app.state.conversation_service.execution = svc.execution
        await app.state.conversation_service.send(viewer.id, 1, "質問", "active")
        inspect = AsyncMock()
        monkeypatch.setattr(app.state.generation_service.runner, "inspect_security", inspect)
        with pytest.raises(GenerationAlreadyRunningError):
            await app.state.generation_service.regenerate(viewer.id, "blocked")
        inspect.assert_not_awaited()
        body = json.loads(
            await app.state.source_service.read("viewer", viewer.id, "src-main", 1, 0)
        )
        assert body["lines"][0]["text"] == "old first"


async def test_post_commit_old_ref_cleanup_failure_keeps_completed_state(sources, monkeypatch):
    from backend.app.viewers.git_refs import GitRefError
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, _, path, commit_a, _, refs, _, _, _ = sources
    svc.settings.generation_enabled = True
    app = create_app(svc.settings, StructuredCodex(generation_document()))
    async with app.router.lifespan_context(app):
        generation = app.state.generation_service
        original = generation.runner.refs.delete
        old_ref = viewer_revision_ref(viewer.id, 1)

        async def fail_old(repository, reference, **kwargs):
            if reference == old_ref:
                raise GitRefError("fixture cleanup failure")
            return await original(repository, reference, **kwargs)

        monkeypatch.setattr(generation.runner.refs, "delete", fail_old)
        job = await generation.regenerate(viewer.id, "cleanup-failure")
        await generation.runner.tasks[job.id]
        assert (await generation.get_job(job.id)).status == "completed"
        events = await generation.runner.event_buffer(job.id).wait_after(0, 0)
        assert "job.completed" in [item.event_type for item in events]
        assert "job.failed" not in [item.event_type for item in events]
        assert await refs.resolve(str(path), old_ref) == commit_a
        monkeypatch.setattr(generation.runner.refs, "delete", original)
        assert await generation.reconcile_refs() == 1
        assert await refs.resolve(str(path), old_ref) is None


@pytest.mark.parametrize("target", ["repository", "git"])
async def test_source_rejects_managed_repository_and_git_symlinks(sources, target):
    _, viewer, _, path, _, _, _, source, _, _ = sources
    if target == "repository":
        moved = path.parent / str(uuid4())
        path.rename(moved)
        path.symlink_to(moved, target_is_directory=True)
    else:
        moved = path.parent / "git-fixture"
        (path / ".git").rename(moved)
        (path / ".git").symlink_to(moved, target_is_directory=True)
    with pytest.raises(SourceError) as caught:
        await source.read("viewer", viewer.id, "src-main", 1, 0)
    assert caught.value.code == "SOURCE_COMMIT_UNAVAILABLE"


@pytest.mark.parametrize("status", ["queued", "running"])
async def test_generation_restart_restores_terminal_job_without_replaying(sources, status):
    from datetime import UTC, datetime

    from backend.app.generation.models import GenerationJobModel
    from backend.app.viewers.git_refs import generation_ref
    from backend.tests.integration.test_generation_api import StructuredCodex

    svc, viewer, repo, path, commit_a, commit_b, refs, _, _, _ = sources
    identity = uuid4()
    now = datetime.now(UTC)
    async with svc.store.sessions() as session:
        session.add(
            GenerationJobModel(
                id=identity,
                repository_id=repo.id,
                viewer_id=viewer.id,
                operation="regenerate",
                status=status,
                current_phase="analyzing_repository",
                request="fixture",
                document_type="technical_guide",
                detail_level="standard",
                target_audience="engineer",
                theme_slug="editorial",
                density="compact",
                base_viewer_revision=1,
                commit_sha=commit_b,
                idempotency_key="crash-fixture",
                request_hash="a" * 64,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    await refs.create(str(path), generation_ref(identity), commit_b)
    codex = StructuredCodex(generation_document())
    app = create_app(svc.settings, codex)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://fixture"
        ) as client:
            url = f"/api/generation-jobs/{identity}"
            response = await client.get(f"{url}/events", headers={"Last-Event-ID": "10"})
            assert "event: stream.reset" in response.text and "terminal" in response.text
            assert "id:" not in response.text
            job = (await client.get(url)).json()
            assert job["status"] == "failed" and job["error"]["code"] == "OPERATION_INTERRUPTED"
            assert codex.turn_count == 0
            assert (await client.get(f"/api/viewers/{viewer.id}")).json()["content_revision"] == 1
            assert await refs.resolve(str(path), viewer_revision_ref(viewer.id, 1)) == commit_a
            assert await refs.resolve(str(path), generation_ref(identity)) is None
