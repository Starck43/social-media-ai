from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from app.tasks.schedule_storage import (
    ScheduleRetired,
    delivery_paused,
    legacy_schedules_available,
    require_schedule_storage,
)

from .base_manager import BaseManager
from .job_lifecycle import JobLifecycleMixin

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..scheduling.job import Job

# Remove jobs that finished more than this ago to keep the queue readable.
# Running/pending/failed rows survive — they need human attention or are in
# flight. Only "done" rows older than the threshold are pruned.
JOB_CLEANUP_AFTER_HOURS = 24


def valid_job_key(value: object) -> bool:
    """Queue and related workspace, schedule and receipt keys are PostgreSQL integers."""
    return type(value) is int and 0 < value <= 2_147_483_647


def web_attention_criteria(job_model):
    """Safe JSON text predicates for completed jobs that still need attention.

    `as_string()` uses JSON text extraction and avoids casts on legacy or
    malformed result values. Unexpected non-empty values are conservatively
    surfaced for a human rather than silently classified as clean success.
    """
    from sqlalchemy import func, or_

    def value(key: str):
        return func.trim(func.lower(func.coalesce(job_model.result[key].as_string(), "")))

    counters = ("error", "errors", "staged_errors", "rate_limited", "collection_errors", "collection_rate_limited")
    review_flags = ("needs_review", "review_required", "operator_review", "delivery_review")
    code_fields = ("status", "error", "diagnostic_code", "delivery_status")
    review_codes = ("partial_delivery_requires_review", "digest_run_in_progress_requires_review")
    return or_(
        value("status").in_(("partial", "partial_success", "failed", "error", "requires_review")),
        *(value(key).notin_(("", "0", "false", "null", "none")) for key in counters),
        *(value(key).in_(("true", "1", "yes")) for key in review_flags),
        *(value(key).contains(code) for key in code_fields for code in review_codes),
    )


def web_page_status_criteria(job_model, statuses: list[str], include_attention: bool | None):
    """Combine status filters with the active/history attention policy."""
    from sqlalchemy import and_, not_, or_

    status_criteria = job_model.status.in_(statuses)
    if include_attention is True and "done" not in statuses:
        return or_(status_criteria, and_(job_model.status == "done", web_attention_criteria(job_model)))
    if include_attention is False and "done" in statuses:
        return and_(status_criteria, not_(web_attention_criteria(job_model)))
    return status_criteria


class JobManager(JobLifecycleMixin, BaseManager["Job"]):
    """Manager for the Job queue: enqueue, atomic claim, retries."""

    def __init__(self):
        from ..scheduling.job import Job

        super().__init__(Job)

    @staticmethod
    def pending_analysis_retry_matches(
        job,
        *,
        tenant_id: int,
        analysis_id: int,
        source_id: int,
        staged_window: dict,
        initiated_by_user_id: int,
        now: datetime | None = None,
    ) -> bool:
        """Whether an old pending row can be explicitly resumed for one analysis."""
        from app.services.ai.analysis_retry import parse_staged_window

        now = now or datetime.now(timezone.utc)
        if (
            type(tenant_id) is not int
            or tenant_id <= 0
            or type(analysis_id) is not int
            or analysis_id <= 0
            or type(source_id) is not int
            or source_id <= 0
            or type(initiated_by_user_id) is not int
            or initiated_by_user_id <= 0
            or job is None
            or job.tenant_id != tenant_id
            or job.job_type != "analyze"
            or job.agent_task_id is not None
            or job.status != "pending"
            or not isinstance(job.run_at, datetime)
            or job.run_at.utcoffset() is None
            or job.run_at > now
            or job.attempts != 0
            or job.initiated_by_user_id not in (None, initiated_by_user_id)
        ):
            return False
        payload = job.payload if isinstance(job.payload, dict) else {}
        marker = payload.get("retry_analytics_id")
        if marker is not None and (type(marker) is not int or marker != analysis_id):
            return False
        source_ids = payload.get("source_ids")
        if (
            not isinstance(source_ids, list)
            or len(source_ids) != 1
            or type(source_ids[0]) is not int
            or source_ids[0] != source_id
        ):
            return False
        try:
            return parse_staged_window(payload.get("staged_window")) == staged_window
        except ValueError:
            return False

    async def adopt_pending_analysis_retry(
        self,
        *,
        job_id: int,
        tenant_id: int,
        analysis_id: int,
        source_id: int,
        staged_window: dict,
        initiated_by_user_id: int,
    ) -> bool:
        """Stamp and resume one exact legacy pending retry under admission/row locks."""
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.core.permissions import get_current_user
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass

        from ..scheduling.job import Job as JobModel

        actor = get_current_user()
        trusted_actor_id = getattr(actor, "id", None)
        if (
            is_bypass()
            or type(current_tenant_id()) is not int
            or current_tenant_id() != tenant_id
            or type(trusted_actor_id) is not int
            or trusted_actor_id <= 0
            or trusted_actor_id != initiated_by_user_id
        ):
            raise TenantContextError("Pending retry does not match the authenticated workspace actor")
        now = datetime.now(timezone.utc)
        async with async_session_maker() as session:
            async with session.begin():
                await self.lock_source_admission(session, tenant_id)
                job = (
                    await session.execute(
                        select(JobModel)
                        .where(JobModel.id == job_id, JobModel.tenant_id == tenant_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if not self.pending_analysis_retry_matches(
                    job,
                    tenant_id=tenant_id,
                    analysis_id=analysis_id,
                    source_id=source_id,
                    staged_window=staged_window,
                    initiated_by_user_id=initiated_by_user_id,
                    now=now,
                ):
                    return False
                if await self._source_conflict(session, tenant_id, {"source_ids": [source_id]}, exclude=job_id):
                    return False
                payload = dict(job.payload)
                payload["retry_analytics_id"] = analysis_id
                job.payload = payload
                if job.initiated_by_user_id is None:
                    job.initiated_by_user_id = initiated_by_user_id
                await session.flush()
        return True

    async def enqueue(
        self,
        job_type: str,
        payload: Optional[dict] = None,
        *,
        agent_task_id: Optional[int] = None,
        tenant_id: Optional[int] = None,
        initiated_by_user_id: Optional[int] = None,
        run_at: Optional[datetime] = None,
        max_attempts: Optional[int] = None,
        session: Optional["AsyncSession"] = None,
    ) -> "Job":
        """Create a pending job.

        `tenant_id` is honoured only in bypass mode (CLI/worker): it lets the
        caller stamp the owning tenant's id explicitly instead of falling back
        to the bootstrap owner workspace. In a normal tenant scope it is
        ignored (the scope wins). A historical schedule link may only
        be read on an existing job, never supplied for a new one.
        """
        from app.core.config import settings

        if delivery_paused(job_type):
            raise PermissionError("scheduled_delivery_paused")
        if agent_task_id is not None:
            raise ScheduleRetired("retired_schedule_reference")
        fields = dict(
            job_type=job_type,
            initiated_by_user_id=initiated_by_user_id,
            run_at=run_at or datetime.now(timezone.utc),
            max_attempts=max_attempts or settings.JOB_MAX_ATTEMPTS,
        )
        if job_type != "collect":
            # BaseManager.create already owns the transaction and stamps the tenant.
            if session is not None:
                fields["session"] = session
            return await self.create(tenant_id=tenant_id, payload=payload or {}, **fields)

        # Select collection grants inside the insertion transaction.
        async with self._get_owned_session(session) as owned:
            from app.services.social.telegram_queue_selection import _snapshot_queue_bindings

            stamped = await self._apply_tenant(owned, {"tenant_id": tenant_id})
            payload = await _snapshot_queue_bindings(owned, payload, stamped["tenant_id"])
            return await self.create(session=owned, tenant_id=stamped["tenant_id"], payload=payload, **fields)

    async def admit_source_job(
        self,
        job_type: str,
        payload: Optional[dict] = None,
        *,
        agent_task_id: Optional[int] = None,
        tenant_id: Optional[int] = None,
        initiated_by_user_id: Optional[int] = None,
        run_at: Optional[datetime] = None,
        max_attempts: Optional[int] = None,
        session: Optional["AsyncSession"] = None,
    ) -> "Job":
        """Admit an explicit collect/analyze run, or report an occupied source.

        Keep low-level enqueue available for new-input wakeups: coalescing a
        wakeup into an already-running batch could strand those new raw inputs.
        All task/manual run surfaces use this guarded boundary instead.

        The source gate also protects an existing occurrence of the same task.
        """
        from app.jobs.source_activity import SOURCE_JOB_TYPES, SourceJobBusy

        if job_type not in SOURCE_JOB_TYPES:
            raise ValueError("Source admission only accepts collect/analyze")
        if agent_task_id is not None:
            raise ScheduleRetired("retired_schedule_reference")
        if session is None:
            from app.core.database import async_session_maker

            async with async_session_maker() as owned:
                async with owned.begin():
                    try:
                        return await self.admit_source_job(
                            job_type,
                            payload,
                            tenant_id=tenant_id,
                            initiated_by_user_id=initiated_by_user_id,
                            run_at=run_at,
                            max_attempts=max_attempts,
                            session=owned,
                        )
                    except SourceJobBusy as busy:
                        # Rollback expires attached rows. Keep the loaded conflict
                        # available after this manager-owned session closes.
                        owned.expunge(busy.job)
                        raise
        from app.core.tenant_context import current_tenant_id, is_bypass

        if tenant_id is None and not is_bypass():
            tenant_id = current_tenant_id()
        stamped = await self._apply_tenant(session, {"tenant_id": tenant_id})
        tenant_id = stamped["tenant_id"]
        await self.lock_source_admission(session, tenant_id)
        existing = await self._source_conflict(session, tenant_id, payload)
        if existing is not None:
            raise SourceJobBusy(existing)
        return await self.enqueue(
            job_type,
            payload,
            tenant_id=tenant_id,
            initiated_by_user_id=initiated_by_user_id,
            run_at=run_at,
            max_attempts=max_attempts,
            session=session,
        )

    async def _source_conflict(self, session, tenant_id, payload, *, exclude=None):
        """The caller holds the workspace lock across both queue checks and insertion."""
        from app.jobs.source_activity import job_source_ids, source_conflict

        jobs, links, active = await self._source_activity_context(session, tenant_id, include_runs=True)
        if exclude is not None:
            jobs = [job for job in jobs if job.id != exclude]
        ordinary = source_conflict(payload, None, jobs, links, active)
        if ordinary is not None:
            return ordinary
        requested = job_source_ids(payload, None, links, active)
        busy = await self._run_activity(session, tenant_id, jobs, requested)
        return next(iter(busy.values()), None)

    @staticmethod
    async def _run_activity(session, tenant_id, jobs, requested):
        runs = [job for job in jobs if job.job_type == "task.execute"]
        if not runs or not requested:
            return {}
        from app.services.collection.staged_consumers import active_source_jobs

        return await active_source_jobs(session, tenant_id, runs, requested)

    @staticmethod
    async def ordinary_sources_busy(session, tenant_id, requested):
        """Compare authorized sources with the queue under the workspace lock."""
        from sqlalchemy import select

        from app.jobs.source_activity import (
            ACTIVE_JOB_STATUSES,
            SOURCE_JOB_TYPES,
            admitted_source_scope,
            job_source_ids,
        )
        from app.models.scheduling.job import Job

        # Only the intersection matters. All-active and discovery jobs cover
        # every requested source, so no live source or schedule lookup is needed.
        query = select(Job.payload, Job.agent_task_id.is_not(None)).where(
            Job.tenant_id == tenant_id, Job.job_type.in_(SOURCE_JOB_TYPES), Job.status.in_(ACTIVE_JOB_STATUSES)
        )
        for payload, issued in await session.execute(query):
            if issued and admitted_source_scope(payload) is None:
                # The draining worker may refresh its links. A stale payload
                # cannot prove that a particular source is free.
                return True
            if requested & job_source_ids(payload, None, {}, requested):
                return True
        return False

    @staticmethod
    async def lock_source_admission(
        session: "AsyncSession", tenant_id: int, *, expected_plan_holder_id: int | None = None
    ) -> None:
        """Serialize short admission transactions, never handler execution.

        NO KEY UPDATE is exclusive against other admission locks but compatible
        with FK key-share locks held by ordinary tenant-owned inserts. Acquire
        it before task/staged-row locks; nested admission reuses the lock.
        Callers taking several User locks first may pin the holder so mapping
        drift never introduces a new User lock outside their order.
        """
        from sqlalchemy import select

        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.models.tenancy.tenant import Tenant

        if type(tenant_id) is not int or tenant_id <= 0 or (not is_bypass() and current_tenant_id() != tenant_id):
            raise TenantContextError("Source admission requires the owning workspace")
        connection = await session.connection()
        if await connection.get_isolation_level() != "READ COMMITTED":
            # A transaction-wide snapshot could miss the winner's inserted Job
            # after waiting for the gate. Refuse rather than claim deduplication.
            raise TenantContextError("Source admission requires READ COMMITTED isolation")
        from app.core.config import settings

        holder_query = select(Tenant.plan_holder_user_id).where(Tenant.id == tenant_id)
        if expected_plan_holder_id is not None and (
            not settings.USER_SERVICE_PLANS_ENABLED
            or type(expected_plan_holder_id) is not int
            or expected_plan_holder_id <= 0
        ):
            raise TenantContextError("Source admission plan holder fence unavailable")
        if settings.USER_SERVICE_PLANS_ENABLED:
            from app.models import User

            holder_id = await session.scalar(holder_query)
            if expected_plan_holder_id is not None and holder_id != expected_plan_holder_id:
                raise TenantContextError("Source admission plan holder changed")
            if (
                holder_id is None
                or await session.scalar(select(User.id).where(User.id == holder_id).with_for_update()) is None
            ):
                raise TenantContextError("Source admission requires a verified plan holder")
        locked = (
            await session.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True))
        ).scalar_one_or_none()
        if locked is None:
            raise TenantContextError("Source admission workspace is unavailable")
        if expected_plan_holder_id is not None and await session.scalar(holder_query) != expected_plan_holder_id:
            raise TenantContextError("Source admission plan holder changed")

    @staticmethod
    async def _schedule_model(session: "AsyncSession", *, allow_parked=True):
        await require_schedule_storage(session, allow_parked=allow_parked)
        from app.models.scheduling.agent_task import AgentTask

        return AgentTask

    @staticmethod
    def _job_workspace(task_id: int) -> int:
        from app.core.tenant_context import TenantContextError, current_tenant_id

        if not valid_job_key(task_id):
            raise ValueError("invalid_job_schedule_id")
        tenant_id = current_tenant_id()
        if not valid_job_key(tenant_id):
            raise TenantContextError("Job schedule requires a selected workspace")
        return tenant_id

    @classmethod
    async def schedule_reference_query(
        cls,
        session: AsyncSession,
        tenant_id: int,
        task_id: int,
        *,
        job_type: str | None = None,
        active_only: bool = False,
        explicit_worker: bool = False,
    ) -> Select | None:
        """Prepare an ID-only read. The caller chooses lock strength and when to acquire it.

        A worker with an explicit workspace may run outside a request. It
        cannot override an existing selection or use platform bypass.
        """
        from sqlalchemy import select

        from app.core.tenant_context import current_tenant_id, is_bypass

        selected = current_tenant_id()
        if (
            is_bypass()
            or not valid_job_key(tenant_id)
            or (selected is None and not explicit_worker)
            or (selected is not None and (not valid_job_key(selected) or selected != tenant_id))
            or not valid_job_key(task_id)
        ):
            return None
        await require_schedule_storage(session)
        from app.models.scheduling.schema import issued_schedules

        schedule = issued_schedules.c
        query = select(schedule.id).where(schedule.tenant_id == tenant_id, schedule.id == task_id)
        if job_type is not None:
            query = query.where(schedule.job_type == job_type)
        if active_only:
            query = query.where(schedule.is_active.is_(True))
        return query

    @classmethod
    async def schedule_reference_exists(
        cls,
        session: AsyncSession,
        tenant_id: int,
        task_id: int,
        *,
        job_type: str | None = None,
        active_only: bool = False,
        lock: bool = False,
    ) -> bool:
        """Check an issued reference in the caller's transaction without loading worker inputs."""
        try:
            query = await cls.schedule_reference_query(
                session, tenant_id, task_id, job_type=job_type, active_only=active_only
            )
        except ScheduleRetired:
            return False
        if query is None:
            return False
        if lock:
            query = query.with_for_update(read=True)
        return await session.scalar(query) is not None

    @staticmethod
    def _require_history_workspace(tenant_id: int) -> None:
        from app.core.tenant_context import current_tenant_id, is_bypass

        selected = current_tenant_id()
        if is_bypass() or not valid_job_key(selected) or not valid_job_key(tenant_id) or selected != tenant_id:
            raise PermissionError("Job history requires the selected workspace")

    @classmethod
    async def _history_table(cls, session: AsyncSession, tenant_id: int):
        """Read issued evidence without registering the mutable schedule mapper."""
        cls._require_history_workspace(tenant_id)
        if not await legacy_schedules_available(session):
            return None
        from app.models.scheduling.schema import issued_schedules

        return issued_schedules

    @classmethod
    async def _history_schedule(cls, session: AsyncSession, tenant_id: int, *, allow_parked=True):
        """Mapped rows are still required for transfer, custody and stop commands."""
        cls._require_history_workspace(tenant_id)
        try:
            return await cls._schedule_model(session, allow_parked=allow_parked)
        except ScheduleRetired:
            return None

    @classmethod
    async def maintenance_aliases(cls, session: AsyncSession, tenant_id: int, *, lock_name: str | None = None):
        """Check only reserved names. Occupied names stay reserved even when ineligible for transfer."""
        from sqlalchemy import select

        from app.tasks.bootstrap import DEFAULT_TASKS
        from app.tasks.maintenance import matches_system_definition

        if lock_name is not None and lock_name not in DEFAULT_TASKS:
            raise ValueError("not a system schedule")
        table = await cls._history_table(session, tenant_id)
        if table is None:
            return None
        schedule = table.c
        names = (lock_name,) if lock_name is not None else tuple(DEFAULT_TASKS)
        query = select(
            schedule.id,
            schedule.name,
            schedule.is_active,
            schedule.next_run_at,
            schedule.cron_expr,
            schedule.job_type,
            schedule.payload,
            schedule.dry_run,
            schedule.trigger_config,
            schedule.trigger_type,
            schedule.action_type,
            schedule.rate_limit_per_hour,
            schedule.cooldown_seconds,
            schedule.agent_scenario_id,
            schedule.launch_key,
            schedule.launch_fingerprint,
            schedule.launch_job_id,
        ).where(schedule.tenant_id == tenant_id, schedule.name.in_(names))
        if lock_name is not None:
            query = query.with_for_update()
        # Return no payloads, credentials or worker inputs to the scheduler.
        return {
            row.name: (
                row.id if not row.is_active and row.next_run_at is None and matches_system_definition(row) else None
            )
            for row in await session.execute(query)
        }

    @classmethod
    async def retention_overrides(cls, session: AsyncSession, tenant_id: int):
        """Newest first, so malformed overrides cannot shadow the most recent valid one."""
        from sqlalchemy import select

        table = await cls._history_table(session, tenant_id)
        if table is None:
            return ()
        schedule = table.c
        return await session.scalars(
            select(schedule.payload)
            .where(
                schedule.tenant_id == tenant_id,
                schedule.job_type == "prune",
                schedule.is_active.is_(True),
                schedule.payload["mode"].as_string() == "job_history",
            )
            .order_by(schedule.updated_at.desc(), schedule.id.desc())
        )

    @classmethod
    async def launch_reference(cls, session: AsyncSession, tenant_id: int, job_id: int):
        """Keep reverse launch evidence in the same SQL snapshot as the other ownership checks."""
        from sqlalchemy import select

        if not valid_job_key(job_id):
            raise ValueError("Invalid launch job")
        table = await cls._history_table(session, tenant_id)
        if table is None:
            return None
        schedule = table.c
        return select(schedule.id).where(schedule.tenant_id == tenant_id, schedule.launch_job_id == job_id).exists()

    @classmethod
    async def unmapped_schedule_ids(cls, session: AsyncSession, tenant_id: int, ids: set[int]):
        """Recheck alias absence, including restricted and deleted aliases, on the original ID read."""
        from sqlalchemy import select

        from app.models.planner.legacy import AGENT_NAMESPACE, LegacyTaskId

        if not ids or not all(map(valid_job_key, ids)):
            return ()
        table = await cls._history_table(session, tenant_id)
        if table is None:
            return ()
        schedule = table.c
        mapped = select(LegacyTaskId.id).where(
            LegacyTaskId.tenant_id == tenant_id,
            LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
            LegacyTaskId.legacy_id == schedule.id,
        )
        return await session.scalars(
            select(schedule.id).where(schedule.tenant_id == tenant_id, schedule.id.in_(ids), ~mapped.exists())
        )

    async def schedule_for_job(self, task_id: int, *, session: AsyncSession | None = None):
        """Resolve a worker's execution values without attaching an editable schedule."""
        from types import SimpleNamespace

        from sqlalchemy import func, select
        from sqlalchemy.orm import joinedload

        from app.models.analysis.agent_scenario import AgentScenario
        from app.models.collection.source import Source
        from app.models.scheduling import schema
        from app.services.collection.source_deletion import schedule_link_table

        tenant_id = self._job_workspace(task_id)
        async with self._get_owned_session(session) as db:
            await require_schedule_storage(db)
            schedule = schema.issued_schedules.c
            links = schedule_link_table(schema.issued_schedules).c
            # Read explicit membership with the inputs. A disappearing link must
            # never turn a scoped job into a request for every workspace source.
            source_ids = (
                select(func.array_agg(links.source_id))
                .where(links.agent_task_id == schedule.id)
                .correlate(schema.issued_schedules)
                .scalar_subquery()
            )
            query = select(
                schedule.id,
                schedule.tenant_id,
                schedule.name,
                schedule.job_type,
                schedule.is_active,
                schedule.cron_expr,
                schedule.launch_job_id,
                schedule.payload,
                schedule.dry_run,
                schedule.trigger_type,
                schedule.trigger_config,
                schedule.action_type,
                schedule.rate_limit_per_hour,
                schedule.cooldown_seconds,
                schedule.agent_scenario_id,
                source_ids.label("source_ids"),
            ).where(schedule.tenant_id == tenant_id, schedule.id == task_id)
            row = (await db.execute(query)).mappings().one_or_none()
            if row is None:
                # Only a genuinely missing live row may use the job's payload fallback.
                if await db.scalar(select(schedule.id).where(schedule.id == task_id)) is not None:
                    raise ValueError(f"Task {task_id} belongs to workspace outside the job's scope")
                return None

            values = dict(row)
            ids = values.pop("source_ids")
            sources = []
            if ids:
                selected = (
                    select(Source)
                    .where(Source.tenant_id == tenant_id, Source.id.in_(ids))
                    .options(joinedload(Source.platform))
                    .order_by(Source.id)
                )
                sources = list(await db.scalars(selected))
                if len(sources) != len(ids):
                    raise ValueError("A linked source is unavailable to this task")
            scenario = None
            if row["agent_scenario_id"] is not None:
                scenario = await db.scalar(
                    select(AgentScenario).where(
                        AgentScenario.tenant_id == tenant_id, AgentScenario.id == row["agent_scenario_id"]
                    )
                )
                if scenario is None:
                    raise ValueError("Scenario is unavailable in this workspace")
            return SimpleNamespace(**values, sources=sources, agent_scenario=scenario)

    async def pipeline_schedule_state(self, task_id: int):
        """Recheck live activation without reloading the admitted configuration."""
        from sqlalchemy import select

        tenant_id = self._job_workspace(task_id)
        async with self._get_owned_session() as db:
            await require_schedule_storage(db)
            from app.models.scheduling.schema import issued_schedules

            schedule = issued_schedules.c
            query = select(schedule.id, schedule.is_active, schedule.cron_expr, schedule.launch_job_id).where(
                schedule.tenant_id == tenant_id, schedule.id == task_id
            )
            return (await db.execute(query)).one_or_none()

    @staticmethod
    async def _source_activity_context(
        session: AsyncSession, tenant_id: int, *, progress: bool = False, include_runs: bool = False
    ):
        """Read occupancy from issued jobs. Only unpinned jobs depend on live source links."""
        from sqlalchemy import select

        from app.jobs.source_activity import ACTIVE_JOB_STATUSES, SOURCE_JOB_TYPES, admitted_source_scope
        from app.models.collection.source import Source
        from app.models.scheduling.job import Job

        jobs = list(
            (
                await session.execute(
                    select(Job)
                    .where(
                        Job.tenant_id == tenant_id,
                        Job.status.in_(ACTIVE_JOB_STATUSES),
                        Job.job_type.in_(SOURCE_JOB_TYPES | {"task.execute"} if include_runs else SOURCE_JOB_TYPES),
                    )
                    .order_by(Job.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        issued = [job for job in jobs if job.job_type in SOURCE_JOB_TYPES and job.agent_task_id is not None]
        unpinned = {job.agent_task_id for job in issued if admitted_source_scope(job.payload) is None}
        hints = {job.agent_task_id for job in issued if progress and job.job_type == "collect"}
        task_sources: dict[int, set[int]] = {}
        inline = {}
        if unpinned or hints:
            await require_schedule_storage(session)
            from app.models.scheduling import schema

            schedule = schema.issued_schedules.c
            if unpinned:
                from app.services.collection.source_deletion import schedule_link_table

                links = schedule_link_table(schema.issued_schedules)
                # Retain a key for an empty local schedule. Only a missing schedule
                # may fall back to payload IDs. Filter foreign links in the JOIN.
                query = (
                    select(schedule.id.label("schedule_id"), Source.id.label("source_id"))
                    .select_from(schema.issued_schedules)
                    .outerjoin(links, links.c.agent_task_id == schedule.id)
                    .outerjoin(Source, (Source.id == links.c.source_id) & (Source.tenant_id == tenant_id))
                    .where(schedule.tenant_id == tenant_id, schedule.id.in_(unpinned))
                )
                for task_id, source_id in (await session.execute(query)).all():
                    ids = task_sources.setdefault(task_id, set())
                    if source_id is not None:
                        ids.add(source_id)
            if hints:
                # A JSON null explicitly disables inline analysis. Only an absent
                # key inherits the job hint, as in the worker's dict.get default.
                flag = schedule.payload["analyze_inline"]
                query = select(schedule.id, flag).where(
                    schedule.tenant_id == tenant_id, schedule.id.in_(hints), flag.is_not(None)
                )
                inline = dict((await session.execute(query)).all())
        elif issued:
            # An admitted selection cannot authorize a stale post-switch reference.
            await require_schedule_storage(session)
        if progress:
            for job in jobs:
                if job.job_type == "collect":
                    payload = job.payload if isinstance(job.payload, dict) else {}
                    job._analysis_inline = bool(inline.get(job.agent_task_id, payload.get("analyze_inline", False)))
        active = set(
            (
                await session.execute(
                    select(Source.id).where(
                        Source.tenant_id == tenant_id,
                        Source.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        return jobs, task_sources, active

    async def delete_manual_receipt(self, job_id: int, *, expected_operator_state: str) -> bool:
        """Delete one unlinked manual job, never a queue or a task's evidence."""
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.core.tenant_context import current_tenant_id, is_bypass
        from app.jobs.operator_policy import operator_admitted
        from app.jobs.queue_diagnostics import _safe_terminal_delete_criteria
        from app.models.scheduling.job import Job as JobModel

        tenant_id = current_tenant_id()
        if is_bypass() or not valid_job_key(tenant_id) or not valid_job_key(job_id):
            return False
        async with async_session_maker() as session, session.begin():
            await self.lock_source_admission(session, tenant_id)
            row = await session.scalar(
                select(JobModel)
                .where(
                    JobModel.id == job_id,
                    JobModel.tenant_id == tenant_id,
                    JobModel.status.in_(("pending", "done", "failed")),
                    JobModel.task_run_id.is_(None),
                    JobModel.agent_task_id.is_(None),
                    *_safe_terminal_delete_criteria(),
                )
                .with_for_update()
            )
            if not await operator_admitted(session, row, "delete", expected_operator_state):
                return False
            await session.delete(row)
            return True

    async def enqueue_replay(
        self, job_id: int, *, initiated_by_user_id: int, expected_operator_state: str | None = None
    ) -> "Job":
        """Admit a safe replay as a new row under the authenticated tenant actor."""
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.core.permissions import get_current_user
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.jobs.replay_policy import replay_block_reason, require_replay_sources
        from app.jobs.source_activity import SOURCE_JOB_TYPES
        from app.models.collection.source import Source
        from app.models.scheduling.job import Job as JobModel

        tenant_id = current_tenant_id()
        actor = get_current_user()
        actor_id = getattr(actor, "id", None)
        if (
            is_bypass()
            or not valid_job_key(tenant_id)
            or not valid_job_key(job_id)
            or not valid_job_key(actor_id)
            or not valid_job_key(initiated_by_user_id)
            or actor_id != initiated_by_user_id
        ):
            raise TenantContextError("Job replay requires the authenticated workspace actor")
        now = datetime.now(timezone.utc)
        async with async_session_maker() as session:
            async with session.begin():
                await self.lock_source_admission(session, tenant_id)
                parent = (
                    await session.execute(
                        select(JobModel).where(JobModel.id == job_id, JobModel.tenant_id == tenant_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if expected_operator_state is not None:
                    from app.jobs.operator_policy import operator_admitted

                    if not await operator_admitted(session, parent, "replay", expected_operator_state):
                        raise ValueError("Запуск недоступен для повтора.")
                block_reason = replay_block_reason(parent)
                if block_reason is not None:
                    raise ValueError(block_reason)

                active_replay_id = (
                    await session.execute(
                        select(JobModel.id)
                        .where(
                            JobModel.tenant_id == tenant_id,
                            JobModel.status.in_(("pending", "running")),
                            JobModel.payload["retry_of_job_id"].as_string() == str(parent.id),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if active_replay_id is not None:
                    raise ValueError("Повтор этого запуска уже поставлен в очередь или выполняется.")

                payload = dict(parent.payload) if isinstance(parent.payload, dict) else {}
                if parent.job_type in SOURCE_JOB_TYPES:
                    # replay_block_reason validated this locked row's immutable snapshot.
                    snapshot = payload["_effective_snapshot"]
                    source_ids = snapshot["task_payload"]["source_ids"]
                    rows = (
                        await session.execute(
                            select(Source.id, Source.owner_task_id, Source.is_active)
                            .where(Source.tenant_id == tenant_id, Source.id.in_(source_ids))
                            .order_by(Source.id)
                            .with_for_update(read=True)
                        )
                    ).all()
                    require_replay_sources(snapshot, rows, original_task_id=parent.agent_task_id)
                    payload["source_ids"] = list(source_ids)
                    if await self._source_conflict(session, tenant_id, payload) is not None:
                        raise ValueError("Для источника уже есть ожидающая или выполняющаяся задача.")

                payload.pop("agent_task_id", None)
                payload["retry_of_job_id"] = parent.id
                payload["retry_of_task_id"] = parent.agent_task_id
                if parent.job_type in SOURCE_JOB_TYPES:
                    # A detached replay reads the immutable snapshot, never the
                    # current reusable AgentTask configuration.
                    snapshot = dict(payload["_effective_snapshot"])
                    snapshot["task_payload"] = dict(snapshot["task_payload"])
                    payload["_effective_snapshot"] = snapshot
                    payload["force_refresh"] = False
                    payload["force_reanalyze"] = False
                job = await self.enqueue(
                    parent.job_type,
                    payload,
                    agent_task_id=None,
                    tenant_id=tenant_id,
                    initiated_by_user_id=actor_id,
                    run_at=now,
                    session=session,
                )
                await session.flush()
            return job

    async def source_activity(self, source_id: int) -> dict[str, bool]:
        """Read-only UI hint. Admission still rechecks under its transaction lock."""
        from app.core.database import async_session_maker
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.jobs.source_activity import job_source_ids

        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0 or is_bypass():
            raise TenantContextError("Source activity requires a concrete workspace")
        async with async_session_maker() as session:
            jobs, task_sources, active = await self._source_activity_context(session, tenant_id, include_runs=True)
            busy = await self._run_activity(session, tenant_id, jobs, {source_id})
        result = {"collect": "collect" in busy, "analyze": "analyze" in busy}
        for job in jobs:
            if job.job_type in result and source_id in job_source_ids(
                job.payload, job.agent_task_id, task_sources, active
            ):
                result[job.job_type] = True
        return result

    async def source_progress_jobs(self, source_id: int, limit: int = 10) -> list:
        """Recent jobs relevant to this source, without retroactive history matching."""
        from sqlalchemy import String, and_, cast, or_, select
        from sqlalchemy.dialects.postgresql import JSONB

        from app.core.database import async_session_maker
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.jobs.source_activity import job_source_ids
        from app.models.scheduling.job import Job

        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0 or is_bypass():
            raise TenantContextError("Source progress requires a concrete workspace")
        async with async_session_maker() as session:
            jobs, task_sources, active = await self._source_activity_context(session, tenant_id, progress=True)
            recorded_source = cast(Job.result, JSONB)
            history = list(
                (
                    await session.execute(
                        select(Job)
                        .where(
                            Job.tenant_id == tenant_id,
                            Job.job_type.in_(("collect", "analyze")),
                            Job.status.not_in(("pending", "running")),
                            or_(
                                and_(
                                    Job.status == "done",
                                    recorded_source.contains({"per_source": [{"source_id": source_id}]}),
                                ),
                                and_(
                                    recorded_source.contains({"progress": {"items": [{"source_id": source_id}]}}),
                                    recorded_source["progress"]["attempt"].astext == cast(Job.attempts, String),
                                ),
                            ),
                        )
                        .order_by(Job.created_at.desc())
                        .limit(max(1, min(limit, 20)))
                    )
                )
                .scalars()
                .all()
            )
        matched = []
        for job in jobs:
            if job.status in ("pending", "running"):
                relevant = source_id in job_source_ids(job.payload, job.agent_task_id, task_sources, active)
            if relevant:
                matched.append(job)
        active_ids = {job.id for job in matched}
        for job in history:
            if job.id not in active_ids:
                matched.append(job)
        return sorted(
            matched,
            key=lambda job: (
                job.status in ("pending", "running"),
                job.created_at or datetime.min.replace(tzinfo=timezone.utc),
                job.id,
            ),
            reverse=True,
        )[: max(1, min(limit, 20))]

    async def cost_today(self, now: Optional[datetime] = None) -> float:
        """Total USD spent on learning/reflect LLM calls today (UTC day) — the daily cap check."""
        now = now or datetime.now(timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = await self.filter(created_at__gte=day_start)
        return sum(float(row.llm_cost or 0.0) for row in rows)

    async def page_for_web(
        self,
        tenant_id: int,
        *,
        statuses: list[str] | None,
        page: int,
        page_size: int = 50,
        include_attention: bool | None = None,
    ):
        """Load one bounded Jobs page and matching total for the web UI.

        `True` adds completed rows with partial/error/review evidence;
        `False` excludes those rows from clean history; `None` applies only the
        requested statuses (used by the unfiltered all view).
        """
        from app.core.tenant_context import current_tenant_id, is_bypass

        if type(tenant_id) is not int or tenant_id <= 0 or type(page) is not int or page < 1:
            raise ValueError("Invalid Jobs page scope")
        if not is_bypass() and current_tenant_id() != tenant_id:
            raise RuntimeError("Jobs page cannot cross the active tenant scope")
        if page_size < 1 or page_size > 100:
            raise ValueError("Invalid Jobs page size")
        if include_attention is not None and type(include_attention) is not bool:
            raise ValueError("Invalid Jobs attention filter")
        query = self.filter(tenant_id=tenant_id)
        if statuses is not None:
            if not statuses or any(status not in {"pending", "running", "done", "failed"} for status in statuses):
                raise ValueError("Invalid Jobs status filter")
            from ..scheduling.job import Job as JobModel

            query = query.filter(web_page_status_criteria(JobModel, statuses, include_attention))
        total = await query.count()
        rows = (
            await query.order_by(self.model.created_at.desc(), self.model.id.desc())
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
        return rows, total

    async def overview_for_web(self, tenant_id: int, *, now: datetime | None = None):
        """Aggregate workspace queue counts and health without loading history."""
        from sqlalchemy import func, or_, select

        from app.core.database import async_session_maker
        from app.core.tenant_context import current_tenant_id, is_bypass
        from app.jobs.attempt_budget import ATTEMPT_BUDGET_STOP_PREFIX
        from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX

        from ..scheduling.job import Job as JobModel

        if type(tenant_id) is not int or tenant_id <= 0:
            return (
                {"pending": 0, "running": 0, "done": 0, "failed": 0, "attention": 0},
                {
                    "overdue_pending": 0,
                    "oldest_overdue_minutes": None,
                    "stale_running": 0,
                    "unconfirmed_failed": 0,
                    "quarantined": 0,
                },
            )
        if not is_bypass() and current_tenant_id() != tenant_id:
            raise RuntimeError("Jobs overview cannot cross the active tenant scope")
        now = now or datetime.now(timezone.utc)
        overdue_cutoff = now - timedelta(minutes=15)
        stale_cutoff = now - timedelta(minutes=30)
        async with async_session_maker() as session:
            counts = (
                await session.execute(
                    select(JobModel.status, func.count())
                    .where(JobModel.tenant_id == tenant_id)
                    .group_by(JobModel.status)
                )
            ).all()
            overdue, oldest = (
                await session.execute(
                    select(func.count(), func.min(JobModel.run_at)).where(
                        JobModel.tenant_id == tenant_id,
                        JobModel.status == "pending",
                        JobModel.run_at <= overdue_cutoff,
                    )
                )
            ).one()
            stale = (
                await session.execute(
                    select(func.count()).where(
                        JobModel.tenant_id == tenant_id,
                        JobModel.status == "running",
                        JobModel.locked_at < stale_cutoff,
                    )
                )
            ).scalar_one()
            uncertain = (
                await session.execute(
                    select(func.count()).where(
                        JobModel.tenant_id == tenant_id,
                        JobModel.status == "failed",
                        or_(
                            JobModel.error.startswith(OUTCOME_UNCONFIRMED_PREFIX),
                            JobModel.error.startswith(ATTEMPT_BUDGET_STOP_PREFIX),
                            JobModel.error == OPERATOR_CANCELLED_ERROR,
                        ),
                    )
                )
            ).scalar_one()
            quarantined = (
                await session.execute(
                    select(func.count()).where(
                        JobModel.tenant_id == tenant_id,
                        JobModel.status == "failed",
                        JobModel.error.startswith(OUTCOME_UNCONFIRMED_PREFIX),
                    )
                )
            ).scalar_one()
            attention = (
                await session.execute(
                    select(func.count()).where(
                        JobModel.tenant_id == tenant_id,
                        JobModel.status == "done",
                        web_attention_criteria(JobModel),
                    )
                )
            ).scalar_one()
        stats = {status: int(count) for status, count in counts}
        for status in ("pending", "running", "done", "failed"):
            stats.setdefault(status, 0)
        stats["attention"] = int(attention)
        oldest_minutes = int((now - oldest).total_seconds() // 60) if oldest is not None else None
        signals = {
            "overdue_pending": int(overdue),
            "oldest_overdue_minutes": oldest_minutes,
            "stale_running": int(stale),
            "unconfirmed_failed": int(uncertain),
            "quarantined": int(quarantined),
        }
        return stats, signals

    async def cleanup_done(self, older_than_hours: int | None = None) -> int:
        """Legacy done-only cleanup API; production maintenance uses lifecycle service."""
        hours = older_than_hours or JOB_CLEANUP_AFTER_HOURS
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        return await self.filter(status="done", finished_at__lt=cutoff).delete()
