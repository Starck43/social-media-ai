"""Read-only retirement evidence. Counts never establish consent or authorize a switch."""

import argparse
import asyncio
import json

from sqlalchemy import func, select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import Job, PersonalLLMDispatch, TaskBillingPayer
from app.models.llm.llm_attempt import LLMAttempt
from app.models.llm.llm_dispatch_receipt import LLMDispatchReceipt
from scripts.migrations.schedule_archive import history_schedule


async def _counts(db, tenant_id):
    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        raise ValueError("invalid scope")
    schedule = await history_schedule(db, tenant_id)
    report = {}
    for model in (TaskBillingPayer, LLMAttempt, LLMDispatchReceipt, PersonalLLMDispatch):
        # Start from retained rows, including references whose original schedule is gone.
        ref = model.agent_task_id
        direct = func.count().filter(ref.is_not(None))
        # A sealed store cannot resolve any historical reference. Keep the
        # original counts even when no schedule can be consulted.
        unresolved = direct.filter(schedule.id.is_(None)) if schedule is not None else direct
        statement = (
            select(direct.label("direct"), unresolved.label("unresolved_direct"))
            .select_from(model)
            .where(model.tenant_id == tenant_id)
        )
        if schedule is not None:
            statement = statement.outerjoin(schedule, (schedule.id == ref) & (schedule.tenant_id == tenant_id))
        if model is not TaskBillingPayer:
            # Job linkage is independent evidence. Never fill in a missing payer or rewrite a receipt.
            linked = Job.agent_task_id.is_not(None)
            statement = statement.outerjoin(Job, (Job.id == model.job_id) & (Job.tenant_id == tenant_id)).add_columns(
                func.count().filter(linked, ref.is_(None)).label("via_job_only"),
                func.count().filter(linked, ref != Job.agent_task_id).label("conflicting"),
                func.count().filter(model.job_id.is_not(None), Job.id.is_(None)).label("unresolved_job"),
            )
        report[model.__tablename__] = dict((await db.execute(statement)).mappings().one())
    return report


async def billing_review(tenant_id):
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        counts = await _counts(db, tenant_id)
        # PostgreSQL does not track all relations mentioned in PL/pgSQL function bodies.
        # This is a textual lead count, not proof that dynamic SQL is absent.
        routines = await db.scalar(
            text(
                """
            SELECT count(*) FROM pg_catalog.pg_proc
            WHERE pronamespace = CAST(:schema AS regnamespace)
              AND prosrc ~* 'agent_tasks|agent_task_sources'
        """
            ),
            {"schema": settings.DB_SCHEMA},
        )
        return {"tenant_id": tenant_id, "references": counts, "schema_routine_matches": routines}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=int, required=True)
    tenant = parser.parse_args().tenant_id
    with tenant_scope(tenant):
        print(json.dumps(asyncio.run(billing_review(tenant)), sort_keys=True))


if __name__ == "__main__":
    main()
