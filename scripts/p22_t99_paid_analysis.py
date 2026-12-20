"""Private T99 rehearsal for a lost single-source text analysis response.

This consumes only an already persisted reconciliation event. It neither records
provider evidence nor retries a dispatch or changes the execution outcome.
"""

from dataclasses import dataclass

from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import Job, LLMDispatchReceipt, LLMOutcomeEvent
from app.models.billing.billing import PersonalBillingAccount
from app.models.billing.dispatch import PersonalLLMDispatch
from app.models.billing.ledger import PersonalLLMBudgetDay, PersonalLLMReservation, PersonalLLMReservationState
from app.models.planner import TaskRun
from app.services.ai.attempt_journal import PURPOSE_ANALYSIS
from app.services.social.vk_connections import without_vk_renewal
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import authorize_task_run
from app.services.task_run_effect_preview import lock_effect_preview_source
from app.services.task_run_worker import JOB_TYPE, _authorize_step, _snapshot


@dataclass(frozen=True)
class AnalysisAttempt:
    tenant_id: int
    task_id: int
    revision: int
    run_id: int
    job_id: int
    payer_id: int
    account_id: int
    dispatch_id: str


def _require(condition):
    if not condition:
        raise PermissionError("analysis_reconciliation_unavailable")


async def reconcile_analysis(attempt: AnalysisAttempt, *, event_id: str) -> bool:
    """Recheck one manual caller and settle at most once under existing ledger locks."""
    actor = get_current_user()
    _require(
        settings.DB_SCHEMA == TaskRun.__table__.schema == "t99_settlement_drill"
        and settings.PERSONAL_BILLING_ENABLED
        and not is_bypass()
        and actor is not None
        and current_tenant_id() == attempt.tenant_id
        and actor.id == attempt.payer_id
        and all(
            type(v) is int and v > 0
            for v in (
                attempt.tenant_id,
                attempt.task_id,
                attempt.revision,
                attempt.run_id,
                attempt.job_id,
                attempt.payer_id,
                attempt.account_id,
            )
        )
        and all(type(v) is str and len(v) == 32 for v in (attempt.dispatch_id, event_id))
    )
    tenant = attempt.tenant_id
    async with async_session_maker() as session, session.begin():
        _require(
            await session.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        )
        task = await authorize_task_run(session, attempt.task_id, lock=True, member_channel="web")
        current = await execution_plan_service._revision(session, task)
        _require(current and current.revision == attempt.revision and task.paused_at is None)
        job = await session.scalar(
            select(Job)
            .filter_by(
                tenant_id=tenant,
                id=attempt.job_id,
                task_run_id=attempt.run_id,
                job_type=JOB_TYPE,
                agent_task_id=None,
                initiated_by_user_id=actor.id,
            )
            .with_for_update()
        )
        run = await session.scalar(
            select(TaskRun)
            .filter_by(
                tenant_id=tenant,
                task_id=task.id,
                revision=attempt.revision,
                id=attempt.run_id,
                job_id=attempt.job_id,
                principal_id=actor.id,
                manual_actor_id=actor.id,
                payer_user_id=actor.id,
                trigger_id=None,
            )
            .with_for_update()
        )
        _require(
            job
            and run
            and job.finished_at is not None
            and job.status in {"done", "failed"}
            and run.status == job.status
        )
        plan, _ = _snapshot(run)
        _require(
            not plan.dry_run
            and plan.pay_with_own_account
            and len(plan.bindings) == 1
            and [step.operation for step in plan.steps] == ["social.cached", "social.analyze"]
        )
        read, analyze = plan.steps
        binding = plan.bindings[0]
        _require(list(read.bindings) == [binding.name] and list(analyze.inputs.get("posts", ())) == [read.name])
        await lock_effect_preview_source(session, tenant, binding.resource_id)
        with without_vk_renewal():
            _, _, payer, resources, _ = await _authorize_step(session, run, plan, analyze, {read.name: []})
        _require(
            payer == actor.id and len(resources) == 1 and resources[0].selection.resource_id == binding.resource_id
        )
        await _settlement_scope(session, attempt, binding.resource_id, event_id)
        return await PersonalLLMBudgetDay.objects.observe_event(tenant_id=tenant, event_id=event_id, session=session)


async def _settlement_scope(session, attempt, source_id, event_id):
    # The disposable stand has one producer. Refuse concurrent inserts during
    # the inventory instead of accepting the first of two competing outcomes.
    await session.execute(
        text(
            "LOCK TABLE t99_settlement_drill.llm_dispatch_receipts, "
            "t99_settlement_drill.personal_llm_dispatches, t99_settlement_drill.llm_outcome_events "
            "IN SHARE MODE NOWAIT"
        )
    )
    # A fallback or fan-out would require a separate per-dispatch proof.
    for model in (LLMDispatchReceipt, PersonalLLMDispatch):
        rows = (
            await session.scalars(select(model).filter_by(tenant_id=attempt.tenant_id, job_id=attempt.job_id).limit(2))
        ).all()
        _require(len(rows) == 1)
        row = rows[0]
        _require(
            row.dispatch_id == attempt.dispatch_id
            and row.source_id == source_id
            and row.agent_task_id is None
            and row.agent_session_id is None
            and row.purpose == PURPOSE_ANALYSIS
            and row.stage == "text_analysis"
        )
        if model is LLMDispatchReceipt:
            day = row.utc_day
        else:
            _require(
                row.utc_day == day
                and row.payer_user_id == row.initiated_by_user_id == attempt.payer_id
                and row.account_id == attempt.account_id
            )

    account = await session.scalar(
        select(PersonalBillingAccount)
        .filter_by(id=attempt.account_id, user_id=attempt.payer_id, is_active=True)
        .with_for_update()
    )
    _require(account and account.configured_at is not None)
    scope = dict(dispatch_id=attempt.dispatch_id, account_id=account.id, utc_day=day)
    _require(await session.scalar(select(PersonalLLMReservation).filter_by(**scope)))
    state = await session.scalar(select(PersonalLLMReservationState).filter_by(**scope).with_for_update())
    events = (
        await session.scalars(
            select(LLMOutcomeEvent).filter_by(tenant_id=attempt.tenant_id, dispatch_id=attempt.dispatch_id).limit(3)
        )
    ).all()
    _require(state and len(events) == 2)
    initial, final = sorted(events, key=lambda item: item.id)
    _require(
        initial.event_kind == "observation"
        and initial.dispatch_state == "possible"
        and initial.outcome == "unknown"
        and final.event_kind == "reconciliation"
        and final.event_id == event_id
        and final.dispatch_state == "response_received"
        and final.outcome == "succeeded"
        and final.cost_certainty in {"priced", "free"}
        and final.cost_usd is not None
        and final.observed_at >= initial.observed_at
        and (state.status, state.latest_event_id) in {("reserved", initial.event_id), ("settled", final.event_id)}
    )
