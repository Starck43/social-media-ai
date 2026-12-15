"""Exercise the actual C9 FK and receipt triggers only on an isolated Unix socket."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.database import async_session_maker
from app.core.pii import encrypt_pii
from app.integrations.task_resources import ResolutionIssue
from app.models import CollectedItem, Job, Source, TenantUser, UserCredential, WorkspaceRole
from app.models.planner import LegacyTaskId, TaskRun
from app.models.planner.execution_plan import VKCustodyReceipt, VKSearchConsentDraft
from app.services import private_vk_custody as custody
from app.services.execution_plan_contracts import Binding, ExecutionPlanError
from app.services.planner.canonical_tasks import task_service
from app.services.private_vk_authority import Hold, Target, digest
from app.services.task_execution_plans import _resolve, execution_plan_service
from app.services.task_run_admission import CANONICAL_JOB_TYPE
from app.tasks.cron import next_run_at
from app.types import ActionType
from scripts.rehearse_task_fence import _check_target
from tests.security import test_p22_t96_private_rehearsal_db as c8
from tests.security.test_p22_t96_private_custody import Signers
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
drill = c8.drill


@pytest.fixture(autouse=True)
async def socket_only():
    assert require_isolated_schema() == "t12_drill"
    async with async_session_maker() as db:
        await _check_target(db)
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == [
            "p22t96_private_custody"
        ]


@pytest.fixture
async def lane(drill, workspace, vk_sources, monkeypatch):
    with workspace.scope():
        # Let real PG time cross one occurrence for the settled case without
        # backdating any consent or persisting an unverified first tenure.
        monkeypatch.setattr(c8, "CRON", "* * * * *")
        f = await c8._seed(workspace, vk_sources[0])
        signers = Signers(f.tenant, f.actor, f.reviewer)
        target = Target(f.tenant, f.actor, f.task, 1, "vk", f.source, f.credential)
        monkeypatch.setattr(custody, "reviewed_policy", lambda: signers.policy)
        async with async_session_maker() as db:
            now = await db.scalar(select(func.clock_timestamp()))
            if now.second >= 50:
                await asyncio.sleep(61 - now.second)
                now = await db.scalar(select(func.clock_timestamp()))
            # The other fixture user starts as a viewer, not a reviewer.
            with pytest.raises(Hold):
                await custody._observe(db, target, f.reviewer, f.decision, now, now + timedelta(minutes=20))
            owner = await db.scalar(select(WorkspaceRole.id).filter_by(codename="owner"))
            await db.execute(update(TenantUser).filter_by(tenant_id=f.tenant, user_id=f.reviewer).values(role_id=owner))
            cohort = await custody._observe(db, target, f.reviewer, f.decision, now, now + timedelta(minutes=20))
            review = cohort.review
            witness = signers.consent(review)
            db.add(VKSearchConsentDraft(**review.columns(signers.policy)))
            await db.flush()
            yield SimpleNamespace(
                db=db,
                f=f,
                target=target,
                signers=signers,
                w=witness,
                review=review,
                due=review.first_due,
                trigger=cohort.trigger,
            )
            # Includes the receipt ledger and the synthetic reviewer role.
            await db.rollback()


async def _approve(lane):
    # Simulate independent offline provisioning. The application cannot mint
    # signatures or insert its own pre-reviewed commitment.
    db = lane.db
    _, intent = await custody._fresh(db, lane.target, lane.w, lane.signers.policy)
    signatures = lane.signers.movement(intent)
    db.add(VKCustodyReceipt(**intent, seal=sha256(signatures.commitment().encode()).hexdigest()))
    await db.flush()
    return signatures


async def _owners(lane):
    t = lane.target
    return (
        await lane.db.execute(
            select(Source.owner_task_id, Source.owner_card_id, Source.lane_private, Source.is_active).filter_by(
                id=t.source, tenant_id=t.tenant
            )
        )
    ).one()


async def _check(lane, boundary, **kwargs):
    return await custody.check_private_revision(lane.db, lane.target, lane.w, boundary=boundary, **kwargs)


async def _move(lane, sigs):
    return await custody.move_private_lane(lane.db, lane.target, lane.w, sigs)


async def test_actual_fk_candidates_no_shared_or_generic_access_and_reverse_before_first_due(lane):
    f, db = lane.f, lane.db
    assert await _check(lane, "publish") == f.source
    with pytest.raises(Hold):
        await _check(lane, "manual")
    forward = await _approve(lane)
    with pytest.raises(IntegrityError, match="source lane cannot be reassigned"):
        async with db.begin_nested():
            await db.execute(update(Source).filter_by(id=f.source).values(owner_task_id=None, owner_card_id=f.task))
    assert await _owners(lane) == (f.schedule, None, True, False)
    assert await _move(lane, forward) == ("CANDIDATE", lane.due)
    assert await _owners(lane) == (None, f.task, True, False)
    for point in ("manual", "scheduled"):
        assert await _check(lane, point) == f.source
    assert await _check(lane, "fetch", method="newsfeed.search") == f.source
    assert await _check(lane, "history", item_id=f.item) == f.item
    with pytest.raises(Hold):
        await _check(lane, "fetch", method="likes.getList")
    with pytest.raises(Hold):
        await _check(lane, "result", item_id=f.item)
    identity = await task_service._actor(db, ActionType.VIEW)
    binding = Binding(
        name="vk",
        capability="vk.posts.read",
        resource_id=f.source,
        vk_access={"mode": "user", "credential_id": f.credential},
    )
    assert await _resolve(db, identity, binding.capability, binding.selection()) == ResolutionIssue.UNAVAILABLE
    with pytest.raises(ExecutionPlanError, match="plan_revision_unavailable"):
        await execution_plan_service.load_for_admission(f.task, 1, session=db)
    with pytest.raises(Hold):
        await _move(lane, forward)
    reverse = await _approve(lane)
    assert await _move(lane, reverse) == ("REVERSED", lane.due)
    assert await _owners(lane) == (f.schedule, None, True, False)
    receipts = (await db.scalars(select(VKCustodyReceipt).filter_by(decision_id=f.decision))).all()
    assert len(receipts) == 2 and all(r.consumed_at and r.first_due == lane.due and not r.challenge for r in receipts)
    for sig in (forward, reverse):
        with pytest.raises(Hold):
            await _move(lane, sig)
    with pytest.raises(IntegrityError, match="sealed custody record"):
        async with db.begin_nested():
            await db.execute(delete(VKCustodyReceipt).filter_by(decision_id=f.decision))


async def test_interruption_rolls_back_and_writer_cannot_cross_fence(lane, monkeypatch):
    db, f = lane.db, lane.f
    forward = await _approve(lane)
    original = custody._observe

    async def interrupted(*args):
        value = await original(*args)
        if value.candidate:
            raise InterruptedError
        return value

    with monkeypatch.context() as ctx:
        ctx.setattr(custody, "_observe", interrupted)
        with pytest.raises(InterruptedError):
            await _move(lane, forward)
    assert await _owners(lane) == (f.schedule, None, True, False)
    assert (await _move(lane, forward))[0] == "CANDIDATE"
    # A reader sees only the previous closed pair until commit; a writer
    # cannot introduce even a phantom job or binding at the boundary.
    async with async_session_maker() as other:
        row = (
            await other.execute(
                select(Source.owner_task_id, Source.owner_card_id, Source.lane_private).filter_by(id=f.source)
            )
        ).one()
        assert row == (f.schedule, None, True)
        for table in ("jobs", "task_bindings", "agent_task_sources", "user_credentials", "sources"):
            with pytest.raises(DBAPIError) as busy:
                async with other.begin_nested():
                    await other.execute(text(f"LOCK TABLE t12_drill.{table} IN ROW EXCLUSIVE MODE NOWAIT"))
            assert busy.value.orig.sqlstate == "55P03"
    with pytest.raises(Hold):
        await _move(lane, forward)
    assert (
        await db.scalar(
            select(func.count()).select_from(VKCustodyReceipt).filter_by(decision_id=f.decision, reverse=False)
        )
        == 1
    )


async def test_revocation_drift_wrong_actor_and_dual_control(lane):
    db, f = lane.db, lane.f
    forward = await _approve(lane)
    with pytest.raises(Hold):
        await _move(lane, replace(forward, reviewer=forward.operator))
    for change in (
        dict(principal=f.reviewer),
        dict(credential=f.credential + 1),
        dict(revision=2),
        dict(tenant=f.tenant + 1),
    ):
        with pytest.raises(Hold):
            await custody.check_private_revision(db, replace(lane.target, **change), lane.w, boundary="publish")
    assert (await _move(lane, forward))[0] == "CANDIDATE"
    reverse = await _approve(lane)
    for statement in (
        update(UserCredential).filter_by(id=f.credential).values(is_active=False),
        update(TenantUser).filter_by(tenant_id=f.tenant, user_id=f.reviewer).values(is_active=False),
        update(VKSearchConsentDraft).filter_by(decision_id=f.decision).values(withdrawn_at=func.clock_timestamp()),
        update(LegacyTaskId).filter_by(id=lane.review.alias).values(source_fingerprint="d" * 64),
        update(CollectedItem).filter_by(id=f.item).values(content_hash="e" * 64),
    ):
        with pytest.raises(Hold):
            async with db.begin_nested():
                await db.execute(statement)
                await _check(lane, "history", item_id=f.item)
        with pytest.raises(Hold):
            async with db.begin_nested():
                await db.execute(statement)
                await _move(lane, reverse)
    assert await _owners(lane) == (None, f.task, True, False)


async def test_exact_settled_reversal_pins_original_item_receipt_and_next_due(lane):
    f, db = lane.f, lane.db
    assert (await _move(lane, await _approve(lane)))[0] == "CANDIDATE"
    seconds = (lane.due - await db.scalar(select(func.clock_timestamp()))).total_seconds()
    await asyncio.sleep(max(0, seconds) + 0.1)
    result = {
        "coverage": "complete",
        "steps": {
            "read_posts": {
                "status": "done",
                "count": 1,
                "sources": [
                    {"source_id": f.source, "staged_items": 0},
                    {"source_id": f.source, "status": "done", "count": 1},
                ],
            }
        },
        "artifacts": {"read_posts": [{"kind": "collected", "id": f.item, "source_ids": [f.source]}]},
    }
    run = TaskRun(
        **f.key,
        trigger_id=lane.trigger,
        occurrence_at=lane.due,
        effective_at=lane.due,
        principal_id=f.actor,
        payer_user_id=f.actor,
        status="done",
        fingerprint=digest("occurrence", f.decision, lane.due, lane.review.definition),
        admitted_inputs_encrypted=encrypt_pii("{}"),
        result=result,
    )
    db.add(run)
    await db.flush()
    job = Job(
        tenant_id=f.tenant,
        task_run_id=run.id,
        initiated_by_user_id=f.actor,
        job_type=CANONICAL_JOB_TYPE,
        status="done",
        run_at=lane.due,
        finished_at=datetime.now(timezone.utc),
        llm_cost=0,
        result={"status": "done", "coverage": "complete"},
    )
    db.add(job)
    await db.flush()
    run.job_id = job.id
    await db.flush()
    run_id, job_id = run.id, job.id
    reverse = await _approve(lane)
    for boundary in ("result", "replay"):
        assert await _check(lane, boundary, item_id=f.item, run_id=run_id) == f.item
        with pytest.raises(Hold):
            await _check(lane, boundary, item_id=f.item, run_id=run_id + 1)
    for mutation in (
        update(Job).filter_by(id=job_id).values(status="running"),
        update(TaskRun).filter_by(id=run_id).values(result={"coverage": "complete"}),
        update(Job).filter_by(id=job_id).values(llm_cost=None),
    ):
        with pytest.raises(Hold):
            async with db.begin_nested():
                await db.execute(mutation)
                await _move(lane, reverse)
    assert await _move(lane, reverse) == ("REVERSED", next_run_at(c8.CRON, "UTC", after=lane.due))
    assert await _owners(lane) == (f.schedule, None, True, False)
    assert await db.scalar(select(TaskRun.result).filter_by(id=run_id)) == result
    assert await db.scalar(select(CollectedItem.source_id).filter_by(id=f.item)) == f.source
    with pytest.raises(Hold):
        await _check(lane, "replay", item_id=f.item, run_id=run_id)
