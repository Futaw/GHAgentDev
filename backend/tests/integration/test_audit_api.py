import asyncio
import json
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.main import create_app
from backend.app.repositories.models import Base
from backend.app.settings import Settings
from backend.tests.integration.test_repository_api import StubCodex

MARK = "P403_PRIVATE_FIXTURE"


class FixtureCodex(StubCodex):
    async def ensure_connected(self):
        pass

    async def request(self, method, params):
        if method == "account/login/start":
            return {"loginId": MARK, "authUrl": "https://example.invalid/" + MARK}
        return {}


async def test_request_auth_and_background_correlation_without_raw_data(tmp_path, capsys):
    url = f"sqlite+aiosqlite:///{tmp_path / 'audit.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as db:
        await db.run_sync(Base.metadata.create_all)
    await engine.dispose()
    config = Settings(
        _env_file=None,
        database_url=url,
        workspace_root=tmp_path / "work",
        test_chat_workspace=tmp_path,
        git_executable="/usr/bin/false",
    )
    app = create_app(config, FixtureCodex())

    @app.get("/fixture/{raw}")
    async def fault(raw: str):
        if raw == "known":
            raise HTTPException(status_code=409, detail=MARK)
        raise RuntimeError(MARK)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://fixture",
            headers={"Authorization": MARK, "Cookie": MARK},
        ) as client:
            bad = await client.post(
                "/api/repositories",
                json={"github_url": "file:///" + MARK},
                headers={"X-Trace-ID": "bad/" + MARK},
            )
            assert bad.status_code == 422
            assert UUID(bad.headers["X-Trace-ID"])
            assert MARK not in bad.text
            known, unknown = await asyncio.gather(
                client.get("/fixture/known", headers={"X-Trace-ID": "known"}),
                client.get(
                    "/fixture/" + MARK,
                    params={"query": MARK},
                    headers=[("X-Trace-ID", MARK), ("X-Trace-ID", "second")],
                ),
            )
            assert (known.status_code, unknown.status_code) == (409, 500)
            assert known.headers["X-Trace-ID"] == "known"
            assert UUID(unknown.headers["X-Trace-ID"])
            for response in (bad, known, unknown):
                assert response.json()["trace_id"] == response.headers["X-Trace-ID"]
                assert MARK not in response.text

            login = await client.post("/api/auth/login", headers={"X-Trace-ID": "login-test"})
            assert login.status_code == 200
            await app.state.auth_service._handle_notification(
                "account/login/completed", {"success": False, "loginId": MARK, "error": MARK}
            )
            cancelled = await client.post(f"/api/auth/login/{MARK}/cancel")
            assert cancelled.status_code == 204
            created = await client.post(
                "/api/repositories",
                headers={"X-Trace-ID": "clone-test"},
                json={"github_url": "https://github.com/fixture/" + MARK},
            )
            assert created.status_code == 202
            repo = created.json()["id"]
            for _ in range(100):
                result = await client.get(f"/api/repositories/{repo}")
                if result.json()["status"] == "failed":
                    break
                await asyncio.sleep(0.01)
            assert result.json()["status"] == "failed"
            assert (await client.delete(f"/api/repositories/{repo}")).status_code == 204

    streams = capsys.readouterr()
    assert MARK not in streams.out + streams.err
    assert str(tmp_path) not in streams.out + streams.err
    rows = [json.loads(line) for line in streams.out.splitlines()]
    for response in (bad, known, unknown):
        row = next(r for r in rows if r["trace_id"] == response.headers["X-Trace-ID"])
        assert row["error_code"] == response.json()["code"]
        assert row["http_status"] == response.status_code
    for event, trace, error in (
        ("auth.result", "login-test", "AUTH_FAILED"),
        ("repository.clone", "clone-test", "CLONE_FAILED"),
    ):
        pair = [r for r in rows if r["event"] == event]
        assert [r["outcome"] for r in pair] == ["accepted", "failed"]
        assert {r["trace_id"] for r in pair} == {trace}
        assert pair[0]["operation_id"] == pair[1]["operation_id"]
        assert pair[1]["error_code"] == error
    assert {r["event"] for r in rows if r.get("repository_id") == repo} >= {
        "repository.register",
        "repository.clone",
        "repository.workspace_delete",
        "repository.record_delete",
        "repository.delete",
    }
