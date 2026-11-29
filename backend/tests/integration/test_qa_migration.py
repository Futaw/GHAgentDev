"""Execute real Alembic upgrade/downgrade on disposable SQLite or explicit PG."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import event, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from backend.app.conversations.models import ConversationModel, MessageModel, ViewerTurnModel
from backend.app.generation.models import ViewerModel
from backend.app.orm import Base
from backend.app.repositories.models import RepositoryModel


async def test_fresh_and_phase2_upgrade_downgrade_preserves_viewer(tmp_path, monkeypatch):
    url = (
        os.environ.get("QA_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}"
    )
    if not url.startswith("sqlite"):
        assert make_url(url).database.startswith("repospec_qa_test_")
    engine = create_async_engine(url)
    if engine.dialect.name == "sqlite":
        event.listen(
            engine.sync_engine,
            "connect",
            lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"),
        )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    monkeypatch.setenv("DATABASE_URL", url)
    # No logging INI: Alembic fileConfig would disable application loggers in
    # this shared pytest process and invalidate later log-safety assertions.
    config = Config()
    config.set_main_option("script_location", "alembic")
    try:
        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as connection:
            tables = await connection.run_sync(lambda c: inspect(c).get_table_names())
            assert set(["conversations", "viewer_turns", "messages"]).issubset(tables)
            assert not await connection.scalar(select(ConversationModel.id))
            changes = await connection.run_sync(
                lambda c: compare_metadata(MigrationContext.configure(c), Base.metadata)
            )
            assert changes == []
        await asyncio.to_thread(command.downgrade, config, "20261025_0002")
        now = datetime.now(UTC)
        repository_id, viewer_id = uuid4(), uuid4()
        async with engine.begin() as connection:
            await connection.execute(
                RepositoryModel.__table__.insert().values(
                    id=repository_id,
                    owner="example",
                    name="fixture",
                    canonical_github_url="https://github.com/example/fixture",
                    workspace_key=str(repository_id),
                    status="ready",
                    created_at=now,
                    updated_at=now,
                )
            )
            await connection.execute(
                ViewerModel.__table__.insert().values(
                    id=viewer_id,
                    repository_id=repository_id,
                    title="旧Viewer",
                    summary="fixture",
                    document_type="technical_guide",
                    detail_level="standard",
                    target_audience="engineer",
                    theme_slug="editorial",
                    density="compact",
                    content_json={"title": "旧本文"},
                    sanitized_html="<p>旧本文</p>",
                    request="説明",
                    commit_sha="a" * 40,
                    renderer_version="fixture",
                    content_revision=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            before = (await connection.execute(select(ViewerModel.__table__))).mappings().one()
        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as connection:
            after = (await connection.execute(select(ViewerModel.__table__))).mappings().one()
            assert before == after
            for model in [ConversationModel, ViewerTurnModel, MessageModel]:
                assert not await connection.scalar(select(model.id))
        await asyncio.to_thread(command.downgrade, config, "20261025_0002")
        async with engine.connect() as connection:
            after = (await connection.execute(select(ViewerModel.__table__))).mappings().one()
            assert before == after
        # Leave head applied for external catalog inspection; no ordinary DB touched.
        await asyncio.to_thread(command.upgrade, config, "head")
    finally:
        await engine.dispose()
