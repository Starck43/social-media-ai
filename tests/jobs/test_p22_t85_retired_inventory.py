"""Distinguish historical drills from guarded, retired storage without reading tenant data."""

import pytest
from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker
from scripts.inspect_legacy_tasks import _pre_maintenance_revision, _retired_storage_dependencies, storage_review
from scripts.ops.preflight_db_upgrade import release_chain
from scripts.rehearse_task_fence import _check_target
from tests.shared.maintenance_storage import contract_schedules, observed_sql, without_schedules


def test_initial_markers_never_allow_the_pre_maintenance_inventory():
    assert _pre_maintenance_revision("0119")
    assert _pre_maintenance_revision("0174")
    for marker in [*release_chain(), "0118", "0175", "0189", "0191", "012x", "012", "01500"]:
        assert not _pre_maintenance_revision(marker)


@pytest.mark.asyncio
@pytest.mark.tenancy
@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
async def test_retirement_report_requires_complete_guards_and_no_routine_leads():
    async with async_session_maker() as db:
        await _check_target(db)
        before = await storage_review()
        assert before["catalog_matches"] and before["foreign_keys"] == 6
        with observed_sql() as statements:
            historical = await storage_review(retired=True)
        assert historical == {**before, "catalog_matches": False, "profile": "retired"}
        assert any("REPEATABLE READ READ ONLY" in statement for statement in statements)
        async with without_schedules(seal=True):
            assert not (await storage_review(retired=True))["catalog_matches"]

        point = await db.begin_nested()
        await contract_schedules(db)
        expected = {
            "profile": "retired",
            "stores": 0,
            "foreign_keys": 0,
            "triggers": 0,
            "routine_leads": 0,
            "other_normal_dependencies": 0,
            "catalog_matches": True,
        }
        assert await _retired_storage_dependencies(db) == expected
        damage = await db.begin_nested()
        await db.execute(text("ALTER TABLE t12_drill.digest_runs DROP CONSTRAINT t101_no_run"))
        assert await _retired_storage_dependencies(db) == {**expected, "catalog_matches": False}
        await damage.rollback()
        await db.execute(
            text(
                """
            CREATE FUNCTION t12_drill.stale_schedule_reader() RETURNS bigint LANGUAGE plpgsql AS $$
            BEGIN RETURN (SELECT count(*) FROM t12_drill.agent_tasks); END $$"""
            )
        )
        assert await _retired_storage_dependencies(db) == {**expected, "routine_leads": 1, "catalog_matches": False}
        await point.rollback()
    assert await storage_review() == before


@pytest.mark.asyncio
@pytest.mark.tenancy
@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
@pytest.mark.parametrize(
    "damage",
    [
        (
            "ALTER TABLE t12_drill.maintenance_schedules RENAME TO original_cursors",
            "CREATE VIEW t12_drill.maintenance_schedules AS SELECT * FROM t12_drill.original_cursors",
        ),
        (
            "ALTER TABLE t12_drill.maintenance_schedules RENAME TO original_cursors",
            "CREATE TABLE t12_drill.maintenance_schedules (id integer PRIMARY KEY)",
        ),
        ("ALTER TABLE t12_drill.maintenance_schedules DROP COLUMN last_job_id",),
        ("ALTER TABLE t12_drill.maintenance_schedules ALTER COLUMN next_run_at DROP NOT NULL",),
        ("ALTER TABLE t12_drill.maintenance_schedules ALTER COLUMN definition_hash TYPE varchar(128)",),
        ("ALTER TABLE t12_drill.maintenance_schedules DROP CONSTRAINT uq_maintenance_workspace_name",),
        ("ALTER TABLE t12_drill.maintenance_schedules DROP CONSTRAINT maintenance_schedules_tenant_id_fkey",),
    ],
    ids=["view", "placeholder", "lost-receipt", "nullable-due", "hash-type", "duplicate-owners", "tenant-fk"],
)
async def test_retirement_requires_physical_maintenance_cursors(damage):
    async with async_session_maker() as db:
        await _check_target(db)
        point = await db.begin_nested()
        await contract_schedules(db)
        assert (await _retired_storage_dependencies(db))["catalog_matches"]
        for statement in damage:
            await db.execute(text(statement))
        assert not (await _retired_storage_dependencies(db))["catalog_matches"]
        await point.rollback()
    assert (await storage_review())["catalog_matches"]
