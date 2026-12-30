"""Communication unified inbox, triage, outbox, and contact reconciliation router (P12-T04, P15-T03, P15-T04, P20-T09).

Provides `/communications` with unified inbox tabs (`inbox`, `outbox`, `contacts_merge`),
metadata-only thread/message filtering, inbox triage classification (`needs_reply`, `fyi`,
`can_wait`, `uncertain`) with editable proposals and user decision overrides (`P20-T09`),
chronological thread view with channel badges and unavailable-original indicator (`TZ 2.5`),
and evidence drawer handoff (`data_boundary` respected). Also mounts `/contacts/merge` (`P15-T03`).
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import TenantContextError, current_tenant_id
from app.services.communications.commitments import (
    CommitmentDateConfirmationRequired,
    CommitmentDismissedError,
    CommitmentError,
    CommitmentPermissionDenied,
    CommitmentSourceUnavailable,
    commitment_service,
)
from app.services.communications.contact_timeline import personal_contact_page, timeline_start
from app.services.communications.inbox import (
    CHANNEL_BADGES,
    InboxItemUnavailable,
    get_thread_detail,
    list_contact_messages,
    list_inbox_threads,
)
from app.services.communications.triage import (
    TRIAGE_CATEGORIES,
    TRIAGE_LABELS,
    list_triaged_threads,
    record_user_triage_override,
    triage_thread,
)
from app.services.communications.triage_tasks import (
    TriageTaskError,
    triage_task_service,
)
from app.services.contacts.reconcile import suggest_contact_merges
from app.services.knowledge.workspace import snippet_rows
from app.tasks.cron import resolve_tz
from app.web.contacts_merge import router as contacts_merge_router
from app.web.deps import ensure_csrf, perms_can, render

logger = logging.getLogger(__name__)
router = APIRouter()
router.include_router(contacts_merge_router)


@router.get("/communications/contacts/{contact_id}")
async def contact_timeline_page(
    request: Request,
    contact_id: int = Path(..., gt=0),
    cursor: str | None = None,
    channel: str | None = None,
):
    from app.models.managers.contact_manager import ContactUnavailable

    channel = channel or None
    try:
        async with async_session_maker() as session:
            page = await list_contact_messages(session, contact_id, limit=25, cursor=cursor, channel=channel)
    except PermissionError:
        raise HTTPException(403, "Contact unavailable") from None
    except ContactUnavailable:
        raise HTTPException(404, "Contact unavailable") from None
    except ValueError:
        raise HTTPException(400, "Invalid timeline cursor") from None
    return render(
        request,
        "web/_contact_timeline.html",
        section="communications",
        timeline=page,
        timeline_start=timeline_start(cursor),
        timeline_channel=channel or "",
        channel_badges=CHANNEL_BADGES,
    )


@router.get("/communications")
async def communications_page(
    request: Request,
    boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$"),
    tab: Annotated[str, Query(pattern="^(inbox|contacts|outbox|contacts_merge)$")] = "inbox",
    channel: str | None = Query(None),
    triage_category: str | None = Query(None),
    contact_id: int | None = Query(None, gt=0),
    thread_id: int | None = Query(None, gt=0),
    is_read: bool | None = Query(None),
    is_archived: bool | None = Query(None),
    q: str | None = Query(None, max_length=200),
    before_id: int | None = Query(None, gt=0),
    cursor: str | None = Query(None, max_length=512),
):
    """Render unified inbox tabs, triage classifications/proposals, chronological thread messages, and outbox catalog."""
    # ``None`` means the archive parameter was omitted.  The inbox still
    # defaults to non-archived rows, but an ordinary deep link must remain
    # usable; an explicitly supplied archive filter must constrain selection.
    archive_filter = False if is_archived is None else is_archived
    contact_page = {"items": [], "next_cursor": None}
    if tab == "contacts":
        if not perms_can(request, "unifiedmessage", "view"):
            raise HTTPException(403, "Message access denied")
        if not perms_can(request, "contact", "view"):
            raise HTTPException(403, "Contact access denied")
        try:
            if before_id is not None:
                raise ValueError("invalid_cursor")
            async with async_session_maker() as session:
                contact_page = await personal_contact_page(session, limit=50, cursor=cursor)
        except (PermissionError, TenantContextError):
            raise HTTPException(403, "Contact access denied") from None
        except ValueError:
            raise HTTPException(400, "Invalid contact cursor") from None

    evidence_rows = await snippet_rows("communication", boundary) if tab in {"inbox", "outbox"} else []
    inbox_threads: list[dict[str, Any]] = []
    next_before_id: int | None = None
    selected_thread_detail: dict[str, Any] | None = None
    selected_thread_triage: dict[str, Any] | None = None
    triage_by_thread: dict[int, dict[str, Any]] = {}
    triage_counts: dict[str, int] = {cat: 0 for cat in TRIAGE_CATEGORIES}
    merge_suggestions: list[dict[str, Any]] = []
    inbox_load_error = False
    triage_load_error = False

    # Empty selects and links represent “all channels”, not an invalid channel.
    channel = channel or None
    norm_triage_cat = triage_category if triage_category in TRIAGE_CATEGORIES else None
    can_connect_messages = hasattr(request, "state") and perms_can(request, "source", "create")
    inbox_filter_active = bool(
        norm_triage_cat or channel or contact_id or is_read is not None or q or before_id or is_archived is not None
    )

    if tab == "inbox" and current_tenant_id() is not None:
        try:
            async with async_session_maker() as session:
                page = await list_inbox_threads(
                    session,
                    channel=channel,
                    contact_id=contact_id,
                    is_read=is_read,
                    is_archived=archive_filter,
                    q=q,
                    limit=50,
                    before_id=before_id,
                )
                inbox_threads = page["items"]
                next_before_id = page["next_before_id"]

                try:
                    triage_page = await list_triaged_threads(
                        session,
                        category=norm_triage_cat,
                        channel=channel,
                        include_archived=archive_filter,
                        limit=50,
                        thread_ids=[th["id"] for th in inbox_threads if isinstance(th.get("id"), int)],
                    )
                    triage_counts = triage_page.get("counts_by_category", triage_counts)
                    for item in triage_page.get("items", []):
                        tid = item.get("thread_id")
                        if isinstance(tid, int):
                            triage_by_thread[tid] = item
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to list triaged threads on communications page", exc_info=True)
                    triage_load_error = True

                if norm_triage_cat is not None and not triage_load_error:
                    inbox_threads = [th for th in inbox_threads if th.get("id") in triage_by_thread]

                # A deep link must not silently select an item excluded by the
                # active filters. Unfiltered deep links remain usable.
                visible_ids = {th["id"] for th in inbox_threads}
                active_thread_id = (
                    thread_id if thread_id and (not inbox_filter_active or thread_id in visible_ids) else None
                )
                if active_thread_id is None and inbox_threads:
                    active_thread_id = inbox_threads[0]["id"]
                if active_thread_id is not None:
                    selected_thread_detail = await get_thread_detail(session, int(active_thread_id))
                    selected_thread_triage = triage_by_thread.get(int(active_thread_id))
                    if selected_thread_triage is None:
                        try:
                            selected_thread_triage = await triage_thread(session, int(active_thread_id))
                        except Exception:  # noqa: BLE001
                            logger.warning("Failed to triage selected thread %s", active_thread_id, exc_info=True)
                            selected_thread_triage = None

        except InboxItemUnavailable:
            raise HTTPException(status_code=404, detail="Thread unavailable") from None
        except (PermissionError, TenantContextError):
            raise HTTPException(status_code=403) from None
        except Exception:  # noqa: BLE001
            logger.warning("Failed to load communications page data", exc_info=True)
            inbox_load_error = True

    if tab == "contacts_merge" and current_tenant_id() is not None:
        try:
            async with async_session_maker() as session:
                merge_suggestions = await suggest_contact_merges(session, limit=50)
        except (PermissionError, TenantContextError):
            raise HTTPException(403) from None
        except Exception:  # noqa: BLE001
            logger.warning("Failed to load contact reconciliation suggestions", exc_info=True)

    service_ctx: dict[str, Any] = {}
    if (tab == "inbox" and not inbox_threads and not inbox_filter_active and not inbox_load_error) or (
        tab == "outbox" and not evidence_rows
    ):
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "communications")

    return render(
        request,
        "web/communications.html",
        section="communications",
        **service_ctx,
        evidence_rows=evidence_rows,
        boundary=boundary,
        active_tab=tab,
        contact_page=contact_page,
        channel_filter=channel or "",
        triage_category_filter=norm_triage_cat or "",
        triage_labels=TRIAGE_LABELS,
        triage_counts=triage_counts,
        triage_by_thread=triage_by_thread,
        contact_id_filter=contact_id,
        is_read_filter=is_read,
        is_archived_filter=is_archived,
        q=q or "",
        inbox_filter_active=inbox_filter_active,
        can_connect_messages=can_connect_messages,
        inbox_threads=inbox_threads,
        inbox_load_error=inbox_load_error,
        triage_load_error=triage_load_error,
        next_before_id=next_before_id,
        before_id=before_id,
        selected_thread_detail=selected_thread_detail,
        selected_thread_triage=selected_thread_triage,
        merge_suggestions=merge_suggestions,
        channel_badges=CHANNEL_BADGES,
    )


@router.post("/communications/threads/{thread_id}/triage")
async def update_thread_triage_decision(
    request: Request,
    thread_id: int = Path(..., gt=0),
    category: str = Form(...),
    reason: str = Form("", max_length=240),
    token: str = Form("", alias="_csrf"),
):
    """Record a user triage classification correction as our decision (`is_model_fact=False`)."""
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)
    if not perms_can(request, "comms.message", "update"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    tenant_id = getattr(request.state, "tenant_id", None) or current_tenant_id()
    user = getattr(request.state, "web_user", None)
    _cur_user = get_current_user()
    user_id = getattr(user, "id", None) or (getattr(_cur_user, "id", None) if _cur_user is not None else None)
    if type(tenant_id) is not int or type(user_id) is not int:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    norm_cat = str(category or "").strip().lower()
    if norm_cat not in TRIAGE_CATEGORIES:
        return JSONResponse({"ok": False, "error": "invalid_category"}, status_code=400)

    try:
        async with async_session_maker() as session, session.begin():
            await triage_thread(session, thread_id)
            decision = await record_user_triage_override(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                thread_id=thread_id,
                category=norm_cat,
                reason=reason or None,
            )
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except InboxItemUnavailable:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        return JSONResponse({"ok": True, "decision": decision}, status_code=200)
    return RedirectResponse(url=f"/communications?tab=inbox&thread_id={thread_id}", status_code=303)


@router.post("/communications/threads/{thread_id}/commitments/approve")
async def approve_thread_commitment(
    request: Request,
    thread_id: int = Path(..., gt=0),
    source_id: int = Form(..., gt=0),
    title: str = Form("", max_length=240),
    commitment_text: str = Form("", max_length=500),
    due_date: str = Form("", max_length=40),
    due_at: str = Form("", max_length=64),
    due_text: str = Form("", max_length=160),
    reminder_channel: str = Form("telegram", max_length=32),
    priority: str = Form("medium", max_length=16),
    token: str = Form("", alias="_csrf"),
):
    """Approve a commitment proposal into one canonical Task and one reminder (P22-T15)."""
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)
    if not perms_can(request, "comms.message", "view") or not perms_can(request, "plannertask", "create"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    effective_due_text = (due_at or due_date or due_text or "").strip() or None
    try:
        async with async_session_maker() as session, session.begin():
            result = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=source_id,
                thread_id=thread_id,
                title=title or None,
                commitment_text=commitment_text or None,
                due_text=effective_due_text,
                timezone_name=timezone_name,
                reminder_channel=reminder_channel,
                priority=priority,
            )
    except CommitmentDateConfirmationRequired as exc:
        return JSONResponse(
            {"ok": False, "error": "date_confirmation_required", "detail": str(exc)},
            status_code=422,
        )
    except CommitmentDismissedError:
        return JSONResponse({"ok": False, "error": "commitment_dismissed"}, status_code=409)
    except (CommitmentPermissionDenied, PermissionError):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except (CommitmentSourceUnavailable, InboxItemUnavailable):
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    except (CommitmentError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        return JSONResponse({"ok": True, "commitment": result}, status_code=200)
    return RedirectResponse(url=f"/web/tasks/{result['task_id']}", status_code=303)


@router.post("/communications/threads/{thread_id}/commitments/reject")
async def reject_thread_commitment(
    request: Request,
    thread_id: int = Path(..., gt=0),
    source_id: int = Form(..., gt=0),
    reason: str = Form("", max_length=240),
    token: str = Form("", alias="_csrf"),
):
    """Dismiss a commitment proposal without creating a task or reminder (P22-T15)."""
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)
    if not perms_can(request, "comms.message", "view"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    try:
        async with async_session_maker() as session, session.begin():
            result = await commitment_service.reject_proposal(
                session,
                source_kind="message",
                source_id=source_id,
                thread_id=thread_id,
                reason=reason or None,
            )
    except (CommitmentPermissionDenied, PermissionError):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except (CommitmentSourceUnavailable, InboxItemUnavailable):
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    except (CommitmentError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        return JSONResponse({"ok": True, "commitment": result}, status_code=200)
    return RedirectResponse(url=f"/web/communications?tab=inbox&thread_id={thread_id}", status_code=303)


@router.post("/communications/threads/{thread_id}/tasks/approve")
async def approve_thread_triage_task(
    request: Request,
    thread_id: int = Path(..., gt=0),
    proposal_id: str = Form("", max_length=120),
    title: str = Form("", max_length=240),
    priority: str = Form("", max_length=16),
    due_date: str = Form("", max_length=40),
    token: str = Form("", alias="_csrf"),
):
    """Approve a triage ``proposal:planner_task:{thread_id}`` into one canonical Task (P22-T25)."""
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)
    if not perms_can(request, "comms.message", "view") or not perms_can(request, "plannertask", "create"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    try:
        async with async_session_maker() as session, session.begin():
            result = await triage_task_service.approve_proposal(
                session,
                thread_id=thread_id,
                proposal_id=proposal_id or None,
                title=title or None,
                priority=priority or None,
                due_date=due_date or None,
                timezone_name=timezone_name,
            )
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except InboxItemUnavailable:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    except (TriageTaskError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        payload = {k: v for k, v in result.items() if k != "task"}
        return JSONResponse({"ok": True, "triage_task": payload}, status_code=200)
    return RedirectResponse(url=f"/web/tasks/{result['task_id']}", status_code=303)
