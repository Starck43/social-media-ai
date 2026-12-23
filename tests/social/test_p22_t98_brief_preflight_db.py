"""Inspect real signed, settled and unsettled Inbox evidence without writes."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import event, select

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.models import MorningBriefOccurrence, NotificationDelivery, TenantUser
from app.services.social import brief_writer
from app.services.social.native_morning_brief import admit_due, save_settings
from scripts.inspect_brief_custody import BriefPreflight, inspect_brief_custody
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_delivery import configure_schedule
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_brief_custody_db import BEFORE, DEFINITION, DUE, LATE, NEXT, _execute
from tests.social.test_p22_t98_brief_custody_db import isolated as isolated

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _inspect(tenant, user, *, as_of, observed_due):
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement.strip().upper())

    engine = async_engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = await inspect_brief_custody(tenant, user, as_of=as_of, observed_due=observed_due)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements and statements[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    assert all(statement.startswith("SELECT ") for statement in statements[1:])
    return result


async def test_legacy_unused_pending_and_settled_same_signed_definition(isolated, brief_world):
    tenant, user = brief_world.tenants[0].id, brief_world.users[0].id
    with owner_scope(brief_world):
        alias = await configure_schedule(tenant, user, **DEFINITION, channel="inbox", notify_confirmed=True, now=BEFORE)
        assert await _inspect(tenant, user, as_of=BEFORE, observed_due=DUE) == BriefPreflight(
            "EVIDENCE_ONLY", "matching_due", "legacy", DUE, "unused"
        )
        assert await _inspect(tenant, user, as_of=BEFORE, observed_due=NEXT) == BriefPreflight("HOLD", "due_changed")
        admitted = await LegacyAdmission()._admit_task_run(alias.id, now=LATE, scheduled=True, expected_next_run_at=DUE)
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "HOLD", "predecessor_unsettled"
        )
        await _execute(admitted["job"].id, now=LATE)
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "EVIDENCE_ONLY", "matching_due", "legacy", NEXT, "settled"
        )
    with owner_scope(brief_world, user_index=1):
        assert await inspect_brief_custody(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "HOLD", "recipient_unavailable"
        )


async def test_native_unused_pending_settled_and_unknown_external_history(isolated, brief_world):
    tenant, user = brief_world.tenants[0].id, brief_world.users[0].id
    with owner_scope(brief_world):
        row = await save_settings(
            user_id=user, expected_revision=0, enabled=True, inbox_consent=True, now=BEFORE, **DEFINITION
        )
        assert await _inspect(tenant, user, as_of=BEFORE, observed_due=DUE) == BriefPreflight(
            "EVIDENCE_ONLY", "matching_due", "native", DUE, "unused"
        )
        job = await admit_due(row.id, DUE, now=LATE)
        assert job is not None
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "HOLD", "predecessor_unsettled"
        )
        notification = await _execute(job, now=LATE)
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "EVIDENCE_ONLY", "matching_due", "native", NEXT, "settled"
        )
    async with async_session_maker() as db, db.begin():
        slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, job_id=job))
        issued = slot.intent_token
        slot.intent_token = ""
    with owner_scope(brief_world):
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "HOLD", "native_window_unproven"
        )
    # A synthetic conflicting history marker, not a provider call or a retry.
    async with async_session_maker() as db, db.begin():
        slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, job_id=job))
        slot.intent_token = issued
        db.add(
            NotificationDelivery(
                tenant_id=tenant,
                notification_id=notification,
                user_id=user,
                channel="telegram",
                state="unknown",
                next_attempt_at=LATE,
            )
        )
    with owner_scope(brief_world):
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "HOLD", "external_history_present"
        )
    async with async_session_maker() as db, db.begin():
        membership = await db.scalar(select(TenantUser).filter_by(tenant_id=tenant, user_id=user, channel="web"))
        membership.is_active = False
    with owner_scope(brief_world):
        assert await _inspect(tenant, user, as_of=LATE, observed_due=NEXT) == BriefPreflight(
            "HOLD", "recipient_unavailable"
        )


async def test_existing_legacy_gap_cursor_is_not_reinterpreted_as_next_native_day(isolated, brief_world):
    tenant, user = brief_world.tenants[0].id, brief_world.users[0].id
    before = datetime(2026, 3, 28, 8, tzinfo=timezone.utc)
    with owner_scope(brief_world):
        alias = await configure_schedule(
            tenant,
            user,
            local_time="02:30",
            timezone_name="Europe/Berlin",
            days=2,
            channel="inbox",
            notify_confirmed=True,
            now=before,
        )
        assert await _inspect(tenant, user, as_of=before, observed_due=alias.next_run_at) == BriefPreflight(
            "HOLD", "cadence_disagreement"
        )


async def test_preflight_refuses_outside_fixture_before_access(monkeypatch):
    monkeypatch.setattr(settings, "DB_SCHEMA", "public")
    assert await inspect_brief_custody(1, 2, as_of=BEFORE, observed_due=DUE) == BriefPreflight(
        "HOLD", "private_fixture_required"
    )


async def test_inbox_preflight_cannot_prove_writer_through_missing_aliases(isolated, brief_world):
    from tests.shared.maintenance_storage import without_schedules

    tenant, user = brief_world.tenants[0].id, brief_world.users[0].id
    with owner_scope(brief_world):
        await save_settings(
            user_id=user, expected_revision=0, enabled=True, inbox_consent=True, now=BEFORE, **DEFINITION
        )
        before = await _inspect(tenant, user, as_of=BEFORE, observed_due=DUE)
        assert before == BriefPreflight("EVIDENCE_ONLY", "matching_due", "native", DUE, "unused")
        for sealed in (True, False):
            async with without_schedules(seal=sealed):
                assert await _inspect(tenant, user, as_of=BEFORE, observed_due=DUE) == BriefPreflight(
                    "HOLD", "writer_identity_unbound"
                )
            assert await _inspect(tenant, user, as_of=BEFORE, observed_due=DUE) == before


async def test_orphan_enrollment_is_not_an_unused_native_setting(isolated, brief_world, monkeypatch):
    monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", True)
    tenant, user = brief_world.tenants[0].id, brief_world.users[0].id
    with owner_scope(brief_world):
        alias = await configure_schedule(tenant, user, **DEFINITION, channel="inbox", notify_confirmed=True, now=BEFORE)
        await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        async with async_session_maker() as db, db.begin():
            await db.delete(alias)
        assert await _inspect(tenant, user, as_of=BEFORE, observed_due=DUE) == BriefPreflight(
            "HOLD", "writer_identity_unbound"
        )
