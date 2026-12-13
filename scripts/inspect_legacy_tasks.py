"""Read-only, tenant-scoped AgentTask retirement inventory. No names, payloads or automatic deletion."""

import argparse
import asyncio
import json

from sqlalchemy import func, select, text

from app.core.database import async_session_maker
from app.models import AgentAction, AgentTask, DigestRun, DigestSubscription, Job, Source
from app.models.planner import LegacyTaskId
from app.models.scheduling.agent_task import agent_task_sources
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=int, required=True)
    tenant = parser.parse_args().tenant_id
    rows = asyncio.run(inventory(tenant))
    print(json.dumps({"tenant_id": tenant, "schedules": rows}, sort_keys=True))


if __name__ == "__main__":
    main()
