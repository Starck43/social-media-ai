"""Job claims, fenced lifecycle writes and recovery; existing transaction boundaries."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.jobs.claim_outcomes import JobClaim, JobOutcomeReceipt

    from ..scheduling.job import Job


async def _project_run(session, tenant_id, run_id, job_id, job_type, status, *, code=None):
    if job_type == "task.execute" and run_id is not None:
        from app.services.task_run_worker import project_job_status

        await project_job_status(session, tenant_id, run_id, job_id, status, code=code)


async def claimed_task_run(session, job, claim, *, metadata_only=False, lock=True):
    """Check the reverse link after the caller matched the live running Job generation.

    Lock Job before TaskRun. Telegram pin checks need only the ID and use
    shared locks during output writes. Worker checkpoints and finalization
    require the full locked run. Never infer a principal or follow a rebind.
    """
    from sqlalchemy import select

    from ..planner.task_run import TaskRun

    if (
        claim.job_type != "task.execute"
        or claim.agent_task_id is not None
        or claim.task_run_id is None
        or claim.task_run_id != job.task_run_id
        or claim.initiated_by_user_id is None
        or claim.initiated_by_user_id != job.initiated_by_user_id
    ):
        return None
    statement = select(TaskRun.id if metadata_only else TaskRun).where(
        TaskRun.id == claim.task_run_id,
        TaskRun.tenant_id == claim.tenant_id,
        TaskRun.job_id == claim.job_id,
        TaskRun.principal_id == claim.initiated_by_user_id,
        TaskRun.status == "running",
    )
    if lock:
        statement = statement.with_for_update(read=metadata_only)
    return await session.scalar(statement)


class JobLifecycleMixin:
    """Lifecycle behavior for JobManager; caller/owned sessions remain explicit."""

    @staticmethod
    async def _claim(where_clause, now: Optional[datetime] = None) -> Optional["Job"]:
        """Atomically flip one matching pending job to `running`.

        Shared by `claim_next` (worker loop) and `claim_job` (operator runs a
        specific job). Cross-tenant by nature: a worker must be able to pick up
        any workspace's job, and the CLI must be able to run any job at all.
        """
        from sqlalchemy import or_, select

        from app.core.database import async_session_maker
        from app.jobs.attempt_budget import available_attempt_budget

        from ..scheduling.job import Job as JobModel

        now = now or datetime.now(timezone.utc)
        async with async_session_maker() as session:
            async with session.begin():
                stmt = (
                    select(JobModel)
                    .where(
                        JobModel.status == "pending",
                        JobModel.run_at <= now,
                        available_attempt_budget(JobModel),
                        # An ordinary handler must never inherit a canonical run.
                        or_(JobModel.task_run_id.is_(None), JobModel.job_type == "task.execute"),
                        where_clause,
                    )
                    .order_by(JobModel.run_at.asc())
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                job = (await session.execute(stmt)).scalar_one_or_none()
                if not job:
                    return None
                job.status = "running"
                job.locked_at = now
                job.started_at = now
                job.attempts = (job.attempts or 0) + 1
                await _project_run(session, job.tenant_id, job.task_run_id, job.id, job.job_type, "running")
                await session.flush()
                # Detach-safe: return after commit, expire_on_commit handles state
                return job

    @classmethod
    async def claim_next(cls, now: Optional[datetime] = None) -> Optional["Job"]:
        """
        Atomically claim the oldest due pending job (FOR UPDATE SKIP LOCKED)
        and mark it running. Safe for multiple workers.
        """
        from sqlalchemy import and_

        return await cls._claim(and_(True), now=now)

    @classmethod
    async def claim_job(cls, job_id: int, now: Optional[datetime] = None) -> Optional["Job"]:
        """Claim one specific pending job by id.

        The operator path: "run *this* task" must execute the job it just
        enqueued. `claim_next` cannot be used for it — it takes the globally
        oldest pending job, which may belong to a different workspace.
        """
        from ..scheduling.job import Job as JobModel

        return await cls._claim(JobModel.id == job_id, now=now)

    async def renew_claim(self, claim: "JobClaim", now: Optional[datetime] = None) -> bool:
        """Acknowledge a heartbeat for exactly this running generation.

        Only locked_at advances; late heartbeats cannot move it backwards.
        updated_at and outcome/attempt evidence survive.
        False means no matching claim, not proof that the handler had no effect.
        DB/commit errors propagate. This primitive does not start a timer,
        change stale replay policy or fence a provider/intermediate write.
        """
        from sqlalchemy import func, update

        from app.core.database import async_session_maker
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.jobs.claim_outcomes import JobClaim

        from ..scheduling.job import Job as JobModel

        if not isinstance(claim, JobClaim):
            raise ValueError("A validated acquired claim is required")
        tenant_id = current_tenant_id()
        if not is_bypass() and (type(tenant_id) is not int or tenant_id != claim.tenant_id):
            raise TenantContextError("Heartbeat claim does not match the current tenant")
        if now is None:
            now = datetime.now(timezone.utc)
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("Heartbeat requires an aware timestamp")
        async with async_session_maker() as session:
            async with session.begin():
                changed = (
                    await session.execute(
                        update(JobModel)
                        .where(
                            JobModel.id == claim.job_id,
                            JobModel.tenant_id == claim.tenant_id,
                            JobModel.job_type == claim.job_type,
                            JobModel.agent_task_id.is_not_distinct_from(claim.agent_task_id),
                            JobModel.status == "running",
                            JobModel.attempts == claim.attempts,
                            JobModel.started_at == claim.started_at,
                        )
                        .values(locked_at=func.greatest(JobModel.locked_at, now), updated_at=JobModel.updated_at)
                        .returning(JobModel.id)
                    )
                ).scalar_one_or_none()
        return changed == claim.job_id

    @staticmethod
    def _claim_predicates(model, claim: "JobClaim") -> tuple:
        return (
            model.id == claim.job_id,
            model.tenant_id == claim.tenant_id,
            model.job_type == claim.job_type,
            model.agent_task_id.is_not_distinct_from(claim.agent_task_id),
            model.attempts == claim.attempts,
            model.started_at == claim.started_at,
        )

    @staticmethod
    def _require_claim_tenant(claim: "JobClaim", message: str) -> None:
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.jobs.claim_outcomes import JobClaim

        if not isinstance(claim, JobClaim):
            raise ValueError("A validated acquired claim is required")
        if not is_bypass() and current_tenant_id() != claim.tenant_id:
            raise TenantContextError(message)

    async def record_progress(self, claim: "JobClaim", progress: dict) -> bool:
        """Store a bounded progress snapshot for exactly this running generation.

        Display data only: other result keys survive; locked_at, updated_at and
        outcome evidence are untouched. False means no matching running claim
        (cancelled, reaped or finished); DB/commit errors propagate.
        """
        from sqlalchemy import select, update

        from app.core.database import async_session_maker

        from ..scheduling.job import Job as JobModel

        self._require_claim_tenant(claim, "Progress claim does not match the current tenant")
        if not isinstance(progress, dict):
            raise ValueError("Progress snapshot must be a mapping")
        predicates = (*self._claim_predicates(JobModel, claim), JobModel.status == "running")
        async with async_session_maker() as session:
            async with session.begin():
                current = (
                    await session.execute(select(JobModel.id, JobModel.result).where(*predicates).with_for_update())
                ).one_or_none()
                if current is None:
                    return False
                result = dict(current.result) if isinstance(current.result, dict) else {}
                result["progress"] = {**progress, "attempt": claim.attempts}
                await session.execute(
                    update(JobModel)
                    .where(*predicates)
                    .values(result=result, updated_at=JobModel.updated_at)
                    .execution_options(synchronize_session=False)
                )
        return True

    async def record_pipeline_checkpoint(self, claim: "JobClaim", checkpoint: dict) -> bool:
        """Persist a bounded composed-task stage receipt under the live claim."""
        from sqlalchemy import select, update

        from app.core.database import async_session_maker

        from ..scheduling.job import Job as JobModel

        self._require_claim_tenant(claim, "Pipeline checkpoint does not match the current tenant")
        if claim.job_type != "analyze" or not isinstance(checkpoint, dict):
            raise ValueError("A composed analyze claim and checkpoint are required")
        predicates = (*self._claim_predicates(JobModel, claim), JobModel.status == "running")
        async with async_session_maker() as session:
            async with session.begin():
                current = (
                    await session.execute(select(JobModel.id, JobModel.result).where(*predicates).with_for_update())
                ).one_or_none()
                if current is None:
                    return False
                result = dict(current.result) if isinstance(current.result, dict) else {}
                result["pipeline"] = checkpoint
                await session.execute(
                    update(JobModel)
                    .where(*predicates)
                    .values(result=result, updated_at=JobModel.updated_at)
                    .execution_options(synchronize_session=False)
                )
        return True

    async def delete_pending_for_task(self, session: "AsyncSession", *, tenant_id: int, task_id: int) -> int:
        """Remove this task's queued occurrences that never started.

        A scheduled task has one queued occurrence at a time; its payload was
        snapshotted from the schedule and definition that existed when it was
        admitted. When that definition changes, or the task is paused/deleted,
        the queued row must not run the old plan. Rows whose previous attempt
        left an unconfirmed external outcome are retained for review. Claimed
        (`running`) and terminal rows are history and are left alone.

        The caller owns the transaction: scheduling the new definition and
        dropping the stale occurrence commit or roll back together.
        """
        from sqlalchemy import select

        from app.jobs.recovery_policy import outcome_unconfirmed

        from ..scheduling.job import Job as JobModel

        rows = (
            (
                await session.execute(
                    select(JobModel)
                    .where(
                        JobModel.tenant_id == tenant_id,
                        JobModel.agent_task_id == task_id,
                        JobModel.status == "pending",
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        removed = 0
        for row in rows:
            if outcome_unconfirmed(row.error):
                continue
            await session.delete(row)
            removed += 1
        return removed

    async def cancel_pending(self, job_id: int) -> bool:
        """Cancel a queued row that no worker has claimed yet (it never ran).

        Conditional on `pending` with zero attempts, so a concurrent claim wins
        and this returns False. Canonical retries can also be cancelled because
        their checkpoint tracks the effects committed by earlier attempts.
        """
        from sqlalchemy import and_, or_, update

        from app.core.database import async_session_maker
        from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR

        from ..scheduling.job import Job as JobModel

        scope = self._recovery_scope(JobModel)
        now = datetime.now(timezone.utc)
        async with async_session_maker() as session:
            async with session.begin():
                changed = (
                    await session.execute(
                        update(JobModel)
                        .where(
                            JobModel.id == job_id,
                            JobModel.status == "pending",
                            or_(
                                JobModel.attempts == 0,
                                and_(JobModel.job_type == "task.execute", JobModel.task_run_id.is_not(None)),
                            ),
                            *scope,
                        )
                        .values(status="failed", error=CANCELLED_BEFORE_START_ERROR, finished_at=now)
                        .returning(JobModel.tenant_id, JobModel.task_run_id, JobModel.id, JobModel.job_type)
                        .execution_options(synchronize_session=False)
                    )
                ).one_or_none()
                if changed is not None:
                    await _project_run(session, *changed, "cancelled", code="task_cancelled")
        return changed is not None

    async def settle_cancelled_discard(self, claim: "JobClaim") -> Optional[int]:
        """After a cancelled collect drained: remove rows it staged after the cancel.

        Runs once per cancellation (`settled`), only for the generation that an
        operator cancelled with "discard". Returns rows removed, or None.
        """
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR

        from ..scheduling.job import Job as JobModel
        from .collected_item_manager import CollectedItemManager

        self._require_claim_tenant(claim, "Cancellation claim does not match the current tenant")
        if claim.job_type != "collect":
            return None
        async with async_session_maker() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        select(JobModel)
                        .where(
                            *self._claim_predicates(JobModel, claim),
                            JobModel.status == "failed",
                            JobModel.error == OPERATOR_CANCELLED_ERROR,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None or not isinstance(row.result, dict):
                    return None
                cancellation = row.result.get("cancellation")
                if (
                    not isinstance(cancellation, dict)
                    or cancellation.get("discard_collected") is not True
                    or cancellation.get("settled") is True
                ):
                    return None
                removed = await CollectedItemManager.delete_run(session, claim.job_id)
                earlier = cancellation.get("discarded")
                row.result = {
                    **row.result,
                    "cancellation": {
                        **cancellation,
                        "discarded": (earlier if type(earlier) is int and earlier >= 0 else 0) + removed,
                        "settled": True,
                    },
                }
        return removed

    async def cancel_running(
        self, claim: "JobClaim", *, discard_collected: Optional[bool] = None, expected_operator_state: str | None = None
    ) -> bool:
        """Cancel only the running generation observed by an authorized operator.

        This fences the Job write, not external effects or Task summaries. False
        means the snapshot no longer matches; database/commit errors propagate.
        `discard_collected` (run-status modal) records the operator's choice in
        `result["cancellation"]`; for a collect run `True` also deletes the rows
        this run staged, in the same transaction. None keeps the legacy write.
        """
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.jobs.claim_outcomes import JobClaim

        from ..scheduling.job import Job as JobModel

        if not isinstance(claim, JobClaim):
            raise ValueError("A validated running snapshot is required")
        if not is_bypass() and current_tenant_id() != claim.tenant_id:
            raise TenantContextError("Cancellation snapshot does not match the current tenant")
        if expected_operator_state is not None:
            from app.models.managers.job_manager import valid_job_key

            if not all(valid_job_key(value) for value in (claim.job_id, claim.tenant_id, claim.attempts)):
                return False
            if claim.agent_task_id is not None and not valid_job_key(claim.agent_task_id):
                return False
        async with async_session_maker() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        select(JobModel)
                        .where(
                            JobModel.id == claim.job_id,
                            JobModel.tenant_id == claim.tenant_id,
                            JobModel.job_type == claim.job_type,
                            JobModel.agent_task_id.is_not_distinct_from(claim.agent_task_id),
                            JobModel.status == "running",
                            JobModel.attempts == claim.attempts,
                            JobModel.started_at == claim.started_at,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    return False
                if expected_operator_state is not None:
                    from app.jobs.operator_policy import operator_admitted

                    if not await operator_admitted(session, row, "cancel", expected_operator_state):
                        return False
                now = datetime.now(timezone.utc)
                row.status = "failed"
                row.error = "Cancelled by operator"
                row.finished_at = now
                if discard_collected is not None:
                    discard = discard_collected is True and claim.job_type == "collect"
                    cancellation: dict = {"requested_at": now.isoformat(), "discard_collected": discard}
                    if discard:
                        from .collected_item_manager import CollectedItemManager

                        cancellation["discarded"] = await CollectedItemManager.delete_run(session, claim.job_id)
                        cancellation["settled"] = False
                    previous = row.result if isinstance(row.result, dict) else {}
                    row.result = {**previous, "cancellation": cancellation}
                await _project_run(
                    session, row.tenant_id, row.task_run_id, row.id, row.job_type, "cancelled", code="task_cancelled"
                )
            # Return success only after the cancellation commit is acknowledged.
        return True

    @classmethod
    async def _write_task_outcome(
        cls,
        session: "AsyncSession",
        claim: "JobClaim",
        *,
        status: str,
        error: Optional[str],
        completed_at: datetime,
        refresh_alias: bool = False,
    ) -> None:
        """Settle a terminal receipt in the caller's transaction, after the Job lock."""
        from sqlalchemy import select, update

        schedule = await cls._schedule_model(session)
        unavailable = "Job task outcome target unavailable; completion not committed."
        scope = (schedule.id == claim.agent_task_id, schedule.tenant_id == claim.tenant_id)
        if refresh_alias:
            # Only checkpoint settlement owns a compatibility mirror refresh.
            if claim.job_type != "digest":
                raise RuntimeError(unavailable)
            scope += (schedule.job_type == claim.job_type,)

        values = {"last_run_at": completed_at, "last_status": status, "last_error": error}
        if status == "ok":
            # Lock the decision through the update. A missing key or JSON null
            # leaves a recurring schedule alone. A missing row aborts settlement.
            trial = select(schedule.payload["deactivate_after_success"]).where(*scope).with_for_update()
            flag = (await session.execute(trial)).one_or_none()
            if flag is None:
                raise RuntimeError(unavailable)
            if flag[0] is True:
                values.update(is_active=False, next_run_at=None)

        write = update(schedule).where(*scope).values(**values)
        if refresh_alias:
            # Fingerprint the actual post-update row, even with a cached instance.
            write = write.returning(schedule).execution_options(populate_existing=True)
        else:
            write = write.returning(schedule.id)
        target = (await session.execute(write)).scalar_one_or_none()
        if target is None:
            raise RuntimeError(unavailable)
        if refresh_alias:
            from app.services.planner.legacy_migration import compatibility_writer

            await compatibility_writer.refresh_agent(session, target)

    async def _finalize_claim(
        self,
        job_id: int,
        claim: "JobClaim",
        *,
        result: Optional[dict] = None,
        llm_cost: Optional[float] = None,
        error: Optional[str] = None,
        allow_retry: bool = True,
    ) -> "JobOutcomeReceipt":
        """Commit one claimed Job and its terminal Task summary in one transaction.

        This is not latest-run ordering, an outbox or safe external-effect replay.
        DB exceptions propagate: no lost-claim or rollback inference is made.
        """
        from copy import deepcopy

        from sqlalchemy import select

        from app.core.config import settings
        from app.core.database import async_session_maker
        from app.jobs.claim_outcomes import JobOutcomeReceipt, OutcomeAck

        from ..scheduling.job import Job as JobModel

        self._require_claim_tenant(claim, "Outcome claim does not match the current tenant")
        if type(job_id) is not int or job_id != claim.job_id:
            raise ValueError("Job ID does not match the acquired claim")
        async with async_session_maker() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        select(JobModel)
                        .where(
                            *self._claim_predicates(JobModel, claim),
                            JobModel.status == "running",
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if (
                    row is None
                    or row.initiated_by_user_id != claim.initiated_by_user_id
                    or row.task_run_id != claim.task_run_id
                    or (claim.job_type != "task.execute" and row.task_run_id is not None)
                    or (claim.job_type == "task.execute" and await claimed_task_run(session, row, claim) is None)
                ):
                    return JobOutcomeReceipt(claim, OutcomeAck.CLAIM_LOST, error="Job claim no longer owned")
                now = datetime.now(timezone.utc)
                if error is None:
                    row.status = "done"
                    row.result = result
                    row.error = None
                    row.finished_at = now
                    ack = OutcomeAck.DONE
                else:
                    row.error = error[:2000]
                    if result is not None:
                        row.result = result
                    if allow_retry and claim.attempts < row.max_attempts:
                        row.status = "pending"
                        row.run_at = now + timedelta(
                            seconds=settings.JOB_RETRY_BACKOFF_SECONDS * (2 ** (claim.attempts - 1))
                        )
                        ack = OutcomeAck.RETRY
                    else:
                        row.status = "failed"
                        row.finished_at = now
                        ack = OutcomeAck.FAILED
                if llm_cost is not None:
                    row.llm_cost = float(llm_cost)
                if ack != OutcomeAck.RETRY and claim.agent_task_id is not None:
                    await self._write_task_outcome(
                        session,
                        claim,
                        status="ok" if ack == OutcomeAck.DONE else "failed",
                        error=row.error,
                        completed_at=now,
                    )
                if row.task_run_id is not None:
                    from app.jobs.recovery_policy import outcome_unconfirmed

                    run_status = "unknown" if outcome_unconfirmed(row.error) else row.status
                    run_code = {"failed": "task_execution_failed", "unknown": "task_outcome_unknown"}.get(run_status)
                    await _project_run(
                        session, row.tenant_id, row.task_run_id, row.id, row.job_type, run_status, code=run_code
                    )
                receipt = JobOutcomeReceipt(claim, ack, result=deepcopy(row.result), error=row.error)
            # A receipt is returned only after BOTH rows' commit is acknowledged.
        return receipt

    async def mark_done(
        self,
        job_id: int,
        result: Optional[dict] = None,
        llm_cost: Optional[float] = None,
        *,
        claim: "JobClaim",
    ) -> "JobOutcomeReceipt":
        """Commit success only for the acquired running generation."""
        return await self._finalize_claim(job_id, claim, result=result, llm_cost=llm_cost)

    async def mark_failed(
        self,
        job_id: int,
        error: str,
        allow_retry: bool = True,
        *,
        result: Optional[dict] = None,
        llm_cost: Optional[float] = None,
        claim: "JobClaim",
    ) -> "JobOutcomeReceipt":
        """Commit failure or schedule backoff for the acquired running generation."""
        if not isinstance(error, str):
            raise ValueError("Job failure requires an error string")
        return await self._finalize_claim(
            job_id, claim, error=error, allow_retry=allow_retry, result=result, llm_cost=llm_cost
        )

    async def reap_stale(self, timeout_minutes: int = 30) -> int:
        """Stop unavailable budgets and quarantine stale owned executions.

        Both writes retain eligibility/budget/tenant predicates and evidence.
        A stale lease does not prove no external effect: never requeue it.
        Return the actual number of below-budget stale rows quarantined.
        Budget-stop count remains separate; running evidence is not cleared.
        Each stopped row's owning Task summary is written in the SAME transaction
        unless the Task already records a later trigger or outcome.
        """
        from sqlalchemy import and_, func, or_, update

        from app.core.database import async_session_maker
        from app.jobs.attempt_budget import (
            ATTEMPT_BUDGET_STOP_PREFIX,
            available_attempt_budget,
            unavailable_attempt_budget,
        )
        from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX

        from ..scheduling.job import Job as JobModel

        scope = self._recovery_scope(JobModel)
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=timeout_minutes)
        stop_eligible = or_(
            and_(JobModel.status == "running", JobModel.locked_at < cutoff),
            and_(JobModel.status == "pending", JobModel.run_at <= now),
        )
        stopped_evidence = (
            JobModel.tenant_id,
            JobModel.agent_task_id,
            func.coalesce(JobModel.started_at, JobModel.created_at),
            JobModel.error,
            JobModel.task_run_id,
            JobModel.id,
            JobModel.job_type,
        )
        async with async_session_maker() as session:
            async with session.begin():
                budget_stopped = (
                    await session.execute(
                        update(JobModel)
                        .where(stop_eligible, unavailable_attempt_budget(JobModel), *scope)
                        .values(
                            status="failed",
                            finished_at=now,
                            error=func.concat(ATTEMPT_BUDGET_STOP_PREFIX, func.coalesce(JobModel.error, "")),
                        )
                        .returning(*stopped_evidence)
                        .execution_options(synchronize_session=False)
                    )
                ).all()
                quarantined = (
                    await session.execute(
                        update(JobModel)
                        .where(
                            available_attempt_budget(JobModel),
                            JobModel.status == "running",
                            JobModel.locked_at < cutoff,
                            *scope,
                        )
                        .values(
                            status="failed",
                            finished_at=now,
                            error=func.concat(OUTCOME_UNCONFIRMED_PREFIX, func.coalesce(JobModel.error, "")),
                        )
                        .returning(*stopped_evidence)
                        .execution_options(synchronize_session=False)
                    )
                ).all()
                for tenant_id, task_id, attempt_started_at, error, run_id, job_id, job_type in (
                    *budget_stopped,
                    *quarantined,
                ):
                    await _project_run(
                        session, tenant_id, run_id, job_id, job_type, "unknown", code="task_outcome_unknown"
                    )
                    # Never use the legacy link on a canonical or mixed job.
                    if run_id is None and job_type != "task.execute":
                        await self._write_stopped_task_outcome(
                            session, tenant_id, task_id, attempt_started_at=attempt_started_at, error=error, now=now
                        )
            # The count is returned only after the Job and Task writes commit together.
        return len(quarantined)

    @staticmethod
    def _recovery_scope(model) -> list:
        """Tenant predicate for recovery writes; explicit bypass is cross-workspace.

        A missing or malformed tenant fails closed before any session is opened.
        """
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass

        if is_bypass():
            return []
        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0:
            raise TenantContextError("Stale recovery requires a tenant scope or an explicit bypass")
        return [model.tenant_id == tenant_id]

    @classmethod
    async def _write_stopped_task_outcome(
        cls,
        session: "AsyncSession",
        tenant_id: int,
        task_id: Optional[int],
        *,
        attempt_started_at: datetime,
        error: Optional[str],
        now: datetime,
    ) -> None:
        """Project one stopped attempt onto its owned Task in the caller's transaction.

        A Task whose last trigger or outcome is later than this attempt's start
        keeps that newer evidence: an old quarantine never hides a newer run.
        A missing or newer Task is not an error; the Job row stays authoritative.
        """
        if task_id is None:
            return
        from sqlalchemy import or_, update

        schedule = await cls._schedule_model(session)

        await session.execute(
            update(schedule)
            .where(
                schedule.id == task_id,
                schedule.tenant_id == tenant_id,
                or_(schedule.last_run_at.is_(None), schedule.last_run_at <= attempt_started_at),
            )
            .values(last_status="failed", last_error=error, last_run_at=now)
            .execution_options(synchronize_session=False)
        )
