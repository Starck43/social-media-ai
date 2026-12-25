"""Private selected-source handoff shared by command and scheduler drills."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
from app.services.billing.payer import (
    configure_current_personal_account,
    consent_current_user_as_task_payer,
    resolve_scheduled_task_payer,
)
from app.services.planner.legacy_migration import _agent_fingerprint, project_legacy_task
from app.services.task_creation import prepare_task_plan_create
from app.tasks.cron import next_run_at
from scripts.rehearse_collect_handoff import switch
from scripts.rehearse_task_fence import _check_target
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.legacy_schedules import schedule_rows
from tests.shared.legacy_task_creation import create_task_with_sources
from tests.shared.legacy_task_edits import update_legacy_schedule
from tests.shared.payer_cleanup import purge_task_payer_consents


@pytest.fixture
async def drill(workspace, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("schedule transfer requires private t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
    yield
    await purge_tenant_audit_events(workspace.tenants[0].id)
    await purge_task_payer_consents(workspace.tenants[0].id)
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == workspace.user.id))


async def prepare_collection(workspace, source_id):
    tenant = workspace.tenants[0].id
    zone = "Europe/Kirov"
    cron = f"0 {(datetime.now(ZoneInfo(zone)).hour + 2) % 24} * * *"
    pin = {"mode": "api"}
    prepared = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": [source_id],
            # This drill ticks a future occurrence. Always include a completed UTC day,
            # even if the next scheduled date is already tomorrow in Kirov.
            "window": {"type": "rolling", "days": 3},
            "vk_access": pin,
            "trigger": {"type": "schedule", "cron": cron, "timezone": zone},
        },
        job_type="collect",
    )
    due = next_run_at(cron, zone, after=datetime.now(timezone.utc))
    schedule = await create_task_with_sources(
        task_values=dict(
            name="Synthetic collection",
            job_type="collect",
            cron_expr=cron,
            payload=prepared.payload,
            is_active=True,
            next_run_at=due,
        ),
        source_ids=[source_id],
        tenant_id=tenant,
    )
    await configure_current_personal_account("5")
    with pytest.raises(PersonalBillingUnavailable, match="consent"):
        await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)
    await consent_current_user_as_task_payer(schedule.id)
    await update_legacy_schedule(schedule.id, name="Edited collection")
    projection = await project_legacy_task(tenant, "agent", schedule.id)
    assert projection.title == "Edited collection"
    row = await schedule_rows.get(id=schedule.id)
    return schedule.id, dict(
        expected_task_id=projection.id,
        expected_version=projection.version,
        expected_fingerprint=_agent_fingerprint(row),
    )


async def switch_collection(workspace, source_id):
    schedule_id, expected = await prepare_collection(workspace, source_id)
    return schedule_id, await switch(schedule_id, **expected)
