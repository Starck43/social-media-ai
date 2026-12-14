"""Read-only, tenant-scoped AgentTask retirement inventory. No user-defined names, payloads or automatic deletion."""

import argparse
import asyncio
import json

from sqlalchemy import func, select, text

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import AgentAction, AgentTask, DigestRun, DigestSubscription, Job, Source, Tenant
from app.models.planner import LegacyTaskId
from app.models.scheduling.agent_task import MaintenanceSchedule, agent_task_sources
from app.services.planner.legacy_migration import AGENT_NAMESPACE
from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS


def _references(column):
    # The six inbound FKs target a globally unique ID. Count all dependencies,
    # including malformed cross-workspace references, without exposing their data.
    return select(func.count()).where(column == AgentTask.id).correlate(AgentTask).scalar_subquery()


async def inventory(tenant_id):
    if type(tenant_id) is not int or tenant_id <= 0:
        raise ValueError("invalid workspace")
    query = (
        select(
            AgentTask.id,
            AgentTask.is_active,
            AgentTask.name.in_(tuple(DEFAULT_TASKS | RETIRED_SOURCE_DEFAULTS)).label("bootstrap_name"),
            AgentTask.last_run_at.is_not(None).label("has_run"),
            AgentTask.agent_scenario_id.is_not(None).label("has_scenario"),
            LegacyTaskId.resolution,
            _references(agent_task_sources.c.agent_task_id).label("source_links"),
            _references(Source.owner_task_id).label("owned_sources"),
            _references(Job.agent_task_id).label("jobs"),
            _references(AgentAction.agent_task_id).label("actions"),
            _references(DigestRun.agent_task_id).label("digest_runs"),
            _references(DigestSubscription.schedule_id).label("subscriptions"),
        )
        .outerjoin(
            LegacyTaskId,
            (LegacyTaskId.tenant_id == AgentTask.tenant_id)
            & (LegacyTaskId.legacy_namespace == AGENT_NAMESPACE)
            & (LegacyTaskId.legacy_id == AgentTask.id),
        )
        .where(AgentTask.tenant_id == tenant_id)
        .order_by(AgentTask.id)
    )
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION READ ONLY"))
        rows = (await db.execute(query)).mappings()
        return [dict(row) for row in rows]


def _decision(state):
    if not state["matches_definition"]:
        return "hold_mismatch"
    if state["unconfirmed"]:
        return "hold_unconfirmed"
    if state["in_flight"]:
        return "hold_in_flight"
    if state["busy"]:
        return "hold_receipt"
    if state["owner"] == "maintenance":
        return "maintenance"
    if state["enabled"] and state["staged"]:
        return "hold_staged"
    if state["retired_default"]:
        return "review_park" if state["parkable"] else "keep_paused"
    return "review_transfer"


async def schedule_review(tenant_id):
    """Report only allowlisted defaults. This snapshot cannot authorize a handoff."""
    from app.tasks.maintenance import SYSTEM_NAMES, check_guards
    from scripts.transfer_system_schedule import inspect_schedule

    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        raise ValueError("invalid scope")
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await check_guards(db)
        if not await db.scalar(select(Tenant.is_active).where(Tenant.id == tenant_id)):
            raise ValueError("workspace missing or inactive")
        defaults = SYSTEM_NAMES.union(RETIRED_SOURCE_DEFAULTS)
        tasks = dict(
            (
                await db.execute(
                    select(AgentTask.name, AgentTask.id)
                    .where(AgentTask.tenant_id == tenant_id, AgentTask.name.in_(defaults))
                    .order_by(AgentTask.name)
                )
            ).all()
        )
        cursors = await db.scalars(
            select(MaintenanceSchedule.legacy_id).where(MaintenanceSchedule.tenant_id == tenant_id)
        )
        if set(cursors).difference(tasks.values()):
            raise ValueError("unmatched maintenance cursor")
        schedules = []
        for name, task in tasks.items():
            state = await inspect_schedule(db, tenant_id, task)
            schedules.append(
                {
                    "name": name,
                    "decision": _decision(state),
                    **{
                        key: state[key]
                        for key in (
                            "legacy_id",
                            "owner",
                            "enabled",
                            "next_run_at",
                            "in_flight",
                            "unconfirmed",
                            "staged",
                        )
                    },
                }
            )
        return {"tenant_id": tenant_id, "missing": sorted(SYSTEM_NAMES.difference(tasks)), "schedules": schedules}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=int, required=True)
    parser.add_argument("--schedule-review", action="store_true", help="Review system defaults on 0175 or newer")
    args = parser.parse_args()
    tenant = args.tenant_id
    if args.schedule_review:
        with tenant_scope(tenant):
            print(json.dumps(asyncio.run(schedule_review(tenant)), sort_keys=True))
        return
    rows = asyncio.run(inventory(tenant))
    print(json.dumps({"tenant_id": tenant, "schedules": rows}, sort_keys=True))


if __name__ == "__main__":
    main()
