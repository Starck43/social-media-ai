"""Committed synthetic legacy/native writer transitions on private PostgreSQL."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim
from app.jobs.dispatcher import _execute_claimed
from app.jobs.handlers import HANDLERS
from app.jobs.progress import ProgressSession, bind, unbind
from app.models import Job, MorningBriefOccurrence, MorningBriefSettings, Notification, NotificationReceipt
from app.models.managers.job_manager import JobManager
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.social import brief_writer
from app.services.social.brief_history import _message_token, delivered_window
from app.services.social.brief_schedule import schedule_for_task
from app.services.social.native_brief_intent import NATIVE_EVENT
from app.services.social.native_morning_brief import admit_due, save_settings
from app.services.tenancy.limits import enabled_schedule_count
from scripts.inspect_legacy_tasks import brief_writer_audit
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_brief_dispatch import execute_comparison_job, publish_dispatch
from tests.shared.legacy_delivery import configure_schedule
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import committed_contraction, without_schedules
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_brief_custody_db import BEFORE, DEFINITION, DUE, LATE, NEXT, _execute, _receipt
from tests.social.test_p22_t98_brief_custody_db import isolated as isolated

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def pilot(isolated, brief_world, monkeypatch):
    monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", True)
    return brief_world, brief_world.tenants[0].id, brief_world.users[0].id


async def _state(tenant, user):
    async with async_session_maker() as db:
        return await db.get(MorningBriefWriter, (tenant, user))


async def _legacy_tick(alias, due, now):
    return await LegacyAdmission()._admit_task_run(alias, now=now, scheduled=True, expected_next_run_at=due)


async def _configure(tenant, user, before=BEFORE):
    return await configure_schedule(tenant, user, **DEFINITION, channel="inbox", notify_confirmed=True, now=before)


async def _opened(tenant, user, notification_id, *, expected_origin, due):
    event = await _receipt(tenant, notification_id, user)
    token = _message_token(event)
    opened = await delivered_window(tenant, user, token=token)
    assert opened.origin == expected_origin
    assert (opened.start, opened.end) == ((due - timedelta(days=1)).date(), due.date())
    assert await delivered_window(tenant, user, notification_id=notification_id) == opened
    return event.message, opened


async def test_writer_audit_retains_held_references_in_their_own_workspace(pilot):
    world, tenant, user = pilot
    other = world.tenants[1].id
    empty = dict(references=0, legacy=0, native=0, hold=0, claimed=0)

    def audit_cli(workspace, expected_exit):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "scripts.inspect_legacy_tasks",
                "--tenant-id",
                str(workspace),
                "--brief-writer-audit",
            ],
            env={**os.environ, "POSTGRES_URL": settings.POSTGRES_URL, "DB_SCHEMA": settings.DB_SCHEMA},
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == expected_exit
        return json.loads(result.stdout)

    with owner_scope(world):
        with pytest.raises(ValueError, match="invalid scope"):
            await brief_writer_audit(other)
        with tenant_scope(bypass=True), pytest.raises(ValueError, match="invalid scope"):
            await brief_writer_audit(tenant)
        assert await brief_writer_audit(tenant) == empty
        await _configure(tenant, user)
        await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        assert await brief_writer_audit(tenant) == {**empty, "references": 1, "native": 1}
        await save_settings(
            user_id=user, expected_revision=1, enabled=False, inbox_consent=False, now=BEFORE, **DEFINITION
        )
        assert audit_cli(tenant, 1) == {**empty, "references": 1, "hold": 1}
        assert audit_cli(other, 0) == empty


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("enrolled", [False, True])
async def test_removed_alias_is_not_a_new_handoff_or_an_enrolled_writer(pilot, committed, enrolled):
    """An enrolled identity must not be mistaken for an ordinary native setting."""
    if committed and not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named private contraction clone")
    world, tenant, user = pilot
    with owner_scope(world):
        if not enrolled:
            async with committed_contraction() if committed else without_schedules(seal=True):
                with pytest.raises(PermissionError, match="brief_writer_alias_unproven"):
                    await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
                assert await _state(tenant, user) is None
            return

        alias = await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        # The writer identity deliberately survives a detached alias.
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(AgentTask, alias.id))
        async with committed_contraction() if committed else without_schedules(seal=True):
            assert await brief_writer_audit(tenant) == dict(references=1, legacy=0, native=1, hold=0, claimed=0)
            with pytest.raises(PermissionError, match="brief_writer_alias_unproven"):
                await admit_due(sid, DUE, now=LATE)
            with pytest.raises(PermissionError, match="brief_writer_alias_unproven"):
                await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE, reverse=True)
        selected = await _state(tenant, user)
        assert (selected.writer, selected.alias_id, selected.generation) == ("native", alias.id, 1)
        assert (selected.next_due_at, selected.claim_job_id) == (DUE, None)
        async with async_session_maker() as db:
            assert (await db.get(MorningBriefSettings, sid)).next_due_at == DUE
            assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant)) is None
            assert await db.scalar(select(MorningBriefOccurrence.id).filter_by(tenant_id=tenant)) is None
            assert await db.scalar(select(Notification.id).filter_by(tenant_id=tenant)) is None


async def test_dormant_non_enrolled_old_path_and_unsupported_plan_guard(pilot, monkeypatch):
    world, tenant, user = pilot
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    with owner_scope(world), pytest.raises(PermissionError, match="fixture_disabled"):
        await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
    assert await _state(tenant, user) is None
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", False)
    with owner_scope(world):
        alias = await _configure(tenant, user)
        assert alias.next_run_at == DUE
        admitted = await _legacy_tick(alias.id, DUE, LATE)
        notification = await _execute(admitted["job"].id, now=LATE)
        await _opened(tenant, user, notification, expected_origin=("social_morning_brief", alias.id), due=DUE)
    assert await _state(tenant, user) is None


async def test_reverse_unused_restores_identical_due_and_publishes_once_on_old_path(pilot, monkeypatch):
    world, tenant, user = pilot
    with owner_scope(world):
        alias = await _configure(tenant, user)
        assert await enabled_schedule_count(tenant) == 1
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        data = await _state(tenant, user)
        assert (data.writer, data.generation, data.next_due_at) == ("native", 1, DUE)
        assert await enabled_schedule_count(tenant) == 1
        assert await _legacy_tick(alias.id, DUE, LATE) is None
        with pytest.raises(PermissionError, match="configuration_held"):
            await _configure(tenant, user)
        monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", False)
        with pytest.raises(PermissionError, match="fixture_disabled"):
            await admit_due(sid, DUE, now=LATE)
        assert await _legacy_tick(alias.id, DUE, LATE) is None
        monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", True)
        await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE, reverse=True)
        data = await _state(tenant, user)
        assert (data.writer, data.generation, data.next_due_at) == ("legacy", 2, DUE)
        assert await enabled_schedule_count(tenant) == 1
        assert await brief_writer_audit(tenant) == dict(references=1, legacy=1, native=0, hold=0, claimed=0)
        assert await admit_due(sid, DUE, now=LATE) is None
        admitted = await _legacy_tick(alias.id, DUE, LATE)
        assert admitted is not None
        notification = await _execute(admitted["job"].id, now=LATE)
        await _opened(tenant, user, notification, expected_origin=("social_morning_brief", alias.id), due=DUE)
        assert await _legacy_tick(alias.id, DUE, LATE) is None


async def test_contended_native_slot_then_confirmed_reverse_preserves_both_receipts(pilot):
    world, tenant, user = pilot
    prior_due = DUE - timedelta(days=1)
    with owner_scope(world):
        alias = await _configure(tenant, user, BEFORE - timedelta(days=1))
        old = await _legacy_tick(alias.id, prior_due, LATE - timedelta(days=1))
        acquired = await JobManager.claim_job(old["job"].id, now=LATE - timedelta(days=1))
        assert acquired is not None and acquired.agent_task_id == alias.id
        prior_claim = JobClaim.capture(acquired)
        original_delivery = await execute_comparison_job(acquired)
        assert original_delivery["result"]["status"] == "queued"
        old_id = original_delivery["result"]["notification_id"]
        old_history = await _opened(
            tenant, user, old_id, expected_origin=("social_morning_brief", alias.id), due=prior_due
        )
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        one, two, old = await asyncio.gather(
            admit_due(sid, DUE, now=LATE), admit_due(sid, DUE, now=LATE), _legacy_tick(alias.id, DUE, LATE)
        )
        assert old is None and (one is None) != (two is None)
        assert await brief_writer_audit(tenant) == dict(references=1, legacy=0, native=1, hold=0, claimed=1)
        job_id = one or two
        selected = await _state(tenant, user)
        assert (selected.claim_job_id, selected.claim_generation, selected.next_due_at) == (job_id, 1, NEXT)
        with pytest.raises(PermissionError, match="receipt_unsettled"):
            await brief_writer.move_writer(user, expected_due=NEXT, now=LATE, reverse=True)
        job = await JobManager.claim_job(job_id, now=LATE)
        assert job is not None and job.agent_task_id is None
        old_claim = JobClaim.capture(job)
        outcome = await _execute_claimed(job)
        assert outcome["result"]["status"] == "queued"
        native_id = outcome["result"]["notification_id"]
        async with async_session_maker() as db:
            slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, job_id=job_id))
        original_slot = (slot.id, slot.settings_id, slot.intent_token, slot.notification_id)
        native_history = await _opened(tenant, user, native_id, expected_origin=(NATIVE_EVENT, slot.id), due=DUE)

        await brief_writer.move_writer(user, expected_due=NEXT, now=LATE, reverse=True)
        restored = await _state(tenant, user)
        assert (restored.writer, restored.generation, restored.next_due_at, restored.claim_job_id) == (
            "legacy",
            2,
            NEXT,
            None,
        )
        capture = bind(ProgressSession(old_claim))
        try:
            with pytest.raises(PermissionError, match="stale_generation"):
                brief_writer._require_claim(restored, job_id)
        finally:
            unbind(capture)

        assert await _legacy_tick(alias.id, DUE, LATE) is None
        assert await admit_due(sid, NEXT, now=NEXT) is None
        successor = await _legacy_tick(alias.id, NEXT, NEXT)
        assert successor is not None and successor["job"].agent_task_id == alias.id
        # A previously acquired old writer reaches the normal final publication
        # boundary late with its own unchanged original signed window.
        stale = bind(ProgressSession(prior_claim))
        try:
            with pytest.raises(PermissionError, match="stale_generation"):
                await publish_dispatch(
                    schedule_for_task(alias),
                    task_id=alias.id,
                    task_config_token=alias.payload["signed_config"],
                    scheduled_for=prior_due,
                )
        finally:
            unbind(stale)
        async with async_session_maker() as db:
            events = list(
                await db.scalars(
                    select(Notification.id).where(
                        Notification.tenant_id == tenant,
                        Notification.related_entity_type.in_(("social_morning_brief", NATIVE_EVENT)),
                    )
                )
            )
            assert set(events) == {old_id, native_id}
        successor_id = await _execute(successor["job"].id, now=NEXT)
        await _opened(tenant, user, successor_id, expected_origin=("social_morning_brief", alias.id), due=NEXT)
        assert (
            await _opened(tenant, user, old_id, expected_origin=("social_morning_brief", alias.id), due=prior_due)
            == old_history
        )
        assert (
            await _opened(tenant, user, native_id, expected_origin=(NATIVE_EVENT, slot.id), due=DUE) == native_history
        )
    async with async_session_maker() as db:
        kept = await db.get(MorningBriefSettings, sid)
        assert not kept.enabled and kept.revision == slot.settings_revision and kept.next_due_at is None
        stored = await db.get(MorningBriefOccurrence, slot.id)
        assert (stored.id, stored.settings_id, stored.intent_token, stored.notification_id) == original_slot
        events = list(
            await db.scalars(
                select(Notification.id).where(
                    Notification.tenant_id == tenant,
                    Notification.related_entity_type.in_(("social_morning_brief", NATIVE_EVENT)),
                )
            )
        )
        assert set(events) == {old_id, native_id, successor_id}


async def test_two_confirmed_native_windows_restore_only_the_next_slot_and_keep_all_links(pilot):
    world, tenant, user = pilot
    day = timedelta(days=1)
    third = NEXT + day
    with owner_scope(world):
        alias = await _configure(tenant, user, BEFORE - day)
        old = await _legacy_tick(alias.id, DUE - day, LATE - day)
        old_id = await _execute(old["job"].id, now=LATE - day)
        v1 = ("social_morning_brief", alias.id)
        saved = [(old_id, v1, DUE - day, await _opened(tenant, user, old_id, expected_origin=v1, due=DUE - day))]
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        first = await admit_due(sid, DUE, now=LATE)
        first_id = await _execute(first, now=LATE)
        a, b = await asyncio.gather(admit_due(sid, NEXT, now=NEXT), admit_due(sid, NEXT, now=NEXT))
        assert (a is None) != (b is None)
        second = a or b
        assert first != second
        with pytest.raises(PermissionError, match="receipt_unsettled"):
            await brief_writer.move_writer(user, expected_due=third, now=NEXT, reverse=True)
        second_id = await _execute(second, now=NEXT)
        for event_id, due in ((first_id, DUE), (second_id, NEXT)):
            event = await _receipt(tenant, event_id, user)
            origin = (NATIVE_EVENT, event.related_entity_id)
            saved.append(
                (event_id, origin, due, await _opened(tenant, user, event_id, expected_origin=origin, due=due))
            )
        selected = await _state(tenant, user)
        assert (selected.writer, selected.claim_job_id, selected.next_due_at) == ("native", second, third)
        await brief_writer.move_writer(user, expected_due=third, now=NEXT, reverse=True)
        restored = await _state(tenant, user)
        assert (restored.writer, restored.generation, restored.next_due_at) == ("legacy", 2, third)
        assert await admit_due(sid, third, now=third) is None
        assert await _legacy_tick(alias.id, NEXT, third) is None
        successor = await _legacy_tick(alias.id, third, third)
        assert successor is not None and successor["job"].agent_task_id == alias.id
        successor_id = await _execute(successor["job"].id, now=third)
        assert await _legacy_tick(alias.id, third, third) is None
        await _opened(tenant, user, successor_id, expected_origin=v1, due=third)
        for event_id, origin, due, original in saved:
            assert await _opened(tenant, user, event_id, expected_origin=origin, due=due) == original
        async with async_session_maker() as db:
            events = list(
                await db.scalars(
                    select(Notification.id).where(
                        Notification.tenant_id == tenant,
                        Notification.related_entity_type.in_((v1[0], NATIVE_EVENT)),
                    )
                )
            )
            assert len(events) == 4 and set(events) == {old_id, first_id, second_id, successor_id}


async def test_native_tenure_holds_at_missed_cadence_or_unsettled_predecessor_and_is_bounded(pilot):
    world, tenant, user = pilot
    with owner_scope(world):
        await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        first = await admit_due(sid, DUE, now=LATE)
        with pytest.raises(PermissionError, match="receipt_unsettled"):
            await admit_due(sid, NEXT, now=NEXT)
        await _execute(first, now=NEXT)
        second = await admit_due(sid, NEXT, now=NEXT)
        await _execute(second, now=NEXT)
        third = NEXT + timedelta(days=1)
        with pytest.raises(PermissionError, match="native_claim_held"):
            await admit_due(sid, third, now=third)
        kept = await _state(tenant, user)
        assert (kept.writer, kept.claim_job_id, kept.next_due_at) == ("native", second, third)


async def test_native_admission_refuses_to_skip_a_missed_window(pilot):
    world, tenant, user = pilot
    with owner_scope(world):
        await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        with pytest.raises(PermissionError, match="cadence_disagreement"):
            await admit_due(sid, DUE, now=NEXT)
        kept = await _state(tenant, user)
        assert (kept.claim_job_id, kept.next_due_at) == (None, DUE)


async def _refused_callback(job, reason):
    # Exercise the registered handler directly so the dispatcher's error projection
    # cannot mask which guard rejected the actual, still-running queue claim.
    capture = bind(ProgressSession(JobClaim.capture(job)))
    try:
        with pytest.raises(PermissionError, match=reason):
            await HANDLERS[job.job_type](job.payload)
    finally:
        unbind(capture)


@pytest.mark.parametrize("boundary", ["admit", "publish", "reverse"])
async def test_second_window_requires_the_first_personal_receipt_at_every_boundary(pilot, boundary):
    world, tenant, user = pilot
    with owner_scope(world):
        alias = await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        first = await admit_due(sid, DUE, now=LATE)
        first_id = await _execute(first, now=LATE)
        second = None if boundary == "admit" else await admit_due(sid, NEXT, now=NEXT)
        if boundary == "reverse":
            await _execute(second, now=NEXT)
        async with async_session_maker() as db, db.begin():
            receipt = await db.scalar(select(NotificationReceipt).filter_by(notification_id=first_id, user_id=user))
            receipt.dismissed_at = NEXT
        if boundary == "admit":
            with pytest.raises(PermissionError, match="receipt_unproven"):
                await admit_due(sid, NEXT, now=NEXT)
        elif boundary == "publish":
            await _refused_callback(await JobManager.claim_job(second, now=NEXT), "receipt_unproven")
        else:
            with pytest.raises(PermissionError, match="receipt_unproven"):
                await brief_writer.move_writer(user, expected_due=NEXT + timedelta(days=1), now=NEXT, reverse=True)
        kept = await _state(tenant, user)
        assert (kept.writer, kept.claim_job_id) == ("native", second or first)
        async with async_session_maker() as db:
            assert not (await db.get(AgentTask, alias.id)).is_active
            slots = list(await db.scalars(select(MorningBriefOccurrence).filter_by(tenant_id=tenant)))
            assert len(slots) == (1 if boundary == "admit" else 2)
            assert sum(s.notification_id is not None for s in slots) == (2 if boundary == "reverse" else 1)


async def test_native_final_callback_rejects_a_stale_generation_with_unchanged_consent(pilot):
    world, tenant, user = pilot
    with owner_scope(world):
        await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        job_id = await admit_due(sid, DUE, now=LATE)
        job = await JobManager.claim_job(job_id, now=LATE)
        assert job is not None and job.agent_task_id is None
        # Synthetic selector drift, not a supported transition: a later tenure
        # reuses the same Job. Keep the revision, consent and actual claim intact.
        async with async_session_maker() as db, db.begin():
            selected = await db.get(MorningBriefWriter, (tenant, user))
            for writer in ("legacy", "native"):
                selected.writer = writer
                selected.generation += 1
                selected.claim_generation = selected.generation
                await db.flush()
        await _refused_callback(job, "brief_writer_stale_generation")
        async with async_session_maker() as db:
            slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, job_id=job_id))
            assert (slot.settings_id, slot.settings_revision, slot.notification_id) == (sid, 1, None)
            assert (
                await db.scalar(select(Notification.id).filter_by(tenant_id=tenant, related_entity_type=NATIVE_EVENT))
                is None
            )


async def test_explicit_revoke_leaves_permanent_hold_not_legacy_fallback(pilot):
    world, tenant, user = pilot
    with owner_scope(world):
        alias = await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        await save_settings(
            user_id=user, expected_revision=1, enabled=False, inbox_consent=False, now=BEFORE, **DEFINITION
        )
        held = await _state(tenant, user)
        assert (held.writer, held.generation, held.next_due_at) == ("hold", 2, None)
        assert await admit_due(sid, DUE, now=DUE) is None
        assert await _legacy_tick(alias.id, DUE, DUE) is None
        with pytest.raises(PermissionError, match="configuration_held"):
            await save_settings(
                user_id=user, expected_revision=2, enabled=True, inbox_consent=True, now=BEFORE, **DEFINITION
            )
        with pytest.raises(PermissionError):
            await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE, reverse=True)
    async with async_session_maker() as db:
        assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant, job_type="social.brief.native")) is None
    with pytest.raises(DBAPIError, match="Brief writer tombstone"):
        async with async_session_maker() as db, db.begin():
            await db.execute(
                text("DELETE FROM t12_drill.morning_brief_writers WHERE tenant_id=:tenant AND user_id=:user"),
                {"tenant": tenant, "user": user},
            )
    assert (await _state(tenant, user)).writer == "hold"

    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("tests.fixtures.historical.versions.0181_p22t98_brief_writer")

    def refused(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="separately reviewed retirement"):
                migration.downgrade()

    async with async_session_maker() as db, db.begin():
        connection = await db.connection()
        await connection.run_sync(refused)
        assert (await db.get(MorningBriefWriter, (tenant, user))).writer == "hold"


async def test_missing_enrolled_settings_never_restores_default_writer(pilot, monkeypatch):
    world, tenant, user = pilot
    with owner_scope(world):
        alias = await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
    # Synthetic no-receipt loss, not a supported cancellation or restoration.
    async with async_session_maker() as db, db.begin():
        await db.delete(await db.get(MorningBriefSettings, sid))
    with owner_scope(world):
        with pytest.raises(PermissionError, match="pair_changed"):
            await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE, reverse=True)
        monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", False)
        with pytest.raises(PermissionError, match="configuration_held"):
            await _configure(tenant, user)
        assert await _legacy_tick(alias.id, DUE, DUE) is None
        assert await admit_due(sid, DUE, now=DUE) is None
    retained = await _state(tenant, user)
    assert (retained.writer, retained.generation, retained.settings_id, retained.claim_job_id) == (
        "native",
        1,
        sid,
        None,
    )


async def test_real_native_callback_refuses_after_owner_opt_out_during_claim(pilot):
    world, tenant, user = pilot
    with owner_scope(world):
        await _configure(tenant, user)
        sid = await brief_writer.move_writer(user, expected_due=DUE, now=BEFORE)
        job_id = await admit_due(sid, DUE, now=LATE)
        assert job_id is not None
        claim = await JobManager.claim_job(job_id, now=LATE)
        assert claim is not None and claim.agent_task_id is None
        selected = await _state(tenant, user)
        assert (selected.claim_job_id, selected.claim_generation, selected.generation) == (job_id, 1, 1)

        await save_settings(
            user_id=user, expected_revision=1, enabled=False, inbox_consent=False, now=LATE, **DEFINITION
        )
        held = await _state(tenant, user)
        assert (held.writer, held.generation, held.claim_job_id) == ("hold", 2, None)
        refused = await _execute_claimed(claim)
        assert refused["result"] == {"status": "skipped", "reason": "native_brief_revision_changed"}
    async with async_session_maker() as db:
        slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, job_id=job_id))
        assert (slot.settings_id, slot.settings_revision, slot.notification_id) == (sid, 1, None)
        assert (
            await db.scalar(select(Notification.id).filter_by(tenant_id=tenant, related_entity_type=NATIVE_EVENT))
            is None
        )
