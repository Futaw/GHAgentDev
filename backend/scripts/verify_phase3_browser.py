"""Serve a production build and a non-sensitive A/B fixture on a disposable PostgreSQL cluster."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from backend.app.codex.process import run_command
from backend.app.generation.models import ViewerModel
from backend.app.repositories.models import RepositoryModel
from backend.app.repositories.workspace import WorkspaceResolver
from backend.app.settings import Settings
from backend.app.viewers.git_refs import ViewerGitRefs, viewer_revision_ref

REPOSITORY_ID = UUID("10000000-0000-4000-8000-000000000001")
VIEWER_ID = UUID("10000000-0000-4000-8000-000000000002")


async def seed(settings: Settings) -> None:
    from backend.app.db import Database

    workspace = WorkspaceResolver(settings.workspace_root)
    workspace.prepare()
    path = workspace.repository_path(str(REPOSITORY_ID))
    database = Database(settings.database_url)
    try:
        async with database.sessions() as session, session.begin():
            if await session.get(ViewerModel, VIEWER_ID):
                return  # Explicit restart of this fixture retains its history.
            if await session.scalar(select(RepositoryModel.id).limit(1)):
                raise RuntimeError("fixture_database_not_empty")
            path.mkdir()

            async def git(*args: str) -> str:
                result = await run_command(
                    "/usr/bin/git",
                    [
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "user.name=Fixture",
                        "-c",
                        "user.email=fixture@example.invalid",
                        "-c",
                        "commit.gpgsign=false",
                        *args,
                    ],
                    path,
                    15,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_CONFIG_NOSYSTEM": "1",
                    },
                )
                if result.returncode:
                    raise RuntimeError("fixture_git_failed")
                return result.stdout.decode().strip()

            await git("init", "-b", "main")
            for value in (42, 99):
                (path / "values.py").write_text(f"FIXTURE_VALUE = {value}\n", encoding="utf-8")
                await git("add", "values.py")
                await git("commit", "-m", f"Fixture value {value}")
                if value == 42:
                    original = await git("rev-parse", "HEAD")
            latest = await git("rev-parse", "HEAD")
            await ViewerGitRefs().create(str(path), viewer_revision_ref(VIEWER_ID, 1), original)
            now = datetime.now(UTC)
            session.add(
                RepositoryModel(
                    id=REPOSITORY_ID,
                    owner="example",
                    name="fixture",
                    canonical_github_url="https://github.com/example/fixture",
                    workspace_key=str(REPOSITORY_ID),
                    status="ready",
                    default_branch="main",
                    latest_commit_sha=latest,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            session.add(
                ViewerModel(
                    id=VIEWER_ID,
                    repository_id=REPOSITORY_ID,
                    title="P3-05 検証用 Viewer",
                    summary="固定Commitの値を確認します。",
                    document_type="technical_guide",
                    detail_level="standard",
                    target_audience="engineer",
                    theme_slug="technical-light",
                    density="comfortable",
                    content_revision=1,
                    commit_sha=original,
                    renderer_version="fixture",
                    request="values.py の役割を説明してください。",
                    created_at=now,
                    updated_at=now,
                    content_json={
                        "sections": [],
                        "source_references": [
                            {
                                "id": "src-value",
                                "path": "values.py",
                                "start_line": 1,
                                "end_line": 1,
                                "description": "本文の根拠",
                            },
                        ],
                    },
                    sanitized_html=(
                        '<article class="viewer-document"><p>固定Commitの定数</p>'
                        '<button type="button" data-source-reference-id="src-value">'
                        "本文の根拠</button></article>"
                    ),
                )
            )
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture_root", type=Path)
    parser.add_argument("--port", type=int, default=8175)
    parser.add_argument("--disabled", action="store_true")
    args = parser.parse_args()
    root = args.fixture_root.resolve(strict=True)
    if root.parent != Path("/private/tmp") or not re.fullmatch(r"repospec-p305\.\w+", root.name):
        parser.error("expected a dedicated mktemp directory under /private/tmp")
    if not (root / ".s.PGSQL.55439").is_socket() or not (root / "pg" / "PG_VERSION").is_file():
        parser.error("expected the fixture PostgreSQL cluster and its private Unix socket")
    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        parser.error("build frontend/dist first")
    url = f"postgresql+asyncpg://fixture@localhost:55439/repospec_qa_test_p305_live?host={root}"
    # main's conventional module-level app must also resolve the disposable database.
    os.environ["DATABASE_URL"] = url
    from backend.app.main import create_app

    settings = Settings(
        _env_file=None,
        database_url=url,
        workspace_root=root / "workspaces",
        test_chat_workspace=root,
        qa_enabled=not args.disabled,
        generation_enabled=True,
        log_level="WARNING",
    )
    asyncio.run(seed(settings))
    app = create_app(settings)
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{page:path}", include_in_schema=False)
    async def frontend(page: str):
        if page == "api" or page.startswith("api/"):
            return FileResponse(dist / "index.html", status_code=404)
        return FileResponse(dist / "index.html")

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
