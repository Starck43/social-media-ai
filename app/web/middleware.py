"""TenantUIMiddleware: session JWT → web user → tenant scope for /*.

Mirror of `PlatformScopeMiddleware`, but fail-closed and client-facing:

- unauthenticated requests to private pages redirect to `/login?next=...`;
- the active workspace is resolved from `tenant_users` web memberships
  (channel='web'), *not* from JWT claims — the token only carries `sub`;
- when a user has no workspace yet, everything but the invite/onboarding
  pages redirects to `/invite`;
- the request then runs inside `tenant_scope(tenant_id)`, so every
  tenant-scoped model touched by the page is filtered by `BaseManager`.

The middleware stores `web_user`, `memberships`, `tenant` and `tenant_id` on
`request.state` for the route handlers and templates.
"""

from __future__ import annotations

import re
from urllib.parse import quote

import jwt
from jwt import PyJWTError as JWTError
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import User
from app.models.managers.tenant_manager import TenantUserManager, tenants
from app.services.tenancy import member_roles

from .nav import allows, section_of
from .perms import WebPerms
from .promo_routes import PROMO_READ_PATHS
from .workspace_preference import COOKIE, cookie_matches, preferred_workspace, workspace_cookie_header

# Paths outside the web UI: infrastructure and the operator console. The console
# has its own scope and authentication (AdminScopeMiddleware, `PUBLIC_ADMIN_PATHS`)
# and never reads `request.state.web_user`; wrapping it here answered
# `/admin/login` with the web sign-in redirect and made the console unreachable.
SKIP_PREFIXES = ("/static/", "/api/", "/health", "/docs", "/redoc", "/openapi", "/admin/")
# Dependency probes share `/health`'s exemption: a monitor or the deploy gate
# cannot hold a web session, and a redirect to `/login` would report 200
# readiness without ever running the DB probe. Exact matches only, so
# `/runtimez` and any future operator diagnostics stay behind the session.
PROBE_PATHS = frozenset({"/livez", "/readyz"})
# Pages reachable without an authenticated session.
PUBLIC_PATHS = frozenset(
    {
        "/login",
        "/register",
        "/web/login",
        "/web/register",
        "/auth/oauth/google/start",
        "/auth/oauth/google/callback",
        "/auth/oauth/yandex/start",
        "/auth/oauth/yandex/callback",
        "/web/auth/oauth/google/owner",
        "/web/auth/oauth/google/start",
        "/web/auth/oauth/google/callback",
        "/web/auth/oauth/yandex/start",
        "/web/auth/oauth/yandex/callback",
        "/auth/oauth/google/widget",
        "/auth/oauth/google/credential",
        "/auth/oauth/yandex/widget",
        "/auth/oauth/yandex/complete",
        "/web/auth/widget-frame",
        "/web/auth/oauth/google/widget",
        "/web/auth/oauth/google/credential",
        "/web/auth/oauth/yandex/widget",
        "/web/auth/oauth/yandex/complete",
    }
)
# Pages reachable while logged in but without any workspace membership.
NO_WORKSPACE_PATHS = frozenset(
    {"/invite", "/workspaces/new", "/logout", "/web/invite", "/web/workspaces/new", "/web/logout"}
)
ACCOUNT_SUMMARY_PATHS = frozenset(
    {
        "/web/settings/account/limits",
        "/settings/account/limits",
        "/web/settings/account/avatar",
        "/settings/account/avatar",
    }
)
PERSONAL_ACCOUNT_PATHS = frozenset(
    {
        "/settings/account/password",
        "/settings/account/delete",
        "/web/settings/account/password",
        "/web/settings/account/delete",
        "/settings/account/avatar/preview",
        "/web/settings/account/avatar/preview",
        "/settings/account/avatar/delete",
        "/web/settings/account/avatar/delete",
        "/settings/models/save",
        "/settings/models/default",
        "/notifications/preferences",
        "/notifications/preferences/reset",
        "/billing/account",
        *ACCOUNT_SUMMARY_PATHS,
        "/auth/oauth/yandex/continue",
        "/web/auth/oauth/yandex/continue",
        "/auth/oauth/google/reauth",
        "/auth/oauth/yandex/reauth",
        "/web/auth/oauth/google/reauth",
        "/web/auth/oauth/yandex/reauth",
        "/auth/oauth/google/start",
        "/auth/oauth/google/callback",
        "/auth/oauth/yandex/start",
        "/auth/oauth/yandex/callback",
        "/web/auth/oauth/google/owner",
        "/web/auth/oauth/google/start",
        "/web/auth/oauth/google/callback",
        "/web/auth/oauth/yandex/start",
        "/web/auth/oauth/yandex/callback",
        "/auth/oauth/google/widget",
        "/auth/oauth/google/credential",
        "/auth/oauth/yandex/widget",
        "/auth/oauth/yandex/complete",
        "/web/auth/widget-frame",
        "/web/auth/oauth/google/widget",
        "/web/auth/oauth/google/credential",
        "/web/auth/oauth/yandex/widget",
        "/web/auth/oauth/yandex/complete",
        "/billing/account/daily-limit",
    }
)


def _is_personal_connector_path(path: str, method: str) -> bool:
    """Only personal listing/local revoke skip workspace reads, never a prefix."""
    return (method == "GET" and path == "/settings/telegram-accounts") or (
        method == "POST" and re.fullmatch(r"/settings/telegram-accounts/[1-9][0-9]*/revoke", path) is not None
    )


class TenantUIMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path == "/admin" or path in PROBE_PATHS or path.startswith(SKIP_PREFIXES):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if path in PROMO_READ_PATHS and request.method in {"GET", "HEAD"}:
            # Public presentation owns no workspace. Only the existing verified
            # identity may personalize the header, including for invite-only users.
            # Clear any outer platform bypass before evaluating the request.
            with tenant_scope():
                request.state.web_user = await self._resolve_user(request, with_permissions=False)
                await self.app(scope, receive, send)
            return

        user = await self._resolve_user(request)
        personal_connector = _is_personal_connector_path(path, request.method)
        personal_summary = request.method == "GET" and path in ACCOUNT_SUMMARY_PATHS
        memberships = (
            await TenantUserManager().web_memberships(user.id)
            if user and not (personal_connector or personal_summary)
            else []
        )

        request.state.web_user = user
        request.state.memberships = memberships
        request.state.workspaces = []
        request.state.tenant = None
        request.state.tenant_id = None
        request.state.unread_notifications = 0
        # Legacy template context stays empty. Personal connection metadata is
        # loaded by the bounded attention endpoint, not every HTML request.
        request.state.connection_alerts = []
        # Built below once the active workspace is known; always set so
        # templates can call `perms.can(...)` unconditionally.
        request.state.web_perms = WebPerms(user, memberships)

        if user is None and path not in PUBLIC_PATHS:
            # A callback with an expired session must never pass its one-time
            # Google code and state to the login query string.
            callback_connector = {
                "/settings/oauth/gmail/callback": "Gmail",
                "/settings/oauth/google_drive/callback": "Google Drive",
            }.get(path.removeprefix("/web").rstrip("/"))
            if callback_connector:
                await Response(
                    f"Сессия истекла. Войдите в приложение и начните подключение {callback_connector} заново.",
                    status_code=401,
                    headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
                )(scope, receive, send)
                return
            # A fetch follows 302 automatically and could mount the login page as a fragment.
            if request.headers.get("sec-fetch-dest") == "empty" or any(
                name in request.headers
                for name in (
                    "hx-request",
                    "x-requested-with",
                    "x-sources-dialog",
                    "x-source-connect",
                    "x-source-reconnect",
                )
            ):
                await Response(
                    status_code=401, headers={"X-Web-Session": "expired", "Cache-Control": "private, no-store"}
                )(scope, receive, send)
                return
            # Keep the query so an invite link (`/invite?code=…`) survives sign-in.
            query = scope.get("query_string", b"").decode("latin-1")
            target = f"{path}?{query}" if query else path
            login = "/web/login" if path.startswith("/web/") else "/login"
            await self._redirect(scope, receive, send, f"{login}?next={quote(target, safe='')}")
            return

        if (
            user is not None
            and not memberships
            and path not in NO_WORKSPACE_PATHS
            and path not in PERSONAL_ACCOUNT_PATHS
            and not personal_connector
            and not path.startswith("/notifications")
            and not (
                request.method in ("GET", "HEAD")
                and path in ("/settings", "/settings/", "/web/settings", "/web/settings/")
            )
        ):
            await self._redirect(scope, receive, send, "/invite")
            return

        tenant_id = self._active_tenant_id(request, memberships, getattr(user, "id", None))
        active = next((m for m in memberships if m.tenant_id == tenant_id), None)
        grants = await TenantUserManager().member_grants(active) if active is not None else None
        request.state.web_perms = WebPerms(user, memberships, tenant_id, grants)
        if tenant_id is not None:
            request.state.tenant = await tenants.get(id=tenant_id)
            request.state.tenant_id = tenant_id
            for membership in memberships:
                workspace = (
                    request.state.tenant
                    if membership.tenant_id == tenant_id
                    else await tenants.get(id=membership.tenant_id)
                )
                if workspace is not None:
                    role_codename: str | None = None
                    if membership.role is not None:
                        codename = membership.role.codename
                        role_codename = str(codename)
                    level = member_roles.resolve(member_roles.key_of(membership))
                    request.state.workspaces.append(
                        {
                            "tenant": workspace,
                            "role": role_codename,
                            "is_owner": bool(membership.is_owner),
                            "role_label": level.label if level is not None else "Роль не назначена",
                            "active": membership.tenant_id == tenant_id,
                        }
                    )

        # Run inside both tenant_scope (data isolation) and permission_scope
        # (rights checks). permission_scope is only active when we have a user;
        # the workspace owner passes every model right (matching `WebPerms`).
        scope_ctx = tenant_scope(tenant_id)
        perm_ctx = None
        if user is not None:
            perms = getattr(request.state, "web_perms", None)
            perm_ctx = permission_scope(user, is_owner=bool(perms is not None and perms.is_owner), member_grants=grants)

        with scope_ctx:
            if perm_ctx is not None:
                perm_ctx.__enter__()
            try:
                denied = self._denied_section(request, path)
                if denied is not None:
                    from .deps import render_section_denied

                    await render_section_denied(request, denied)(scope, receive, send)
                    return
                cookie_bytes = None
                cookie_prefix = b""
                if user is not None and tenant_id is not None and not cookie_matches(request, user.id, tenant_id):
                    cookie_bytes = workspace_cookie_header(request, user.id, tenant_id)
                    cookie_prefix = f"{COOKIE}=".encode("latin-1")

                async def final_send(message):
                    if message["type"] == "http.response.start":
                        raw_headers = list(message.get("headers") or [])
                        changed = False
                        content_type = next((v for k, v in raw_headers if k.lower() == b"content-type"), b"")
                        if b"text/html" in content_type.lower():
                            # Final HTML response contract: route-level overrides must not downgrade it.
                            raw_headers = [(k, v) for k, v in raw_headers if k.lower() != b"cache-control"]
                            raw_headers.append((b"cache-control", b"private, no-store"))
                            changed = True
                        if cookie_bytes is not None:
                            already_set = any(
                                k.lower() == b"set-cookie" and v.lstrip().startswith(cookie_prefix)
                                for k, v in raw_headers
                            )
                            if not already_set:
                                raw_headers.append((b"set-cookie", cookie_bytes))
                                changed = True
                        if changed:
                            message = {**message, "headers": raw_headers}
                    await send(message)

                await self.app(scope, receive, final_send)
            finally:
                if perm_ctx is not None:
                    perm_ctx.__exit__(None, None, None)

    @staticmethod
    def _denied_section(request: Request, path: str):
        """The section a page view is refused for, or None.

        Only reads are gated here: every write already passes `guard_web`, which
        answers with its own message. Hiding the nav item is not the check.
        """
        if request.method not in ("GET", "HEAD") or getattr(request.state, "web_user", None) is None:
            return None
        if (
            path in PERSONAL_ACCOUNT_PATHS
            or _is_personal_connector_path(path, request.method)
            or path.startswith("/notifications")
        ):
            return None
        item = section_of(path)
        if item is None or allows(item, getattr(request.state, "web_perms", None)):
            return None
        return item

    @staticmethod
    def _active_tenant_id(request: Request, memberships, user_id: int | None = None) -> int | None:
        """Stored selection wins when still valid; otherwise the first workspace."""
        if not memberships:
            return None
        ids = [m.tenant_id for m in memberships]
        tenant_id = preferred_workspace(request, user_id, ids)
        if request.session.get("app_tenant_id") != tenant_id:
            request.session["app_tenant_id"] = tenant_id
        return tenant_id

    @staticmethod
    async def _resolve_user(request: Request, *, with_permissions: bool = True) -> User | None:
        token = request.session.get("token")
        if not token:
            return None
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
            if payload.get("type") != "access":
                return None
            # `role.permissions` eager: `WebPerms.can()` reads the role's model
            # rights, and the session this row came from is already closed — a
            # lazy walk would raise DetachedInstanceError in the middle of a page.
            users = User.objects.prefetch_related("role.permissions") if with_permissions else User.objects
            user = await users.get(id=int(payload["sub"]))
        except (JWTError, KeyError, ValueError, TypeError):
            return None
        if user is None or not user.is_active:
            return None
        return user

    @staticmethod
    async def _redirect(scope: Scope, receive: Receive, send: Send, url: str) -> None:
        await RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, no-store"})(
            scope, receive, send
        )
