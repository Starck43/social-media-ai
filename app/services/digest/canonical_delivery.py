"""Owner consent, preview and one durable admission per canonical digest window."""

import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select, update

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import (
    DigestRun,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    PersonalBillingAccount,
    TaskPlanRevision,
    Tenant,
    TenantChannel,
    User,
)
from app.models.managers.job_manager import JobManager, valid_job_key
from app.models.notifications.digest_subscription import DigestDeliveryReceipt as Receipt
from app.services.digest import subscriptions
from app.services.digest.render import render_digest
from app.services.digest.snapshot_factory import create_snapshot_in_session
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits
from app.tasks.cron import next_run_at, resolve_tz
from app.tasks.schedule_storage import require_retired_storage
from app.types import ActionType

JOB_TYPE = "digest.canonical"


def _require(condition):
    if not condition:
        raise PermissionError("canonical_digest_unavailable")


def _proof(*values):
    data = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(settings.SECRET_KEY.encode(), b"canonical-digest-v1/" + data, hashlib.sha256).hexdigest()


def _instant(value):
    return value.astimezone(timezone.utc).isoformat()


async def _owner(db):
    _require(settings.DIGEST_CANONICAL_DELIVERY_ENABLED)
    identity = await task_service.action_actor(db, ActionType.UPDATE, member_channel="web")
    _require(
        identity[2] == "owner"
        and all(_permits(identity, "digestrun", action) for action in (ActionType.CREATE, ActionType.VIEW))
    )
    await require_retired_storage(db)
    return identity


async def _authority(db, identity, sub):
    tenant_id, actor, _ = identity
    _require(sub.tenant_id == tenant_id and sub.creator_id == actor and sub.is_active and sub.schedule_id is None)
    task = await task_service._task(db, sub.task_id, identity, lock=True)
    workspace = await db.get(Tenant, tenant_id, populate_existing=True)
    _require(
        task.owner_user_id == actor == workspace.plan_holder_user_id
        and task.status in ("todo", "in_progress")
        and task.paused_at is None
    )
    _require(resolve_tz(workspace) == sub.native_timezone)
    revision = await db.scalar(
        select(TaskPlanRevision.revision)
        .filter_by(tenant_id=tenant_id, task_id=task.id)
        .order_by(TaskPlanRevision.revision.desc())
        .limit(1)
        .with_for_update(read=True)
    )
    account = await db.scalar(
        select(PersonalBillingAccount)
        .filter_by(user_id=actor, is_active=True)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    channels = (
        await db.scalars(
            select(TenantChannel)
            .filter_by(tenant_id=tenant_id, is_active=True, is_digest_target=True)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).all()
    _require(
        revision
        and account
        and account.configured_at
        and account.daily_limit_usd is not None
        and account.policy_version == "personal-daily-cap-v1"
        and len(channels) == 1
    )
    channel = channels[0]
    _require(channel.channel in ("telegram", "max") and channel.chat_id.strip())
    proof = _proof(
        tenant_id,
        actor,
        task.id,
        revision,
        sub.id,
        sub.native_epoch,
        sub.period,
        sub.native_timezone,
        account.id,
        account.policy_version,
        _instant(account.updated_at),
        channel.id,
        channel.channel,
        channel.chat_id,
        _instant(channel.updated_at),
    )
    return proof, channel


def _append(history, batch):
    return _proof(
        history,
        batch.id,
        batch.status,
        batch.period_start.isoformat(),
        batch.period_end.isoformat(),
        batch.analysis_ids,
    )


async def _history(db, sub):
    """Normal queue expiry must not erase the identity set used to exclude delivered analyses."""
    history = None
    batches = await db.scalars(
        select(DigestSubscriptionBatch)
        .filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id)
        .where(DigestSubscriptionBatch.status.in_(("sent", "skipped")))
        .order_by(DigestSubscriptionBatch.id)
        .execution_options(populate_existing=True)
    )
    for batch in batches:
        history = _append(history, batch)
    return history


def _save(sub, proof, phase, *, settled=None, **details):
    history = (sub.protected_handoff or {}).get("history")
    if settled is not None:
        history = _append(history, settled)
    data = {"mode": "canonical", "phase": phase, "history": history, **details}
    sub.protected_handoff = {**data, "seal": _proof(proof, _instant(sub.native_due_at), sub.native_last_job_id, data)}


async def _proposal(db, task_id, period):
    identity = await _owner(db)
    _require(valid_job_key(task_id) and period in subscriptions.PRESETS)
    zone = resolve_tz(await db.get(Tenant, identity[0], populate_existing=True))
    due = next_run_at(subscriptions.PRESETS[period], zone, after=datetime.now(timezone.utc))
    sub = DigestSubscription(
        tenant_id=identity[0],
        task_id=task_id,
        creator_id=identity[1],
        period=period,
        native_timezone=zone,
        native_due_at=due,
        is_active=True,
    )
    proof, channel = await _authority(db, identity, sub)
    _require(await db.scalar(select(DigestSubscription.id).filter_by(tenant_id=identity[0], task_id=task_id)) is None)
    return sub, identity, channel, {"authority": proof, "due": _instant(due)}


def _consent():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="canonical-digest-consent-v1")


async def review_subscription(db, task_id, period):
    sub, identity, channel, proposal = await _proposal(db, task_id, period)
    task = await task_service._task(db, task_id, identity)
    return {
        "confirmation": _consent().dumps(proposal),
        "title": task_service.project(task).title,
        "task_id": task_id,
        "period": period,
        "due": sub.native_due_at,
        "zone": sub.native_timezone,
        "target": f"{channel.channel} · {channel.chat_id}",
    }


async def authorize_subscription(db, task_id, period, *, confirmation):
    """Require current, explicit consent. Never replace, reset or revive an existing cursor."""
    _require(isinstance(confirmation, str) and 0 < len(confirmation) <= 2048)
    try:
        reviewed = _consent().loads(confirmation, max_age=600)
    except BadData:
        raise PermissionError("digest_consent_expired") from None
    sub, identity, _, proposal = await _proposal(db, task_id, period)
    _require(reviewed == proposal)
    sub.native_epoch = uuid4().hex
    db.add(sub)
    await db.flush()
    proof, _ = await _authority(db, identity, sub)
    _save(sub, proof, "ready")
    return sub


@asynccontextmanager
async def _background(db, subscription_id):
    actor = await db.scalar(
        select(User)
        .join(DigestSubscription, DigestSubscription.creator_id == User.id)
        .where(
            DigestSubscription.id == subscription_id,
            DigestSubscription.tenant_id == subscriptions._tenant(),
            User.is_active.is_(True),
        )
    )
    _require(actor is not None)
    # The actual current membership and owner role are locked and verified by _owner.
    with permission_scope(actor, member_grants=workspace_grants("owner")):
        yield


async def _locked(db, sid):
    _require(valid_job_key(sid))
    identity = await _owner(db)
    sub = await db.scalar(
        select(DigestSubscription)
        .filter_by(id=sid, tenant_id=identity[0])
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    _require(sub and isinstance(sub.protected_handoff, dict) and sub.protected_handoff.get("mode") == "canonical")
    proof, channel = await _authority(db, identity, sub)
    slot = DigestOccurrence(sub.period, sub.native_timezone, sub.native_due_at)
    state = sub.protected_handoff.copy()
    seal = state.pop("seal", None)
    _require(seal == _proof(proof, _instant(slot.due_at), sub.native_last_job_id, state))
    _require("history" in state and state["history"] == await _history(db, sub))
    return sub, identity, slot, proof, channel


def _content(slot, rows):
    start, end = slot.window
    brief = "\n\n".join(
        f"Анализ #{row.id}\n{json.dumps(row.summary_data, ensure_ascii=False, sort_keys=True)}" for row in rows
    )
    return render_digest(
        {
            "title": "Рассылка задачи",
            "period_start": start,
            "period_end": end,
            "brief": brief,
            "coverage_note": "Сохранённые доступные анализы задачи. Полнота сбора не гарантируется.",
        }
    )


def _token():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="canonical-digest-confirm-v1")


async def send_now(db, sid, *, action="preview", confirmation=None):
    _require(action in ("preview", "confirm", "cancel"))
    return await _admit(db, sid, action, datetime.now(timezone.utc), confirmation)


async def _admit(db, sid, action, now, confirmation=None):
    sub, identity, slot, proof, channel = await _locked(db, sid)
    phase = sub.protected_handoff["phase"]
    if phase == "pending" and not await pending_delivery(db, sub, lock=True):
        # A terminal/missing claim cannot remain cancellable or be re-admitted, even
        # when the worker was disabled before it could persist its no-retry fence.
        phase = "hold"
        await db.execute(
            update(Receipt)
            .where(Receipt.tenant_id == sub.tenant_id, Receipt.subscription_id == sub.id, Receipt.state == "pending")
            .values(state=phase)
        )
        _save(sub, proof, phase)
    status = {"status": phase, "due": slot.due_at}
    if action == "scheduled" and now < slot.due_at:
        return status
    if action in ("confirm", "cancel"):
        _require(isinstance(confirmation, str) and 0 < len(confirmation) <= 2048)
        try:
            view = _token().loads(confirmation or "", max_age=600)
        except BadData:
            raise PermissionError("digest_preview_expired") from None
        _require(view["proof"] == proof)
        if view["due"] != _instant(slot.due_at):
            return status
    if phase in ("pending", "hold"):
        if phase == "pending" and action != "scheduled" and sub.protected_handoff.get("manual"):
            if action == "cancel":
                _require(view.get("job") == sub.native_last_job_id)
                receipt, batch, run = await frozen(db, sub, slot)
                receipt.state = "cancelled"
                await db.delete(batch)
                await db.flush()
                await db.delete(run)
                _save(sub, proof, "cancelled")
                return {**status, "status": "cancelled"}
            status["cancel"] = _token().dumps(
                {"proof": proof, "due": _instant(slot.due_at), "job": sub.native_last_job_id}
            )
        return status
    if action == "cancel" or (
        action != "scheduled" and (phase == "cancelled" or sub.protected_handoff.get("consumed", "") > _instant(now))
    ):
        return status
    _require(phase in ("ready", "cancelled", "sent", "skipped"))
    start, end = slot.window
    _require(
        await db.scalar(
            select(DigestSubscriptionBatch.id).filter_by(
                tenant_id=sub.tenant_id, subscription_id=sid, period_start=start, period_end=end
            )
        )
        is None
    )
    rows = await subscriptions._analyses(db, sub, identity, min(now, slot.due_at))
    content = _content(slot, rows)
    ids = [r.id for r in rows]
    if not rows and action != "scheduled":
        return {**status, "status": "empty"}
    expected = {
        "proof": proof,
        "due": _instant(slot.due_at),
        "content": _proof(content, ids, sub.protected_handoff["seal"]),
    }
    if action == "preview":
        return {
            **status,
            "status": "preview",
            "confirmation": _token().dumps(expected),
            "content": content,
            "target": f"{channel.channel} · {channel.chat_id}",
            "next": slot.next_due,
        }
    if action == "confirm":
        _require(view == expected)
    batch = DigestSubscriptionBatch(
        tenant_id=sub.tenant_id, subscription_id=sid, period_start=start, period_end=end, analysis_ids=ids
    )
    db.add(batch)
    if not rows:
        batch.status = "skipped"
        sub.native_due_at = slot.next_due
        await db.flush()
        _save(sub, proof, "skipped", settled=batch, consumed=_instant(slot.due_at))
        return {"status": "skipped", "due": slot.next_due}
    snapshot = await create_snapshot_in_session(
        db, content=content, period=sub.period, period_start=start, period_end=end
    )
    batch.run_id, batch.generation = snapshot.run_id, snapshot.generation
    run = await db.get(DigestRun, snapshot.run_id)
    _require([t["binding_id"] for t in run.delivery_state["targets"]] == [channel.id])
    job = await JobManager().enqueue(JOB_TYPE, initiated_by_user_id=identity[1], max_attempts=1, session=db)
    db.add(
        Receipt(
            job_id=job.id,
            tenant_id=sub.tenant_id,
            subscription_id=sid,
            task_id=sub.task_id,
            due_at=slot.due_at,
            next_due_at=slot.next_due,
            state="pending",
        )
    )
    batch.delivery_job_id = job.id
    sub.native_last_job_id = job.id
    _save(
        sub,
        proof,
        "pending",
        manual=action == "confirm",
        pristine=_proof(run.delivery_state),
        snapshot=_proof(batch.id, batch.run_id, batch.generation, ids, content),
    )
    return {
        **status,
        "status": "pending",
        "enqueued": True,
        "cancel": _token().dumps({"proof": proof, "due": _instant(slot.due_at), "job": job.id}),
    }


async def pending_delivery(db, sub, *, lock):
    """Return true only for a matching unspent queue entry and pristine snapshot."""
    query = select(Job).filter_by(
        id=sub.native_last_job_id,
        tenant_id=sub.tenant_id,
        job_type=JOB_TYPE,
        initiated_by_user_id=sub.creator_id,
        task_run_id=None,
        agent_task_id=None,
        max_attempts=1,
        finished_at=None,
    )
    job = await db.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
    if not job or (job.status, job.attempts) not in (("pending", 0), ("running", 1)):
        return False
    try:
        slot = DigestOccurrence(sub.period, sub.native_timezone, sub.native_due_at)
        await frozen(db, sub, slot, lock=lock)
    except (PermissionError, ValueError, KeyError):
        return False
    return True


async def frozen(db, sub, slot, *, lock=True):
    start, end = slot.window

    async def read(query):
        return await db.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))

    receipt = await read(
        select(Receipt).filter_by(
            job_id=sub.native_last_job_id,
            tenant_id=sub.tenant_id,
            subscription_id=sub.id,
            task_id=sub.task_id,
            due_at=slot.due_at,
            next_due_at=slot.next_due,
            state=sub.protected_handoff["phase"],
            expires_at=None,
        )
    )
    batch = await read(
        select(DigestSubscriptionBatch).filter_by(
            tenant_id=sub.tenant_id,
            subscription_id=sub.id,
            delivery_job_id=sub.native_last_job_id,
            period_start=start,
            period_end=end,
            status="pending",
        )
    )
    _require(receipt and batch and batch.run_id and batch.generation)
    run = await read(
        select(DigestRun).filter_by(
            tenant_id=sub.tenant_id,
            id=batch.run_id,
            period_start=start,
            period_end=end,
            period=sub.period,
            agent_task_id=None,
        )
    )
    _require(
        run
        and sub.protected_handoff.get("snapshot")
        == _proof(batch.id, batch.run_id, batch.generation, batch.analysis_ids, run.content)
    )
    if receipt.state == "pending":
        _require(run.status == "pending" and sub.protected_handoff.get("pristine") == _proof(run.delivery_state))
    return receipt, batch, run


async def tick(now):
    stats = {"due": 0, "enqueued": 0, "failed": 0}
    if not settings.DIGEST_CANONICAL_DELIVERY_ENABLED:
        return stats
    async with async_session_maker() as db:
        ids = (
            await db.scalars(
                select(DigestSubscription.id)
                .filter_by(tenant_id=subscriptions._tenant(), is_active=True, schedule_id=None)
                .where(DigestSubscription.native_due_at <= now)
            )
        ).all()
    for sid in ids:
        stats["due"] += 1
        try:
            async with async_session_maker() as db, db.begin(), _background(db, sid):
                result = await _admit(db, sid, "scheduled", now)
            stats["enqueued"] += int(result.get("enqueued", False))
        except (PermissionError, PlannerUnavailable, ValueError):
            stats["failed"] += 1
    return stats
