"""Read-only chat panel for conversations, recent runs and evidence."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.services.task_contracts import agent_task_url

from .deps import perms_can

router = APIRouter(prefix="/workspace")
PAGE_SIZE = 20


@router.get("/tasks")
async def workspace_tasks(
    request: Request,
    search: str = Query("", max_length=100),
    offset: int = Query(0, ge=0, le=10000),
):
    denied = chat_panel_denied(request)
    if denied is not None:
        return denied
    if not perms_can(request, "plannertask", "view"):
        return JSONResponse({"error": "Задачи недоступны"}, status_code=403)
    from app.core.tenant_context import tenant_scope
    from app.services.task_chat import task_chat_service

    try:
        with tenant_scope(request.state.tenant_id):
            tasks, more = await task_chat_service.picker_page(
                request.state.web_user.id, search=search, offset=offset, limit=PAGE_SIZE
            )
    except PermissionError:
        return JSONResponse({"error": "Задачи недоступны"}, status_code=403)
    return JSONResponse(
        {"tasks": tasks, "next_offset": offset + PAGE_SIZE if more and offset + PAGE_SIZE <= 10000 else None},
        headers={"Cache-Control": "no-store"},
    )


CARD_TYPES = ("plan_preview", "decision", "progress", "result", "draft", "brief")
PANEL_TABS = ("context", "decisions", "runs", "materials")

_FORBIDDEN_CARD_KEYS = {
    "credential",
    "credential_id",
    "credentials",
    "token",
    "access_token",
    "refresh_token",
    "oauth_token",
    "secret",
    "client_secret",
    "password",
    "api_key",
    "raw",
    "raw_error",
    "raw_payload",
    "provider_payload",
    "sensitive_payload",
    "private_metadata",
    "vk_access",
    "notes_encrypted",
    "body_encrypted",
    "cookie",
}


def chat_panel_denied(request: Request):
    """Verify chat workspace identity and can_open_chat before any panel/card reads."""
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    perms = getattr(request.state, "web_perms", None)
    if (
        user is None
        or type(getattr(user, "id", None)) is not int
        or type(tenant_id) is not int
        or perms is None
        or not getattr(perms, "can_open_chat", False)
    ):
        return JSONResponse({"error": "Рабочий контекст чата недоступен"}, status_code=403)
    return None


def retired_task_selection() -> JSONResponse:
    return JSONResponse(
        {"error": "Выберите задачу заново в чате.", "code": "task_selection_retired"},
        status_code=410,
        headers={"Cache-Control": "no-store"},
    )


def sanitize_card_payload(value):
    """Strip any raw payloads, credentials, secrets, or internal error dumps recursively."""
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_str = str(k).lower()
            if key_str in _FORBIDDEN_CARD_KEYS or any(
                marker in key_str for marker in ("secret", "token", "password", "credential", "raw_", "_encrypted")
            ):
                continue
            cleaned[k] = sanitize_card_payload(v)
        return cleaned
    if isinstance(value, list):
        return [sanitize_card_payload(item) for item in value]
    return value


def build_context_cards(scoped_context: dict | None) -> list[dict]:
    """Build typed inline cards (draft / context reference) from a resolved context object."""
    if not isinstance(scoped_context, dict):
        return []
    kind = str(scoped_context.get("type") or scoped_context.get("context_type") or "knowledge")
    ctx_id = str(scoped_context.get("context_id") or scoped_context.get("id") or "")
    boundary = str(scoped_context.get("boundary") or scoped_context.get("data_boundary") or "cloud")
    from app.services.communications.followups import followup_evidence_url

    route_map = {
        "document": f"/documents/{scoped_context.get('id', ctx_id)}",
        "communication": scoped_context.get("href") or "/communications",
        "contact": scoped_context.get("href") or f"/contacts/{scoped_context.get('id', ctx_id)}",
        "case": "/cases",
        "analytics": f"/web/analytics/{ctx_id}",
        "followup": followup_evidence_url(boundary, ctx_id),
        "knowledge": "/knowledge",
        "task": scoped_context.get("href") or agent_task_url(scoped_context.get("id")),
    }
    auth_url = route_map.get(kind, "/knowledge")
    card_type = "draft" if kind in {"document", "communication"} else "result"
    return [
        sanitize_card_payload(
            {
                "id": f"{card_type}:{kind}:{ctx_id}",
                "card_type": card_type,
                "context_type": kind,
                "title": str(scoped_context.get("title") or f"Объект #{ctx_id}")[:160],
                "status": str(scoped_context.get("status") or ("local_only" if boundary == "local_only" else "ready")),
                "boundary": boundary,
                "is_local_only": boundary == "local_only",
                "summary": str(scoped_context.get("excerpt") or "")[:400],
                "limitations": str(
                    scoped_context.get("extraction_limit_note") or scoped_context.get("unsupported_terms_note") or ""
                )[:240],
                "citation_anchor": str(scoped_context.get("citation_anchor") or ""),
                "revision_hash": str(scoped_context.get("revision_hash") or ""),
                "authoritative_ref": str(
                    scoped_context.get("ref") or scoped_context.get("source_ref") or f"{kind}:{ctx_id}"
                ),
                "authoritative_url": auth_url,
                "actions": [
                    {"kind": "link", "label": "Открыть страницу", "href": auth_url},
                ],
            }
        )
    ]


def build_decision_cards(
    decisions: list[dict] | None = None,
    *,
    context_key: str | None = None,
) -> list[dict]:
    """Project pending decision cards from P20-T03 when present; never execute unapproved writes."""
    if not decisions:
        return []
    cards: list[dict] = []
    for item in decisions[:10]:
        if not isinstance(item, dict):
            continue
        target_ctx = str(item.get("context_key") or "")
        if context_key and target_ctx and context_key not in target_ctx:
            continue
        dec_id = item.get("id") or item.get("key") or "pending"
        auth_url = str(item.get("authoritative_url") or item.get("href") or "/commands")
        cards.append(
            sanitize_card_payload(
                {
                    "id": f"decision:{dec_id}" if not str(dec_id).startswith("decision:") else str(dec_id),
                    "card_type": "decision",
                    "title": str(item.get("title") or "Ожидает решения")[:160],
                    "status": str(item.get("status") or "pending"),
                    "status_label": str(item.get("status_label") or item.get("status") or "pending"),
                    "summary": str(item.get("summary") or item.get("reason_for_review") or item.get("reason") or "")[
                        :300
                    ],
                    "reason_for_review": str(item.get("reason_for_review") or item.get("reason") or "")[:300],
                    "payload_hash": item.get("payload_hash"),
                    "expires_at": item.get("approval_expires_at") or item.get("expires_at") or item.get("due_iso"),
                    "authoritative_ref": str(item.get("authoritative_ref") or f"decision:{dec_id}"),
                    "authoritative_url": auth_url,
                    "actions": [
                        {"kind": "link", "label": "Открыть решение", "href": auth_url},
                    ],
                }
            )
        )
    return cards


def build_brief_card(items: list[dict] | None = None) -> dict | None:
    """Project a brief inline card summarizing top attention items linked to owning routes."""
    if not items:
        return None
    safe_items = []
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        safe_items.append(
            {
                "title": str(item.get("title") or "")[:160],
                "reason": str(item.get("reason") or "")[:200],
                "priority": str(item.get("priority") or "medium"),
                "authoritative_url": str(item.get("route") or item.get("authoritative_url") or "/"),
                "authoritative_ref": str(item.get("authoritative_ref") or item.get("key") or ""),
            }
        )
    if not safe_items:
        return None
    return sanitize_card_payload(
        {
            "id": "brief:today",
            "card_type": "brief",
            "title": "Утренняя сводка",
            "status": "ready",
            "summary": f"Сигналов, требующих внимания: {len(safe_items)}",
            "items": safe_items,
            "authoritative_ref": "workspace:today",
            "authoritative_url": "/?stay=1",
            "actions": [
                {"kind": "link", "label": "Открыть «Сегодня»", "href": "/?stay=1"},
            ],
        }
    )


@router.get("/cards")
async def workspace_cards(
    request: Request,
    task_id: int | None = Query(None, include_in_schema=False),
    context_type: str | None = Query(None),
    context_id: str | None = Query(None),
    boundary: str | None = Query(None),
):
    """Refresh typed inline cards from owning services on open; fail closed on revoked access."""
    denied = chat_panel_denied(request)
    if denied is not None:
        return denied
    if task_id is not None:
        return retired_task_selection()

    cards: list[dict] = []
    if context_type == "command":
        from app.core.permissions import set_current_user
        from app.core.tenant_context import tenant_scope
        from app.services.commands import CommandDenied, CommandNotFound, approval_inbox

        # F6: a local-only or unknown boundary must never reach the inbox lookup.
        if str(boundary or "cloud").strip().lower() != "cloud":
            return JSONResponse({"error": "Команда недоступна", "cards": []}, status_code=404)
        if context_id is None or not str(context_id).isdigit() or int(context_id) <= 0:
            return JSONResponse({"error": "Команда недоступна", "cards": []}, status_code=404)
        try:
            set_current_user(getattr(request.state, "web_user", None))
            with tenant_scope(request.state.tenant_id):
                cmd_item = await approval_inbox.get_item(
                    int(context_id),
                    perms=getattr(request.state, "web_perms", None),
                )
        except CommandNotFound:
            return JSONResponse({"error": "Команда не найдена", "cards": []}, status_code=404)
        except (CommandDenied, PermissionError):
            return JSONResponse({"error": "Доступ к решению отозван", "cards": []}, status_code=403)
        cards.extend(
            build_decision_cards(
                [
                    {
                        "id": f"command:{cmd_item['command_id']}",
                        "title": f"{cmd_item['type_label']} #{cmd_item['command_id']}",
                        "status": cmd_item["status"],
                        "status_label": cmd_item["status_label"],
                        "summary": cmd_item["preview_text"],
                        "reason_for_review": cmd_item["reason_for_review"],
                        "payload_hash": cmd_item["payload_hash"],
                        "approval_expires_at": cmd_item["approval_expires_at"],
                        "authoritative_ref": f"command:{cmd_item['command_id']}",
                        "authoritative_url": cmd_item["authoritative_url"],
                    }
                ]
            )
        )
    elif context_type or context_id or boundary:
        from fastapi import HTTPException

        from app.core.tenant_context import tenant_scope
        from app.services.knowledge.workspace import resolve_context

        try:
            with tenant_scope(request.state.tenant_id):
                resolved = await resolve_context(context_type, context_id, boundary or "cloud")
        except HTTPException as exc:
            return JSONResponse({"error": str(exc.detail), "cards": []}, status_code=exc.status_code)
        except PermissionError:
            return JSONResponse({"error": "Доступ к контексту изменился", "cards": []}, status_code=403)
        cards.extend(build_context_cards(resolved))

    return JSONResponse(
        {"cards": cards},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/panel")
async def workspace_panel(
    request: Request,
    task_id: int | None = Query(None, include_in_schema=False),
    context_type: str | None = Query(None),
    context_id: str | None = Query(None),
    boundary: str | None = Query(None),
):
    """Return data for the 4 right-panel tabs: Контекст, Ждут решения, В работе, Материалы."""
    denied = chat_panel_denied(request)
    if denied is not None:
        return denied
    if task_id is not None:
        return retired_task_selection()

    tenant_id = request.state.tenant_id
    user = request.state.web_user
    can_view_tasks = perms_can(request, "plannertask", "view")
    can_view_results = perms_can(request, "source", "view") and perms_can(request, "aianalytics", "view")

    resolved_context = None
    context_error = None
    if context_type or context_id or boundary:
        try:
            from app.core.tenant_context import tenant_scope
            from app.services.knowledge.workspace import resolve_context

            with tenant_scope(tenant_id):
                resolved_context = await resolve_context(context_type, context_id, boundary or "cloud")
        except Exception:
            context_error = "Выбранный контекст больше недоступен или доступ к нему изменился."

    runs: list[dict] = []
    if can_view_tasks:
        from app.core.tenant_context import tenant_scope
        from app.services.task_chat import task_chat_service

        try:
            with tenant_scope(tenant_id):
                runs = await task_chat_service.recent_runs(user.id)
        except PermissionError:
            runs = []

    decisions: list[dict] = []
    try:
        from app.agent.runtime import web_session_id
        from app.models import AgentSession

        session_id = await web_session_id(user.id)
        if session_id is not None:
            row = await AgentSession.objects.get(id=session_id)
            state = row.state if row is not None and isinstance(row.state, dict) else {}
            if isinstance(state.get("pending_confirmation"), dict):
                decisions.append(
                    {
                        "id": "session_confirmation",
                        "title": "Ожидает подтверждения действия в чате",
                        "summary": "Ответьте «да» или «нет» в диалоге для продолжения.",
                        "status": "pending",
                        "authoritative_ref": f"agent_session:{session_id}",
                        "authoritative_url": "/chat",
                    }
                )
            if isinstance(state.get("pending_attachment_confirmation"), dict):
                decisions.append(
                    {
                        "id": "attachment_confirmation",
                        "title": "Подтверждение крупного вложения",
                        "summary": "Подтвердите отправку крупного вложения в диалоге.",
                        "status": "pending",
                        "authoritative_ref": f"agent_session:{session_id}",
                        "authoritative_url": "/chat",
                    }
                )
    except Exception:
        pass

    try:
        from app.core.permissions import set_current_user
        from app.core.tenant_context import tenant_scope
        from app.services.commands import approval_inbox

        set_current_user(user)
        with tenant_scope(tenant_id):
            inbox_decisions = await approval_inbox.project_for_chat_decisions(
                perms=getattr(request.state, "web_perms", None),
            )
            decisions.extend(inbox_decisions)
    except Exception:
        pass

    # P20-T09: project inbox triage reply/action proposals into «Ждут решения» when communication context is active.
    # Always resolve the real thread via `resolved_context["thread_id"]` and `triage_thread`;
    # if `thread_id` is absent or cannot be resolved, emit no card.
    if (
        isinstance(resolved_context, dict)
        and str(resolved_context.get("type") or resolved_context.get("context_type") or "") == "communication"
        and perms_can(request, "comms.message", "view")
    ):
        raw_thread_id = resolved_context.get("thread_id")
        if type(raw_thread_id) is int and raw_thread_id > 0:
            try:
                from app.core.database import async_session_maker
                from app.core.permissions import set_current_user
                from app.core.tenant_context import tenant_scope
                from app.services.communications.triage import triage_thread

                with tenant_scope(tenant_id):
                    set_current_user(user)
                    async with async_session_maker() as session:
                        triaged = await triage_thread(session, raw_thread_id)
                resolved_tid = int(triaged["thread_id"])
                cat_label = str(triaged["category_label"])
                triage_subject = str(triaged.get("subject") or f"Диалог #{resolved_tid}")
                triage_reason = str(triaged.get("reason") or "")
                auth_ref = str(triaged.get("authoritative_ref") or f"communication_thread:{resolved_tid}")
                auth_href = str(triaged.get("authoritative_url") or f"/communications?thread_id={resolved_tid}")
                ctx_ref = str(resolved_context.get("ref") or auth_ref)
                decisions.append(
                    {
                        "id": f"triage:communication:{resolved_tid}",
                        "title": f"{cat_label}: {triage_subject[:120]}",
                        "summary": f"{triage_reason} (Предложение черновика в Outbox — отправка только после согласования)",
                        "status": "pending",
                        "context_key": ctx_ref,
                        "authoritative_ref": auth_ref,
                        "authoritative_url": auth_href,
                    }
                )
            except Exception:
                pass

    context_key = str(resolved_context.get("ref") or "") if resolved_context else None

    materials: list[dict] = []
    if resolved_context:
        materials.extend(build_context_cards(resolved_context))
    try:
        from app.services.chat_attachments import attachment_store

        staged = attachment_store.list_staged(tenant_id=tenant_id, user_id=user.id)
        for item in staged:
            pub = item.to_public_dict()
            materials.append(
                sanitize_card_payload(
                    {
                        "id": f"attachment:{pub.get('id')}",
                        "kind": "attachment",
                        "title": str(pub.get("filename") or "Файл")[:160],
                        "summary": str(pub.get("summary_label") or ""),
                        "status": "staged",
                        "authoritative_ref": f"attachment:{pub.get('id')}",
                        "authoritative_url": "/chat",
                    }
                )
            )
    except Exception:
        pass

    return JSONResponse(
        {
            "tabs": list(PANEL_TABS),
            "context": {
                "scoped_context": sanitize_card_payload(resolved_context) if resolved_context else None,
                "error": context_error,
            },
            "decisions": build_decision_cards(decisions, context_key=context_key),
            "runs": runs,
            "materials": materials,
            "can_view_results": can_view_results,
        },
        headers={"Cache-Control": "no-store"},
    )
