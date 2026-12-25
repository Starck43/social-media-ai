"""Exercise historical mirror refresh and explicit offline replay on PostgreSQL."""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.attributes import flag_modified

from app.core.database import async_session_maker
from app.models import PlannerTask, Source
from app.models.planner import LegacyTaskId, Task, TaskLink
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import LegacyMappingConflict, _agent_fingerprint
from scripts.backfill_legacy_tasks import _parser, _run
from scripts.migrations.schedule_transfer import compatibility_writer
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule, seed_legacy_mirror
from tests.shared.maintenance_storage import observed_sql

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _schedule(db, name, *, payload=None):
    return await create_legacy_schedule(
        session=db, name=name, job_type="collect", cron_expr="@once", is_active=False, payload=payload or {}
    )


@pytest.mark.parametrize("attached", [False, True])
async def test_refresh_locks_one_existing_target_without_assignment_and_rolls_back(workspace, vk_sources, attached):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        human = await task_service.create(CreateTask(title="Human title")) if attached else None
        async with async_session_maker() as db, db.begin():
            row = await _schedule(db, "Issued")
            await seed_source_links(db, row.id, [vk_sources[0]])
            task = await seed_legacy_mirror(
                db, row, owner_user_id=workspace.user.id, attach_to_task_id=human.id if attached else None
            )
            lookup = select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=row.id)
            before = (await db.scalars(lookup)).one()
            original = (task.title_encrypted, task.version, before.source_fingerprint)
        async with async_session_maker() as db:
            current = await db.get(type(row), row.id)
            current.name = "Updated"
            await db.flush()
            with observed_sql() as statements:
                updated = await compatibility_writer.refresh_agent(db, current)
            reads = [sql for sql in statements if "FROM t12_drill.tasks " in sql or "FROM t12_drill.tasks\n" in sql]
            assert len(reads) == 1 and "FOR UPDATE" in reads[0]
            locks = [q for q in statements if "FROM t12_drill.agent_tasks " in q or "FROM t12_drill.agent_tasks\n" in q]
            links = [q for q in statements if "FROM t12_drill.agent_task_sources" in q]
            assert len(locks) == len(links) == 1
            assert "FOR UPDATE" in locks[0] and "tenant_id" in locks[0]
            assert statements.index(locks[0]) < statements.index(links[0]) < statements.index(reads[0])
            assert links[0].count("FOR SHARE") == 2 and "ORDER BY" in links[0]
            assert "t12_drill.agent_tasks" not in links[0]
            assert not any("INSERT INTO" in sql or "task_links" in sql for sql in statements)
            assert updated.id == task.id and updated.owner_user_id == workspace.user.id
            assert updated.title_encrypted == ("Human title" if attached else "Updated")
            assert updated.version == original[1] + (0 if attached else 1)
            saved = (await db.scalars(lookup)).one()
            assert saved.id == before.id and saved.task_id == updated.id and saved.details["attached"] is attached
            assert saved.details["source_ids"] == [vk_sources[0]]
            with pytest.raises(DBAPIError) as source_conflict:
                async with async_session_maker() as other, other.begin():
                    await other.get(Source, vk_sources[0], with_for_update={"nowait": True})
            assert source_conflict.value.orig.sqlstate == "55P03"
            assert saved.source_fingerprint == _agent_fingerprint(current) != original[2]
            with pytest.raises(DBAPIError) as conflict:
                async with async_session_maker() as other, other.begin():
                    await other.get(Task, task.id, with_for_update={"nowait": True})
            assert conflict.value.orig.sqlstate == "55P03"
            await db.rollback()
        async with async_session_maker() as db:
            restored = await db.get(Task, task.id, with_for_update={"nowait": True})
            alias = (await db.scalars(lookup)).one()
            assert (restored.title_encrypted, restored.version, alias.source_fingerprint) == original
            assert await db.scalar(select(TaskLink).filter_by(tenant_id=tenant)) is None


async def test_refresh_rejects_another_sessions_row_before_reading_links(workspace, vk_sources):
    with workspace.scope():
        async with async_session_maker() as seed, seed.begin():
            row = await _schedule(seed, "Original")
            await seed_source_links(seed, row.id, [vk_sources[0]])
            task = await seed_legacy_mirror(seed, row, owner_user_id=workspace.user.id)
        async with async_session_maker() as other, async_session_maker() as writer:
            stale = await other.get(type(row), row.id)
            stale.name = "Foreign session"
            with observed_sql() as sql, pytest.raises(LegacyMappingConflict, match="schedule_unavailable"):
                await compatibility_writer.refresh_agent(writer, stale)
            assert not any("FROM t12_drill.agent_task_sources" in q or "UPDATE t12_drill.tasks " in q for q in sql)
            assert (await writer.get(Task, task.id)).title_encrypted == "Original"
            assert not writer.dirty and not writer.new
            await writer.rollback()


@pytest.mark.parametrize("fault", ["deleted_task", "tombstone", "ambiguous", "array", "attachment"])
async def test_refresh_never_restores_an_unreadable_target(workspace, fault):
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            row = await _schedule(db, "Held")
            task = await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id)
            alias = (await db.scalars(select(LegacyTaskId).filter_by(tenant_id=row.tenant_id, task_id=task.id))).one()
            if fault == "deleted_task":
                task.deleted_at = datetime.now(timezone.utc)
            elif fault == "array":
                alias.details = ["ambiguous"]
            elif fault == "attachment":
                alias.details = {**alias.details, "attached": 0}
                # Python compares False and 0 as equal. Persist the malformed JSON number.
                flag_modified(alias, "details")
            else:
                alias.details = {**alias.details, "deleted": True if fault == "tombstone" else "false"}
            row.name = "Must not be published"
            await db.flush()
            await db.refresh(alias, attribute_names=["details"])
            if fault == "attachment":
                assert type(alias.details["attached"]) is int and alias.details["attached"] == 0
            before = (task.title_encrypted, task.version, alias.details, alias.source_fingerprint)
            with pytest.raises(LegacyMappingConflict, match="canonical_task_missing"):
                await compatibility_writer.refresh_agent(db, row)
            assert not db.dirty and not db.new and not db.deleted
            await db.refresh(alias)
            await db.refresh(task)
            assert (task.title_encrypted, task.version, alias.details, alias.source_fingerprint) == before


async def test_cli_resumes_mixed_backfill_and_reports_the_same_identities(workspace, capsys):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            human = PlannerTask(
                tenant_id=tenant,
                owner_user_id=workspace.user.id,
                title_encrypted="Planner",
                timezone="UTC",
                priority="medium",
                status="todo",
                version=1,
                occurrence_key="once",
                series_template_encrypted="{}",
            )
            db.add(human)
            await db.flush()
            payload = {"planner_reference": {"tenant_id": tenant, "task_id": human.id}}
            first = await _schedule(db, "First", payload=payload)
            second = await _schedule(db, "Second", payload=payload)
            unknown = await _schedule(db, "Unproven")
        args = ["--tenant-id", str(tenant)]
        capsys.readouterr()
        assert await _run(_parser().parse_args([*args, "--batch-size", "1", "--once"])) == 0
        paused = json.loads(capsys.readouterr().out)
        assert paused["status"] == "paused" and paused["processed"] == 1
        assert paused["planner_cursor"] == human.id and paused["agent_cursor"] == 0
        resume = _parser().parse_args([*args, "--run-id", str(paused["run_id"]), "--report"])
        assert await _run(resume) == 0
        result, *records = map(json.loads, capsys.readouterr().out.splitlines())
        assert result["status"] == "completed" and result["run_id"] == paused["run_id"]
        assert len(records) == 4
        by_id = {(r["namespace"], r["legacy_id"]): r for r in records}
        planner = by_id["planner", human.id]["task_id"]
        children = {by_id["agent", item.id]["task_id"] for item in (first, second)}
        assert len(children) == 2 and None not in children and planner not in children
        held = by_id["agent", unknown.id]
        assert held["task_id"] is None and held["reason"] == "owner_unproven"
        assert await _run(resume) == 0
        replay, *again = map(json.loads, capsys.readouterr().out.splitlines())
        assert replay["processed"] == 0 and again == records
        async with async_session_maker() as db:
            links = (await db.scalars(select(TaskLink).filter_by(tenant_id=tenant))).all()
            assert len(links) == 2 and {link.from_task_id for link in links} == children
            assert all(link.to_task_id == planner and link.relation == "execution_for" for link in links)
            saved = (await db.scalars(select(Task).filter_by(tenant_id=tenant))).all()
            assert {task.id for task in saved} == {planner, *children}
            assert all(task.owner_user_id == workspace.user.id for task in saved)
