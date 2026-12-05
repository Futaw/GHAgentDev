import asyncio
from uuid import uuid4

import pytest

from backend.app.codex import CodexAppServer
from backend.app.codex.process import ProcessCleanupError, group_exists
from backend.app.conversations.snapshot_ownership import SnapshotOwnership
from backend.app.repositories.workspace import WorkspaceResolver
from backend.app.settings import Settings


@pytest.mark.parametrize("state", ["not_started", "stopped"])
async def test_recover_only_proven_unowned_or_stopped_roots(tmp_path, state):
    workspace = WorkspaceResolver(tmp_path / "workspaces")
    workspace.prepare()
    ownership = SnapshotOwnership(workspace)
    identity = uuid4()
    path = workspace.snapshot_path(identity)
    path.mkdir()
    (path / "file").write_text("disposable")
    ownership.record(identity, state)
    assert (await ownership.recover()) == {"recovered": [str(identity)], "blocked": []}
    assert not path.exists() and not list(ownership.root.iterdir())


@pytest.mark.parametrize("evidence", ["missing", "malformed", "unknown", "preparing"])
async def test_uncertain_evidence_never_deletes(tmp_path, evidence):
    workspace = WorkspaceResolver(tmp_path / "workspaces")
    workspace.prepare()
    ownership = SnapshotOwnership(workspace)
    identity = uuid4()
    path = workspace.snapshot_path(identity)
    path.mkdir()
    if evidence == "malformed":
        ownership._path(identity).write_text("broken JSON")
    elif evidence == "unknown":
        ownership.record(identity, "running", None)
    elif evidence == "preparing":
        ownership.record(identity, "preparing")
    assert (await ownership.recover())["blocked"] == [str(identity)]
    assert path.is_dir()


async def test_actual_process_group_absence_required_for_recovery(tmp_path):
    workspace = WorkspaceResolver(tmp_path / "workspaces")
    workspace.prepare()
    ownership = SnapshotOwnership(workspace)
    identity = uuid4()
    workspace.snapshot_path(identity).mkdir()
    process = await asyncio.create_subprocess_exec("/bin/sleep", "30", start_new_session=True)
    try:
        ownership.record(identity, "running", process.pid)
        assert (await ownership.recover())["blocked"] == [str(identity)]
    finally:
        process.terminate()
        await process.wait()
    assert not group_exists(process.pid)
    assert (await ownership.recover())["recovered"] == [str(identity)]


async def test_client_latch_blocks_reconnection_and_requests(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", test_chat_workspace=tmp_path
    )
    client = CodexAppServer(settings)

    async def forbidden(*args, **kwargs):
        raise AssertionError("No process may start")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    client.block_unconfirmed_snapshot_owner()
    with pytest.raises(ProcessCleanupError):
        await client.ensure_connected()
    from backend.app.codex import CodexConnectionError

    with pytest.raises(CodexConnectionError):
        await client.request("turn/start", {})
    assert client.owned_process_pid is None and not client.connected
