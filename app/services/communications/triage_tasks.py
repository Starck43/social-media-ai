"""Triage proposal-to-task human approval, replay, and thread evidence resolution (P22-T25).

Wires ``proposal:planner_task:{thread_id}`` emitted by ``triage.build_thread_proposals``
to ``task_service.create`` behind explicit human approval using the same
``BusinessCommand`` + ``TaskDecision`` + ``TaskDecisionLink`` approval and idempotent
replay boundary established by P22-T15.

Invariants:
- Triage proposes; a human explicitly approves before any canonical ``Task`` is created.
- Importance (task ``priority in (high, critical)``) and thread urgency (triage category)
  stay distinct: the only bridge is copying the proposal's priority at approval time.
- Re-approving the same thread proposal is idempotent: one canonical ``Task``, one
  ``BusinessCommand``, one ``TaskDecision``, and one ``TaskDecisionLink``.
- Message bodies are never persisted or indexed (D3/D11); the task stores only the
  stable ``communication_thread:{thread_id}`` citation and evidence link.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError

from app.core.access_catalog import workspace_grants
from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import BusinessCommand, Contact, WorkspaceConnection
from app.models.communications.message import MessageThread
from app.models.planner import Task, TaskDecision, TaskDecisionLink
from app.services.commands.registry import canonical_payload_hash
from app.services.communications.inbox import (
    CHANNEL_BADGES,
    InboxItemUnavailable,
    require_message_permission,
    vk_inbox_visibility,
)
from app.services.communications.triage import (
    PROPOSAL_PLANNER_TASK,
    _is_connection_revoked,
    sanitize_untrusted_text,
    triage_thread,
)
from app.services.contacts.audience import workspace_contact_predicate
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerUnavailable
from app.types import ActionType

UTC = timezone.utc
TRIAGE_TASK_CAPABILITY = "triage.create_task.v1"
VALID_PRIORITIES: frozenset[str] = frozenset({"low", "medium", "high", "critical"})


class TriageTaskError(ValueError):
    """Validation error for triage-to-task proposal approval."""


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _valid_zone(timezone_name: str | None) -> ZoneInfo:
    if isinstance(timezone_name, str) and timezone_name.strip():
        try:
            return ZoneInfo(timezone_name.strip())
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo("Europe/Moscow")


def _require_tenant() -> int:
    if is_bypass():
        raise PermissionError("Tenant scope required")
    tid = current_tenant_id()
    if not _positive_int(tid):
        raise PermissionError("Tenant scope required")
    return int(tid)


def triage_task_idempotency_key(tenant_id: int, thread_id: int) -> str:
    """Stable idempotency key for approving ``proposal:planner_task:{thread_id}``."""
    return f"triage_task:{tenant_id}:thread:{thread_id}"


def _parse_optional_due_date(raw: date | str | None) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise TriageTaskError("invalid_due_date") from exc
    raise TriageTaskError("invalid_due_date")


class TriageTaskService:
    """Orchestrates human approval of ``proposal:planner_task:{thread_id}`` into canonical tasks."""

    async def approve_proposal(
        self,
        session,
        *,
        thread_id: int,
        proposal_id: str | None = None,
        title: str | None = None,
        priority: str | None = None,
        due_date: date | str | None = None,
        timezone_name: str = "Europe/Moscow",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Approve a thread's ``proposal:planner_task:{thread_id}`` into one canonical Task.

        Reuses P22-T15's ``BusinessCommand`` + ``TaskDecision`` + ``TaskDecisionLink``
        idempotency boundary: re-approving returns the existing canonical task without
        creating duplicates.
        """
        tenant_id = _require_tenant()
        require_message_permission(ActionType.VIEW)
        identity = await task_service._actor(session, ActionType.CREATE)
        actor_id = identity[1]
        if not _positive_int(thread_id):
            raise InboxItemUnavailable("Thread unavailable")

        expected_proposal_id = f"proposal:planner_task:{thread_id}"
        if proposal_id is not None and proposal_id.strip() and proposal_id.strip() != expected_proposal_id:
            raise TriageTaskError("invalid_proposal_id")

        current_now = _utc_now(now)
        # Validate thread existence, tenant scope, and live connection availability via triage_thread.
        triage_result = await triage_thread(session, thread_id)

        thread_row = await session.scalar(
            select(MessageThread).where(
                MessageThread.tenant_id == tenant_id,
                vk_inbox_visibility(MessageThread, tenant_id),
                MessageThread.id == thread_id,
            )
        )
        if thread_row is None:
            raise InboxItemUnavailable("Thread unavailable")

        idem_key = triage_task_idempotency_key(tenant_id, thread_id)
        existing = await session.scalar(
            select(BusinessCommand)
            .where(
                BusinessCommand.tenant_id == tenant_id,
                BusinessCommand.capability == TRIAGE_TASK_CAPABILITY,
                BusinessCommand.idempotency_key == idem_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        citation_ref = f"communication_thread:{thread_id}"
        citation_url = f"/communications?thread_id={thread_id}"

        async def _replay_succeeded(command: BusinessCommand) -> dict[str, Any]:
            # A succeeded triage BusinessCommand is terminal and immutable: never mutate it
            # or attach a second TaskDecisionLink. If its task was soft-deleted, refuse cleanly.
            summary = command.outcome_summary if isinstance(command.outcome_summary, dict) else {}
            if not _positive_int(summary.get("task_id")):
                raise TriageTaskError("triage_task_deleted")
            existing_task = await session.scalar(
                select(Task).where(
                    Task.tenant_id == tenant_id,
                    Task.id == summary["task_id"],
                )
            )
            if existing_task is None or existing_task.deleted_at is not None:
                raise TriageTaskError("triage_task_deleted")
            (projected_task,) = await task_service.project_for_actor([existing_task], session, identity)
            return {
                "task": projected_task,
                "task_id": existing_task.id,
                "command_id": command.id,
                "proposal_id": expected_proposal_id,
                "thread_id": thread_id,
                "priority": existing_task.priority,
                "citation_ref": citation_ref,
                "citation_url": citation_url,
                "created": False,
                "idempotent_replay": True,
            }

        if existing is not None and existing.state == "succeeded":
            return await _replay_succeeded(existing)

        proposals = triage_result.get("proposals") if isinstance(triage_result, dict) else []
        planner_proposal = next(
            (
                prop
                for prop in (proposals or ())
                if isinstance(prop, dict)
                and (prop.get("proposal_id") == expected_proposal_id or prop.get("kind") == PROPOSAL_PLANNER_TASK)
            ),
            None,
        )
        prop_fields = planner_proposal.get("fields", {}) if isinstance(planner_proposal, dict) else {}

        default_title = str(prop_fields.get("title") or f"Обработать диалог #{thread_id}")
        safe_title = sanitize_untrusted_text(title or default_title, max_length=240)
        if not safe_title:
            raise TriageTaskError("task_title_required")

        proposed_priority = (
            str(prop_fields.get("priority") or triage_result.get("recommended_priority") or "medium").strip().lower()
        )
        if proposed_priority not in VALID_PRIORITIES:
            proposed_priority = "medium"

        if priority is not None and str(priority).strip():
            norm_priority = str(priority).strip().lower()
            if norm_priority not in VALID_PRIORITIES:
                raise TriageTaskError("invalid_priority")
            resolved_priority = norm_priority
        else:
            resolved_priority = proposed_priority

        resolved_due_date = _parse_optional_due_date(due_date)
        contact_id = thread_row.contact_id if _positive_int(getattr(thread_row, "contact_id", None)) else None
        channel = str(getattr(thread_row, "channel", None) or triage_result.get("channel") or "email")
        connection_id = (
            int(thread_row.connection_id) if _positive_int(getattr(thread_row, "connection_id", None)) else None
        )
        category = str(triage_result.get("category") or "uncertain")

        payload = {
            "proposal_id": expected_proposal_id,
            "source_kind": "thread",
            "thread_id": thread_id,
            "connection_id": connection_id,
            "contact_id": contact_id,
            "channel": channel,
            "triage_category": category,
            "priority": resolved_priority,
            "citation_ref": citation_ref,
            "citation_url": citation_url,
            "persisted_body_cache": False,
            "indexed_body": False,
        }
        target_refs = [citation_ref]
        payload_hash = canonical_payload_hash(TRIAGE_TASK_CAPABILITY, target_refs, payload)

        # Reserve the idempotency slot BEFORE creating the Task so concurrent double-approve
        # resolves into clean idempotent replay instead of creating an orphan Task or raising
        # an unhandled IntegrityError on uq_business_commands_idempotency.
        if existing is None:
            candidate = BusinessCommand(
                tenant_id=tenant_id,
                capability=TRIAGE_TASK_CAPABILITY,
                capability_version=1,
                approval_policy="per_item",
                actor_user_id=actor_id,
                connection_id=connection_id,
                idempotency_key=idem_key,
                target_refs=target_refs,
                payload=payload,
                payload_hash=payload_hash,
                preview_snapshot={
                    "proposal_id": expected_proposal_id,
                    "citation_ref": citation_ref,
                    "approved_at": current_now.isoformat(),
                },
                state="claimed",
                approved_user_id=actor_id,
                approved_payload_hash=payload_hash,
                approved_at=current_now,
                claimed_at=current_now,
            )
            try:
                async with session.begin_nested():
                    session.add(candidate)
                    await session.flush()
                existing = candidate
            except IntegrityError:
                existing = await session.scalar(
                    select(BusinessCommand)
                    .where(
                        BusinessCommand.tenant_id == tenant_id,
                        BusinessCommand.capability == TRIAGE_TASK_CAPABILITY,
                        BusinessCommand.idempotency_key == idem_key,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if existing is None:
                    raise
                if existing.state == "succeeded":
                    return await _replay_succeeded(existing)
                raise TriageTaskError("approval_in_progress")
        else:
            existing.payload = payload
            existing.payload_hash = payload_hash
            existing.state = "claimed"
            existing.approved_user_id = actor_id
            existing.approved_payload_hash = payload_hash
            existing.approved_at = current_now
            existing.claimed_at = current_now
            await session.flush()

        # Keep message bodies out of the canonical task (D3/D11); store only the citation link.
        description = f"Источник диалога: {citation_ref}\n\n{citation_url}"
        tags = ["triage"]
        if channel:
            tags.append(f"channel:{channel}")

        created_out = await task_service.create(
            CreateTask(
                title=safe_title,
                description=description,
                due_date=resolved_due_date,
                timezone=_valid_zone(timezone_name).key,
                priority=resolved_priority,
                category="triage",
                tags=tags,
                contact_id=contact_id,
                visibility="private",
            ),
            session=session,
        )
        task_row = await session.get(Task, created_out.id)
        if task_row is None:
            raise PlannerUnavailable("task_unavailable")

        existing.state = "succeeded"
        existing.executed_at = current_now
        await session.flush()

        decision = TaskDecision(
            tenant_id=tenant_id,
            task_id=task_row.id,
            task_version=task_row.version,
            reviewer_id=actor_id,
            expires_at=current_now + timedelta(hours=24),
            reason=f"triage:{citation_ref}",
            outcome="accepted",
            outcome_reason="human_approved_triage_task",
            decided_at=current_now,
        )
        session.add(decision)
        session.add(
            TaskDecisionLink(
                tenant_id=tenant_id,
                task_id=task_row.id,
                source="command",
                source_id=existing.id,
            )
        )
        await session.flush()

        existing.outcome_summary = {
            "decision": "accepted",
            "proposal_id": expected_proposal_id,
            "task_id": task_row.id,
            "decision_id": decision.id,
            "thread_id": thread_id,
            "citation_ref": citation_ref,
            "citation_url": citation_url,
        }
        await session.flush()

        return {
            "task": created_out,
            "task_id": task_row.id,
            "command_id": existing.id,
            "decision_id": decision.id,
            "proposal_id": expected_proposal_id,
            "thread_id": thread_id,
            "priority": task_row.priority,
            "citation_ref": citation_ref,
            "citation_url": citation_url,
            "created": True,
            "idempotent_replay": False,
        }

    async def _command_for_task(
        self,
        session,
        *,
        tenant_id: int,
        task_id: int,
    ) -> BusinessCommand | None:
        """Return the originating triage BusinessCommand for ``task_id``.

        Invariant: terminal ``succeeded`` commands are immutable and never spawn a second
        ``TaskDecisionLink``, so a triage-created ``Task`` has a 1:1 link to its originating
        ``TRIAGE_TASK_CAPABILITY`` command (``id.asc()`` is deterministic if legacy links exist).
        """
        return await session.scalar(
            select(BusinessCommand)
            .join(
                TaskDecisionLink,
                and_(
                    TaskDecisionLink.tenant_id == BusinessCommand.tenant_id,
                    TaskDecisionLink.source == "command",
                    TaskDecisionLink.source_id == BusinessCommand.id,
                ),
            )
            .where(
                TaskDecisionLink.tenant_id == tenant_id,
                TaskDecisionLink.task_id == task_id,
                BusinessCommand.capability == TRIAGE_TASK_CAPABILITY,
            )
            .order_by(BusinessCommand.id.asc())
            .limit(1)
        )

    async def resolve_evidence(
        self,
        session,
        task_id: int,
        *,
        identity: tuple[int, int, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve live-permission-checked thread evidence for a triage-created canonical Task."""
        tenant_id = _require_tenant()
        if identity is None:
            identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        command = await self._command_for_task(session, tenant_id=tenant_id, task_id=row.id)
        if command is None:
            return {"is_commitment": False, "is_triage_task": False}

        payload = command.payload if isinstance(command.payload, dict) else {}
        thread_id = payload.get("thread_id")
        channel = str(payload.get("channel") or "email")
        badge = CHANNEL_BADGES.get(channel, {"code": channel, "label": channel.upper(), "badge_class": "badge-default"})
        citation_ref = str(payload.get("citation_ref") or f"communication_thread:{thread_id}")

        can_view_contact = ("contact", ActionType.VIEW) in workspace_grants(identity[2]) and has_permission(
            get_current_user(), "contact", ActionType.VIEW
        )
        counterparty = None
        if can_view_contact:
            contact_id = row.contact_id or payload.get("contact_id")
            if _positive_int(contact_id):
                contact = await session.scalar(
                    select(Contact).where(
                        Contact.tenant_id == tenant_id, Contact.id == contact_id, workspace_contact_predicate()
                    )
                )
                if contact is not None:
                    counterparty = contact.display_name_encrypted

        citation_status = "source_unavailable"
        citation_href: str | None = None
        refusal_reason: str | None = None
        unavailable_reason: str | None = None

        has_msg_perm = ("unifiedmessage", ActionType.VIEW) in workspace_grants(identity[2]) and has_permission(
            get_current_user(), "comms.message", ActionType.VIEW
        )
        if not has_msg_perm:
            citation_status = "permission_denied"
            refusal_reason = "Нет прав на просмотр исходного диалога в переписке."
        elif _positive_int(thread_id):
            thread = await session.scalar(
                select(MessageThread).where(
                    MessageThread.tenant_id == tenant_id,
                    vk_inbox_visibility(MessageThread, tenant_id),
                    MessageThread.id == thread_id,
                )
            )
            conn = (
                await session.scalar(
                    select(WorkspaceConnection).where(
                        WorkspaceConnection.tenant_id == tenant_id,
                        WorkspaceConnection.id == thread.connection_id,
                    )
                )
                if (thread is not None and _positive_int(getattr(thread, "connection_id", None)))
                else None
            )
            if thread is None:
                unavailable_reason = "Исходный диалог удалён или недоступен."
            elif _positive_int(getattr(thread, "connection_id", None)) and (
                conn is None or _is_connection_revoked(conn, thread)
            ):
                unavailable_reason = "Подключение канала переписки отключено или отозвано."
            else:
                citation_status = "available"
                citation_href = f"/communications?thread_id={thread.id}"
        else:
            unavailable_reason = "Ссылка на исходный диалог недоступна."

        return {
            "is_commitment": False,
            "is_triage_task": True,
            "command_id": command.id,
            "proposal_id": payload.get("proposal_id"),
            "thread_id": thread_id,
            "channel": channel,
            "channel_label": badge["label"],
            "counterparty": counterparty,
            "triage_category": payload.get("triage_category"),
            "citation_ref": citation_ref,
            "citation_status": citation_status,
            "citation_href": citation_href,
            "refusal_reason": refusal_reason,
            "unavailable_reason": unavailable_reason,
        }


triage_task_service = TriageTaskService()
