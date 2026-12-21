from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional, Sequence

from app.core.database import with_db_session
from app.core.permissions import require_permission
from app.types import ActionType

from .base_manager import BaseManager
from .task_inputs import SOURCE_BASED_JOB_TYPES, TaskInputsMixin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..scheduling.agent_task import AgentTask


class _RetryAdmissionBusy(Exception):
    """Sentinel that rolls back retry resets before a busy receipt is returned."""

    def __init__(self, job: Any) -> None:
        self.job = job
        super().__init__("Analysis retry admission was busy")


class _RetryAdmissionTransaction:
    """Convert retry-busy only after the database transaction rolls back."""

    def __init__(self, session: Any, *, audit_context: dict[str, Any] | None = None) -> None:
        self.transaction = session.begin()
        self.busy_job = None
        self.audit_context = audit_context

    def _log(self, method: str, reason_code: str) -> None:
        if not self.audit_context:
            return
        try:
            from app.services import action_audit

            getattr(action_audit, method)(**self.audit_context, reason_code=reason_code)
        except Exception:  # noqa: BLE001 - diagnostics must not change transaction outcomes
            pass

    async def __aenter__(self):
        await self.transaction.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        if isinstance(exc, _RetryAdmissionBusy):
            try:
                await self.transaction.__aexit__(exc_type, exc, traceback)
            except BaseException:
                self._log("log_unknown", "commit_ack_unknown")
                raise
            self.busy_job = exc.job
            self._log("log_rolled_back", "admission_busy")
            return True
        if exc_type is None:
            try:
                return await self.transaction.__aexit__(exc_type, exc, traceback)
            except BaseException:
                # A failed commit acknowledgement does not prove rollback.
                self._log("log_unknown", "commit_ack_unknown")
                raise
        try:
            result = await self.transaction.__aexit__(exc_type, exc, traceback)
        except BaseException:
            self._log("log_unknown", "commit_ack_unknown")
            raise
        if isinstance(exc, PermissionError):
            self._log("log_denied", "permission_denied")
        elif isinstance(exc, ValueError):
            self._log("log_denied", "operation_refused")
        else:
            self._log("log_rolled_back", "transaction_rolled_back")
        return result


def _busy_admission_receipt(task_id: int, job: Any) -> dict[str, Any]:
    """Keep the established task-admission busy receipt shape."""
    return {"status": "busy", "task_id": task_id, "job": job}


class AgentTaskManager(TaskInputsMixin, BaseManager):
    """Manager for AgentTask model: cron validation and next-run computation."""

    def __init__(self):
        from ..scheduling.agent_task import AgentTask

        super().__init__(AgentTask)

    @staticmethod
    def _require_job_retention_permission(job_type: str | None) -> None:
        if job_type != "prune":
            return
        from app.core.permissions import PermissionDeniedError, get_current_user, has_permission
        from app.types import ActionType

        user = get_current_user()
        if not has_permission(user, "job", ActionType.UPDATE):
            raise PermissionDeniedError("Missing permission: job.update")

    # --- permission-gated writes (user surfaces: web, agent tools, CLI) ----

    @require_permission("agenttask", ActionType.CREATE)
    @with_db_session
    async def create(self, session: "AsyncSession", **kwargs: Any) -> "AgentTask":
        reserved = {"launch_key", "launch_fingerprint", "launch_job_id"}.intersection(kwargs)
        if reserved:
            raise ValueError(f"Task launch identity fields are server-managed: {', '.join(sorted(reserved))}")
        if kwargs.get("job_type") == "social.brief":
            raise ValueError("Use the signed morning brief schedule service")
        self._require_job_retention_permission(kwargs.get("job_type"))
        self._validate_job_retention_schedule(kwargs.get("job_type"), kwargs.get("payload"), kwargs.get("cron_expr"))
        self._validate_task_plan_binding(
            kwargs.get("job_type"), kwargs.get("payload"), kwargs.get("cron_expr"), kwargs.get("agent_scenario_id")
        )
        # Resolve the tenant through BaseManager's normal context/bootstrap path
        # before validating the scenario, so the FK failure is a domain error.
        stamped = await self._apply_tenant(session, dict(kwargs))
        await self._validate_scenario_binding(session, stamped["tenant_id"], stamped.get("agent_scenario_id"))
        return await super().create(session=session, **stamped)

    # Fields that define what the next occurrence will do. A change to any of
    # them makes an already queued occurrence a stale plan: it carries the
    # payload/schedule snapshot taken at admission time.
    PENDING_OCCURRENCE_FIELDS = (
        "job_type",
        "cron_expr",
        "payload",
        "agent_scenario_id",
        "next_run_at",
        "trigger_type",
        "trigger_config",
        "action_type",
        "rate_limit_per_hour",
        "cooldown_seconds",
        "dry_run",
    )

    @classmethod
    def _replaces_pending_occurrence(cls, current: "AgentTask", values: dict[str, Any]) -> bool:
        """Whether this update invalidates the task's queued occurrence."""
        if values.get("is_active") is False and current.is_active is not False:
            return True
        return any(
            field in values and values[field] != getattr(current, field, None)
            for field in cls.PENDING_OCCURRENCE_FIELDS
        )

    async def _lock_task_for_mutation(self, session: "AsyncSession", task_id: int):
        """Take the admission gate before a task row lock and refresh identity state."""
        from sqlalchemy import select

        from ..scheduling.agent_task import AgentTask
        from .job_manager import JobManager

        current = await self.get(id=task_id, session=session)
        if current is None:
            return None
        tenant_id = current.tenant_id
        await JobManager.lock_source_admission(session, tenant_id)
        row = (
            await session.execute(
                select(AgentTask)
                .where(AgentTask.id == task_id, AgentTask.tenant_id == tenant_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is not None:
            from app.services.planner.legacy_migration import compatibility_writer

            await compatibility_writer.require_agent_writer(session, row)
        return row

    @require_permission("agenttask", ActionType.UPDATE)
    @with_db_session
    async def update_by_id(self, instance_id: int, session: "AsyncSession", **kwargs: Any) -> Optional["AgentTask"]:
        if {"id", "tenant_id"}.intersection(kwargs):
            raise ValueError("AgentTask identity fields cannot be updated")
        reserved = {"launch_key", "launch_fingerprint", "launch_job_id"}.intersection(kwargs)
        if reserved:
            raise ValueError(f"Task launch identity fields are server-managed: {', '.join(sorted(reserved))}")
        current = await self._lock_task_for_mutation(session, instance_id)
        if current is None:
            return None
        if kwargs.get("job_type") == "social.brief":
            raise ValueError("Use the signed morning brief schedule service")
        if current.job_type == "social.brief" and set(kwargs) - {"is_active"}:
            raise ValueError("Morning brief tasks are managed by their schedule form")
        self._require_job_retention_permission(getattr(current, "job_type", None))
        self._require_job_retention_permission(kwargs.get("job_type"))
        self._validate_job_retention_schedule(
            kwargs.get("job_type", current.job_type),
            kwargs.get("payload", current.payload),
            kwargs.get("cron_expr", current.cron_expr),
        )
        from app.services.task_plans import validate_vk_access_retained

        validate_vk_access_retained(
            current.payload, kwargs.get("payload", current.payload), job_type=kwargs.get("job_type", current.job_type)
        )
        self._validate_task_plan_binding(
            kwargs.get("job_type", current.job_type),
            kwargs.get("payload", current.payload),
            kwargs.get("cron_expr", current.cron_expr),
            kwargs.get("agent_scenario_id", current.agent_scenario_id),
        )
        await self._validate_scenario_binding(
            session,
            current.tenant_id,
            kwargs.get("agent_scenario_id", current.agent_scenario_id),
        )
        replaces_pending = self._replaces_pending_occurrence(current, kwargs)
        updated = await super().update_by_id(instance_id, session=session, **kwargs)
        if replaces_pending and updated is not None:
            from .job_manager import JobManager

            await JobManager().delete_pending_for_task(session, tenant_id=updated.tenant_id, task_id=updated.id)
        if updated is not None:
            from app.services.planner.legacy_migration import compatibility_writer

            await compatibility_writer.refresh_agent(session, updated)
        return updated

    @require_permission("agenttask", ActionType.UPDATE)
    async def update(self, **values: Any) -> int:
        """Update every visible task atomically with pending-occurrence invalidation."""
        from sqlalchemy import select

        from app.core.database import async_session_maker

        from ..scheduling.agent_task import AgentTask
        from .job_manager import JobManager

        if "agent_scenario_id" in values:
            raise ValueError("Use update_by_id for scenario binding changes")
        unknown = set(values) - set(AgentTask.__mapper__.column_attrs.keys())
        immutable = {"id", "tenant_id", "launch_key", "launch_fingerprint", "launch_job_id"}.intersection(values)
        if unknown:
            raise ValueError(f"Unknown AgentTask fields: {', '.join(sorted(unknown))}")
        if immutable:
            raise ValueError(f"AgentTask identity fields cannot be updated: {', '.join(sorted(immutable))}")

        async with async_session_maker() as session:
            try:
                # Discover the workspaces in a stable order, acquire every gate,
                # then lock task rows in the same order used by admission.
                visible = list(await self.get_queryset(session).all())
                tenant_ids = sorted({task.tenant_id for task in visible})
                for tenant_id in tenant_ids:
                    await JobManager.lock_source_admission(session, tenant_id)
                if visible:
                    rows = list(
                        (
                            await session.execute(
                                select(AgentTask)
                                .where(
                                    AgentTask.id.in_([task.id for task in visible]),
                                    AgentTask.tenant_id.in_(tenant_ids),
                                )
                                .order_by(AgentTask.tenant_id, AgentTask.id)
                                .with_for_update()
                                .execution_options(populate_existing=True)
                            )
                        )
                        .scalars()
                        .all()
                    )
                else:
                    rows = []

                jobs = JobManager()
                for task in rows:
                    if values.get("job_type") == "social.brief":
                        raise ValueError("Use the signed morning brief schedule service")
                    if task.job_type == "social.brief" and set(values) - {"is_active"}:
                        raise ValueError("Morning brief tasks are managed by their schedule form")
                    if task.job_type == "prune":
                        self._require_job_retention_permission(task.job_type)
                    self._require_job_retention_permission(values.get("job_type"))
                    self._validate_job_retention_schedule(
                        values.get("job_type", task.job_type),
                        values.get("payload", task.payload),
                        values.get("cron_expr", task.cron_expr),
                    )
                    from app.services.task_plans import validate_vk_access_retained

                    validate_vk_access_retained(
                        task.payload,
                        values.get("payload", task.payload),
                        job_type=values.get("job_type", task.job_type),
                    )
                    self._validate_task_plan_binding(
                        values.get("job_type", task.job_type),
                        values.get("payload", task.payload),
                        values.get("cron_expr", task.cron_expr),
                        task.agent_scenario_id,
                    )
                    if self._replaces_pending_occurrence(task, values):
                        await jobs.delete_pending_for_task(session, tenant_id=task.tenant_id, task_id=task.id)
                    for key, value in values.items():
                        if hasattr(task, key) and not key.startswith("_"):
                            setattr(task, key, value)
                await session.flush()
                from app.services.planner.legacy_migration import compatibility_writer

                for task in rows:
                    await compatibility_writer.refresh_agent(session, task)
                await session.commit()
                return len(rows)
            except Exception:
                await session.rollback()
                raise

    @staticmethod
    async def _release_sources(session: "AsyncSession", task: "AgentTask") -> None:
        """Keep owned lanes out of the all-active fallback after removing their owner."""
        from sqlalchemy import update

        from app.models import Source

        await session.execute(
            update(Source)
            .where(Source.tenant_id == task.tenant_id, Source.owner_task_id == task.id)
            .values(owner_task_id=None, is_active=False)
        )

    @require_permission("agenttask", ActionType.DELETE)
    @with_db_session
    async def delete_by_id(self, instance_id: int, session: "AsyncSession") -> bool:
        current = await self._lock_task_for_mutation(session, instance_id)
        if current is None:
            return False
        self._require_job_retention_permission(getattr(current, "job_type", None))
        from .job_manager import JobManager

        # A deleted task must not leave a queued run behind: the job FK is
        # SET NULL, so without this the occurrence would still execute with the
        # removed task's payload. Claimed rows keep their own recovery policy.
        await JobManager().delete_pending_for_task(session, tenant_id=current.tenant_id, task_id=current.id)
        from app.services.planner.legacy_migration import compatibility_writer

        await compatibility_writer.delete_agent(session, current)
        await self._release_sources(session, current)
        return await super().delete_by_id(instance_id, session=session)

    @require_permission("agenttask", ActionType.DELETE)
    async def delete(self, session: AsyncSession | None = None, **filters: Any) -> int:
        """Gate filtered deletion just like delete_by_id; preserve base semantics."""
        from app.core.database import async_session_maker

        if session is not None:
            return await self._delete_with_queued_cleanup(session, filters)
        async with async_session_maker() as owned:
            try:
                count = await self._delete_with_queued_cleanup(owned, filters)
                await owned.commit()
            except Exception:
                await owned.rollback()
                raise
        return count

    async def _delete_with_queued_cleanup(self, session: "AsyncSession", filters: dict[str, Any]) -> int:
        from ..scheduling.agent_task import AgentTask
        from .job_manager import JobManager

        matching = list(await self.get_queryset(session).filter(**filters).all())
        tenant_ids = sorted({task.tenant_id for task in matching})
        for tenant_id in tenant_ids:
            await JobManager.lock_source_admission(session, tenant_id)
        if matching:
            matching = list(
                (
                    await session.execute(
                        self.get_queryset(session)
                        .filter(**filters)
                        .filter(AgentTask.id.in_([task.id for task in matching]))
                        .to_select()
                        .order_by(AgentTask.tenant_id, AgentTask.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
        from app.services.planner.legacy_migration import compatibility_writer

        for task in matching:
            self._require_job_retention_permission(task.job_type)
            await compatibility_writer.require_agent_writer(session, task)
        job_manager = JobManager()

        for task in matching:
            await job_manager.delete_pending_for_task(session, tenant_id=task.tenant_id, task_id=task.id)
            await compatibility_writer.delete_agent(session, task)
            await self._release_sources(session, task)
            await session.delete(task)
        await session.flush()
        return len(matching)

    @require_permission("agenttask", ActionType.UPDATE)
    async def set_sources(self, task_id: int, source_ids: list[int], session: "AsyncSession | None" = None) -> int:
        """Replace the task's source links with exactly `source_ids`.

        The single write path for the m2m table — the web form, the CLI and the
        agent tool all call it instead of hand-rolling delete+insert. `session`
        lets a caller keep the link rewrite inside its own transaction, so a
        half-saved task can never leave the links behind.
        """
        return await self._mutate_task_sources(task_id, source_ids, replace=True, session=session)

    @require_permission("agenttask", ActionType.UPDATE)
    async def add_sources(self, task_id: int, source_ids: list[int], session: "AsyncSession | None" = None) -> int:
        """Link sources to the task, keeping the links that already exist."""
        return await self._mutate_task_sources(task_id, source_ids, replace=False, session=session)

    @staticmethod
    async def _validate_scenario_binding(session, tenant_id: int, scenario_id: int | None) -> None:
        if scenario_id is None:
            return
        if type(scenario_id) is not int or not 0 < scenario_id <= 2_147_483_647:
            raise ValueError("Invalid scenario ID")
        from sqlalchemy import select

        from ..analysis.agent_scenario import AgentScenario

        identity = (
            await session.execute(
                select(AgentScenario.id)
                .where(AgentScenario.id == scenario_id, AgentScenario.tenant_id == tenant_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if identity is None:
            raise ValueError("Scenario is unavailable in this workspace")

    async def lock_source_target(self, session: "AsyncSession", task_id: int):
        """Keep both kinds of source relation out of transferred identity aliases."""
        from sqlalchemy import select

        from app.tasks.maintenance import has_maintenance_schedules

        from ..scheduling.maintenance import MaintenanceSchedule

        if type(task_id) is not int or task_id <= 0:
            raise ValueError("Invalid task ID")
        task = await self._lock_task_for_mutation(session, task_id)
        if task is not None and await has_maintenance_schedules(session):
            if await session.scalar(
                select(MaintenanceSchedule.legacy_id).where(
                    MaintenanceSchedule.tenant_id == task.tenant_id, MaintenanceSchedule.legacy_id == task_id
                )
            ):
                raise ValueError("A maintenance schedule cannot own or link sources")
        return task

    async def _mutate_task_sources(
        self,
        task_id: int,
        source_ids: list[int],
        *,
        replace: bool,
        session: "AsyncSession | None" = None,
    ) -> int:
        """Change source links under the same gate and task lock as admission."""
        from sqlalchemy import delete as sa_delete
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from ..collection.source import Source
        from ..scheduling.agent_task import agent_task_sources
        from .job_manager import JobManager

        if type(task_id) is not int or task_id <= 0:
            raise ValueError("Invalid task ID")
        if any(type(value) is not int or value <= 0 for value in source_ids):
            raise ValueError("Invalid source IDs")
        values = sorted(set(source_ids))
        if not replace and not values:
            return 0
        async with self._get_owned_session(session) as db:
            task = await self.lock_source_target(db, task_id)
            if task is None:
                return 0
            sources = (
                (
                    await db.execute(
                        select(Source)
                        .where(Source.tenant_id == task.tenant_id, Source.id.in_(values))
                        .order_by(Source.id)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
                if values
                else []
            )
            if {source.id for source in sources} != set(values):
                raise ValueError("Task sources must belong to the same workspace")
            if any(
                (source.owner_task_id is not None or source.lane_private) and source.owner_task_id != task.id
                for source in sources
            ):
                raise ValueError("A task-owned source cannot be linked to another task")
            existing = set(
                (
                    await db.execute(
                        select(agent_task_sources.c.source_id).where(agent_task_sources.c.agent_task_id == task_id)
                    )
                )
                .scalars()
                .all()
            )
            added = set(values) - existing
            changed = existing != set(values) if replace else bool(added)
            if changed:
                await JobManager().delete_pending_for_task(db, tenant_id=task.tenant_id, task_id=task_id)
                if replace:
                    await db.execute(sa_delete(agent_task_sources).where(agent_task_sources.c.agent_task_id == task_id))
                    if values:
                        await db.execute(
                            pg_insert(agent_task_sources).values(
                                [{"agent_task_id": task_id, "source_id": source_id} for source_id in values]
                            )
                        )
                else:
                    await db.execute(
                        pg_insert(agent_task_sources)
                        .values([{"agent_task_id": task_id, "source_id": source_id} for source_id in sorted(added)])
                        .on_conflict_do_nothing()
                    )
                from app.services.planner.legacy_migration import compatibility_writer

                await compatibility_writer.refresh_agent(db, task)
            return len(values)

    async def get_active(self) -> list["AgentTask"]:
        """All active tasks."""
        return await self.filter(is_active=True)

    async def upcoming_effective(
        self, *, now: datetime, include_source_based: bool, limit: int = 3
    ) -> list["AgentTask"]:
        """Return the earliest schedules that the scheduler could actually run.

        Eligibility is evaluated in SQL before limiting, so inactive scenarios,
        paused tasks and source based tasks without an active source cannot crowd
        permitted schedules out of the home preview. Callers without source.view
        must pass ``include_source_based=False``; that path issues no source query.
        """
        from sqlalchemy import and_, exists, literal, not_, or_, select

        from ..analysis.agent_scenario import AgentScenario
        from ..collection.source import Source
        from ..scheduling.agent_task import AgentTask, agent_task_sources

        active_scenario = exists(
            select(literal(1)).where(
                AgentScenario.id == AgentTask.agent_scenario_id,
                AgentScenario.tenant_id == AgentTask.tenant_id,
                AgentScenario.is_active.is_(True),
            )
        )
        eligibility = [
            AgentTask.is_active.is_(True),
            AgentTask.next_run_at.is_not(None),
            or_(AgentTask.agent_scenario_id.is_(None), active_scenario),
        ]

        source_types = tuple(sorted(SOURCE_BASED_JOB_TYPES))
        if include_source_based:
            linked_source = exists(
                select(literal(1))
                .select_from(agent_task_sources.join(Source, Source.id == agent_task_sources.c.source_id))
                .where(
                    agent_task_sources.c.agent_task_id == AgentTask.id,
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            any_link = exists(select(literal(1)).where(agent_task_sources.c.agent_task_id == AgentTask.id))
            workspace_source = exists(
                select(literal(1)).where(
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            source_task_eligible = or_(linked_source, and_(not_(any_link), workspace_source))
            eligibility.append(or_(AgentTask.job_type.not_in(source_types), source_task_eligible))
        else:
            eligibility.append(AgentTask.job_type.not_in(source_types))

        return await self.filter(*eligibility).order_by(AgentTask.next_run_at.asc(), AgentTask.id.asc()).limit(limit)

    async def upcoming_effective_range(
        self,
        *,
        start: datetime,
        end: datetime,
        include_source_based: bool,
        limit: int = 100,
        after: tuple[datetime, int] | None = None,
        include_prune: bool = True,
    ) -> dict[str, Any]:
        """Return effective schedules in the half-open UTC interval ``[start, end)``.

        This is deliberately a separate read contract so existing callers of
        :meth:`upcoming_effective` keep their list return shape and limit
        semantics.  ``complete`` is false when the bounded query found more
        rows than the requested limit; callers must not present that page as a
        complete range.  Callers without ``source.view`` must pass
        ``include_source_based=False``; that path does not build source
        eligibility subqueries.
        """
        from sqlalchemy import and_, exists, literal, not_, or_, select

        from ..analysis.agent_scenario import AgentScenario
        from ..collection.source import Source
        from ..scheduling.agent_task import AgentTask, agent_task_sources

        if not isinstance(start, datetime) or not isinstance(end, datetime):
            raise ValueError("start and end must be datetime values")
        if start.tzinfo is None or start.utcoffset() is None or end.tzinfo is None or end.utcoffset() is None:
            raise ValueError("start and end must be timezone-aware")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")

        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        if start_utc >= end_utc:
            raise ValueError("end must be after start")

        if after is not None:
            if (
                not isinstance(after, tuple)
                or len(after) != 2
                or not isinstance(after[0], datetime)
                or after[0].tzinfo is None
                or after[0].utcoffset() is None
                or type(after[1]) is not int
                or after[1] <= 0
            ):
                raise ValueError("invalid range cursor")
            after = (after[0].astimezone(timezone.utc), after[1])
            if not start_utc <= after[0] < end_utc:
                raise ValueError("range cursor outside month")

        active_scenario = exists(
            select(literal(1)).where(
                AgentScenario.id == AgentTask.agent_scenario_id,
                AgentScenario.tenant_id == AgentTask.tenant_id,
                AgentScenario.is_active.is_(True),
            )
        )
        eligibility = [
            AgentTask.is_active.is_(True),
            AgentTask.next_run_at.is_not(None),
            or_(AgentTask.agent_scenario_id.is_(None), active_scenario),
            AgentTask.next_run_at >= start_utc,
            AgentTask.next_run_at < end_utc,
        ]

        if after is not None:
            eligibility.append(
                or_(AgentTask.next_run_at > after[0], and_(AgentTask.next_run_at == after[0], AgentTask.id > after[1]))
            )
        if not include_prune:
            eligibility.append(AgentTask.job_type != "prune")

        source_types = tuple(sorted(SOURCE_BASED_JOB_TYPES))
        if include_source_based:
            linked_source = exists(
                select(literal(1))
                .select_from(agent_task_sources.join(Source, Source.id == agent_task_sources.c.source_id))
                .where(
                    agent_task_sources.c.agent_task_id == AgentTask.id,
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            any_link = exists(select(literal(1)).where(agent_task_sources.c.agent_task_id == AgentTask.id))
            workspace_source = exists(
                select(literal(1)).where(
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            source_task_eligible = or_(linked_source, and_(not_(any_link), workspace_source))
            eligibility.append(or_(AgentTask.job_type.not_in(source_types), source_task_eligible))
        else:
            eligibility.append(AgentTask.job_type.not_in(source_types))

        rows = await (
            self.filter(*eligibility).order_by(AgentTask.next_run_at.asc(), AgentTask.id.asc()).limit(limit + 1)
        )
        complete = len(rows) <= limit
        return {"items": rows[:limit], "complete": complete}

    async def get_sources(self, task_id: int) -> list[int]:
        """Source ids linked to the task through the m2m table."""
        return (await self._linked_source_ids([task_id])).get(task_id, [])

    async def get_sources_map(self, task_ids: list[int]) -> dict[int, list[int]]:
        """`{task_id: [source_id, ...]}` for a batch of tasks (one query)."""
        return await self._linked_source_ids(task_ids)

    async def _linked_source_ids(self, task_ids: list[int]) -> dict[int, list[int]]:
        if not task_ids:
            return {}
        # Visibility goes through the manager query itself: `QuerySet` has no
        # `values_list`, and the tenant/personal criteria must still apply.
        visible = await self.filter(id__in=task_ids)
        task_ids = [row.id for row in visible]
        if not task_ids:
            return {}
        from sqlalchemy import select

        from ..scheduling.agent_task import agent_task_sources

        rows = await self.aggregate_rows(
            select(agent_task_sources.c.agent_task_id, agent_task_sources.c.source_id).where(
                agent_task_sources.c.agent_task_id.in_(task_ids)
            )
        )
        grouped: dict[int, list[int]] = {}
        for task_id, source_id in rows:
            grouped.setdefault(int(task_id), []).append(int(source_id))
        return {tid: sorted(grouped.get(tid, [])) for tid in task_ids}

    async def get_source_scenario(self, source_id: int) -> Optional["AgentScenario"]:
        """The analysis scenario a taskless analyze run should use for `source_id`.

        A staging-triggered analyze has no task of its own, so it used to fall
        straight to the tenant default scenario. When a task explicitly links
        the source and pins a scenario, that task owns the source's analysis and
        its scenario (model choice) must win over the workspace default. Where
        several tasks link the same source with different scenarios, the choice
        is ambiguous — keep the tenant-default fallback.

        Returns the pinned scenario, or None when no task with an explicit
        scenario links the source (caller falls back to the tenant default).
        """
        from app.models import AgentScenario

        if type(source_id) is not int or source_id <= 0:
            return None
        from sqlalchemy import select

        from ..scheduling.agent_task import agent_task_sources

        rows = await self.aggregate_rows(
            select(agent_task_sources.c.agent_task_id).where(agent_task_sources.c.source_id == source_id)
        )
        if not rows:
            return None
        task_ids = {int(row[0]) for row in rows}
        tasks = await self.filter(id__in=list(task_ids)).prefetch_related("agent_scenario")
        scenarios = {
            task.agent_scenario for task in tasks if task.agent_scenario is not None and task.agent_scenario.is_active
        }
        if len(scenarios) == 1:
            return next(iter(scenarios))
        return None

    async def for_source(
        self,
        source_id: int,
        tenant_id: int,
        *,
        source_is_active: bool = True,
        include_all_active: bool = True,
    ) -> list["AgentTask"]:
        """Tasks that schedule analysis for one source in an explicit tenant.

        Explicitly linked tasks are included even when paused. Tasks with no
        source links act on all active sources, so they apply only while this
        source is active. Callers may disable that fallback when resolving the
        historic explicit-link-first source window.
        """
        from sqlalchemy import exists, literal, not_, or_, select

        from ..scheduling.agent_task import AgentTask, agent_task_sources

        linked = exists(
            select(literal(1)).where(
                agent_task_sources.c.agent_task_id == AgentTask.id,
                agent_task_sources.c.source_id == source_id,
            )
        )
        criteria = [
            AgentTask.tenant_id == tenant_id,
            AgentTask.job_type.in_(tuple(SOURCE_BASED_JOB_TYPES)),
        ]
        if include_all_active and source_is_active:
            any_link = exists(select(literal(1)).where(agent_task_sources.c.agent_task_id == AgentTask.id))
            criteria.append(or_(linked, not_(any_link)))
        else:
            criteria.append(linked)
        return await (
            self.filter(*criteria)
            .prefetch_related("agent_scenario", "sources")
            .order_by(AgentTask.created_at.desc(), AgentTask.id.desc())
        )

    async def delete_blockers_for_sources(
        self, source_ids: Sequence[int], tenant_id: int
    ) -> dict[int, list["AgentTask"]]:
        """Return active readers and paused last-link tasks in one scoped query.

        The source list asks whether each row may be deleted. Active tasks
        block while they explicitly read it; a paused task blocks only when
        this is its sole explicit source, since an empty link set means all
        active sources when the task resumes.
        """
        from sqlalchemy import func, or_, select

        from ..scheduling.agent_task import AgentTask, agent_task_sources

        ids = sorted({int(sid) for sid in source_ids if sid is not None})
        if not ids:
            return {}
        tenant_criteria = [*self._tenant_criterion(), AgentTask.tenant_id == tenant_id]
        link_counts = (
            select(
                agent_task_sources.c.agent_task_id,
                func.count().label("link_count"),
            )
            .select_from(AgentTask)
            .join(agent_task_sources, agent_task_sources.c.agent_task_id == AgentTask.id)
            .where(*tenant_criteria)
            .group_by(agent_task_sources.c.agent_task_id)
            .subquery("task_source_link_counts")
        )
        query = self.get_queryset()
        stmt = (
            select(
                agent_task_sources.c.source_id,
                AgentTask.id,
                AgentTask.name,
                AgentTask.is_active,
            )
            .select_from(AgentTask)
            .join(agent_task_sources, agent_task_sources.c.agent_task_id == AgentTask.id)
            .join(link_counts, link_counts.c.agent_task_id == AgentTask.id)
            .where(
                *tenant_criteria,
                agent_task_sources.c.source_id.in_(ids),
                or_(AgentTask.is_active.is_(True), link_counts.c.link_count == 1),
            )
        )
        async with query._get_session() as session:
            rows = (await session.execute(stmt)).all()
        linked: dict[int, list[AgentTask]] = {}
        for source_id, task_id, name, is_active in rows:
            linked.setdefault(int(source_id), []).append(
                AgentTask(id=int(task_id), name=str(name), is_active=bool(is_active))
            )
        return linked

    @staticmethod
    def _task_effectively_active(task, workspace_active_source_ids) -> bool:
        """Whether a task is effectively active — i.e. should be scheduled/shown as active.

        A task is effectively active only when all of:
          - its own `is_active` flag is set;
          - its scenario (if one is chosen) is active — a deactivated scenario
            suspends every task bound to it;
          - if its job type operates on sources (collect/analyze) it has at
            least one active source: an explicit linked source that is active,
            or (with no linked sources, which works over "all active sources")
            any active source in the workspace. Workspace/memory-level types
            (digest/prune/learn/reflect) never need a source.

        `workspace_active_source_ids` is the set of active source ids in the task's
        workspace, used only for the "no linked sources" case.
        """
        if not getattr(task, "is_active", False):
            return False
        scenario = getattr(task, "agent_scenario", None)
        if scenario is not None and not scenario.is_active:
            return False
        if not AgentTaskManager.requires_sources(getattr(task, "job_type", "") or ""):
            return True
        payload = getattr(task, "payload", None)
        plan = payload.get("task_plan") if isinstance(payload, dict) else None
        source_scope = plan.get("source_scope") if isinstance(plan, dict) else None
        if source_scope == "discovery":
            collection = plan.get("collection")
            discovery = collection.get("discovery") if isinstance(collection, dict) else None
            if (
                isinstance(discovery, dict)
                and discovery.get("queries")
                and (discovery.get("communities") or discovery.get("people"))
            ) or (isinstance(collection, dict) and collection.get("queries")):
                return True
        linked = task.sources or []
        if linked:
            # Explicit links: active iff at least one is active — no fallback.
            return any(getattr(s, "is_active", True) for s in linked)
        # No linked sources -> operates over "all active sources".
        return bool(workspace_active_source_ids)

    async def get_workspace_active_source_ids(self) -> set[int]:
        """Active non-lane source ids in the current (tenant-scoped) workspace.

        A task-scoped query lane (`owner_task_id` set) is owned by the task that
        created it. It never counts as a generic source: the "no linked sources
        means all active" fallback must not let one task collect through
        another task's search lane.
        """
        from app.core.tenant_context import current_tenant_id

        from ..collection.source import Source

        rows = (
            await Source.objects.filter(Source.available_for_task_binding(current_tenant_id())).values(Source.id).rows()
        )
        return {r.id for r in rows}

    async def effective_active_map(
        self, tasks: list["AgentTask"], workspace_active_source_ids: Optional[set[int]] = None
    ) -> dict[int, bool]:
        """`{task_id: is_effectively_active}` for a batch of tasks.

        A task bound to a deactivated scenario, or a source-based task (collect/
        analyze) with no active source to operate on, is not effectively active,
        regardless of its `is_active` flag. Pass `workspace_active_source_ids` to
        avoid a second query when the caller already holds the workspace's active
        source ids.
        """
        active = (
            workspace_active_source_ids
            if workspace_active_source_ids is not None
            else await self.get_workspace_active_source_ids()
        )
        return {t.id: self._task_effectively_active(t, active) for t in tasks}

    async def get_due(self, now: Optional[datetime] = None) -> list["AgentTask"]:
        """AgentTasks that are active and due for enqueueing (next_run_at stored in UTC).

        Only *effectively* active tasks are returned: one bound to a deactivated
        scenario, or a source-based task (collect/analyze) with no active source
        to operate on, is skipped, so the queue is not formed for it.
        """
        from app.core.config import settings

        if settings.DB_SCHEMA == "t12_drill":
            from app.core.database import async_session_maker
            from app.tasks.maintenance import check_guards

            async with async_session_maker() as db:
                if not await check_guards(db):
                    return []
        now = now or datetime.now(timezone.utc)
        due = await self.filter(is_active=True, next_run_at__lte=now).prefetch_related("sources", "agent_scenario")
        if not due:
            return []
        active = await self.get_workspace_active_source_ids()
        return [t for t in due if self._task_effectively_active(t, active)]

    async def _admit_task_run(
        self,
        task_id: int,
        *,
        now: datetime,
        expected_next_run_at: Optional[datetime] = None,
        scheduled: bool = False,
        initiated_by_user_id: Optional[int] = None,
        timezone_name: Optional[str] = None,
        extra_payload: Optional[dict[str, Any]] = None,
        retry_exhausted: bool = False,
        supersede_unfinished: bool = False,
        launch_request_key: Optional[str] = None,
        _scheduled_digest: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Internal trigger boundary: insert and schedule advancement commit together.

        Scheduled contenders match their observed due timestamp and skip locked
        tasks. Manual runs share the row lock so a stale snapshot cannot roll
        the schedule backwards. Source-work conflicts return a busy receipt
        without recording a trigger or consuming the scheduled occurrence.
        """
        from sqlalchemy import func, select
        from sqlalchemy.orm import selectinload

        from app.core.config import settings
        from app.core.database import async_session_maker
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.tasks.cron import next_run_at

        from ..collection.source import Source
        from ..scheduling.agent_task import AgentTask
        from .job_manager import JobManager

        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0 or is_bypass():
            raise TenantContextError("Task admission requires a concrete normal tenant scope")
        from app.core.permissions import get_current_user

        trusted_actor_id = getattr(get_current_user(), "id", None)
        if scheduled:
            initiated_by_user_id = None
        elif initiated_by_user_id is not None and initiated_by_user_id != trusted_actor_id:
            raise ValueError("Manual task initiator must match the authenticated actor")
        elif type(trusted_actor_id) is int and trusted_actor_id > 0:
            initiated_by_user_id = trusted_actor_id
        if type(task_id) is not int or task_id <= 0:
            raise ValueError("Task admission requires a persisted task ID")
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("Task admission requires an aware timestamp")
        if scheduled and (not isinstance(expected_next_run_at, datetime) or expected_next_run_at.utcoffset() is None):
            raise ValueError("Scheduled admission requires an aware observed due timestamp")
        trusted_user_actor = type(trusted_actor_id) is int and 0 < trusted_actor_id <= 2147483647
        audit_context = {
            "tenant_id": tenant_id,
            "actor_kind": "scheduler" if scheduled else ("user" if trusted_user_actor else "service"),
            "actor_id": ("scheduler" if scheduled else (trusted_actor_id if trusted_user_actor else "task_runner")),
            "task_id": task_id,
        }
        async with async_session_maker() as session:
            async with _RetryAdmissionTransaction(session, audit_context=audit_context) as retry_transaction:
                protected_digest_guard = None
                if scheduled and _scheduled_digest:
                    from app.services.digest import protected_handoff

                    try:
                        protected_digest_guard = await protected_handoff.lock_legacy_candidate(
                            session, tenant_id, task_id
                        )
                    except PermissionError:
                        return None
                # One lock order with direct source admission and staging:
                # workspace admission gate, then task/staged rows.
                await JobManager.lock_source_admission(session, tenant_id)
                query = select(AgentTask).where(AgentTask.id == task_id, AgentTask.tenant_id == tenant_id)
                if scheduled:
                    initiated_by_user_id = None
                    query = query.where(
                        AgentTask.is_active.is_(True),
                        AgentTask.next_run_at == expected_next_run_at,
                        AgentTask.next_run_at <= now,
                    )
                query = query.options(
                    selectinload(AgentTask.sources).selectinload(Source.platform),
                    selectinload(AgentTask.agent_scenario),
                )
                row = (await session.execute(query.with_for_update(skip_locked=scheduled))).scalar_one_or_none()
                if row is None:
                    return None
                from app.services.planner.legacy_migration import compatibility_writer

                await compatibility_writer.require_agent_writer(session, row)
                if launch_request_key is not None and row.launch_key != launch_request_key:
                    raise ValueError("Launch receipt key does not match this task")
                if launch_request_key is not None and row.launch_job_id is not None:
                    from ..scheduling.job import Job as JobModel

                    existing_job = (
                        await session.execute(
                            select(JobModel).where(
                                JobModel.id == row.launch_job_id,
                                JobModel.tenant_id == tenant_id,
                                JobModel.agent_task_id == row.id,
                            )
                        )
                    ).scalar_one_or_none()
                    return {
                        "status": "replayed",
                        "task_id": row.id,
                        "job_id": row.launch_job_id,
                        "job": existing_job,
                        "once": True,
                    }
                if launch_request_key is not None:
                    # Typed HTTP launches use a stable receipt key. Enforce
                    # actor and workspace concurrency in the same PostgreSQL
                    # transaction that inserts the job, after receipt replay
                    # handling and while the shared workspace gate is held.
                    from app.models import Tenant
                    from app.services.task_contracts import (
                        MAX_ACTIVE_TASK_LAUNCHES_PER_ACTOR,
                        MAX_ACTIVE_TASK_LAUNCHES_PER_WORKSPACE,
                        TaskLaunchError,
                    )

                    from ..scheduling.job import Job as JobModel

                    if initiated_by_user_id is None:
                        raise ValueError("Keyed task admission requires an authenticated actor")
                    active_actor = (
                        await session.execute(
                            select(func.count(JobModel.id)).where(
                                JobModel.tenant_id == tenant_id,
                                JobModel.initiated_by_user_id == initiated_by_user_id,
                                JobModel.status.in_(("pending", "running")),
                            )
                        )
                    ).scalar_one()
                    active_workspace = (
                        await session.execute(
                            select(func.count(JobModel.id)).where(
                                JobModel.tenant_id == tenant_id,
                                JobModel.status.in_(("pending", "running")),
                            )
                        )
                    ).scalar_one()
                    workspace = (
                        await session.execute(select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active.is_(True)))
                    ).scalar_one_or_none()
                    if workspace is None:
                        raise PermissionError("Workspace is inactive")
                    configured_limit = workspace.effective_limits().get("max_tasks")
                    workspace_limit = (
                        min(MAX_ACTIVE_TASK_LAUNCHES_PER_WORKSPACE, configured_limit)
                        if type(configured_limit) is int
                        else MAX_ACTIVE_TASK_LAUNCHES_PER_WORKSPACE
                    )
                    if active_actor >= MAX_ACTIVE_TASK_LAUNCHES_PER_ACTOR:
                        raise TaskLaunchError("actor_task_limit")
                    if active_workspace >= workspace_limit:
                        raise TaskLaunchError("workspace_admission_limit")
                if scheduled:
                    initiated_by_user_id = None
                if not scheduled:
                    self._require_job_retention_permission(row.job_type)
                self._validate_job_retention_schedule(row.job_type, row.payload, row.cron_expr)
                self._validate_task_plan_binding(row.job_type, row.payload, row.cron_expr, row.agent_scenario_id)
                if scheduled:
                    active_source_ids = set()
                    if self.requires_sources(row.job_type) and not row.sources:
                        active_source_ids = set(
                            (
                                await session.execute(
                                    select(Source.id).where(Source.available_for_task_binding(tenant_id))
                                )
                            )
                            .scalars()
                            .all()
                        )
                    if not self._task_effectively_active(row, active_source_ids):
                        return None
                restored_digest = None
                if row.job_type == "digest.subscription":
                    from app.services.digest import restored_subscriptions

                    try:
                        restored_digest = await restored_subscriptions.for_admission(
                            session,
                            row,
                            scheduled=scheduled,
                            expected_due=expected_next_run_at,
                            now=now,
                            fixture=settings.DB_SCHEMA == "t12_drill",
                            protected_guard=protected_digest_guard,
                        )
                    except PermissionError:
                        return None
                once = row.cron_expr == "@once"
                schedule_error = None
                if scheduled and not once:
                    try:
                        if row.job_type == "social.brief":
                            from app.services.social.brief_schedule import schedule_for_task

                            effective_timezone = schedule_for_task(row).timezone
                        else:
                            from app.services.task_plans import task_plan_timezone

                            task_plan = (row.payload or {}).get("task_plan") if isinstance(row.payload, dict) else None
                            effective_timezone = task_plan_timezone(
                                task_plan, timezone_name or settings.SCHEDULER_TIMEZONE
                            )
                        next_fire = next_run_at(row.cron_expr, effective_timezone, after=now)
                    except (ValueError, KeyError) as error:
                        schedule_error = str(error)
                        next_fire = now
                else:
                    next_fire = None if once else row.next_run_at
                if restored_digest is not None and (
                    schedule_error or next_fire != restored_digest[1].occurrence.next_due
                ):
                    return None
                if schedule_error is not None:
                    receipt = {"status": "invalid_schedule", "task_id": row.id}
                    row.last_status = "failed"
                    row.last_error = schedule_error
                else:
                    brief_writer_lease = None
                    payload = dict(row.payload or {})
                    if extra_payload:
                        persisted_plan = payload.get("task_plan")
                        protected = {"source_ids", "collection", "cli_dates"}
                        requested_protected = protected.intersection(extra_payload)
                        requested_plan = extra_payload.get("task_plan")
                        override_keys = set(extra_payload) - {"task_plan"}
                        if isinstance(persisted_plan, dict):
                            if requested_protected:
                                raise ValueError(
                                    "Task plan run overrides must use task_plan for source, collection, "
                                    "and window fields"
                                )
                            override_keys -= protected
                            if requested_plan is not None:
                                from app.services.task_plans import apply_task_plan_override

                                payload = apply_task_plan_override(payload, requested_plan, job_type=row.job_type)
                                self._validate_task_plan_binding(
                                    row.job_type, payload, row.cron_expr, row.agent_scenario_id
                                )
                        elif requested_plan is not None:
                            raise ValueError("A task without a saved plan cannot accept a per-run task_plan override")
                        payload.update(
                            {
                                key: value
                                for key, value in extra_payload.items()
                                if value is not None and key in override_keys
                            }
                        )
                    if isinstance(payload.get("task_plan"), dict):
                        from app.models.tenancy.tenant import Tenant
                        from app.services.task_plans import materialize_task_plan_window, task_plan_timezone

                        workspace_timezone = (
                            timezone_name
                            or (
                                await session.execute(select(Tenant.timezone).where(Tenant.id == tenant_id))
                            ).scalar_one_or_none()
                        )
                        effective_timezone = task_plan_timezone(
                            payload["task_plan"], workspace_timezone or settings.SCHEDULER_TIMEZONE
                        )
                        payload = materialize_task_plan_window(payload, now, timezone=effective_timezone)
                    if row.job_type == "social.brief":
                        from app.services.social import brief_writer
                        from app.services.social.brief_schedule import occurrence_token, schedule_for_task

                        schedule = schedule_for_task(row)
                        occurrence = expected_next_run_at if scheduled else now
                        if occurrence is None or occurrence.utcoffset() is None:
                            raise ValueError("Morning brief requires an aware occurrence")
                        occurrence = occurrence.astimezone(timezone.utc)
                        payload["scheduled_for"] = occurrence.isoformat()
                        payload["occurrence_token"] = occurrence_token(
                            tenant_id, row.id, row.payload["signed_config"], occurrence
                        )
                        from app.services.social.protected_brief_handoff import ProtectedBriefHeld

                        try:
                            brief_writer_lease = await brief_writer.legacy_admission(
                                session, row, scheduled_for=occurrence, next_due=next_fire, scheduled=scheduled
                            )
                        except ProtectedBriefHeld:
                            return None
                    if restored_digest is not None and payload != row.payload:
                        return None
                    retry_reset_count = 0
                    if retry_exhausted:
                        if row.job_type != "analyze":
                            raise ValueError("Exhausted staged content can only be retried by an analysis task")
                        from ..collection.collected_item import CollectedItem
                        from ..collection.source import Source
                        from .collected_item_manager import CollectedItemManager

                        source_rows = list(row.sources or [])
                        if source_rows:
                            source_rows = [source for source in source_rows if source.tenant_id == tenant_id]
                        else:
                            source_rows = list(
                                (
                                    await session.execute(
                                        select(Source).where(Source.available_for_task_binding(tenant_id))
                                    )
                                )
                                .scalars()
                                .all()
                            )
                        source_ids = list(dict.fromkeys(source.id for source in source_rows))
                        payload["source_ids"] = source_ids
                        source_windows = []
                        task_dates = payload.get("cli_dates")
                        for source in source_rows:
                            source_params = source.params if isinstance(source.params, dict) else {}
                            start_date, end_date = self.resolve_cli_date_window(
                                task_dates, source_params.get("cli_dates")
                            )
                            source_windows.append((source, start_date, end_date))
                        staged_exists = False
                        for source, start_date, end_date in source_windows:
                            conditions = [CollectedItem.tenant_id == tenant_id, CollectedItem.source_id == source.id]
                            if start_date is not None:
                                conditions.append(CollectedItem.published_at >= start_date)
                            if end_date is not None:
                                conditions.append(CollectedItem.published_at <= end_date)
                            exists = await session.execute(
                                select(CollectedItem.id).where(*conditions).limit(1).with_for_update()
                            )
                            if exists.scalar_one_or_none() is None:
                                continue
                            staged_exists = True
                            retry_reset_count += await CollectedItemManager().reset_attempts(
                                session, source.id, start_date=start_date, end_date=end_date
                            )
                        if not staged_exists:
                            return {"status": "no_staged_content", "task_id": row.id, "reset_count": 0}
                    from app.jobs.source_activity import SOURCE_JOB_TYPES, SourceJobBusy

                    if row.job_type in SOURCE_JOB_TYPES:
                        # A future replay must use this admission-time scope,
                        # even if the reusable task is edited or deleted later.
                        linked_sources = list(row.sources or [])
                        if any(source.tenant_id != tenant_id for source in linked_sources):
                            raise TenantContextError("Task source snapshot contains a foreign workspace source")
                        if any(source.lane_private and source.owner_task_id != row.id for source in linked_sources):
                            raise ValueError("Task source snapshot contains an unavailable private lane")
                        plan = payload.get("task_plan")
                        plan = plan if isinstance(plan, dict) else None
                        source_scope = plan.get("source_scope") if plan else None
                        if source_scope == "selected":
                            selected_ids = plan.get("source_ids")
                            if not isinstance(selected_ids, list) or any(
                                type(value) is not int for value in selected_ids
                            ):
                                raise ValueError("Selected task source scope is malformed")
                            selected_set = set(selected_ids)
                            linked_ids = {source.id for source in linked_sources}
                            if not selected_set.issubset(linked_ids):
                                raise ValueError("Selected task sources must be linked before task admission")
                            unexpected = [
                                source.id
                                for source in linked_sources
                                if source.id not in selected_set and source.owner_task_id != row.id
                            ]
                            if unexpected:
                                # Population may link a verified, reusable source
                                # to this task. Existing persisted links outside
                                # the selected IDs have no such provenance.
                                raise ValueError("Task links sources outside its explicit selected scope")
                            source_rows = [source for source in linked_sources if source.is_active]
                        elif source_scope == "discovery":
                            # Discovery links may include manually selected or
                            # previously imported workspace sources. This run
                            # resolves exact population matches dynamically;
                            # only this task's generated lanes are safe to put
                            # in the detached replay snapshot up front.
                            source_rows = [
                                source
                                for source in linked_sources
                                if source.is_active and source.owner_task_id == row.id
                            ]
                        elif source_scope == "all":
                            from sqlalchemy import and_, or_

                            source_rows = list(
                                (
                                    await session.execute(
                                        select(Source)
                                        .where(
                                            or_(
                                                Source.available_for_task_binding(tenant_id),
                                                and_(
                                                    Source.tenant_id == tenant_id,
                                                    Source.is_active.is_(True),
                                                    Source.owner_task_id == row.id,
                                                ),
                                            ),
                                        )
                                        .options(selectinload(Source.platform))
                                    )
                                )
                                .scalars()
                                .all()
                            )
                        else:
                            source_rows = linked_sources
                        collection_plan = plan.get("collection") if plan else None
                        discovery = collection_plan.get("discovery") if isinstance(collection_plan, dict) else None
                        can_discover_without_existing_source = (
                            source_scope == "discovery"
                            and isinstance(collection_plan, dict)
                            and (
                                bool(collection_plan.get("queries"))
                                or (
                                    isinstance(discovery, dict)
                                    and bool(discovery.get("queries"))
                                    and bool(discovery.get("communities") or discovery.get("people"))
                                )
                            )
                        )
                        if not source_rows and not can_discover_without_existing_source and source_scope is None:
                            source_rows = list(
                                (
                                    await session.execute(
                                        select(Source)
                                        .where(Source.available_for_task_binding(tenant_id))
                                        .options(selectinload(Source.platform))
                                    )
                                )
                                .scalars()
                                .all()
                            )
                        source_ids = list(dict.fromkeys(source.id for source in source_rows))
                        if source_scope in {"selected", "discovery", "all"}:
                            platform_keys = set(plan.get("platforms") or [])
                            if not platform_keys or not platform_keys.issubset({"vk", "telegram"}):
                                raise ValueError("Task plan platform scope is malformed")

                            from app.jobs.source_activity import source_in_task_platform_scope

                            source_rows = [
                                source for source in source_rows if source_in_task_platform_scope(source, platform_keys)
                            ]
                            source_ids = list(dict.fromkeys(source.id for source in source_rows))
                        if not source_ids and not can_discover_without_existing_source:
                            raise ValueError("Source task has no effective sources to snapshot")
                        if plan and "vk_access" in plan:
                            from app.services.social.vk_task_access import authorized_vk_task_scope

                            connection_actor_id = initiated_by_user_id
                            if scheduled or connection_actor_id is None:
                                from app.services.billing.payer import resolve_scheduled_task_payer

                                payer = await resolve_scheduled_task_payer(task_id=row.id, tenant_id=tenant_id)
                                connection_actor_id = payer.user_id
                            async with authorized_vk_task_scope(
                                plan, tenant_id=tenant_id, actor_id=connection_actor_id
                            ):
                                pass  # Admission is a check, never a cached execution permit.
                        from app.models.managers.entitlement_manager import EntitlementManager
                        from app.services.tenancy.entitlements import EntitlementDenied

                        entitlements = EntitlementManager()
                        from app.services.collection.entitlement_policy import required_capabilities

                        required = await required_capabilities(session, payload, sources=source_rows)
                        decision = await entitlements.evaluate(session, required)
                        if not decision.allowed:
                            raise EntitlementDenied(decision)
                        payload["source_ids"] = source_ids
                        trigger_type = getattr(row.trigger_type, "name", None)
                        action_type = getattr(row.action_type, "name", None)
                        payload["_effective_snapshot"] = {
                            "version": 1,
                            "task_id": row.id,
                            "once": once,
                            "task_payload": dict(payload),
                            "generated_source_ids": [
                                source.id for source in source_rows if source.owner_task_id == row.id
                            ],
                            "scenario_id": row.agent_scenario_id or payload.get("scenario_id"),
                            "trigger_type": trigger_type,
                            "trigger_config": dict(row.trigger_config or {}) if row.trigger_config else None,
                            "action_type": action_type,
                            "rate_limit_per_hour": row.rate_limit_per_hour,
                            "cooldown_seconds": row.cooldown_seconds,
                            "dry_run": bool(row.dry_run),
                        }

                    if scheduled and row.job_type not in SOURCE_JOB_TYPES:
                        # Source job types already answer a scheduled overlap
                        # through `source_conflict`; workspace-level types
                        # (digest/prune/learn/reflect) had no equivalent, so a
                        # stopped worker let one pending copy accumulate per
                        # schedule tick. A task keeps at most one queued or
                        # running occurrence; the current one is retained.
                        from ..scheduling.job import Job as JobModel

                        active_own = (
                            (
                                await session.execute(
                                    select(JobModel)
                                    .where(
                                        JobModel.tenant_id == tenant_id,
                                        JobModel.agent_task_id == row.id,
                                        JobModel.status.in_(("pending", "running")),
                                    )
                                    .order_by(JobModel.id)
                                    .limit(1)
                                )
                            )
                            .scalars()
                            .first()
                        )
                        if active_own is not None:
                            return _busy_admission_receipt(row.id, active_own)

                    jobs = JobManager()
                    # A manual re-run replaces this task's unfinished jobs. The
                    # workspace admission lock above is already held, so the
                    # delete and the insert commit as one boundary. Source
                    # admission checks other tasks first: if a foreign source
                    # run is busy, nothing is deleted and the receipt says so.
                    supersede = supersede_unfinished and not scheduled
                    try:
                        if row.job_type in SOURCE_JOB_TYPES:
                            job = await jobs.admit_source_job(
                                job_type=row.job_type,
                                payload=payload,
                                agent_task_id=row.id,
                                tenant_id=tenant_id,
                                initiated_by_user_id=initiated_by_user_id,
                                run_at=now,
                                session=session,
                                supersede_unfinished=supersede,
                            )
                        else:
                            if supersede:
                                await jobs.delete_unfinished_for_task(session, tenant_id=tenant_id, task_id=row.id)
                            job = await jobs.enqueue(
                                job_type=row.job_type,
                                payload=payload,
                                agent_task_id=row.id,
                                tenant_id=tenant_id,
                                initiated_by_user_id=initiated_by_user_id,
                                run_at=now,
                                session=session,
                            )
                    except SourceJobBusy as busy:
                        # No trigger/schedule/once-state writes: the existing
                        # job may belong to a different task or methodology.
                        # A retry may already have reset staged attempt counts;
                        # let the transaction roll back before returning a receipt.
                        if retry_exhausted:
                            raise _RetryAdmissionBusy(busy.job) from busy
                        return _busy_admission_receipt(row.id, busy.job)
                    if brief_writer_lease is not None:
                        brief_writer.record_admission(brief_writer_lease, job, next_fire)
                    if restored_digest is not None:
                        restored_subscriptions.record_admission(session, restored_digest, job)
                    if launch_request_key is not None:
                        row.launch_job_id = job.id
                    row.last_status = "queued"
                    row.last_error = None
                    if once:
                        row.is_active = False
                    from ..audit.action_audit_event import ActionAuditEvent

                    await ActionAuditEvent.objects.record_success(
                        session=session,
                        actor_kind=audit_context["actor_kind"],
                        actor_id=audit_context["actor_id"],
                        action="scheduling.task_admit",
                        resource_kind="agent_task",
                        resource_id=row.id,
                        job_id=job.id,
                    )
                    receipt = {
                        "status": "enqueued",
                        "task_id": row.id,
                        "job": job,
                        "once": once,
                        "retry_reset_count": retry_reset_count,
                    }
                row.last_run_at = now
                row.next_run_at = next_fire
                await session.flush()
                await compatibility_writer.refresh_agent(session, row)
            if retry_transaction.busy_job is not None:
                return _busy_admission_receipt(task_id, retry_transaction.busy_job)
            # Return only after the owning transaction's commit acknowledgement.
        return receipt

    @with_db_session
    async def _update_run_receipt(self, task_id: int, session: "AsyncSession", **values) -> None:
        from app.services.planner.legacy_migration import compatibility_writer

        row = await BaseManager.update_by_id(self, task_id, session=session, **values)
        if row is not None:
            await compatibility_writer.refresh_agent(session, row)

    async def mark_triggered(
        self,
        task_id: int,
        next_run_at: datetime,
        status: str = "ok",
        error: Optional[str] = None,
    ) -> None:
        """Record a trigger: set last_run_at/last_status and advance next_run_at.

        Used by the scheduler to advance the schedule (dedup) and to flag a
        bad cron expression. The actual outcome of a job is recorded later by
        `record_result` when the worker finishes, so `last_status` here is a
        provisional value and may be overwritten.
        """
        await self._update_run_receipt(
            task_id,
            last_run_at=datetime.now(timezone.utc),
            last_status=status,
            last_error=error,
            next_run_at=next_run_at,
        )

    async def record_result(self, task_id: int, status: str, error: Optional[str] = None) -> None:
        """Record the real outcome of a job run on its AgentTask.

        Called by the job dispatcher on completion/failure so `last_status` /
        `last_error` / `last_run_at` reflect what actually happened, not just
        that the job was enqueued. Must run inside the task's tenant scope.
        """
        await self._update_run_receipt(
            task_id,
            last_run_at=datetime.now(timezone.utc),
            last_status=status,
            last_error=error,
        )
