"""Read-time «Сегодня» home projection and actor state (P20-T07).

Invariants (`docs/product/WORKSPACE_UX.md#today-page`, `docs/tasks/p20-t07.md`):
- Read-time projection over owning modules: no duplicate task/action/message tables.
- Section order is fixed:
  1. `brief` («Сводка дня», full-width deterministic brief)
  2. `needs_action` («Требуют действий», decisions and replies in one card)
  3. `today_plan` («По плану на сегодня»)
  4. `attention` («Требует внимания»)
  5. `recent_results` («Последние результаты»)
- Every provider is optional, tenant-isolated, permission-filtered, and bounded.
- One failing provider reports `status="unavailable"` with a clear reason and never blanks the page.
- «Моё / Команда» (`scope="mine" | "team"`, default `"mine"`) widens only within the caller's role and permissions.
- Per-actor dismiss/snooze/seen state stores only `{item_key, state, until_iso, updated_at_iso}`,
  never copying module rows, bodies, or approval state (`D11`, `D23/D24`).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.integrations.catalog import PROVIDERS, WORKSPACE_PROVIDER_IDS

logger = logging.getLogger(__name__)

PROVIDER_LIMIT = 5
DECISIONS_LIMIT = 7
TODAY_SECTION_ORDER: tuple[str, ...] = (
    "brief",
    "needs_action",
    "today_plan",
    "attention",
    "recent_results",
)
TODAY_SECTION_TITLES: dict[str, str] = {
    "brief": "Пока вас не было",
    "needs_action": "Требуют действий",
    "decisions": "Ждут решения",
    "today_plan": "План на сегодня",
    "awaiting_reply": "Ждут ответа",
    "attention": "Требует внимания",
    "recent_results": "Последние результаты",
}
# Presentation-only tone per item status, so the home page can colour a label without
# duplicating a mapping in every provider. Ordered: the first matching tone wins.
STATUS_TONE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "bad",
        (
            "сбой",
            "ошибк",
            "недоступ",
            "переавторизац",
            "не подключ",
            "исчерпан",
            "заблокирован",
            "ограничена частота",
            "просроч",
        ),
    ),
    (
        "warn",
        (
            "частично",
            "не подтвержд",
            "почти",
            "подождёт",
            "ждёт подтверждения",
            "ожида",
            "нужно переподключение",
            "нужно разрешение",
            "не уверен",
        ),
    ),
    (
        "ok",
        ("успех", "готово", "доставлен", "выполнен", "свежесть", "в работе"),
    ),
    (
        "accent",
        ("нужен ответ", "ждёт решения", "на согласовании"),
    ),
)
VALID_SCOPES = frozenset({"mine", "team"})
VALID_ITEM_OPERATIONS = frozenset({"seen", "snooze", "dismiss", "restore"})
MANAGER_ROLES = frozenset({"owner", "admin", "manager", "OWNER", "ADMIN", "MANAGER"})

# Per-actor Today item state (process-level + session-backed; no schema migration).
_ACTOR_ITEM_STATES: dict[tuple[int, int], dict[str, dict[str, str | None]]] = {}


def status_tone(label: Any) -> str:
    """Map a human status label to a colour tone; unknown labels stay neutral."""
    text = str(label or "").strip().casefold()
    if not text:
        return ""
    if "почти исчерпан" in text:
        return "warn"
    for tone, markers in STATUS_TONE_MARKERS:
        if any(marker in text for marker in markers):
            return tone
    return "neutral"


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _can(perms: Any, resource: str, action: str = "view") -> bool:
    if perms is None or not hasattr(perms, "can"):
        return False
    try:
        return bool(perms.can(resource, action))
    except Exception:
        return False


def _is_manager_role(perms: Any) -> bool:
    if perms is None:
        return False
    if getattr(perms, "is_owner", False):
        return True
    role = getattr(perms, "workspace_role", None)
    role_str = str(getattr(role, "value", None) or getattr(role, "name", None) or role or "")
    return role_str in MANAGER_ROLES


def normalize_scope(scope: str | None) -> str:
    val = (scope or "").strip().lower()
    return val if val in VALID_SCOPES else "mine"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_or_empty(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value or "")


def _to_local_dt(value: Any, local_tz: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return aware.astimezone(local_tz) if local_tz is not None else aware


def _format_local_time(value: Any, local_tz: Any, *, today_date: date | None = None) -> str:
    dt = _to_local_dt(value, local_tz)
    if dt is None:
        return ""
    if today_date is not None and dt.date() != today_date:
        return dt.strftime("%d.%m")
    return dt.strftime("%H:%M")


def _initials(name: str | None) -> str:
    parts = [part for part in str(name or "").strip().split() if part]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[1][0]).upper()


CHANNEL_LABELS: dict[str, str] = {
    "email": "Почта",
    "telegram": "Telegram",
    "max": "MAX",
    "phone": "Телефон",
    "bitrix24": "Битрикс24",
}


def _today_brief_lines(brief_data: dict[str, Any], context: dict[str, Any]) -> list[dict[str, str]]:
    """Build a deterministic, evidence-backed brief from already authorized sections."""
    lines: list[dict[str, str]] = []

    social_count = brief_data.get("social_results")
    if not isinstance(social_count, int):
        social_count = 0
    window = str(brief_data.get("window") or "").strip()
    social_text = (
        f"Соцмониторинг за {window}: доступных результатов — {social_count}."
        if window
        else f"Доступных результатов соцмониторинга: {social_count}."
    )
    top = brief_data.get("social_top")
    if isinstance(top, list):
        titles = [
            str(row.get("title") or "").strip()
            for row in top[:2]
            if isinstance(row, dict) and str(row.get("title") or "").strip()
        ]
        if titles:
            social_text += " Ключевое: " + "; ".join(titles) + "."
    lines.append({"icon": "chart", "label": "Соцданные", "text": social_text})

    plan_items = context.get("today_plan") or []
    action_items = context.get("needs_action") or []
    plan_count = len(plan_items) if isinstance(plan_items, list) else 0
    overdue = (
        sum(
            1
            for item in plan_items
            if isinstance(item, dict) and "просроч" in str(item.get("status_label") or "").casefold()
        )
        if isinstance(plan_items, list)
        else 0
    )
    plan_text = f"В плане на сегодня: {plan_count} задач"
    if overdue:
        plan_text += f", из них просрочено: {overdue}"
    plan_text += "."
    lines.append({"icon": "calendar-check", "label": "Задачи", "text": plan_text})

    decisions = (
        sum(1 for item in action_items if isinstance(item, dict) and item.get("action_kind") == "decision")
        if isinstance(action_items, list)
        else 0
    )
    replies = (
        sum(1 for item in action_items if isinstance(item, dict) and item.get("action_kind") == "reply")
        if isinstance(action_items, list)
        else 0
    )
    lines.append(
        {
            "icon": "chat-check",
            "label": "Действия",
            "text": f"Требуют решения: {decisions}. Требуют ответа: {replies}.",
        }
    )

    attention_items = context.get("attention") or []
    attention_count = len(attention_items) if isinstance(attention_items, list) else 0
    if attention_count:
        lines.append(
            {
                "icon": "alert",
                "label": "Внимание",
                "text": f"Элементов, требующих внимания: {attention_count}.",
            }
        )
    return lines


# ------------------------------------ Per-actor dismiss/snooze/seen state ----


def get_actor_item_states(
    user_id: int | None,
    workspace_id: int | None,
    *,
    session: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, str | None]]:
    """Return active per-actor item states without any module row payload."""
    if not _positive_int(user_id) or not _positive_int(workspace_id):
        return {}
    now = now or _utc_now()
    bucket_key = (int(user_id), int(workspace_id))
    merged: dict[str, dict[str, str | None]] = {}
    for source in (
        _ACTOR_ITEM_STATES.get(bucket_key, {}),
        (
            session.get("today_item_states", {}).get(f"{user_id}:{workspace_id}", {})
            if isinstance(session, dict)
            else {}
        ),
    ):
        if not isinstance(source, dict):
            continue
        for item_key, meta in source.items():
            if not isinstance(item_key, str) or not isinstance(meta, dict):
                continue
            state = meta.get("state")
            if state not in {"seen", "snoozed", "dismissed"}:
                continue
            until_iso = meta.get("until_iso")
            if state == "snoozed" and isinstance(until_iso, str) and until_iso:
                try:
                    until_dt = datetime.fromisoformat(until_iso)
                    if until_dt.tzinfo is None:
                        until_dt = until_dt.replace(tzinfo=timezone.utc)
                    if now >= until_dt:
                        continue
                except ValueError:
                    continue
            merged[item_key] = {
                "item_key": item_key,
                "state": state,
                "until_iso": until_iso if isinstance(until_iso, str) else None,
                "updated_at_iso": str(meta.get("updated_at_iso") or ""),
            }
    return merged


def record_actor_item_state(
    user_id: int | None,
    workspace_id: int | None,
    item_key: str,
    operation: str,
    *,
    snooze_minutes: int = 240,
    session: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, str | None] | None:
    """Record per-actor dismiss/snooze/seen/restore state for an opaque item key."""
    if not _positive_int(user_id) or not _positive_int(workspace_id):
        raise PermissionError("today_actor_required")
    cleaned_key = (item_key or "").strip()
    if not cleaned_key or len(cleaned_key) > 160 or any(ch.isspace() for ch in cleaned_key):
        raise ValueError("invalid_item_key")
    op = (operation or "").strip().lower()
    if op not in VALID_ITEM_OPERATIONS:
        raise ValueError("invalid_operation")

    now = now or _utc_now()
    bucket_key = (int(user_id), int(workspace_id))
    bucket = _ACTOR_ITEM_STATES.setdefault(bucket_key, {})

    if op == "restore":
        bucket.pop(cleaned_key, None)
        if isinstance(session, dict):
            sess_root = session.setdefault("today_item_states", {})
            sess_bucket = sess_root.get(f"{user_id}:{workspace_id}")
            if isinstance(sess_bucket, dict):
                sess_bucket.pop(cleaned_key, None)
        return None

    state_map = {"seen": "seen", "snooze": "snoozed", "dismiss": "dismissed"}
    state = state_map[op]
    minutes = max(5, min(int(snooze_minutes or 240), 7 * 24 * 60))
    until_iso = (now + timedelta(minutes=minutes)).isoformat() if state == "snoozed" else None
    entry: dict[str, str | None] = {
        "item_key": cleaned_key,
        "state": state,
        "until_iso": until_iso,
        "updated_at_iso": now.isoformat(),
    }
    bucket[cleaned_key] = entry
    if isinstance(session, dict):
        sess_root = session.setdefault("today_item_states", {})
        sess_bucket = sess_root.setdefault(f"{user_id}:{workspace_id}", {})
        if isinstance(sess_bucket, dict):
            sess_bucket[cleaned_key] = dict(entry)
    return entry


def clear_today_state_for_tests() -> None:
    """Reset in-memory Today state between isolated unit tests."""
    _ACTOR_ITEM_STATES.clear()


# ------------------------------------------------ Today section data types ----


@dataclass
class TodaySection:
    key: str
    title: str
    status: str = "ok"  # "ok" | "unavailable" | "not_configured" | "denied"
    reason: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    hidden_count: int = 0
    brief: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "status": self.status,
            "reason": self.reason,
            "items": list(self.items),
            "count": len(self.items),
            "hidden_count": self.hidden_count,
            "brief": dict(self.brief) if self.brief is not None else None,
            "meta": dict(self.meta) if self.meta is not None else None,
        }


class TodayRepository:
    """Default ORM repository with strict tenant predicates and bounded queries."""

    async def brief(self, workspace_id: int, user_id: int, scope: str) -> dict[str, Any] | None:
        from app.services.social.morning_brief import preview

        brief = await preview(workspace_id, user_id)
        top = [
            {
                "title": item.title,
                "category": item.category,
                "reason": item.reason,
                "ref": item.authoritative_ref,
            }
            for item in brief.top
        ]
        return {
            "tenant_id": workspace_id,
            "id": brief.generated_at.date().isoformat(),
            "title": "Сводка дня",
            "summary": f"Социальных результатов: {len(brief.items)}. Рекомендации требуют проверки.",
            "social_results": len(brief.items),
            "social_top": top,
            "window": f"{brief.start.isoformat()} — {brief.end.isoformat()}",
            "notices": list(brief.notices),
            "href": "/digests/morning",
            "created_at": brief.generated_at,
            "stale_or_unavailable": True,
            "marker_label": "Ограниченный охват сохранённых результатов",
        }

    async def pending_actions(self, workspace_id: int, limit: int = PROVIDER_LIMIT) -> list[Any]:
        from app.models import AgentAction
        from app.types import BotActionStatus

        return (
            await AgentAction.objects.filter(
                tenant_id=workspace_id,
                status__in=[BotActionStatus.PENDING, BotActionStatus.APPROVED],
            )
            .order_by(AgentAction.id.desc())
            .limit(limit * 2)
        )

    async def pending_commands(self, workspace_id: int, limit: int = PROVIDER_LIMIT) -> list[Any]:
        from app.models import BusinessCommand

        return (
            await BusinessCommand.objects.filter(
                tenant_id=workspace_id,
                state__in=["previewed", "approved", "unknown"],
            )
            .order_by(BusinessCommand.id.desc())
            .limit(limit * 2)
        )

    async def command_decisions(
        self,
        workspace_id: int,
        user_id: int,
        perms: Any,
        scope: str,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Return the shared authorized inbox projection used by Today."""
        from app.core.tenant_context import tenant_scope
        from app.services.commands.approval_inbox import approval_inbox

        with tenant_scope(workspace_id):
            return await approval_inbox.project_for_today(
                perms=perms,
                scope=scope,
                actor_id=user_id,
                now=now,
            )

    async def pending_outbox(self, workspace_id: int, limit: int = PROVIDER_LIMIT) -> list[Any]:
        from app.models import OutboxMessage

        return (
            await OutboxMessage.objects.filter(
                tenant_id=workspace_id,
                state__in=["draft", "validated", "uncertain_delivery", "failed"],
            )
            .order_by(OutboxMessage.id.desc())
            .limit(limit * 2)
        )

    async def planner_tasks(
        self, workspace_id: int, limit: int = PROVIDER_LIMIT, *, view=None, now=None, tz=None
    ) -> list[Any]:
        from types import SimpleNamespace

        from sqlalchemy import DateTime, and_, case, cast, exists, func, or_, select

        from app.core.database import async_session_maker
        from app.core.tenant_context import current_tenant_id, is_bypass
        from app.models.planner import Task, TaskRun, TaskTrigger
        from app.models.planner.today_result_read import today_task_dispositions as state
        from app.services.planner.canonical_tasks import task_service
        from app.services.workspace.task_queries import day_bounds
        from app.services.workspace.today_agenda import EXECUTED_RUN_STATUSES, PRIORITIES, decorate_tasks
        from app.types import ActionType

        if is_bypass() or current_tenant_id() != workspace_id:
            raise PermissionError("planner_scope_denied")
        now = now or _utc_now()
        day, start, end = day_bounds(tz, now=now)
        async with async_session_maker() as session, session.begin():
            identity = await task_service.action_actor(session, ActionType.VIEW, member_channel="web")
            trigger = select(TaskTrigger.id).where(
                TaskTrigger.tenant_id == workspace_id, TaskTrigger.task_id == Task.id
            )
            latest_scheduled_status = (
                select(TaskRun.status)
                .where(
                    TaskRun.tenant_id == workspace_id,
                    TaskRun.task_id == Task.id,
                    TaskRun.trigger_id.is_not(None),
                )
                .order_by(TaskRun.created_at.desc(), TaskRun.id.desc())
                .limit(1)
                .scalar_subquery()
            )
            has_scheduled_run = func.coalesce(latest_scheduled_status.in_(EXECUTED_RUN_STATUSES), False)
            any_schedule = or_(Task.recurrence.is_not(None), Task.recurrence_source != "planner", exists(trigger))
            late = or_(Task.due_at < now, Task.due_date < day)
            late = func.coalesce(late, False)
            overdue = and_(~any_schedule, late)
            today_due = or_(
                Task.due_date == day,
                and_(Task.due_at >= start, Task.due_at < end),
                exists(
                    trigger.where(
                        TaskTrigger.enabled.is_(True), TaskTrigger.next_due_at >= start, TaskTrigger.next_due_at < end
                    )
                ),
                and_(exists(trigger), has_scheduled_run),
            )
            today_due = func.coalesce(today_due, False)
            marked = select(state.c.task_id).where(
                state.c.tenant_id == workspace_id, state.c.user_id == identity[1], state.c.task_id == Task.id
            )
            personal_snooze = exists(marked.where(state.c.snoozed_until > now))
            hidden = exists(marked.where(state.c.dismissed.is_(True)))
            active = and_(~hidden, Task.paused_at.is_(None), ~personal_snooze)
            query = select(Task).where(
                Task.tenant_id == workspace_id,
                task_service.visibility(identity[1], identity[2]),
                Task.status.in_(("todo", "in_progress")),
                or_(
                    ~exists(trigger),
                    exists(trigger.where(TaskTrigger.enabled.is_(True))),
                    Task.paused_at.is_not(None),
                    # Include executed series for the read-only exhaustion check
                    # in describe(); disabled non-exhausted series still stay hidden.
                    and_(Task.recurrence.is_not(None), has_scheduled_run),
                ),
                or_(~(and_(exists(trigger), Task.recurrence.is_(None), late)), has_scheduled_run),
            )
            if view == "mine":
                query = task_service.filter_list(query, identity, "mine")
            # Use one deadline axis (all-day lasts until the next local midnight).
            deadline = func.coalesce(
                Task.due_at, func.timezone(tz or "UTC", cast(Task.due_date, DateTime) + timedelta(days=1))
            )
            query = query.order_by(
                case({key: v[0] for key, v in PRIORITIES.items()}, value=Task.priority, else_=4),
                deadline.asc().nulls_last(),
                Task.id,
            )
            rows = {}
            for category in (
                and_(active, overdue),
                and_(active, ~overdue, today_due),
                and_(active, ~overdue, ~today_due),
                and_(~hidden, personal_snooze),
                hidden,
            ):
                rows.update((r.id, r) for r in await session.scalars(query.where(category).limit(min(limit * 2, 100))))
            # Keep authorized tasks closed today discoverable (strikethrough in Today),
            # while reopenability is still restricted to ordinary single tasks.
            closed = select(Task).where(
                Task.tenant_id == workspace_id,
                task_service.visibility(identity[1], identity[2]),
                Task.status == "done",
                Task.completed_at >= start,
                Task.completed_at < end,
            )
            closed = task_service.filter_list(closed, identity, "mine").order_by(Task.completed_at.desc(), Task.id)
            rows.update((r.id, r) for r in await session.scalars(closed.limit(limit)))
            extras = await decorate_tasks(session, list(rows.values()), identity, now=now)
            items = await task_service.project_for_actor(list(rows.values()), session, identity)
        return [
            SimpleNamespace(
                tenant_id=workspace_id,
                canonical_task=True,
                scope_matched=view == "mine",
                **item.model_dump(),
                **extras[item.id],
            )
            for item in items
        ]

    async def planner_schedule(self, task_id: int):
        from app.services.planner.canonical_tasks import task_service

        return await task_service.get(task_id)

    async def followups(self, workspace_id: int, limit: int = PROVIDER_LIMIT) -> list[Any]:
        from app.models import KnowledgeSnippet

        return (
            await KnowledgeSnippet.objects.visible("local_only", context_type="followup")
            .filter(tenant_id=workspace_id)
            .order_by(KnowledgeSnippet.id.desc())
            .limit(limit * 2)
        )

    async def contact_standings(self, workspace_id, ids):
        from app.models import Contact
        from app.services.contacts.audience import workspace_contact_predicate

        contacts = await Contact.objects.filter(
            workspace_contact_predicate(), tenant_id=workspace_id, id__in=list(ids)
        ).all()
        return {c.id: c.standing for c in contacts if c.tenant_id == workspace_id}

    async def unread_threads(
        self,
        workspace_id: int,
        limit: int = PROVIDER_LIMIT,
        *,
        user_id: int | None = None,
    ) -> list[Any]:
        from app.models import MessageThread, ThreadTriageDecision, UnifiedMessage
        from app.services.communications.inbox import _visible_connection

        threads = list(
            await MessageThread.objects.filter(
                _visible_connection(MessageThread, workspace_id),
                tenant_id=workspace_id,
                is_archived=False,
                unread_count__gt=0,
            )
            .order_by(MessageThread.last_message_at.desc(), MessageThread.id.desc())
            .limit(limit * 4)
        )
        if threads:
            thread_ids = [int(th.id) for th in threads if _positive_int(getattr(th, "id", None))]
            if thread_ids:
                try:
                    latest_all = (
                        await UnifiedMessage.objects.filter(
                            _visible_connection(UnifiedMessage, workspace_id),
                            tenant_id=workspace_id,
                            thread_id__in=thread_ids,
                            is_hidden=False,
                        )
                        .order_by(UnifiedMessage.id.desc())
                        .limit(limit * 8)
                    )
                    thread_accounts = {th.id: getattr(th, "connection_id", None) for th in threads}
                    latest_dir_by_thread: dict[int, str] = {}
                    latest_by_thread: dict[int, Any] = {}
                    for msg in latest_all:
                        tid = getattr(msg, "thread_id", None)
                        if not _positive_int(tid):
                            continue
                        itid = int(tid)
                        if itid not in thread_accounts or getattr(msg, "connection_id", None) != thread_accounts[itid]:
                            continue
                        if itid not in latest_dir_by_thread:
                            latest_dir_by_thread[itid] = str(getattr(msg, "direction", "") or "")
                        if getattr(msg, "direction", None) == "inbound" and itid not in latest_by_thread:
                            latest_by_thread[itid] = msg
                    for th in threads:
                        tid = getattr(th, "id", None)
                        if not _positive_int(tid):
                            continue
                        itid = int(tid)
                        if itid in latest_dir_by_thread:
                            th.last_direction = latest_dir_by_thread[itid]
                        if itid in latest_by_thread:
                            msg = latest_by_thread[itid]
                            th.latest_inbound_message_id = getattr(msg, "id", None)
                            th.latest_inbound_sender = getattr(msg, "sender_encrypted", None) or ""
                            th.latest_inbound_text = (
                                getattr(msg, "body_encrypted", None) or getattr(msg, "body_preview", None) or ""
                            )[:400]
                except Exception:
                    logger.warning("Today inbound message enrichment failed", exc_info=True)
        if threads and _positive_int(user_id):
            try:
                uid = int(user_id)
                decisions = await ThreadTriageDecision.objects.filter(
                    tenant_id=workspace_id,
                    decided_by_user_id=uid,
                ).limit(limit * 6)
                by_thread = {
                    int(d.thread_id): d
                    for d in decisions
                    if getattr(d, "tenant_id", None) == workspace_id
                    and getattr(d, "decided_by_user_id", None) == uid
                    and _positive_int(getattr(d, "thread_id", None))
                }
                for th in threads:
                    tid = getattr(th, "id", None)
                    if _positive_int(tid) and int(tid) in by_thread:
                        th.triage_override = by_thread[int(tid)]
            except Exception:
                pass
        return threads

    async def today_calendar_events(
        self,
        workspace_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        tz_name: str = "Europe/Moscow",
    ) -> list[dict[str, Any]]:
        """Read-only projection of today's calendar events when a calendar connection is active."""
        from app.core.database import async_session_maker
        from app.core.permissions import get_current_user
        from app.core.tenant_context import current_tenant_id, is_bypass
        from app.services.calendar.service import calendar_service
        from app.services.workspace.task_surface import calendar_schedule, event_schedule

        if is_bypass() or current_tenant_id() != workspace_id or get_current_user() is None:
            return []
        try:
            zone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            zone = timezone.utc
        today_str = start_utc.astimezone(zone).date().isoformat()
        results: list[dict[str, Any]] = []
        try:
            async with async_session_maker() as session, session.begin():
                page = await calendar_service.events_range(session=session, start=start_utc, end=end_utc)
                if page.get("state") == "available":
                    for idx, row in enumerate(page.get("items") or []):
                        sched = calendar_schedule(row["when"], zone)
                        if sched["date"] == today_str:
                            results.append(
                                {
                                    "id": row.get("id") or f"range-{idx}",
                                    "title": str(row.get("title") or "Событие")[:140],
                                    "time": sched["time"],
                                    "provider": "Календарь",
                                }
                            )
                elif page.get("state") == "range_unavailable":
                    page = await calendar_service.events(session=session, limit=20)
                    if page.get("state") == "available":
                        for row in page.get("items") or []:
                            if row.get("source", {}).get("deleted"):
                                continue
                            title, when = event_schedule(row)
                            sched = calendar_schedule(when, zone)
                            if sched["date"] == today_str:
                                results.append(
                                    {
                                        "id": row["id"],
                                        "title": str(title or "Событие")[:140],
                                        "time": sched["time"],
                                        "provider": "Календарь",
                                    }
                                )
        except Exception:
            return []
        return results[:PROVIDER_LIMIT]

    async def personal_connections(self, user_id: int) -> list[Any]:
        from app.services.social.connections import statuses_needing_action

        return await statuses_needing_action(user_id)

    async def personal_connections_overview(self, user_id: int) -> list[Any]:
        from app.core.permissions import get_current_user
        from app.services.connections.visibility import hidden_for_user
        from app.services.social.connections import connection_statuses

        hidden = await hidden_for_user(get_current_user())
        return [row for row in await connection_statuses(user_id) if row.platform not in hidden]

    async def workspace_connections(self, workspace_id: int, limit: int = PROVIDER_LIMIT) -> list[Any]:
        from app.core.permissions import get_current_user
        from app.models import WorkspaceConnection
        from app.services.connections.visibility import hidden_for_user

        hidden = await hidden_for_user(get_current_user())
        return (
            await WorkspaceConnection.objects.filter(
                WorkspaceConnection.provider_id.not_in(hidden),
                tenant_id=workspace_id,
                is_active=True,
            )
            .order_by(WorkspaceConnection.id.desc())
            .limit(limit * 2)
        )

    async def digest_runs(self, workspace_id: int, limit: int = PROVIDER_LIMIT) -> list[Any]:
        from app.models.notifications.digest_run import DigestRun

        return (
            await DigestRun.objects.filter(tenant_id=workspace_id)
            .order_by(DigestRun.created_at.desc(), DigestRun.id.desc())
            .limit(limit * 2)
        )

    async def quota_alerts(self, user_id: int):
        from app.core.permissions import get_current_user
        from app.models import NotificationPreference
        from app.models.notifications.notification import QUOTA_ENTITIES
        from app.services.notifications.inbox import PersonalInbox

        actor = get_current_user()
        if not actor or actor.id != user_id:
            return []
        entries = await PersonalInbox(actor).entries(
            related_entity_types=QUOTA_ENTITIES, is_read=False, limit=PROVIDER_LIMIT * 3
        )
        if not entries:
            return []
        preferences = await NotificationPreference.objects.get_for_user(user_id) or {}
        if (preferences.get("categories") or {}).get("limits") == "off":
            return []
        latest = {}
        for entry in entries:
            latest.setdefault(entry.group_key, entry.event)
        return list(latest.values())

    async def budget_status(self, workspace_id: int) -> dict[str, Any] | None:
        from app.models import LLMBudgetDay, Tenant

        tenant = await Tenant.objects.get(id=workspace_id)
        if tenant is None or getattr(tenant, "id", None) != workspace_id:
            return None
        limits = tenant.effective_limits() if hasattr(tenant, "effective_limits") else {}
        ceiling = limits.get("daily_cost_limit", getattr(tenant, "daily_cost_limit", None))
        today_utc = _utc_now().date()
        budget_day = await LLMBudgetDay.objects.filter(tenant_id=workspace_id, utc_day=today_utc).first()
        settled = float(getattr(budget_day, "settled_usd", 0.0) or 0.0) if budget_day else 0.0
        reserved = float(getattr(budget_day, "reserved_usd", 0.0) or 0.0) if budget_day else 0.0
        frozen = bool(getattr(budget_day, "frozen", False)) if budget_day else False
        return {
            "tenant_id": workspace_id,
            "daily_cost_limit": float(ceiling) if ceiling is not None else None,
            "spent_usd": settled + reserved,
            "frozen": frozen,
        }


_CONNECT_DIALOG_PLATFORMS = frozenset(
    {
        "vk",
        "telegram",
        "email",
        "yandex_disk",
        "mailru_cloud",
        "onec",
        "google_calendar",
        "yandex_calendar",
        "slack",
    }
)


def _connect_platform_for_workspace(prov: str, plat: str, spec: Any | None = None) -> str | None:
    if (
        prov in WORKSPACE_PROVIDER_IDS
        or prov == "email"
        or (spec is not None and getattr(spec, "platform", None) == "email")
        or plat == "email"
    ):
        return "email"
    if prov in _CONNECT_DIALOG_PLATFORMS:
        return prov
    if plat in _CONNECT_DIALOG_PLATFORMS:
        return plat
    return None


def _workspace_connection_issue_summary(c_state: str, err_code: str | None) -> str:
    code = str(err_code or "").strip().lower()
    if c_state == "reauth" or "reauth" in code or "expired" in code or "revoked" in code or "token" in code:
        return "Токен устарел или доступ отозван — переподключите сервис в один клик."
    if c_state in {"error", "failed", "invalid"} or code:
        return "Подключение не отвечает — проверьте и обновите доступ."
    return "Требуется повторная проверка подключения."


class TodayProjection:
    """Read-time «Сегодня» aggregator with isolated, bounded, permission-checked providers."""

    def __init__(
        self,
        *,
        workspace_id: int | None,
        user_id: int | None,
        perms: Any,
        scope: str = "mine",
        repository: Any | None = None,
        actor_states: dict[str, dict[str, str | None]] | None = None,
        include_dismissed: bool = False,
        now: datetime | None = None,
        tz: str | None = None,
        personal_connection_relevance: Callable[[str], Awaitable[bool]] | None = None,
    ):
        self.workspace_id = workspace_id if _positive_int(workspace_id) else None
        self.user_id = user_id if _positive_int(user_id) else None
        self.perms = perms
        self.scope = normalize_scope(scope)
        self.repo = repository or TodayRepository()
        self.actor_states = actor_states or {}
        self.include_dismissed = bool(include_dismissed)
        self.now = now or _utc_now()
        self.tz_name = str(tz or "").strip() or None
        self.personal_connection_relevance = personal_connection_relevance

    def _local_now(self) -> datetime:
        if not self.tz_name:
            return self.now
        try:
            zone = ZoneInfo(self.tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            return self.now
        if self.now.tzinfo is not None:
            return self.now.astimezone(zone)
        return self.now.replace(tzinfo=timezone.utc).astimezone(zone)

    def _apply_actor_state(
        self, items: list[dict[str, Any]], *, limit: int = PROVIDER_LIMIT
    ) -> tuple[list[dict[str, Any]], int]:
        visible: list[dict[str, Any]] = []
        hidden_count = 0
        for item in items:
            key = item.get("item_key") or ""
            meta = self.actor_states.get(key)
            state = meta.get("state") if isinstance(meta, dict) else None
            item["actor_state"] = state
            if not item.get("status_tone"):
                item["status_tone"] = status_tone(item.get("status_label"))
            if state in {"dismissed", "snoozed"} and not self.include_dismissed:
                hidden_count += 1
                continue
            visible.append(item)
        return visible[:limit], hidden_count

    async def build_brief_section(self, context: dict[str, Any] | None = None) -> TodaySection:
        section = TodaySection(key="brief", title=TODAY_SECTION_TITLES["brief"])
        payload: dict[str, Any] = {
            "lines": [],
            "notices": [],
            "chat_url": "/chat",
            "digests_url": "/digests/morning",
            "generated_at": "",
            "coverage": "Охват ограничен сохранёнными результатами.",
        }

        def finish() -> TodaySection:
            payload["status"] = section.status
            payload["reason"] = section.reason
            section.brief = payload
            return section

        if self.workspace_id is None or self.user_id is None:
            section.status = "not_configured"
            section.reason = "Выберите рабочее пространство для просмотра сводки дня."
            return finish()
        try:
            brief_data = await self.repo.brief(self.workspace_id, self.user_id, self.scope)
        except Exception:
            logger.warning("Today brief provider failed", exc_info=True)
            section.status = "unavailable"
            section.reason = "Сводка дня временно недоступна."
            return finish()
        if not brief_data or not isinstance(brief_data, dict) or brief_data.get("tenant_id") != self.workspace_id:
            section.status = "not_configured"
            section.reason = "Сводка дня появится после появления доступных данных пространства."
            return finish()

        payload["generated_at"] = _iso_or_empty(brief_data.get("created_at"))
        payload["time_label"] = _format_local_time(
            brief_data.get("created_at") or self.now,
            self._local_now().tzinfo,
        )
        payload["chat_url"] = "/chat"
        payload["digests_url"] = str(brief_data.get("href") or "/digests/morning")
        payload["lines"] = _today_brief_lines(brief_data, context or {})
        ctx = context or {}
        plan_items = ctx.get("today_plan") or []
        action_items = ctx.get("needs_action") or []
        social_count = int(brief_data.get("social_results") or 0)
        decisions_cnt = sum(1 for row in action_items if isinstance(row, dict) and row.get("action_kind") == "decision")
        replies_cnt = sum(1 for row in action_items if isinstance(row, dict) and row.get("action_kind") == "reply")
        active_plan_cnt = sum(1 for row in plan_items if isinstance(row, dict) and not row.get("is_done"))
        parts: list[str] = []
        if social_count:
            parts.append(f"собрано результатов соцмониторинга: {social_count}")
        if active_plan_cnt:
            parts.append(f"в плане на сегодня: {active_plan_cnt}")
        if replies_cnt:
            parts.append(f"ждут ответа: {replies_cnt}")
        if decisions_cnt:
            parts.append(f"на согласовании: {decisions_cnt}")
        if parts:
            joined = ", ".join(parts)
            payload["headline"] = joined[0].upper() + joined[1:] + "."
        else:
            payload["headline"] = str(
                brief_data.get("summary") or "По проверенным данным срочных событий не обнаружено."
            )
        notices = brief_data.get("notices")
        payload["notices"] = (
            [str(row) for row in notices if isinstance(row, str)][:3] if isinstance(notices, list) else []
        )
        payload["coverage"] = str(brief_data.get("marker_label") or "Охват ограничен сохранёнными результатами.")

        item = {
            "item_key": f"brief:{self.workspace_id}:{brief_data.get('id', 'today')}",
            "kind": "brief",
            "title": str(brief_data.get("title") or "Сводка дня"),
            "summary": str(brief_data.get("summary") or "")[:240],
            "href": payload["digests_url"],
            "chat_url": payload["chat_url"],
            "created_at": payload["generated_at"],
            "stale_or_unavailable": bool(brief_data.get("stale_or_unavailable", False)),
            "marker_label": str(brief_data.get("marker_label") or ""),
        }
        section.items, section.hidden_count = self._apply_actor_state([item])
        return finish()

    async def build_decisions_section(self) -> TodaySection:
        section = TodaySection(key="decisions", title=TODAY_SECTION_TITLES["decisions"])
        if self.workspace_id is None or self.user_id is None:
            return section
        can_actions = _can(self.perms, "botaction", "view") or _can(self.perms, "scheduling.action", "view")
        can_comms = _can(self.perms, "comms.message", "view") or _can(self.perms, "outboxmessage", "view")
        if not can_actions and not can_comms:
            section.status = "denied"
            section.reason = "Для вашей роли просмотр ожидающих решений не разрешён."
            return section

        items: list[dict[str, Any]] = []
        errors: list[str] = []

        if can_actions:
            try:
                action_items: list[dict[str, Any]] = []
                for row in await self.repo.pending_actions(self.workspace_id, limit=PROVIDER_LIMIT):
                    if getattr(row, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(row, "id", None)
                    ):
                        continue
                    approved_uid = getattr(row, "approved_user_id", None)
                    if self.scope == "mine" and approved_uid is not None and approved_uid != self.user_id:
                        continue
                    status_name = str(
                        getattr(getattr(row, "status", None), "name", None) or getattr(row, "status", "")
                    ).upper()
                    if status_name not in {"PENDING", "APPROVED"}:
                        continue
                    cap = str(getattr(row, "capability", None) or "social.legacy")
                    raw_payload = getattr(row, "payload", None)
                    payload_dict = raw_payload if isinstance(raw_payload, dict) else {}
                    recipient = str(
                        payload_dict.get("destination_id")
                        or payload_dict.get("recipient")
                        or ("Рабочий чат" if "telegram" in cap else "Рабочее пространство")
                    )[:120]
                    preview_text = str(payload_dict.get("text") or "")[:300]
                    can_update_action = (
                        _can(self.perms, "botaction", "update")
                        or _can(self.perms, "scheduling.action", "update")
                        or _is_manager_role(self.perms)
                    )
                    can_direct_action = status_name == "PENDING" and can_update_action
                    action_items.append(
                        {
                            "item_key": f"decision:action:{self.workspace_id}:{row.id}",
                            "kind": "action",
                            "id": row.id,
                            "title": f"Действие #{row.id} ({cap})",
                            "summary": (
                                "Ожидает подтверждения перед выполнением"
                                if status_name == "PENDING"
                                else "Подтверждено, ожидает запуска"
                            ),
                            "origin_label": f"Результат агента · {cap}",
                            "recipient": recipient,
                            "preview_text": preview_text,
                            "payload_hash": str(getattr(row, "payload_hash", None) or ""),
                            "hash_field_name": "payload_hash",
                            "approve_url": f"/web/actions/{row.id}/approve" if can_direct_action else "",
                            "reject_url": f"/web/actions/{row.id}/reject" if can_direct_action else "",
                            "status_label": "Ждёт подтверждения" if status_name == "PENDING" else "Готово к запуску",
                            "href": f"/actions/{row.id}",
                            "chat_url": "/chat?" + urlencode({"action_id": row.id}),
                            "created_at": _iso_or_empty(getattr(row, "created_at", None)),
                            "stale_or_unavailable": False,
                            "marker_label": "",
                        }
                    )
                    if len(action_items) >= PROVIDER_LIMIT:
                        break
                items.extend(action_items)
            except Exception:
                errors.append("actions")
                logger.warning("Today pending_actions provider failed", exc_info=True)

            try:
                command_items: list[dict[str, Any]] = []
                # F6: repository injection supplies the same authorized projection
                # as the inbox. There is no raw ledger fallback in Today.
                today_decisions = await self.repo.command_decisions(
                    self.workspace_id,
                    self.user_id,
                    self.perms,
                    self.scope,
                    self.now,
                )
                for decision in today_decisions:
                    if decision.get("tenant_id") != self.workspace_id:
                        continue
                    if self.scope == "mine" and decision.get("requester_user_id") != self.user_id:
                        continue
                    cmd_hash = str(decision.get("payload_hash") or "")
                    can_direct_command = bool(
                        cmd_hash
                        and decision.get("status") in {"pending", "unknown"}
                        and (
                            _can(self.perms, "botaction", "update")
                            or _can(self.perms, "scheduling.action", "update")
                            or _is_manager_role(self.perms)
                        )
                    )
                    command_items.append(
                        {
                            "item_key": f"decision:command:{self.workspace_id}:{decision['id']}",
                            "kind": "command",
                            "id": decision["id"],
                            "title": decision["title"],
                            "summary": decision["summary"],
                            "origin_label": "Запрос на согласование",
                            "recipient": str(
                                decision.get("target_label") or decision.get("channel") or "Рабочее пространство"
                            )[:120],
                            "preview_text": str(decision.get("summary") or "")[:300],
                            "hash_field_name": "expected_payload_hash",
                            "approve_url": f"/web/commands/{decision['id']}/approve" if can_direct_command else "",
                            "reject_url": f"/web/commands/{decision['id']}/reject" if can_direct_command else "",
                            "status_label": decision["status_label"],
                            "href": "/commands",
                            "authoritative_url": decision["authoritative_url"],
                            "chat_url": "/chat",
                            "created_at": decision["freshness"]["updated_at"],
                            "stale_or_unavailable": decision["status"] == "unknown",
                            "marker_label": "Статус не подтверждён" if decision["status"] == "unknown" else "",
                            "payload_hash": decision["payload_hash"],
                            "redacted": False,
                        }
                    )
                    if len(command_items) >= PROVIDER_LIMIT:
                        break
                items.extend(command_items)
            except Exception:
                errors.append("commands")
                logger.warning("Today pending_commands provider failed", exc_info=True)

        if can_comms:
            try:
                outbox_items: list[dict[str, Any]] = []
                for out in await self.repo.pending_outbox(self.workspace_id, limit=PROVIDER_LIMIT):
                    if getattr(out, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(out, "id", None)
                    ):
                        continue
                    author_uid = getattr(out, "author_id", None)
                    if self.scope == "mine" and author_uid is not None and author_uid != self.user_id:
                        continue
                    state = str(getattr(out, "state", "")).lower()
                    if state not in {"draft", "validated"}:
                        continue
                    subj = str(getattr(out, "subject_encrypted", None) or f"Исходящее сообщение #{out.id}")[:120]
                    outbox_items.append(
                        {
                            "item_key": f"decision:outbox:{self.workspace_id}:{out.id}",
                            "kind": "outbox",
                            "id": out.id,
                            "title": subj,
                            "summary": "Подготовлено к отправке — ожидает проверки и одобрения",
                            "origin_label": "Исходящее сообщение",
                            "recipient": str(getattr(out, "recipient_encrypted", None) or "Получатель")[:120],
                            "preview_text": "",
                            "status_label": "Черновик исходящего",
                            "href": "/communications?tab=outbox",
                            "chat_url": "/chat",
                            "created_at": _iso_or_empty(getattr(out, "created_at", None)),
                            "stale_or_unavailable": False,
                            "marker_label": "",
                        }
                    )
                    if len(outbox_items) >= PROVIDER_LIMIT:
                        break
                items.extend(outbox_items)
            except Exception:
                errors.append("outbox")
                logger.warning("Today pending_outbox provider failed", exc_info=True)

        section.items, section.hidden_count = self._apply_actor_state(items, limit=DECISIONS_LIMIT)
        if errors and not section.items:
            section.status = "unavailable"
            section.reason = "Не удалось загрузить ожидающие решения. Повторите попытку позже."
        elif errors:
            section.reason = "Часть источников решений временно недоступна."
        return section

    async def build_today_plan_section(self) -> TodaySection:
        section = TodaySection(key="today_plan", title=TODAY_SECTION_TITLES["today_plan"])
        if self.workspace_id is None or self.user_id is None:
            return section
        can_planner = _can(self.perms, "plannertask", "view") or _can(self.perms, "planner.task", "view")
        can_followups = _can(self.perms, "agenttask", "view") or _can(self.perms, "scheduling.task", "view")
        if not can_planner and not can_followups:
            section.status = "denied"
            section.reason = "Для вашей роли просмотр плана и запусков не разрешён."
            return section

        items: list[dict[str, Any]] = []
        errors: list[str] = []
        local_now = self._local_now()
        today_date = local_now.date()
        is_mgr = _is_manager_role(self.perms)

        if can_planner:
            try:
                planner_kwargs = (
                    dict(view=self.scope, now=self.now, tz=self.tz_name)
                    if isinstance(self.repo, TodayRepository)
                    else {}
                )
                for ptask in await self.repo.planner_tasks(self.workspace_id, limit=PROVIDER_LIMIT, **planner_kwargs):
                    if getattr(ptask, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(ptask, "id", None)
                    ):
                        continue
                    owner_id = getattr(ptask, "owner_user_id", None)
                    assignee_id = getattr(ptask, "assignee_id", None)
                    is_own = getattr(ptask, "scope_matched", False) or self.user_id in {owner_id, assignee_id}
                    if not is_own and (self.scope == "mine" or not is_mgr):
                        continue
                    status = str(getattr(ptask, "status", "todo")).lower()
                    if status not in {"todo", "in_progress", "done"}:
                        continue
                    is_done = status == "done"
                    completed_dt = None
                    if is_done:
                        if not is_own:
                            continue
                        completed_raw = getattr(ptask, "completed_at", None) or getattr(ptask, "updated_at", None)
                        if isinstance(completed_raw, datetime):
                            completed_dt = _to_local_dt(completed_raw, local_now.tzinfo)
                            completed_day = completed_dt.date() if completed_dt else None
                        elif isinstance(completed_raw, date):
                            completed_day = completed_raw
                        else:
                            completed_day = None
                        if completed_day != today_date:
                            continue
                    source_unavail = False
                    schedule = ptask
                    if getattr(ptask, "recurrence_source", "planner") != "planner":
                        try:
                            schedule_reader = getattr(self.repo, "planner_schedule", None)
                            schedule = await schedule_reader(ptask.id) if schedule_reader is not None else None
                        except Exception:
                            schedule = None
                        source_unavail = schedule is None
                    due_d = (
                        getattr(schedule, "due_date", None)
                        if schedule is not None
                        else getattr(ptask, "due_date", None)
                    )
                    due_at = (
                        getattr(schedule, "due_at", None) if schedule is not None else getattr(ptask, "due_at", None)
                    )
                    due_at_local = _to_local_dt(due_at, local_now.tzinfo) if isinstance(due_at, datetime) else None
                    due_day = due_d or (due_at_local.date() if due_at_local is not None else None)
                    from app.services.workspace.today_agenda import describe

                    agenda = describe(ptask, schedule, local_now)
                    if agenda is None and not is_done:
                        continue
                    is_overdue = bool(agenda and agenda["agenda_bucket"] == "overdue")
                    next_run = _to_local_dt(getattr(ptask, "trigger_next", None), local_now.tzinfo)
                    scheduled_today = (
                        getattr(ptask, "trigger_enabled", False)
                        and next_run is not None
                        and next_run.date() == today_date
                    )
                    if is_done:
                        time_label = completed_dt.strftime("%H:%M") if completed_dt is not None else "—"
                        summary = "✓ Закрыта сегодня"
                    elif is_overdue:
                        time_label = due_at_local.strftime("%H:%M") if due_day == today_date and due_at_local else "—"
                        summary = f"Просрочено · {due_day.strftime('%d.%m')}"
                    elif due_day == today_date and due_at_local is not None:
                        time_label = due_at_local.strftime("%H:%M")
                        summary = "Срок задачи"
                    elif scheduled_today:
                        time_label = next_run.strftime("%H:%M")
                        summary = f"По расписанию · запуск в {time_label}"
                    else:
                        time_label = "—"
                        summary = "Срок задачи"
                    title = str(
                        getattr(ptask, "title_encrypted", None)
                        or getattr(ptask, "title", None)
                        or f"Задача #{ptask.id}"
                    )[:140]
                    is_paused = bool(getattr(ptask, "paused_at", None))
                    visibility = str(getattr(ptask, "visibility", "private") or "private")
                    is_team = visibility in {"shared", "workspace"} or not is_own
                    items.append(
                        {
                            "item_key": f"plan:{'task' if getattr(ptask, 'canonical_task', False) else 'planner'}:{self.workspace_id}:{ptask.id}",
                            **(
                                agenda
                                or {
                                    "canonical": bool(getattr(ptask, "canonical_task", False)),
                                    "completed_sort": completed_dt.timestamp() if completed_dt else 0,
                                    "task_status": status,
                                    "is_paused": is_paused,
                                    "visibility": visibility,
                                    "is_team": is_team,
                                    "task_version": getattr(ptask, "version", 0),
                                    "can_reopen": bool(
                                        is_done
                                        and getattr(ptask, "completed_at", None) is not None
                                        and getattr(ptask, "may_reopen", False)
                                        and not getattr(ptask, "recurrence", None)
                                        and not getattr(ptask, "trigger_exists", False)
                                        and completed_day == today_date
                                    ),
                                }
                            ),
                            "is_team": is_team,
                            "kind": "planner_task",
                            "id": ptask.id,
                            "title": title,
                            "time_label": time_label,
                            "is_done": is_done,
                            "summary": summary,
                            "status_label": (
                                "Закрыта сегодня"
                                if is_done
                                else (
                                    "Источник недоступен"
                                    if source_unavail
                                    else (
                                        "Приостановлена"
                                        if is_paused
                                        else (
                                            "Просрочено"
                                            if is_overdue
                                            else ("В работе" if status == "in_progress" else "К выполнению")
                                        )
                                    )
                                )
                            ),
                            "action_label": "Открыть →",
                            "href": (
                                f"/web/tasks/{ptask.id}"
                                if getattr(ptask, "canonical_task", False)
                                else f"/planner/{ptask.id}/edit"
                            ),
                            "chat_url": (
                                f"/web/chat?conversation=task:{ptask.id}"
                                if getattr(ptask, "canonical_task", False)
                                and not is_done
                                and getattr(self.perms, "can_open_chat", False)
                                else "/chat"
                            ),
                            "created_at": _iso_or_empty(due_at or due_d or next_run),
                            "stale_or_unavailable": source_unavail,
                            "marker_label": "Внешний источник повторения недоступен" if source_unavail else "",
                        }
                    )
            except Exception:
                errors.append("planner")
                logger.warning("Today planner_tasks provider failed", exc_info=True)

            cal_reader = getattr(self.repo, "today_calendar_events", None)
            if callable(cal_reader):
                try:
                    zone = local_now.tzinfo or timezone.utc
                    day_start = datetime.combine(today_date, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
                    day_end = day_start + timedelta(days=1)
                    for ev in await cal_reader(
                        self.workspace_id,
                        day_start,
                        day_end,
                        tz_name=self.tz_name or "Europe/Moscow",
                    ):
                        ev_time = str(ev.get("time") or "").strip() or "—"
                        ev_provider = str(ev.get("provider") or "Календарь")
                        items.append(
                            {
                                "item_key": f"plan:calendar:{self.workspace_id}:{ev.get('id', 'ev')}",
                                "kind": "calendar_event",
                                "id": ev.get("id"),
                                "title": str(ev.get("title") or "Событие")[:140],
                                "time_label": ev_time,
                                "is_done": False,
                                "summary": f"Событие · {ev_provider}",
                                "status_label": "Событие",
                                "action_label": "Открыть →",
                                "href": "/tasks/calendar",
                                "chat_url": "/chat",
                                "created_at": today_date.isoformat(),
                                "stale_or_unavailable": False,
                                "marker_label": "",
                            }
                        )
                except Exception:
                    logger.warning("Today calendar_events provider failed", exc_info=True)

        if can_followups:
            try:
                from app.services.communications.followups import followup_evidence_url

                for fup in await self.repo.followups(self.workspace_id, limit=PROVIDER_LIMIT):
                    if getattr(fup, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(fup, "id", None)
                    ):
                        continue
                    boundary = str(getattr(fup, "data_boundary", None) or "cloud")
                    title = str(getattr(fup, "title", None) or f"Напоминание #{fup.id}")[:140]
                    note = str(getattr(fup, "extraction_limit_note", None) or "")
                    items.append(
                        {
                            "item_key": f"plan:followup:{self.workspace_id}:{fup.id}",
                            "kind": "followup",
                            "id": fup.id,
                            "title": title,
                            "time_label": "—",
                            "is_done": False,
                            "summary": str(getattr(fup, "excerpt", None) or "Контроль договорённости")[:180],
                            "status_label": "Договорённость",
                            "action_label": "Открыть →",
                            "href": followup_evidence_url(boundary, fup.id),
                            "chat_url": "/chat?"
                            + urlencode(
                                {
                                    "context_type": "followup",
                                    "context_id": str(fup.id),
                                    "boundary": boundary,
                                }
                            ),
                            "created_at": _iso_or_empty(getattr(fup, "created_at", None)),
                            "stale_or_unavailable": bool(note),
                            "marker_label": note[:100] if note else "",
                        }
                    )
            except Exception:
                errors.append("followups")
                logger.warning("Today followups provider failed", exc_info=True)

        from app.services.workspace.today_agenda import pack_agenda

        # Legacy callers of today_plan keep its time-limited contract. New agenda includes
        # open upcoming/no-deadline tasks and separates personal snoozes from completed work.
        section.meta = {
            "agenda": pack_agenda(items, self.actor_states, include_hidden=self.include_dismissed),
            "has_dismissed": any(
                self.actor_states.get(i.get("item_key"), {}).get("state") == "dismissed" for i in items
            ),
        }
        plan_items = [
            i for i in items if i.get("agenda_bucket", "today") in {"today", "overdue"} or i.get("stale_or_unavailable")
        ]
        plan_items.sort(
            key=lambda r: (
                bool(r.get("is_done")),
                r.get("time_label") in (None, "", "—"),
                r.get("time_label") or "99:99",
            )
        )
        section.items, section.hidden_count = self._apply_actor_state(plan_items)
        if errors and not (section.items or any(section.meta["agenda"].values())):
            section.status = "unavailable"
            section.reason = "Не удалось загрузить план на сегодня."
        elif errors:
            section.reason = "Часть элементов плана временно недоступна."
        return section

    async def build_awaiting_reply_section(self) -> TodaySection:
        section = TodaySection(key="awaiting_reply", title=TODAY_SECTION_TITLES["awaiting_reply"])
        if self.workspace_id is None or self.user_id is None:
            return section
        can_comms = (
            _can(self.perms, "comms.message", "view")
            or _can(self.perms, "unifiedmessage", "view")
            or _can(self.perms, "botaction", "view")
            or _can(self.perms, "scheduling.action", "view")
        )
        if not can_comms:
            section.status = "denied"
            section.reason = "Для вашей роли просмотр входящих диалогов не разрешён."
            return section

        try:
            import inspect

            try:
                unread_sig = inspect.signature(self.repo.unread_threads)
                accepts_user_id = "user_id" in unread_sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in unread_sig.parameters.values()
                )
            except TypeError:
                accepts_user_id = True
            if accepts_user_id:
                rows = await self.repo.unread_threads(self.workspace_id, limit=PROVIDER_LIMIT, user_id=self.user_id)
            else:
                rows = await self.repo.unread_threads(self.workspace_id, limit=PROVIDER_LIMIT)
        except Exception:
            logger.warning("Today unread_threads provider failed", exc_info=True)
            section.status = "unavailable"
            section.reason = "Входящие диалоги временно недоступны."
            return section

        from app.services.communications.triage import InboxItemUnavailable, triage_thread_record

        local_now = self._local_now()
        today_date = local_now.date()
        can_view_contact = _can(self.perms, "contact", "view")
        standings = {}
        ids = {th.contact_id for th in rows if _positive_int(getattr(th, "contact_id", None))}
        if can_view_contact and ids and hasattr(self.repo, "contact_standings"):
            standings = await self.repo.contact_standings(self.workspace_id, ids)
        items: list[dict[str, Any]] = []
        for th in rows:
            try:
                if getattr(th, "tenant_id", None) != self.workspace_id or not _positive_int(getattr(th, "id", None)):
                    continue
                if bool(getattr(th, "is_archived", False)):
                    continue
                unread = int(getattr(th, "unread_count", 0) or 0)
                if unread <= 0:
                    continue
                if getattr(th, "last_direction", None) == "outbound":
                    continue
                triaged = triage_thread_record(
                    th,
                    tenant_id=self.workspace_id,
                    user_id=self.user_id,
                    can_view_contact=can_view_contact,
                    standing=standings.get(getattr(th, "contact_id", None), "normal"),
                )
                if triaged.category == "fyi":
                    continue
                if triaged.basis == "user_override" and triaged.category in {"fyi", "can_wait"}:
                    continue
                channel = str(getattr(th, "channel", "email") or "email")
                channel_label = CHANNEL_LABELS.get(channel, channel.upper())
                subject = str(
                    getattr(th, "subject_encrypted", None) or getattr(th, "subject", None) or f"Диалог #{th.id}"
                )[:120]
                sender_name = str(getattr(th, "latest_inbound_sender", None) or subject)[:120]
                last_msg_at = getattr(th, "last_message_at", None)
                time_label = _format_local_time(last_msg_at, local_now.tzinfo, today_date=today_date)
                meta_parts = [
                    part for part in (subject if sender_name != subject else "", channel_label, time_label) if part
                ]
                unavail = bool(getattr(th, "is_unavailable", False) or getattr(th, "unavailable_at", None) is not None)
                items.append(
                    {
                        "item_key": f"reply:thread:{self.workspace_id}:{th.id}",
                        "provider": "communications.inbox_triage",
                        "kind": "thread",
                        "id": th.id,
                        "channel": channel,
                        "channel_label": channel_label,
                        "time_label": time_label,
                        "title": subject,
                        "sender_name": sender_name,
                        "avatar_initials": _initials(sender_name),
                        "inbound_message_id": getattr(th, "latest_inbound_message_id", None)
                        or getattr(th, "inbound_message_id", None),
                        "inbound_text": str(
                            getattr(th, "latest_inbound_text", None) or getattr(th, "inbound_text", None) or ""
                        )[:400],
                        "reply_url": "/web/communications/reply",
                        "action_label": "Ответить",
                        "summary": " · ".join(meta_parts) if meta_parts else f"{channel_label} · {unread} непрочит.",
                        "status_label": triaged.category_label,
                        "status_tone": {
                            "needs_reply": "accent",
                            "can_wait": "warn",
                            "uncertain": "warn",
                        }.get(triaged.category, "neutral"),
                        "triage_category": triaged.category,
                        "triage_label": triaged.category_label,
                        "triage_reason": triaged.reason,
                        "triage_basis": triaged.basis,
                        "is_model_fact": triaged.is_model_fact,
                        "recommended_priority": triaged.recommended_priority,
                        "priority_basis": triaged.priority_basis,
                        "data_boundary": triaged.data_boundary,
                        "authoritative_ref": triaged.authoritative_ref,
                        "proposals": [p.to_dict() for p in triaged.proposals],
                        "href": f"/communications?thread_id={th.id}",
                        "chat_url": "/chat?"
                        + urlencode(
                            {
                                "context_type": "communication",
                                "context_id": str(th.id),
                                "boundary": "cloud",
                            }
                        ),
                        "created_at": _iso_or_empty(last_msg_at),
                        "stale_or_unavailable": unavail,
                        "marker_label": "Источник недоступен (только метаданные)" if unavail else "",
                    }
                )
            except InboxItemUnavailable:
                continue
            except Exception:
                logger.warning(
                    "Today awaiting_reply skipped thread %s after triage error",
                    getattr(th, "id", None),
                    exc_info=True,
                )
                continue
        section.items, section.hidden_count = self._apply_actor_state(items)
        return section

    async def build_needs_action_section(self) -> TodaySection:
        """One card for two similar queues: approvals/decisions and incoming replies."""
        decisions = await self.build_decisions_section()
        replies = await self.build_awaiting_reply_section()
        section = TodaySection(key="needs_action", title=TODAY_SECTION_TITLES["needs_action"])

        items: list[dict[str, Any]] = []
        for source, action_kind, action_label in (
            (decisions, "decision", "Решить"),
            (replies, "reply", "Ответить"),
        ):
            for raw in source.items:
                item = dict(raw)
                item["action_kind"] = action_kind
                item["action_label"] = action_label
                items.append(item)

        section.items = items[: DECISIONS_LIMIT + PROVIDER_LIMIT]
        section.hidden_count = decisions.hidden_count + replies.hidden_count
        section.meta = {
            "decisions_hidden_count": decisions.hidden_count,
            "replies_hidden_count": replies.hidden_count,
            "decisions_status": decisions.status,
            "replies_status": replies.status,
            "decisions_reason": decisions.reason,
            "replies_reason": replies.reason,
        }
        reasons = [row.reason for row in (decisions, replies) if row.reason]
        if decisions.status == "denied" and replies.status == "denied":
            section.status = "denied"
            section.reason = "Для вашей роли просмотр действий и входящих запросов не разрешён."
        elif not section.items and decisions.status == "unavailable" and replies.status == "unavailable":
            section.status = "unavailable"
            section.reason = "Не удалось загрузить запросы на действия. Повторите попытку позже."
        elif reasons:
            section.reason = " ".join(reasons)
        return section

    async def build_attention_section(self) -> TodaySection:
        section = TodaySection(key="attention", title=TODAY_SECTION_TITLES["attention"])
        if self.workspace_id is None or self.user_id is None:
            return section

        items: list[dict[str, Any]] = []
        errors: list[str] = []

        if hasattr(self.repo, "quota_alerts"):
            try:
                for event in await self.repo.quota_alerts(self.user_id):
                    items.append(
                        {
                            "item_key": f"attention:quota:{self.workspace_id}:{event.id}",
                            "kind": "quota",
                            "title": event.title,
                            "summary": event.message,
                            "status_label": "Лимиты",
                            "href": f"/notifications/open/{event.id}",
                            "created_at": event.created_at.isoformat(),
                            "stale_or_unavailable": event.severity == "action_required",
                        }
                    )
            except Exception:
                errors.append("quota")
                logger.warning("Today personal quota provider unavailable")

        # 1. Configured personal connections that stopped working or need reauthorization
        has_live_overview = hasattr(self.repo, "personal_connections_overview")
        try:
            platform_labels = {"vk": "ВКонтакте", "telegram": "Telegram"}
            conn_rows = (
                await self.repo.personal_connections_overview(self.user_id)
                if has_live_overview
                else await self.repo.personal_connections(self.user_id)
            )
            for status in conn_rows:
                plat = getattr(status, "platform", None)
                state = getattr(status, "state", None)
                if plat not in platform_labels:
                    continue
                # Show only already-configured connections that actually need reauthorization.
                if state != "reauth" and not (
                    state in {"renewable", "renewal_unverified"} and bool(getattr(status, "needs_action", False))
                ):
                    continue
                if not has_live_overview and (
                    not getattr(status, "needs_action", False) or not getattr(status, "can_connect", False)
                ):
                    continue
                # Apply workspace relevance before personal hiding and the bounded
                # list. An unrelated status must not consume a slot or count as local work.
                if self.personal_connection_relevance and not await self.personal_connection_relevance(plat):
                    continue
                label = platform_labels[plat]
                can_connect = bool(getattr(status, "can_connect", True))
                if state == "reauth":
                    title = f"{label} · токен истёк"
                    summary = "Срок авторизации истёк. Войдите повторно в один клик, чтобы возобновить сбор."
                    status_label = "Переавторизация"
                    action_label = "Войти повторно"
                else:
                    title = f"{label} · требуется обновление доступа"
                    summary = getattr(status, "detail", "") or (
                        "Доступ нужно подтвердить повторно, чтобы сервис продолжал работать без сбоев."
                    )
                    status_label = "Обновить доступ"
                    action_label = "Переподключить"
                items.append(
                    {
                        "item_key": f"attention:personal_conn:{self.workspace_id}:{self.user_id}:{plat}:{state}",
                        "kind": "personal_connection",
                        "platform": plat,
                        "connect_platform": plat if can_connect else "",
                        "connect_state": "renew" if can_connect else "",
                        "connect_title": label,
                        "service_label": label,
                        "title": title,
                        "summary": summary,
                        "status_label": status_label,
                        "action_label": action_label,
                        "action_icon": "refresh",
                        "href": "/settings?tab=connections",
                        "chat_url": "/chat",
                        "created_at": "",
                        "stale_or_unavailable": True,
                        "marker_label": "Требуется повторный вход",
                    }
                )
        except Exception:
            errors.append("personal_connections")
            logger.warning("Today personal_connections provider failed", exc_info=True)

        # 2. Configured workspace connections that currently fail or require reauthorization
        can_ws_conn = (
            _is_manager_role(self.perms)
            or _can(self.perms, "source", "view")
            or _can(self.perms, "collection.source", "view")
        )
        if can_ws_conn:
            try:
                for conn in await self.repo.workspace_connections(self.workspace_id, limit=PROVIDER_LIMIT):
                    if getattr(conn, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(conn, "id", None)
                    ):
                        continue
                    prov = str(getattr(conn, "provider_id", None) or getattr(conn, "provider_code", None) or "").lower()
                    plat = str(getattr(conn, "platform", None) or "").lower()
                    spec = PROVIDERS.get(prov)
                    c_state = str(getattr(conn, "state", "verified") or "verified").lower()
                    err_code = getattr(conn, "last_error_code", None)
                    if c_state == "verified" and not err_code:
                        continue
                    label = str(
                        getattr(conn, "display_name", None)
                        or getattr(conn, "label", None)
                        or (getattr(spec, "label", None) if spec is not None else None)
                        or getattr(conn, "provider_code", None)
                        or f"Подключение #{conn.id}"
                    )[:100]
                    connect_plat = _connect_platform_for_workspace(prov, plat, spec)
                    items.append(
                        {
                            "item_key": f"attention:ws_conn:{self.workspace_id}:{conn.id}",
                            "kind": "workspace_connection",
                            "id": conn.id,
                            "platform": connect_plat or prov or plat,
                            "connect_provider": "gmail" if prov == "gmail_api" else prov,
                            "connect_platform": connect_plat or "",
                            "connect_state": "renew" if connect_plat else "",
                            "connect_title": label,
                            "service_label": label,
                            "title": f"{label} · требуется переподключение",
                            "summary": _workspace_connection_issue_summary(c_state, err_code),
                            "status_label": "Сбой подключения",
                            "action_label": "Переподключить" if connect_plat else "Проверить",
                            "action_icon": "refresh",
                            "href": "/settings?tab=connections",
                            "chat_url": "/chat",
                            "created_at": _iso_or_empty(getattr(conn, "updated_at", None)),
                            "stale_or_unavailable": True,
                            "marker_label": "Интеграция недоступна",
                        }
                    )
            except Exception:
                errors.append("workspace_connections")
                logger.warning("Today workspace_connections provider failed", exc_info=True)

        # 3. Failed or uncertain digest / outbox deliveries
        can_digests = _can(self.perms, "digestrun", "view") or _can(self.perms, "notifications.digest_run", "view")
        if can_digests:
            try:
                from app.services.digest.checkpoints import validate_checkpoint
                from app.services.digest.delivery_outcomes import summarize_delivery

                for run in await self.repo.digest_runs(self.workspace_id, limit=PROVIDER_LIMIT):
                    if getattr(run, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(run, "id", None)
                    ):
                        continue
                    deliv_state = getattr(run, "delivery_state", None)
                    if isinstance(deliv_state, dict):
                        try:
                            checkpoint = validate_checkpoint(deliv_state)
                            if checkpoint["run_id"] != run.id or checkpoint["tenant_id"] != self.workspace_id:
                                d_status = "unknown"
                            else:
                                d_status = summarize_delivery(checkpoint)["status"]
                        except (KeyError, TypeError, ValueError):
                            d_status = "unknown"
                    else:
                        raw_st = str(getattr(run, "status", "")).lower()
                        d_status = raw_st if raw_st in {"failed", "partial", "unknown"} else "ok"
                    if d_status not in {"failed", "partial", "unknown"}:
                        continue
                    items.append(
                        {
                            "item_key": f"attention:digest_delivery:{self.workspace_id}:{run.id}",
                            "kind": "digest_delivery",
                            "id": run.id,
                            "title": f"Доставка дайджеста #{run.id}",
                            "summary": (
                                "Статус доставки не подтверждён"
                                if d_status == "unknown"
                                else ("Доставлен частично" if d_status == "partial" else "Ошибка доставки дайджеста")
                            ),
                            "status_label": "Не подтверждено" if d_status == "unknown" else "Сбой доставки",
                            "href": "/digests#delivery",
                            "chat_url": "/chat",
                            "created_at": _iso_or_empty(getattr(run, "created_at", None)),
                            "stale_or_unavailable": True,
                            "marker_label": "Требует проверки доставки",
                        }
                    )
            except Exception:
                errors.append("digest_deliveries")
                logger.warning("Today digest_runs delivery provider failed", exc_info=True)

        can_comms = _can(self.perms, "comms.message", "view") or _can(self.perms, "outboxmessage", "view")
        if can_comms:
            try:
                for out in await self.repo.pending_outbox(self.workspace_id, limit=PROVIDER_LIMIT):
                    if getattr(out, "tenant_id", None) != self.workspace_id or not _positive_int(
                        getattr(out, "id", None)
                    ):
                        continue
                    author_uid = getattr(out, "author_id", None)
                    if self.scope == "mine" and author_uid is not None and author_uid != self.user_id:
                        continue
                    state = str(getattr(out, "state", "")).lower()
                    if state not in {"failed", "uncertain_delivery"}:
                        continue
                    subj = str(getattr(out, "subject_encrypted", None) or f"Исходящее #{out.id}")[:120]
                    items.append(
                        {
                            "item_key": f"attention:outbox_delivery:{self.workspace_id}:{out.id}",
                            "kind": "outbox_delivery",
                            "id": out.id,
                            "title": f"Исходящее: {subj}",
                            "summary": (
                                "Статус отправки не подтверждён — проверьте перед повтором"
                                if state == "uncertain_delivery"
                                else "Отправка завершилась с ошибкой"
                            ),
                            "status_label": "Не подтверждено" if state == "uncertain_delivery" else "Ошибка отправки",
                            "href": "/communications?tab=outbox",
                            "chat_url": "/chat",
                            "created_at": _iso_or_empty(
                                getattr(out, "updated_at", None) or getattr(out, "created_at", None)
                            ),
                            "stale_or_unavailable": True,
                            "marker_label": (
                                "Неопределённый статус отправки" if state == "uncertain_delivery" else "Сбой отправки"
                            ),
                        }
                    )
            except Exception:
                errors.append("outbox_deliveries")
                logger.warning("Today outbox delivery provider failed", exc_info=True)

        # 4. Budget limit alerts
        if _is_manager_role(self.perms):
            try:
                b_status = await self.repo.budget_status(self.workspace_id)
                if isinstance(b_status, dict) and b_status.get("tenant_id") == self.workspace_id:
                    limit_usd = b_status.get("daily_cost_limit")
                    spent_usd = float(b_status.get("spent_usd") or 0.0)
                    if isinstance(limit_usd, (int, float)) and limit_usd > 0 and spent_usd >= limit_usd * 0.8:
                        reached = spent_usd >= limit_usd
                        items.append(
                            {
                                "item_key": f"attention:budget:{self.workspace_id}:{self.now.date().isoformat()}",
                                "kind": "budget",
                                "title": (
                                    "Дневной лимит LLM исчерпан"
                                    if reached
                                    else "Расход LLM приблизился к дневному лимиту"
                                ),
                                "summary": f"Использовано ${spent_usd:.2f} из ${limit_usd:.2f}",
                                "status_label": "Лимит исчерпан" if reached else "Почти исчерпан",
                                "href": "/web/settings?tab=tariff#workspace-limits",
                                "chat_url": "/chat",
                                "created_at": self.now.date().isoformat(),
                                "stale_or_unavailable": reached,
                                "marker_label": "Лимит бюджета",
                            }
                        )
            except Exception:
                errors.append("budget")
                logger.warning("Today budget provider failed", exc_info=True)

        section.items, section.hidden_count = self._apply_actor_state(items)
        if errors and not section.items:
            section.status = "unavailable"
            section.reason = "Сигналы внимания временно недоступны."
        elif errors:
            section.reason = "Часть сигналов внимания временно недоступна."
        return section

    async def build_recent_results_section(self, merged_results: list[dict[str, Any]] | None = None) -> TodaySection:
        section = TodaySection(key="recent_results", title=TODAY_SECTION_TITLES["recent_results"])
        can_analyses = _can(self.perms, "aianalytics", "view") or _can(self.perms, "analysis.result", "view")
        can_digests = _can(self.perms, "digestrun", "view") or _can(self.perms, "notifications.digest_run", "view")
        if not can_analyses and not can_digests:
            section.status = "denied"
            section.reason = "Для вашей роли просмотр результатов не разрешён."
            return section
        raw_items: list[dict[str, Any]] = []
        for idx, res in enumerate((merged_results or [])[:PROVIDER_LIMIT]):
            if not isinstance(res, dict):
                continue
            rid = res.get("id", idx)
            kind = str(res.get("kind") or "analysis")
            incomplete = bool(res.get("analysis_incomplete", False))
            deliv = res.get("delivery_status")
            raw_items.append(
                {
                    "item_key": f"result:{kind}:{self.workspace_id or 0}:{rid}",
                    "kind": kind,
                    "id": rid,
                    "title": str(res.get("title") or "Результат"),
                    "summary": str(res.get("summary") or ""),
                    "href": str(res.get("href") or ("/digests" if kind == "digest" else f"/analytics/{rid}")),
                    "chat_url": ("/chat?" + urlencode({"result_id": str(rid)}) if kind == "analysis" else "/chat"),
                    "created_at": _iso_or_empty(res.get("created_at")),
                    "source_name": res.get("source_name"),
                    "period_label": res.get("period_label"),
                    "delivery_status": deliv,
                    "analysis_incomplete": incomplete,
                    "stale_or_unavailable": incomplete
                    or deliv in {"Доставлен частично", "Не доставлен", "Статус доставки не подтверждён"},
                    "marker_label": "Неполный охват" if incomplete else (str(deliv) if deliv else ""),
                }
            )
        section.items, section.hidden_count = self._apply_actor_state(raw_items)
        return section

    async def snapshot(self, *, merged_results: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Compute all five Today sections in canonical order with per-provider failure isolation."""
        needs_action = await self.build_needs_action_section()
        today_plan = await self.build_today_plan_section()
        attention = await self.build_attention_section()
        brief = await self.build_brief_section(
            context={
                "needs_action": needs_action.items,
                "today_plan": today_plan.items,
                "attention": attention.items,
            }
        )
        recent_results = await self.build_recent_results_section(merged_results=merged_results)

        ordered = [brief, needs_action, today_plan, attention, recent_results]
        sections_by_key = {sec.key: sec.to_dict() for sec in ordered}
        # Read-only aliases keep the former decisions/replies contracts available to
        # callers that still read by_key, while the UI serves one combined card.
        combined = needs_action.to_dict()
        meta = needs_action.meta or {}
        decisions_hidden = int(meta.get("decisions_hidden_count") or 0)
        replies_hidden = int(meta.get("replies_hidden_count") or 0)
        for alias, kind, title, status_key, reason_key, hidden in (
            (
                "decisions",
                "decision",
                TODAY_SECTION_TITLES["decisions"],
                "decisions_status",
                "decisions_reason",
                decisions_hidden,
            ),
            (
                "awaiting_reply",
                "reply",
                TODAY_SECTION_TITLES["awaiting_reply"],
                "replies_status",
                "replies_reason",
                replies_hidden,
            ),
        ):
            items = [item for item in needs_action.items if item.get("action_kind") == kind]
            sections_by_key[alias] = {
                **combined,
                "key": alias,
                "title": title,
                "items": items,
                "count": len(items),
                "hidden_count": hidden,
                "status": meta.get(status_key) or combined["status"],
                "reason": meta.get(reason_key) or combined["reason"],
            }
        return {
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "scope": self.scope,
            "include_dismissed": self.include_dismissed,
            "section_order": list(TODAY_SECTION_ORDER),
            "sections": [sec.to_dict() for sec in ordered],
            "by_key": sections_by_key,
        }


def build_today_dock_context(
    snapshot: dict[str, Any] | None,
    recent_runs_24h: list[dict[str, Any]] | None = None,
    *,
    morning_brief: dict[str, Any] | None = None,
    memory_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build safe, permission-filtered question suggestions for the global Ask Agent dock on Today."""
    by_key = (snapshot or {}).get("by_key") or {}
    plan_items = [row for row in (by_key.get("today_plan") or {}).get("items") or [] if not row.get("is_done")]
    reply_items = list((by_key.get("awaiting_reply") or {}).get("items") or [])
    decision_items = list((by_key.get("decisions") or {}).get("items") or [])
    attention_items = list((by_key.get("attention") or {}).get("items") or [])
    runs = list(recent_runs_24h or [])

    suggestions: list[dict[str, str]] = []

    problem_run = next((r for r in runs if r.get("outcome") in {"failed", "partial"}), None)
    if problem_run:
        r_title = str(problem_run.get("title") or "Запуск")[:36]
        r_status = str(problem_run.get("outcome_label") or "с ограничением")
        suggestions.append(
            {
                "label": f"Разобрать сбой: {r_title}",
                "prompt": (
                    f"На странице «Сегодня» запуск «{problem_run.get('title', r_title)}» за последние 24 часа "
                    f"завершился со статусом «{r_status}». Объясни вероятную причину по доступным данным и предложи следующий шаг."
                ),
            }
        )

    if decision_items:
        dec = decision_items[0]
        d_title = str(dec.get("title") or "Решение")[:32]
        recipient = str(dec.get("recipient") or "рабочее пространство")
        suggestions.append(
            {
                "label": f"Проверить решение: {d_title}",
                "prompt": (
                    f"На странице «Сегодня» ждёт согласования «{dec.get('title', d_title)}» (получатель: {recipient}). "
                    "Поясни, что именно будет сделано при подтверждении и на что стоит обратить внимание перед решением."
                ),
            }
        )

    if reply_items:
        rep = reply_items[0]
        who = str(rep.get("sender_name") or rep.get("title") or "клиент")[:28]
        chan = str(rep.get("channel_label") or rep.get("channel") or "")
        subj = str(rep.get("title") or "")
        suggestions.append(
            {
                "label": f"Черновик ответа: {who}",
                "prompt": (
                    f"На дашборде «Сегодня» ждёт ответа обращение от «{who}»"
                    + (f" ({chan})" if chan else "")
                    + (f" по теме «{subj}»" if subj and subj != who else "")
                    + ". Предложи 2 коротких варианта ответа: деловой и нейтрально-уточняющий."
                ),
            }
        )

    overdue_items = [row for row in plan_items if "просроч" in str(row.get("status_label") or "").casefold()]
    if overdue_items:
        titles = "; ".join(str(row.get("title") or "")[:40] for row in overdue_items[:3])
        suggestions.append(
            {
                "label": "Разобрать просроченные задачи",
                "prompt": (
                    f"На странице «Сегодня» есть просроченные задачи ({len(overdue_items)}): {titles}. "
                    "Помоги расставить приоритеты и предложи, что закрыть первым или перенести."
                ),
            }
        )
    elif plan_items:
        titles = "; ".join(str(row.get("title") or "")[:40] for row in plan_items[:3])
        suggestions.append(
            {
                "label": "Приоритеты плана на сегодня",
                "prompt": (
                    f"В моём плане на сегодня ({len(plan_items)}): {titles}. "
                    "Предложи оптимальный порядок действий на день."
                ),
            }
        )

    if attention_items:
        att = attention_items[0]
        a_title = str(att.get("title") or "Подключение")[:32]
        suggestions.append(
            {
                "label": f"Исправить: {a_title}",
                "prompt": (
                    f"На странице «Сегодня» показано предупреждение: «{att.get('title', a_title)}». "
                    "Подскажи пошагово, что проверить и как восстановить работу."
                ),
            }
        )

    if len(suggestions) < 4:
        suggestions.append(
            {
                "label": "Краткая выжимка дня",
                "prompt": (
                    "Сделай короткую практическую выжимку по странице «Сегодня»: "
                    f"в плане — {len(plan_items)}, ждут ответа — {len(reply_items)}, "
                    f"ждут решения — {len(decision_items)}, предупреждений — {len(attention_items)}. "
                    "С чего лучше начать прямо сейчас?"
                ),
            }
        )

    summary_parts = []
    if plan_items:
        summary_parts.append(f"план: {len(plan_items)}")
    if reply_items:
        summary_parts.append(f"ждут ответа: {len(reply_items)}")
    if decision_items:
        summary_parts.append(f"ждут решения: {len(decision_items)}")
    if attention_items:
        summary_parts.append(f"внимание: {len(attention_items)}")
    summary = " · ".join(summary_parts) if summary_parts else "Сегодня открытых срочных сигналов нет"

    brief_priorities = list((morning_brief or {}).get("priorities") or [])
    if brief_priorities:
        top_titles = "; ".join(str(p.get("title") or "")[:38] for p in brief_priorities[:3])
        suggestions.insert(
            0,
            {
                "label": "Разобрать топ-3 утреннего брифа",
                "prompt": (
                    f"Разбери топ-{len(brief_priorities)} приоритета из утреннего брифа на странице «Сегодня» ({top_titles}) "
                    "с учётом активных правил памяти пространства. Ничего не отправляй без моего подтверждения."
                ),
            },
        )
    team_mem = list((memory_rules or {}).get("team") or [])
    personal_mem = list((memory_rules or {}).get("personal") or [])
    if team_mem or personal_mem:
        suggestions.append(
            {
                "label": "Проверить правила памяти",
                "prompt": (
                    f"Какие активные правила командной ({len(team_mem)}) и личной ({len(personal_mem)}) памяти "
                    "сейчас влияют на мой утренний бриф и ответы?"
                ),
            }
        )

    return {
        "title": "Сегодня",
        "context_type": "page",
        "context_id": "today",
        "boundary": "cloud",
        "summary": summary,
        "suggestions": suggestions[:5],
        "memory_sidebar": {
            "team": [
                {
                    "id": r.get("id"),
                    "category_label": r.get("category_label", ""),
                    "rule_text": r.get("rule_text", ""),
                    "is_active": bool(r.get("is_active", True)),
                }
                for r in team_mem[:10]
            ],
            "personal": [
                {
                    "id": r.get("id"),
                    "category_label": r.get("category_label", ""),
                    "rule_text": r.get("rule_text", ""),
                    "is_active": bool(r.get("is_active", True)),
                }
                for r in personal_mem[:10]
            ],
        },
        "brief_priorities": [
            {
                "rank": p.get("rank"),
                "title": p.get("title"),
                "badge_label": p.get("badge_label"),
                "source_label": p.get("source_label"),
                "source_href": p.get("source_href"),
            }
            for p in brief_priorities[:3]
        ],
    }
