"""Helpers for calendar and Slack connection views in Settings and Sources dialogs."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from fastapi import Request

from app.integrations.catalog import CATALOG_VERSION, SLACK
from app.web.deps import perms_can

YCAL_DISCOVERY_TTL = 900
YCAL_DISCOVERY_MAX_ENTRIES = 256
YCAL_DISCOVERY_MAX_ITEMS = 50

# Bounded, process-local temporary cache scoped strictly to (tenant_id, actor_id).
# Keeps CalDAV discovery lists out of the signed session cookie and never stores passwords.
_YCAL_DISCOVERY_STORE: dict[tuple[int, int], dict] = {}


def _valid_scope_key(tenant_id: int | None, actor_id: int | None) -> tuple[int, int] | None:
    if type(tenant_id) is not int or tenant_id <= 0 or type(actor_id) is not int or actor_id <= 0:
        return None
    return (tenant_id, actor_id)


def _prune_yandex_discovery(now: float) -> None:
    expired = [key for key, entry in _YCAL_DISCOVERY_STORE.items() if now >= float(entry.get("expires", 0) or 0)]
    for key in expired:
        _YCAL_DISCOVERY_STORE.pop(key, None)


def normalize_yandex_calendars(raw_items: list[dict] | None) -> list[dict[str, str]]:
    """Map CalDAV discovery rows (`{id, label}` per caldav.py:142) once into safe select options."""
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        cal_id = raw_id.strip()[:500]
        if cal_id in seen:
            continue
        seen.add(cal_id)
        raw_label = item.get("label")
        label = raw_label.strip()[:200] if isinstance(raw_label, str) and raw_label.strip() else cal_id
        result.append({"id": cal_id, "label": label})
        if len(result) >= YCAL_DISCOVERY_MAX_ITEMS:
            break
    return result


def store_yandex_calendar_discovery(
    tenant_id: int | None,
    actor_id: int | None,
    login: str,
    items: list[dict] | None,
) -> list[dict[str, str]]:
    key = _valid_scope_key(tenant_id, actor_id)
    clean_items = normalize_yandex_calendars(items)
    if key is None:
        return clean_items
    now = time.time()
    _prune_yandex_discovery(now)
    if key not in _YCAL_DISCOVERY_STORE and len(_YCAL_DISCOVERY_STORE) >= YCAL_DISCOVERY_MAX_ENTRIES:
        oldest_key = next(iter(_YCAL_DISCOVERY_STORE))
        _YCAL_DISCOVERY_STORE.pop(oldest_key, None)
    _YCAL_DISCOVERY_STORE[key] = {
        "login": (login or "").strip()[:320],
        "items": clean_items,
        "expires": now + YCAL_DISCOVERY_TTL,
    }
    return clean_items


def read_yandex_calendar_discovery(tenant_id: int | None, actor_id: int | None) -> dict:
    key = _valid_scope_key(tenant_id, actor_id)
    if key is None:
        return {"login": "", "items": []}
    entry = _YCAL_DISCOVERY_STORE.get(key)
    if not isinstance(entry, dict):
        return {"login": "", "items": []}
    if time.time() >= float(entry.get("expires", 0) or 0):
        _YCAL_DISCOVERY_STORE.pop(key, None)
        return {"login": "", "items": []}
    return {
        "login": str(entry.get("login") or ""),
        "items": [dict(item) for item in (entry.get("items") or [])],
    }


def clear_yandex_calendar_discovery(tenant_id: int | None, actor_id: int | None) -> None:
    key = _valid_scope_key(tenant_id, actor_id)
    if key is not None:
        _YCAL_DISCOVERY_STORE.pop(key, None)


def project_slack_connection(
    row,
    secret_encrypted: str | None,
    *,
    transport_enabled: bool,
    decode_bundle=None,
    now: datetime | None = None,
) -> dict:
    """Safe Slack projection matching WorkspaceGateway._authorize_installation without exposing credentials."""
    cfg = row.config if isinstance(getattr(row, "config", None), dict) else {}
    hostname = str(cfg.get("hostname") or "") if isinstance(cfg.get("hostname"), str) else ""
    namespace = str(cfg.get("namespace") or "") if isinstance(cfg.get("namespace"), str) else ""
    subject = str(cfg.get("subject") or "") if isinstance(cfg.get("subject"), str) else ""
    raw_resources = cfg.get("resources")
    resources_valid = isinstance(raw_resources, list) and all(isinstance(r, str) and bool(r) for r in raw_resources)
    resources = [r for r in raw_resources if isinstance(r, str) and r][:50] if isinstance(raw_resources, list) else []
    is_active = bool(getattr(row, "is_active", False))
    state = str(getattr(row, "state", None) or "unverified")

    installation_valid = (
        getattr(row, "provider_id", None) == SLACK.id
        and getattr(row, "auth_method", None) == SLACK.auth_type
        and getattr(row, "platform", None) == SLACK.platform
        and getattr(row, "schema_version", None) == CATALOG_VERSION
        and bool(namespace and subject and hostname)
        and getattr(row, "account_key", None) == f"{namespace}:{subject}"
        and resources_valid
    )

    scopes: list[str] = []
    expires_at = ""
    token_expired = False
    token_valid = False
    now_utc = now or datetime.now(timezone.utc)
    if secret_encrypted:
        if decode_bundle is None:
            from app.integrations.oauth.service import decode_secret_bundle as decode_bundle
        try:
            bundle = decode_bundle(secret_encrypted)
            exp_raw = bundle.get("expires_at")
            exp_dt = datetime.fromisoformat(exp_raw) if isinstance(exp_raw, str) and exp_raw else None
            if exp_dt is not None and exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt is not None:
                expires_at = exp_raw
                token_expired = exp_dt <= now_utc
            else:
                token_expired = True
            scope_raw = bundle.get("scope")
            if isinstance(scope_raw, str):
                scopes = sorted({tok for tok in scope_raw.replace(",", " ").split() if tok})[:20]
            has_token = isinstance(bundle.get("access_token"), str) and bool(bundle["access_token"].strip())
            token_valid = has_token and not token_expired and bool(scopes)
        except Exception:
            scopes = []
            expires_at = ""
            token_expired = False
            token_valid = False

    if not is_active:
        usable_state = "disabled"
    elif state == "reauth":
        usable_state = "reauth"
    elif state == "verified":
        if not installation_valid or not token_valid:
            usable_state = "reauth"
        elif transport_enabled:
            usable_state = "connected"
        else:
            usable_state = "saved"
    else:
        usable_state = "saved"

    return {
        "id": getattr(row, "id", None),
        "label": getattr(row, "label", None) or "Slack",
        "state": state,
        "usable_state": usable_state,
        "is_active": is_active,
        "hostname": hostname,
        "namespace": namespace,
        "scopes": scopes,
        "resources": resources,
        "expires_at": expires_at,
        "token_expired": token_expired,
        "transport_enabled": bool(transport_enabled),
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
    tenant_id: int | None,
    actor_id: int | None,
    workspace_rows: list[dict],
    *,
    transport_enabled: bool = False,
) -> list[dict]:
    slack_projected = [row for row in workspace_rows if row.get("provider_id") == "slack"]
    if not slack_projected or not tenant_id or not actor_id:
        return []
    try:
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.core.tenant_context import tenant_scope
        from app.models import WorkspaceConnection, WorkspaceConnectionSecret

        with tenant_scope(tenant_id):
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
                ids = [row.id for row in rows]
                secrets_by_id: dict[int, str] = {}
                if ids:
                    secret_rows = (
                        await session.execute(
                            select(
                                WorkspaceConnectionSecret.connection_id,
                                WorkspaceConnectionSecret.secret_encrypted,
                            ).where(WorkspaceConnectionSecret.connection_id.in_(ids))
                        )
                    ).all()
                    secrets_by_id = {cid: enc for cid, enc in secret_rows if enc}
        return [
            project_slack_connection(
                row,
                secrets_by_id.get(row.id),
                transport_enabled=transport_enabled,
            )
            for row in rows
        ]
    except Exception:
        # Fail-closed fallback: never claim usable/connected access when secret/grant state cannot be verified.
        return [
            {
                "id": row.get("id"),
                "label": row.get("label") or "Slack",
                "state": row.get("state") or "unverified",
                "usable_state": (
                    "disabled" if not row.get("is_active") else ("reauth" if row.get("state") == "reauth" else "saved")
                ),
                "is_active": bool(row.get("is_active")),
                "hostname": "",
                "namespace": "",
                "scopes": [],
                "resources": [],
                "expires_at": "",
                "token_expired": False,
                "transport_enabled": bool(transport_enabled),
            }
            for row in slack_projected
        ]
