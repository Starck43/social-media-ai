"""Public OAuth callbacks for external platform authorization.

This router is deliberately **public**: the platform (VK) redirects the user's
browser here after they consent, so it cannot require a bearer token. Security
comes from the signed `state` (workspace + PKCE verifier), verified inside
`app.services.social.vk_oauth` before any token is exchanged.
"""

import logging

import httpx
from fastapi import APIRouter, HTTPException, Request
from starlette.responses import HTMLResponse, JSONResponse

from app.services.social.credential_diagnostics import credential_exception_status
from app.services.social.platform_config import PlatformConfigurationError
from app.services.social.vk_oauth import (
    OAuthPreflightError,
    OAuthStateExpired,
    build_authorize_url,
    complete_authorization,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["social"])

_SUCCESS_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>VK авторизация</title></head>
<body style="font-family:system-ui,sans-serif;text-align:center;padding:4rem">
<h2>Авторизация VK завершена</h2>
<p>Возвращаем в настройки — статус обновится сразу.</p>
<script>setTimeout(function(){window.location.href="/settings?tab=connections";}, 800);</script>
</body></html>
"""

_ERROR_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>VK авторизация</title></head>
<body style="font-family:system-ui,sans-serif;text-align:center;padding:4rem">
<h2>Авторизация VK не удалась</h2>
<p style="color:#b91c1c">{error}</p>
<script>setTimeout(function(){window.close();}, 3000);</script>
</body></html>
"""


@router.get("/start")
async def vk_oauth_start(request: Request):
    """Initiate the VK OAuth (L2 user token) flow for the caller's workspace.

    Authenticated via `ApiScopeMiddleware`; returns the authorize URL for the
    caller to open in a browser. The public `/callback` completes the exchange
    and stores `vk/user_token` in the caller's personal vault.
    """
    tenant_id = getattr(request.state, "tenant_id", None)
    user_id = getattr(getattr(request.state, "api_user", None), "id", None)
    if tenant_id is None or user_id is None:
        raise HTTPException(status_code=403, detail="No active workspace")
    tenant = getattr(request.state, "tenant", None)
    if tenant is None:
        from app.models.managers.tenant_manager import tenants

        tenant = await tenants.get(id=tenant_id)
    from app.integrations.catalog.task_capabilities import connector_product_capabilities
    from app.services.tenancy.entitlements import decide

    required_caps = connector_product_capabilities("vk")
    if required_caps:
        decision = decide(tenant, required_caps)
        if not decision.allowed:
            raise HTTPException(status_code=403, detail=decision.to_dict())
    try:
        url = await build_authorize_url(tenant_id, user_id=user_id)
    except PlatformConfigurationError:
        raise HTTPException(status_code=503, detail="Platform configuration unavailable") from None
    except RuntimeError:
        raise HTTPException(status_code=500, detail="Credential authorization is unavailable") from None
    return JSONResponse({"authorize_url": url, "tenant_id": tenant_id})


def _reconnect_return(channel: str, result: str) -> HTMLResponse:
    # Only a server-generated channel and a fixed outcome cross this boundary.
    # The original page checks the authenticated source before displaying success.
    return HTMLResponse(
        f"""<!doctype html><html lang="ru"><meta charset="utf-8"><title>Вход в VK</title>
        <p>Вернитесь к источнику, чтобы проверить подключение VK. Это окно можно закрыть.</p>
        <script src="/static/js/source-reconnect.js" data-channel="{channel}" data-result="{result}"></script>
        </html>""",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/callback", response_class=HTMLResponse)
async def vk_callback(
    code: str | None = None,
    state: str | None = None,
    device_id: str | None = None,
    error: str | None = None,
    request: Request = None,
):
    """Handle the VK ID redirect for the L2 (user) token."""
    channel = None
    if request is not None and state:
        from app.integrations.oauth.source_return import consume_vk_reconnect

        channel = consume_vk_reconnect(request, state)
    if error or not code or not state:
        if channel:
            if error == "access_denied":
                return _reconnect_return(channel, "cancel")
            logger.warning("VK reconnect incomplete callback")
            return _reconnect_return(channel, "incomplete")
        return HTMLResponse(_ERROR_HTML.replace("{error}", "Авторизация отклонена или ответ неполон."), status_code=400)
    try:
        await complete_authorization(code, state, device_id=device_id)
    except (ValueError, RuntimeError, httpx.HTTPError, KeyError, TypeError) as exc:
        if channel:
            if isinstance(exc, OAuthStateExpired):
                reason = "expired"
            elif isinstance(exc, (OAuthPreflightError, PlatformConfigurationError)):
                reason = "configuration"
            elif isinstance(exc, httpx.HTTPError):
                reason = credential_exception_status(exc).removeprefix("error: ")
            elif isinstance(exc, KeyError):
                reason = "missing_token"
            else:
                reason = "error"
            logger.warning("VK reconnect failed category=%s", reason)
            return _reconnect_return(channel, reason)
        if isinstance(exc, RuntimeError):
            raise HTTPException(status_code=500, detail="Credential authorization is unavailable") from None
        if not isinstance(exc, ValueError):
            raise
        return HTMLResponse(_ERROR_HTML.replace("{error}", "Не удалось подтвердить авторизацию."), status_code=400)
    if channel:
        return _reconnect_return(channel, "check")
    if request is not None:
        from starlette.responses import RedirectResponse

        from app.integrations.oauth.source_return import SOURCES, consume_source_return

        if consume_source_return(request, "vk", state):
            return RedirectResponse(SOURCES + "vk", status_code=303, headers={"Referrer-Policy": "no-referrer"})
    return HTMLResponse(_SUCCESS_HTML)
