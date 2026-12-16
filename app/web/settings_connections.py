"""Helpers for calendar and Slack connection views in Settings and Sources dialogs."""

from __future__ import annotations

import time

from fastapi import Request

from app.web.deps import perms_can

YCAL_DISCOVERY_KEY = "yandex_calendar_discovery"
YCAL_DISCOVERY_TTL = 900


def read_yandex_calendar_discovery(request: Request) -> dict:
    session = getattr(request, "session", None)
    if not isinstance(session, dict):
        return {"login": "", "items": []}
    raw = session.get(YCAL_DISCOVERY_KEY)
    if not isinstance(raw, dict):
        return {"login": "", "items": []}
    if time.time() >= float(raw.get("expires", 0) or 0):
        session.pop(YCAL_DISCOVERY_KEY, None)
        return {"login": "", "items": []}
    items = [
        {"path": str(item.get("path", "")), "name": str(item.get("name", ""))}
        for item in (raw.get("items") or [])
        if isinstance(item, dict) and item.get("path")
    ][:50]
    return {"login": str(raw.get("login", "") or ""), "items": items}


def store_yandex_calendar_discovery(request: Request, login: str, items: list[dict]) -> None:
    session = getattr(request, "session", None)
    if not isinstance(session, dict):
        return
    clean_items = [
        {"path": str(item.get("path", ""))[:500], "name": str(item.get("name", ""))[:200]}
        for item in items
        if isinstance(item, dict) and item.get("path")
    ][:50]
    session[YCAL_DISCOVERY_KEY] = {
        "login": login[:320],
        "items": clean_items,
        "expires": int(time.time()) + YCAL_DISCOVERY_TTL,
    }


async def load_calendar_connections_view(request: Request, tenant_id: int | None, user) -> dict:
    empty = {"items": [], "selected_connection_id": None, "choice_required": False}
    if not tenant_id or user is None or not perms_can(request, "plannertask", "view"):
        return empty
    try:
        from app.core.permissions import set_current_user
        from app.core.tenant_context import tenant_scope
        from app.services.calendar.service import calendar_service

        set_current_user(user)
        with tenant_scope(tenant_id):
            data = await calendar_service.connections()
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return {
                "items": data["items"],
                "selected_connection_id": data.get("selected_connection_id"),
                "choice_required": bool(data.get("choice_required", False)),
            }
    except Exception:
        return empty
    return empty


async def load_slack_connections_view(
    tenant_id: int | None, actor_id: int | None, workspace_rows: list[dict]
) -> list[dict]:
    slack_projected = [row for row in workspace_rows if row.get("provider_id") == "slack"]
    if not slack_projected or not tenant_id or not actor_id:
        return []
    try:
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.models import WorkspaceConnection

        async with async_session_maker() as session:
            rows = (
                await session.scalars(
                    select(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.tenant_id == tenant_id,
                        WorkspaceConnection.owner_user_id == actor_id,
                        WorkspaceConnection.provider_id == "slack",
                    )
                    .order_by(WorkspaceConnection.id)
                )
            ).all()
        result = []
        for row in rows:
            cfg = row.config if isinstance(row.config, dict) else {}
            scopes = [str(s) for s in (cfg.get("scopes") or []) if isinstance(s, str)][:20]
            resources = [str(r) for r in (cfg.get("resources") or []) if isinstance(r, str)][:50]
            result.append(
                {
                    "id": row.id,
                    "label": row.label or "Slack",
                    "state": row.state,
                    "is_active": bool(row.is_active),
                    "hostname": str(cfg.get("hostname") or ""),
                    "namespace": str(cfg.get("namespace") or ""),
                    "subject": str(cfg.get("subject") or ""),
                    "scopes": scopes,
                    "resources": resources,
                    "consent": bool(cfg.get("consent", False)),
                    "released": bool(cfg.get("released", False)),
                }
            )
        return result
    except Exception:
        return [
            {
                "id": row.get("id"),
                "label": row.get("label") or "Slack",
                "state": row.get("state") or "unverified",
                "is_active": bool(row.get("is_active")),
                "hostname": "",
                "namespace": "",
                "subject": "",
                "scopes": [],
                "resources": [],
                "consent": False,
                "released": False,
            }
            for row in slack_projected
        ]
