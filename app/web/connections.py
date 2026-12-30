"""Connecting and disconnecting personal platform accounts (`/settings?tab=connections`).

One route per platform, driven by the registry in
`app.services.social.connections`: adding a platform with an OAuth flow is a
registry row plus a builder here, not another page. A `manual` platform has no
authorize endpoint at all — the user pastes a secret through the settings form.

Both endpoints keep the caller's *own* vault (`user_credentials` is keyed by
`users.id`), so there is no permission gate: a user may always manage their own
credentials, never someone else's. The old `/vk/*` routes stay as thin
aliases so bookmarks and the API flow keep working.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.services.social.connections import CONNECTIONS_BY_PLATFORM

from .deps import add_flash, perms_can, safe_next

router = APIRouter()

BACK = "/settings?tab=connections"


def _return_target(raw: str | None) -> str:
    """`?next=` survives only for app source/settings pages and settings itself."""
    value = (raw or "").strip()
    if value.startswith(("/web/sources", "/sources", "/web/settings", "/settings")) and not value.startswith("//"):
        return value
    return safe_next(value) or BACK


async def _vk_reconnect_allowed(request: Request, source_id: int) -> bool:
    """Resolve the saved source and owner, independently of the open editor."""
    from app.models.collection.source import Source
    from app.services.social.connections import connection_status, source_connection_spec
    from app.services.social.owner import resolve_source_owner

    if not perms_can(request, "source", "view"):
        return False
    tenant_id = request.state.tenant_id
    source = await Source.objects.filter(id=source_id, tenant_id=tenant_id).select_related("platform").first()
    if source is None or source.tenant_id != tenant_id:
        return False
    spec = source_connection_spec(source)
    if not spec or spec.platform != "vk":
        return False
    owner_id = await resolve_source_owner(source)
    if owner_id is None or owner_id != request.state.web_user.id:
        return False
    status = await connection_status("vk", owner_id)
    return status.can_connect and (status.needs_action or status.state == "renewal_unverified")


@router.get("/connections/{platform}/authorize")
async def connection_authorize(request: Request, platform: str, next: str = ""):
    """Send the user to the platform to authorize personal access.

    Only OAuth platforms have somewhere to go. A `manual` one is redirected
    back with an explanation rather than 404 — the settings page offers a
    "connect" affordance for every platform it knows, and a dead link there is
    exactly the kind of thing that makes a UI feel unfinished.
    """
    back = _return_target(next) if next else BACK

    spec = CONNECTIONS_BY_PLATFORM.get(platform)
    if spec is None:
        add_flash(request, "error", f"Неизвестная платформа: {platform}")
        return RedirectResponse(back, status_code=302)
    if not spec.is_oauth:
        add_flash(request, "info", f"Для {spec.title} ключ вводится вручную — заполните поле ниже")
        return RedirectResponse(back, status_code=302)

    tenant_id = getattr(request.state, "tenant_id", None)
    user_id = getattr(getattr(request.state, "web_user", None), "id", None)
    if tenant_id is None or user_id is None:
        add_flash(request, "error", "Нет активного workspace — выберите workspace и повторите")
        return RedirectResponse(back, status_code=302)
    source_launch = platform == "vk" and back.startswith(("/web/sources/", "/sources/"))
    panel_launch = (
        platform == "vk"
        and back == "/web/sources#connect-vk"
        and getattr(request, "headers", {}).get("X-Source-Reconnect") == "1"
    )
    if panel_launch and (
        request.headers.get("X-App-User", str(user_id)) != str(user_id)
        or request.headers.get("X-App-Workspace", str(tenant_id)) != str(tenant_id)
    ):
        return JSONResponse({"error": "context_changed"}, status_code=409)
    if source_launch:
        import re

        match = re.fullmatch(r"/(?:web/)?sources/([1-9][0-9]{0,17})", back)
        if not match or not await _vk_reconnect_allowed(request, int(match[1])):
            return JSONResponse({"error": "source_unavailable"}, status_code=403)

    tenant = getattr(request.state, "tenant", None)
    if hasattr(request.state, "tenant") and (tenant is None or hasattr(tenant, "plan")):
        from app.integrations.catalog.task_capabilities import connector_product_capabilities
        from app.services.tenancy.entitlements import decide

        required_caps = connector_product_capabilities(platform)
        if required_caps:
            decision = decide(tenant, required_caps)
            if not decision.allowed:
                if source_launch or panel_launch:
                    return JSONResponse({"error": "plan_denied"}, status_code=403)
                missing = ", ".join(item["capability"] for item in decision.denials)
                plan_label = getattr(tenant, "plan", None) or "текущем"
                add_flash(
                    request,
                    "error",
                    f"{spec.title}: подключение недоступно на тарифе «{plan_label}» (требуется {missing}).",
                )
                return RedirectResponse(back, status_code=302)

    if platform == "vk":
        from app.services.social.platform_config import PlatformConfigurationError
        from app.services.social.vk_oauth import build_authorize_url

        try:
            url = await build_authorize_url(tenant_id, user_id=user_id)
        except (PlatformConfigurationError, RuntimeError):
            if source_launch or panel_launch:
                return JSONResponse({"error": "vk_unavailable"}, status_code=503)
            # Exception text may contain sensitive values; never echo it to the browser.
            add_flash(
                request,
                "error",
                "Не удалось начать авторизацию VK. Обратитесь к оператору для проверки "
                "VK_APP_ID и общей конфигурации платформы.",
            )
            return RedirectResponse(back, status_code=302)
        if source_launch or panel_launch:
            from app.integrations.oauth.source_return import remember_vk_reconnect

            channel = remember_vk_reconnect(request, url)
            if not channel:
                return JSONResponse({"error": "vk_unavailable"}, status_code=503)
            if request.headers.get("X-Source-Reconnect") == "1":
                return JSONResponse(
                    {"authorize_url": url, "channel": channel},
                    headers={"Cache-Control": "no-store", "Vary": "X-Source-Reconnect"},
                )
        if back == "/web/sources#connect-vk":
            from app.integrations.oauth.source_return import remember_source_return

            remember_source_return(request, "vk", url)
        return RedirectResponse(url, status_code=302)

    add_flash(request, "error", f"Авторизация {spec.title} пока не настроена")
    return RedirectResponse(back, status_code=302)


@router.post("/connections/{platform}/disconnect")
async def connection_disconnect(request: Request, platform: str):
    """Delete the caller's own row for this platform, plus any pending states.

    Scoped by `user_id` in the predicate on purpose: a crafted row id must not
    be enough to disconnect somebody else's account.
    """
    user_id = getattr(getattr(request.state, "web_user", None), "id", None)
    if user_id is None:
        add_flash(request, "error", "Только для вошедшего пользователя")
        return RedirectResponse(BACK, status_code=302)

    spec = CONNECTIONS_BY_PLATFORM.get(platform)
    if spec is None:
        add_flash(request, "error", f"Неизвестная платформа: {platform}")
        return RedirectResponse(BACK, status_code=302)

    from app.models.managers.user_credential_manager import user_credentials

    if platform == "vk":
        from app.admin.csrf import verify_request_token

        token = (await request.form()).get("_csrf")
        if not isinstance(token, str) or not verify_request_token(request, token):
            return JSONResponse({"error": "csrf_invalid"}, status_code=403)
        tenant_id = getattr(request.state, "tenant_id", None)
        if (
            request.headers.get("X-App-User", str(user_id)) != str(user_id)
            or request.headers.get("X-App-Workspace", str(tenant_id)) != str(tenant_id)
        ):
            return JSONResponse({"error": "context_changed"}, status_code=409)

        # The vault is personal across workspaces. Remove the owner's keys and
        # abandoned authorizations together without loading any secret columns.
        async with user_credentials.locked_vk_owner(user_id=user_id) as session:
            removed = await user_credentials.delete(
                session=session, user_id=user_id, platform="vk", kind__in=(spec.kind, "oauth_pending")
            )
    else:
        removed = 0
        for row in await user_credentials.filter(user_id=user_id, platform=platform, kind=spec.kind):
            await user_credentials.delete_by_id(row.id)
            removed += 1
        # Abandoned authorization attempts would otherwise linger in the vault.
        for row in await user_credentials.filter(user_id=user_id, platform=platform, kind="oauth_pending"):
            await user_credentials.delete_by_id(row.id)

    if removed:
        add_flash(request, "success", f"{spec.title}: личный доступ отключён")
    else:
        add_flash(request, "info", f"{spec.title}: и так не был подключён")
    return RedirectResponse(BACK, status_code=302)
