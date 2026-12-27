"""Exercise the real rename and reverse edge on the private T101 database."""

from argparse import Namespace

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker, engine

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = pytest.mark.tenancy


def test_social_source_identity_and_existing_grants():
    from app.admin.view_modules.sources import SourceAdmin
    from app.core.access_catalog import resource_for
    from app.models import Base, SocialSource, Source
    from app.models.collection import SocialSource as DomainSource

    assert SocialSource is DomainSource is Source is SourceAdmin.model
    assert SocialSource.__name__ == "SocialSource"
    assert SocialSource.__tablename__ == "social_sources"
    assert f"{settings.DB_SCHEMA}.sources" not in Base.metadata.tables
    assert SourceAdmin.identity == "source"
    resource = resource_for(SocialSource)
    assert resource is resource_for("source") is resource_for("social_sources")
    assert resource.key == "collection.source" and resource.model_name == "source"


def _snapshot(conn, table):
    assert table in {"sources", "social_sources"}
    other = "social_sources" if table == "sources" else "sources"
    assert conn.scalar(text(f"SELECT to_regclass('t12_drill.{other}') IS NULL"))
    body = conn.scalar(text("SELECT prosrc FROM pg_proc WHERE oid='t12_drill.guard_task_binding()'::regprocedure"))
    assert f"TG_TABLE_NAME='{table}'" in body and f".{table} WHERE id=NEW.source_id" in body
    assert (
        conn.scalar(text("SELECT table_name FROM t12_drill.model_types WHERE resource_key='collection.source'"))
        == table
    )
    return (
        conn.scalar(text(f"SELECT 't12_drill.{table}'::regclass::oid")),
        conn.scalar(text(f"SELECT pg_get_serial_sequence('t12_drill.{table}', 'id')")),
        conn.execute(text(f"SELECT id, xmin::text FROM t12_drill.{table} ORDER BY id")).all(),
        conn.execute(
            text(f"SELECT oid FROM pg_constraint WHERE confrelid='t12_drill.{table}'::regclass ORDER BY oid")
        ).all(),
        conn.execute(
            text("SELECT id, model_name FROM t12_drill.model_types WHERE resource_key='collection.source'")
        ).one(),
        conn.execute(text("SELECT id, xmin::text FROM t12_drill.permissions ORDER BY id")).all(),
    )


@pytest.mark.asyncio
async def test_populated_round_trip_preserves_rows_guards_and_foreign_keys(drill, workspace, vk_sources):
    cfg = Config("tests/fixtures/historical/alembic.ini", cmd_opts=Namespace(x=[]))
    with engine.connect() as conn, conn.begin():
        assert settings.DB_SCHEMA == "t12_drill"
        assert conn.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        cfg.attributes["connection"] = conn
        head = ScriptDirectory.from_config(cfg).get_current_head()
        before = _snapshot(conn, "social_sources")
        assert set(vk_sources) <= {row.id for row in before[2]} and len(before[3]) == 8
        command.downgrade(cfg, "0188")
        assert _snapshot(conn, "sources") == before
        command.upgrade(cfg, head)
        assert _snapshot(conn, "social_sources") == before


@pytest.mark.parametrize("state", ["old", "mixed"])
@pytest.mark.asyncio
async def test_mixed_build_never_creates_an_empty_shadow_catalog(drill, state):
    from app.core.database import _check_startup_schema
    from app.models import Base

    async with async_session_maker() as db:
        async with db.begin_nested():
            if state == "old":
                await db.execute(text("ALTER TABLE t12_drill.social_sources RENAME TO sources"))
            else:
                await db.execute(text("CREATE TABLE t12_drill.sources(id integer)"))
            conn = await db.connection()
            with pytest.raises(RuntimeError, match="Expected social_sources"):
                await _check_startup_schema(conn)
            if state == "old":
                with pytest.raises(RuntimeError, match="Migrate sources"):
                    await conn.run_sync(Base.metadata.create_all)
                assert await db.scalar(text("SELECT to_regclass('t12_drill.social_sources') IS NULL"))


@pytest.mark.asyncio
async def test_downgrade_refuses_ambiguous_registration_without_touching_sources(drill, vk_sources):
    cfg = Config("tests/fixtures/historical/alembic.ini", cmd_opts=Namespace(x=[]))
    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        before = _snapshot(conn, "social_sources")
        conn.execute(
            text("UPDATE t12_drill.model_types SET table_name='unexpected' WHERE resource_key='collection.source'")
        )
        with pytest.raises(RuntimeError, match="Unexpected social source registration"):
            command.downgrade(cfg, "0188")
        conn.rollback()
        assert _snapshot(conn, "social_sources") == before
