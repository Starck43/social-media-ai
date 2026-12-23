"""Issued Inbox links outlive Job retention but cannot authorize a new writer."""

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Job, MorningBriefOccurrence, Notification
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.social.native_brief_intent import NATIVE_EVENT
from tests.shared.delivery_retention import expire_first_delivery, payer_snapshot
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_enqueue import tick_tenant
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_brief_custody_db import DUE, NEXT
from tests.social.test_p22_t98_brief_writer_db import _opened
from tests.social.test_p22_t98_protected_brief_db import DAY, THIRD, _alias, _enroll, _native, _reverse
from tests.social.test_p22_t98_protected_brief_db import lane as lane
from tests.social.test_p22_t98_protected_brief_db import protected_target as protected_target

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("predecessor", [False, True], ids=["native", "legacy"])
@pytest.mark.parametrize("restored", [False, True])
async def test_signed_brief_expiry_holds_writer_and_preserves_inbox(lane, predecessor, restored):
    case = lane
    alias, prior = await _alias(case, predecessor=predecessor)
    payer = await payer_snapshot(case.tenant, alias.id, case.user, case.accounts[0])
    sid = await _enroll(case, alias)
    events = []
    if predecessor:
        events.append((prior, ("social_morning_brief", alias.id), DUE - DAY))
    for day, due in enumerate((DUE, NEXT)):
        slot, event = await _native(case, sid, day)
        events.append((event, (NATIVE_EVENT, slot), due))

    async def inbox():
        with owner_scope(case.world):
            return [
                await _opened(case.tenant, case.user, event, expected_origin=origin, due=due)
                for event, origin, due in events
            ]

    issued = await inbox()
    async with async_session_maker() as db:
        writer = await db.get(MorningBriefWriter, (case.tenant, case.user))
        jobs = list(
            await db.scalars(
                select(MorningBriefOccurrence.job_id)
                .filter_by(tenant_id=case.tenant, settings_id=sid)
                .order_by(MorningBriefOccurrence.due_at)
            )
        )
        assert len(jobs) == 2 and jobs[-1] == writer.claim_job_id
        if predecessor:
            jobs.insert(0, writer.legacy_predecessor_job_id)
        assert (writer.alias_id, writer.next_due_at, writer.writer) == (alias.id, THIRD, "native")
    if restored:
        assert await _reverse(case) == sid
    await expire_first_delivery(case.tenant, jobs[0], jobs[1])
    if not restored:
        with pytest.raises(PermissionError, match="^brief_writer_old_authority_unproven$"):
            await _reverse(case)
    with tenant_scope(case.tenant):
        stats = await tick_tenant(case.tenant, now=THIRD, tz="Europe/Kirov")
        assert stats == {"due": int(restored), "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        writer = await db.get(MorningBriefWriter, (case.tenant, case.user))
        saved = await db.get(type(alias), alias.id)
        assert saved.payload == alias.payload and saved.is_active == restored
        assert saved.next_run_at == (THIRD if restored else None)
        assert writer.next_due_at == THIRD
        assert (writer.writer, writer.generation, writer.claim_job_id) == (
            ("legacy", 2, None) if restored else ("native", 1, jobs[-1])
        )
        assert set(await db.scalars(select(Job.id).filter_by(tenant_id=case.tenant))) == set(jobs[1:])
        delivered = await db.scalars(
            select(Notification.id).where(
                Notification.tenant_id == case.tenant,
                Notification.related_entity_type.in_(("social_morning_brief", NATIVE_EVENT)),
            )
        )
        assert set(delivered) == {event for event, _, _ in events}
    assert await inbox() == issued
    assert await payer_snapshot(case.tenant, alias.id, case.user, case.accounts[0]) == payer
