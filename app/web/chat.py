"""Chat with the agent in the browser — `/chat`.

The messenger chat and this page are the *same* conversation, not a second
implementation: `app/agent/runtime.py::handle_web_message` reuses the shared
turn (`_handle_in_tenant`) with the workspace the middleware already resolved,
so the daily cost cap, the confirmation gate, the session row and every tool
behave exactly as they do in Telegram.

What the web adds is the transport: a transcript read from
`agent_messages`, and a POST that renders the reply inline instead of
polling a job.
"""

from __future__ import annotations

import json as json_mod
import logging
import re
from datetime import timezone
from typing import Annotated, Any

from dateutil import parser as dateutil_parser
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse

from app.agent.context import strip_task_topic as _strip_task_topic
from app.services.citations import (
    apply_strict_grounded_prefix,
    parse_strict_grounded_flag,
    source_refs_from_evidence_context,
    strip_strict_grounded_prefix,
)
from app.services.task_chat import (
    ChatScope,
    TaskChatDenied,
    task_chat_actor_id,
    task_chat_service,
)
from app.web.chat_workspace import retired_task_selection
from app.web.chat_workspace import router as workspace_router
from app.web.deps import add_flash, ensure_csrf, render, render_section_denied
from app.web.nav import section_of

router = APIRouter(prefix="/chat")
router.include_router(workspace_router)

# Transcript depth on first paint. The loop only ever feeds the last 20 turns
# to the model (see `agent_messages.recent`), so a long page is scroll, not
# context.
TRANSCRIPT_LIMIT = 40
MAX_CONNECTOR_SEARCH_FORM_BYTES = 65_536
# P22-T14: the global conversation lives at `/chat`, and `/chat` stays a
# compatible entry to the same page and endpoints. The selector is server-side.
CHAT_ENTRY_PATHS = ("/chat", "/chat")
# Page intents are non-evidence handoffs: they never resolve catalog records or widen data access.
PAGE_CONTEXTS = frozenset({"new_task"})
NEW_TASK_PAGE_CONTEXT = "new_task"
_NEW_TASK_PAGE_PREFIX = (
    "[Контекст страницы: Новая задача — подбор типа задачи, источников и расписания. "
    "Если пользователь просит совета «одна задача или цепочка», сначала используй task_plan_advice "
    "и не сохраняй и не запускай ничего без отдельной просьбы; пока не запускай выполнение без подтверждения. "
    "Для создания связанных черновиков по отдельной просьбе предложи task_plan_drafts с подтверждением. "
    "Для проверки недостающих ресурсов и ссылки на диалог подключения используй task_resource_handoff; "
    "перед запуском связанной задачи отдельно проверь task_launch_preview и подтверди через task_launch_confirm.]\n"
)


def _clean_page_context(raw: str | None) -> str:
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        return ""
    if value not in PAGE_CONTEXTS:
        raise HTTPException(400, "Некорректный контекст страницы")
    return value


def _chat_path(request: Request) -> str:
    """The entry the caller actually used, so redirects stay on it."""
    path = getattr(getattr(request, "url", None), "path", "") or ""
    return "/chat" if path == "/chat" or path.startswith("/chat/") else "/chat"


def _conversation_task_id(value: str | None) -> int | None:
    """Only an omitted selector or explicit main names the general chat."""
    if value in (None, "", "main"):
        return None
    if not isinstance(value, str) or not re.fullmatch(r"task:[1-9][0-9]{0,9}", value):
        raise TaskChatDenied("conversation_unavailable")
    task_id = int(value[5:])
    if task_id > 2**31 - 1:
        raise TaskChatDenied("conversation_unavailable")
    return task_id


def _conversation_value(scope: ChatScope | None) -> str:
    return f"task:{scope.task_id}" if scope is not None and scope.is_task else "main"


def _scope_public(scope: ChatScope | None) -> dict:
    """Template-facing description of the conversation, never a client selector."""
    if scope is None:
        return {
            "kind": "main",
            "value": "main",
            "title": "Основной чат",
            "task_id": None,
            "scenario": "",
            "step": "",
            "available": True,
            "delegation": True,
            "reason": "",
        }
    return {
        "kind": scope.kind,
        "value": _conversation_value(scope),
        "title": scope.title,
        "task_id": scope.task_id,
        "scenario": scope.scenario_name,
        "step": scope.step,
        "available": True,
        "delegation": scope.delegation,
        "reason": scope.reason,
    }


async def _scope_for(value: str | None, *, allocate: bool) -> ChatScope:
    """Resolve the selected conversation on the server; the client only names it.

    `allocate=True` is the send path: the first message of a task conversation
    creates its binding once. Reads never allocate.
    """
    task_id = _conversation_task_id(value)
    if task_id is None:
        return await task_chat_service.conversation(None)
    if allocate:
        return await task_chat_service.ensure_task_conversation(task_id)
    return await task_chat_service.conversation(task_id)


def _scope_error_page(request: Request, reason: str, is_ajax: bool):
    """An unavailable selection is explicit, and it has no composer target."""
    scope = _scope_public(None)
    scope.update({"available": False, "title": "Разговор недоступен", "reason": reason})
    if is_ajax:
        return JSONResponse(
            {"error": "Разговор с задачей недоступен", "code": reason, "conversation": scope},
            status_code=403,
        )
    return render(
        request,
        "web/chat.html",
        section="chat",
        messages=[],
        is_owner=_is_owner(request),
        awaiting_confirmation=False,
        attachment_policy={},
        scoped_context=None,
        active_boundary="cloud",
        connector_search={"enabled": False, "devices": []},
        chat_model={"label": "", "is_auto": True},
        conversation=scope,
        conversation_value="main",
        conversation_tabs=[],
    )


async def _tabs(request: Request, before: int | None = None) -> dict:
    """Keep the saved window cursor independent of the visible tabs."""
    try:
        tasks, anchor = await task_chat_service.task_conversation_page(before=before)
    except PermissionError:
        tasks, anchor = [], None
    cursor = {"anchor": anchor, "token": _page_token(request, "tasks", anchor)} if anchor else None
    tabs = [
        {
            "value": f"task:{item['task_id']}",
            "title": item["title"],
            "saved": item.get("saved", False),
            "scenario": item["scenario_name"],
            "task_id": item["task_id"],
            "delegation": item["delegation"],
            "reason": item["reason"],
        }
        for item in tasks
    ]
    return {"conversation_tabs": tabs, "saved_cursor": cursor}


def _format_message_time(dt_val) -> str:
    """Format created_at for display: RU format, always with the full date.

    Accepts either a datetime object or an ISO-format string from the DB.
    Both sides of the dialog show the same stamp, so a hovered assistant
    reply reads exactly like the author's message next to it.
    """
    if dt_val is None:
        return ""

    # Parse string if needed (DB returns ISO format like "2026-10-04 11:56:36.630582+00:00")
    if isinstance(dt_val, str):
        dt_val = dateutil_parser.parse(dt_val)

    # Use UTC (database stores UTC, Moscow is UTC+3)
    local = dt_val.astimezone(timezone.utc)
    return local.strftime("%d.%m.%Y, %H:%M")


def _json_block_html(json_text: str) -> str:
    """Wrap a JSON payload in the styled block with a working copy button.

    The copy handler is inline ``onclick`` because the markup is injected via
    ``x-html`` — Alpine does not initialise elements added that way.

    Escaping order matters: HTML-escape first, then JS-escape the payload for
    the template literal, then ``&quot;``-escape the double quotes so they do
    not terminate the attribute.
    """
    display = json_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    js_safe = display.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${").replace('"', "&quot;")
    return (
        '<div class="json-block">'
        '<div class="json-block-header">'
        '<span class="json-block-label">JSON</span>'
        f'<button type="button" class="json-copy-btn" onclick="navigator.clipboard.writeText(`{js_safe}`)">'
        "Копировать</button>"
        "</div>"
        '<pre class="whitespace-pre-wrap break-all text-xs text-cyan-200">'
        f"{display}"
        "</pre>"
        "</div>"
    )


def _render_assistant_content(content: str | None) -> str:
    """Return content for display; if it's JSON, format it nicely.

    If the content looks like a JSON array or object, wrap it in a
    ```json ``` block so the client renders it with pretty formatting.
    Otherwise return as-is.
    """
    if not content:
        return ""
    # Try to parse as JSON; if it works, format with indentation
    try:
        parsed = json_mod.loads(content)
        # Only format arrays and objects, not plain strings that happen to be valid JSON
        if isinstance(parsed, (list, dict)):
            return json_mod.dumps(parsed, ensure_ascii=False, indent=2)
    except (json_mod.JSONDecodeError, ValueError):
        pass
    # Send raw text; client's renderMarkdown() handles markdown,
    # client-side JS handles JSON blocks.
    return content or ""


def _enrich_message(msg) -> dict:
    """Enrich a message with formatted fields for the template.

    Assistant replies may carry quick-reply choices; they are split off here so
    the bubble never shows the marker and the client renders buttons instead.
    """
    from app.agent.quick_replies import split_quick_replies

    if msg.role == "user":
        cleaned_user = strip_strict_grounded_prefix(_strip_task_topic(msg.content))
        content, options = _editor_draft_display(cleaned_user), []
    else:
        content, options = split_quick_replies(msg.content)
        content = _render_assistant_content(content)
    result = {
        "id": msg.id,
        "role": msg.role,
        "content": content,
        "options": options,
        "created_at": _format_message_time(msg.created_at),
    }
    if options:
        from app.agent.quick_replies import confirmation_line

        if review := confirmation_line(content):
            result["confirmation"] = review
    return result


async def _confirmation_pending(session_id: int | None) -> bool:
    """Whether this conversation waits for a yes/no on a staged action or attachment."""
    if session_id is None:
        return False
    from app.models import AgentSession

    row = await AgentSession.objects.get(id=session_id)
    if row is None:
        return False
    state = row.state if isinstance(row.state, dict) else {}
    return isinstance(state.get("pending_confirmation"), dict) or isinstance(
        state.get("pending_attachment_confirmation"), dict
    )


async def _clear_saved_task_marker(session_id: int | None) -> None:
    """Drop an unconsumed receipt from an earlier, interrupted response."""
    if session_id is None:
        return
    from app.models.managers.agent_session_manager import agent_sessions

    await agent_sessions.patch_state(session_id, {"task_saved": None})


async def _consume_saved_task(scope: ChatScope) -> dict | None:
    """Read-and-clear the receipt of a task write that just committed.

    The runtime writes it only after a confirmed task tool succeeds; the drawer
    uses it for one offer to return to the card. It carries no authority and is
    removed by the read, so a reload cannot replay the prompt.
    """
    if not scope.is_task or scope.session_id is None:
        return None
    from app.models import AgentSession
    from app.models.managers.agent_session_manager import agent_sessions

    row = await AgentSession.objects.get(id=scope.session_id)
    marker = (row.state or {}).get("task_saved") if row is not None else None
    if not isinstance(marker, dict):
        return None
    await agent_sessions.patch_state(scope.session_id, {"task_saved": None})
    if marker.get("task_id") != scope.task_id:
        return None
    return {
        "task_id": scope.task_id,
        "title": scope.title,
        "href": f"/web/tasks/{scope.task_id}",
    }


def _valid_chat_actor(request: Request) -> tuple[Any, int] | None:
    """Verify concrete integer user.id and tenant_id on the request state."""
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    user_id = getattr(user, "id", None)
    if user is None or type(user_id) is not int or user_id <= 0 or type(tenant_id) is not int or tenant_id <= 0:
        return None
    return user, tenant_id


def _is_slash_command(text: str | None) -> bool:
    """Control commands are consumed by the runtime before the model sees them."""
    return bool(text) and text.split()[0].split("@")[0].startswith("/")


def _editor_draft_display(content):
    from app.services.task_editor_drafts import MARKER, draft_payload

    if not content or not content.startswith(MARKER):
        return content

    labels = {
        "title": "Задача",
        "description": "Описание",
        "priority": "Приоритет",
        "due_at": "Срок",
        "due_date": "Срок",
        "assignee_id": "Исполнитель",
        "visibility": "Видимость",
        "task_type": "Тип",
        "platform": "Платформа",
        "platforms": "Платформы",
        "source_types": "Типы источников",
        "source_ids": "Источники",
        "queries": "Фразы",
        "queries_match": "Совпадение",
        "city": "Город",
        "city_id": "ID города",
        "window_type": "Период",
        "rolling_days": "Дней",
        "start_date": "С",
        "end_date": "По",
        "scenario_id": "Сценарий",
        "schedule_type": "Запуск",
        "schedule_time": "Время",
        "schedule_cron": "Расписание",
        "schedule_timezone": "Часовой пояс",
        "digest": "Сводка",
        "usernames": "Пользователи",
        "last_error": "Ошибка сохранения",
    }
    terms = {
        "manual": "Вручную",
        "social": "Мониторинг соцсетей",
        "mail": "Почта и переписка",
        "low": "Низкий",
        "medium": "Обычный",
        "high": "Высокий",
        "critical": "Критический",
        "private": "Только мне",
        "shared": "Команде",
        "workspace": "Пространству",
        "once": "По кнопке",
        "daily": "Ежедневно",
        "weekdays": "По будням",
        "since": "Начиная с",
        "rolling": "Последние дни",
        "fixed": "Между датами",
        "vk": "ВКонтакте",
        "telegram": "Telegram",
        "max": "MAX",
        "any": "Любая фраза",
        "all": "Все фразы",
        "no": "Нет",
    }
    try:
        payload = draft_payload(content)
        if payload.get("fresh_assist"):
            return ""
        task_fields = payload.get("task") or {}
        if not isinstance(task_fields, dict):
            raise TypeError("invalid_editor_draft")
        fields = {**task_fields, **payload["fields"]}
        lines = ["Переданные агенту данные задачи:"]
        for key, value in fields.items():
            if key not in labels or value in (None, "", []):
                continue
            rendered = ", ".join(terms.get(str(v), str(v)) for v in value) if isinstance(value, list) else str(value)
            lines.append(f"{labels[key]}: {terms.get(rendered, rendered)}")
        return "\n".join(lines)
    except (ValueError, KeyError, TypeError):
        return "Переданы настройки задачи. Актуальные данные доступны в карточке."


def _attach_source_refs(
    messages: list[dict],
    source_refs: list[dict[str, Any]],
    *,
    strict_grounded: bool = False,
) -> None:
    """Attach authorized `source_refs` and grounded flag to the latest assistant message."""
    if not messages:
        return
    last = messages[-1]
    if last.get("role") != "assistant":
        return
    if source_refs:
        last["source_refs"] = source_refs
    if strict_grounded:
        last["strict_grounded"] = True


def _display_transcript(messages) -> list[dict]:
    """Presentation only: tool-call placeholders, topic lines, and silent initial drafts stay out of bubbles."""
    items = []
    for msg in messages:
        if msg.role not in ("user", "assistant") or not (msg.content or "").strip():
            continue
        enriched = _enrich_message(msg)
        if (enriched.get("content") or "").strip() or enriched.get("options"):
            items.append(enriched)
    return items


def _membership_role(request: Request) -> str | None:
    """The caller's workspace role codename."""
    tenant_id = getattr(request.state, "tenant_id", None)
    for membership in getattr(request.state, "memberships", []) or []:
        if membership.tenant_id == tenant_id:
            if membership.role is None:
                return None
            codename = membership.role.codename
            value = getattr(codename, "value", None) or getattr(codename, "name", codename)
            return str(value).lower()
    return None


def _membership_role_id(request: Request) -> int | None:
    """The role_id of the caller in the active workspace."""
    tenant_id = getattr(request.state, "tenant_id", None)
    for membership in getattr(request.state, "memberships", []) or []:
        if membership.tenant_id == tenant_id:
            return membership.role_id
    return None


def _is_owner(request: Request) -> bool:
    """True when the caller is the owner of the active workspace."""
    tenant_id = getattr(request.state, "tenant_id", None)
    for membership in getattr(request.state, "memberships", []) or []:
        if membership.tenant_id == tenant_id:
            return membership.is_owner
    return False


def _chat_denied(request: Request, is_ajax: bool):
    """Deny before importing runtime, reading history or mutating messages."""
    perms = getattr(request.state, "web_perms", None)
    if perms is not None and getattr(perms, "can_open_chat", False):
        return None
    message = "Чат недоступен для текущего участника рабочего пространства"
    if is_ajax:
        return JSONResponse({"error": message}, status_code=403)
    return render_section_denied(request, section_of("/chat"))


async def _draft_review_context(request: Request, session_id: int | None):
    """Only the registered, actor-bound session intent supplies editable steps."""
    from app.agent.confirmation import pending_rejection
    from app.agent.identity import resolve_runtime_identity
    from app.agent.tools import TOOL_REGISTRY
    from app.models.managers.agent_session_manager import agent_sessions
    from app.services.tenancy.resolver import Resolution

    actor = _valid_chat_actor(request)
    if not actor or session_id is None:
        raise HTTPException(403, "Нет доступа к предложению.")
    user, tenant_id = actor
    identity = await resolve_runtime_identity(
        Resolution(tenant_id=tenant_id, channel="web", chat_id=str(user.id), user_id=str(user.id))
    )
    session = await agent_sessions.get(id=session_id)
    state = session.state if session and isinstance(session.state, dict) else {}
    pending = state.get("pending_confirmation")
    spec = TOOL_REGISTRY["task_plan_drafts"]
    if not identity or pending_rejection(pending, identity, session, spec):
        raise HTTPException(409, "Предложение изменилось или недоступно. Обновите чат.")
    return session, identity, spec, pending


async def _prepare_revision(identity, spec, pending, steps, *, db=None):
    from app.agent.toolset.linked_drafts import prepare_linked_drafts
    from app.core.permissions import has_permission_by_codename, permission_scope
    from app.services.planner.tasks import PlannerUnavailable

    with permission_scope(identity.user, is_owner=identity.is_owner, member_grants=identity.member_grants):
        if not has_permission_by_codename(identity.user, spec.required_permission):
            raise HTTPException(403, "Нет прав на создание задач.")
        try:
            checked = spec.contract.arguments({"steps": steps}, spec.budget)
            original = pending["args"]
            roots = {s["key"]: s["reuse_task_id"] for s in original["steps"] if "reuse_task_id" in s}
            if roots != {s["key"]: s["reuse_task_id"] for s in checked["steps"] if "reuse_task_id" in s}:
                raise ValueError("changed_draft_roots")
            args = await prepare_linked_drafts(checked["steps"], session=db)
            spec.contract.arguments(args, spec.budget)
            if args["review"]["versions"] != original["review"]["versions"]:
                raise HTTPException(409, "Исходная задача изменилась. Попросите агента обновить предложение.")
            return args
        except (PermissionError, PlannerUnavailable):
            raise HTTPException(403, "Нет доступа к исходным задачам.") from None
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Проверьте названия и связи. Соедините все шаги без циклов.") from None


async def _attach_draft_editor(request: Request, session_id: int | None, messages: list[dict]) -> None:
    last = messages[-1] if messages else None
    if not isinstance(last, dict) or not last.get("confirmation") or "создать черновики №" not in last["confirmation"]:
        return
    from app.agent.toolset.linked_drafts import RESULT_KINDS, draft_review
    from app.agent.toolset.work_tasks import _ADVICE_MAX_STEPS

    try:
        _, identity, spec, pending = await _draft_review_context(request, session_id)
        args = pending["args"]
        if not last["content"].endswith(draft_review(**args)):
            return
        await _prepare_revision(identity, spec, pending, args["steps"])
    except (HTTPException, KeyError, TypeError, ValueError):
        return
    last["proposal"] = {
        "id": pending["intent_id"],
        "steps": args["steps"],
        "conditions": RESULT_KINDS,
        "limit": _ADVICE_MAX_STEPS,
    }


@router.post("/draft-proposal")
async def revise_draft_proposal(
    request: Request,
    conversation: str = Form(...),
    intent: str = Form(...),
    steps: str = Form(...),
    token: str = Form("", alias="_csrf"),
):
    """Replace the review, leaving execution exclusively to the chat confirmation path."""
    from sqlalchemy import select

    from app.agent.confirmation import make_pending_intent
    from app.agent.toolset.linked_drafts import draft_review
    from app.core.database import async_session_maker
    from app.models import TenantUser, User, WorkspaceRole
    from app.models.managers.agent_session_manager import agent_sessions

    if _chat_denied(request, True) is not None or not ensure_csrf(request, token):
        raise HTTPException(403, "Нет доступа. Обновите чат.")
    try:
        scope = await _scope_for(conversation, allocate=False)
    except TaskChatDenied:
        raise HTTPException(403, "Разговор недоступен.") from None
    session, identity, spec, pending = await _draft_review_context(request, scope.session_id)
    if pending["intent_id"] != intent:
        raise HTTPException(409, "Предложение изменилось. Обновите чат.")
    if len(steps) > spec.budget.max_argument_bytes:
        raise HTTPException(413, "Слишком большое предложение.")
    try:
        parsed = json_mod.loads(steps)
    except (ValueError, RecursionError):
        raise HTTPException(422, "Не удалось прочитать шаги.") from None
    async with async_session_maker() as db, db.begin():
        # T07 acquires User -> Tenant -> membership -> role -> existing tasks. Keep those
        # locks until the session swap commits, and compare the locked web identity with
        # the actor and authority checked by pending_rejection before entering the queue.
        args = await _prepare_revision(identity, spec, pending, parsed, db=db)
        authorized = await db.scalar(
            select(TenantUser.id)
            .join(User, User.id == TenantUser.user_id)
            .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .where(
                TenantUser.id == identity.membership_id,
                TenantUser.tenant_id == identity.tenant_id,
                TenantUser.channel == "web",
                TenantUser.external_user_id == identity.external_user_id,
                TenantUser.user_id == identity.user_id,
                TenantUser.is_active.is_(True),
                TenantUser.role_id == identity.membership_role_id,
                WorkspaceRole.codename == identity.workspace_role_codename,
                User.role_id == identity.user_role_id,
                (WorkspaceRole.codename == "owner") | TenantUser.ai_chat_enabled.is_(True),
            )
        )
        if authorized is None:
            raise HTTPException(403, "Доступ к предложению изменился.")
        replacement = make_pending_intent(identity, session, spec, args, pending["tool_call_id"])
        if not replacement:
            raise HTTPException(422, "В чате задачи все шаги должны зависеть от текущей задачи.")
        replacement["no_launch"] = True
        if not await agent_sessions.revise_draft_confirmation(
            db, session.id, session.chat_id, pending, replacement, draft_review(**args)
        ):
            raise HTTPException(409, "Предложение изменилось или срок истёк. Обновите чат.")
    return {"revised": True}


@router.get("")
@router.get("/")
async def chat_page(
    request: Request,
    context_type: str | None = None,
    context_id: str | None = None,
    boundary: str | None = None,
    context_title: str | None = None,
    context_ref: str | None = None,
    conversation: str | None = None,
    page_context: str | None = None,
):
    """Render the transcript; opens no session and spends nothing.

    For AJAX requests returns JSON so the client can update the DOM.
    Supports P12-T06 domain context scoping via query params:
    context_type, context_id, boundary (cloud/company/local_only), context_title, context_ref.
    """
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("accept") or ""
    )

    denied = _chat_denied(request, is_ajax)
    if denied is not None:
        return denied

    clean_page_context = _clean_page_context(page_context)
    if clean_page_context and (
        (isinstance(context_type, str) and context_type.strip()) or (isinstance(context_id, str) and context_id.strip())
    ):
        raise HTTPException(409, "Новая задача не смешивается с выбранным контекстом.")
    session_store = getattr(request, "session", None)
    saved_evidence = session_store.get("evidence_context") if isinstance(session_store, dict) else None
    if clean_page_context == NEW_TASK_PAGE_CONTEXT and saved_evidence:
        # Explicit GET navigation selects a new page context, just as GET /chat
        # clears a prior evidence selection. POST still refuses a stale selection.
        request.session.pop("evidence_context", None)
    scoped_context = None
    if context_type or context_id or boundary:
        from app.services.knowledge.workspace import resolve_context

        scoped_context = await resolve_context(context_type, context_id, boundary)
        # Selection persists server-side so stripping POST fields cannot silently
        # turn a local-bound conversation into an ordinary external turn.
        request.session["evidence_context"] = {
            "context_type": context_type,
            "context_id": context_id,
            "boundary": boundary,
            "tenant_id": getattr(request.state, "tenant_id", None),
        }
    elif not is_ajax:
        request.session.pop("evidence_context", None)

    active_boundary = (scoped_context or {}).get("boundary") or "cloud"
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or tenant_id is None:
        connector_search = {"enabled": False, "devices": []}
        if is_ajax:
            return JSONResponse(
                {
                    "messages": [],
                    "is_owner": False,
                    "scoped_context": scoped_context,
                    "active_boundary": active_boundary,
                    "connector_search": connector_search,
                    "page_context": clean_page_context,
                }
            )
        return render(
            request,
            "web/chat.html",
            section="chat",
            messages=[],
            is_owner=False,
            scoped_context=scoped_context,
            active_boundary=active_boundary,
            connector_search=connector_search,
            chat_model={"label": "", "is_auto": True},
            conversation=_scope_public(None),
            conversation_value="main",
            conversation_tabs=[],
            page_context=clean_page_context,
        )

    connector_search = await _company_connector_search_options(user.id)

    # P22-T14: the selector names a conversation; the server decides whether it
    # exists, whether it is readable, and what its transcript is.
    try:
        scope = await task_chat_service.conversation(_conversation_task_id(conversation))
    except TaskChatDenied as exc:
        return _scope_error_page(request, exc.reason, is_ajax)
    if scope.is_task and clean_page_context:
        raise HTTPException(409, "Контекст новой задачи доступен только в основном чате.")
    messages = await _transcript(scope.session_id)

    # Enrich messages with formatted fields
    enriched = _display_transcript(messages)
    await _attach_draft_editor(request, scope.session_id, enriched)
    scoped_source_refs = source_refs_from_evidence_context(
        scoped_context,
        tenant_id=tenant_id,
        allowed_boundaries=("cloud",),
    )
    _attach_source_refs(enriched, scoped_source_refs)
    from app.services.chat_attachments import resolve_workspace_attachment_policy

    att_policy = await resolve_workspace_attachment_policy(
        tenant_id=tenant_id,
        user_id=user.id,
        tenant_obj=getattr(request.state, "tenant", None),
    )
    policy_dict = att_policy.to_public_dict()

    if is_ajax:
        return JSONResponse(
            {
                "older": _older(request, scope.session_id, messages),
                "messages": enriched,
                "task_chat_started": scope.is_task and (scope.session_id is not None or bool(messages)),
                "awaiting_confirmation": await _confirmation_pending(scope.session_id),
                "is_owner": _is_owner(request),
                "attachment_policy": policy_dict,
                "scoped_context": scoped_context,
                "active_boundary": active_boundary,
                "connector_search": connector_search,
                "conversation": _scope_public(scope),
                "conversation_value": _conversation_value(scope),
                "page_context": clean_page_context,
                **await _tabs(request),
            }
        )

    from app.services.ai.personal_catalog import chat_model_options

    try:
        chat_models = await chat_model_options(user_id=user.id, tenant_id=tenant_id)
    except PermissionError:
        # The picker is a convenience: a catalog read that the request context
        # cannot prove must not take the transcript down with it.
        chat_models = []
    web_perms = getattr(request.state, "web_perms", None)
    can_manage = getattr(web_perms, "can_manage_workspace", None)
    can_select = bool(can_manage is not None and can_manage(tenant_id))
    model_limits = {}
    if can_select and chat_models:
        from app.web.account_limits import picker_limits

        model_limits = await picker_limits(request, chat_models)
    return render(
        request,
        "web/chat.html",
        section="chat",
        older=_older(request, scope.session_id, messages),
        messages=enriched,
        task_chat_intro_empty=scope.is_task and scope.session_id is None and not messages,
        is_owner=_is_owner(request),
        awaiting_confirmation=await _confirmation_pending(scope.session_id),
        attachment_policy=policy_dict,
        scoped_context=scoped_context,
        active_boundary=active_boundary,
        connector_search=connector_search,
        page_context=clean_page_context,
        chat_model=_chat_model_context(request, policy_dict, chat_models),
        chat_model_choices=chat_models,
        can_select_chat_model=can_select,
        model_limits=model_limits,
        conversation=_scope_public(scope),
        conversation_value=_conversation_value(scope),
        **await _tabs(request),
    )


def _chat_model_context(request: Request, policy: dict, options: list[dict] | None = None) -> dict:
    """Model badge for the chat heading: explicit choice or the automatic default."""
    tenant = getattr(getattr(request, "state", None), "tenant", None)
    selected = getattr(tenant, "agent_model_id", None) if tenant is not None else None
    options_list = options or []
    selected_opt = (
        next((item for item in options_list if item["id"] == selected), None) if selected is not None else None
    )
    effective = selected_opt or next((item for item in options_list if item["id"] == policy.get("model_id")), None)
    effective_id = effective["id"] if effective else policy.get("model_id")
    label = (
        str(effective.get("name") or effective.get("label") or "")
        if selected_opt is not None and policy.get("model_id") != selected
        else str(policy.get("model_display_name") or policy.get("model_name") or "")
    )
    effort = getattr(tenant, "agent_reasoning_effort", None) if selected else None
    efforts = effective.get("efforts", {}) if effective and effective["id"] == selected else {}
    return {
        "label": label,
        "is_auto": selected is None,
        "effort": effort if effort in efforts else None,
        "effort_label": efforts.get(effort),
        "id": effective_id,
        "analyze": list(effective["analyze"]) if effective else [],
    }


def chat_return_target(conversation: str, embedded: str) -> str:
    from urllib.parse import urlencode

    target = "/chat"
    if isinstance(conversation, str) and conversation.startswith("task:"):
        target += "?" + urlencode({"conversation": conversation, "embedded": int(embedded == "1")})
    return target


@router.post("/model")
async def chat_model_update(
    request: Request,
    conversation: str = Form(""),
    embedded: str = Form(""),
    model_id: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    """Change the workspace chat model from the composer picker.

    Changing a workspace-wide choice requires workspace management permission.
    """
    target = chat_return_target(conversation, embedded)
    headers = getattr(request, "headers", {})
    is_ajax = headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in headers.get("accept", "")

    def failure(message: str, status_code: int):
        if is_ajax:
            return JSONResponse({"error": message}, status_code=status_code, headers={"Cache-Control": "no-store"})
        add_flash(request, "error", message)
        return RedirectResponse(target, status_code=303)

    tenant_id = getattr(request.state, "tenant_id", None)
    perms = getattr(request.state, "web_perms", None)
    can_manage = getattr(perms, "can_manage_workspace", None)
    user = getattr(request.state, "web_user", None)
    if user is None or tenant_id is None or can_manage is None or not can_manage(tenant_id):
        return failure("Недостаточно прав для смены модели чата", 403)
    if not ensure_csrf(request, token):
        return failure("Сессия истекла, попробуйте ещё раз", 403)
    try:
        from app.services.ai.chat_reasoning import supported_efforts

        raw_id, separator, effort = model_id.partition(":")
        selected_id = int(raw_id) if raw_id.strip() else None
        from app.services.ai.personal_catalog import validate_chat_model

        selected = await validate_chat_model(user_id=user.id, tenant_id=tenant_id, model_id=selected_id)
        if separator and (selected is None or effort not in supported_efforts(selected)):
            raise ValueError("Unsupported reasoning effort")
    except (ValueError, PermissionError):
        return failure("Модель недоступна для пользователя или пространства", 422)
    from app.models.managers.tenant_manager import tenants

    saved_id = selected.id if selected is not None else None
    updated = await tenants.update_by_id(tenant_id, agent_model_id=saved_id, agent_reasoning_effort=effort or None)
    if updated is None:
        return failure("Рабочее пространство недоступно", 409)
    if is_ajax:
        from app.services.chat_attachments import resolve_workspace_attachment_policy

        policy = await resolve_workspace_attachment_policy(tenant_id=tenant_id, user_id=user.id, tenant_obj=updated)
        policy_data = policy.to_public_dict()
        return JSONResponse(
            {
                "model_id": saved_id,
                "effort": effort or None,
                "label": (getattr(selected, "name", None) if selected else None) or policy_data["model_display_name"],
                "attachment_policy": policy_data,
            },
            headers={"Cache-Control": "no-store"},
        )
    add_flash(request, "success", "Модель чата обновлена")
    return RedirectResponse(target, status_code=303)


async def _company_connector_search_options(owner_id: int) -> dict:
    """Expose only active, online, already-consented company roots to this owner."""
    from app.core.config import settings

    if not settings.LOCAL_CONNECTOR_ENABLED or not settings.LOCAL_CONNECTOR_SECURITY_REVIEWED:
        return {"enabled": False, "devices": []}
    try:
        from app.services.local_connector.runtime import get_gateway
        from app.services.local_connector.wire import TOKEN, ConnectorUnavailable

        gateway = get_gateway()
        devices = await gateway.store.list_owned(owner_id=owner_id, limit=100)
        options = []
        for device in devices:
            roots = device.cloud_roots if isinstance(device.cloud_roots, list) else []
            roots = sorted({root for root in roots if type(root) is str and re.fullmatch(TOKEN, root)})
            if device.revoked_at is None and device.id in gateway.channels.sessions and roots:
                options.append({"id": device.id, "name": device.device_name_encrypted, "roots": roots})
        return {"enabled": bool(options), "devices": options}
    except ConnectorUnavailable:
        return {"enabled": False, "devices": []}


@router.post("/connector-search")
async def chat_connector_search(request: Request):
    """Search one selected company connector and return references outside model context."""
    denied = _chat_denied(request, True)
    if denied is not None:
        return denied
    try:
        content_length = request.headers.get("content-length")
        if content_length is not None and int(content_length) > MAX_CONNECTOR_SEARCH_FORM_BYTES:
            return JSONResponse({"error": "Запрос слишком велик."}, status_code=413)
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/x-www-form-urlencoded"
        ):
            return JSONResponse({"error": "Некорректный формат запроса."}, status_code=400)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_CONNECTOR_SEARCH_FORM_BYTES:
                return JSONResponse({"error": "Запрос слишком велик."}, status_code=413)
            body.extend(chunk)
        request._body = bytes(body)
        form = await request.form(max_files=0, max_fields=20, max_part_size=MAX_CONNECTOR_SEARCH_FORM_BYTES)
    except (ValueError, TypeError):
        return JSONResponse({"error": "Некорректный формат запроса."}, status_code=400)
    allowed_fields = {"_csrf", "query", "device_id", "roots"}
    if set(form.keys()) != allowed_fields or any(
        len(form.getlist(name)) != 1 for name in ("_csrf", "query", "device_id")
    ):
        return JSONResponse({"error": "Некорректный формат запроса."}, status_code=400)
    token = form.get("_csrf")
    if not ensure_csrf(request, token):
        return JSONResponse({"error": "Сессия истекла, обновите страницу."}, status_code=403)
    actor = _valid_chat_actor(request)
    if actor is None:
        return JSONResponse({"error": "Не авторизован."}, status_code=401)
    user, _tenant_id = actor

    from app.core.config import settings

    if not settings.LOCAL_CONNECTOR_ENABLED or not settings.LOCAL_CONNECTOR_SECURITY_REVIEWED:
        return JSONResponse({"error": "Поиск подключённых папок недоступен."}, status_code=503)
    query = form.get("query", "")
    raw_device_id = form.get("device_id", "")
    roots = form.getlist("roots")
    if (
        not isinstance(query, str)
        or not isinstance(raw_device_id, str)
        or not re.fullmatch(r"[1-9][0-9]{0,9}", raw_device_id)
    ):
        return JSONResponse({"error": "Укажите запрос, устройство и согласованные папки."}, status_code=400)
    device_id = int(raw_device_id)
    if device_id > 2_147_483_647:
        return JSONResponse({"error": "Укажите запрос, устройство и согласованные папки."}, status_code=400)
    query = query.strip()
    if not query or len(query.encode("utf-8")) > 4096:
        return JSONResponse({"error": "Укажите запрос, устройство и согласованные папки."}, status_code=400)
    if not 1 <= len(roots) <= 16 or len(set(roots)) != len(roots):
        return JSONResponse({"error": "Выберите согласованные папки."}, status_code=400)

    try:
        from app.api.v1.endpoints.files_connectors import SearchReleaseResponse
        from app.services.local_connector.runtime import get_gateway
        from app.services.local_connector.wire import TOKEN, ConnectorUnavailable, SearchArgs

        if any(type(root) is not str or not re.fullmatch(TOKEN, root) for root in roots):
            return JSONResponse({"error": "Некорректная область поиска."}, status_code=400)
        gateway = get_gateway()
        devices = await gateway.store.list_owned(owner_id=user.id, limit=100)
        device = next((item for item in devices if item.id == device_id), None)
        if (
            device is None
            or device.revoked_at is not None
            or device_id not in gateway.channels.sessions
            or not set(roots) <= set(device.cloud_roots or [])
        ):
            return JSONResponse({"error": "Поиск недоступен для выбранной области."}, status_code=404)
        args = SearchArgs(query=query, roots=roots).checked()
        dispatch = await gateway.search(owner_id=user.id, device_ids=[device_id], args=args)
        return SearchReleaseResponse(
            request=request,
            gateway=gateway,
            owner_id=user.id,
            roots=roots,
            dispatch=dispatch,
            references_only=True,
        )
    except ConnectorUnavailable:
        return JSONResponse({"error": "Поиск подключённых папок недоступен."}, status_code=404)
    except Exception:
        return JSONResponse({"error": "Поиск подключённых папок недоступен."}, status_code=503)


@router.post("")
async def chat_send(
    request: Request,
    text: str = Form(""),
    token: str = Form("", alias="_csrf"),
    task_id: Annotated[int | None, Form()] = None,
    attachment_ids: str | None = Form(None),
    confirm_large: str | None = Form(None),
    context_type: str | None = Form(None),
    context_id: str | None = Form(None),
    boundary: str | None = Form(None),
    conversation: Annotated[str, Form()] = "",
    draft_context: str | None = Form(None),
    page_context: str | None = Form(None),
    strict_grounded: str | None = Form(None),
):
    """Run one agent turn and show the answer on the same page.

    For AJAX requests (X-Requested-With / Accept: application/json) returns
    JSON with the enriched transcript so the browser can append messages
    without a full page reload.
    """
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("accept") or ""
    )

    denied = _chat_denied(request, is_ajax)
    if denied is not None:
        return denied

    if not ensure_csrf(request, token):
        if is_ajax:
            return JSONResponse({"error": "Сессия истекла, попробуйте ещё раз"}, status_code=403)
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/chat", status_code=302)

    actor = _valid_chat_actor(request)
    if actor is None:
        if is_ajax:
            return JSONResponse({"error": "Не авторизован"}, status_code=401)
        return RedirectResponse("/chat", status_code=302)
    user, tenant_id = actor
    clean_page_context = _clean_page_context(page_context)

    if task_id is not None:
        if is_ajax:
            return retired_task_selection()
        add_flash(request, "error", "Выберите задачу заново в чате.")
        return RedirectResponse("/web/chat", status_code=303)

    session_store = getattr(request, "session", None)
    saved_context = (session_store.get("evidence_context") if isinstance(session_store, dict) else None) or {}
    if saved_context and saved_context.get("tenant_id") != tenant_id:
        raise HTTPException(403, "Контекст принадлежит другому пространству. Снимите выбор.")
    if clean_page_context == NEW_TASK_PAGE_CONTEXT:
        if saved_context:
            raise HTTPException(
                409,
                "Выбран другой контекст. Нажмите «Открыть весь чат», чтобы начать новую задачу без него.",
            )
        if (isinstance(context_type, str) and context_type.strip()) or (
            isinstance(context_id, str) and context_id.strip()
        ):
            raise HTTPException(409, "Новая задача не смешивается с выбранным контекстом.")
    selected_context = None
    # Reject a forged replacement of the selected record/boundary. A GET handoff
    # is required to change context; a normal GET /chat explicitly clears it.
    if saved_context:
        for key, value in (("context_type", context_type), ("context_id", context_id), ("boundary", boundary)):
            if isinstance(value, str) and value != saved_context[key]:
                raise HTTPException(403, "Контекст изменился. Откройте его повторно.")
        context_type, context_id, boundary = (saved_context[k] for k in ("context_type", "context_id", "boundary"))
    if (isinstance(context_type, str) and context_type.strip()) or (isinstance(context_id, str) and context_id.strip()):
        from app.services.knowledge.workspace import resolve_context

        try:
            selected_context = await resolve_context(context_type, context_id, boundary or "cloud")
        except PermissionError as exc:
            raise HTTPException(403, "Доступ к выбранному контексту изменился. Снимите выбор.") from exc
        # The shared runtime currently has no end-to-end local/company routing
        # guarantee. Refuse, rather than claiming a local badge makes it safe.
        if selected_context["data_boundary"] != "cloud":
            raise HTTPException(403, "Этот контекст нельзя передавать в облачный чат. Локальный маршрут не настроен.")
    elif isinstance(boundary, str) and boundary.strip() and boundary.strip() != "cloud":
        raise HTTPException(403, "Этот контекст нельзя передавать в облачный чат. Локальный маршрут не настроен.")

    raw_att_ids = attachment_ids if isinstance(attachment_ids, str) else ""
    parsed_att_ids = [item.strip() for item in raw_att_ids.split(",") if item.strip()]
    confirm_large_flag = (confirm_large if isinstance(confirm_large, str) else "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    strict_grounded_flag = parse_strict_grounded_flag(strict_grounded)

    text = (text if isinstance(text, str) else "").strip()
    if not text and parsed_att_ids:
        text = "Проанализируй прикреплённые вложения в контексте моих задач."
    if not text:
        if is_ajax:
            return JSONResponse({"error": "Пустое сообщение"}, status_code=400)
        return RedirectResponse("/chat", status_code=302)
    user_request = text
    raw_is_slash = _is_slash_command(text)

    # Reject a task conversation combined with a new-task page intent before
    # allocating a session/binding as a side effect of _scope_for.
    if clean_page_context:
        try:
            if _conversation_task_id(conversation) is not None:
                raise HTTPException(409, "Контекст новой задачи доступен только в основном чате.")
        except TaskChatDenied:
            pass

    # P22-T14: resolve the selected conversation before any model spend. The
    # selector only names it; rights, binding and scenario are rechecked here.
    try:
        scope = await _scope_for(conversation, allocate=True)
    except TaskChatDenied as exc:
        message = {
            "task_closed": "Задача закрыта: история сохранена, новые поручения недоступны.",
        }.get(exc.reason, "Разговор с задачей недоступен")
        if is_ajax:
            return JSONResponse({"error": message, "code": exc.reason}, status_code=403)
        add_flash(request, "error", message)
        return RedirectResponse(_chat_path(request), status_code=303)

    if scope.is_task and clean_page_context:
        raise HTTPException(409, "Контекст новой задачи доступен только в основном чате.")
    pending_confirmation = await _confirmation_pending(scope.session_id)
    if scope.is_task:
        # A slash command (/stop clears the dialog, /help, ...) is handled by the
        # runtime by its first token; wrapping it in the task topic would turn
        # it into an ordinary model prompt.
        if not _is_slash_command(text) and not pending_confirmation:
            text = (
                f"[Разговор по задаче: #{scope.task_id} {scope.title}"
                + (f" | сценарий: {scope.scenario_name}" if scope.scenario_name else "")
                + (f" | шаг: {scope.step}" if scope.step else "")
                + " | Сначала прочитай work_task_get (включая editor_draft, title, description и last_error) "
                + "и scenario_list. Если в editor_draft есть last_error, сначала понятно объясни пользователю "
                + "причину ошибки сохранения и предложи, как её исправить. "
                + "Используй данные из черновика, заголовка и описания задачи, не переспрашивая уже заполненное; "
                + "для новой задачи предложи подходящий сценарий (название и ID), если нужен анализ, "
                + "и черновик настроек перед показом длинного списка вопросов; задавай не больше одного короткого "
                + "уточняющего вопроса только по действительно недостающему параметру. "
                + "Когда пользователь описал цель новой задачи, предложи понятные title и description. "
                + "Перед work_task_edit всегда вызови work_task_get в текущем ходе (не бери version из старых сообщений), "
                + "затем сохраняй их через work_task_edit (scope='occurrence', актуальная expected_version из work_task_get) "
                + "с подтверждением. Сохраняй незавершённые параметры через work_task_editor_draft "
                + "по отдельной просьбе пользователя. "
                + "Для замены инструкции опубликованного плана предложи активные социальные шаблоны "
                + "и покажи черновик через work_task_instruction_template_preview. Сохраняй его только по просьбе "
                + "пользователя через work_task_instruction_template_apply с подтверждением кнопкой. "
                + "После work_task_edit / work_task_editor_draft / work_task_publish (включая вызов с "
                + "launch_request_key, который сразу запускает задачу) прямо сообщи, что именно "
                + "сохранено в задаче и, если запуск запрошен, что он запрошен. Не показывай служебные "
                + "имена инструментов и коды статусов (todo, in_progress): говори по-русски о результате. "
                + "Если пользователь просит совета по структуре (одна задача или цепочка, пересмотр шагов), "
                + "используй task_plan_advice простым русским языком и не меняй карточку, черновик или план, "
                + "не ставь подтверждение и не запускай выполнение в этом совещательном ходе. "
                + "Для создания связанных черновиков по отдельной просьбе вызови task_plan_drafts, "
                + "указав в reuse_task_id номер этой карточки как начало цепочки. "
                + "Если не хватает ресурсов или нужно открыть диалог подключения, используй task_resource_handoff "
                + "без выдачи прав и без запуска; перед запуском связанной задачи отдельно проверь "
                + "task_launch_preview и запроси одноразовое подтверждение через task_launch_confirm. "
                + "Не создавай дубликат через work_task_create; подключения требуют отдельного разрешения. "
                + "При запросе запуска не требуй слов «с оплатой» и не предупреждай о цене модели. "
                + "Если план уже опубликован и не меняется, не публикуй план повторно. Проверь work_task_runs "
                + "и work_task_plan_get. По запросу на запуск вызови work_task_run с expected_revision. "
                + "Следующие инструкции относятся к публикации нового или изменённого плана. "
                + "Для платного анализа не задавай отдельный прозаический вопрос про оплату: проверь план с "
                + "pay_with_own_account=true. Для немедленного выполнения, в том числе платного анализа, "
                + "вызови work_task_publish с launch_request_key: одна стандартная кнопка подтверждает "
                + "оплату, сохранение и запуск. Не дублируй запуск через work_task_run после "
                + "подтверждённого work_task_publish с launch_request_key и не проси подтвердить "
                + "сохранение плана ещё раз.]\n"
                + text
            )

    turn_attachments: list[dict] = []
    if parsed_att_ids:
        from app.services.chat_attachments import (
            AttachmentValidationError,
            attachment_store,
            evaluate_turn_attachments,
            resolve_workspace_attachment_policy,
        )

        try:
            loaded_pairs = attachment_store.build_turn_payloads(
                tenant_id=tenant_id,
                user_id=user.id,
                attachment_ids=parsed_att_ids,
            )
            policy = await resolve_workspace_attachment_policy(
                tenant_id=tenant_id,
                user_id=user.id,
                tenant_obj=getattr(request.state, "tenant", None),
            )
            evaluate_turn_attachments([pair[0] for pair in loaded_pairs], policy)
            turn_attachments = [pair[1] for pair in loaded_pairs]
        except AttachmentValidationError as exc:
            if exc.code in {"model_capability_unsupported", "model_token_limit_exceeded"}:
                attachment_store.cleanup_actor(tenant_id=tenant_id, user_id=user.id, attachment_ids=parsed_att_ids)
            if is_ajax:
                return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
            add_flash(request, "error", exc.message)
            return RedirectResponse("/chat", status_code=302)

    if selected_context:
        text = (
            f"[Сохранённый контекст: {selected_context['title']} | {selected_context['source_ref']} | "
            f"{selected_context['citation_anchor']} | {selected_context['revision_hash']}]\n"
            f"{selected_context['excerpt']}\n\n{text}"
        )

    clean_draft = (draft_context if isinstance(draft_context, str) else "").strip()
    if clean_draft and not raw_is_slash and not pending_confirmation:
        text = (
            "[Черновик сценария со страницы — используй заполненные поля как отправную точку, "
            "не переспрашивай уже указанное]\n"
            f"{clean_draft[:4000]}\n\n{text}"
        )
    if clean_page_context == NEW_TASK_PAGE_CONTEXT and not raw_is_slash and not pending_confirmation:
        text = f"{_NEW_TASK_PAGE_PREFIX}{text}"
    text = apply_strict_grounded_prefix(
        text,
        strict_grounded=strict_grounded_flag,
        is_slash_command=raw_is_slash,
        pending_confirmation=pending_confirmation,
    )

    from app.agent.runtime import LIMIT_REACHED_PREFIX, handle_web_message, web_session_id

    # A receipt left by an interrupted response must not reappear later. The
    # runtime writes a fresh one during this turn when a task write commits.
    # A main-chat turn can also run a task tool, so every turn clears it.
    saved_task = None
    await _clear_saved_task_marker(scope.session_id)

    # The runtime reloads the owner membership before it admits a paid turn.
    try:
        extra_kwargs: dict = {}
        # Page drafts, excerpts and task metadata are context, never action requests.
        if text != user_request:
            extra_kwargs["user_request"] = user_request
        if scope.is_task:
            extra_kwargs["conversation_chat_id"] = task_chat_actor_id(user.id, scope.task_id)
        if turn_attachments:
            extra_kwargs["attachments"] = turn_attachments
            if confirm_large_flag:
                extra_kwargs["confirm_large_attachments"] = True
        reply = await handle_web_message(
            text,
            tenant_id=tenant_id,
            user_id=user.id,
            role_id=_membership_role_id(request),
            role_codename=_membership_role(request),
            **extra_kwargs,
        )

        # A spent daily cap is not an answer: it is a refusal. It becomes a real
        # 429 with a code, so the browser styles it as a failure instead of
        # showing "200 with an apology" where the message looked lost.
        limit_reached = isinstance(reply, str) and reply.startswith(LIMIT_REACHED_PREFIX)
        if is_ajax and limit_reached:
            return JSONResponse(
                {"error": reply, "code": "daily_limit_reached", "messages": []},
                status_code=429,
            )

        if reply is None:
            if is_ajax:
                return JSONResponse({"error": "Агент не ответил — попробуйте ещё раз"}, status_code=500)
            add_flash(request, "error", "Агент не ответил — попробуйте ещё раз")

        # The first turn in the main chat creates its session inside the
        # runtime; the scope resolved before the turn has no id yet.
        transcript_session_id = scope.session_id
        if transcript_session_id is None:
            transcript_session_id = await web_session_id(user.id)
        raw_messages = await _transcript(transcript_session_id)
        enriched = _display_transcript(raw_messages)
        await _attach_draft_editor(request, transcript_session_id, enriched)
        turn_source_refs = source_refs_from_evidence_context(
            selected_context,
            tenant_id=tenant_id,
            allowed_boundaries=("cloud",),
        )
        _attach_source_refs(enriched, turn_source_refs, strict_grounded=strict_grounded_flag)

        if limit_reached:
            add_flash(request, "error", reply)
            target = "/web/chat" if not scope.is_task else f"/web/chat?conversation={_conversation_value(scope)}"
            return RedirectResponse(target, status_code=302)

        # "A waiting confirmation" is a question the owner must answer, not a
        # missing answer: the client must not add the "no text" notice on top.
        awaiting = await _confirmation_pending(transcript_session_id)
        if scope.is_task:
            saved_task = await _consume_saved_task(scope)
        if is_ajax:
            return JSONResponse(
                {
                    "older": _older(request, transcript_session_id, raw_messages),
                    "messages": enriched,
                    "task_chat_started": scope.is_task and (scope.session_id is not None or bool(raw_messages)),
                    "conversation": _scope_public(scope),
                    "conversation_value": _conversation_value(scope),
                    **await _tabs(request),
                    "saved_task": saved_task,
                    "warning": (
                        "Агент завершил обработку без текстового ответа. "
                        "Проверьте результат действия или уточните запрос."
                        if not (reply or "").strip() and not awaiting
                        else None
                    ),
                    "awaiting_confirmation": awaiting,
                    "is_owner": _is_owner(request),
                    "source_refs": turn_source_refs,
                    "strict_grounded": strict_grounded_flag,
                }
            )

        return render(
            request,
            "web/chat.html",
            section="chat",
            older=_older(request, transcript_session_id, raw_messages),
            messages=enriched,
            is_owner=_is_owner(request),
            awaiting_confirmation=awaiting,
            attachment_policy=policy.to_public_dict() if parsed_att_ids else {},
            scoped_context=selected_context,
            active_boundary=(selected_context or {}).get("boundary") or "cloud",
            connector_search=await _company_connector_search_options(user.id),
            page_context=clean_page_context,
            chat_model={"label": "", "is_auto": True},
            conversation=_scope_public(scope),
            conversation_value=_conversation_value(scope),
            **await _tabs(request),
            saved_task=saved_task,
        )
    except PermissionError:
        if is_ajax:
            return JSONResponse({"error": "Доступ к чату отозван"}, status_code=403)
        return render_section_denied(request, section_of("/chat"))
    except Exception:
        logging.getLogger(__name__).exception("Chat POST failed")
        if is_ajax:
            return JSONResponse(
                {"error": "Не удалось обработать сообщение. Подробности в логах."},
                status_code=500,
            )
        add_flash(request, "error", "Не удалось обработать сообщение. Подробности в логах.")
        return RedirectResponse("/chat", status_code=302)


def _page_token(request, kind, anchor, session_id=None):
    from itsdangerous import URLSafeSerializer

    from app.core.config import settings

    serializer = URLSafeSerializer(
        settings.SECRET_KEY, salt=f"chat-page:{kind}:{request.state.tenant_id}:{request.state.web_user.id}:{session_id}"
    )
    return serializer.dumps(anchor)


def _older(request, session_id, rows):
    if session_id and len(rows) == TRANSCRIPT_LIMIT:
        return {"anchor": rows[0].id, "token": _page_token(request, "messages", rows[0].id, session_id)}
    return None


@router.get("/older")
async def older_chat(request: Request, conversation: str, kind: str, anchor: int, token: str):
    denied = _chat_denied(request, True)
    if denied is not None:
        return denied
    try:
        task_id = _conversation_task_id(conversation)
    except TaskChatDenied:
        raise HTTPException(400) from None
    if not conversation:
        raise HTTPException(400)
    if kind not in ("tasks", "messages") or not 0 < anchor < 2**63:
        raise HTTPException(400)
    try:
        scope = await task_chat_service.conversation(task_id)
        sid = scope.session_id if kind == "messages" else None
        if token != _page_token(request, kind, anchor, sid):
            raise HTTPException(403)
        if kind == "tasks":
            result = await _tabs(request, anchor)
        else:
            from app.models.managers.agent_message_manager import agent_messages

            if not sid or not await agent_messages.filter(session_id=sid, id=anchor).limit(1):
                raise HTTPException(403)
            model = agent_messages.model
            rows = list(
                reversed(
                    list(
                        await agent_messages.filter(model.id < anchor, session_id=sid)
                        .order_by(model.id.desc())
                        .limit(TRANSCRIPT_LIMIT)
                    )
                )
            )
            result = {"messages": _display_transcript(rows), "older": _older(request, sid, rows)}
    except PermissionError as exc:
        raise HTTPException(403) from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


async def _transcript(session_id: int | None) -> list:
    """The transcript of one authorized conversation, without a redirect."""
    if session_id is None:
        return []
    from app.models.managers.agent_message_manager import agent_messages

    return await agent_messages.recent(session_id, limit=TRANSCRIPT_LIMIT)


@router.post("/message/{message_id}/delete")
async def chat_message_delete(
    request: Request,
    message_id: int,
    token: str = Form("", alias="_csrf"),
    conversation: Annotated[str, Form()] = "",
):
    """Delete a single message from the transcript."""
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("accept") or ""
    )

    denied = _chat_denied(request, is_ajax)
    if denied is not None:
        return denied

    if not ensure_csrf(request, token):
        if is_ajax:
            return JSONResponse({"error": "Сессия истекла, попробуйте ещё раз"}, status_code=403)
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/chat", status_code=302)

    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or tenant_id is None:
        if is_ajax:
            return JSONResponse({"error": "Не авторизован"}, status_code=401)
        return RedirectResponse("/chat", status_code=302)

    from app.models.agent.agent_message import AgentMessage

    # A malformed selection must never silently become a main-chat deletion.
    try:
        scope = await _scope_for(conversation, allocate=False)
    except TaskChatDenied:
        if is_ajax:
            return JSONResponse({"error": "Разговор недоступен"}, status_code=403)
        return RedirectResponse(_chat_path(request), status_code=302)

    # Scope the write itself. Empty, stale and foreign sessions disclose no
    # message existence and never fall back to the caller's main conversation.
    if scope.session_id is None or not await AgentMessage.objects.delete(
        id=message_id, tenant_id=tenant_id, session_id=scope.session_id
    ):
        if is_ajax:
            return JSONResponse({"error": "Сообщение не найдено"}, status_code=404)
        add_flash(request, "error", "Сообщение не найдено")
        return RedirectResponse("/chat", status_code=302)

    if is_ajax:
        return JSONResponse({"ok": True})

    add_flash(request, "success", "Сообщение удалено")
    return RedirectResponse("/chat", status_code=302)


@router.get("/attachments/policy")
async def chat_attachment_policy(request: Request):
    """Return active workspace and model attachment capabilities and staged files."""
    denied = _chat_denied(request, is_ajax=True)
    if denied is not None:
        return denied
    actor = _valid_chat_actor(request)
    if actor is None:
        return JSONResponse({"error": "Не авторизован"}, status_code=401)
    user, tenant_id = actor

    from app.services.chat_attachments import attachment_store, resolve_workspace_attachment_policy

    policy = await resolve_workspace_attachment_policy(
        tenant_id=tenant_id,
        user_id=user.id,
        tenant_obj=getattr(request.state, "tenant", None),
    )
    staged = [item.to_public_dict() for item in attachment_store.list_staged(tenant_id=tenant_id, user_id=user.id)]
    return JSONResponse(
        {**policy.to_public_dict(), "staged": staged},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/attachments")
async def chat_attachment_upload(
    request: Request,
    file: UploadFile = File(...),
    token: str = Form("", alias="_csrf"),
):
    """Validate, extract, and privately stage one photo or document for the current actor."""
    denied = _chat_denied(request, is_ajax=True)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        return JSONResponse({"error": "Сессия истекла, попробуйте ещё раз"}, status_code=403)
    actor = _valid_chat_actor(request)
    if actor is None:
        return JSONResponse({"error": "Не авторизован"}, status_code=401)
    user, tenant_id = actor

    from app.services.chat_attachments import (
        MAX_IMAGE_BYTES,
        AttachmentValidationError,
        attachment_store,
        inspect_and_extract_attachment,
        resolve_workspace_attachment_policy,
    )

    policy = await resolve_workspace_attachment_policy(
        tenant_id=tenant_id,
        user_id=user.id,
        tenant_obj=getattr(request.state, "tenant", None),
    )
    try:
        raw_bytes = await file.read(MAX_IMAGE_BYTES + 1)
        existing = attachment_store.list_staged(tenant_id=tenant_id, user_id=user.id)
        prepared = inspect_and_extract_attachment(
            filename=getattr(file, "filename", None),
            content_type=getattr(file, "content_type", None),
            data=raw_bytes,
            policy=policy,
            existing_staged=existing,
        )
        attachment_store.save(prepared, raw_bytes)
        return JSONResponse(
            {
                "attachment": prepared.to_public_dict(),
                "policy": policy.to_public_dict(),
            },
            headers={"Cache-Control": "no-store"},
        )
    except AttachmentValidationError as exc:
        return JSONResponse(
            {
                "error": exc.message,
                "code": exc.code,
                "status": "rejected",
                "policy": policy.to_public_dict(),
            },
            status_code=exc.status_code,
            headers={"Cache-Control": "no-store"},
        )
    finally:
        try:
            await file.close()
        except Exception:
            pass


@router.post("/attachments/cleanup")
async def chat_attachment_cleanup(
    request: Request,
    token: str = Form("", alias="_csrf"),
    attachment_ids: str = Form(""),
):
    """Remove specified or all staged attachments for the current workspace actor."""
    denied = _chat_denied(request, is_ajax=True)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        return JSONResponse({"error": "Сессия истекла, попробуйте ещё раз"}, status_code=403)
    actor = _valid_chat_actor(request)
    if actor is None:
        return JSONResponse({"error": "Не авторизован"}, status_code=401)
    user, tenant_id = actor

    from app.services.chat_attachments import attachment_store

    raw_ids = attachment_ids if isinstance(attachment_ids, str) else ""
    ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
    removed = attachment_store.cleanup_actor(
        tenant_id=tenant_id,
        user_id=user.id,
        attachment_ids=ids if ids else None,
    )
    return JSONResponse({"ok": True, "removed": removed}, headers={"Cache-Control": "no-store"})


@router.post("/attachments/{attachment_id}/delete")
async def chat_attachment_delete(
    request: Request,
    attachment_id: str,
    token: str = Form("", alias="_csrf"),
):
    """Delete one staged attachment owned by the current workspace actor."""
    denied = _chat_denied(request, is_ajax=True)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        return JSONResponse({"error": "Сессия истекла, попробуйте ещё раз"}, status_code=403)
    actor = _valid_chat_actor(request)
    if actor is None:
        return JSONResponse({"error": "Не авторизован"}, status_code=401)
    user, tenant_id = actor

    from app.services.chat_attachments import attachment_store

    deleted = attachment_store.delete(tenant_id=tenant_id, user_id=user.id, attachment_id=attachment_id)
    if not deleted:
        return JSONResponse({"error": "Вложение не найдено"}, status_code=404)
    return JSONResponse({"ok": True, "id": attachment_id}, headers={"Cache-Control": "no-store"})


@router.post("/context/clear")
async def chat_context_clear(
    request: Request,
    token: str = Form("", alias="_csrf"),
):
    """Clear the pinned evidence context chip from the session without reloading the page."""
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("accept") or ""
    )
    denied = _chat_denied(request, is_ajax=is_ajax)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        if is_ajax:
            return JSONResponse({"error": "Сессия истекла, попробуйте ещё раз"}, status_code=403)
        return RedirectResponse("/chat", status_code=302)
    actor = _valid_chat_actor(request)
    if actor is None:
        if is_ajax:
            return JSONResponse({"error": "Не авторизован"}, status_code=401)
        return RedirectResponse("/chat", status_code=302)
    session_store = getattr(request, "session", None)
    if isinstance(session_store, dict):
        session_store.pop("evidence_context", None)
    if is_ajax:
        return JSONResponse(
            {"ok": True, "scoped_context": None, "active_boundary": "cloud"},
            headers={"Cache-Control": "no-store"},
        )
    return RedirectResponse("/chat", status_code=303)
