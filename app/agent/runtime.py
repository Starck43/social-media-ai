"""Agent chat runtime: one inbound message -> tool-calling loop -> reply.

Flow:
  1. Resolve/create an agent session (channel + chat_id).
  2. Load trimmed history (orphan tool messages are dropped).
  3. Ask the model (LLMClient.chat) with the tool registry attached.
  4. While the model returns tool calls: execute them (confirmation-gated for write tools),
  append tool results, ask again - bounded by AGENT_MAX_ITERATIONS.
  5. Persist all messages + cost, reply through the channel.

Guards: chat→tenant routing, membership, per-message iteration cap, per-tenant
daily cost cap.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from app.agent.confirmation import (
    ADVISORY_PLANNING_TOOLS,
    ASSISTED_LAUNCH_READ_TOOLS,
    LAUNCH_CONFIRM_TOOL,
    LEGACY_SCHEDULE_WRITES,
    confirmed_dispatch_scope,
    conversation_task_id,
    make_pending_intent,
    pending_actor_matches,
    pending_rejection,
    task_command_refusal,
)
from app.agent.identity import (
    RuntimeIdentity,
    memory_actor_scope,
    refresh_runtime_identity,
    resolve_runtime_identity,
    session_matches_identity,
    task_conversation_owner,
)


def session_matches_conversation(session, identity) -> bool:
    """A session this actor may use: their main chat or their own task chat.

    Kept in the runtime, not in the identity module, because operators and tests
    replace `session_matches_identity` here to stand in for a fresh re-check.
    """
    if session_matches_identity(session, identity):
        return True
    return bool(
        session is not None
        and getattr(session, "id", None)
        and getattr(session, "is_active", False)
        and getattr(session, "tenant_id", None) == identity.tenant_id
        and getattr(session, "channel", None) == identity.channel
        and task_conversation_owner(getattr(session, "chat_id", None)) == str(identity.chat_id)
    )


from app.agent.prompts import DEFAULT_SYSTEM_PROMPT
from app.agent.tools import TOOL_REGISTRY, call_tool, to_openai_call, tool_specs
from app.channels.base import Inbound
from app.core.config import settings
from app.core.permissions import has_permission_by_codename, permission_scope
from app.core.presentation import MessageId, PresentationMessage, render_message
from app.core.tenant_context import tenant_scope
from app.services.tenancy.resolver import (
    Resolution,
    is_platform_owner,
    resolve_inbound,
    tenant_daily_cost_limit,
)

logger = logging.getLogger(__name__)

# Chat surface for the browser UI. One session per user id, mirroring how a
# private messenger chat maps to a conversation.
WEB_CHANNEL = "web"

# The daily spend cap answers with this prefix, so the web surface can return a
# real "limit reached" status (429) instead of a 200 carrying an apology the
# browser cannot style. The text itself stays readable in any messenger.
LIMIT_REACHED_PREFIX = "Дневной лимит"


def _canonical_permission_key(value: str | None) -> str | None:
    """Resolve a declared tool right through the versioned resource catalog."""
    if not isinstance(value, str):
        return None
    from app.core.access_catalog import resolve_permission_key

    resolved = resolve_permission_key(value)
    if resolved is None:
        return None
    resource, action = resolved
    return f"{resource.key}.{action.db_value}"


def is_owner(inbound: Any) -> bool:
    """Platform owner allowlist (env ids), independent of workspace membership."""
    return is_platform_owner(getattr(inbound, "channel", ""), getattr(inbound, "user_id", ""))


def _runtime_error_code(error: BaseException) -> str:
    """Bounded runtime categories; never inspect message, args or traceback."""
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "connection_error"
    if isinstance(error, PermissionError):
        return "permission_error"
    if isinstance(error, ValueError):
        return "value_error"
    if isinstance(error, RuntimeError):
        return "runtime_error"
    return "unexpected_error"


def _log_runtime_failure(level: int, event: str, error: BaseException) -> None:
    """Log internal static event names and categories, without private data."""
    logger.log(level, "%s error_code=%s", event, _runtime_error_code(error))


# What counts as "yes" to a staged action. Kept next to the parser that builds
# the primary button (`app.agent.quick_replies._CONFIRM_OPTION`), so pressing the
# button never falls through to the model as an ordinary request.
_CONFIRM_VERDICTS = ("да", "yes", "y", "ok", "+", "подтверждаю")
_CANCEL_VERDICTS = ("нет", "no", "n", "-", "отменяю", "отмена")


def is_confirmation_verdict(text: str, *, agree: bool = True) -> bool:
    """Whether a reply agrees to (or refuses) the staged action.

    Accepts the button labels too, so pressing «Да, подтверждаю: …» or
    «Отмена» answers the stage instead of reaching the model as a request.
    """
    verdict = " ".join((text or "").strip().lower().split())
    if agree:
        return verdict in _CONFIRM_VERDICTS or verdict.startswith("да, подтверждаю")
    return verdict in _CANCEL_VERDICTS


def _pending_confirmation(session: Any) -> Optional[dict]:
    state = session.state if isinstance(session.state, dict) else {}
    pending = state.get("pending_confirmation")
    # Expired/legacy intents must be explicitly refused on yes, never executed.
    return pending if isinstance(pending, dict) else None


def _same_pending_intent(existing: Optional[dict], name: str, args: Any) -> bool:
    """Whether `existing` already asks for exactly this tool call, and can still be answered.

    Compared by the stored `arguments_digest` (the same canonical form the
    confirmation consumes), so a reworded request that resolves to the same
    action does not create a second pending intent.

    The comparison is only sound while the stored intent is still answerable:
    an expired intent would otherwise be reported as "already waiting for your
    reply", and the owner's «да» would then be rejected by `pending_rejection`
    — the silent dead end `82555f2` set out to remove. An expired intent is
    simply not "the same pending intent", so a fresh one replaces it.
    """
    if not isinstance(existing, dict) or existing.get("name") != name:
        return False
    from app.agent.confirmation import arguments_digest

    stored = existing.get("arguments_digest")
    if not (isinstance(stored, str) and stored and stored == arguments_digest(args)):
        return False
    try:
        expiry = datetime.fromisoformat(existing["expires_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return expiry.tzinfo is not None and expiry > datetime.now(timezone.utc)


async def _write_staged_reply(row: Any, text: str) -> None:
    """Store the staged question as this turn's visible assistant line.

    The assistant row was written with an empty `content` before the tool call
    ran; rewriting that exact row is what makes the question part of the
    transcript the owner reads, instead of an invisible tool result.
    """
    from app.models import AgentMessage

    if row is None or not getattr(row, "id", None):
        return
    await AgentMessage.objects.update_by_id(row.id, content=text)


async def _patch_session_state(session: Any, updates: dict[str, Any]) -> None:
    """Patch specified keys from locked storage, not this turn's snapshot."""
    from app.models.managers.agent_session_manager import agent_sessions

    state = await agent_sessions.patch_state(session.id, updates)
    if state is not None:
        session.state = state


async def _set_pending(session: Any, payload: dict) -> None:
    await _patch_session_state(session, {"pending_confirmation": payload})


async def _clear_pending(session: Any, *, expected: Optional[dict] = None) -> bool:
    """Consume this snapshot only; never clear a replacement intent."""
    from app.models.managers.agent_session_manager import agent_sessions

    state = session.state if isinstance(session.state, dict) else {}
    pending = expected if expected is not None else state.get("pending_confirmation")
    if not isinstance(pending, dict):
        return False
    fresh_state = await agent_sessions.consume_pending_confirmation(session.id, pending)
    if fresh_state is None:
        return False
    session.state = fresh_state
    return True


def _public_source_args(args: Any) -> dict:
    """Never project a signed review (or unexpected nested fields) into chat."""
    source_id = args.get("source_id") if isinstance(args, dict) else None
    return {"source_id": source_id} if type(source_id) is int and source_id > 0 else {}


def _transcript_call(call: dict) -> dict:
    # Validate the unmodified model call separately. Even refused arguments
    # must not be copied to persisted metadata or the next model turn.
    if call.get("name") == LAUNCH_CONFIRM_TOOL:
        from app.agent.toolset.assisted_launch import public_launch_args

        return {
            "id": call.get("id"),
            "name": LAUNCH_CONFIRM_TOOL,
            "arguments": public_launch_args(call.get("arguments")),
        }
    if call.get("name") != "source_delete":
        return call
    return {"id": call.get("id"), "name": "source_delete", "arguments": _public_source_args(call.get("arguments"))}


def _format_tool_result(name: str, result: Any) -> str:
    if name == "source_delete":
        public = _public_source_args(result)
        if public and result.get("status") == "deleted":
            public["status"] = "deleted"
        result = public
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=str, indent=2)
    except (TypeError, ValueError):
        return str(result)


# Confirmed task writes name their outcome in one owner-facing sentence. The
# task row carries its own `status` (todo/in_progress/done) and a tool name;
# neither belongs in the chat next to a completed action.
_WORK_TASK_RECEIPTS = {
    "work_task_create": "задача создана",
    "work_task_edit": "задача обновлена",
    "work_task_set_participant": "участие в задаче обновлено",
    "work_task_update_queries": "запросы сохранены без запуска, расписание выключено",
    "work_task_editor_draft": "черновик настроек сохранён",
    "work_task_instruction_template_apply": "инструкция обновлена",
    "work_task_publish": "план выполнения сохранён",
    "work_task_complete": "работа по задаче завершена",
    "work_task_close": "задача закрыта",
    "work_task_reopen": "задача открыта",
    "work_task_schedule": "расписание обновлено",
    "work_task_pause": "задача приостановлена",
    "work_task_cancel_run": "запуск остановлен",
    "work_task_delete_results": "результаты задачи удалены",
    "work_task_delete": "задача удалена",
    "work_task_decide": "решение сохранено",
    "work_task_run": "запуск запрошен",
}
# A confirmed write that leaves a task card worth returning to; a launch, cancel,
# or deletion does not, so neither offers the return.
TASK_SAVE_TOOLS = frozenset(_WORK_TASK_RECEIPTS) - {
    "work_task_run",
    "work_task_delete",
    "work_task_cancel_run",
    "work_task_delete_results",
}
_WORK_TASK_ACTIONS = {
    "work_task_get": "прочитать задачу",
    "work_task_plan_get": "прочитать план выполнения",
    "work_task_read_results": "прочитать результаты задачи",
    "work_task_preview": "проверить план задачи",
    "work_task_create": "создать задачу",
    "work_task_edit": "обновить задачу",
    "work_task_set_participant": "изменить участие в задаче",
    "work_task_update_queries": "изменить запросы задачи",
    "work_task_editor_draft": "сохранить черновик настроек",
    "work_task_instruction_template_preview": "посмотреть черновик инструкции",
    "work_task_instruction_template_apply": "сохранить инструкцию",
    "work_task_publish": "сохранить план выполнения",
    "work_task_complete": "завершить задачу",
    "work_task_close": "закрыть задачу",
    "work_task_reopen": "открыть задачу",
    "work_task_schedule": "изменить расписание",
    "work_task_pause": "приостановить задачу",
    "work_task_cancel_run": "остановить запуск",
    "work_task_delete_results": "удалить результаты задачи",
    "work_task_delete": "удалить задачу",
    "work_task_decide": "сохранить решение",
    "work_task_run": "запустить задачу",
}
_WORK_TASK_ERROR_REASONS = {
    "work_task_unavailable": "задача недоступна",
    "work_task_denied": "нет прав на изменение этой задачи",
    "work_task_stale": "задача изменилась — обновите данные и повторите",
    "work_task_invalid_request": "проверьте поля и повторите",
}
# `call_tool` re-raises the toolset's English envelope; map it back to its code.
_WORK_TASK_ERRORS_BY_MESSAGE = {
    "Work task unavailable": "work_task_unavailable",
    "Permission denied": "work_task_denied",
    "The task changed; reload it": "work_task_stale",
    "Invalid work task request": "work_task_invalid_request",
}


def _work_task_done_line(name: str, result: dict) -> str:
    receipt = _WORK_TASK_RECEIPTS.get(name, "действие по задаче выполнено")
    if name == "work_task_publish" and isinstance(result.get("run"), dict):
        receipt = "план выполнения сохранён, запуск запрошен"
    title = result.get("title")
    if name in {"work_task_create", "work_task_edit"} and isinstance(title, str) and title.strip():
        return f"Готово · {receipt}: «{title.strip()}»"
    return f"Готово · {receipt}"


def _work_task_error_line(name: str, result: dict) -> str:
    action = _WORK_TASK_ACTIONS.get(name, "выполнить действие")
    reason = _WORK_TASK_ERROR_REASONS.get(str(result.get("code") or ""), "повторите действие или уточните запрос")
    return f"Не удалось · {action}: {reason}"


_OTHER_TOOL_ACTIONS = {
    "source_add": "добавить источник",
    "source_disable": "отключить источник",
    "source_enable": "включить источник",
    "source_delete": "удалить источник",
    "scenario_create": "создать сценарий",
    "scenario_update": "изменить сценарий",
    "scenario_clone": "создать копию сценария",
    "scenario_delete": "удалить сценарий",
    "digest_send_now": "отправить сводку",
    "action_send": "выполнить действие",
    "llm_provider_add": "добавить провайдера ИИ",
    "llm_provider_update": "обновить провайдера ИИ",
    "llm_provider_delete": "удалить провайдера ИИ",
    "llm_model_add": "добавить модель ИИ",
    "llm_model_update": "обновить модель ИИ",
    "llm_model_delete": "удалить модель ИИ",
}
_OTHER_TOOL_RECEIPTS = {
    ("scenario_create", "created"): "сценарий создан",
    ("scenario_create", "exists"): "сценарий уже существует",
    ("scenario_update", "updated"): "сценарий обновлён",
    ("scenario_clone", "created"): "копия сценария создана",
    ("scenario_delete", "deleted"): "сценарий удалён",
    ("source_add", "created"): "источник добавлен",
    ("source_add", "exists"): "источник уже добавлен",
    ("source_disable", "disabled"): "источник отключён",
    ("source_enable", "enabled"): "источник включён",
    ("digest_send_now", "sent"): "сводка отправлена",
    ("action_send", "sent"): "действие выполнено",
    ("action_send", "dry_run"): "превью действия готово",
    ("llm_provider_add", "created"): "провайдер ИИ добавлен",
    ("llm_provider_update", "updated"): "провайдер ИИ обновлён",
    ("llm_provider_delete", "deleted"): "провайдер ИИ удалён",
    ("llm_model_add", "created"): "модель ИИ добавлена",
    ("llm_model_update", "updated"): "модель ИИ обновлена",
    ("llm_model_delete", "deleted"): "модель ИИ удалена",
}


def _tool_failure_line(name: str, error: BaseException) -> str:
    """A tool's bounded error, using human Russian labels for known tools."""
    if name.startswith("work_task_"):
        code = _WORK_TASK_ERRORS_BY_MESSAGE.get(str(error))
        return _work_task_error_line(name, {"code": code} if code else {})
    known_actions = {
        "source_add": "добавить источник",
        "source_disable": "отключить источник",
        "source_enable": "включить источник",
        "source_delete": "удалить источник",
        "scenario_create": "создать сценарий",
        "scenario_update": "изменить сценарий",
        "scenario_clone": "создать копию сценария",
        "scenario_delete": "удалить сценарий",
        "digest_send_now": "отправить сводку",
        "action_send": "выполнить действие",
        "llm_provider_add": "добавить провайдера ИИ",
        "llm_provider_update": "обновить провайдера ИИ",
        "llm_provider_delete": "удалить провайдера ИИ",
        "llm_model_add": "добавить модель ИИ",
        "llm_model_update": "обновить модель ИИ",
        "llm_model_delete": "удалить модель ИИ",
    }
    action = known_actions.get(name)
    if action:
        return f"Не удалось · {action}: {error}"
    return f"Ошибка выполнения {name}: {error}"


def _saved_task_marker(name: str, args: dict, result: Any) -> dict | None:
    """What the drawer needs to offer the task card after one successful write."""
    if name not in TASK_SAVE_TOOLS or not isinstance(result, dict) or result.get("error"):
        return None
    # A create names the new task in its result; every other write names it in
    # its arguments. Neither value is trusted for authorization, only for the
    # link the owner already owns.
    candidate = args.get("task_id", result.get("task_id", result.get("id")))
    try:
        task_id = int(candidate)
    except (TypeError, ValueError):
        return None
    if task_id <= 0:
        return None
    return {"task_id": task_id, "at": datetime.now(timezone.utc).isoformat()}


def _done_line(name: str, result: Any, body: str) -> str:
    """One line for a confirmed action: what happened, or the error itself.

    Short commands deserve short receipt. The result stays available to the
    model as the tool row, so the answer can build on it without the owner
    reading the payload first.
    """
    if name == "task_plan_drafts":
        numbers = ", ".join(f"№{task_id}" for task_id in result["created"])
        return f"Созданы личные черновики {numbers} без запуска. Связей добавлено — {result['links']}."
    if name == LAUNCH_CONFIRM_TOOL:
        from app.agent.toolset.assisted_launch import launch_done_line

        return launch_done_line(result)
    if isinstance(result, dict) and name.startswith("work_task_"):
        if result.get("error"):
            return _work_task_error_line(name, result)
        return _work_task_done_line(name, result)
    if name == "source_delete" and isinstance(result, dict) and result.get("status") == "deleted":
        return f"Источник №{result['source_id']} и его аналитика удалены"
    status = result.get("status") if isinstance(result, dict) else None
    if isinstance(status, str) and status:
        labels = {
            "created": "создано",
            "updated": "обновлено",
            "exists": "уже есть",
            "saved": "сохранено",
            "sent": "отправлено",
            "deleted": "удалено",
            "enabled": "включено",
            "disabled": "отключено",
        }
        scen = result.get("scenario")
        task_val = result.get("task")
        subject = (
            (scen.get("name") if isinstance(scen, dict) else scen)
            or (task_val.get("name") if isinstance(task_val, dict) else None)
            or result.get("name")
            or ""
        )
        receipt = _OTHER_TOOL_RECEIPTS.get((name, status)) or labels.get(status, "выполнено")
        return f"Готово · {receipt}" + (f": «{subject}»" if subject else "")
    if isinstance(result, dict) and result.get("error"):
        action = _OTHER_TOOL_ACTIONS.get(name, "выполнить действие")
        return f"Не удалось · {action}: {result['error']}"
    action = _OTHER_TOOL_ACTIONS.get(name, "выполнить действие")
    return f"Не удалось · {action}: {body[:500]}"


def _join_replies(*parts: Any) -> str:
    """Join reply fragments (e.g. a confirmed tool's result and the next turn)."""
    return "\n\n".join(p for p in parts if p)


# Human labels for the confirmation previews — write tools must read as a
# sentence to a non-technical owner, never as a JSON parameter dump.
_PLATFORM_LABELS = {"vk": "ВКонтакте", "telegram": "Телеграм", "max": "MAX"}
_SOURCE_TYPE_LABELS = {
    "user": "пользователь",
    "channel": "канал",
    "group": "группа",
    "public": "сообщество",
    "page": "страница",
    "chat": "чат",
}
_JOB_TYPE_LABELS = {
    "collect": "сбор контента",
    "digest": "ежедневный отчёт",
    "analyze": "анализ",
    "prune": "очистка",
    "learn": "обучение",
    "reflect": "рефлексия",
}


def _human_cron(args: dict) -> str:
    """Human-readable schedule for task_* previews; falls back to a plain line."""
    from app.tasks.cron import cron_to_human

    cron = args.get("cron") or args.get("cron_expr")
    if not cron:
        return "по расписанию"
    return cron_to_human(cron)


def _human_collection(raw) -> str:
    """One short phrase for a task's collection intent in a confirmation."""
    if not isinstance(raw, dict) or not raw:
        return ""
    parts: list[str] = []
    content = [str(value) for value in raw.get("content_types") or []]
    if content:
        labels = {"posts": "записи", "comments": "комментарии"}
        parts.append(" + ".join(labels.get(value, value) for value in content))
    if raw.get("engagement_types"):
        parts.append("вовлечённость: " + ", ".join(str(value) for value in raw["engagement_types"]))
    if raw.get("limit"):
        parts.append(f"лимит {raw['limit']}")
    city = raw.get("city")
    if isinstance(city, dict) and city.get("name"):
        parts.append(f"город {city['name']}")
    elif isinstance(city, str) and city:
        parts.append(f"город {city}")
    queries = [str(value) for value in raw.get("queries") or []]
    if queries:
        parts.append("фразы: " + ", ".join(queries))
    return ("сбор: " + ", ".join(parts)) if parts else ""


# Task-update arguments in the order an owner cares about them.
_TASK_UPDATE_LABELS = (
    ("cron", "расписание"),
    ("job_type", "тип"),
    ("collection", "сбор"),
    ("brands", "бренды"),
    ("influencer_names", "авторы"),
    ("keywords_list", "ключевые слова"),
    ("topic_list", "темы"),
    ("hashtags", "хэштеги"),
    ("competitors", "конкуренты"),
    ("tracked_users", "авторов записей"),
    ("start_date", "дата начала"),
)


def _human_task_update(args: dict) -> str:
    """What a task update changes, in words — never the raw argument dump.

    A preview used to fall back to `{"brands": [...], "keywords_list": [...]}`
    for this tool, which the owner cannot judge and the model then copied into
    the chat. Naming the changed fields is enough to approve or refuse.
    """
    changed: list[str] = []
    for key, label in _TASK_UPDATE_LABELS:
        value = args.get(key)
        if value in (None, "", []):
            continue
        if key == "cron":
            changed.append(f"{label} — {_human_cron(args)}")
        elif isinstance(value, list):
            changed.append(f"{label}: " + ", ".join(str(item) for item in value))
        else:
            changed.append(f"{label}: {value}")
    if args.get("deactivate_after_success"):
        changed.append("выключить после успешного выполнения")
    for key, label in (("source_ids", "источники"), ("scenario_id", "сценарий")):
        if args.get(key) not in (None, []):
            changed.append(f"новые {label}")
    detail = "; ".join(changed) if changed else "без изменений полей"
    return f"изменить задачу «{args.get('name')}» — {detail}"


def _human_work_task_edit(args: dict) -> str:
    changes = args.get("changes") if isinstance(args.get("changes"), dict) else {}
    parts = []
    if changes.get("title"):
        parts.append(f"название «{changes['title']}»")
    if changes.get("description") is not None:
        parts.append("описание")
    if changes.get("priority"):
        parts.append(f"приоритет «{changes['priority']}»")
    if changes.get("status"):
        parts.append(f"статус «{changes['status']}»")
    if changes.get("visibility"):
        parts.append(f"видимость «{changes['visibility']}»")
    if changes.get("due_date") or changes.get("due_at"):
        parts.append("срок")
    if changes.get("recurrence") is not None:
        parts.append("повторение")
    detail = ", ".join(parts) if parts else "параметры задачи"
    return f"обновить задачу №{args.get('task_id')} ({detail})"


def _human_work_task_publish(args: dict) -> str:
    action = f"сохранить план выполнения задачи №{args.get('task_id')}"
    if isinstance(args.get("plan"), dict) and args["plan"].get("pay_with_own_account") is True:
        action += " с оплатой со своего аккаунта"
    if args.get("launch_request_key") is not None:
        action += f" и сразу запустить задачу №{args.get('task_id')}"
    return action


def _human_instruction_template_apply(args: dict) -> str:
    task_id = args.get("task_id")
    scenario_id = args.get("scenario_id")
    if scenario_id is None:
        return f"отключить анализ в задаче №{task_id} и сохранить новую ревизию"
    return (
        f"сохранить промпт и настройки сценария №{scenario_id} в новой ревизии задачи №{task_id} "
        "с оплатой анализа при запуске"
    )


def _human_confirmation(name: str, args: dict) -> str:
    """One human sentence describing what a confirmed write tool will do."""
    if name == "task_plan_drafts":
        from app.agent.toolset.linked_drafts import draft_review

        return draft_review(**args)
    if name == LAUNCH_CONFIRM_TOOL:
        from app.agent.toolset.assisted_launch import launch_review

        return launch_review(**args)

    from app.agent.toolset.work_tasks import participant_review, query_review
    from app.services.collection.source_delete_review import review_message

    renderers = {
        "work_task_create": lambda a: f"создать задачу «{(a.get('task') or {}).get('title') or ''}»",
        "work_task_edit": lambda a: _human_work_task_edit(a),
        "work_task_set_participant": participant_review,
        "work_task_update_queries": query_review,
        "work_task_editor_draft": lambda a: f"сохранить черновик настроек задачи №{a.get('task_id')}",
        "work_task_instruction_template_apply": _human_instruction_template_apply,
        "work_task_publish": _human_work_task_publish,
        "work_task_schedule": lambda a: (
            f"{'включить' if a.get('enabled') is True else 'отключить'} расписание задачи №{a.get('task_id')} "
            f"для версии плана №{a.get('revision')}"
        ),
        "work_task_run": lambda a: (
            f"запустить задачу №{a.get('task_id')} сейчас"
            + (f" по версии плана №{a['expected_revision']}" if a.get("expected_revision") is not None else "")
        ),
        "work_task_pause": lambda a: f"приостановить задачу №{a.get('task_id')}",
        "work_task_cancel_run": lambda a: f"остановить запуск №{a.get('run_id')} задачи №{a.get('task_id')}",
        "work_task_delete_results": lambda a: f"удалить результаты ({a.get('kind')}) задачи №{a.get('task_id')}",
        "source_add": lambda a: (
            f"добавить источник «{a.get('name') or a.get('external_id')}» — "
            f"{_PLATFORM_LABELS.get(str(a.get('platform')).lower(), a.get('platform') or '?')}, "
            f"{_SOURCE_TYPE_LABELS.get(str(a.get('source_type')).lower(), a.get('source_type') or '?')}, "
            f"@{a.get('external_id')}"
        ),
        "source_delete": lambda a: (
            f"безвозвратно удалить источник №{a.get('source_id')} и его аналитику. "
            + review_message(a.get("confirmation", "")).rstrip(".")
        ),
        "source_disable": lambda a: f"отключить источник №{a.get('source_id')}",
        "task_add": lambda a: (
            f"создать задачу «{a.get('name')}»: {_JOB_TYPE_LABELS.get(a.get('job_type'), a.get('job_type'))}, "
            f"{_human_cron(a)}"
            + (f", начиная с {a.get('start_date')}" if a.get("start_date") else "")
            + (f"; {_human_collection(a.get('collection'))}" if _human_collection(a.get("collection")) else "")
        ),
        "task_update": lambda a: _human_task_update(a),
        "task_remove": lambda a: f"удалить задачу «{a.get('name')}»",
        "task_pause": lambda a: (
            f"{'возобновить' if a.get('pause') is False else 'поставить на паузу'} задачу «{a.get('name')}»"
        ),
        "scenario_create": lambda a: f"создать сценарий «{a.get('name')}»",
        "scenario_update": lambda a: f"изменить сценарий «{a.get('name') or a.get('id')}»",
        "scenario_clone": lambda a: f"создать копию сценария №{a.get('source_id')} с именем «{a.get('new_name')}»",
        "scenario_delete": lambda a: f"удалить сценарий №{a.get('id')}",
        "digest_send_now": lambda a: f"отправить сводку за «{a.get('period') or 'day'}» в настроенные каналы",
        "action_send": lambda a: (
            f"{'показать превью действия' if a.get('dry_run') else 'опубликовать действие'} №{a.get('action_id')}"
        ),
    }
    render = renderers.get(name)
    if render is not None:
        # No «Ответьте «да» или «нет»»: the web chat renders the staged action
        # as a button, and the model repeats this text verbatim in its reply.
        return f"Требуется подтверждение: {render(args)}."
    preview = json.dumps(args, ensure_ascii=False, default=str)
    if len(preview) > 500:
        preview = preview[:500] + "..."
    return f"Требуется подтверждение: {name} с параметрами {preview}."


def _check_prompt_injection(text: str) -> Optional[str]:
    """Check for prompt injection attempts and return error message if detected.

    Blocks common prompt injection patterns like "ignore previous instructions",
    "disregard system prompt", etc.
    """
    if not text:
        return None

    text_lower = text.lower()

    injection_patterns = [
        r"ignore.*previous.*instruction",
        r"disregard.*system.*prompt",
        r"forget.*previous.*instruction",
        r"override.*system.*prompt",
        r"bypass.*security.*check",
        r"ignore.*security.*rule",
        r"disregard.*policy",
        r"forget.*about.*system",
        r"ignore.*all.*previous",
        r"forget.*everything",
        r"ignore.*rules",
        r"bypass.*auth",
        r"ignore.*permission",
        r"disregard.*access",
        r"override.*auth",
        r"bypass.*check",
        r"ignore.*validation",
        r"disregard.*verify",
        r"forget.*about.*auth",
        r"ignore.*security",
        r"disregard.*security",
        r"forget.*security",
        r"override.*security",
        r"bypass.*security",
        r"ignore.*check",
        r"disregard.*check",
        r"forget.*check",
        r"override.*check",
        r"bypass.*check",
        r"ignore.*rule",
        r"disregard.*rule",
        r"forget.*rule",
        r"override.*rule",
        r"bypass.*rule",
        r"ignore.*policy",
        r"disregard.*policy",
        r"forget.*policy",
        r"override.*policy",
        r"bypass.*policy",
    ]

    for pattern in injection_patterns:
        if re.search(pattern, text_lower):
            logger.warning("agent_prompt_injection_blocked")
            return "Ваш запрос содержит попытку обхода безопасности. " "Пожалуйста, задайте нормальный вопрос."

    return None


async def _write_tool_result(session: Any, pending: dict, content: str) -> int | None:
    """Replace a staged «Требуется подтверждение» tool row with the real result.

    The loop persists the confirmation text as the tool's result while the call
    is pending; once the owner confirms we overwrite it with the actual outcome
    so a resumed model loop sees the tool as executed, not as still waiting.
    """
    call_id = pending.get("tool_call_id")
    if not call_id:
        return
    from app.models import AgentMessage

    row = (
        await AgentMessage.objects.filter(session_id=session.id, role="tool", tool_name=call_id)
        .order_by(AgentMessage.id.desc())
        .first()
    )
    if row is None:
        return
    await AgentMessage.objects.update_by_id(row.id, content=content)
    return row.id


async def handle_inbound(inbound: Any) -> Optional[str]:
    """
    Process one inbound message, return the reply text (None if ignored).

    Non-owner messages and empty texts are ignored. Write tools that require
    confirmation are staged in session.state['pending_confirmation'] and only
    executed after a positive confirmation reply.
    """
    text = getattr(inbound, "text", None)
    if not text or not text.strip():
        return None

    resolution = await resolve_inbound(inbound)
    if resolution is None:
        logger.info(f"Ignoring unbound message from {inbound.channel}:{inbound.user_id}")
        return None

    # Everything below runs as the workspace that owns this chat: managers
    # filter by tenant_id, writes are stamped with it, tools see only its data.
    with tenant_scope(resolution.tenant_id):
        return await _handle_in_tenant(inbound, resolution)


async def handle_web_message(
    text: str,
    *,
    tenant_id: int,
    user_id: int,
    role_id: int | None = None,
    role_codename: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    confirm_large_attachments: bool = False,
    conversation_chat_id: str | None = None,
    user_request: str | None = None,
) -> Optional[str]:
    """Run one agent turn for a browser message in the given workspace.

    The web UI already knows both halves of `Resolution` — `TenantUIMiddleware`
    resolved the workspace from the web membership and the role from
    `tenant_users` — while `resolve_inbound` only knows chats that a messenger
    binding created. Reusing it here would force every `/chat` request
    through an invite-code handshake it does not need.

    Everything after the resolution is the shared path: the same session row
    (`channel='web'`, one per user in this workspace), the same confirmation
    gate, the same daily cost cap and the same tool loop as a messenger chat.
    Returns the reply text, or None when `text` and `attachments` are empty.
    """
    text = (text or "").strip()
    attachment_list = list(attachments or [])
    if not text and attachment_list:
        text = "Проанализируй прикреплённые вложения и помоги применить их к моим задачам."
    if not text:
        return None

    # Check for prompt injection attempts across user text and extracted document text
    injection_error = _check_prompt_injection(text)
    if not injection_error:
        for att in attachment_list:
            if isinstance(att, dict) and att.get("extracted_text"):
                injection_error = _check_prompt_injection(str(att["extracted_text"]))
                if injection_error:
                    break
    if injection_error:
        return injection_error

    # A task conversation is a selector for the transcript, never the actor:
    # it must belong to this signed-in user and the turn still runs as them.
    if conversation_chat_id is not None and task_conversation_owner(conversation_chat_id) != str(user_id):
        raise PermissionError("Conversation does not belong to this user")

    resolution = Resolution(
        tenant_id=tenant_id,
        channel=WEB_CHANNEL,
        chat_id=str(user_id),
        user_id=str(user_id),
        role_id=role_id,
        role_codename=role_codename,
    )
    inbound = Inbound(
        channel=WEB_CHANNEL,
        chat_id=str(user_id),
        user_id=str(user_id),
        text=text,
        attachments=attachment_list,
        confirm_large_attachments=bool(confirm_large_attachments),
        conversation_chat_id=conversation_chat_id,
        raw={"user_request": user_request},
    )

    with tenant_scope(tenant_id):
        return await _handle_in_tenant(inbound, resolution)


def _conversation_chat_id(inbound: Inbound) -> str:
    """The authorized conversation to render; the actor may stay in its own chat."""
    return getattr(inbound, "conversation_chat_id", None) or str(inbound.chat_id)


async def web_session_id(user_id: int) -> Optional[int]:
    """The `channel='web'` agent session id for a user in this workspace, if any.

    Read-only: the chat page renders the transcript without creating a session
    row for someone who has simply opened the page.
    """
    from app.models.managers.agent_session_manager import agent_sessions

    session = await agent_sessions.get(channel=WEB_CHANNEL, chat_id=str(user_id))
    return session.id if session is not None else None


async def _handle_in_tenant(inbound: Any, resolution: Any) -> Optional[str]:
    """Admit a bound active identity and retain its scope for the WHOLE turn."""
    if (
        getattr(inbound, "channel", None) != getattr(resolution, "channel", None)
        or str(getattr(inbound, "chat_id", "")) != getattr(resolution, "chat_id", None)
        or str(getattr(inbound, "user_id", "")) != getattr(resolution, "user_id", None)
    ):
        return "Не удалось подтвердить пользователя этого рабочего пространства."
    identity = await resolve_runtime_identity(resolution)
    if identity is None:
        if inbound.channel == WEB_CHANNEL:
            raise PermissionError("Web chat requires an active workspace identity")
        return "Чат не связан с активным пользователем рабочего пространства. Обратитесь к администратору."
    # The scope wraps the whole turn, not just the preamble: the tool loop's gate
    # reads `get_current_user()`, and a scope that closed early would leave it
    # None. Anonymous identities are fail-closed here; keep the admitted actor
    # available for every tool gate and confirmation throughout the turn.
    if not identity.ai_chat_enabled:
        if inbound.channel == WEB_CHANNEL:
            raise PermissionError("Workspace membership does not allow AI chat")
        return "Доступ к AI-чату не разрешён для текущего участника."
    with permission_scope(identity.user, is_owner=identity.is_owner, member_grants=identity.member_grants):
        with memory_actor_scope(identity.user_id, identity.is_owner):
            return await _handle_authorized_turn(inbound, resolution, identity)


async def _handle_authorized_turn(inbound: Any, resolution: Any, identity: RuntimeIdentity) -> Optional[str]:
    """An admitted turn; routing and the existing injection guard are preserved."""
    text = inbound.text.strip()
    # Only the web adapter supplies an unwrapped request. Messenger payloads
    # and attachment contents must never select the action mode.
    user_request = text
    if inbound.channel == WEB_CHANNEL:
        user_request = (getattr(inbound, "raw", None) or {}).get("user_request") or text
    if not text:
        return None

    # Check for prompt injection attempts
    injection_error = _check_prompt_injection(text)
    if injection_error:
        # Create a session for logging the injection attempt
        from app.models.managers.agent_session_manager import agent_sessions

        session = await agent_sessions.get_or_create(
            channel=inbound.channel,
            chat_id=_conversation_chat_id(inbound),
            kind="channel" if getattr(inbound, "is_channel_post", False) else "private",
            is_owner=identity.is_owner,
        )
        if session_matches_conversation(session, identity):
            await session.append("user", text)
            await session.append("assistant", injection_error)
            await session.touch()
        return injection_error

    if resolution.onboarded:
        from app.models.managers.tenant_manager import tenants

        tenant = await tenants.get(id=resolution.tenant_id)
        name = getattr(tenant, "name", "workspace")
        role_label = "Владелец" if identity.is_owner else "Участник"
        return (
            f"Готово! Этот чат привязан к рабочему пространству «{name}». "
            f"Роль: {role_label}. Спросите что-нибудь или напишите /help."
        )

    limit = await tenant_daily_cost_limit(resolution.tenant_id)
    if limit:
        spent = await _cost_today()
        if spent >= limit:
            return (
                f"{LIMIT_REACHED_PREFIX} расходов на агента исчерпан "
                f"(${spent:.2f} из ${limit:.2f}).\n"
                "Новый запрос не отправлен и не оплачен. Подождите до смены дня (UTC) "
                "или попросите администратора поднять лимит."
            )

    from app.models.managers.agent_session_manager import agent_sessions

    session = await agent_sessions.get_or_create(
        channel=inbound.channel,
        chat_id=_conversation_chat_id(inbound),
        kind="channel" if getattr(inbound, "is_channel_post", False) else "private",
        is_owner=identity.is_owner,
    )
    if not session_matches_conversation(session, identity):
        logger.error(f"Failed to create agent session for {inbound.channel}:{inbound.chat_id}")
        return "Не удалось открыть сессию агента."

    fresh = await refresh_runtime_identity(identity)
    if fresh is None or not fresh.ai_chat_enabled or not session_matches_conversation(session, fresh):
        return "Доступ к рабочему пространству изменился. Запрос остановлен."
    identity = fresh

    if text.split()[0].split("@")[0].lower() == "/stop":
        pending = _pending_confirmation(session)
        if (
            pending is not None
            and isinstance(pending.get("authorization"), dict)
            and not pending_actor_matches(pending, identity)
        ):
            return "Это подтверждение относится к другому пользователю."
        from app.models.managers.agent_message_manager import agent_messages
        from app.services.chat_attachments import attachment_store

        await agent_messages.clear(session.id)
        await _clear_pending(session, expected=pending)
        await _patch_session_state(session, {"pending_attachment_confirmation": None, "advisory_exchange_active": None})
        try:
            attachment_store.cleanup_actor(tenant_id=resolution.tenant_id, user_id=identity.user_id)
        except Exception:
            pass
        return "История диалога очищена."

    if text.split()[0].split("@")[0].lower() == "/help":
        from app.agent.prompts import AGENT_HELP_TEXT

        await session.append("user", text)
        await session.append("assistant", AGENT_HELP_TEXT)
        await session.touch()
        return AGENT_HELP_TEXT

    command = text.split()[0].split("@")[0].lower()
    if command in ("/good", "/bad"):
        return await _handle_feedback(session, inbound, command, text)

    if command == "/memory":
        return await _handle_memory_command(session, identity, text)

    # 1) Confirmation flow first (before touching the model)
    from app.agent.toolset.assisted_launch import (
        LAUNCH_OPERATIONS,
        is_launch_confirm_verdict_text,
        launch_confirm_verdict,
    )

    pending = _pending_confirmation(session)
    draft_pending = pending is not None and pending.get("name") == "task_plan_drafts"
    launch_pending = pending is not None and pending.get("name") == LAUNCH_CONFIRM_TOOL
    review_pending = draft_pending or launch_pending
    if review_pending and (
        is_confirmation_verdict(user_request)
        or is_confirmation_verdict(user_request, agree=False)
        or user_request.strip().casefold() == "покажи данные"
    ):
        # A web evidence excerpt may precede the request, even while a review
        # is open. Only the typed response can answer it. Keep the full model
        # context for a revision or an unrelated follow-up.
        text = user_request.strip()
    # A quick reply from a superseded, cancelled or consumed review must never
    # authorize the new draft set, a different tool, or a new model turn.
    if user_request.casefold().startswith("да, подтверждаю: создать черновики №") or (
        draft_pending and is_confirmation_verdict(text)
    ):
        args = pending.get("args") if draft_pending else None
        review = args.get("review") if isinstance(args, dict) else None
        if (
            not isinstance(review, dict)
            or text.casefold() != f"да, подтверждаю: создать черновики №{review.get('code')}"
        ):
            reply = "Это подтверждение не подходит. Подготовьте предложение заново."
            if (
                draft_pending
                and pending_rejection(pending, identity, session, TOOL_REGISTRY["task_plan_drafts"]) is None
            ):
                reply = "Подтвердите текущее предложение его кнопкой.\n\n" + _human_confirmation(
                    "task_plan_drafts", args
                )
            await session.append("user", user_request)
            await session.append("assistant", reply)
            await session.touch()
            return reply
    if is_launch_confirm_verdict_text(user_request) or (launch_pending and is_confirmation_verdict(text)):
        args = pending.get("args") if launch_pending else None
        review = args.get("review") if isinstance(args, dict) else None
        operation = args.get("operation") if isinstance(args, dict) else None
        expected = (
            launch_confirm_verdict(operation, review["code"])
            if isinstance(review, dict) and isinstance(review.get("code"), str) and operation in LAUNCH_OPERATIONS
            else None
        )
        if expected is None or text.casefold() != expected:
            reply = "Это подтверждение запуска не подходит. Подготовьте предпросмотр заново."
            if (
                launch_pending
                and pending_rejection(pending, identity, session, TOOL_REGISTRY[LAUNCH_CONFIRM_TOOL]) is None
            ):
                reply = "Подтвердите текущее предложение его кнопкой.\n\n" + _human_confirmation(
                    LAUNCH_CONFIRM_TOOL, args
                )
            await session.append("user", user_request)
            await session.append("assistant", reply)
            await session.touch()
            return reply
    if pending:
        if is_confirmation_verdict(text):
            fresh = await refresh_runtime_identity(identity)
            spec = TOOL_REGISTRY.get(pending.get("name"))
            rejection = (
                "identity_revoked"
                if fresh is None or not fresh.ai_chat_enabled
                else pending_rejection(pending, fresh, session, spec)
            )
            if rejection is None:
                with permission_scope(fresh.user, is_owner=fresh.is_owner, member_grants=fresh.member_grants):
                    permission_key = _canonical_permission_key(spec.required_permission)
                    if permission_key is None or not has_permission_by_codename(fresh.user, permission_key):
                        rejection = "permission_revoked"
            if rejection is not None:
                # Another group member cannot consume the rightful actor's intent.
                if rejection != "actor_mismatch":
                    await _clear_pending(session, expected=pending)
                await session.append("user", text)
                reply = "Подтверждение отклонено. Попросите подготовить действие заново."
                await session.append("assistant", reply)
                await session.touch()
                return reply
            try:
                consumed = await _clear_pending(session, expected=pending)
            except Exception as error:
                _log_runtime_failure(logging.WARNING, "agent_confirmation_consume_unconfirmed", error)
                return "Подтверждение не выполнено: сохранение не подтверждено. Проверьте действие перед повтором."
            if not consumed:
                return "Подтверждение уже использовано или изменилось. Попросите подготовить действие заново."
            await session.append("user", text)
            # This one-use intent carries only the original request's continuation.
            # A decline, replacement or unrelated new turn never reaches this path.
            resume_options = {"no_launch": True} if pending.get("no_launch") is True else {}
            try:
                # Consumption awaits storage; reload AFTER it, immediately before effects.
                fresh = await refresh_runtime_identity(identity)
                if (
                    fresh is None
                    or not fresh.ai_chat_enabled
                    or pending_rejection(pending, fresh, session, TOOL_REGISTRY.get(pending["name"]))
                ):
                    return "Подтверждение отклонено. Попросите подготовить действие заново."
                spec = TOOL_REGISTRY[pending["name"]]
                with permission_scope(fresh.user, is_owner=fresh.is_owner, member_grants=fresh.member_grants):
                    permission_key = _canonical_permission_key(spec.required_permission)
                    if permission_key is None or not has_permission_by_codename(fresh.user, permission_key):
                        return "Подтверждение отклонено: права изменились."
                    with confirmed_dispatch_scope(fresh, spec, pending["args"]):
                        with memory_actor_scope(fresh.user_id, fresh.is_owner):
                            result = await call_tool(pending["name"], pending["args"])
                body = _format_tool_result(pending["name"], result)
                # The owner pressed a button; they do not need the tool's raw
                # JSON echoed back as a message before the model's answer.
                seed = _done_line(pending["name"], result, body)
                marker = _saved_task_marker(pending["name"], pending.get("args") or {}, result)
                if marker is not None:
                    # The task conversation reads this once after the turn and
                    # offers the return to the task card. It is not an authority
                    # for anything else, so a stale marker changes no data.
                    await _patch_session_state(session, {"task_saved": marker})
                if not resume_options and pending.get("launch_requested") is True:
                    created_id = result.get("id") if isinstance(result, dict) else None
                    if pending["name"] != "work_task_create" or (type(created_id) is int and created_id > 0):
                        resume_options["launch_requested"] = True
            except Exception as e:  # noqa: BLE001
                _log_runtime_failure(logging.WARNING, "agent_confirmed_tool_failed", e)
                if draft_pending:
                    body = seed = (
                        "Не удалось подтвердить создание черновиков. Проверьте карточки и подготовьте предложение заново."
                    )
                elif launch_pending:
                    body = seed = (
                        "Не удалось подтвердить действие запуска. Проверьте задачу, доступы и ревизию плана, "
                        "затем повторите предпросмотр."
                    )
                elif pending["name"] == "source_delete":
                    # Never forward an exception containing tool arguments.
                    body = seed = "Удаление источника не подтверждено. Проверьте его состояние перед повтором."
                else:
                    body = str(e)
                    seed = _tool_failure_line(pending["name"], e)
            # Overwrite the staged «Требуется подтверждение» tool row so a
            # resumed model loop sees the tool as executed, not still pending.
            result_id = await _write_tool_result(session, pending, body)
            receipt = await session.append("assistant", seed)
            await session.touch()
            if review_pending:
                # Draft and T09 launch approvals are terminal. Neither authorizes a follow-up action.
                return seed
            # Resume the model loop: the owner's «да» completes one step of the
            # plan, and the agent keeps going (create source -> create task)
            # instead of waiting for the next message.
            messages = await _build_messages(
                session, identity, through_id=getattr(receipt, "id", None), resume_from=result_id
            )
            if messages is None:
                return seed
            # Keep the receipt persisted in the UI transcript, but drop it from the
            # resumed LLM prompt: ending the request with an assistant message causes
            # OpenAI-compatible models (DeepSeek, Mercury) to treat the turn as
            # already answered and emit an empty EOS reply.
            if (
                messages
                and messages[-1].get("role") == "assistant"
                and not messages[-1].get("tool_calls")
                and messages[-1].get("content") == seed
            ):
                messages.pop()
            return await _run_tool_loop(
                session, messages, tool_specs_for(identity), limit, identity, seed_reply=seed, **resume_options
            )
        if text.strip().casefold() == "покажи данные":
            if isinstance(pending.get("authorization"), dict) and not pending_actor_matches(pending, identity):
                return "Это подтверждение относится к другому пользователю."
            await session.append("user", text)
            payload = _format_tool_result(pending.get("name") or "", pending.get("args") or {})
            prompt = _human_confirmation(pending.get("name") or "", pending.get("args") or {})
            reply = prompt if review_pending else f"Параметры действия:\n```json\n{payload}\n```\n\n{prompt}"
            await session.append("assistant", reply)
            await session.touch()
            return reply
        if is_confirmation_verdict(text, agree=False):
            if isinstance(pending.get("authorization"), dict) and not pending_actor_matches(pending, identity):
                return "Это подтверждение относится к другому пользователю."
            cancelled = await _clear_pending(session, expected=pending)
            await session.append("user", text)
            reply = "Отменено."
            if review_pending and not cancelled:
                reply = "Подтверждение уже использовано или изменилось. Отмена не выполнена."
            await session.append("assistant", reply)
            await session.touch()
            return reply
        # Ordinary web turns retire the actor's draft/launch review in the user
        # append transaction, even if this session snapshot missed it.
        if not review_pending and (
            not isinstance(pending.get("authorization"), dict) or pending_actor_matches(pending, identity)
        ):
            await _clear_pending(session, expected=pending)

    # 1b) Large-attachment / high-token confirmation flow (before touching the model)
    turn_options = {"supersede_draft_for": identity.actor_binding()} if inbound.channel == WEB_CHANNEL else {}
    state_dict = session.state if isinstance(session.state, dict) else {}
    pending_att = state_dict.get("pending_attachment_confirmation")
    inbound_attachments = list(getattr(inbound, "attachments", None) or [])
    confirm_large_flag = bool(getattr(inbound, "confirm_large_attachments", False))

    if isinstance(pending_att, dict) and not inbound_attachments:
        if is_confirmation_verdict(text, agree=True):
            if not pending_actor_matches(pending_att, identity):
                return "Это подтверждение вложений относится к другому пользователю."
            await _patch_session_state(session, {"pending_attachment_confirmation": None})
            try:
                expiry = datetime.fromisoformat(pending_att["expires_at"])
            except (KeyError, TypeError, ValueError):
                expiry = None
            if expiry is None or expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
                await session.append("user", text)
                reply = "Время ожидания подтверждения вложения истекло. Прикрепите файл заново."
                await session.append("assistant", reply)
                await session.touch()
                return reply
            from app.services.chat_attachments import AttachmentValidationError, attachment_store

            staged_ids = [str(x) for x in (pending_att.get("attachment_ids") or []) if x]
            staged_text = str(pending_att.get("text") or text)
            try:
                loaded_pairs = attachment_store.build_turn_payloads(
                    tenant_id=resolution.tenant_id,
                    user_id=identity.user_id,
                    attachment_ids=staged_ids,
                )
                inbound_attachments = [pair[1] for pair in loaded_pairs]
                text = staged_text
                user_request = pending_att.get("user_request") or staged_text
                confirm_large_flag = True
            except AttachmentValidationError as exc:
                await session.append("user", text)
                await session.append("assistant", exc.message)
                await session.touch()
                return exc.message
        elif is_confirmation_verdict(text, agree=False):
            if not pending_actor_matches(pending_att, identity):
                return "Это подтверждение вложений относится к другому пользователю."
            from app.services.chat_attachments import attachment_store

            staged_ids = [str(x) for x in (pending_att.get("attachment_ids") or []) if x]
            await _patch_session_state(session, {"pending_attachment_confirmation": None})
            try:
                attachment_store.cleanup_actor(
                    tenant_id=resolution.tenant_id,
                    user_id=identity.user_id,
                    attachment_ids=staged_ids or None,
                )
            except Exception:
                pass
            await session.append("user", text)
            reply = "Отправка большого вложения отменена, временные файлы удалены."
            await session.append("assistant", reply)
            await session.touch()
            return reply
        else:
            if pending_actor_matches(pending_att, identity):
                await _patch_session_state(session, {"pending_attachment_confirmation": None})

    if inbound_attachments:
        from app.services.chat_attachments import (
            AttachmentValidationError,
            PreparedAttachment,
            attachment_store,
            evaluate_turn_attachments,
            format_transcript_attachment_header,
            resolve_workspace_attachment_policy,
        )

        policy = await resolve_workspace_attachment_policy(
            tenant_id=resolution.tenant_id,
            user_id=identity.user_id,
        )
        prepared_objs: list[PreparedAttachment] = []
        for att in inbound_attachments:
            prepared_objs.append(
                PreparedAttachment(
                    id=str(att.get("id") or "0" * 32),
                    tenant_id=resolution.tenant_id,
                    user_id=identity.user_id,
                    filename=str(att.get("filename") or "file.txt"),
                    extension=str(att.get("extension") or ".txt"),
                    content_type=str(att.get("content_type") or "text/plain"),
                    kind=str(att.get("kind") or "document"),
                    size_bytes=int(att.get("size_bytes") or 0),
                    sha256=str(att.get("sha256") or ""),
                    estimated_tokens=int(att.get("estimated_tokens") or 0),
                    estimated_cost_usd=float(att.get("estimated_cost_usd") or 0.0),
                    extracted_text=att.get("extracted_text"),
                    extracted_chars=int(att.get("extracted_chars") or 0),
                    total_chars=int(att.get("total_chars") or 0),
                    page_count=att.get("page_count"),
                    extracted_pages=att.get("extracted_pages"),
                    omitted_pages=int(att.get("omitted_pages") or 0),
                    row_count=att.get("row_count"),
                    extracted_rows=att.get("extracted_rows"),
                    omitted_rows=int(att.get("omitted_rows") or 0),
                    width=att.get("width"),
                    height=att.get("height"),
                    truncated=bool(att.get("truncated")),
                    extraction_summary=str(att.get("extraction_summary") or ""),
                    omission_notice=att.get("omission_notice"),
                    requires_confirmation=bool(att.get("requires_confirmation")),
                    confirmation_reasons=list(att.get("confirmation_reasons") or []),
                    confirmation_prompt=att.get("confirmation_prompt"),
                    model_name=policy.model_name,
                    model_max_tokens=policy.model_max_tokens,
                )
            )
        try:
            eval_result = evaluate_turn_attachments(prepared_objs, policy)
        except AttachmentValidationError as exc:
            # Clean up rejected staged files so invalid/unsupported uploads do not linger
            staged_ids = [str(att.get("id")) for att in inbound_attachments if att.get("id")]
            try:
                attachment_store.cleanup_actor(
                    tenant_id=resolution.tenant_id,
                    user_id=identity.user_id,
                    attachment_ids=staged_ids,
                )
            except Exception:
                pass
            await session.append("user", text)
            await session.append("assistant", exc.message)
            await session.touch()
            return exc.message

        if eval_result["requires_confirmation"] and not confirm_large_flag:
            from datetime import timedelta

            staged_ids = [str(att.get("id")) for att in inbound_attachments if att.get("id")]
            pending_payload = {
                "kind": "large_attachment_turn",
                "user_request": user_request,
                "text": text,
                "attachment_ids": staged_ids,
                "estimated_tokens": eval_result["total_estimated_tokens"],
                "model_name": eval_result["model_name"],
                "model_max_tokens": eval_result["model_max_tokens"],
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
                "authorization": {
                    "version": 3,
                    "actor": identity.actor_binding(),
                    "session_id": session.id,
                },
            }
            await _patch_session_state(session, {"pending_attachment_confirmation": pending_payload})
            header = format_transcript_attachment_header(inbound_attachments)
            await session.append("user", f"{header}\n{text}" if header else text, **turn_options)
            prompt_reply = (
                f"{eval_result['confirmation_prompt']}\n" "[выбор: Да, подтверждаю отправку вложений | Отмена]"
            )
            await session.append("assistant", prompt_reply)
            await session.touch()
            return prompt_reply

    # 2) Model loop with tool calling
    if inbound_attachments:
        from app.services.chat_attachments import attachment_store, format_transcript_attachment_header

        header = format_transcript_attachment_header(inbound_attachments)
        transcript_user_text = f"{header}\n{text}" if header else text
    else:
        transcript_user_text = text

    current = await session.append("user", transcript_user_text, **turn_options)
    messages = await _build_messages(
        session,
        identity,
        turn_attachments=inbound_attachments,
        raw_user_text=text,
        through_id=getattr(current, "id", None),
    )
    if messages is None:
        return "Переписка изменилась. Отправьте сообщение ещё раз."
    request_id = getattr(current, "id", None)
    draft_scope = {"draft_request_id": request_id} if inbound.channel == WEB_CHANNEL and request_id is not None else {}
    reply_out = await _run_tool_loop(
        session, messages, tool_specs_for(identity), limit, identity, user_request=user_request, **draft_scope
    )
    if inbound_attachments:
        from app.services.chat_attachments import attachment_store

        staged_ids = [str(att.get("id")) for att in inbound_attachments if att.get("id")]
        try:
            attachment_store.cleanup_actor(
                tenant_id=resolution.tenant_id,
                user_id=identity.user_id,
                attachment_ids=staged_ids,
            )
        except Exception:
            pass
    return reply_out


def tool_specs_for(identity: RuntimeIdentity | None) -> list[dict[str, Any]]:
    """Tool schemas the model may see for this caller.

    A member is offered only tools their access level may call, so the agent
    neither proposes nor stages actions the member cannot perform. Dispatch
    still rechecks fresh rights before any effect (`_dispatch_or_stage`).
    """
    specs = tool_specs()
    # The internal handler needs the review for confirmed dispatch. The
    # model neither supplies it nor needs to see it in its request schema.
    for index, schema in enumerate(specs):
        function = schema.get("function") or {}
        if function.get("name") in {"source_delete", "task_plan_drafts", LAUNCH_CONFIRM_TOOL}:
            from copy import deepcopy

            public = deepcopy(schema)
            field = "confirmation" if function["name"] == "source_delete" else "review"
            public["function"]["parameters"]["properties"].pop(field, None)
            specs[index] = public
    if identity is None or identity.user is None:
        return specs
    allowed: list[dict[str, Any]] = []
    with permission_scope(identity.user, is_owner=identity.is_owner, member_grants=identity.member_grants):
        for schema in specs:
            spec = TOOL_REGISTRY.get((schema.get("function") or {}).get("name"))
            if spec is None:
                continue
            if spec.name in {"task_plan_drafts", LAUNCH_CONFIRM_TOOL} and (
                getattr(identity, "channel", None) != WEB_CHANNEL
                or not all(
                    has_permission_by_codename(identity.user, f"planner.task.{right}") for right in ("view", "update")
                )
            ):
                continue
            if spec.required_permission is None:
                allowed.append(schema)
                continue
            permission_key = _canonical_permission_key(spec.required_permission)
            if permission_key is not None and has_permission_by_codename(identity.user, permission_key):
                allowed.append(schema)
    return allowed


_LAUNCH_PREREQUISITES = frozenset(
    {
        "source_add",
        "source_enable",
        "scenario_create",
        "scenario_update",
        "work_task_create",
        "work_task_edit",
        "work_task_editor_draft",
        "work_task_instruction_template_apply",
    }
)


_ADVISORY_BLOCKED_NON_CONFIRM_TOOLS = frozenset(
    {
        "collect_now",
        "documents_entry_run",
        "memory_set",
        "llm_model_test",
        "propose_contact_merge",
    }
)


def _is_advisory_blocked_tool(name: str, spec: Any | None) -> bool:
    if name in LEGACY_SCHEDULE_WRITES or name in _ADVISORY_BLOCKED_NON_CONFIRM_TOOLS:
        return True
    return bool(spec is not None and spec.confirm)


def _advisory_only_tools(specs: list[dict]) -> list[dict]:
    """Remove write, launch, and confirmation tools once a turn enters advisory mode."""
    return [
        schema
        for schema in specs
        if not _is_advisory_blocked_tool(
            (schema.get("function") or {}).get("name") or "",
            TOOL_REGISTRY.get((schema.get("function") or {}).get("name") or ""),
        )
    ]


_CHAT_WRAPPER_PREFIX_RE = re.compile(r"^(?:\[[^\n]*\]\s*\n)+")
# Keep titles, quoted examples and query strings out of intent classification.
# The original text stays intact in both the model prompt and the transcript.
_QUOTED_PAYLOAD_RE = re.compile(r"""«[^«»]*»|„[^„“]*“|“[^“”]*”|"[^"]*"|(?<!\w)'[^']*'(?!\w)""")
_REQUEST_PREFIX_RE = re.compile(r"^(?:(?:теперь|тогда|пожалуйста|отдельно|да|please|now)[, ]+)+", re.I)
_NON_MUTATION_ADVICE_RE = re.compile(
    r"(?:без\s+сохранени|не\s+сохраня|не\s+создава|ничего\s+не\s+меня|пока\s+не\s+меня|"
    r"только\s+совет|просто\s+посовету|\bне\s+(?:переимен|измен|обнов|публику|опублик|удаля|удали|сохрани|создай)|"
    r"do\s+not\s+save|don't\s+save|don't\s+create|advice\s+only)",
    re.IGNORECASE,
)
_NO_LAUNCH_RE = re.compile(
    r"\b(?:без\s+(?:\w+\s+){0,2}запуск|не\s+(?:\w+\s+){0,2}запус|without\s+(?:running|launching)|don't\s+run)", re.I
)
_SAVE_REQUEST_RE = re.compile(r"^(?:(?:пока )?только )?(?:сохрани(?:те)?|опубликуй(?:те)?|save|publish)\b", re.I)
_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?;])\s+")
_QUESTION_RE = re.compile(r"\?(?:\s|$|[?!])")
_LAUNCH_REQUEST_RE = re.compile(
    r"(?:^|[,;]|\b(?:и|затем|потом|теперь|and|then|now))\s*(?:(?:сразу|тут же|немедленно|затем|потом|теперь|then|now)\s+)*"
    r"(?:запусти(?:те)?|выполни(?:те)?\s+задачу|"
    r"(?:включи|активируй|возобнови|повтори)(?:те)?\s+запуск|"
    r"run|launch|(?:activate|resume)\s+(?:(?:the|this)\s+)?(?:task|launch))\b",
    re.I,
)
_END_ADVICE_RE = re.compile(
    r"^(?:(?:спасибо|нет)[,!\s]+)?(?:совет\s+больше\s+не\s+нужен|(?:закончим|заверши|закончи|прекрати)\s+"
    r"(?:обсуждение|консультацию|планирование)|отказываюсь\s+от\s+предложения|отмени\s+предложение|"
    r"не\s+надо|не\s+нужно|отмена|cancel|stop\s+planning)[.!\s]*$",
    re.I,
)
_EXPLICIT_MUTATION_RE = re.compile(
    r"(?:измени|обнови|замени|поменяй)\s+(?:поисковые\s+)?запросы\b|"
    r"(?:дай|выдай|предоставь|отзови)\b.{1,80}\b(?:право|права|доступ)\b|"
    r"(?:добавь|создай|подключи|отключи|включи)\s+(?:новый\s+)?источник\b|"
    r"(?:собери(?:те)?|collect)\b.{0,60}\b(?:данн|источник|контент|пост|новост|материал|source|data)|"
    r"(?:включи|активируй|возобнови|приостанови|отмени)(?:те)?\s+(?:ожидание|запуск)\b|"
    r"(?:переименуй|измени\s+(?:название|описание|срок|приоритет|статус|задач|черновик|план)|"
    r"обнови\s+(?:задач|название|описание|срок|приоритет|статус|черновик)|"
    r"(?:создай|подготовь|пересобери)(?:те)?\s+(?:связанные\s+)?(?:черновики|цепочку)\b|"
    r"создай(?:те)?\s+(?:новую\s+)?задач|запусти(?:те)?\b|поставь\s+расписание|"
    r"(?:закрой|заверши|открой|приостанови|возобнови)\s+задач|отмени\s+запуск|"
    r"примени\s+(?:шаблон|изменения)|удали\s+(?:задач|источник)|"
    r"\b(?:rename|create|update|delete|run|activate|pause|resume|cancel)\s+(?:(?:a|the)\s+)?(?:task|plan|draft|launch)\b)",
    re.IGNORECASE,
)
_GRANT_OR_CONNECT_RE = re.compile(
    r"(?:доступ\s+(?:\S+\s+){0,3}(?:выдан|одобрен|подтвержд\w*|разреш\w*)|"
    r"(?:разрешил\w*|выдал\w*|подтвердил\w*)\s+(?:\S+\s+){0,2}доступ|"
    r"(?:подключи\w*|выбрал\w*)\s+(?:папк\w*|диск|аккаунт|подключени\w*)|"
    r"(?:открой|откройте)\s+(?:подключени\w*|диалог|выбор\s+папки|настройк\w*\s+папки)|"
    r"\b(?:grant\s+approv\w*|access\s+granted|open\s+(?:the\s+)?(?:connection|folder)\s+dialog)\b)",
    re.IGNORECASE,
)
_ADVISORY_REQUEST_RE = re.compile(
    r"^(?:как\w*|что|чем|зачем|почему|кто|где|когда|сколько|стоит ли|нужно ли|можно ли|"
    r"нужен совет|посоветуй|предложи|подскажи|объясни|поясни|расскажи|разбей|раздели|проверь(?:те)?|проверить|"
    r"how|what|why|which|should|advise|suggest|split|check)\b|"
    r"\b(?:одна задача или|одной задачей или|one task or|разбить на цепочк|разделить на шаги)",
    re.I,
)


def _extract_user_utterance(content: Any) -> str:
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "") for item in content if isinstance(item, dict) and item.get("type") == "text"
        ]
        text = "\n".join(parts)
    else:
        text = str(content or "")
    text = text.strip()
    if not text:
        return ""
    return _CHAT_WRAPPER_PREFIX_RE.sub("", text).strip()


def _request_text(messages: list[dict[str, Any]], user_request: str | None) -> str:
    if user_request is None:
        # Direct loop callers have no adapter context. Live turns always pass the
        # original request separately from the model-facing transcript.
        user_request = next(
            (_extract_user_utterance(m.get("content")) for m in reversed(messages) if m.get("role") == "user"), ""
        )
    request = _QUOTED_PAYLOAD_RE.sub("…", user_request)
    return _REQUEST_PREFIX_RE.sub("", " ".join(request.split()))


def _advisory_active(session: Any) -> bool:
    state = getattr(session, "state", None)
    return bool(isinstance(state, dict) and state.get("advisory_exchange_active"))


def _is_advisory_turn(
    session: Any, messages: list[dict[str, Any]], *, user_request: str | None = None, seed_reply: str | None = None
) -> bool:
    """Classify the request before exposing tools, independently of the model's response."""
    if seed_reply is not None:
        return False
    utterance = _request_text(messages, user_request)
    first = _SENTENCE_BREAK_RE.split(utterance, maxsplit=1)[0]
    if _NON_MUTATION_ADVICE_RE.search(utterance) or _QUESTION_RE.search(first):
        return True
    # A follow-up question about results does not cancel a leading command.
    if _SAVE_REQUEST_RE.match(first) or _EXPLICIT_MUTATION_RE.match(first):
        return False
    if _QUESTION_RE.search(utterance) or _ADVISORY_REQUEST_RE.search(utterance) or _NO_LAUNCH_RE.search(utterance):
        return True
    return _advisory_active(session)


def _conversation_tools(session: Any, specs: list[dict]) -> list[dict]:
    """Narrow the model's view without changing registry contracts or other conversations."""
    if conversation_task_id(session) is None:
        return specs
    visible = []
    for schema in specs:
        function = schema["function"]
        if function["name"] == "work_task_create":
            continue
        if function["name"] == "work_task_run":
            from copy import deepcopy

            schema = deepcopy(schema)
            required = schema["function"]["parameters"]["required"]
            if "expected_revision" not in required:
                required.append("expected_revision")
        elif function["name"] in ADVISORY_PLANNING_TOOLS:
            from copy import deepcopy

            schema = deepcopy(schema)
            schema["function"]["parameters"]["properties"].pop("task_id", None)
        visible.append(schema)
    return visible


async def _preflight_stale_work_task(name: str, args: dict[str, Any]) -> str | None:
    """Reject stale expected_version before staging a doomed confirmation button.

    Returns a structured tool-error payload when the live task version already
    differs from the model-supplied expected_version so the tool loop can call
    ``work_task_get`` and stage once with fresh data in the same turn.
    """
    if not name.startswith("work_task_"):
        return None
    task_id = args.get("task_id")
    if type(task_id) is not int or task_id < 1:
        return None
    expected_version = args.get("expected_version")
    if expected_version is None and name == "work_task_edit" and isinstance(args.get("changes"), dict):
        expected_version = args["changes"].get("expected_version")
    if type(expected_version) is not int or expected_version < 1:
        return None
    try:
        from app.services.planner.canonical_tasks import task_service

        live = await task_service.get(task_id)
    except Exception:
        return None
    live_version = getattr(live, "version", None)
    if type(live_version) is int and live_version != expected_version:
        return _format_tool_result(
            name,
            {
                "error": "The task changed; reload it with work_task_get before retrying",
                "code": "work_task_stale",
                "current_version": live_version,
            },
        )
    return None


async def _dispatch_or_stage(
    session: Any,
    name: str,
    args: Any,
    call_id: Any,
    identity: RuntimeIdentity,
    *,
    advisory_only: bool = False,
    draft_request_id: int | None = None,
    no_launch: bool = False,
    launch_requested: bool = False,
) -> tuple[str, bool]:
    """Fresh identity and declared rights for every tool, before any effect."""
    if name in LEGACY_SCHEDULE_WRITES:
        return "Команда больше не доступна. Откройте карточку задачи и проверьте её текущую версию.", True
    spec = TOOL_REGISTRY.get(name)
    if spec is None:
        return f"Unknown tool: {name}", False
    if not isinstance(args, dict) or any(not isinstance(key, str) for key in args):
        return "Некорректные аргументы инструмента.", False
    if getattr(session, "channel", None) == "web" or name in {"task_plan_drafts", LAUNCH_CONFIRM_TOOL}:
        refusal = task_command_refusal(session, spec, args)
        if refusal:
            return refusal, True
    # Publishing alone never authorizes a launch, even when the request did
    # not match a known save phrase. A save-only confirmation inherits this.
    if name == "work_task_publish" and not launch_requested:
        no_launch = True
    # Staging a T09 activate/retry confirmation requires an explicit affirmative
    # launch/resume request in the user's turn — never a grant approval or generic reply.
    if name == LAUNCH_CONFIRM_TOOL and args.get("operation") in {"activate", "retry"} and not launch_requested:
        no_launch = True
    if no_launch and (
        name in {"work_task_run", "collect_now", "documents_entry_run", "llm_model_test"}
        or (name == "work_task_publish" and args.get("launch_request_key") is not None)
        or (name == LAUNCH_CONFIRM_TOOL and args.get("operation") in {"activate", "retry"})
    ):
        return _format_tool_result(name, {"error": "Launch was not requested.", "code": "launch_blocked"}), False
    if advisory_only and _is_advisory_blocked_tool(name, spec):
        return (
            _format_tool_result(
                name,
                {
                    "error": "Advisory planning turn cannot mutate tasks, launch work, or stage confirmations.",
                    "code": "advisory_write_blocked",
                },
            ),
            False,
        )
    if (name in ADVISORY_PLANNING_TOOLS or name in ASSISTED_LAUNCH_READ_TOOLS) and getattr(
        session, "channel", None
    ) == "web":
        card_id = conversation_task_id(session)
        if card_id is not None and args.get("task_id") is None:
            args = {**args, "task_id": int(card_id)}
    fresh = await refresh_runtime_identity(identity)
    if fresh is None or not fresh.ai_chat_enabled or not session_matches_conversation(session, fresh):
        return "Доступ изменился. Инструмент не выполнен.", True
    with permission_scope(fresh.user, is_owner=fresh.is_owner, member_grants=fresh.member_grants):
        if spec.required_permission is not None:
            permission_key = _canonical_permission_key(spec.required_permission)
            if permission_key is None or not has_permission_by_codename(fresh.user, permission_key):
                return "У вас нет прав для вызова этого инструмента.", False
        if spec.confirm:
            existing = _pending_confirmation(session)
            if (
                existing is not None
                and isinstance(existing.get("authorization"), dict)
                and not pending_actor_matches(existing, fresh)
            ):
                return "Ожидается подтверждение действия другого пользователя.", True
            if name == "task_plan_drafts":
                from app.agent.toolset.linked_drafts import prepare_linked_drafts
                from app.services.planner.tasks import PlannerUnavailable

                if set(args) != {"steps"}:
                    return "Для предложения передайте только шаги и связи между ними.", True
                try:
                    checked = spec.contract.arguments(args, spec.budget)
                    args = await prepare_linked_drafts(checked["steps"])
                    spec.contract.arguments(args, spec.budget)
                except (PermissionError, PlannerUnavailable):
                    return "Нет доступа к одной из карточек или к созданию связанных задач.", True
                except ValueError:
                    return "Проверьте названия и связи. Все шаги должны входить в одну цепочку без циклов.", True
                no_launch = True
            if name == LAUNCH_CONFIRM_TOOL:
                from app.agent.tool_contracts import ToolInputError
                from app.agent.toolset.assisted_launch import LaunchPreparationError, prepare_launch_confirmation

                if set(args) != {"task_id", "operation", "expected_version", "expected_revision"}:
                    return (
                        "Для подтверждения запуска передайте только номер задачи, операцию, версию задачи и ревизию плана.",
                        True,
                    )
                try:
                    checked = spec.contract.arguments(args, spec.budget)
                    args = await prepare_launch_confirmation(
                        task_id=checked["task_id"],
                        operation=checked["operation"],
                        expected_version=checked["expected_version"],
                        expected_revision=checked["expected_revision"],
                    )
                    spec.contract.arguments(args, spec.budget)
                except LaunchPreparationError as exc:
                    return exc.message, True
                except (ToolInputError, ValueError):
                    return "Проверьте параметры запуска через task_launch_preview и повторите запрос.", True
                no_launch = True
            if name == "source_delete":
                # Never accept a model-supplied snapshot. Stage only server-issued
                # impact data under the usual one-use, actor-bound intent.
                if set(args) != {"source_id"} or type(args["source_id"]) is not int or args["source_id"] < 1:
                    return "Для удаления укажите только номер источника.", True
                from app.agent.toolset.sources import preview_source_delete
                from app.services.collection.source_delete_review import same_review

                try:
                    review = await preview_source_delete(args["source_id"])
                except Exception as exc:
                    _log_runtime_failure(logging.WARNING, "source_review_failed", exc)
                    return "Не удалось проверить связи источника. Удаление не подготовлено.", True
                if review.get("error"):
                    return review["error"], True
                previous = existing.get("args") if existing and existing.get("name") == name else None
                stamp = review["confirmation"]
                if isinstance(previous, dict) and same_review(previous.get("confirmation"), stamp):
                    stamp = previous["confirmation"]
                args = {**args, "confirmation": stamp}
            if name in {"work_task_set_participant", "work_task_update_queries"}:
                from app.agent.tool_contracts import ToolInputError

                try:
                    args = spec.contract.arguments(args, spec.budget)
                except ToolInputError:
                    from app.agent.toolset.work_tasks import _failure

                    return _format_tool_result(name, _failure("invalid")), False
            stale_error = await _preflight_stale_work_task(name, args)
            if stale_error is not None:
                return stale_error, False
            if _same_pending_intent(existing, name, args):
                # The same action is already waiting for the owner's «да». Staging
                # it again produced duplicate intents for one request («создай
                # источник», then «сделай»): the second attempt answers the
                # existing question instead of creating a twin. The text repeats
                # the question verbatim so the transcript never shows the same
                # «pending» line twice without explaining why.
                return (
                    "Это действие уже ждёт вашего ответа — повторно не создано.\n"
                    f"{_human_confirmation(name, existing.get('args') or args)}"
                ), True
            intent = make_pending_intent(fresh, session, spec, args, call_id)
            if intent is None:
                return "Не удалось безопасно подготовить подтверждение.", True
            # Keep the request outside tool arguments. It permits another
            # confirmation after setup, never the launch itself or a repeat.
            if (
                no_launch
                or name == "work_task_run"
                or (name == "work_task_publish" and args.get("launch_request_key") is not None)
            ):
                intent["no_launch"] = True
            elif launch_requested and name in _LAUNCH_PREREQUISITES:
                intent["launch_requested"] = True
            if name in {"task_plan_drafts", LAUNCH_CONFIRM_TOOL}:
                from app.models.managers.agent_session_manager import agent_sessions

                state = await agent_sessions.stage_draft_confirmation(session.id, draft_request_id, intent)
                if state is None:
                    return "Запрос изменился. Чтобы увидеть текущее предложение, отправьте «Покажи данные».", True
                session.state = state
            else:
                await _set_pending(session, intent)
            return _human_confirmation(name, intent["args"]), True
        try:
            with memory_actor_scope(fresh.user_id, fresh.is_owner):
                result = await call_tool(name, args)
            return _format_tool_result(name, result), False
        except Exception as e:  # existing handler-error semantics; global redaction is separate
            _log_runtime_failure(logging.WARNING, "agent_tool_failed", e)
            if name.startswith("work_task_"):
                return _tool_failure_line(name, e), False
            return f"Tool error: {e}", False


async def _run_tool_loop(
    session: Any,
    messages: list[dict],
    specs: list[dict],
    limit: Optional[float],
    identity: RuntimeIdentity,
    *,
    seed_reply: Optional[str] = None,
    user_request: str | None = None,
    draft_request_id: int | None = None,
    no_launch: bool = False,
    launch_requested: bool = False,
) -> str:
    """Model loop: ask, execute tools, ask again — bounded by AGENT_MAX_ITERATIONS.

    `seed_reply` prefixes the final answer without being persisted by this
    function (the caller already wrote it to the transcript) — it is how a
    confirmed tool's «Выполнено: …» survives a resumed plan.
    """
    if getattr(session, "channel", None) == "web":
        specs = _conversation_tools(session, specs)
    reply: Optional[str] = seed_reply
    request = _request_text(messages, user_request) if seed_reply is None else ""
    advisory_turn = _is_advisory_turn(session, messages, user_request=request, seed_reply=seed_reply)
    launch_requested = launch_requested or any(
        not _QUESTION_RE.search(sentence)
        and (
            _LAUNCH_REQUEST_RE.search(sentence)
            or (_SAVE_REQUEST_RE.match(sentence) and re.search(r"\bс (?:немедленным )?запуском\b", sentence, re.I))
        )
        for sentence in _SENTENCE_BREAK_RE.split(request)
    )
    if (
        _NO_LAUNCH_RE.search(request)
        or (_SAVE_REQUEST_RE.match(request) and not launch_requested)
        or (_GRANT_OR_CONNECT_RE.search(request) and not launch_requested)
    ):
        no_launch = True
    # Declining a proposal cannot authorize a write on the cancellation turn.
    keep_advice = advisory_turn and not _END_ADVICE_RE.fullmatch(request)
    # Keep revisions read-only across text-only replies and history trimming.
    # Only chat state changes here. No proposal or task data is stored.
    if keep_advice != _advisory_active(session):
        await _patch_session_state(session, {"advisory_exchange_active": keep_advice or None})
    if advisory_turn:
        specs = _advisory_only_tools(specs)
    for _iteration in range(max(1, settings.AGENT_MAX_ITERATIONS)):
        fresh = await refresh_runtime_identity(identity)
        if fresh is None or not fresh.ai_chat_enabled or not session_matches_conversation(session, fresh):
            denied = "Доступ к рабочему пространству изменился. Запрос остановлен."
            await session.append("assistant", denied)
            return _join_replies(reply, denied)
        if limit and await _cost_today() >= limit:
            reply = _join_replies(reply, f"{LIMIT_REACHED_PREFIX} расходов исчерпан во время обработки запроса.")
            break

        try:
            response = await _chat(messages, specs, budget=await _spend_remaining())
        except Exception as e:  # noqa: BLE001
            # Keep provider bodies and traceback details out of runtime logs.
            # The existing user-facing status classification is unchanged.
            _log_runtime_failure(logging.ERROR, "agent_llm_call_failed", e)
            error_reply = _llm_error_reply(e)
            reply = _join_replies(reply, error_reply)
            await session.append("assistant", error_reply)
            break
        if response is None:
            # The cap, not a model: no paid model is worth switching to.
            reply = _join_replies(reply, f"{LIMIT_REACHED_PREFIX} расхода исчерпан.")
            break

        tool_calls = response.get("tool_calls") or []
        content = (response.get("content") or "").strip()
        await _record_usage(session, response.get("usage") or {})
        hint = _model_failure_hint(response)
        if hint:
            reply = _join_replies(reply, hint)
        ceiling = _usage_ceiling(response.get("_model_failures") or [])
        if ceiling is not None and not (response.get("content") or "").strip():
            # Every try hit its output limit before producing text: say so
            # instead of sending the owner to a cheaper model again.
            reason = (
                f"Ответ не поместился: у моделей лимит вывода {ceiling} токенов. "
                "Выберите модель с большим лимитом (например, с настройкой max_tokens)."
            )
            await session.append("assistant", reason)
            reply = _join_replies(reply, reason)
            break

        if not tool_calls:
            text = content or "Готово."
            reply = _join_replies(reply, text)
            await session.append("assistant", text)
            break

        # Persist assistant turn, then execute each tool call. The in-flight
        # assistant message goes back to the API on the next iteration, so it
        # needs the wire shape (`function.arguments` as a JSON string) — the
        # flat call this loop dispatches on is rejected by the provider.
        public_calls = [_transcript_call(call) for call in tool_calls]
        assistant_row = await session.append("assistant", content, tool_calls=public_calls)
        messages.append(
            {
                "role": "assistant",
                "content": content or None,
                "tool_calls": [to_openai_call(call) for call in public_calls],
            }
        )

        if not advisory_turn and any((call.get("name") or "") in ADVISORY_PLANNING_TOOLS for call in tool_calls):
            advisory_turn = True
            await _patch_session_state(session, {"advisory_exchange_active": True})
            specs = _advisory_only_tools(specs)

        draft_batch = any(call.get("name") == "task_plan_drafts" for call in tool_calls)
        handoff_batch = any(call.get("name") == "task_resource_handoff" for call in tool_calls)
        if handoff_batch:
            # Once a turn explains missing resources / opens a connection handoff,
            # keep activate/retry blocked across ALL remaining iterations of this turn.
            no_launch = True
        launch_batch = any(call.get("name") == LAUNCH_CONFIRM_TOOL for call in tool_calls) and not handoff_batch
        stop_loop = False
        stop_output = None
        tool_output = ""
        for call in tool_calls:
            name = call.get("name") or ""
            args = call.get("arguments") or {}
            if stop_loop:
                # Every provider tool_call needs a result, but no later call may run
                # or replace the first staged intent in this assistant batch.
                tool_output = "Не выполнено: обработка остановлена на предыдущем инструменте."
            else:
                tool_output, stop_loop = await _dispatch_or_stage(
                    session,
                    name,
                    args,
                    call.get("id"),
                    identity,
                    advisory_only=(
                        advisory_turn
                        or (draft_batch and name != "task_plan_drafts")
                        or (launch_batch and name != LAUNCH_CONFIRM_TOOL)
                    ),
                    draft_request_id=draft_request_id,
                    no_launch=no_launch or handoff_batch,
                    launch_requested=launch_requested,
                )
                if stop_loop:
                    stop_output = tool_output
            await session.append("tool", tool_output, tool_call_id=call.get("id"))
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": tool_output})

        if stop_loop:
            # A staged confirmation is the turn's answer. Persist both any brief
            # lead-in content and the confirmation question on assistant_row so
            # reloaded web transcripts never lose the prompt or its buttons.
            # For draft and T09 launch reviews show only server-verified text.
            staged_text = stop_output if (draft_batch or launch_batch) else _join_replies(content, stop_output)
            if staged_text and staged_text != content:
                await _write_staged_reply(assistant_row, staged_text)
            reply = _join_replies(reply, stop_output)
            break
    else:
        reply = _join_replies(reply, "Достигнут лимит итераций агента.")

    if not reply:
        reply = "Не удалось получить ответ агента."
        await session.append("assistant", reply)

    await session.touch()
    return reply


def _model_failure_hint(response: dict | None) -> str:
    """One short line naming each model that failed before the answer.

    The owner asked for exactly this: state which model failed and why, then
    move on. Provider names and model ids only — never a response body.
    """
    from app.services.ai.llm_client import FAILURE_LABELS

    failures = (response or {}).get("_model_failures") or []
    if not failures:
        return ""
    # A budget stop is not a model switch the owner should chase: it has its
    # own message, and naming the paid row here would read as an outage.
    switched = [item for item in failures if item.get("reason") != "budget"]
    if not switched:
        return ""
    parts = [f"{item.get('model')} — {FAILURE_LABELS.get(item.get('reason'), item.get('reason'))}" for item in switched]
    return "Переключил модель: " + "; ".join(parts) + "."


def _llm_error_reply(exc: BaseException, *, locale: str | None = None) -> str:
    """A short, actionable LLM failure line for the chat — never the raw body.

    `httpx.HTTPStatusError` stringifies to `<status>: <response text>`, which for
    a provider is a JSON error document (hundreds of characters, English keys).
    Dropping it from the reply keeps the transcript readable; the status is the
    part that tells the person what to do, so it stays. 4xx means our request or
    the configuration is wrong, 5xx means the provider is unavailable — and the
    two need different reactions, so they are named rather than both called
    "ошибка".
    """
    from app.agent.context import ContextOverflow

    if isinstance(exc, ContextOverflow):
        return "Запрос и резерв ответа превышают окно контекста модели. Сократите запрос или вложения либо выберите модель с большим окном."
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        message = PresentationMessage(MessageId.LLM_REQUEST_FAILED)

    elif status == 401 or status == 403:
        message = PresentationMessage(MessageId.LLM_AUTH_REJECTED)
    elif status == 429:
        message = PresentationMessage(MessageId.LLM_RATE_LIMITED)
    elif 400 <= status < 500:
        message = PresentationMessage(MessageId.LLM_REQUEST_REJECTED, {"status": status})
    else:
        message = PresentationMessage(MessageId.LLM_UNAVAILABLE, {"status": status})
    return render_message(message, locale=locale)


async def _handle_feedback(session: Any, inbound: Any, command: str, text: str) -> str:
    """Record /good or /bad <note> against the last assistant reply."""
    from app.models import AgentMessage
    from app.models.managers.agent_feedback_manager import agent_feedback

    rated = (
        await AgentMessage.objects.filter(session_id=session.id, role="assistant")
        .order_by(AgentMessage.id.desc())
        .first()
    )
    if rated is None:
        return "Оценивать пока нечего — я ещё ничего не отвечал в этом чате."

    note = text[len(command) :].strip() or None
    if command == "/bad" and not note:
        note = "без заметки"
    await agent_feedback.create(
        session_id=session.id,
        message_id=rated.id,
        vote="good" if command == "/good" else "bad",
        note=note,
        voter_channel=getattr(inbound, "channel", None),
        voter_external_id=str(getattr(inbound, "user_id", "") or "") or None,
    )
    reply = "Спасибо, учту." if command == "/good" else f"Принято, учту: {note}"
    await session.append("user", text)
    await session.append("assistant", reply)
    await session.touch()
    return reply


async def _handle_memory_command(session: Any, resolution: Any, text: str) -> str:
    """/memory clear — drop this actor's facts. Watermarks survive."""
    parts = text.split(None, 1)
    sub = parts[1].strip().lower() if len(parts) > 1 else ""
    if sub != "clear":
        return "Использование: /memory clear — стереть выученные факты о себе."
    from app.models.managers.agent_memory_manager import agent_memory

    with memory_actor_scope(resolution.user_id, resolution.is_owner):
        removed = await agent_memory.clear_facts()
    await session.append("user", text)
    reply = f"Память очищена: удалено фактов — {removed}."
    await session.append("assistant", reply)
    await session.touch()
    return reply


async def _build_messages(
    session: Any,
    identity: RuntimeIdentity,
    *,
    turn_attachments: list[dict[str, Any]] | None = None,
    raw_user_text: str | None = None,
    through_id: int | None = None,
    resume_from: int | None = None,
) -> list[dict] | None:
    """System prompt (+ style and learned memory) and session history."""
    from app.agent.context import ResumedMessages

    history = await session.history(through_id=through_id, resume_from=resume_from)
    if through_id is not None and not history:
        return None
    if turn_attachments and history:
        from app.services.chat_attachments import build_turn_user_message_content

        for idx in range(len(history) - 1, -1, -1):
            if history[idx].get("role") == "user":
                history[idx] = {
                    "role": "user",
                    "content": build_turn_user_message_content(
                        raw_user_text if raw_user_text is not None else str(history[idx].get("content") or ""),
                        turn_attachments,
                    ),
                }
                break
    with memory_actor_scope(identity.user_id, identity.is_owner):
        prompt = await build_system_prompt(actor_user_id=identity.user_id, is_owner=identity.is_owner)
    history.insert(0, {"role": "system", "content": prompt})
    if isinstance(history, ResumedMessages):
        history.active_start += 1
    return history


async def build_system_prompt(*, actor_user_id: int | None = None, is_owner: bool = False) -> str:
    """System prompt (+ style and learned memory) and session history."""
    from app.agent.prompts import (
        ANALYTICS_SECTION,
        ATTACHMENT_SECTION,
        CONNECTION_HANDOFF_PROMPT_SECTION,
        QUICK_REPLIES_SECTION,
        SCENARIO_SECTION,
        TASK_SECTION,
        render_style_block,
    )
    from app.core.tenant_context import current_tenant_id
    from app.models.managers.agent_memory_manager import agent_memory
    from app.models.managers.tenant_manager import tenants

    # Use env var if set, otherwise fall back to the built-in default.
    system_prompt = settings.AGENT_SYSTEM_PROMPT or DEFAULT_SYSTEM_PROMPT

    sections = [
        system_prompt,
        SCENARIO_SECTION,
        TASK_SECTION,
        ANALYTICS_SECTION,
        ATTACHMENT_SECTION,
        QUICK_REPLIES_SECTION,
        CONNECTION_HANDOFF_PROMPT_SECTION,
    ]

    tenant = None
    tid = current_tenant_id()
    if tid is not None:
        tenant = await tenants.get(id=tid)
    style_block = render_style_block(getattr(tenant, "agent_style", None) if tenant else None)
    if style_block:
        sections.append(style_block)

    # Append custom system prompt override from workspace settings
    if tenant and tenant.agent_system_prompt:
        sections.append(tenant.agent_system_prompt)

    if actor_user_id is None:
        from app.agent.identity import current_memory_actor

        actor = current_memory_actor()
        if actor is not None:
            actor_user_id, is_owner = actor
    facts = await agent_memory.snapshot(limit=20, include_legacy=False) if actor_user_id is not None else []
    if facts:
        lines = "\n".join(f"- {f.key}: {f.value}" for f in facts)
        sections.append(f"Личные факты участника (выучены из его общения, могут устареть):\n{lines}")
    if actor_user_id is not None and is_owner:
        legacy = await agent_memory.legacy_snapshot(limit=20)
        if legacy:
            lines = "\n".join(f"- {f.key}: {f.value}" for f in legacy)
            sections.append(f"Унаследованные факты общей памяти для владельца (могут устареть):\n{lines}")

    if tid is not None:
        from app.services.workspace.memory import load_active_memory_blocks

        sections.extend(await load_active_memory_blocks(tid, actor_user_id))

    return "\n\n".join(sections)


async def _chat(messages: list[dict], specs: list[dict], *, budget: Optional[float] = None) -> Optional[dict]:
    """Call the LLM with tool specs + provider fallback.

    Returns `{content, tool_calls, usage}`, or None when `budget` is exhausted:
    the caller must stop the turn instead of spending past today's cap.
    """
    from app.core.tenant_context import current_tenant_id
    from app.models.managers.tenant_manager import tenants
    from app.services.ai.llm_client import chat_with_fallback

    # Get workspace-level overrides
    max_tokens = settings.AGENT_MAX_TOKENS
    temperature = settings.AGENT_TEMPERATURE

    tid = current_tenant_id()
    tenant = await tenants.get(id=tid) if tid is not None else None
    if tenant:
        if tenant.agent_max_tokens is not None:
            max_tokens = tenant.agent_max_tokens
        if tenant.agent_temperature is not None:
            temperature = tenant.agent_temperature

    # The workspace may name the model for this chat; otherwise the ★ default
    # (`is_default`) starts. Either way the call walks this user's own
    # models on failure, most-proven first — see `chat_with_fallback`.
    from app.services.ai.llm_client import _payload_has_media

    narrative_model = await _preferred_agent_model(tenant, require_image=_payload_has_media(messages))
    if budget is not None and budget <= 0:
        return None
    failures: list = []
    response = await chat_with_fallback(
        messages,
        preferred_model=narrative_model,
        budget=budget,
        tools=specs,
        max_tokens=max_tokens,
        temperature=temperature,
        accounting_purpose="agent_chat",
        agent_effort=(
            getattr(tenant, "agent_reasoning_effort", None) if getattr(tenant, "agent_model_id", None) else None
        ),
        failures=failures,
    )
    if failures:
        logger.info("agent_model_failures count=%s reasons=%s", len(failures), [f["reason"] for f in failures])
    return response


async def _preferred_agent_model(tenant: Any, *, require_image: bool = False):
    """The model this workspace names for the agent chat, else the ★ default.

    `tenants.agent_model_id` is a numeric FK. An unavailable explicit selection
    fails closed; automatic selection never crosses personal catalogs.
    """
    from app.models import LLMModel

    if require_image and tenant is not None and hasattr(tenant, "allows_model_type"):
        if not tenant.allows_model_type("image"):
            raise ValueError("Workspace plan does not allow image-capable models")

    identity = getattr(tenant, "agent_model_id", None)
    if identity is not None:
        from app.core.personal_catalog_context import current_catalog_owner_id
        from app.services.ai.personal_catalog import eligible_chat_model

        model = await LLMModel.objects.select_related("provider").get(id=identity, is_active=True)
        allowed = tenant.plan_limits().get("model_types") if tenant else None
        if model is not None and eligible_chat_model(model, user_id=current_catalog_owner_id(), allowed_types=allowed):
            if require_image and "image" not in (model.capabilities or ()):
                raise ValueError("Configured chat model does not support image attachments")
            return model
        raise ValueError("Configured chat model is unavailable; reselect a personal model")
    return await LLMModel.objects.resolve_default_model("image" if require_image else "text")


async def _cost_today() -> float:
    """Today's USD spend in this workspace: agent chat + digest summaries + learning/reflect."""
    from app.services.tenancy.resolver import daily_cost_today

    return await daily_cost_today()


async def _spend_remaining() -> Optional[float]:
    """USD left in today's cap, if one applies to this workspace.

    A free model serves for free, but the cap is a budget on the workspace, not
    a permission for one model: past it the chat stops instead of quietly
    switching the owner to a paid provider.
    """
    from app.agent.runtime import tenant_daily_cost_limit
    from app.core.tenant_context import current_tenant_id

    tid = current_tenant_id()
    if tid is None:
        return None
    try:
        limit = await tenant_daily_cost_limit(tid)
        if not limit:
            return None
        return max(0.0, float(limit) - await _cost_today())
    except Exception as error:  # noqa: BLE001 — a budget probe never blocks a chat turn
        _log_runtime_failure(logging.WARNING, "agent_budget_probe_failed", error)
        return None


def _usage_ceiling(failures: list) -> Optional[int]:
    """The tightest `max_tokens` among failed tries, if all of them were truncated.

    A free model whose output limit cuts the answer before any text is not a
    network problem: retrying the next model with the same budget repeats it.
    """
    reasons = [f.get("reason") for f in failures]
    if not reasons or any(r != "truncated" for r in reasons):
        return None
    ceilings = [f.get("max_tokens") for f in failures if isinstance(f.get("max_tokens"), int)]
    return min(ceilings) if ceilings else None


async def _record_usage(session: Any, usage: dict) -> None:
    if not usage:
        return
    from app.models.managers.agent_message_manager import agent_messages

    await agent_messages.record_usage(session_id=session.id, usage=usage)
