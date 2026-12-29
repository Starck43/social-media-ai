"""Commitment-to-task proposal, human approval, citation, and reminder workflow (P22-T15).

A commitment found in a ``MessageThread`` message, an email, a document, or a legacy
``KnowledgeSnippet(context_type='followup')`` becomes a canonical ``Task`` with a due
date, resolved contact, and stable source citation — never a second commitments table.

Invariants:
- Human approval is mandatory; proposals never auto-create tasks or auto-send replies.
- Imprecise phrasing (reusing ``followups.detect_imprecise_date``) marks the proposal
  ``requires_confirmation`` and can never reach a task due date without an explicit
  human date choice.
- Re-approving the same source commitment is idempotent: one canonical task and one
  reminder per due window.
- Rejecting / dismissing records the decision, creates nothing, and prevents
  resurrection on subsequent syncs.
- Source message bodies stay in the source system; the task and command store only a
  stable citation. Opening the citation re-checks live source permissions and degrades
  cleanly to an explicit unavailable state when the source is deleted or revoked.
- Reminders use ``NotificationDelivery`` with default quiet hours (21:00-08:00) that
  reschedule instead of dropping, one bounded +24h escalation attempt (not a duplicate
  commitment), and honest gap reporting when the configured channel is unavailable.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import String, and_, cast, select

from app.core.access_catalog import workspace_grants
from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import (
    BusinessCommand,
    Contact,
    Notification,
    NotificationDelivery,
    NotificationPreference,
    NotificationReceipt,
    WorkspaceConnection,
)
from app.models.communications.message import MessageThread, UnifiedMessage
from app.models.planner import Task, TaskDecision, TaskDecisionLink
from app.services.commands.registry import canonical_payload_hash
from app.services.communications.followups import (
    DEFAULT_QUIET_END,
    DEFAULT_QUIET_START,
    STATUS_COMPLETED,
    STATUS_CONFIRMED,
    STATUS_DISMISSED,
    STATUS_LABELS,
    STATUS_PENDING,
    STATUS_REQUIRES_CONFIRMATION,
    STATUS_SNOOZED,
    adjust_for_quiet_hours,
    detect_imprecise_date,
    followup_evidence_url,
)
from app.services.communications.inbox import CHANNEL_BADGES, require_message_permission, vk_inbox_visibility
from app.services.communications.triage import (
    _is_connection_revoked,
    detect_prompt_injection,
    materialize_triage_reply_draft,
    sanitize_untrusted_text,
)
from app.services.contacts.audience import workspace_contact_predicate
from app.services.notifications.preferences import from_row as preference_payload
from app.services.notifications.preferences import validate as validate_preferences
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.contracts import TaskReschedule
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.types import ActionType, NotificationType

UTC = timezone.utc

COMMITMENT_CAPABILITY = "commitment.create_task.v1"
COMMITMENT_NOTIFICATION_TYPE = "commitment_reminder"
_IN_COMMITMENT_SNOOZE: ContextVar[bool] = ContextVar("_in_commitment_snooze", default=False)
SOURCE_KINDS: tuple[str, ...] = ("message", "document", "followup_snippet")
REMINDER_CHANNELS: tuple[str, ...] = ("telegram", "inbox", "email", "vk", "max")
DEFAULT_ESCALATION_HOURS = 24
DEFAULT_ESCALATION_POLICY = "Повтор через 24 ч"
DEFAULT_ALL_DAY_REMINDER_HOUR = 9

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?$")


class CommitmentError(ValueError):
    """Base validation or workflow refusal for commitment proposals."""


class CommitmentDateConfirmationRequired(CommitmentError):
    """Raised when an imprecise or missing date is submitted without explicit human choice."""


class CommitmentDismissedError(CommitmentError):
    """Raised when attempting to resurrect or re-approve a previously dismissed commitment."""


class CommitmentSourceUnavailable(LookupError):
    """Raised when the referenced source message, thread, document, or channel is unavailable."""


class CommitmentPermissionDenied(PermissionError):
    """Raised when the actor lacks live permission for the source or task action."""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("aware_datetime_required")
    return now.astimezone(UTC)


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _valid_zone(timezone_name: str | None) -> ZoneInfo:
    name = (timezone_name or "UTC").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise CommitmentError("invalid_timezone") from None


def _require_tenant() -> int:
    tenant_id = current_tenant_id()
    if is_bypass() or type(tenant_id) is not int or tenant_id <= 0:
        raise CommitmentPermissionDenied("commitment_workspace_required")
    return tenant_id


def commitment_idempotency_key(source_kind: str, source_id: int) -> str:
    if source_kind not in SOURCE_KINDS or not _positive_int(source_id):
        raise CommitmentError("invalid_commitment_source")
    return f"commitment:{source_kind}:{source_id}"


def commitment_citation_ref(source_kind: str, source_id: int, *, thread_id: int | None = None) -> str:
    if source_kind == "message":
        if _positive_int(thread_id):
            return f"communication_thread:{thread_id}:message:{source_id}"
        return f"communication_message:{source_id}"
    if source_kind == "document":
        return f"document:{source_id}"
    if source_kind == "followup_snippet":
        return f"followup_snippet:{source_id}"
    raise CommitmentError("invalid_commitment_source")


def parse_explicit_due(
    due_text: str | None = None,
    *,
    due_at: datetime | None = None,
    due_date: date | None = None,
    timezone_name: str = "UTC",
    commitment_text: str = "",
) -> tuple[datetime | None, date | None, bool]:
    """Resolve concrete human due date/time or mark imprecise phrasing as requiring confirmation.

    Returns ``(due_at_utc, due_date, requires_confirmation)``.
    Imprecise phrasing from ``followups.detect_imprecise_date`` NEVER becomes a due date.
    """
    zone = _valid_zone(timezone_name)
    if due_at is not None and due_date is not None:
        raise CommitmentError("ambiguous_due_fields")
    if due_at is not None:
        if due_at.tzinfo is None or due_at.utcoffset() is None:
            raise CommitmentError("aware_due_at_required")
        return due_at.astimezone(UTC), None, False
    if due_date is not None:
        if isinstance(due_date, datetime):
            raise CommitmentError("invalid_due_date")
        return None, due_date, False

    raw = (due_text or "").strip()
    if raw:
        if detect_imprecise_date(raw):
            return None, None, True
        if _DATE_RE.fullmatch(raw):
            try:
                return None, date.fromisoformat(raw), False
            except ValueError:
                return None, None, True
        if _DATETIME_RE.fullmatch(raw):
            try:
                parsed = datetime.fromisoformat(raw.replace(" ", "T"))
            except ValueError:
                return None, None, True
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                parsed = parsed.replace(tzinfo=zone)
            return parsed.astimezone(UTC), None, False
        return None, None, True

    if commitment_text and detect_imprecise_date(commitment_text):
        return None, None, True
    return None, None, True


def compute_commitment_reminder_schedule(
    due_at: datetime | None,
    due_date: date | None,
    timezone_name: str = "UTC",
    *,
    quiet_enabled: bool = True,
    start_hour: int = DEFAULT_QUIET_START,
    start_minute: int = 0,
    end_hour: int = DEFAULT_QUIET_END,
    end_minute: int = 0,
    escalation_hours: int = DEFAULT_ESCALATION_HOURS,
) -> dict[str, Any]:
    """Compute initial and +24h escalation reminder instants with quiet-hours rescheduling."""
    zone = _valid_zone(timezone_name)
    if due_at is not None:
        if due_at.tzinfo is None or due_at.utcoffset() is None:
            raise CommitmentError("aware_due_at_required")
        target_local = due_at.astimezone(zone)
        due_window_key = target_local.astimezone(UTC).strftime("%Y%m%dT%H%MZ")
    elif due_date is not None:
        target_local = datetime.combine(due_date, time(DEFAULT_ALL_DAY_REMINDER_HOUR, 0), tzinfo=zone)
        due_window_key = due_date.isoformat()
    else:
        raise CommitmentDateConfirmationRequired("due_date_required_for_reminder")

    if quiet_enabled:
        adjusted_local = adjust_for_quiet_hours(
            target_local,
            start_hour=start_hour,
            end_hour=end_hour,
            start_minute=start_minute,
            end_minute=end_minute,
        )
    else:
        adjusted_local = target_local

    target_utc = target_local.astimezone(UTC)
    scheduled_utc = max(adjusted_local.astimezone(UTC), target_utc)
    rescheduled = scheduled_utc != target_utc

    esc_target_local = (scheduled_utc + timedelta(hours=escalation_hours)).astimezone(zone)
    if quiet_enabled:
        esc_adjusted_local = adjust_for_quiet_hours(
            esc_target_local,
            start_hour=start_hour,
            end_hour=end_hour,
            start_minute=start_minute,
            end_minute=end_minute,
        )
    else:
        esc_adjusted_local = esc_target_local
    esc_target_utc = esc_target_local.astimezone(UTC)
    esc_scheduled_utc = max(esc_adjusted_local.astimezone(UTC), esc_target_utc)

    return {
        "timezone": zone.key,
        "due_window_key": due_window_key,
        "target_utc": target_utc,
        "scheduled_utc": scheduled_utc,
        "rescheduled_for_quiet_hours": rescheduled,
        "quiet_hours_window": f"{start_hour:02d}:{start_minute:02d}–{end_hour:02d}:{end_minute:02d}",
        "escalation_hours": escalation_hours,
        "escalation_target_utc": esc_target_utc,
        "escalation_scheduled_utc": esc_scheduled_utc,
        "escalation_rescheduled_for_quiet_hours": esc_scheduled_utc != esc_target_utc,
    }


def build_commitment_proposal(
    *,
    source_kind: str,
    source_id: int,
    commitment_text: str,
    counterparty: str | None = None,
    contact_id: int | None = None,
    channel: str = "email",
    thread_id: int | None = None,
    connection_id: int | None = None,
    original_id: str | None = None,
    boundary: str = "cloud",
    proposed_due_text: str | None = None,
    due_at: datetime | None = None,
    due_date: date | None = None,
    timezone_name: str = "UTC",
    escalation_policy: str = DEFAULT_ESCALATION_POLICY,
) -> dict[str, Any]:
    """Build a non-executing commitment proposal with stable citation and imprecise-date guard."""
    idem_key = commitment_idempotency_key(source_kind, source_id)
    citation_ref = commitment_citation_ref(source_kind, source_id, thread_id=thread_id)
    safe_text = sanitize_untrusted_text(commitment_text, max_length=240)
    if not safe_text:
        raise CommitmentError("commitment_text_required")
    injected, _patterns = detect_prompt_injection(commitment_text)
    safe_counterparty = sanitize_untrusted_text(counterparty, max_length=120) if counterparty else ""
    parsed_due_at, parsed_due_date, requires_confirmation = parse_explicit_due(
        proposed_due_text,
        due_at=due_at,
        due_date=due_date,
        timezone_name=timezone_name,
        commitment_text=commitment_text,
    )
    if injected:
        requires_confirmation = True
        parsed_due_at = None
        parsed_due_date = None

    state = STATUS_REQUIRES_CONFIRMATION if requires_confirmation else STATUS_PENDING
    badge = CHANNEL_BADGES.get(channel, {"code": channel, "label": channel.upper(), "badge_class": "badge-default"})
    if source_kind == "message" and _positive_int(thread_id):
        citation_href = f"/web/communications?tab=inbox&thread_id={thread_id}"
    elif source_kind == "document":
        citation_href = f"/web/documents/manage/{source_id}?boundary={boundary}"
    elif source_kind == "followup_snippet":
        citation_href = followup_evidence_url(boundary, source_id)
    else:
        citation_href = None

    return {
        "idempotency_key": idem_key,
        "source_kind": source_kind,
        "source_id": source_id,
        "thread_id": thread_id if _positive_int(thread_id) else None,
        "connection_id": connection_id if _positive_int(connection_id) else None,
        "original_id": (original_id or "")[:255] or None,
        "boundary": boundary,
        "channel": channel,
        "channel_label": badge["label"],
        "contact_id": contact_id if _positive_int(contact_id) else None,
        "counterparty": safe_counterparty or None,
        "commitment_text": safe_text,
        "citation_ref": citation_ref,
        "citation_href": citation_href,
        "proposed_due_text": sanitize_untrusted_text(proposed_due_text, max_length=120) if proposed_due_text else "",
        "due_at": parsed_due_at.isoformat() if parsed_due_at is not None else None,
        "due_date": parsed_due_date.isoformat() if parsed_due_date is not None else None,
        "timezone": _valid_zone(timezone_name).key,
        "requires_confirmation": requires_confirmation,
        "prompt_injection_detected": injected,
        "state": state,
        "state_label": STATUS_LABELS[state],
        "escalation_policy": escalation_policy,
        "quiet_hours_window": f"{DEFAULT_QUIET_START:02d}:00–{DEFAULT_QUIET_END:02d}:00",
        "auto_created": False,
        "human_approval_required": True,
    }


def commitment_state_from_records(
    *,
    task_status: str | None = None,
    command_state: str | None = None,
    outcome_summary: dict[str, Any] | None = None,
    requires_confirmation: bool = False,
) -> tuple[str, str]:
    """Map canonical task status and decision/command state onto unified follow-up states."""
    summary = outcome_summary if isinstance(outcome_summary, dict) else {}
    if task_status == "done":
        return STATUS_COMPLETED, STATUS_LABELS[STATUS_COMPLETED]
    if task_status == "cancelled" or command_state == "cancelled" or summary.get("decision") == "dismissed":
        return STATUS_DISMISSED, STATUS_LABELS[STATUS_DISMISSED]
    if summary.get("commitment_state") == STATUS_SNOOZED:
        return STATUS_SNOOZED, STATUS_LABELS[STATUS_SNOOZED]
    if task_status in {"todo", "in_progress"} or command_state == "succeeded":
        return STATUS_CONFIRMED, STATUS_LABELS[STATUS_CONFIRMED]
    if requires_confirmation:
        return STATUS_REQUIRES_CONFIRMATION, STATUS_LABELS[STATUS_REQUIRES_CONFIRMATION]
    return STATUS_PENDING, STATUS_LABELS[STATUS_PENDING]


def _commitment_dedup_key(task_id: int, due_window_key: str, attempt: int) -> str:
    return f"commitment-reminder:{task_id}:{due_window_key}:attempt:{attempt}"


async def _user_quiet_policy(session, user_id: int) -> tuple[bool, int, int, int, int]:
    """Return ``(quiet_enabled, start_h, start_m, end_h, end_m)``; default 21:00-08:00."""
    row = await session.get(NotificationPreference, user_id)
    if row is None:
        return True, DEFAULT_QUIET_START, 0, DEFAULT_QUIET_END, 0
    prefs = validate_preferences(preference_payload(row))
    if prefs is None:
        return True, DEFAULT_QUIET_START, 0, DEFAULT_QUIET_END, 0
    if not prefs["quiet"]:
        return False, DEFAULT_QUIET_START, 0, DEFAULT_QUIET_END, 0
    start_h, start_m = map(int, prefs["start"].split(":"))
    end_h, end_m = map(int, prefs["end"].split(":"))
    return True, start_h, start_m, end_h, end_m


def _channel_delivery_status(channel: str) -> tuple[str, str | None, str]:
    """Classify reminder channel state and honest gap notice."""
    if channel == "inbox":
        return "inbox_only", None, "Напоминание запланировано во входящих уведомлениях."
    if channel == "telegram":
        return "pending", None, "Напоминание запланировано в Telegram."
    if channel == "email":
        return (
            "blocked",
            "email_channel_unavailable",
            "Канал email не активирован (клиентский SMTP отключён по умолчанию); напоминание доступно в уведомлениях.",
        )
    return (
        "blocked",
        "channel_not_implemented",
        f"Внешний канал {channel} недоступен; напоминание сохранено во входящих уведомлениях.",
    )


def approved_commitment_commands():
    """Bind the T15 approval receipt to its exact tenant, task, decision and command."""
    summary = BusinessCommand.outcome_summary
    return (
        select(BusinessCommand)
        .join(
            TaskDecisionLink,
            and_(
                TaskDecisionLink.tenant_id == BusinessCommand.tenant_id,
                TaskDecisionLink.source == "command",
                TaskDecisionLink.source_id == BusinessCommand.id,
            ),
        )
        .join(
            TaskDecision,
            and_(
                TaskDecision.tenant_id == TaskDecisionLink.tenant_id,
                TaskDecision.task_id == TaskDecisionLink.task_id,
                cast(TaskDecision.id, String) == summary["decision_id"].as_string(),
            ),
        )
        .where(
            BusinessCommand.capability == COMMITMENT_CAPABILITY,
            BusinessCommand.state == "succeeded",
            BusinessCommand.approved_payload_hash == BusinessCommand.payload_hash,
            BusinessCommand.approved_user_id == TaskDecision.reviewer_id,
            summary["decision"].as_string() == "accepted",
            summary["task_id"].as_string() == cast(TaskDecisionLink.task_id, String),
            TaskDecision.outcome == "accepted",
        )
    )


class CommitmentService:
    """Service orchestrating commitment proposals, approvals, citations, reminders, and replies."""

    async def _load_source_for_proposal(
        self,
        session,
        *,
        tenant_id: int,
        source_kind: str,
        source_id: int,
        thread_id: int | None = None,
        boundary: str = "cloud",
    ) -> dict[str, Any]:
        if source_kind == "message":
            require_message_permission(ActionType.VIEW)
            msg = await session.scalar(
                select(UnifiedMessage).where(
                    UnifiedMessage.tenant_id == tenant_id,
                    vk_inbox_visibility(UnifiedMessage, tenant_id),
                    UnifiedMessage.id == source_id,
                )
            )
            if msg is None or msg.is_hidden or msg.is_unavailable:
                raise CommitmentSourceUnavailable("source_message_unavailable")
            resolved_thread_id = thread_id if _positive_int(thread_id) else msg.thread_id
            if not _positive_int(resolved_thread_id) or (
                msg.thread_id is not None and msg.thread_id != resolved_thread_id
            ):
                raise CommitmentSourceUnavailable("source_thread_unavailable")
            thread = await session.scalar(
                select(MessageThread).where(
                    MessageThread.tenant_id == tenant_id,
                    vk_inbox_visibility(MessageThread, tenant_id),
                    MessageThread.id == resolved_thread_id,
                )
            )
            if thread is None:
                raise CommitmentSourceUnavailable("source_thread_unavailable")
            conn = await session.scalar(
                select(WorkspaceConnection).where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.id == msg.connection_id,
                )
            )
            if conn is None or _is_connection_revoked(conn, thread):
                raise CommitmentSourceUnavailable("source_channel_revoked")
            contact_id = msg.contact_id or thread.contact_id
            counterparty = None
            if _positive_int(contact_id) and has_permission(get_current_user(), "contact", ActionType.VIEW):
                contact = await session.scalar(
                    select(Contact).where(
                        Contact.tenant_id == tenant_id, Contact.id == contact_id, workspace_contact_predicate()
                    )
                )
                if contact is not None:
                    counterparty = contact.display_name_encrypted
            subject = msg.subject_encrypted or thread.subject_encrypted or f"Диалог #{thread.id}"
            return {
                "source_kind": "message",
                "source_id": int(msg.id),
                "thread_id": int(thread.id),
                "connection_id": int(msg.connection_id),
                "original_id": msg.original_id,
                "channel": msg.channel or thread.channel or "email",
                "contact_id": int(contact_id) if _positive_int(contact_id) else None,
                "counterparty": counterparty,
                "default_text": sanitize_untrusted_text(subject, max_length=200),
                "boundary": boundary,
            }

        if source_kind == "document":
            from app.services.knowledge.documents import DocumentUnavailable, document_service

            try:
                doc = await document_service.get(source_id, boundary=boundary, session=session)
            except PermissionError:
                raise CommitmentPermissionDenied("source_document_denied") from None
            except DocumentUnavailable:
                raise CommitmentSourceUnavailable("source_document_unavailable") from None
            return {
                "source_kind": "document",
                "source_id": int(doc.id),
                "thread_id": None,
                "connection_id": None,
                "original_id": f"doc:{doc.id}",
                "channel": "document",
                "contact_id": None,
                "counterparty": None,
                "default_text": sanitize_untrusted_text(
                    getattr(doc, "title", "") or f"Документ #{doc.id}", max_length=200
                ),
                "boundary": getattr(doc, "data_boundary", boundary) or boundary,
            }

        if source_kind == "followup_snippet":
            from app.models.knowledge import KnowledgeSnippet

            if not has_permission(get_current_user(), "comms.message", ActionType.VIEW) and not has_permission(
                get_current_user(), "plannertask", ActionType.VIEW
            ):
                raise CommitmentPermissionDenied("source_snippet_denied")
            snippet = await session.scalar(
                KnowledgeSnippet.objects.visible(boundary, context_type="followup", id=source_id)
                .filter(tenant_id=tenant_id)
                .to_select()
            )
            if snippet is None:
                raise CommitmentSourceUnavailable("source_snippet_unavailable")
            return {
                "source_kind": "followup_snippet",
                "source_id": int(snippet.id),
                "thread_id": None,
                "connection_id": None,
                "original_id": f"snippet:{snippet.id}",
                "channel": "followup",
                "contact_id": None,
                "counterparty": None,
                "default_text": sanitize_untrusted_text(
                    getattr(snippet, "title", "") or getattr(snippet, "excerpt", "") or f"Запись #{snippet.id}",
                    max_length=200,
                ),
                "boundary": getattr(snippet, "data_boundary", boundary) or boundary,
            }

        raise CommitmentError("invalid_commitment_source")

    async def _find_command(
        self,
        session,
        *,
        tenant_id: int,
        idempotency_key: str,
        lock: bool = False,
    ) -> BusinessCommand | None:
        query = (
            select(BusinessCommand)
            .where(
                BusinessCommand.tenant_id == tenant_id,
                BusinessCommand.capability == COMMITMENT_CAPABILITY,
                BusinessCommand.idempotency_key == idempotency_key,
            )
            .order_by(BusinessCommand.id.asc())
            .limit(1)
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await session.scalar(query)

    async def propose_from_source(
        self,
        session,
        *,
        source_kind: str,
        source_id: int,
        thread_id: int | None = None,
        boundary: str = "cloud",
        commitment_text: str | None = None,
        proposed_due_text: str | None = None,
        due_at: datetime | None = None,
        due_date: date | None = None,
        timezone_name: str = "UTC",
        counterparty: str | None = None,
        contact_id: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Create or inspect a non-executing commitment proposal; never resurrects dismissed items."""
        tenant_id = _require_tenant()
        identity = await task_service.action_actor(session, ActionType.CREATE)
        actor_id = identity[1]
        current_now = _utc_now(now)

        src = await self._load_source_for_proposal(
            session,
            tenant_id=tenant_id,
            source_kind=source_kind,
            source_id=source_id,
            thread_id=thread_id,
            boundary=boundary,
        )
        idem_key = commitment_idempotency_key(source_kind, source_id)
        existing = await self._find_command(session, tenant_id=tenant_id, idempotency_key=idem_key, lock=True)
        if existing is not None:
            summary = existing.outcome_summary if isinstance(existing.outcome_summary, dict) else {}
            if existing.state == "cancelled" or summary.get("decision") == "dismissed":
                return {
                    **(existing.payload or {}),
                    "command_id": existing.id,
                    "state": STATUS_DISMISSED,
                    "state_label": STATUS_LABELS[STATUS_DISMISSED],
                    "resurrected": False,
                    "task_id": None,
                }
            if existing.state == "succeeded" and _positive_int(summary.get("task_id")):
                task = await session.scalar(
                    select(Task).where(
                        Task.tenant_id == tenant_id,
                        Task.id == summary["task_id"],
                        Task.deleted_at.is_(None),
                    )
                )
                state, state_label = commitment_state_from_records(
                    task_status=task.status if task is not None else None,
                    command_state=existing.state,
                    outcome_summary=summary,
                )
                return {
                    **(existing.payload or {}),
                    "command_id": existing.id,
                    "state": state,
                    "state_label": state_label,
                    "task_id": summary["task_id"],
                    "already_confirmed": True,
                }

        proposal = build_commitment_proposal(
            source_kind=src["source_kind"],
            source_id=src["source_id"],
            commitment_text=commitment_text or src["default_text"],
            counterparty=counterparty or src["counterparty"],
            contact_id=contact_id if _positive_int(contact_id) else src["contact_id"],
            channel=src["channel"],
            thread_id=src["thread_id"],
            connection_id=src["connection_id"],
            original_id=src["original_id"],
            boundary=src["boundary"],
            proposed_due_text=proposed_due_text,
            due_at=due_at,
            due_date=due_date,
            timezone_name=timezone_name,
        )
        target_refs = [proposal["citation_ref"]]
        payload_hash = canonical_payload_hash(COMMITMENT_CAPABILITY, target_refs, proposal)

        if existing is None:
            existing = BusinessCommand(
                tenant_id=tenant_id,
                capability=COMMITMENT_CAPABILITY,
                capability_version=1,
                approval_policy="per_item",
                actor_user_id=actor_id,
                connection_id=src["connection_id"],
                idempotency_key=idem_key,
                target_refs=target_refs,
                payload=proposal,
                payload_hash=payload_hash,
                preview_snapshot={
                    "citation_ref": proposal["citation_ref"],
                    "state": proposal["state"],
                    "requires_confirmation": proposal["requires_confirmation"],
                    "previewed_at": current_now.isoformat(),
                },
                state="previewed",
            )
            session.add(existing)
            await session.flush()
        else:
            existing.payload = proposal
            existing.payload_hash = payload_hash
            existing.preview_snapshot = {
                "citation_ref": proposal["citation_ref"],
                "state": proposal["state"],
                "requires_confirmation": proposal["requires_confirmation"],
                "previewed_at": current_now.isoformat(),
            }
            existing.state = "previewed"
            await session.flush()

        return {**proposal, "command_id": existing.id, "task_id": None}

    async def schedule_commitment_reminder(
        self,
        session,
        *,
        tenant_id: int,
        task: Task,
        recipient_user_id: int,
        channel: str = "telegram",
        now: datetime | None = None,
        attempt: int = 1,
    ) -> dict[str, Any]:
        """Schedule one Notification + NotificationDelivery for a commitment task due window."""
        if channel not in REMINDER_CHANNELS:
            raise CommitmentError("invalid_reminder_channel")
        if attempt not in (1, 2):
            raise CommitmentError("invalid_reminder_attempt")
        current_now = _utc_now(now)
        quiet_enabled, start_h, start_m, end_h, end_m = await _user_quiet_policy(session, recipient_user_id)
        schedule = compute_commitment_reminder_schedule(
            task.due_at,
            task.due_date,
            task.timezone,
            quiet_enabled=quiet_enabled,
            start_hour=start_h,
            start_minute=start_m,
            end_hour=end_h,
            end_minute=end_m,
        )
        dedup_key = _commitment_dedup_key(task.id, schedule["due_window_key"], attempt)
        existing_event = await session.scalar(
            select(Notification).where(
                Notification.tenant_id == tenant_id,
                Notification.dedup_key == dedup_key,
            )
        )
        scheduled_at = schedule["scheduled_utc"] if attempt == 1 else schedule["escalation_scheduled_utc"]
        rescheduled = (
            schedule["rescheduled_for_quiet_hours"]
            if attempt == 1
            else schedule["escalation_rescheduled_for_quiet_hours"]
        )
        delivery_state, error_code, channel_note = _channel_delivery_status(channel)

        if existing_event is not None:
            existing_delivery = None
            if channel != "inbox":
                existing_delivery = await session.scalar(
                    select(NotificationDelivery).where(
                        NotificationDelivery.notification_id == existing_event.id,
                        NotificationDelivery.user_id == recipient_user_id,
                        NotificationDelivery.channel == channel,
                    )
                )
            return {
                "notification_id": existing_event.id,
                "delivery_id": existing_delivery.id if existing_delivery is not None else None,
                "attempt": attempt,
                "channel": channel,
                "delivery_state": existing_delivery.state if existing_delivery is not None else delivery_state,
                "error_code": existing_delivery.error_code if existing_delivery is not None else error_code,
                "channel_note": channel_note,
                "scheduled_at": (existing_delivery.next_attempt_at if existing_delivery is not None else scheduled_at),
                "rescheduled_for_quiet_hours": rescheduled,
                "due_window_key": schedule["due_window_key"],
                "reused": True,
            }

        prefix = "Повторное напоминание по договорённости (24 ч)." if attempt == 2 else "Напоминание по договорённости."
        message = f"{prefix} /web/tasks/{task.id}"
        if error_code is not None:
            message = f"{message} {channel_note}"

        event = await NotificationReceipt.objects.publish(
            session=session,
            recipient_user_ids=[recipient_user_id],
            title="Повтор по договорённости" if attempt == 2 else "Напоминание по договорённости",
            message=message,
            notification_type=NotificationType.SYSTEM_UPDATE,
            related_entity_type=COMMITMENT_NOTIFICATION_TYPE,
            related_entity_id=task.id,
            severity="warning" if (attempt == 2 or error_code is not None) else "info",
            dedup_key=dedup_key,
            expires_at=max(scheduled_at, current_now, datetime.now(UTC)) + timedelta(days=30),
        )
        delivery = None
        if channel != "inbox":
            delivery = NotificationDelivery(
                tenant_id=tenant_id,
                notification_id=event.id,
                user_id=recipient_user_id,
                channel=channel,
                state=delivery_state,
                next_attempt_at=scheduled_at,
                error_code=error_code,
            )
            session.add(delivery)
            await session.flush()

        return {
            "notification_id": event.id,
            "delivery_id": delivery.id if delivery is not None else None,
            "attempt": attempt,
            "channel": channel,
            "delivery_state": delivery_state,
            "error_code": error_code,
            "channel_note": channel_note,
            "scheduled_at": scheduled_at,
            "rescheduled_for_quiet_hours": rescheduled,
            "due_window_key": schedule["due_window_key"],
            "reused": False,
        }

    async def approve_proposal(
        self,
        session,
        *,
        source_kind: str,
        source_id: int,
        thread_id: int | None = None,
        boundary: str = "cloud",
        title: str | None = None,
        commitment_text: str | None = None,
        due_text: str | None = None,
        due_at: datetime | None = None,
        due_date: date | None = None,
        timezone_name: str = "UTC",
        reminder_channel: str = "telegram",
        priority: str = "medium",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Approve a commitment proposal into exactly one canonical Task + one reminder (idempotent)."""
        tenant_id = _require_tenant()
        identity = await task_service.action_actor(session, ActionType.CREATE)
        actor_id = identity[1]
        current_now = _utc_now(now)
        if reminder_channel not in REMINDER_CHANNELS:
            raise CommitmentError("invalid_reminder_channel")

        src = await self._load_source_for_proposal(
            session,
            tenant_id=tenant_id,
            source_kind=source_kind,
            source_id=source_id,
            thread_id=thread_id,
            boundary=boundary,
        )
        idem_key = commitment_idempotency_key(source_kind, source_id)
        existing = await self._find_command(session, tenant_id=tenant_id, idempotency_key=idem_key, lock=True)

        if existing is not None:
            summary = existing.outcome_summary if isinstance(existing.outcome_summary, dict) else {}
            if existing.state == "cancelled" or summary.get("decision") == "dismissed":
                raise CommitmentDismissedError("commitment_dismissed")
            if existing.state == "succeeded" and _positive_int(summary.get("task_id")):
                existing_task = await session.scalar(
                    select(Task).where(
                        Task.tenant_id == tenant_id,
                        Task.id == summary["task_id"],
                        Task.deleted_at.is_(None),
                    )
                )
                if existing_task is not None:
                    (projected_task,) = await task_service.project_for_actor([existing_task], session, identity)
                    existing_delivery = None
                    if _positive_int(summary.get("delivery_id")):
                        existing_delivery = await session.get(NotificationDelivery, summary["delivery_id"])
                    state, state_label = commitment_state_from_records(
                        task_status=existing_task.status,
                        command_state=existing.state,
                        outcome_summary=summary,
                    )
                    return {
                        "task": projected_task,
                        "task_id": existing_task.id,
                        "command_id": existing.id,
                        "created": False,
                        "idempotent_replay": True,
                        "state": state,
                        "state_label": state_label,
                        "reminder": {
                            "notification_id": summary.get("notification_id"),
                            "delivery_id": summary.get("delivery_id"),
                            "attempt": 1,
                            "channel": summary.get("reminder_channel", reminder_channel),
                            "delivery_state": (
                                existing_delivery.state
                                if existing_delivery is not None
                                else summary.get("delivery_state", "inbox_only")
                            ),
                            "error_code": (
                                existing_delivery.error_code
                                if existing_delivery is not None
                                else summary.get("error_code")
                            ),
                            "scheduled_at": (
                                existing_delivery.next_attempt_at if existing_delivery is not None else None
                            ),
                            "reused": True,
                        },
                    }

        # Validate explicit human date: imprecise phrasing NEVER reaches a canonical Task.
        resolved_due_at, resolved_due_date, requires_confirmation = parse_explicit_due(
            due_text,
            due_at=due_at,
            due_date=due_date,
            timezone_name=timezone_name,
            commitment_text="",
        )
        if requires_confirmation or (resolved_due_at is None and resolved_due_date is None):
            raise CommitmentDateConfirmationRequired("imprecise_date_requires_confirmation")

        safe_commitment = sanitize_untrusted_text(commitment_text or title or src["default_text"], max_length=240)
        safe_title = sanitize_untrusted_text(title or safe_commitment, max_length=240)
        if not safe_title:
            raise CommitmentError("commitment_title_required")

        proposal = build_commitment_proposal(
            source_kind=src["source_kind"],
            source_id=src["source_id"],
            commitment_text=safe_commitment or safe_title,
            counterparty=src["counterparty"],
            contact_id=src["contact_id"],
            channel=src["channel"],
            thread_id=src["thread_id"],
            connection_id=src["connection_id"],
            original_id=src["original_id"],
            boundary=src["boundary"],
            due_at=resolved_due_at,
            due_date=resolved_due_date,
            timezone_name=timezone_name,
        )
        proposal["state"] = STATUS_CONFIRMED
        proposal["state_label"] = STATUS_LABELS[STATUS_CONFIRMED]
        proposal["requires_confirmation"] = False
        proposal["reminder_channel"] = reminder_channel

        target_refs = [proposal["citation_ref"]]
        payload_hash = canonical_payload_hash(COMMITMENT_CAPABILITY, target_refs, proposal)

        # Store only the citation reference in task description, never the source message body.
        description = f"Источник договорённости: {proposal['citation_ref']}"
        tags = ["commitment"]
        if src["channel"]:
            tags.append(f"channel:{src['channel']}")

        created_out = await task_service.create(
            CreateTask(
                title=safe_title,
                description=description,
                due_at=resolved_due_at,
                due_date=resolved_due_date,
                timezone=_valid_zone(timezone_name).key,
                priority=priority if priority in {"low", "medium", "high", "critical"} else "medium",
                category="commitment",
                tags=tags,
                contact_id=src["contact_id"],
                visibility="private",
            ),
            session=session,
        )
        task_row = await session.get(Task, created_out.id)
        if task_row is None:
            raise PlannerUnavailable("task_unavailable")

        if existing is None:
            existing = BusinessCommand(
                tenant_id=tenant_id,
                capability=COMMITMENT_CAPABILITY,
                capability_version=1,
                approval_policy="per_item",
                actor_user_id=actor_id,
                connection_id=src["connection_id"],
                idempotency_key=idem_key,
                target_refs=target_refs,
                payload=proposal,
                payload_hash=payload_hash,
                preview_snapshot={"citation_ref": proposal["citation_ref"], "approved_at": current_now.isoformat()},
                state="succeeded",
                approved_user_id=actor_id,
                approved_payload_hash=payload_hash,
                approved_at=current_now,
                executed_at=current_now,
            )
            session.add(existing)
            await session.flush()
        else:
            existing.payload = proposal
            existing.payload_hash = payload_hash
            existing.state = "succeeded"
            existing.approved_user_id = actor_id
            existing.approved_payload_hash = payload_hash
            existing.approved_at = current_now
            existing.executed_at = current_now
            await session.flush()

        # Record accepted decision & link so P22-T18 `commitments` filter includes this task.
        decision = TaskDecision(
            tenant_id=tenant_id,
            task_id=task_row.id,
            task_version=task_row.version,
            reviewer_id=actor_id,
            expires_at=current_now + timedelta(hours=24),
            reason=f"commitment:{proposal['citation_ref']}",
            outcome="accepted",
            outcome_reason="human_approved_commitment",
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

        reminder = await self.schedule_commitment_reminder(
            session,
            tenant_id=tenant_id,
            task=task_row,
            recipient_user_id=actor_id,
            channel=reminder_channel,
            now=current_now,
            attempt=1,
        )

        existing.outcome_summary = {
            "decision": "accepted",
            "commitment_state": STATUS_CONFIRMED,
            "task_id": task_row.id,
            "decision_id": decision.id,
            "notification_id": reminder["notification_id"],
            "delivery_id": reminder["delivery_id"],
            "reminder_channel": reminder_channel,
            "delivery_state": reminder["delivery_state"],
            "error_code": reminder["error_code"],
            "due_window_key": reminder["due_window_key"],
            "approved_at": current_now.isoformat(),
        }
        await session.flush()

        return {
            "task": created_out,
            "task_id": task_row.id,
            "command_id": existing.id,
            "decision_id": decision.id,
            "created": True,
            "idempotent_replay": False,
            "state": STATUS_CONFIRMED,
            "state_label": STATUS_LABELS[STATUS_CONFIRMED],
            "reminder": reminder,
        }

    async def reject_proposal(
        self,
        session,
        *,
        source_kind: str,
        source_id: int,
        thread_id: int | None = None,
        boundary: str = "cloud",
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Reject/dismiss a commitment proposal: creates no task/reminder and prevents resurrection."""
        tenant_id = _require_tenant()
        identity = await task_service.action_actor(session, ActionType.CREATE)
        actor_id = identity[1]
        current_now = _utc_now(now)
        idem_key = commitment_idempotency_key(source_kind, source_id)
        existing = await self._find_command(session, tenant_id=tenant_id, idempotency_key=idem_key, lock=True)

        if existing is not None and existing.state == "succeeded":
            raise PlannerConflict("commitment_already_approved")

        safe_reason = sanitize_untrusted_text(reason, max_length=240)
        citation_ref = commitment_citation_ref(source_kind, source_id, thread_id=thread_id)
        outcome = {
            "decision": "dismissed",
            "commitment_state": STATUS_DISMISSED,
            "task_id": None,
            "notification_id": None,
            "delivery_id": None,
            "reason": safe_reason,
            "dismissed_by": actor_id,
            "dismissed_at": current_now.isoformat(),
        }

        if existing is None:
            payload = {
                "idempotency_key": idem_key,
                "source_kind": source_kind,
                "source_id": source_id,
                "thread_id": thread_id if _positive_int(thread_id) else None,
                "boundary": boundary,
                "citation_ref": citation_ref,
                "state": STATUS_DISMISSED,
                "state_label": STATUS_LABELS[STATUS_DISMISSED],
            }
            target_refs = [citation_ref]
            existing = BusinessCommand(
                tenant_id=tenant_id,
                capability=COMMITMENT_CAPABILITY,
                capability_version=1,
                approval_policy="per_item",
                actor_user_id=actor_id,
                idempotency_key=idem_key,
                target_refs=target_refs,
                payload=payload,
                payload_hash=canonical_payload_hash(COMMITMENT_CAPABILITY, target_refs, payload),
                preview_snapshot={"citation_ref": citation_ref, "dismissed_at": current_now.isoformat()},
                state="cancelled",
                outcome_summary=outcome,
            )
            session.add(existing)
        else:
            existing.state = "cancelled"
            existing.outcome_summary = outcome
        await session.flush()

        return {
            "command_id": existing.id,
            "task_id": None,
            "created": False,
            "state": STATUS_DISMISSED,
            "state_label": STATUS_LABELS[STATUS_DISMISSED],
            "resurrects_on_sync": False,
        }

    async def snooze_commitment(
        self,
        session,
        task_id: int,
        *,
        expected_version: int,
        snooze_until_at: datetime | None = None,
        snooze_until_date: date | None = None,
        timezone_name: str | None = None,
        reminder_channel: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Snooze a confirmed commitment task and reschedule its reminder for the new due window."""
        tenant_id = _require_tenant()
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        current_now = _utc_now(now)
        row = await task_service._task(session, task_id, identity, lock=True)
        tz = _valid_zone(timezone_name or row.timezone).key

        token = _IN_COMMITMENT_SNOOZE.set(True)
        try:
            updated = await task_service.reschedule(
                task_id,
                TaskReschedule(
                    expected_version=expected_version,
                    scope="occurrence",
                    due_at=snooze_until_at,
                    due_date=snooze_until_date if snooze_until_at is None else None,
                    timezone=tz,
                ),
                session=session,
            )
        finally:
            _IN_COMMITMENT_SNOOZE.reset(token)

        reminder = await self.sync_reminder_for_due_change(
            session,
            task_id=task_id,
            recipient_user_id=identity[1],
            reminder_channel=reminder_channel,
            mark_snoozed=True,
            now=current_now,
        )
        if reminder is None:
            task_row = await session.get(Task, task_id)
            reminder = await self.schedule_commitment_reminder(
                session,
                tenant_id=tenant_id,
                task=task_row,
                recipient_user_id=identity[1],
                channel=reminder_channel or "telegram",
                now=current_now,
                attempt=1,
            )

        return {
            "task": updated,
            "state": STATUS_SNOOZED,
            "state_label": STATUS_LABELS[STATUS_SNOOZED],
            "reminder": reminder,
        }

    async def sync_reminder_for_due_change(
        self,
        session,
        *,
        task_id: int,
        recipient_user_id: int | None = None,
        reminder_channel: str | None = None,
        mark_snoozed: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Reschedule an open commitment's reminder when its due date/time changes.

        Returns ``None`` when ``task_id`` is not linked to a commitment command or has no
        concrete deadline, leaving ordinary tasks completely untouched.
        """
        if _IN_COMMITMENT_SNOOZE.get():
            return None
        tenant_id = _require_tenant()
        command = await self._command_for_task(session, tenant_id=tenant_id, task_id=task_id, lock=True)
        if command is None:
            return None
        task_row = await session.get(Task, task_id)
        if (
            task_row is None
            or task_row.deleted_at is not None
            or task_row.status not in {"todo", "in_progress"}
            or (task_row.due_at is None and task_row.due_date is None)
        ):
            return None

        current_now = _utc_now(now)
        summary = dict(command.outcome_summary or {})
        channel = reminder_channel or summary.get("reminder_channel") or "telegram"
        target_user_id = recipient_user_id or task_row.assignee_id or task_row.owner_user_id or command.actor_user_id

        # Block any older pending delivery for this commitment so only the new window fires.
        old_deliveries = list(
            (
                await session.scalars(
                    select(NotificationDelivery)
                    .join(Notification, Notification.id == NotificationDelivery.notification_id)
                    .where(
                        NotificationDelivery.tenant_id == tenant_id,
                        NotificationDelivery.state == "pending",
                        Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                        Notification.related_entity_id == task_id,
                    )
                    .with_for_update()
                )
            ).all()
        )
        for old in old_deliveries:
            old.state = "blocked"
            old.error_code = "commitment_snoozed"

        reminder = await self.schedule_commitment_reminder(
            session,
            tenant_id=tenant_id,
            task=task_row,
            recipient_user_id=target_user_id,
            channel=channel,
            now=current_now,
            attempt=1,
        )
        if mark_snoozed:
            summary["commitment_state"] = STATUS_SNOOZED
            summary["snoozed_at"] = current_now.isoformat()
        summary.update(
            notification_id=reminder["notification_id"],
            delivery_id=reminder["delivery_id"],
            reminder_channel=channel,
            delivery_state=reminder["delivery_state"],
            error_code=reminder["error_code"],
            due_window_key=reminder["due_window_key"],
        )
        command.outcome_summary = summary
        await session.flush()
        return reminder

    async def escalate_due_commitments(
        self,
        session,
        *,
        now: datetime | None = None,
        limit: int = 50,
    ) -> dict[str, int]:
        """Schedule the single +24h escalation attempt for open commitments after attempt 1 was sent."""
        tenant_id = _require_tenant()
        current_now = _utc_now(now)
        cutoff = current_now - timedelta(hours=DEFAULT_ESCALATION_HOURS)

        rows = list(
            (
                await session.execute(
                    select(Notification, NotificationDelivery, Task)
                    .join(
                        NotificationDelivery,
                        NotificationDelivery.notification_id == Notification.id,
                    )
                    .join(
                        Task,
                        and_(
                            Task.tenant_id == Notification.tenant_id,
                            Task.id == Notification.related_entity_id,
                        ),
                    )
                    .where(
                        Notification.tenant_id == tenant_id,
                        Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                        Notification.dedup_key.like("%:attempt:1"),
                        NotificationDelivery.state == "sent",
                        NotificationDelivery.sent_at.is_not(None),
                        NotificationDelivery.sent_at <= cutoff,
                        Task.deleted_at.is_(None),
                        Task.status.in_(("todo", "in_progress")),
                    )
                    .order_by(NotificationDelivery.sent_at.asc(), Task.id.asc())
                    .limit(limit)
                )
            ).all()
        )

        counts = {"scheduled": 0, "already_escalated": 0}
        for event, delivery, task in rows:
            due_window_key = _extract_due_window_key(event.dedup_key or "", task)
            dedup_2 = _commitment_dedup_key(task.id, due_window_key, 2)
            already = await session.scalar(
                select(Notification.id).where(
                    Notification.tenant_id == tenant_id,
                    Notification.dedup_key == dedup_2,
                )
            )
            if already is not None:
                counts["already_escalated"] += 1
                continue

            quiet_enabled, start_h, start_m, end_h, end_m = await _user_quiet_policy(session, delivery.user_id)
            zone = _valid_zone(task.timezone)
            target_local = (delivery.sent_at + timedelta(hours=DEFAULT_ESCALATION_HOURS)).astimezone(zone)
            if quiet_enabled:
                adjusted_local = adjust_for_quiet_hours(
                    target_local,
                    start_hour=start_h,
                    end_hour=end_h,
                    start_minute=start_m,
                    end_minute=end_m,
                )
            else:
                adjusted_local = target_local
            scheduled_at = max(adjusted_local.astimezone(UTC), current_now)
            delivery_state, error_code, channel_note = _channel_delivery_status(delivery.channel)
            msg = f"Повторное напоминание по договорённости (24 ч). /web/tasks/{task.id}"
            if error_code is not None:
                msg = f"{msg} {channel_note}"
            esc_event = await NotificationReceipt.objects.publish(
                session=session,
                recipient_user_ids=[delivery.user_id],
                title="Повтор по договорённости",
                message=msg,
                notification_type=NotificationType.SYSTEM_UPDATE,
                related_entity_type=COMMITMENT_NOTIFICATION_TYPE,
                related_entity_id=task.id,
                severity="warning",
                dedup_key=dedup_2,
                expires_at=max(scheduled_at, current_now, datetime.now(UTC)) + timedelta(days=30),
            )
            session.add(
                NotificationDelivery(
                    tenant_id=tenant_id,
                    notification_id=esc_event.id,
                    user_id=delivery.user_id,
                    channel=delivery.channel,
                    state=delivery_state,
                    next_attempt_at=scheduled_at,
                    error_code=error_code,
                )
            )
            await session.flush()
            counts["scheduled"] += 1
        return counts

    async def _command_for_task(
        self,
        session,
        *,
        tenant_id: int,
        task_id: int,
        lock: bool = False,
    ) -> BusinessCommand | None:
        query = (
            approved_commitment_commands()
            .where(TaskDecisionLink.tenant_id == tenant_id, TaskDecisionLink.task_id == task_id)
            .order_by(BusinessCommand.id.asc())
            .limit(1)
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await session.scalar(query)

    async def resolve_citation(
        self,
        session,
        task_id: int,
        *,
        identity: tuple[int, int, str] | None = None,
    ) -> dict[str, Any]:
        """Resolve commitment counterparty, channel, reminder status, and live citation access.

        Never raises on missing source permission or deleted/revoked sources: returns an
        explicit refusal or unavailable citation so the canonical task card always renders.
        """
        tenant_id = _require_tenant()
        if identity is None:
            identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        command = await self._command_for_task(session, tenant_id=tenant_id, task_id=row.id)
        if command is None:
            from app.services.communications.triage_tasks import triage_task_service

            return await triage_task_service.resolve_evidence(session, row.id, identity=identity)

        payload = command.payload if isinstance(command.payload, dict) else {}
        summary = command.outcome_summary if isinstance(command.outcome_summary, dict) else {}
        source_kind = str(payload.get("source_kind") or "message")
        source_id = payload.get("source_id")
        thread_id = payload.get("thread_id")
        boundary = str(payload.get("boundary") or "cloud")
        channel = str(payload.get("channel") or "email")
        badge = CHANNEL_BADGES.get(channel, {"code": channel, "label": channel.upper(), "badge_class": "badge-default"})
        citation_ref = str(payload.get("citation_ref") or f"{source_kind}:{source_id}")

        # Gate contact visibility on live contact permission.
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
            if counterparty is None and not _positive_int(contact_id) and payload.get("counterparty"):
                counterparty = str(payload["counterparty"])

        citation_status = "source_unavailable"
        citation_href: str | None = None
        refusal_reason: str | None = None
        unavailable_reason: str | None = None
        can_reply = False
        reply_href: str | None = None

        if source_kind == "message":
            has_msg_perm = ("unifiedmessage", ActionType.VIEW) in workspace_grants(identity[2]) and has_permission(
                get_current_user(), "comms.message", ActionType.VIEW
            )
            if not has_msg_perm:
                citation_status = "permission_denied"
                refusal_reason = "Нет прав на просмотр исходного сообщения в переписке."
            elif _positive_int(source_id):
                msg = await session.scalar(
                    select(UnifiedMessage).where(
                        UnifiedMessage.tenant_id == tenant_id,
                        vk_inbox_visibility(UnifiedMessage, tenant_id),
                        UnifiedMessage.id == source_id,
                    )
                )
                thread = (
                    await session.scalar(
                        select(MessageThread).where(
                            MessageThread.tenant_id == tenant_id,
                            vk_inbox_visibility(MessageThread, tenant_id),
                            MessageThread.id == (thread_id or (msg.thread_id if msg is not None else None)),
                        )
                    )
                    if msg is not None
                    else None
                )
                conn = (
                    await session.scalar(
                        select(WorkspaceConnection).where(
                            WorkspaceConnection.tenant_id == tenant_id,
                            WorkspaceConnection.id == msg.connection_id,
                        )
                    )
                    if msg is not None
                    else None
                )
                if (
                    msg is None
                    or msg.is_hidden
                    or msg.is_unavailable
                    or thread is None
                    or conn is None
                    or _is_connection_revoked(conn, thread)
                ):
                    citation_status = "source_unavailable"
                    unavailable_reason = "Исходное сообщение удалено или канал отключён."
                else:
                    citation_status = "available"
                    citation_href = f"/web/communications?tab=inbox&thread_id={thread.id}"
                    can_reply = has_permission(
                        get_current_user(), "outboxmessage", ActionType.CREATE
                    ) or has_permission(get_current_user(), "comms.message", ActionType.UPDATE)
                    if can_reply:
                        reply_href = f"/web/communications?tab=inbox&thread_id={thread.id}#triage-reply-draft"
            else:
                citation_status = "source_unavailable"
                unavailable_reason = "Ссылка на исходное сообщение недоступна."
        elif source_kind == "document":
            from app.services.knowledge.documents import DocumentUnavailable, document_service

            try:
                if not _positive_int(source_id):
                    raise DocumentUnavailable("missing_document_id")
                doc = await document_service.get(source_id, boundary=boundary, session=session)
                citation_status = "available"
                citation_href = f"/web/documents/manage/{doc.id}?boundary={doc.data_boundary}"
            except PermissionError:
                citation_status = "permission_denied"
                refusal_reason = "Нет прав на просмотр исходного документа."
            except DocumentUnavailable:
                citation_status = "source_unavailable"
                unavailable_reason = "Исходный документ удалён или недоступен."
        elif source_kind == "followup_snippet":
            from app.models.knowledge import KnowledgeSnippet

            can_view_snippet = ("unifiedmessage", ActionType.VIEW) in workspace_grants(identity[2]) and has_permission(
                get_current_user(), "comms.message", ActionType.VIEW
            )
            if not can_view_snippet:
                citation_status = "permission_denied"
                refusal_reason = "Нет прав на просмотр исходной записи."
            elif _positive_int(source_id):
                snippet = await session.scalar(
                    KnowledgeSnippet.objects.visible(boundary, context_type="followup", id=source_id)
                    .filter(tenant_id=tenant_id)
                    .to_select()
                )
                if snippet is None:
                    citation_status = "source_unavailable"
                    unavailable_reason = "Исходная запись удалена или недоступна."
                else:
                    citation_status = "available"
                    citation_href = followup_evidence_url(snippet.data_boundary, snippet.id)
            else:
                citation_status = "source_unavailable"
                unavailable_reason = "Исходная запись недоступна."

        deliveries = list(
            (
                await session.execute(
                    select(Notification, NotificationDelivery)
                    .outerjoin(
                        NotificationDelivery,
                        NotificationDelivery.notification_id == Notification.id,
                    )
                    .where(
                        Notification.tenant_id == tenant_id,
                        Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                        Notification.related_entity_id == row.id,
                    )
                    .order_by(Notification.id.asc())
                )
            ).all()
        )
        attempts = []
        for notif, dlv in deliveries:
            attempts.append(
                {
                    "notification_id": notif.id,
                    "dedup_key": notif.dedup_key,
                    "channel": dlv.channel if dlv is not None else summary.get("reminder_channel", "inbox"),
                    "state": dlv.state if dlv is not None else "inbox_only",
                    "next_attempt_at": dlv.next_attempt_at if dlv is not None else None,
                    "sent_at": dlv.sent_at if dlv is not None else None,
                    "error_code": dlv.error_code if dlv is not None else None,
                }
            )
        latest_attempt = attempts[-1] if attempts else None
        state, state_label = commitment_state_from_records(
            task_status=row.status,
            command_state=command.state,
            outcome_summary=summary,
        )

        return {
            "is_commitment": True,
            "command_id": command.id,
            "state": state,
            "state_label": state_label,
            "source_kind": source_kind,
            "source_id": source_id,
            "thread_id": thread_id if _positive_int(thread_id) else None,
            "inbound_message_id": source_id if source_kind == "message" and _positive_int(source_id) else None,
            "channel": channel,
            "channel_label": badge["label"],
            "counterparty": counterparty,
            "contact_id": row.contact_id if can_view_contact else None,
            "citation_ref": citation_ref,
            "citation_status": citation_status,
            "can_open": citation_status == "available",
            "citation_href": citation_href,
            "refusal_reason": refusal_reason,
            "unavailable_reason": unavailable_reason,
            "can_reply": can_reply,
            "reply_href": reply_href,
            "reminder": {
                "channel": summary.get("reminder_channel", "telegram"),
                "attempts": attempts,
                "attempt_count": len(attempts),
                "latest": latest_attempt,
                "gap_reason": (
                    latest_attempt["error_code"]
                    if latest_attempt is not None and latest_attempt["state"] == "blocked"
                    else None
                ),
            },
        }

    async def open_reply_draft(
        self,
        session,
        *,
        task_id: int,
        body: str,
        subject: str | None = None,
        timezone_name: str = "UTC",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Open an outbox reply draft for the commitment's originating thread (never auto-sends)."""
        identity = await task_service.action_actor(session, ActionType.VIEW)
        citation = await self.resolve_citation(session, task_id, identity=identity)
        if not citation.get("is_commitment"):
            raise CommitmentSourceUnavailable("not_a_commitment_task")
        if citation["citation_status"] == "permission_denied":
            raise CommitmentPermissionDenied("source_permission_required")
        if citation["citation_status"] != "available" or not _positive_int(citation.get("thread_id")):
            raise CommitmentSourceUnavailable("source_message_unavailable")
        if not _positive_int(citation.get("inbound_message_id")):
            raise CommitmentSourceUnavailable("inbound_message_required")

        key = idempotency_key or f"commitment-reply:{task_id}:{citation['thread_id']}:{citation['inbound_message_id']}"
        return await materialize_triage_reply_draft(
            session,
            thread_id=int(citation["thread_id"]),
            inbound_message_id=int(citation["inbound_message_id"]),
            subject=subject,
            body=body,
            timezone_name=timezone_name,
            idempotency_key=key,
            auto_send=False,
            bypass_approval=False,
        )


def _extract_due_window_key(dedup_key: str, task: Task) -> str:
    parts = dedup_key.split(":")
    if len(parts) >= 5 and parts[0] == "commitment-reminder":
        return ":".join(parts[2:-2])
    if task.due_at is not None:
        return task.due_at.astimezone(UTC).strftime("%Y%m%dT%H%MZ")
    if task.due_date is not None:
        return task.due_date.isoformat()
    return "window"


commitment_service = CommitmentService()

__all__ = [
    "COMMITMENT_CAPABILITY",
    "COMMITMENT_NOTIFICATION_TYPE",
    "CommitmentDateConfirmationRequired",
    "CommitmentDismissedError",
    "CommitmentError",
    "CommitmentPermissionDenied",
    "CommitmentService",
    "CommitmentSourceUnavailable",
    "DEFAULT_ESCALATION_HOURS",
    "DEFAULT_ESCALATION_POLICY",
    "REMINDER_CHANNELS",
    "SOURCE_KINDS",
    "build_commitment_proposal",
    "commitment_citation_ref",
    "commitment_idempotency_key",
    "commitment_service",
    "commitment_state_from_records",
    "compute_commitment_reminder_schedule",
    "parse_explicit_due",
]
