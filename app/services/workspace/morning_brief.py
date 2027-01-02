"""Proactive Morning Brief synthesis and HITL inline-edit helpers (P23-T53).

Synthesizes up to 3 top priorities strictly from already-authorized Today sections
(pending HITL decisions, overdue tasks, awaiting replies, today agenda, attention)
and applies active workspace/personal memory context without ever auto-sending
messages or mutating external systems.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

MAX_BRIEF_PRIORITIES = 3
MAX_DRAFT_LENGTH = 4000
ALLOWED_URL_SCHEMES = frozenset({"", "http", "https"})

# In-process bounded audit trail for inline HITL edits made from Today (complements
# canonical AgentAction / Command approval audit logs when an operator edits text
# before confirming).
_BRIEF_EDIT_AUDIT: list[dict[str, Any]] = []
_MAX_AUDIT_ENTRIES = 200


def safe_brief_href(href: Any, fallback: str = "/web/") -> str:
    """Allow only relative internal paths or http/https URLs; block javascript:/data:."""
    raw = str(href or "").strip()
    if not raw:
        return fallback
    if raw.startswith("//"):
        return fallback
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ALLOWED_URL_SCHEMES:
        return fallback
    return raw


def _match_memory_hint(text_blob: str, active_rules: list[dict[str, Any]]) -> str | None:
    if not active_rules:
        return None
    haystack = text_blob.casefold()
    # Prefer rules whose category or keywords relate to the item.
    keyword_categories = (
        ("finance", ("счёт", "счет", "оплат", "сумм", "бюджет", "договор", "лимит")),
        ("communication", ("письм", "ответ", "клиент", "переписк", "telegram", "почт", "vk")),
        ("operations", ("просроч", "срок", "дедлайн", "задач", "доставк", "отчёт", "отчет")),
        ("contacts", ("клиент", "поставщик", "контрагент", "контакт")),
    )
    preferred_cats = {cat for cat, words in keyword_categories if any(w in haystack for w in words)}
    for rule in active_rules:
        if rule.get("category") in preferred_cats:
            return str(rule.get("rule_text") or "")[:120]
    return str(active_rules[0].get("rule_text") or "")[:120]


def synthesize_morning_brief(
    snapshot: dict[str, Any] | None,
    *,
    team_rules: list[dict[str, Any]] | None = None,
    personal_rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build top-3 proactive Morning Brief priorities from authorized Today sections."""
    by_key = (snapshot or {}).get("by_key") or {}
    active_team = [r for r in (team_rules or []) if r.get("is_active", True)]
    active_personal = [r for r in (personal_rules or []) if r.get("is_active", True)]
    active_rules = active_team + active_personal

    decisions_sec = by_key.get("decisions") or {}
    replies_sec = by_key.get("awaiting_reply") or {}
    plan_sec = by_key.get("today_plan") or {}
    attention_sec = by_key.get("attention") or {}

    decision_items = (
        list(decisions_sec.get("items") or [])
        if decisions_sec.get("status") not in ("denied", "unavailable")
        else []
    )
    reply_items = (
        list(replies_sec.get("items") or [])
        if replies_sec.get("status") not in ("denied", "unavailable")
        else []
    )
    plan_readable = plan_sec.get("status") not in ("denied", "unavailable")
    agenda = (plan_sec.get("meta") or {}).get("agenda") or {}
    overdue_items = list(agenda.get("overdue") or []) if plan_readable else []
    today_items = list(agenda.get("today") or plan_sec.get("items") or []) if plan_readable else []
    attention_items = (
        list(attention_sec.get("items") or [])
        if attention_sec.get("status") not in ("denied", "unavailable")
        else []
    )

    priorities: list[dict[str, Any]] = []

    # 1. Pending HITL decisions (highest urgency — pre-prepared draft ready for Approve/Edit/Snooze)
    for item in decision_items:
        if len(priorities) >= MAX_BRIEF_PRIORITIES:
            break
        title = str(item.get("title") or "Запрос на согласование").strip()
        summary = str(item.get("summary") or item.get("preview") or "").strip()
        draft_text = str(item.get("preview") or item.get("summary") or "").strip()
        source_href = safe_brief_href(item.get("authoritative_url") or item.get("href"), "/web/commands")
        priorities.append(
            {
                "id": f"decision:{item.get('item_key') or item.get('id') or len(priorities)}",
                "rank": len(priorities) + 1,
                "action_kind": "decision",
                "tone": "warn",
                "badge_label": "HITL · ждёт решения",
                "source_label": str(item.get("origin") or "Очередь согласования"),
                "source_href": source_href,
                "title": title,
                "summary": summary or "Агент подготовил действие и ждёт вашего подтверждения.",
                "draft_preview": draft_text,
                "memory_hint": _match_memory_hint(f"{title} {summary}", active_rules),
                "item_key": str(item.get("item_key") or ""),
                "recipient": str(item.get("recipient") or "Рабочее пространство"),
                "approve_url": safe_brief_href(item.get("approve_url"), ""),
                "reject_url": safe_brief_href(item.get("reject_url"), ""),
                "payload_hash": str(item.get("payload_hash") or ""),
                "hash_field": str(item.get("hash_field") or "payload_hash"),
                "origin": str(item.get("origin") or "Утренний бриф"),
            }
        )

    # 2. Overdue tasks (high urgency)
    for item in overdue_items:
        if len(priorities) >= MAX_BRIEF_PRIORITIES:
            break
        if item.get("is_done"):
            continue
        title = str(item.get("title") or "Просроченная задача").strip()
        deadline = str(item.get("deadline_label") or item.get("status_label") or "Просрочено").strip()
        source_href = safe_brief_href(item.get("href"), "/web/tasks")
        priorities.append(
            {
                "id": f"overdue:{item.get('item_key') or item.get('id') or len(priorities)}",
                "rank": len(priorities) + 1,
                "action_kind": "task",
                "tone": "bad",
                "badge_label": "Просрочено",
                "source_label": f"План · {deadline}",
                "source_href": source_href,
                "title": title,
                "summary": str(item.get("summary") or f"Срок истёк ({deadline}) — стоит закрыть или перенести."),
                "draft_preview": "",
                "memory_hint": _match_memory_hint(title, active_rules),
                "item_key": str(item.get("item_key") or ""),
            }
        )

    # 3. Awaiting replies (prepare reply draft without auto-sending)
    for item in reply_items:
        if len(priorities) >= MAX_BRIEF_PRIORITIES:
            break
        sender = str(item.get("sender_name") or item.get("title") or "Входящее сообщение").strip()
        channel = str(item.get("channel_label") or item.get("channel") or "Переписка").strip()
        summary = str(item.get("summary") or "Входящее обращение ожидает вашего ответа.").strip()
        source_href = safe_brief_href(item.get("href"), "/web/communications")
        priorities.append(
            {
                "id": f"reply:{item.get('item_key') or item.get('id') or len(priorities)}",
                "rank": len(priorities) + 1,
                "action_kind": "reply",
                "tone": "accent",
                "badge_label": f"Ждёт ответа · {channel}",
                "source_label": channel,
                "source_href": source_href,
                "title": f"Ответить: {sender}",
                "summary": summary,
                "draft_preview": f"Добрый день, {sender}! Приняли в работу, вернёмся с деталями сегодня.",
                "memory_hint": _match_memory_hint(f"{sender} {summary} {channel}", active_rules),
                "item_key": str(item.get("item_key") or ""),
                "thread_id": str(item.get("id") or ""),
                "inbound_message_id": str(item.get("inbound_message_id") or ""),
                "sender_name": sender,
                "subject": str(item.get("title") or sender),
            }
        )

    # 4. Today plan tasks (fill remaining slots up to 3)
    for item in today_items:
        if len(priorities) >= MAX_BRIEF_PRIORITIES:
            break
        if item.get("is_done"):
            continue
        title = str(item.get("title") or "Задача на сегодня").strip()
        deadline = str(item.get("deadline_label") or "Сегодня").strip()
        source_href = safe_brief_href(item.get("href"), "/web/tasks")
        priorities.append(
            {
                "id": f"today:{item.get('item_key') or item.get('id') or len(priorities)}",
                "rank": len(priorities) + 1,
                "action_kind": "task",
                "tone": "accent",
                "badge_label": "План на сегодня",
                "source_label": f"Задачи · {deadline}",
                "source_href": source_href,
                "title": title,
                "summary": str(item.get("summary") or f"Запланировано на сегодня ({deadline})."),
                "draft_preview": "",
                "memory_hint": _match_memory_hint(title, active_rules),
                "item_key": str(item.get("item_key") or ""),
            }
        )

    # 5. Attention alerts (e.g. broken connector)
    for item in attention_items:
        if len(priorities) >= MAX_BRIEF_PRIORITIES:
            break
        title = str(item.get("title") or "Требует внимания").strip()
        source_href = safe_brief_href(item.get("href"), "/sources")
        priorities.append(
            {
                "id": f"attention:{item.get('item_key') or item.get('id') or len(priorities)}",
                "rank": len(priorities) + 1,
                "action_kind": "attention",
                "tone": "warn",
                "badge_label": "Подключение",
                "source_label": "Источники",
                "source_href": source_href,
                "title": title,
                "summary": str(item.get("summary") or "Проверьте статус интеграции, чтобы не пропустить события."),
                "draft_preview": "",
                "memory_hint": _match_memory_hint(title, active_rules),
                "item_key": str(item.get("item_key") or ""),
            }
        )

    return {
        "priorities": priorities,
        "active_team_memory_count": len(active_team),
        "active_personal_memory_count": len(active_personal),
        "total_active_memory_count": len(active_rules),
        "has_priorities": bool(priorities),
        "hitl_guaranteed": True,
    }


def record_inline_draft_edit(
    *,
    tenant_id: int,
    actor_user_id: int,
    item_key: str,
    original_draft: str,
    edited_draft: str,
) -> dict[str, Any]:
    """Validate and audit an inline HITL draft edit without executing any external write."""
    clean_original = str(original_draft or "").strip()
    clean_edited = str(edited_draft or "").strip()
    if not clean_edited:
        raise ValueError("Edited draft cannot be empty")
    if len(clean_edited) > MAX_DRAFT_LENGTH:
        raise ValueError(f"Edited draft exceeds {MAX_DRAFT_LENGTH} characters")

    diff_lines = list(
        difflib.unified_diff(
            clean_original.splitlines(),
            clean_edited.splitlines(),
            fromfile="черновик агента",
            tofile="правка участника",
            lineterm="",
        )
    )
    entry = {
        "tenant_id": int(tenant_id),
        "actor_user_id": int(actor_user_id),
        "item_key": str(item_key or "")[:120],
        "original_sha256": hashlib.sha256(clean_original.encode("utf-8")).hexdigest()[:16],
        "edited_sha256": hashlib.sha256(clean_edited.encode("utf-8")).hexdigest()[:16],
        "changed": clean_original != clean_edited,
        "original_draft": clean_original,
        "edited_draft": clean_edited,
        "diff": "\n".join(diff_lines),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    _BRIEF_EDIT_AUDIT.append(entry)
    if len(_BRIEF_EDIT_AUDIT) > _MAX_AUDIT_ENTRIES:
        del _BRIEF_EDIT_AUDIT[: len(_BRIEF_EDIT_AUDIT) - _MAX_AUDIT_ENTRIES]
    logger.info(
        "HITL brief draft edited tenant=%s user=%s item=%s changed=%s orig_sha=%s new_sha=%s",
        tenant_id,
        actor_user_id,
        entry["item_key"],
        entry["changed"],
        entry["original_sha256"],
        entry["edited_sha256"],
    )
    return entry


def recent_inline_draft_audits(tenant_id: int, actor_user_id: int) -> list[dict[str, Any]]:
    return [
        row
        for row in _BRIEF_EDIT_AUDIT
        if row["tenant_id"] == tenant_id and row["actor_user_id"] == actor_user_id
    ]
