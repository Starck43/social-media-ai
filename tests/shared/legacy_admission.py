"""Pre-switch job admission for historical comparisons and recovery rehearsals only."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from app.models.managers.agent_task_manager import AgentTaskManager
from app.models.managers.task_inputs import has_discovery_inputs
from app.tasks.schedule_storage import delivery_paused, legacy_schedules_available

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.scheduling.agent_task import AgentTask


class _AdmissionTransaction:
    """Report admission failures after the transaction resolves."""

    def __init__(self, session: Any, *, audit_context: dict[str, Any] | None = None) -> None:
        self.transaction = session.begin()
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
        try:
            result = await self.transaction.__aexit__(exc_type, exc, traceback)
        except BaseException:
            self._log("log_unknown", "commit_ack_unknown")
            raise
        if exc_type is None:
            return result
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


class LegacyAdmission(AgentTaskManager):
    """Keep the original transaction isolated from the runtime manager."""

    @staticmethod
    def _task_effectively_active(task, workspace_active_source_ids) -> bool:
        """Reproduce pre-switch queue admission for historical fixtures."""
        if not getattr(task, "is_active", False):
            return False
        scenario = getattr(task, "agent_scenario", None)
        if scenario is not None and not scenario.is_active:
            return False
        if not AgentTaskManager.requires_sources(getattr(task, "job_type", "") or ""):
            return True
        payload = getattr(task, "payload", None)
        plan = payload.get("task_plan") if isinstance(payload, dict) else None
        if (
            isinstance(plan, dict)
            and plan.get("source_scope") == "discovery"
            and has_discovery_inputs(plan.get("collection"))
        ):
            return True
        linked = task.sources or []
        if linked:
            # Explicit links: active iff at least one is active — no fallback.
            return any(getattr(s, "is_active", True) for s in linked)
        # No linked sources -> operates over "all active sources".
        return bool(workspace_active_source_ids)

    @staticmethod
    async def get_workspace_active_source_ids() -> set[int]:
        """Historical defaults consume active shared sources only."""
        from app.core.tenant_context import current_tenant_id
        from app.models.collection.source import Source

        rows = (
            await Source.objects.filter(Source.available_for_task_binding(current_tenant_id())).values(Source.id).rows()
        )
        return {row.id for row in rows}

    async def _admit_task_run(
        self,
        task_id: int,
        *,
        now: datetime,
        expected_next_run_at: Optional[datetime] = None,
        scheduled: bool = False,
        initiated_by_user_id: Optional[int] = None,
        timezone_name: Optional[str] = None,
        _scheduled_digest: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Internal trigger boundary: insert and schedule advancement commit together.

        Scheduled contenders match their observed due timestamp and skip locked
        tasks. Manual runs share the row lock so a stale snapshot cannot roll
        the schedule backwards. Source-work conflicts return a busy receipt
        without recording a trigger or consuming the scheduled occurrence.
        """
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        from app.core.database import async_session_maker
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
        from app.models.collection.source import Source
        from app.models.managers.job_manager import JobManager
        from app.models.scheduling.agent_task import AgentTask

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
            async with _AdmissionTransaction(session, audit_context=audit_context):
                # A poll may have read the due row before the exclusive switch.
                if not await legacy_schedules_available(session):
                    return None
                protected_digest_guard = None
                if scheduled and _scheduled_digest:
                    from tests.shared import legacy_digest_admission

                    try:
                        protected_digest_guard = await legacy_digest_admission.lock_legacy_candidate(
                            session, tenant_id, task_id
                        )
                    except PermissionError:
                        return None
                # One lock order with direct source admission and staging:
                # workspace admission gate, then task/staged rows.
                await JobManager.lock_source_admission(session, tenant_id)
                query = select(AgentTask).where(AgentTask.id == task_id, AgentTask.tenant_id == tenant_id)
                if scheduled:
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
                if row is None or delivery_paused(row.job_type):
                    return None
                from app.services.planner.legacy_migration import compatibility_writer

                await compatibility_writer.require_agent_writer(session, row)
                receipt = await self._admit_locked_task(
                    session,
                    row,
                    audit_context=audit_context,
                    now=now,
                    scheduled=scheduled,
                    expected_next_run_at=expected_next_run_at,
                    initiated_by_user_id=initiated_by_user_id,
                    timezone_name=timezone_name,
                    protected_digest_guard=protected_digest_guard,
                )
                if receipt is not None and receipt["status"] in {"enqueued", "invalid_schedule"}:
                    await session.flush()
                    await compatibility_writer.refresh_agent(session, row)
            # Return only after the owning transaction's commit acknowledgement.
        return receipt

    @staticmethod
    async def _occurrence_payload(
        session: "AsyncSession", row: "AgentTask", now: datetime, timezone_name: str | None
    ) -> dict[str, Any]:
        """Freeze the locked plan's rolling windows once, in its execution timezone."""
        payload = dict(row.payload or {})
        if not isinstance(payload.get("task_plan"), dict):
            return payload

        from sqlalchemy import select

        from app.core.config import settings
        from app.models.tenancy.tenant import Tenant
        from app.services.task_plans import materialize_task_plan_window, task_plan_timezone

        if not timezone_name:
            timezone_name = (
                await session.execute(select(Tenant.timezone).where(Tenant.id == row.tenant_id))
            ).scalar_one_or_none()
        zone = task_plan_timezone(payload["task_plan"], timezone_name or settings.SCHEDULER_TIMEZONE)
        return materialize_task_plan_window(payload, now, timezone=zone)

    async def _admit_locked_task(
        self,
        session: "AsyncSession",
        row: "AgentTask",
        *,
        audit_context: dict[str, Any],
        now: datetime,
        scheduled: bool,
        expected_next_run_at: Optional[datetime],
        initiated_by_user_id: Optional[int],
        timezone_name: Optional[str],
        protected_digest_guard: Any,
    ) -> Optional[dict[str, Any]]:
        """Process an authorized schedule under the workspace and task locks in the admission transaction."""
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        from app.core.config import settings
        from app.core.tenant_context import TenantContextError
        from app.models.collection.source import Source
        from app.tasks.cron import next_run_at
        from tests.shared.legacy_enqueue import admit_legacy_source_job, enqueue_legacy_job

        tenant_id = audit_context["tenant_id"]
        if not scheduled:
            self._require_job_retention_permission(row.job_type)
        self._validate_job_retention_schedule(row.job_type, row.payload, row.cron_expr)
        self._validate_task_plan_binding(row.job_type, row.payload, row.cron_expr, row.agent_scenario_id)
        if scheduled:
            active_source_ids = set()
            if self.requires_sources(row.job_type) and not row.sources:
                active_source_ids = set(
                    (await session.execute(select(Source.id).where(Source.available_for_task_binding(tenant_id))))
                    .scalars()
                    .all()
                )
            if not self._task_effectively_active(row, active_source_ids):
                return None
        restored_digest = None
        if row.job_type == "digest.subscription":
            from tests.shared import legacy_digest_admission

            try:
                restored_digest = await legacy_digest_admission.for_admission(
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
                    effective_timezone = task_plan_timezone(task_plan, timezone_name or settings.SCHEDULER_TIMEZONE)
                next_fire = next_run_at(row.cron_expr, effective_timezone, after=now)
            except (ValueError, KeyError) as error:
                schedule_error = str(error)
                next_fire = now
        else:
            next_fire = None if once else row.next_run_at
        if restored_digest is not None and (schedule_error or next_fire != restored_digest[1].occurrence.next_due):
            return None
        if schedule_error is not None:
            receipt = {"status": "invalid_schedule", "task_id": row.id}
            row.last_status = "failed"
            row.last_error = schedule_error
        else:
            brief_writer_lease = None
            payload = await self._occurrence_payload(session, row, now, timezone_name)
            if row.job_type == "social.brief":
                from app.services.social import brief_writer
                from app.services.social.brief_schedule import occurrence_token, schedule_for_task

                schedule_for_task(row)  # Validate the signed definition before issuing a comparison token.
                occurrence = expected_next_run_at if scheduled else now
                if occurrence is None or occurrence.utcoffset() is None:
                    raise ValueError("Morning brief requires an aware occurrence")
                occurrence = occurrence.astimezone(timezone.utc)
                payload["scheduled_for"] = occurrence.isoformat()
                payload["occurrence_token"] = occurrence_token(
                    tenant_id, row.id, row.payload["signed_config"], occurrence
                )
                from app.services.social.protected_brief_handoff import ProtectedBriefHeld
                from tests.shared.legacy_brief_dispatch import legacy_admission

                try:
                    brief_writer_lease = await legacy_admission(
                        session, row, scheduled_for=occurrence, next_due=next_fire, scheduled=scheduled
                    )
                except ProtectedBriefHeld:
                    return None
            if restored_digest is not None and payload != row.payload:
                return None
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
                    if not isinstance(selected_ids, list) or any(type(value) is not int for value in selected_ids):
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
                        source for source in linked_sources if source.is_active and source.owner_task_id == row.id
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
                    async with authorized_vk_task_scope(plan, tenant_id=tenant_id, actor_id=connection_actor_id):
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
                    "generated_source_ids": [source.id for source in source_rows if source.owner_task_id == row.id],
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
                from app.models.scheduling.job import Job as JobModel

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

            enqueue = admit_legacy_source_job if row.job_type in SOURCE_JOB_TYPES else enqueue_legacy_job
            try:
                job = await enqueue(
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
                return _busy_admission_receipt(row.id, busy.job)
            if brief_writer_lease is not None:
                brief_writer.record_admission(brief_writer_lease, job, next_fire)
            if restored_digest is not None:
                legacy_digest_admission.record_admission(session, restored_digest, job)
            row.last_status = "queued"
            row.last_error = None
            if once:
                row.is_active = False
            from app.models.audit.action_audit_event import ActionAuditEvent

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
            }
        row.last_run_at = now
        row.next_run_at = next_fire
        return receipt
