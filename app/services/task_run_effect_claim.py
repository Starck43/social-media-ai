"""Default-off private effect rehearsal on the ordinary canonical Job/TaskRun."""

import json
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import and_, func, or_, select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import User
from app.models.planner import TaskEffectReceipt, TaskRun
from app.services.execution_plan_contracts import (
    ActivityFilter,
    ExecutionPlanError,
    MentionFilter,
    NativeEffectRehearsal,
)
from app.types import ActionType

DRILL_SCHEMA = "t99_effect_drill"
EFFECT_HOUR = timedelta(hours=1)
Sink = Callable[[str], Awaitable[str | None]]
_sink: ContextVar[Sink | None] = ContextVar("t99_synthetic_effect_sink", default=None)


@dataclass(frozen=True)
class SyntheticAnalysis:
    """Out-of-band only. A plan cannot provide the observations it will test."""

    batch: str
    baseline_hours: int | None = None
    baseline: float | None = None
    scores: tuple[float, ...] = ()


_analysis: ContextVar[SyntheticAnalysis | None] = ContextVar("t99_synthetic_analysis", default=None)


@contextmanager
def synthetic_effect_sink(sink: Sink, *, analysis: SyntheticAnalysis | None = None):
    """Internal fixture injection only; no route, transport or automatic enrollment."""
    token = _sink.set(sink)
    observation = _analysis.set(analysis)
    try:
        yield
    finally:
        _analysis.reset(observation)
        _sink.reset(token)


def require_synthetic_effect() -> Sink:
    sink = _sink.get()
    if not callable(sink) or not settings.NATIVE_EFFECT_REHEARSAL_ENABLED or settings.DB_SCHEMA != DRILL_SCHEMA:
        raise ExecutionPlanError("unsupported_execution_effects")
    return sink


def effect_identity(*scope) -> str:
    return sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def rehearsal_targets(context, source_id, items):
    from app.services.ai.trigger_evaluator import TriggerEvaluator
    from app.services.task_run_effect_preview import cached_keyword_matches

    require_synthetic_effect()
    config = context.plan.effect_rehearsal
    evaluator = TriggerEvaluator()
    if isinstance(config, NativeEffectRehearsal):
        return await cached_keyword_matches(config, items)
    condition = config.condition
    if isinstance(condition, MentionFilter):
        return await evaluator._filter_by_mentions(items, condition.model_dump())

    signal = _analysis.get()
    batch = effect_identity(context.tenant_id, context.run_id, source_id, items)
    if signal is None or signal.batch != batch:
        raise ExecutionPlanError("task_step_unavailable")
    if isinstance(condition, ActivityFilter):
        baseline = signal.baseline
        if (
            type(baseline) not in (float, int)
            or not 0 <= baseline <= 2147483647
            or type(signal.baseline_hours) is not int
            or signal.baseline_hours != condition.baseline_period_hours
        ):
            raise ExecutionPlanError("task_step_unavailable")
        # Same inclusive cutoff as TriggerEvaluator, with an explicitly
        # supplied synthetic baseline instead of a workspace-wide query.
        return items if len(items) >= baseline * condition.spike_multiplier else []

    if (
        type(signal.scores) is not tuple
        or len(signal.scores) != len(items)
        or any(type(score) not in (int, float) or not 0 <= score <= 1 for score in signal.scores)
    ):
        raise ExecutionPlanError("task_step_unavailable")
    return [
        item
        for item, score in zip(items, signal.scores, strict=True)
        if await evaluator._check_sentiment_threshold({"sentiment": {"score": score}}, condition.model_dump())
    ]


def guard_reason(config, now, *, recent: int, latest_settled, held: bool) -> str | None:
    if held:
        return "task_step_outcome_requires_review"
    if recent >= config.rate_limit_per_hour:
        return "effect_rehearsal_rate"
    if latest_settled is not None and now - latest_settled < timedelta(seconds=config.cooldown_seconds):
        return "effect_rehearsal_cooldown"
    return None


async def _authorized_scope(session, claim, position):
    from app.services.planner.canonical_tasks import task_service
    from app.services.planner.tasks import PlannerUnavailable
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_admission import authorize_task_run
    from app.services.task_run_social import _read_sources
    from app.services.task_run_worker import JOB_TYPE, StepContext, _authorize_step, _locked_run, _snapshot

    require_synthetic_effect()
    if (
        claim.job_type != JOB_TYPE
        or claim.agent_task_id is not None
        or current_tenant_id() != claim.tenant_id
        or is_bypass()
    ):
        raise ExecutionPlanError("task_authorization_lost")
    if not await session.scalar(
        text(
            "SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = '' "
            "AND to_regnamespace(:drill_schema) IS NOT NULL"
        ).bindparams(drill_schema=DRILL_SCHEMA)
    ):
        raise ExecutionPlanError("unsupported_execution_effects")

    observed = (
        await session.execute(
            select(TaskRun.principal_id, TaskRun.task_id).where(
                TaskRun.tenant_id == claim.tenant_id, TaskRun.job_id == claim.job_id
            )
        )
    ).one_or_none()
    if observed is None or observed.principal_id is None:
        raise ExecutionPlanError("task_authorization_lost")
    user = await session.scalar(select(User).where(User.id == observed.principal_id, User.is_active.is_(True)))
    if user is None:
        raise ExecutionPlanError("task_authorization_lost")
    try:
        # Match cancellation's lock order. Take the write-side workspace
        # gate directly, never upgrade a shared workspace lock under a Job lock.
        with permission_scope(user):
            identity = await task_service._actor(session, ActionType.UPDATE, member_channel="web")
        with permission_scope(user, member_grants=workspace_grants(identity[2])):
            task = await authorize_task_run(session, observed.task_id, lock=True, member_channel="web")
        run = await _locked_run(session, claim)
        if (
            run.principal_id != user.id
            or run.task_id != task.id
            or run.payer_user_id is not None
            or run.trigger_id is not None
            or run.manual_actor_id != user.id
            or claim.initiated_by_user_id != user.id
        ):
            raise ExecutionPlanError("task_authorization_lost")
        active = await execution_plan_service._revision(session, task)
        if active is None or active.revision != run.revision or task.paused_at is not None:
            raise ExecutionPlanError("plan_revision_unavailable")
        plan, methodology = _snapshot(run)
        if plan.effect_rehearsal is None or plan.dry_run:
            raise ExecutionPlanError("unsupported_execution_effects")
        step = plan.steps[0]
        user, identity, payer, resources, _ = await _authorize_step(session, run, plan, step, {})
        context = StepContext(
            run.id, run.tenant_id, run.principal_id, payer, run.effective_at, methodology, plan, run.job_id
        )
        with permission_scope(user, member_grants=workspace_grants(identity[2])):
            targets = (await _read_sources(session, context, step, {}, resources)).output
    except (PermissionError, PlannerUnavailable):
        raise ExecutionPlanError("task_authorization_lost") from None
    if not targets and type(position) is int and position == 0:
        return run, step, plan.effect_rehearsal, None, None
    if type(position) is not int or not 0 <= position < len(targets):
        raise ExecutionPlanError("task_step_unavailable")
    source, target, content_digest = targets[position]
    if not isinstance(plan.effect_rehearsal, NativeEffectRehearsal):
        condition = plan.effect_rehearsal.condition
        if not isinstance(condition, MentionFilter):
            # Do not let a different observation of the same batch settle a
            # previously reserved action, even when it picks the same target.
            signal = _analysis.get()
            evidence = signal.baseline if isinstance(condition, ActivityFilter) else signal.scores
            content_digest = effect_identity(content_digest, signal.batch, evidence)
    key = effect_identity("t99-fixture-effect-v1", run.tenant_id, run.id, step.name, source, target)
    intent = effect_identity(
        "t99-fixture-intent-v1",
        key,
        run.task_id,
        run.revision,
        run.principal_id,
        None,
        run.fingerprint,
        plan.effect_rehearsal.model_dump(mode="json"),
        content_digest,
    )
    return run, step, plan.effect_rehearsal, key, intent


def _same_claim(row, run, step, intent, claim):
    return (
        row.intent_digest == intent
        and row.task_id == run.task_id
        and row.run_id == run.id
        and row.revision == run.revision
        and row.principal_id == run.principal_id
        and row.step_name == step.name
        and row.job_id == claim.job_id
        and row.claim_attempt == claim.attempts
        and row.claim_started_at == claim.started_at
    )


async def _receipt(session, tenant, key):
    return await session.scalar(
        select(TaskEffectReceipt).where(TaskEffectReceipt.tenant_id == tenant, TaskEffectReceipt.effect_key == key)
    )


async def _effect_now(session):
    return await session.scalar(select(func.clock_timestamp()))


async def _require_capacity(session, run, config, now, *, own_id=None):
    # Caller already holds the shared task fence. A start and its later
    # settlement count once, from the effective start, not the reservation.
    ledger = TaskEffectReceipt
    scope = (ledger.tenant_id == run.tenant_id, ledger.task_id == run.task_id)
    if own_id is not None:
        scope += (ledger.id != own_id,)
    held = (await session.scalar(select(ledger.id).where(*scope, ledger.state == "started").limit(1))) is not None
    cutoff = now - EFFECT_HOUR
    recent = await session.scalar(
        select(func.count(ledger.id)).where(
            *scope,
            or_(and_(ledger.state == "reserved", ledger.reserved_at >= cutoff), ledger.started_at >= cutoff),
        )
    )
    latest = await session.scalar(select(func.max(ledger.settled_at)).where(*scope))
    error = guard_reason(config, now, recent=recent, latest_settled=latest, held=held)
    if error:
        raise ExecutionPlanError(error)


async def reserve_effect(claim, *, position=0):
    """Commit a one-hour/cooldown reservation without starting the effect."""
    async with async_session_maker() as session, session.begin():
        run, step, config, key, intent = await _authorized_scope(session, claim, position)
        prior_step = (run.result or {}).get("steps", {}).get(step.name)
        if prior_step == {"status": "done", "condition": "unmatched"}:
            return None
        if key is None:
            prior = await session.scalar(
                select(TaskEffectReceipt.id).filter_by(tenant_id=run.tenant_id, run_id=run.id).limit(1)
            )
            if prior is not None or prior_step is not None:
                raise ExecutionPlanError("task_step_outcome_requires_review")
            run.result = {**(run.result or {}), "steps": {step.name: {"status": "done", "condition": "unmatched"}}}
            return None
        row = await _receipt(session, run.tenant_id, key)
        if row is not None:
            if not _same_claim(row, run, step, intent, claim) or row.state == "started":
                raise ExecutionPlanError("task_step_outcome_requires_review")
            if row.state == "settled" and (run.result or {}).get("steps", {}).get(step.name) == {"status": "done"}:
                return None
            if row.state != "reserved":
                raise ExecutionPlanError("task_step_outcome_requires_review")
            return key
        ledger = TaskEffectReceipt
        scope = (ledger.tenant_id == run.tenant_id, ledger.task_id == run.task_id)
        now = await _effect_now(session)
        await _require_capacity(session, run, config, now)
        # Do not re-key an existing run if its captured target has drifted,
        # even after its budget window has elapsed.
        if await session.scalar(select(ledger.id).where(*scope, ledger.run_id == run.id).limit(1)) is not None:
            raise ExecutionPlanError("task_step_outcome_requires_review")
        session.add(
            ledger(
                tenant_id=run.tenant_id,
                task_id=run.task_id,
                run_id=run.id,
                revision=run.revision,
                principal_id=run.principal_id,
                job_id=claim.job_id,
                claim_attempt=claim.attempts,
                claim_started_at=claim.started_at,
                step_name=step.name,
                effect_key=key,
                intent_digest=intent,
                state="reserved",
                reserved_at=now,
            )
        )
        return key


async def _advance(claim, key, *, position, settle=False):
    async with async_session_maker() as session, session.begin():
        run, step, config, expected, intent = await _authorized_scope(session, claim, position)
        if expected is None:
            raise ExecutionPlanError("task_step_outcome_requires_review")
        row = await _receipt(session, run.tenant_id, expected)
        required = "started" if settle else "reserved"
        if key != expected or row is None or not _same_claim(row, run, step, intent, claim) or row.state != required:
            raise ExecutionPlanError("task_step_outcome_requires_review")
        now = await _effect_now(session)
        if not settle:
            # A reservation never authorizes starting after its budget window.
            if row.reserved_at < now - EFFECT_HOUR:
                raise ExecutionPlanError("effect_rehearsal_rate")
            await _require_capacity(session, run, config, now, own_id=row.id)
            # Cancellation fences the attempt only until this decision commits.
            row.state, row.started_at = "started", now
        else:
            row.state, row.settled_at = "settled", now
            steps = {**(run.result or {}).get("steps", {}), step.name: {"status": "done"}}
            run.result = {**(run.result or {}), "steps": steps}


async def run_synthetic_effect(claim):
    """Only a committed exact start may invoke the injected sink, at most once."""
    sink = require_synthetic_effect()
    key = await reserve_effect(claim)
    if key is None:
        return
    await _advance(claim, key, position=0)
    try:
        receipt = await sink(key)
    except Exception:
        raise ExecutionPlanError("task_step_outcome_requires_review") from None
    if not isinstance(receipt, str) or receipt != key:
        raise ExecutionPlanError("task_step_outcome_requires_review")
    await _advance(claim, key, position=0, settle=True)


async def disk_create_receipt(session, run, job, key, intent, *, start=False):
    """The caller holds the owner, run and connection locks. Never resume a PUT."""
    row = await session.scalar(
        select(TaskEffectReceipt)
        .where(TaskEffectReceipt.tenant_id == run.tenant_id, TaskEffectReceipt.effect_key == key)
        .with_for_update()
    )
    if start:
        if row is not None:
            raise PermissionError("disk_create_already_claimed")
        now = await _effect_now(session)
        row = TaskEffectReceipt(
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            run_id=run.id,
            revision=run.revision,
            principal_id=run.principal_id,
            job_id=job.id,
            claim_attempt=job.attempts,
            claim_started_at=job.started_at,
            step_name="disk.create",
            effect_key=key,
            intent_digest=intent,
            state="started",
            reserved_at=now,
            started_at=now,
        )
        session.add(row)
    elif (
        row is None
        or row.intent_digest != intent
        or row.run_id != run.id
        or row.task_id != run.task_id
        or row.revision != run.revision
        or row.principal_id != run.principal_id
        or row.job_id != job.id
        or row.claim_attempt != job.attempts
        or row.claim_started_at != job.started_at
    ):
        raise PermissionError("disk_create_receipt_mismatch")
    return row


async def settle_disk_create(session, receipt, outcome):
    """Keep the terminal disposition private and distinct from the run's own result."""
    if receipt.state != "started" or outcome not in {"created", "conflict", "content_verified"}:
        raise PermissionError("disk_create_receipt_mismatch")
    receipt.step_name = f"disk.create.{outcome}"
    receipt.state, receipt.settled_at = "settled", await _effect_now(session)
