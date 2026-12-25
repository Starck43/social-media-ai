"""Operator reports and private handoff must survive retirement without touching the old mapper."""

import runpy
from pathlib import Path

import pytest
from sqlalchemy import text

from app.core.database import async_session_maker
from app.services.planner.legacy_migration import LegacyMappingConflict
from app.tasks.schedule_storage import ScheduleRetired
from scripts.inspect_legacy_tasks import admission_audit, brief_writer_audit, inventory, schedule_review
from scripts.inspect_task_billing import billing_review
from scripts.rehearse_collect_handoff import _locked, review
from scripts.rehearse_source_ownership import inspect_lane
from tests.shared.maintenance_storage import (
    committed_contraction,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "tool",
    [
        "inspect_legacy_tasks",
        "inspect_task_billing",
        "inspect_brief_custody",
        "transfer_system_schedule",
        "rehearse_collect_handoff",
        "rehearse_source_ownership",
    ],
)
async def test_operator_entry_points_import_without_loading_schedules(tool):
    with observed_schedule_imports() as imports:
        runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts" / f"{tool}.py"))
    assert not imports


async def test_collection_handoff_refuses_damaged_storage_before_reading_aliases(drill, workspace):
    with workspace.scope():
        async with without_schedules(), async_session_maker() as db, db.begin():
            with observed_schedule_imports() as imports, pytest.raises(RuntimeError, match="maintenance guard missing"):
                await _locked(db, 1)
            assert not imports
            assert await db.scalar(text("SELECT 1")) == 1


@pytest.mark.parametrize("committed", [False, True])
async def test_retired_operator_reports_and_private_holds_survive_restoration(drill, workspace, committed):
    import os

    if committed and not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable contraction clone")
    tenant = workspace.tenants[0].id
    pins = dict(expected_task_id=1, expected_version=1, expected_fingerprint="a" * 64)

    async def reports():
        return (
            await admission_audit(tenant),
            await brief_writer_audit(tenant),
            await schedule_review(tenant),
            (await billing_review(tenant))["references"],
        )

    with workspace.scope():
        before = await reports()
        assert await inventory(tenant) == []
        absent = {"status": "hold", "reason": "standalone_required"}
        assert await review(1, **pins) == absent
        async with committed_contraction() if committed else without_schedules(seal=True):
            with observed_schedule_imports() as imports, observed_sql() as sql:
                assert await reports() == before
                with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                    await inventory(tenant)
                with pytest.raises(LegacyMappingConflict, match="0176_required"):
                    await inspect_lane(1, source_id=1, **pins)
                async with async_session_maker() as db, db.begin():
                    with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                        await _locked(db, 1)
                    assert await db.scalar(text("SELECT 1")) == 1
                assert await review(1, **pins) == {"status": "hold", "reason": "authority_unavailable"}
            assert not imports
            for relation in ("agent_tasks", "agent_task_sources"):
                assert all(f"FROM t12_drill.{relation}" not in query for query in sql)
        assert await reports() == before
        assert await inventory(tenant) == []
        assert await review(1, **pins) == absent
