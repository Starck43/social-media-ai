"""Measure output and scan work separately on the private T85 PostgreSQL target."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import literal, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import asyncpg

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.tasks.maintenance import SYSTEM_NAMES, due_schedules
from scripts.rehearse_task_fence import _check_target

NOW = datetime(2026, 12, 15, tzinfo=UTC)


def _baseline(tenant_id):
    # The projection and predicates from tick_maintenance before c970f697.
    return select(MaintenanceSchedule.id, MaintenanceSchedule.next_run_at).where(
        MaintenanceSchedule.tenant_id == tenant_id,
        MaintenanceSchedule.enabled.is_(True),
        MaintenanceSchedule.next_run_at <= NOW,
    )


def _nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


async def _plans(db, label, query):
    """Use real prepared parameters so a partial index cannot pass by literal folding alone."""
    conn = await db.connection()
    compiled = query.compile(dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True})
    values = [
        literal(compiled.params[k]).compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        for k in compiled.positiontup
    ]
    args = ", ".join(map(str, values))
    await conn.exec_driver_sql(f"PREPARE t97 AS {compiled}")
    counts = []
    for mode in ("force_custom_plan", "force_generic_plan"):
        await conn.exec_driver_sql(f"SET LOCAL plan_cache_mode = {mode}")
        sql = f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) EXECUTE t97({args})"
        await conn.exec_driver_sql(sql)
        result = (await conn.exec_driver_sql(sql)).scalar_one()[0]
        plan = result["Plan"]
        scans = [
            (
                n.get("Index Name", n.get("Relation Name")),
                n["Node Type"],
                (n["Actual Rows"] + n.get("Rows Removed by Filter", 0) + n.get("Rows Removed by Index Recheck", 0))
                * n["Actual Loops"],
            )
            for n in _nodes(plan)
            if "Scan" in n["Node Type"] and n["Actual Loops"]
        ]
        print(
            f"PLAN {label} {mode} hits={plan['Shared Hit Blocks']} reads={plan['Shared Read Blocks']} ms={result['Execution Time']} scans={scans}"
        )
        counts.append(max(rows for _, _, rows in scans))
    await conn.exec_driver_sql("DEALLOCATE t97")
    return counts


async def _measure(db, label, query):
    sql = query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    explain = text(f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {sql}")
    result = (await db.scalar(explain))[0]
    plan = result["Plan"]
    nodes = [
        {
            "type": node["Node Type"],
            "index": node.get("Index Name"),
            "rows": node["Actual Rows"],
            "loops": node["Actual Loops"],
            "filtered": node.get("Rows Removed by Filter", 0),
            "rechecked_out": node.get("Rows Removed by Index Recheck", 0),
        }
        for node in _nodes(plan)
    ]
    print(
        label,
        json.dumps(
            dict(
                nodes=nodes, hit=plan["Shared Hit Blocks"], read=plan["Shared Read Blocks"], ms=result["Execution Time"]
            )
        ),
    )
    return plan["Actual Rows"]


@pytest.mark.asyncio
async def test_due_discovery_plans():
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("ANALYZE changes planner statistics; private socket-only T85 cluster required")
    async with async_session_maker() as db:
        await _check_target(db)
        assert await db.scalar(text("SELECT pg_try_advisory_xact_lock(1370093)"))
        assert not await db.scalar(text("SELECT count(*) FROM t12_drill.maintenance_schedules"))
        await db.execute(
            text(
                """
                WITH holder AS (
                    INSERT INTO t12_drill.users (username, email, hashed_password, is_active, role_id)
                    VALUES ('t97-due-holder', 't97-due-holder@example.invalid', 'synthetic', true,
                            (SELECT id FROM t12_drill.roles WHERE codename = 'user'))
                    RETURNING id
                )
                INSERT INTO t12_drill.tenants (id, name, slug, plan_holder_user_id)
                SELECT t.id, 'T97', 't97-' || t.id, holder.id
                FROM generate_series(10001, 12048) AS t(id) CROSS JOIN holder
                """
            )
        )
        await db.execute(
            text(
                """
                INSERT INTO t12_drill.maintenance_schedules
                    (tenant_id, id, name, enabled, definition_hash, next_run_at)
                SELECT id, row_number() OVER (), name, true, 'fixture',
                       CASE WHEN id = 10001 THEN CAST(:future AS timestamptz) ELSE CAST(:due AS timestamptz) END
                FROM generate_series(10001, 12048) AS id
                CROSS JOIN unnest(CAST(:names AS text[])) AS name
                """
            ),
            {"names": sorted(SYSTEM_NAMES), "future": NOW + timedelta(hours=1), "due": NOW},
        )
        await db.execute(
            text(
                """
                INSERT INTO t12_drill.maintenance_schedules
                    (tenant_id, id, name, enabled, definition_hash, next_run_at)
                SELECT 10003, -id, 'unknown-' || id, true, 'fixture', :due
                FROM generate_series(1, 4096) AS id
                """
            ),
            {"due": NOW - timedelta(days=1)},
        )
        await db.execute(text("ANALYZE t12_drill.maintenance_schedules"))
        n = len(SYSTEM_NAMES)
        for tenant, label, expected in ((10001, "idle", 0), (10002, "due", n), (10003, "drift", n + 4096)):
            baseline = _baseline(tenant)
            candidate = due_schedules(tenant, NOW)
            # Warm each plan before collecting both on the same snapshot.
            await db.execute(baseline)
            await db.execute(candidate)
            assert await _measure(db, label + "-old", baseline) == expected
            assert await _measure(db, label + "-new", candidate) == min(expected, n + 1)
            counts = await _plans(db, label, candidate)
            ids = (await db.scalars(candidate)).all()
            old_ids = (await db.scalars(baseline)).all()
            if label == "drift":
                assert set(ids[:n]) == {key for key in old_ids if key > 0} and ids[-1] < 0
                assert max(counts) < 4096, counts
            else:
                assert set(ids) == set(old_ids)
        await db.rollback()
    async with async_session_maker() as db:
        assert not await db.scalar(text("SELECT count(*) FROM t12_drill.maintenance_schedules"))
        assert not await db.scalar(text("SELECT count(*) FROM t12_drill.tenants WHERE slug LIKE 't97-%'"))
