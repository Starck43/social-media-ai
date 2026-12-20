"""Append-only persistence, tenant-fenced reads and plan-aligned expiry."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import String, cast, delete, select, text

from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
from app.services.audit_codes import AUDIT_ACTIONS, AUDIT_CODES

from .base_manager import BaseManager

_ACTION = re.compile(r"^[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,2}$", re.ASCII)
_SAFE_ACTIONS = AUDIT_ACTIONS
_SAFE_OUTCOMES = frozenset({"succeeded", "unknown"})
_MAX_DB_ID = 2147483647
MAX_EXPORT_SIZE = 1000
MAX_EXPORT_WINDOW = timedelta(days=90)


class ActionAuditEventManager(BaseManager):
    """Purpose-built manager; ordinary ORM mutations are intentionally absent."""

    def __init__(self):
        from ..audit.action_audit_event import ActionAuditEvent

        super().__init__(ActionAuditEvent)

    @staticmethod
    def _tenant() -> int:
        tenant_id = current_tenant_id()
        if is_bypass() or type(tenant_id) is not int or not 0 < tenant_id <= _MAX_DB_ID:
            raise TenantContextError("Action audit requires an explicit member workspace scope")
        return tenant_id

    @staticmethod
    def _validate(
        *,
        actor_kind: str,
        actor_id: int | str,
        action: str,
        outcome: str,
        resource_kind: str | None,
        resource_id: int | None,
        reason_code: str | None,
        request_id: str | None,
        job_id: int | None,
        receipt_ref: str | None,
    ) -> dict[str, Any]:
        if action not in _SAFE_ACTIONS or _ACTION.fullmatch(action) is None:
            raise ValueError("Unsupported action-audit action")
        if outcome not in _SAFE_OUTCOMES:
            raise ValueError("Unsupported persisted action-audit outcome")
        if actor_kind == "user":
            if type(actor_id) is not int or not 0 < actor_id <= _MAX_DB_ID:
                raise ValueError("Invalid action-audit user identity")
            actor_id = str(actor_id)
        elif (actor_kind, actor_id) not in {("service", "task_runner"), ("scheduler", "scheduler")}:
            raise ValueError("Invalid action-audit actor identity")
        if resource_kind != AUDIT_CODES[action].resource_kind:
            raise ValueError("Invalid action-audit resource kind")
        if type(resource_id) is not int or not 0 < resource_id <= _MAX_DB_ID:
            raise ValueError("Invalid action-audit resource identity")
        resource_id = str(resource_id)
        expected_reason = None if outcome == "succeeded" else AUDIT_CODES[action].unknown_reason
        if reason_code != expected_reason:
            raise ValueError("Invalid action-audit reason code")
        if request_id is not None or receipt_ref is not None:
            raise ValueError("Request and receipt references are not enabled for this action")
        if job_id is not None and (type(job_id) is not int or not 0 < job_id <= _MAX_DB_ID):
            raise ValueError("Invalid action-audit job identity")
        return {
            "actor_kind": actor_kind,
            "actor_id": actor_id,
            "action": action,
            "outcome": outcome,
            "resource_kind": resource_kind,
            "resource_id": resource_id,
            "reason_code": reason_code,
            "request_id": request_id,
            "job_id": job_id,
            "receipt_ref": receipt_ref,
        }

    async def record_success(
        self,
        *,
        session,
        actor_kind: str,
        actor_id: int | str,
        action: str,
        resource_kind: str,
        resource_id: int,
        job_id: int | None = None,
    ):
        """Insert success evidence into the caller's business transaction."""
        tenant_id = self._tenant()
        fields = self._validate(
            actor_kind=actor_kind,
            actor_id=actor_id,
            action=action,
            outcome="succeeded",
            resource_kind=resource_kind,
            resource_id=resource_id,
            reason_code=None,
            request_id=None,
            job_id=job_id,
            receipt_ref=None,
        )
        event = self.model(
            tenant_id=tenant_id,
            event_id=uuid.uuid4().hex,
            **fields,
        )
        session.add(event)
        await session.flush()
        return event

    async def record_unknown(
        self,
        *,
        actor_kind: str,
        actor_id: int | str,
        action: str,
        resource_kind: str,
        resource_id: int,
        reason_code: str,
        job_id: int | None = None,
    ):
        """Persist a known indeterminate observation in its own transaction."""
        tenant_id = self._tenant()
        fields = self._validate(
            actor_kind=actor_kind,
            actor_id=actor_id,
            action=action,
            outcome="unknown",
            resource_kind=resource_kind,
            resource_id=resource_id,
            reason_code=reason_code,
            request_id=None,
            job_id=job_id,
            receipt_ref=None,
        )
        async with self._get_owned_session() as session:
            event = self.model(
                tenant_id=tenant_id,
                event_id=uuid.uuid4().hex,
                **fields,
            )
            session.add(event)
            await session.flush()
        return event

    async def list_events(
        self,
        *,
        since: datetime,
        until: datetime,
        limit: int = 50,
        before_id: int | None = None,
        outcome: str | None = None,
        action: str | None = None,
        onec_only: bool = False,
        connection_id: int | None = None,
        actor_id: int | None = None,
        session=None,
    ) -> list:
        """Read only a bounded, explicitly tenant-scoped event window."""
        tenant_id = self._tenant()
        if since.tzinfo is None or until.tzinfo is None or since >= until:
            raise ValueError("Action audit reads require an aware, ordered time range")
        if until - since > MAX_EXPORT_WINDOW:
            raise ValueError("Action audit time range may not exceed 90 days")
        if type(limit) is not int or not 1 <= limit <= MAX_EXPORT_SIZE:
            raise ValueError("Action audit result size must be between 1 and 1000")
        if before_id is not None and (type(before_id) is not int or before_id <= 0):
            raise ValueError("Invalid action audit cursor")
        if outcome is not None and outcome not in _SAFE_OUTCOMES:
            raise ValueError("Unsupported persisted action-audit outcome")
        if action is not None and action not in _SAFE_ACTIONS:
            raise ValueError("Unsupported action-audit action")
        if type(onec_only) is not bool:
            raise ValueError("Invalid audit domain filter")
        for value in (connection_id, actor_id):
            if value is not None and (type(value) is not int or not 0 < value <= _MAX_DB_ID):
                raise ValueError("Invalid audit identity filter")
        if connection_id is not None and not onec_only:
            raise ValueError("Connection filter requires OneC projection")
        conditions = [
            self.model.tenant_id == tenant_id,
            self.model.occurred_at >= since,
            self.model.occurred_at < until,
        ]
        if before_id is not None:
            conditions.append(self.model.id < before_id)
        if outcome is not None:
            conditions.append(self.model.outcome == outcome)
        if action is not None:
            conditions.append(self.model.action == action)
        if actor_id is not None:
            conditions.extend((self.model.actor_kind == "user", self.model.actor_id == str(actor_id)))
        statement = select(self.model)
        if onec_only:
            conditions.append(
                self.model.action.in_(("onec.command_approve", "onec.command_execute", "onec.audit_export"))
            )
        if connection_id is not None:
            from app.models.actions.business_command import BusinessCommand

            statement = statement.join(
                BusinessCommand,
                (
                    (self.model.resource_kind == "command")
                    & (self.model.resource_id == cast(BusinessCommand.id, String))
                    & (self.model.tenant_id == BusinessCommand.tenant_id)
                ),
            )
            conditions.extend((BusinessCommand.tenant_id == tenant_id, BusinessCommand.connection_id == connection_id))
        statement = statement.where(*conditions).order_by(self.model.id.desc()).limit(limit)
        if session is not None:
            return list((await session.execute(statement)).scalars().all())
        async with self._get_owned_session() as owned:
            return list((await owned.execute(statement)).scalars().all())

    async def delete_expired(
        self, *, now: datetime | None = None, batch_size: int = 500, session=None, retired_schedules_only: bool = False
    ) -> int:
        """Expire evidence using the workspace's existing plan retention limit.

        This is the only supported delete path. The DB trigger requires a
        transaction-local marker, while ordinary manager deletes are refused.
        """
        tenant_id = self._tenant()
        if type(batch_size) is not int or not 1 <= batch_size <= 5000:
            raise ValueError("Invalid action-audit cleanup batch size")
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError("Action-audit cleanup requires an aware timestamp")
        from ..tenancy.tenant import Tenant

        if session is None:
            async with self._get_owned_session() as owned:
                return await self.delete_expired(
                    now=now, batch_size=batch_size, session=owned, retired_schedules_only=retired_schedules_only
                )
        tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        if tenant is None:
            raise TenantContextError("Action-audit cleanup workspace does not exist")
        retention_days = Tenant.PLAN_LIMITS.get(tenant.plan, {}).get("retention_days")
        if type(retention_days) is not int or retention_days < 1:
            raise RuntimeError("Workspace action-audit retention policy is unavailable")
        cutoff = now - timedelta(days=retention_days)
        await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
        expired_ids = (
            select(self.model.id)
            .where(self.model.tenant_id == tenant_id, self.model.occurred_at < cutoff)
            .order_by(self.model.id)
            .limit(batch_size)
        )
        if retired_schedules_only:
            from ..scheduling.job import Job
            from ..scheduling.maintenance import MaintenanceSchedule

            # Automatic maintenance never expires a current admission or an event for a retained job.
            expired_ids = expired_ids.where(
                self.model.actor_kind == "scheduler",
                self.model.outcome == "succeeded",
                self.model.job_id.is_not(None),
                (
                    (self.model.action == "scheduling.maintenance_admit")
                    & (self.model.resource_kind == "maintenance_schedule")
                )
                | (
                    (self.model.action == "scheduling.task_admit")
                    & (self.model.resource_kind == "agent_task")
                    & self.model.resource_id.in_(
                        select(cast(MaintenanceSchedule.legacy_id, String)).where(
                            MaintenanceSchedule.tenant_id == tenant_id, MaintenanceSchedule.legacy_id.is_not(None)
                        )
                    )
                ),
                ~select(Job.id).where(Job.id == self.model.job_id).exists(),
                ~select(MaintenanceSchedule.legacy_id)
                .where(
                    MaintenanceSchedule.tenant_id == tenant_id,
                    MaintenanceSchedule.last_job_id == self.model.job_id,
                )
                .exists(),
            )
        result = await session.execute(
            delete(self.model).where(self.model.id.in_(expired_ids)).execution_options(synchronize_session=False)
        )
        return int(result.rowcount or 0)

    async def create(self, *args, **kwargs):
        raise PermissionError("Use the validated action-audit event methods")

    async def update(self, *args, **kwargs):
        raise PermissionError("Action-audit events are immutable")

    async def update_by_id(self, *args, **kwargs):
        raise PermissionError("Action-audit events are immutable")

    async def delete(self, *args, **kwargs):
        raise PermissionError("Use the scoped action-audit retention pass")

    async def delete_by_id(self, *args, **kwargs):
        raise PermissionError("Action-audit events are immutable")
