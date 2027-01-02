"""Workspace settings `/settings` (docs/platform/API.md).

Scoped sections on one page. What belongs here and what stays in `/admin` is not
a preference — it follows `docs/platform/TENANCY.md`:

* **account** — profile and login security for the signed-in user.
* **tariff** — personal credits, budgets and separately scoped workspace limits.
* **workspace** — identity, retention and manager-only digest destinations.
* **team** — memberships in `tenant_users`; a personal secret is only usable by
  a member, so this tab and the credentials tab describe the same trust circle.
* **connections** — one card per platform: authorize, renew, disconnect. This
  is where a person connects their own accounts once, and where the state of
  that connection is explained. It replaced a raw list of `user_credentials`
  rows, because a row is an implementation detail while «ВКонтакте подключено»
  is a fact a person acts on. Manual key entry survives inside each card as the
  fallback for platforms without an OAuth flow (and for anyone who prefers it).
  A user only ever sees and writes their own secrets, never another member's.
* The global platform catalog is managed only in SQLAdmin, not user settings.

Personal providers/models are managed on the models tab. Workspace chat
configuration references a numeric model ID in the current user's catalog.
"""

from __future__ import annotations

import math
from html import escape
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.core.config import settings
from app.models.tenancy.tenant import Tenant
from app.services.connections.visibility import hidden_for_user
from app.services.tenancy import member_roles

from .deps import action_tenant_id, add_flash, ensure_csrf, perms_can, render
from .plan_display import plan_labels as _plan_labels
from .plan_display import plan_table as _plan_table
from .settings_connections import clear_yandex_calendar_discovery as _clear_yandex_calendar_discovery
from .settings_connections import store_yandex_calendar_discovery as _store_yandex_calendar_discovery

router = APIRouter(prefix="/settings")

BACK = "/settings"

TABS: tuple[str, ...] = (
    "account",
    "tariff",
    "models",
    "connections",
    "notifications",
    "workspace",
    "team",
)

# Personal kinds a user may store themselves, per platform. `bot_token`,
# `app_id` and `client_secret` are per-deployment config, so they are not here:
# they live in the environment (see
# `app/services/social/credentials.py::ENV_FALLBACK`). The values mirror the
# registry in `app/services/social/connections.py` — a platform is a card, and
# this is the manual fallback *inside* that card for anyone who cannot use OAuth.
SELF_SERVICE_KINDS: dict[str, tuple[tuple[str, str], ...]] = {
    "vk": (("user_token", "VK: личный токен вручную"),),
}

#: Access levels an owner gives a member (see `app/services/tenancy/member_roles.py`).
ROLE_LABELS = {role.key: role.label for role in member_roles.MEMBER_ROLES}
ROLE_HINTS = {role.key: role.hint for role in member_roles.MEMBER_ROLES}
#: Invite validity choices, days.
INVITE_DAYS: tuple[int, ...] = (1, 7, 30)


def _guard_workspace_settings(request: Request, tenant_id: int | None) -> RedirectResponse | None:
    """Authorize the resolved target without granting global tenant.update."""
    perms = getattr(request.state, "web_perms", None)
    if perms is not None and perms.can_manage_workspace(tenant_id):
        return None
    add_flash(request, "error", "Недостаточно прав для этого действия")
    return RedirectResponse(BACK, status_code=302)


def _tab_of(request: Request) -> str:
    tab = request.query_params.get("tab") or "account"
    # `credentials` was this tab's old name. Redirecting to the renamed one is
    # not cosmetic: an old bookmark that silently rendered the workspace tab
    # would look like the credentials tab had been deleted.
    if tab == "credentials":
        tab = "connections"
    if tab == "llm":
        return "tariff"
    if tab == "channels":
        return "workspace"
    if tab == "agent":
        return "models"
    return tab if tab in TABS else "account"


def _personal_access(request: Request) -> bool:
    user = getattr(request.state, "web_user", None)
    user_id = getattr(user, "id", None)
    return bool(user is not None and getattr(user, "is_active", False) and type(user_id) is int and user_id > 0)


def _workspace_access(request: Request, tenant_id: int | None) -> bool:
    """Read name/timezone only for this authenticated active workspace context."""
    if not _personal_access(request) or type(tenant_id) is not int or tenant_id <= 0:
        return False
    tenant = getattr(request.state, "tenant", None)
    if tenant is None or tenant.id != tenant_id or not getattr(tenant, "is_active", False):
        return False
    user = request.state.web_user
    return any(
        m.tenant_id == tenant_id
        and m.user_id == user.id
        and getattr(m, "channel", None) == "web"
        and getattr(m, "is_active", False)
        for m in getattr(request.state, "memberships", ())
    )


def _visible_tabs(request: Request, tenant_id: int | None) -> tuple[str, ...]:
    """Personal data is caller-owned; concrete workspace capabilities gate shared data."""
    if not _personal_access(request):
        return ()
    if not _workspace_access(request, tenant_id):
        # Existing personal connection write/OAuth routes still require onboarding.
        return tuple(tab for tab in TABS if tab in ("account", "tariff", "models", "notifications"))
    return TABS


def _visible_tab(request: Request, tenant_id: int | None, visible: tuple[str, ...]) -> str:
    tab = _tab_of(request)
    return tab if tab in visible else visible[0]


@router.post("/account/password")
async def account_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    repeat_password: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    from app.models import User
    from app.schemas.user import UserPasswordChange

    if not _personal_access(request) or not ensure_csrf(request, token):
        return HTMLResponse("Сессия истекла. Обновите страницу.", status_code=403)
    user = request.state.web_user
    if new_password != repeat_password:
        error = "Новые пароли не совпадают."
    elif current_password == new_password:
        error = "Новый пароль должен отличаться от текущего."
    elif len(new_password.encode()) > 72:
        error = "Новый пароль слишком длинный. Максимум 72 байта."
    else:
        try:
            data = UserPasswordChange(current_password=current_password, new_password=new_password)
        except ValueError:
            error = "Проверьте текущий пароль и требования к новому паролю."
        else:
            try:
                await User.objects.change_password(user.id, data.current_password, data.new_password, current_user=user)
            except HTTPException:
                error = "Не удалось сменить пароль. Проверьте текущий пароль."
            else:
                add_flash(request, "success", "Пароль изменён.")
                return RedirectResponse("/web/settings?tab=account", status_code=303)
    # Reopen the dialog with a one-shot explanation, never submitted values.
    request.session["_password_error"] = error
    return RedirectResponse("/web/settings?tab=account#account-password", status_code=303)


@router.post("/account/delete")
async def account_delete(request: Request, confirmation: str = Form(""), token: str = Form("", alias="_csrf")):
    from sqlalchemy.exc import IntegrityError

    from app.models import User

    if not _personal_access(request) or not ensure_csrf(request, token):
        return HTMLResponse("Сессия истекла. Обновите страницу.", status_code=403)
    user = request.state.web_user
    if not confirmation or confirmation != user.email:
        add_flash(request, "error", "Адрес не совпадает с почтой аккаунта.")
    else:
        try:
            deleted = await User.objects.delete_user(user.id, expected_email=confirmation)
        except (HTTPException, IntegrityError):
            deleted = False
        if deleted:
            request.session.clear()
            return RedirectResponse("/login", status_code=303)
        add_flash(
            request,
            "error",
            "Удаление недоступно. Проверьте владение пространствами и тарифные обязательства с администратором.",
        )
    return RedirectResponse("/web/settings?tab=account#account-delete", status_code=303)


@router.get("/account/avatar")
async def account_avatar_get(request: Request):
    """Serve the authenticated caller's sanitized portrait/logo bytes."""
    from fastapi.responses import Response

    from app.services.account.avatar import avatar_response_headers

    if not _personal_access(request):
        return Response(status_code=403, headers={"Cache-Control": "private, no-store"})
    user = request.state.web_user
    data = getattr(user, "avatar_data", None)
    ctype = getattr(user, "avatar_content_type", None)
    etag = getattr(user, "avatar_etag", None)
    if not data or not ctype or not etag:
        return Response(status_code=404, headers={"Cache-Control": "private, no-store"})
    headers = avatar_response_headers(ctype, etag)
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=ctype, headers=headers)


@router.post("/account/avatar")
async def account_avatar_upload(request: Request):
    """Validate and save a personal portrait/logo (raster image or sanitized SVG)."""
    return await _process_avatar(request, preview=False)


@router.post("/account/avatar/preview")
async def account_avatar_preview(request: Request):
    """Return a validated preview without storing or replacing the saved portrait."""
    return await _process_avatar(request, preview=True)


async def _process_avatar(request: Request, *, preview: bool):
    from fastapi.responses import Response
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from app.admin.csrf import verify_request_token
    from app.services.account.avatar import (
        MAX_AVATAR_BYTES,
        AvatarValidationError,
        avatar_response_headers,
        validate_and_sanitize_avatar,
    )

    def failure(message: str, code: int):
        if preview:
            return JSONResponse({"detail": message}, status_code=code, headers={"Cache-Control": "private, no-store"})
        if code == 403:
            return HTMLResponse(message, status_code=403)
        request.session["_avatar_error"] = message
        return RedirectResponse("/web/settings?tab=account#account-avatar-error", status_code=303)

    if not _personal_access(request):
        return failure("Сессия истекла. Обновите страницу.", 403)
    # Enforce a total request bound even for chunked bodies, before Starlette
    # can spool arbitrary multipart content. Allow only the file and CSRF field.
    body_limit = MAX_AVATAR_BYTES + 16 * 1024
    try:
        length = request.headers.get("content-length")
        if length is not None and not 0 <= int(length) <= body_limit:
            raise AvatarValidationError("file_too_large")
        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "multipart/form-data":
            raise AvatarValidationError("invalid_image")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > body_limit:
                raise AvatarValidationError("file_too_large")
            body.extend(chunk)
        request._body = bytes(body)
        async with request.form(max_files=1, max_fields=1, max_part_size=4096) as form:
            token = form.get("_csrf", "")
            if not isinstance(token, str) or not verify_request_token(request, token):
                return failure("Сессия истекла. Обновите страницу.", 403)
            upload = form.get("avatar")
            if upload is None or not hasattr(upload, "read"):
                raise AvatarValidationError("empty_file")
            raw = await upload.read(MAX_AVATAR_BYTES + 1)
        validated = validate_and_sanitize_avatar(raw)
    except AvatarValidationError as exc:
        messages = {
            "empty_file": "Файл пустой. Выберите изображение или SVG.",
            "file_too_large": "Файл слишком большой. Максимальный размер — 512 КБ.",
            "unsafe_svg": "SVG содержит небезопасные конструкции (скрипты или внешние сущности).",
            "invalid_svg": "Не удалось прочитать SVG. Проверьте корректность файла.",
            "svg_too_complex": "SVG слишком сложный для аватара. Упростите векторное изображение.",
            "image_too_large": "Слишком большие размеры или слишком много кадров изображения.",
            "invalid_image": "Не удалось прочитать изображение. Проверьте формат файла.",
        }
        return failure(
            messages.get(
                exc.code, "Неподдерживаемый формат. Поддерживаются PNG, JPEG, WebP, GIF, AVIF, BMP, ICO и SVG."
            ),
            422,
        )
    except (ValueError, StarletteHTTPException):
        return failure("Некорректный файл изображения.", 422)

    if preview:
        return Response(
            content=validated.data,
            media_type=validated.content_type,
            headers=avatar_response_headers(validated.content_type, validated.etag),
        )

    from sqlalchemy import update

    from app.core.database import async_session_maker
    from app.models import User

    user = request.state.web_user
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(User)
            .where(User.id == user.id)
            .values(
                avatar_data=validated.data,
                avatar_content_type=validated.content_type,
                avatar_etag=validated.etag,
            )
        )
    request.session.pop("_avatar_error", None)
    add_flash(request, "success", "Портрет аккаунта обновлён.")
    return RedirectResponse("/web/settings?tab=account#account-profile", status_code=303)


@router.post("/account/avatar/delete")
async def account_avatar_delete(request: Request, token: str = Form("", alias="_csrf")):
    """Reset the caller's portrait back to two-letter initials."""
    from sqlalchemy import update

    from app.admin.csrf import verify_request_token

    from app.core.database import async_session_maker
    from app.models import User

    if not _personal_access(request) or not verify_request_token(request, token):
        return HTMLResponse("Сессия истекла. Обновите страницу.", status_code=403)
    user = request.state.web_user
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(User)
            .where(User.id == user.id)
            .values(avatar_data=None, avatar_content_type=None, avatar_etag=None, avatar_import_blocked=True)
        )
    add_flash(request, "success", "Портрет удалён. В меню снова отображаются инициалы.")
    return RedirectResponse("/web/settings?tab=account#account-profile", status_code=303)


@router.get("/account/limits")
async def account_limits_summary(request: Request):
    """Authenticated, read-only compact account limits projection."""
    from .account_limits import account_limits, menu_summary

    headers = {"Cache-Control": "private, no-store"}
    if not _personal_access(request):
        return JSONResponse({}, status_code=403, headers=headers)
    data = await account_limits(request.state.web_user.id, details=False)
    return JSONResponse({"summary": menu_summary(data)}, headers=headers)


@router.get("")
@router.get("/")
async def settings_page(request: Request):
    """Resolve access/tab first; load only the selected scope, never hidden-tab data."""
    # Sources moved out of Settings to `/web/sources` (P22-T102). Old bookmarks
    # land on the gated page, which explains itself when the right is missing.
    if request.query_params.get("tab") == "sources":
        return RedirectResponse("/web/sources", status_code=302)
    if not request.query_params.get("tab"):
        return RedirectResponse(f"{request.url.path}?tab=account", status_code=302)
    tenant_id = request.state.tenant_id
    visible_tabs = _visible_tabs(request, tenant_id)
    if not visible_tabs:
        return HTMLResponse("Недостаточно прав", status_code=403)
    if request.query_params.get("tab") == "llm":
        return RedirectResponse("/web/settings?tab=tariff#workspace-limits", status_code=302)
    if request.query_params.get("tab") == "channels":
        return RedirectResponse("/web/settings?tab=workspace#settings-digest-targets", status_code=302)
    tab = _visible_tab(request, tenant_id, visible_tabs)
    user = request.state.web_user
    perms = getattr(request.state, "web_perms", None)
    member = _workspace_access(request, tenant_id)
    manage = bool(member and perms and perms.can_manage_workspace(tenant_id))
    context: dict[str, Any] = {
        "tab": tab,
        "visible_tabs": visible_tabs,
        "settings_manage": manage,
        "settings_team_visible": manage,
        "is_superuser": False,
        "settings_scope": "workspace" if tab in ("workspace", "team") else "personal",
    }

    if tab == "account":
        from app.admin.csrf import issue_token
        from app.services.account.avatar import MAX_AVATAR_BYTES
        from app.services.auth.social_login import social_signin_profiles

        context["account_csrf"] = issue_token(request)
        context["avatar_max_bytes"] = MAX_AVATAR_BYTES
        context["avatar_error"] = request.session.pop("_avatar_error", None)
        context["social_signin_profiles"] = await social_signin_profiles(user.id)
        context["password_error"] = request.session.pop("_password_error", None)
    elif tab == "tariff":
        from .account_limits import account_limits

        context["account_limits"] = await account_limits(user.id, details=True, tenant_id=tenant_id if member else None)
        if member:
            from app.core.database import async_session_maker
            from app.services.web_research.policy import yandex_usage

            async with async_session_maker() as session:
                context["yandex_usage"] = await yandex_usage(session, tenant_id, user.id)
            if settings.PERSONAL_BILLING_ENABLED:
                from .billing import maintenance_controls

                context["maintenance_controls"] = await maintenance_controls()
        if manage:
            context.update(await _workspace_tariff(request.state.tenant, perms))
    elif tab == "workspace":
        tenant = request.state.tenant
        if manage:
            from app.models.managers.tenant_manager import TenantChannelManager

            context.update(
                tenant=tenant,
                channels=await TenantChannelManager().filter(tenant_id=tenant_id),
                server_retention_months=settings.DATA_RETENTION_MONTHS,
            )
        else:
            # Explicit member read contract: no budget/prompt/channel/plan configuration.
            context["workspace_summary"] = {"name": tenant.name, "timezone": tenant.timezone}
    elif tab == "team" and manage:
        from app.models.identity.user import User
        from app.models.managers.tenant_manager import TenantUserManager

        memberships = await TenantUserManager().web_memberships_for_tenant(tenant_id)
        member_ids = [m.user_id for m in memberships if m.user_id is not None]
        rows = await User.objects.filter(id__in=member_ids) if member_ids else []
        context.update(
            memberships=memberships,
            member_names={row.id: row.username for row in rows},
            role_labels=ROLE_LABELS,
            role_hints=ROLE_HINTS,
            member_role_keys={m.id: member_roles.key_of(m) for m in memberships},
        )
    elif tab == "models":
        from .settings_llm import settings_llm_context

        context.update(await settings_llm_context(request))
    elif tab == "connections":
        import sys as _sys
        from types import SimpleNamespace as _PlanStatus

        tenant = getattr(request.state, "tenant", None)

        from app.integrations.catalog import PROVIDERS, WORKSPACE_PROVIDERS
        from app.integrations.catalog.task_capabilities import connector_product_capabilities
        from app.models.managers.user_credential_manager import user_credentials
        from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections
        from app.services.file_workspace.yandex_oauth import write_configured
        from app.services.social.connections import (
            CONNECTIONS,
            build_workspace_connectors,
            connection_statuses,
            credential_matches_workspace,
        )
        from app.services.tenancy.entitlements import decide

        headers = getattr(request, "headers", {})
        platform = headers.get("X-Source-Connect")
        settings_dialog = platform and headers.get("X-Connector-Surface") == "settings"
        if settings_dialog and (
            headers.get("X-App-Workspace", str(tenant_id)) != str(tenant_id)
            or headers.get("X-App-User", str(user.id)) != str(user.id)
        ):
            return HTMLResponse("Аккаунт или пространство изменились.", status_code=409)

        hidden = await hidden_for_user(user)
        if platform in hidden:
            return HTMLResponse("Сервис недоступен", status_code=404)
        visible_mail = tuple(p for p in WORKSPACE_PROVIDERS if p.id not in hidden)
        credentials = await user_credentials.web_metadata_for_user(user_id=user.id)
        statuses = {status.platform: status for status in await connection_statuses(user.id)}
        # One card per connector: the P12 catalog decides which connectors exist
        # and supplies the display facts, the pre-P12 spec keeps the operator
        # wording and the interactive parts (buttons, manual key form).
        details = {
            card["platform_type"]: card
            for card in build_workspace_connectors(
                credentials=credentials,
                statuses=statuses,
                tenant_id=tenant_id,
                username=getattr(user, "username", None),
            )
        }
        try:
            workspace_rows, can_configure = await workspace_connections.list_for_actor(
                tenant_id=tenant_id,
                actor_id=user.id,
                **({"include_yandex_folder": True} if settings_dialog and platform == "yandex_disk" else {}),
            )
        except ConnectionDenied:
            workspace_rows, can_configure = [], False
        from app.web.deps import perms_can as _perms_can
        from app.web.settings_connections import load_calendar_connections_view as _load_calendar_view
        from app.web.settings_connections import load_slack_connections_view as _load_slack_view
        from app.web.settings_connections import read_yandex_calendar_discovery as _read_ycal_discovery
        from app.services.connections.provider_oauth import yandex_calendar_write_enabled
        from app.web.settings_connector_cards import (
            connector_readiness,
            expand_mail_cards,
            visible_connector_cards,
        )

        readiness = connector_readiness()
        can_use_yandex_oauth = can_configure and readiness["yandex_disk"]
        calendar_can_create = _perms_can(request, "plannertask", "create")
        calendar_can_update = _perms_can(request, "plannertask", "update")
        calendar_can_delete = _perms_can(request, "plannertask", "delete")
        calendar_data = await _load_calendar_view(request, tenant_id, user)
        slack_transport_enabled = (
            getattr(getattr(request, "app", None), "state", None) is not None
            and getattr(request.app.state, "task_provider_transport", None) is not None
        )
        slack_rows = await _load_slack_view(
            tenant_id, user.id, workspace_rows, transport_enabled=slack_transport_enabled
        )
        context.update(
            workspace_connection_rows=workspace_rows,
            vk_history_workspace=tenant_id,
            vk_history_active=any(
                row.get("provider_id") == "vk" and row.get("auth_method") == "history_metadata" and row.get("is_active")
                for row in workspace_rows
            ),
            workspace_connection_write=can_configure,
            mailru_cloud_email=getattr(user, "email", None) or "",
            yandex_oauth_configured=can_use_yandex_oauth,
            disk_write_configured=can_use_yandex_oauth and write_configured(),
            google_calendar_oauth_configured=readiness["google_calendar"],
            calendar_can_create=calendar_can_create,
            calendar_can_update=calendar_can_update,
            calendar_can_delete=calendar_can_delete,
            calendar_connections=calendar_data["items"],
            calendar_selected_connection_id=calendar_data["selected_connection_id"],
            calendar_choice_required=calendar_data["choice_required"],
            yandex_calendar_discovery=_read_ycal_discovery(tenant_id, user.id),
            slack_connections=slack_rows,
            slack_transport_enabled=slack_transport_enabled,
            slack_oauth_configured=readiness["slack"],
            yandex_mail_oauth_configured=can_configure and readiness["yandex_mail"],
            mailru_mail_oauth_configured=can_configure and readiness["mailru_mail"],
            yandex_calendar_oauth_configured=readiness["yandex_calendar"],
            yandex_calendar_write_enabled=yandex_calendar_write_enabled(),
            workspace_providers=visible_mail,
            yandex_browse_csrf=(
                _yandex_browse_csrf(request)
                if can_configure
                or any(
                    row.get("provider_id") in {"yandex_disk", "mailru_cloud"} and row.get("is_active")
                    for row in workspace_rows
                )
                else ""
            ),
        )
        conn_module = _sys.modules.get("app.services.social.connections")
        connection_status_cls = getattr(conn_module, "ConnectionStatus", None) if conn_module else None
        connection_cards = []
        for spec in CONNECTIONS:
            if spec.platform in hidden or (spec.platform == "email" and not visible_mail):
                continue
            card_status = statuses.get(spec.platform)
            card_manual_kinds = SELF_SERVICE_KINDS.get(spec.platform, ())
            plan_allowed = True
            unavailable_reason = ""
            required_caps = connector_product_capabilities(spec.platform)
            if required_caps and (tenant is None or hasattr(tenant, "plan")):
                decision = decide(tenant, required_caps)
                if not decision.allowed:
                    plan_allowed = False
                    missing = ", ".join(item["capability"] for item in decision.denials)
                    reason_codes = ", ".join(sorted({item["reason"] for item in decision.denials}))
                    plan_name = getattr(tenant, "plan", "") or "текущем"
                    unavailable_reason = (
                        f"Недоступно на тарифе «{plan_name}»: отсутствует право {missing} ({reason_codes})."
                    )
                    if connection_status_cls is not None:
                        card_status = connection_status_cls(
                            platform=spec.platform,
                            state="unavailable",
                            label="Недоступно по тарифу",
                            detail=unavailable_reason,
                            needs_action=False,
                            can_connect=False,
                            operator_attention=True,
                        )
                    else:
                        card_status = _PlanStatus(
                            platform=spec.platform,
                            state="unavailable",
                            tone="bad",
                            label="Недоступно по тарифу",
                            detail=unavailable_reason,
                            needs_action=False,
                            can_connect=False,
                            is_configured=False,
                        )
                    card_manual_kinds = ()
            connection_cards.append(
                {
                    "platform": spec.platform,
                    "provider": PROVIDERS.get(spec.platform),
                    "title": spec.title,
                    "purpose": spec.purpose,
                    "is_oauth": spec.is_oauth,
                    "manual_hint": spec.manual_hint,
                    "status": card_status,
                    "plan_allowed": plan_allowed,
                    "unavailable_reason": unavailable_reason,
                    "required_capabilities": required_caps,
                    "manual_kinds": card_manual_kinds,
                    "provider_forms": visible_mail if spec.platform == "email" else (),
                    "rows": [
                        row
                        for row in credentials
                        if row.platform == spec.platform
                        and credential_matches_workspace(getattr(row, "meta", None), tenant_id)
                    ],
                    "details": details.get(spec.platform),
                }
            )
        catalog_cards = visible_connector_cards(
            expand_mail_cards(connection_cards, workspace_rows, can_configure),
            readiness=readiness,
            superuser=getattr(user, "is_superuser", False) is True,
            workspace_rows=workspace_rows,
            calendars=calendar_data["items"],
            vk_state=getattr(statuses.get("vk"), "state", ""),
        )

        if (not platform or (settings_dialog and platform == "google_drive")) and "google_drive" not in hidden:
            from app.web.settings_connector_cards import drive_settings_card

            if can_configure and _perms_can(request, "source", "create"):
                drive_card = await drive_settings_card(request, tenant_id, user, readiness.get("google_drive", False))
                if drive_card:
                    catalog_cards.append(drive_card)

        # Gmail API is a dedicated credential. Never mix its status into the
        # existing IMAP state or source routes that identify the IMAP method.
        gmail_card = next((item for item in catalog_cards if item.get("card_key") == "gmail"), None)
        if gmail_card and can_configure and (not platform or settings_dialog and platform == "gmail"):
            from app.integrations.email.gmail_connection import METHOD as GMAIL_METHOD
            from app.integrations.email.gmail_connection import PROVIDER_ID as GMAIL_PROVIDER

            gmail_row = next(
                (
                    row
                    for row in workspace_rows
                    if row.get("provider_id") == GMAIL_PROVIDER
                    and row.get("auth_method") == GMAIL_METHOD
                    and row["is_active"]
                ),
                None,
            )
            gmail_card.update(
                gmail_oauth_offer=gmail_card["plan_allowed"] and readiness["gmail"],
                gmail_oauth_account=gmail_row.get("account_login", "") if gmail_row else "",
                gmail_oauth_state=gmail_row.get("state", "") if gmail_row else "",
                gmail_oauth_tenant=tenant_id,
                gmail_oauth_actor=user.id,
            )
        # A Sources dialog requests just one card. Keep the same workspace,
        # plan, credential metadata and CSRF decisions as the full page.
        if platform:
            # The original Sources dialog selects the whole email platform.
            choices = connection_cards if platform == "email" else catalog_cards
            card = next((item for item in choices if item.get("card_key", item["platform"]) == platform), None)
            if not card or (not readiness.get(platform, True) and not (settings_dialog and card["management_only"])):
                return HTMLResponse("Сервис недоступен", status_code=404)
            if platform == "email":
                # The legacy aggregate must not restore a hidden provider via its password fallback.
                card["provider_forms"] = tuple(p for p in card["provider_forms"] if readiness.get(p.id, True))
                context["workspace_connection_rows"] = [
                    row for row in workspace_rows if readiness.get(row.get("provider_id"), True)
                ]
            elif "mail_accounts" in card:
                context["workspace_connection_rows"] = card["mail_accounts"]
            if (
                settings_dialog
                and platform == "gmail"
                and (card.get("gmail_oauth_offer") or card.get("gmail_oauth_state"))
            ):
                from app.admin.csrf import issue_token

                card["gmail_oauth_csrf"] = issue_token(request)
            if settings_dialog and platform == "vk":
                from app.admin.csrf import issue_token

                card["vk_disconnect_csrf"] = issue_token(request)
                # Product entitlements gate use and login, never personal revocation.
                card["vk_personal_access"] = getattr(statuses.get("vk"), "state", "") in {
                    "connected",
                    "renewable",
                    "renewal_unverified",
                    "reauth",
                }
            if settings_dialog and platform == "yandex_disk" and can_configure:
                from app.models.managers.workspace_connection_manager import yandex_service_revision

                context["yandex_service_revision"] = yandex_service_revision(
                    row["id"]
                    for row in workspace_rows
                    if row.get("is_active") and row.get("provider_id") == "yandex_disk"
                )
                if (
                    can_use_yandex_oauth
                    and card["plan_allowed"]
                    and _perms_can(request, "source", "view")
                    and any(
                        row.get("provider_id") == "yandex_disk"
                        and row.get("state") == "verified"
                        and row.get("is_active")
                        for row in workspace_rows
                    )
                ):
                    from app.services.file_workspace.yandex_picker import yandex_picker_sources

                    try:
                        context["yandex_picker_sources"] = await yandex_picker_sources(
                            tenant_id=tenant_id, actor_id=user.id
                        )
                    except ConnectionDenied:
                        # Management and revocation remain available without file access.
                        context["yandex_picker_sources"] = []
            if card["plan_allowed"] and platform == "telegram":
                from .telegram_login import telegram_login_begin

                return await telegram_login_begin(request)
            if card["plan_allowed"] and platform == "onec":
                from .onec import connection_page

                return await connection_page(request, source_can_write=can_configure)
            from app.web.source_connect import calendar_state, slack_state, vk_state, workspace_state

            service_state = "unavailable"
            if card["plan_allowed"] and not card.get("management_only"):
                if platform == "vk":
                    service_state = vk_state(card["status"])
                    if (
                        settings_dialog
                        and card["status"].state == "renewal_unverified"
                        and service_state == "connected"
                    ):
                        service_state = "saved"
                elif platform in ("google_calendar", "yandex_calendar"):
                    service_state = calendar_state(
                        platform,
                        workspace_rows,
                        calendar_can_create,
                        oauth_configured=readiness[platform],
                    )
                elif platform == "slack":
                    service_state = slack_state(
                        slack_rows,
                        can_configure,
                        transport_enabled=slack_transport_enabled,
                        oauth_configured=readiness["slack"],
                    )
                elif not settings_dialog or card["platform"] in {"email", "yandex_disk", "mailru_cloud", "max"}:
                    if platform == "gmail":
                        if (
                            settings_dialog
                            and card.get("gmail_oauth_state") == "verified"
                            and card.get("gmail_oauth_account")
                        ):
                            service_state = "connected"
                        elif settings_dialog and card.get("gmail_oauth_state") == "reauth":
                            service_state = "renew"
                        elif settings_dialog and card.get("gmail_oauth_offer"):
                            service_state = "add"
                        else:
                            service_state = "unavailable"
                    else:
                        service_state = workspace_state(platform, context["workspace_connection_rows"], can_configure)
            if platform == "google_drive":
                from app.admin.csrf import issue_token

                card["drive_csrf"] = issue_token(request)
                service_state = card["drive_state"]
            if platform in {"yandex_calendar", "google_calendar"} and calendar_can_delete:
                from app.services.calendar.service import calendar_revision

                context[f"{platform}_revision"] = calendar_revision(
                    tenant_id, user.id, (r["id"] for r in calendar_data["items"] if r["provider"] == platform), platform
                )
            if platform in {"yandex_calendar", "google_calendar"} and calendar_can_create and card["plan_allowed"]:
                picker = _calendar_picker_context(request, tenant_id, user.id, platform)
                if picker:
                    context["calendar_picker"] = picker
            response = render(
                request,
                "web/_source_connect_card.html",
                card=card,
                settings_dialog=settings_dialog,
                historical_mail_keys=(
                    next((item["rows"] for item in connection_cards if item["platform"] == "email"), ())
                    if settings_dialog and card["plan_allowed"] and platform == "custom_mail"
                    else ()
                ),
                source_connect=platform,
                service_state=service_state,
                **context,
            )
            response.headers["Cache-Control"] = "private, no-store"
            return response
        onec_card = next((item for item in catalog_cards if item["platform"] == "onec"), None)
        if onec_card and onec_card["plan_allowed"]:
            from app.web.settings_connector_cards import onec_tile_state

            onec_card["tile_state"] = await onec_tile_state(
                tenant_id=tenant_id,
                actor_id=user.id,
                rows=workspace_rows,
                can_view=_perms_can(request, "source", "view"),
                can_write=can_configure,
            )
        context["connections"] = catalog_cards

    response = render(request, "web/settings.html", section="settings", **context)
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _workspace_tariff(tenant: Tenant, perms: Any) -> dict[str, Any]:
    """Use the validated assignment for the current tier, even if its mirror is stale."""
    from app.services.tenancy.resolver import resolved_daily_cost_limit
    from app.services.tenancy.service_plan_policy import ServicePlanPolicyError

    try:
        limits = tenant.plan_limits()
        usage = await _plan_usage(tenant, perms)
        daily_budget = resolved_daily_cost_limit(tenant)
    except ServicePlanPolicyError:
        # A missing/expired workspace policy must not hide personal balances.
        return {"workspace_plan": None}
    current = tenant.service_plan.plan_code if settings.USER_SERVICE_PLANS_ENABLED else tenant.plan
    return {
        "workspace_plan": current,
        "plans": list(Tenant.PLANS),
        "plan_labels": {**_plan_labels(), current: limits["label"]},
        "plan_rows": _plan_table({current: limits}),
        "plan_usage": usage,
        "workspace_budget": daily_budget or None,
    }


async def _plan_usage(tenant: Any, perms: Any) -> dict[str, str]:
    """Manager-only quota projections; resource counts additionally require VIEW."""
    from app.models.analysis.agent_scenario import AgentScenario
    from app.models.collection.source import Source
    from app.models.managers.tenant_manager import TenantChannelManager, TenantUserManager
    from app.services.tenancy.limits import enabled_schedule_count

    counts = {}
    for key, model, model_name in (
        ("max_sources", Source, "source"),
        ("max_scenarios", AgentScenario, "agentscenario"),
    ):
        if perms.can(model_name, "view"):
            query = model.objects.filter(tenant_id=tenant.id)
            if model is Source:
                query = query.filter(Source.in_directory())
            counts[key] = await query.count()
    if perms.can("agenttask", "view") and perms.can("plannertask", "view"):
        counts["max_tasks"] = await enabled_schedule_count(tenant.id)
    # Workspace capability includes team and delivery administration, not global rights.
    counts["max_channels"] = await TenantChannelManager().filter(tenant_id=tenant.id).count()
    counts["max_team_members"] = len(
        [m for m in await TenantUserManager().web_memberships_for_tenant(tenant.id) if m.user_id is not None]
    )
    usage = {}
    for key, used in counts.items():
        limit = tenant.effective_limits().get(key)
        if limit is None:
            usage[key] = f"{used} · без ограничения"
        else:
            usage[key] = f"{used}/{int(limit)}" + (" · превышен" if used > limit else "")
    return usage


@router.post("/workspace")
async def workspace_update(
    request: Request,
    name: str = Form(...),
    timezone: str = Form(...),
    daily_cost_limit: str = Form(...),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
):
    """Rename the current workspace and set its schedule timezone and cost cap."""
    tenant_id = action_tenant_id(request, tenant_id)

    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(f"{BACK}?tab=workspace", status_code=302)

    from app.models.managers.tenant_manager import tenants

    # `action_tenant_id` is what makes this safe for a superuser: it resolves the
    # workspace the form was rendered for, not the one in the session.
    if await tenants.get(id=tenant_id) is None:
        add_flash(request, "error", "Пространство не найдено")
        return RedirectResponse(f"{BACK}?tab=workspace", status_code=302)

    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        add_flash(request, "error", f"Неизвестная таймзона: {timezone}")
        return RedirectResponse(f"{BACK}?tab=workspace", status_code=302)

    try:
        limit = float(daily_cost_limit)
    except ValueError:
        add_flash(request, "error", "Лимит должен быть числом")
        return RedirectResponse(f"{BACK}?tab=workspace", status_code=302)
    if limit < 0:
        add_flash(request, "error", "Лимит не может быть отрицательным")
        return RedirectResponse(f"{BACK}?tab=workspace", status_code=302)

    await tenants.update_by_id(
        tenant_id,
        name=name.strip()[:100],
        timezone=timezone,
        daily_cost_limit=limit,
    )
    add_flash(request, "success", "Настройки пространства сохранены")
    return RedirectResponse(f"{BACK}?tab=workspace", status_code=302)


@router.post("/agent")
async def agent_settings_update(
    request: Request,
    agent_model_id: str = Form(""),
    agent_max_tokens: str = Form(""),
    agent_reasoning_effort: str = Form(""),
    agent_temperature: str = Form(""),
    agent_system_prompt: str = Form(""),
    parameters_only: str = Form(""),
    conversation: str = Form(""),
    embedded: str = Form(""),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
):
    """Update agent chat settings for this workspace."""
    target = BACK + "?tab=models"
    if parameters_only == "yes":
        from .chat import chat_return_target

        target = chat_return_target(conversation, embedded)
    tenant_id = action_tenant_id(request, tenant_id)

    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(target, status_code=302)

    from app.models.managers.tenant_manager import tenants

    if await tenants.get(id=tenant_id) is None:
        add_flash(request, "error", "Пространство не найдено")
        return RedirectResponse(target, status_code=302)

    # Parse and validate numeric fields
    max_tokens = None
    if agent_max_tokens.strip():
        try:
            max_tokens = int(agent_max_tokens)
            if max_tokens < 64 or max_tokens > 8192:
                add_flash(request, "error", "Max tokens должно быть от 64 до 8192")
                return RedirectResponse(target, status_code=302)
        except ValueError:
            add_flash(request, "error", "Max tokens должно быть числом")
            return RedirectResponse(target, status_code=302)

    temperature = None
    if agent_temperature.strip():
        try:
            temperature = float(agent_temperature)
            if not math.isfinite(temperature) or temperature < 0 or temperature > 2:
                add_flash(request, "error", "Temperature должно быть от 0 до 2")
                return RedirectResponse(target, status_code=302)
        except ValueError:
            add_flash(request, "error", "Temperature должно быть числом")
            return RedirectResponse(target, status_code=302)

    prompt = agent_system_prompt.strip() or None
    if parameters_only == "yes":
        await tenants.update_by_id(
            tenant_id, agent_max_tokens=max_tokens, agent_temperature=temperature, agent_system_prompt=prompt
        )
        add_flash(request, "success", "Параметры чата сохранены")
        return RedirectResponse(target, status_code=303)

    try:
        selected_id = int(agent_model_id) if agent_model_id.strip() else None
        from app.services.ai.personal_catalog import validate_chat_model

        selected = await validate_chat_model(
            user_id=request.state.web_user.id, tenant_id=tenant_id, model_id=selected_id
        )
        from app.services.ai.chat_reasoning import supported_efforts

        effort = agent_reasoning_effort.strip()
        if effort and effort not in supported_efforts(selected):
            raise ValueError("Unsupported reasoning effort")
    except (ValueError, PermissionError):
        add_flash(request, "error", "Модель недоступна для пользователя или пространства")
        return RedirectResponse(target, status_code=302)
    await tenants.update_by_id(
        tenant_id,
        agent_model_id=selected.id if selected is not None else None,
        **(
            {"agent_reasoning_effort": effort or None}
            if effort or selected_id != getattr(getattr(request.state, "tenant", None), "agent_model_id", None)
            else {}
        ),
        agent_max_tokens=max_tokens,
        agent_temperature=temperature,
        agent_system_prompt=prompt,
    )
    add_flash(request, "success", "Настройки агента сохранены")
    # A save without a response body ends the request with an empty document
    # (HTTP `null`): the operator sees no confirmation and cannot tell whether
    # the click landed. Every other settings write redirects back to its tab,
    # where the flash is rendered; this one used to just stop.
    return RedirectResponse(target, status_code=302)


@router.post("/agent/model-probe")
async def agent_model_probe(
    request: Request,
    agent_model_id: str = Form(""),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
    probe_mode: str = Form("local"),
    consent: str = Form(""),
):
    """Run the shared local check or explicitly consented bounded provider test."""
    tenant_id = action_tenant_id(request, tenant_id)
    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(BACK, status_code=302)

    from app.models.managers.tenant_manager import tenants
    from app.services.ai.personal_catalog import chat_model_options, validate_chat_model

    if await tenants.get(id=tenant_id) is None:
        add_flash(request, "error", "Пространство не найдено")
        return RedirectResponse(BACK, status_code=302)

    model_id = None
    if agent_model_id.strip():
        try:
            model_id = int(agent_model_id)
            await validate_chat_model(
                user_id=request.state.web_user.id, tenant_id=tenant_id, model_id=int(agent_model_id)
            )
        except (ValueError, PermissionError):
            add_flash(request, "error", "Выбранная модель недоступна")
            return RedirectResponse(BACK + "?tab=models", status_code=302)

    else:
        options = await chat_model_options(user_id=request.state.web_user.id, tenant_id=tenant_id)
        effective = next((option for option in options if option["is_effective_default"]), None)
        model_id = effective["id"] if effective else None
    if model_id is None:
        request.session["settings_model_probe_result"] = {
            "model_id": None,
            "model_name": None,
            "owner_user_id": request.state.web_user.id,
            "mode": probe_mode,
            "ok": False,
            "text": "Для теста выберите модель, доступную этому пространству.",
            "limit_hint": None,
        }
        return RedirectResponse(f"{BACK}?tab=models", status_code=303)
    from .settings_llm import _run_probe

    response = await _run_probe(
        request,
        model_id=str(model_id),
        mode=probe_mode,
        tenant_id=tenant_id,
        consent=consent,
    )
    if isinstance(response, RedirectResponse):
        response.headers["Location"] = f"{BACK}?tab=models"
    return response


@router.post("/credentials")
async def credential_store(
    request: Request,
    kind: str = Form(...),
    secret: str = Form(...),
    label: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    """Store one of the caller's own personal secrets.

    Only the VK manual fallback is accepted; Telegram uses bounded connector-account login. A row here is keyed
    by `users.id`, so a user
    writes only their own vault and needs no right to do it. What *does* need a
    right is using someone else's — that is `owner.py::resolve_source_owner`.

    `kind` arrives as `platform::kind` from a single `<select>`: a platform with
    two secret kinds (telegram today) cannot be expressed as a flat list, and
    two coupled selects would have to be kept in sync in the browser.
    """
    user = getattr(request.state, "web_user", None)
    user_id = getattr(user, "id", None)
    if not _personal_access(request):
        add_flash(request, "error", "Только для вошедшего пользователя")
        return RedirectResponse(BACK, status_code=302)

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(BACK, status_code=302)

    platform, _, kind = kind.partition("::")
    norm_platform = platform.strip().lower()
    kinds = dict(SELF_SERVICE_KINDS.get(norm_platform, ()))
    if not kind or kind not in kinds:
        # An unknown kind is refused rather than stored: the vault is also the
        # fallback for `bot_token` / `app_id`, and this form must not become a
        # second way to write deployment config.
        add_flash(request, "error", f"Ключ '{kind}' нельзя задать из интерфейса")
        return RedirectResponse(BACK, status_code=302)

    tenant = getattr(request.state, "tenant", None)
    if hasattr(request.state, "tenant") and (tenant is None or hasattr(tenant, "plan")):
        from app.integrations.catalog.task_capabilities import connector_product_capabilities
        from app.services.tenancy.entitlements import decide

        required_caps = connector_product_capabilities(norm_platform)
        if required_caps:
            decision = decide(tenant, required_caps)
            if not decision.allowed:
                missing = ", ".join(item["capability"] for item in decision.denials)
                plan_label = getattr(tenant, "plan", None) or "текущем"
                add_flash(
                    request,
                    "error",
                    f"Подключение {norm_platform} недоступно на тарифе «{plan_label}» (требуется {missing}).",
                )
                return RedirectResponse(f"{BACK}?tab=connections", status_code=302)

    if not secret.strip():
        add_flash(request, "error", "Значение не может быть пустым")
        return RedirectResponse(BACK, status_code=302)

    from app.models.managers.user_credential_manager import user_credentials

    if norm_platform in await hidden_for_user(user):
        return HTMLResponse("Сервис недоступен", status_code=403)
    await user_credentials.store(
        user_id=user_id,
        platform=norm_platform,
        kind=kind,
        secret=secret.strip(),
        label=label.strip()[:100] or kinds[kind],
    )
    add_flash(request, "success", f"Сохранено: {kinds[kind]}")
    return RedirectResponse(f"{BACK}?tab=connections", status_code=302)


@router.post("/credentials/{credential_id}/disable")
async def credential_disable(
    request: Request,
    credential_id: int,
    token: str = Form("", alias="_csrf"),
):
    """Deactivate one of the caller's own rows; the row is kept for audit."""
    user = getattr(request.state, "web_user", None)
    user_id = getattr(user, "id", None)

    if not _personal_access(request):
        add_flash(request, "error", "Только для вошедшего пользователя")
        return RedirectResponse(BACK, status_code=302)

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(BACK, status_code=302)

    from app.models.managers.user_credential_manager import user_credentials

    # `id` and `user_id` in one predicate: possession of the row id must not be
    # enough to edit a row that belongs to somebody else.
    row = await user_credentials.get(id=credential_id, user_id=user_id)
    if row is None:
        add_flash(request, "error", "Ключ не найден")
        return RedirectResponse(BACK, status_code=302)

    if row.platform in await hidden_for_user(user):
        return HTMLResponse("Сервис недоступен", status_code=403)
    await user_credentials.update_by_id(row.id, is_active=False)
    add_flash(request, "success", "Личный ключ отключён")
    return RedirectResponse(f"{BACK}?tab=connections", status_code=302)


@router.post("/members/{membership_id}/role")
async def membership_role(
    request: Request,
    membership_id: int,
    role: str = Form(...),
    token: str = Form("", alias="_csrf"),
):
    """Change a member's workspace role.

    The caller must belong to this workspace and cannot edit their own role.
    When editing another member, the last owner cannot be demoted — a
    workspace with no owner has nobody who may manage it at all, so it would
    be unreachable rather than merely restricted.
    """
    from app.models import WorkspaceRole as Role

    tenant_id = request.state.tenant_id

    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(BACK, status_code=302)

    from app.models.managers.tenant_manager import tenant_users

    # Scoped by `tenant_id`: knowing a row id from another workspace changes nothing.
    membership = await tenant_users.get(id=membership_id, tenant_id=tenant_id)
    if membership is None:
        add_flash(request, "error", "Участник не найден")
        return RedirectResponse(f"{BACK}?tab=team", status_code=302)

    if membership.user_id == request.state.web_user.id:
        add_flash(request, "error", "Нельзя менять собственную роль в пространстве")
        return RedirectResponse(f"{BACK}?tab=team", status_code=302)

    level = member_roles.resolve(role)
    if level is None:
        add_flash(request, "error", f"Неизвестная роль: {role}")
        return RedirectResponse(f"{BACK}?tab=team", status_code=302)
    new_role = level.key

    r = await Role.objects.filter(codename=level.codename).first()
    if r is None:
        add_flash(request, "error", "Роль не настроена — обратитесь к оператору")
        return RedirectResponse(f"{BACK}?tab=team", status_code=302)
    new_role_id = r.id

    changed = await tenant_users.change_member_role(
        tenant_id=tenant_id, membership_id=membership.id, role_id=new_role_id
    )
    if not changed:
        add_flash(request, "error", "Недостаточно прав или нельзя снять последнего владельца")
        return RedirectResponse(f"{BACK}?tab=team", status_code=302)
    if membership.user_id is not None:
        from sqlalchemy import delete as sa_delete
        from sqlalchemy import update as sa_update

        from app.core.database import async_session_maker
        from app.models.planner import TaskParticipant

        grants = member_roles.COLLABORATOR_ROLE_GRANTS.get(level.codename)
        async with async_session_maker() as db, db.begin():
            if grants is None:
                await db.execute(
                    sa_delete(TaskParticipant).where(
                        TaskParticipant.tenant_id == tenant_id,
                        TaskParticipant.user_id == membership.user_id,
                        TaskParticipant.role == "collaborator",
                    )
                )
            else:
                await db.execute(
                    sa_update(TaskParticipant)
                    .where(
                        TaskParticipant.tenant_id == tenant_id,
                        TaskParticipant.user_id == membership.user_id,
                        TaskParticipant.role == "collaborator",
                    )
                    .values(can_run=grants[0], can_edit_queries=grants[1])
                )
    add_flash(request, "success", f"Роль изменена на «{ROLE_LABELS[new_role]}»")
    return RedirectResponse(f"{BACK}?tab=team", status_code=302)


@router.post("/members/{membership_id}/ai")
async def membership_ai_access(
    request: Request, membership_id: int, enabled: str = Form(""), token: str = Form("", alias="_csrf")
):
    tenant_id = request.state.tenant_id
    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        return HTMLResponse("Сессия истекла", status_code=403)
    from app.models.managers.tenant_manager import tenant_users

    changed = await tenant_users.set_ai_access(tenant_id=tenant_id, membership_id=membership_id, enabled=enabled == "1")
    add_flash(
        request, "success" if changed else "error", "Доступ к AI изменён" if changed else "Изменение доступа запрещено"
    )
    return RedirectResponse(f"{BACK}?tab=team", status_code=302)


@router.post("/members/{membership_id}/disable")
async def membership_disable(request: Request, membership_id: int, token: str = Form("", alias="_csrf")):
    """Disable web access, retaining the membership and its audit identity."""
    tenant_id = request.state.tenant_id
    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(f"{BACK}?tab=team", status_code=302)
    from app.models.managers.tenant_manager import tenant_users

    changed = await tenant_users.disable_web_member(tenant_id=tenant_id, membership_id=membership_id)
    add_flash(
        request,
        "success" if changed else "error",
        "Доступ участника отключён" if changed else "Участник не найден или защищён как владелец",
    )
    return RedirectResponse(f"{BACK}?tab=team", status_code=302)


_ISSUED_INVITE_KEY = "_issued_invite"


def _pop_issued_invite(request: Request) -> dict[str, Any] | None:
    """The invite issued by the previous POST, shown exactly once."""
    issued = request.session.pop(_ISSUED_INVITE_KEY, None)
    if not isinstance(issued, dict) or not isinstance(issued.get("code"), str):
        return None
    if issued.get("tenant_id") != request.state.tenant_id:
        return None
    link = f"{str(request.base_url).rstrip('/')}/invite?code={issued['code']}"
    return {**issued, "link": link, "qr_svg": invite_qr_svg(link)}


def invite_qr_svg(link: str) -> str | None:
    """Inline SVG QR code for the invite link, or None when `segno` is missing."""
    try:
        import segno
    except ImportError:  # optional: the link and the code still work without it
        return None
    return segno.make(link, error="m").svg_inline(scale=4, border=2, dark="#0f172a", light="#ffffff")


async def _open_invites(request: Request, tenant_id: int | None, visible_tabs: tuple[str, ...]) -> list[dict]:
    """Redeemable invites for the team tab — only for someone who manages the workspace."""
    from app.models import WorkspaceRole as Role
    from app.models.managers.tenant_manager import TenantInviteManager

    perms = getattr(request.state, "web_perms", None)
    if tenant_id is None or perms is None or not perms.can_manage_workspace(tenant_id):
        return []
    rows = await TenantInviteManager().open_for_tenant(tenant_id)
    if not rows:
        return []
    by_codename = {level.codename: level for level in member_roles.MEMBER_ROLES}
    labels: dict[int, str] = {}
    for role in await Role.objects.filter(id__in=list({r.role_id for r in rows if r.role_id is not None})):
        codename = getattr(role.codename, "name", role.codename)
        if not isinstance(codename, str):
            codename = str(codename) if codename is not None else ""
        level = by_codename.get(codename)
        labels[role.id] = level.label if level is not None else str(codename)
    return [
        {
            "id": row.id,
            "role": labels.get(row.role_id, "Владелец" if row.role_id is None else "—"),
            "created": row.created_at.strftime("%d.%m.%Y %H:%M") if row.created_at else "—",
            "expires": row.expires_at.strftime("%d.%m.%Y %H:%M UTC") if row.expires_at else "бессрочно",
            "uses": f"{row.used_count} из {row.max_uses}",
        }
        for row in rows
    ]


@router.get("/invites")
async def invite_dialog(request: Request):
    """Load only the permitted workspace's invitation UI, on explicit demand."""
    tenant_id = request.state.tenant_id
    perms = getattr(request.state, "web_perms", None)
    if perms is None or not perms.can_manage_workspace(tenant_id):
        return HTMLResponse("Недостаточно прав", status_code=403)
    response = render(
        request,
        "web/_invite_dialog.html",
        invite_roles=tuple(level for level in member_roles.INVITABLE if perms.can_manage_member("viewer", level.key)),
        invite_default=member_roles.DEFAULT_INVITE_KEY,
        invite_days=INVITE_DAYS,
        issued_invite=_pop_issued_invite(request),
        open_invites=await _open_invites(request, tenant_id, ("team",)),
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/invites/{invite_id}/revoke")
async def invite_revoke(request: Request, invite_id: int, token: str = Form("", alias="_csrf")):
    """Revoke one open invite of this workspace; its code stops working at once."""
    from app.models.managers.tenant_manager import TenantInviteManager

    tenant_id = request.state.tenant_id
    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(f"{BACK}?tab=team&invite_dialog=1", status_code=302)
    if await TenantInviteManager().revoke(tenant_id=tenant_id, invite_id=invite_id):
        add_flash(request, "success", "Приглашение отозвано")
    else:
        add_flash(request, "error", "Приглашение не найдено или уже недействительно")
    return RedirectResponse(f"{BACK}?tab=team&invite_dialog=1", status_code=302)


@router.post("/invites")
async def invite_issue(
    request: Request,
    role: str = Form(member_roles.DEFAULT_INVITE_KEY),
    days: int = Form(7),
    token: str = Form("", alias="_csrf"),
):
    """Issue a single-use invite link for this workspace with a chosen access level.

    Only someone who manages this workspace may invite; the owner level is not
    invitable (promote an existing member on this tab instead). The plaintext
    code exists only in this response cycle — the database keeps its hash.
    """
    from datetime import datetime, timedelta, timezone

    from app.models.managers.tenant_manager import TenantInviteManager

    tenant_id = request.state.tenant_id
    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(f"{BACK}?tab=team&invite_dialog=1", status_code=302)
    level = member_roles.resolve(role, invitable_only=True)
    if level is None or days not in INVITE_DAYS:
        add_flash(request, "error", "Выберите уровень доступа и срок действия из списка")
        return RedirectResponse(f"{BACK}?tab=team&invite_dialog=1", status_code=302)

    perms = request.state.web_perms
    if not perms.is_owner and level.key == "admin":
        return HTMLResponse("Назначать администратора может только владелец", status_code=403)
    expires_at = datetime.now(timezone.utc) + timedelta(days=days)
    invite, code = await TenantInviteManager().issue(
        tenant_id=tenant_id, role=level.codename, max_uses=1, expires_at=expires_at
    )
    if invite is None or invite.role_id is None:
        add_flash(request, "error", "Роль не настроена — обратитесь к оператору")
        return RedirectResponse(f"{BACK}?tab=team&invite_dialog=1", status_code=302)
    request.session[_ISSUED_INVITE_KEY] = {
        "code": code,
        "tenant_id": tenant_id,
        "role": level.label,
        "expires": expires_at.strftime("%d.%m.%Y %H:%M UTC"),
    }
    return RedirectResponse(f"{BACK}?tab=team&invite_dialog=1", status_code=302)


@router.post("/plan")
async def plan_update(
    request: Request,
    plan: str = Form(...),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
    policy_version: int | None = Form(default=None),
):
    """Platform-curated account assignment, never a workspace-role purchase.

    Enabled mode resolves sponsorship from the session's workspace, requires an
    explicit policy revision and updates every sponsored workspace's mirror.
    Posted tenant/holder identities grant no authority. No payment is initiated.
    """
    back = f"{BACK}?tab=tariff#workspace-limits"

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    user = getattr(request.state, "web_user", None)
    if user is None or not user.is_superuser:
        add_flash(request, "error", "Менять тариф может только оператор платформы")
        return RedirectResponse(back, status_code=302)

    from app.models.managers.tenant_manager import tenants
    from app.services.tenancy.limits import plan_overage

    target_id = action_tenant_id(request, tenant_id) or request.state.tenant_id
    tenant = await tenants.get(id=target_id)
    if tenant is None:
        add_flash(request, "error", "Пространство не найдено")
        return RedirectResponse(back, status_code=302)

    requested = (plan or "").strip().lower()
    if requested not in Tenant.PLAN_LIMITS:
        # Normalise rather than 422: the form posts a fixed set, but a
        # hand-written request must not be able to write a value the CHECK
        # constraint would reject at commit time.
        add_flash(request, "error", f"Неизвестный тариф: {plan}")
        return RedirectResponse(back, status_code=302)

    from app.core.config import settings
    from app.core.database import async_session_maker
    from app.models import User

    if settings.USER_SERVICE_PLANS_ENABLED:
        from app.services.tenancy.service_plan_management import assign_user_plan
        from app.services.tenancy.service_plan_policy import ServicePlanPolicyError

        if type(policy_version) is not int or policy_version <= 0:
            add_flash(request, "error", "Укажите утверждённую версию политики тарифа")
            return RedirectResponse(back, status_code=302)
        try:
            async with async_session_maker() as session, session.begin():
                # The service locks/rechecks the operator and holder together.
                if tenant.plan_holder_user_id is None:
                    raise ServicePlanPolicyError("missing_plan_holder")
                await assign_user_plan(
                    session,
                    actor_user_id=user.id,
                    user_id=tenant.plan_holder_user_id,
                    plan_code=requested,
                    policy_version=policy_version,
                    # Preserve fresh state under the lock, not a request-time cache.
                    preserve_state=True,
                )
        except (PermissionError, ServicePlanPolicyError, ValueError):
            add_flash(request, "error", "Назначение тарифа запрещено или политика не настроена")
            return RedirectResponse(back, status_code=302)
        add_flash(request, "success", "Тариф аккаунта обновлён во всех его пространствах")
        return RedirectResponse(back, status_code=302)

    fresh = await User.objects.prefetch_related("role").get(id=user.id, is_active=True)
    if fresh is None or not fresh.is_superuser:
        add_flash(request, "error", "Менять тариф может только оператор платформы")
        return RedirectResponse(back, status_code=302)
    if requested == tenant.plan:
        add_flash(request, "info", f"Тариф уже «{tenant.plan_label}»")
        return RedirectResponse(back, status_code=302)

    over = await plan_overage(tenant.id, requested)
    await tenants.update_by_id(tenant.id, plan=requested)

    label = Tenant.PLAN_LIMITS[requested]["label"]
    if over:
        add_flash(
            request,
            "warning",
            f"Тариф изменён на «{label}». Придётся сократить: {'; '.join(over)} — " f"до этого добавлять нельзя.",
        )
    else:
        add_flash(request, "success", f"Тариф изменён на «{label}»")
    return RedirectResponse(back, status_code=302)


@router.post("/channels/{channel_id}")
async def channel_update(
    request: Request,
    channel_id: int,
    is_digest_target: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    """Toggle whether a bound channel receives the daily digest."""
    back = f"{BACK}?tab=workspace#settings-digest-targets"
    tenant_id = request.state.tenant_id

    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    from app.models.managers.tenant_manager import TenantChannelManager

    channel = await TenantChannelManager().get(id=channel_id, tenant_id=tenant_id)
    if channel is None:
        add_flash(request, "error", "Канал не найден")
        return RedirectResponse(back, status_code=302)

    await TenantChannelManager().update_by_id(channel.id, is_digest_target=is_digest_target == "on")
    add_flash(request, "success", "Настройка канала сохранена")
    return RedirectResponse(back, status_code=302)


def _connection_form_id(raw: str | None) -> int | None:
    """An omitted field starts a new connection. Invalid renewal IDs must never do that."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not 1 <= len(raw) <= 10 or not raw.isascii() or not raw.isdecimal():
        raise ValueError
    connection_id = int(raw)
    if not 1 <= connection_id <= 2_147_483_647:
        raise ValueError
    return connection_id


@router.post("/workspace-connections")
async def workspace_connection_save(request: Request):
    """Catalog fields only; duplicate/unknown form keys fail closed, secrets never echoed."""
    from app.integrations.catalog import InvalidConnectorInput
    from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections

    form = await request.form()
    csrf_token = form.get("_csrf", "")
    if not isinstance(csrf_token, str) or not _personal_access(request) or not ensure_csrf(request, csrf_token):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    # Never trust a posted workspace id (including a platform superuser's request).
    tenant_id = request.state.tenant_id
    allowed = {"_csrf", "provider_id", "method", "label", "connection_id", "account_login", "app_password"}
    try:
        if set(form) - allowed or any(len(form.getlist(key)) != 1 for key in form):
            raise InvalidConnectorInput("unknown_field")
        connection_id = _connection_form_id(form.get("connection_id"))
        await workspace_connections.save(
            tenant_id=tenant_id,
            actor_id=request.state.web_user.id,
            provider_id=form.get("provider_id", ""),
            method=form.get("method", ""),
            label=form.get("label", ""),
            connection_id=connection_id,
            values={key: form[key] for key in ("account_login", "app_password") if key in form},
        )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    except (InvalidConnectorInput, ValueError, TypeError):
        add_flash(
            request,
            "error",
            "Проверьте поля формы. Этот ящик, возможно, уже добавлен: измените существующее подключение.",
        )
    else:
        add_flash(request, "success", "Подключение сохранено. Доступ ещё не проверен; отправка писем выключена.")
    return RedirectResponse(f"{BACK}?tab=connections#conn-ws-email", status_code=303)


@router.post("/vk-history/{operation}")
async def vk_history_action(request: Request, operation: str):
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.communications.vk_history import VKHistoryUnavailable
    from app.services.communications.vk_personal import disable_history, enable_history

    if operation not in {"enable", "disable"}:
        raise HTTPException(404)
    form = await request.form()
    tenant_id = getattr(request.state, "tenant_id", None)
    if set(form) != {"tenant_id", "_csrf"} or len(form.multi_items()) != 2:
        raise HTTPException(400)
    if (
        not _personal_access(request)
        or type(tenant_id) is not int
        or form["tenant_id"] != str(tenant_id)
        or not isinstance(form["_csrf"], str)
        or not ensure_csrf(request, form["_csrf"])
    ):
        raise HTTPException(403)
    actor_id = request.state.web_user.id
    try:
        if operation == "disable":
            await disable_history(tenant_id, actor_id)
            add_flash(request, "success", "Чтение переписки VK отключено в этом пространстве.")
        else:
            await enable_history(tenant_id, actor_id)
            add_flash(request, "success", "Чтение метаданных переписки VK подключено в этом пространстве.")
    except ConnectionDenied:
        raise HTTPException(403) from None
    except VKHistoryUnavailable as exc:
        reason = str(exc)
        if reason == "vk_history_actor_unavailable":
            raise HTTPException(403) from None
        if reason.startswith("vk_history_denied_5_") or reason in {"vk_history_reauth", "vk_history_identity"}:
            message = "Войдите заново через VK ID и повторите проверку переписки."
        elif reason.startswith("vk_history_denied_"):
            message = "VK отклонил доступ. Проверьте права приложения на messages.getHistory и messages.getConversations, затем войдите заново через VK ID."
        elif reason == "vk_history_schema":
            message = "Для чтения переписки VK требуется обновление базы данных. Обратитесь к администратору."
        elif reason in {"vk_history_plan", "vk_history_restricted"}:
            message = "Чтение переписки недоступно для этого подключения. Обратитесь к администратору."
        else:
            message = "Не удалось проверить доступ к переписке VK. Повторите позже."
        add_flash(request, "error", message)
    return RedirectResponse(f"{BACK}?tab=connections#conn-ws-vk", status_code=303)


@router.post("/workspace-connections/{connection_id}/{operation}")
async def workspace_connection_action(request: Request, connection_id: int, operation: str):
    from app.integrations.catalog import WORKSPACE_PROVIDER_IDS
    from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections

    form = await request.form()
    csrf_token = form.get("_csrf", "")
    if not isinstance(csrf_token, str) or not _personal_access(request) or not ensure_csrf(request, csrf_token):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    if set(form) != {"_csrf"} or len(form.getlist("_csrf")) != 1:
        return HTMLResponse("Некорректная форма", status_code=400)
    if operation not in ("check", "disable"):
        return HTMLResponse("Действие не найдено", status_code=404)
    try:
        arguments = dict(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            connection_id=connection_id,
            allowed_provider_ids=WORKSPACE_PROVIDER_IDS,
        )
        if operation == "check":
            result = await workspace_connections.verify(**arguments)
            add_flash(
                request,
                "success" if result["state"] == "verified" else "error",
                result["state_label"] + ". " + result["check_detail"],
            )
        else:
            await workspace_connections.disable(**arguments)
            add_flash(
                request,
                "success",
                "Подключение отключено, локальный пароль удалён. Для отзыва доступа удалите пароль приложения у провайдера.",
            )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    return RedirectResponse(f"{BACK}?tab=connections#conn-ws-email", status_code=303)


_YANDEX_SETTINGS = f"{BACK}?tab=connections#conn-ws-yandex_disk"
_MAILRU_SETTINGS = f"{BACK}?tab=connections#conn-ws-mailru_cloud"
_MAILRU_FOLDER_TOO_LARGE = (
    "В этой папке слишком много файлов и подпапок для просмотра. "
    "Выберите другую папку или распределите её содержимое по подпапкам в Облаке Mail.ru."
)


def _yandex_oauth_redirect(url: str = _YANDEX_SETTINGS) -> RedirectResponse:
    return RedirectResponse(
        url, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    )


@router.post("/yandex-connections/oauth/start")
async def yandex_oauth_start(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.integrations.oauth.source_return import SOURCES, remember_source_return
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.yandex_oauth import YandexOAuthError, start_yandex_oauth

    try:
        form = await _cloud_form(request, max_fields=1)
    except ValueError:
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    token = form.get("_csrf")
    if not isinstance(token, str) or not _personal_access(request) or not _verify_yandex_browse_csrf(request, token):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    expected = {"_csrf"}
    if set(form) != expected:
        return HTMLResponse("Некорректная форма", status_code=400)
    try:
        url = await start_yandex_oauth(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            session_id=request.session[SESSION_ID_KEY],
        )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    except YandexOAuthError:
        add_flash(request, "error", "Вход через Яндекс пока не настроен.")
    else:
        if request.query_params.get("from_sources") == "1":
            remember_source_return(request, "yandex_disk", url)
        return _yandex_oauth_redirect(url)
    return _yandex_oauth_redirect(
        SOURCES + "yandex_disk" if request.query_params.get("from_sources") == "1" else _YANDEX_SETTINGS
    )


@router.get("/yandex-connections/oauth/callback")
async def yandex_oauth_callback(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.integrations.file_workspace.yandex_disk import MetadataError
    from app.integrations.oauth.source_return import SOURCES, consume_source_return
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.connections import FolderConnectionInputError
    from app.services.file_workspace.folder_permissions import FolderPolicyConflict, FolderPolicyInputError
    from app.services.file_workspace.folder_picker import PickerExpired
    from app.services.file_workspace.yandex_oauth import YandexOAuthError, complete_yandex_oauth

    session_id = request.session.get(SESSION_ID_KEY)
    states = request.query_params.getlist("state")
    codes = request.query_params.getlist("code")
    errors = request.query_params.getlist("error")
    if (
        not _personal_access(request)
        or not isinstance(session_id, str)
        or len(states) != 1
        or len(states[0]) > 128
        or (len(codes), len(errors)) not in {(1, 0), (0, 1)}
    ):
        add_flash(request, "error", "Сеанс подключения истёк. Начните подключение заново.")
        return _yandex_oauth_redirect()
    from_sources = consume_source_return(request, "yandex_disk", states[0])
    try:
        handle = await complete_yandex_oauth(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            session_id=session_id,
            state=states[0],
            code=codes[0] if codes else "",
            cancelled=errors == ["access_denied"],
        )
    except YandexOAuthError as exc:
        messages = {
            "cancelled": "Подключение отменено.",
            "invalid_state": "Сеанс подключения истёк. Начните подключение заново.",
            "invalid_code": "Яндекс не выдал код входа. Начните подключение заново.",
            "missing_read": "Яндекс не выдал право чтения Диска. Выберите аккаунт и разрешите чтение.",
            "write_scope": "Яндекс не подтвердил запрошенные права чтения и записи. Проверьте настройки приложения.",
            "account_changed": "Выбран другой аккаунт Яндекса. Повторите настройку с исходным аккаунтом.",
            "verification_failed": "Не удалось проверить аккаунт и папки. Повторите настройку.",
            "extra_write": (
                "Яндекс выдал также право записи. Для этой папки нужно только чтение. "
                "Попросите администратора настроить отдельное приложение Яндекса для чтения Диска."
            ),
            "extra_scope": (
                "Вместе с чтением Диска Яндекс выдал дополнительные права. "
                "Попросите администратора настроить отдельное приложение Яндекса только для чтения Диска."
            ),
            "invalid_scope": "Не удалось проверить права на Диск в ответе Яндекса. Обратитесь к администратору.",
        }
        # Interpret provider errors only after the service has validated and consumed the state.
        if str(exc) == "invalid_code" and errors:
            if errors[0] in {"unauthorized_client", "invalid_client", "invalid_scope", "invalid_request"}:
                message = "Яндекс отклонил запрос приложения. Попросите администратора проверить регистрацию и права."
            else:
                message = "Яндекс сообщил об ошибке авторизации. Попробуйте позже."
        else:
            message = messages.get(str(exc), "Ошибка входа через Яндекс ID. Повторите подключение.")
        add_flash(request, "error", message)
    except ConnectionDenied:
        add_flash(request, "error", "Подключение недоступно в этом пространстве.")
    except MetadataError as exc:
        if str(exc) == "oauth_exchange_failed":
            add_flash(request, "error", "Не удалось получить токен Диска от Яндекса. Попробуйте войти позже.")
        else:
            add_flash(
                request, "error", "Не удалось подтвердить доступ к папке и аккаунту. Проверьте исходное подключение."
            )
    except (FolderPolicyInputError, FolderPolicyConflict):
        add_flash(request, "error", "Подключение изменилось. Обновите список папок и повторите настройку.")
    except (FolderConnectionInputError, PickerExpired, RuntimeError):
        add_flash(request, "error", "Не удалось сохранить подключение к Яндекс.Диску. Повторите подключение.")
    else:
        if handle is not None:
            return await _show_folder_picker(request, handle, "/", 0, "list", from_sources=from_sources)
        add_flash(request, "success", "Доступ к папкам обновлён. Задачи пока могут только читать данные.")
    return _yandex_oauth_redirect(SOURCES + "yandex_disk" if from_sources else _YANDEX_SETTINGS)


@router.post("/yandex-connections")
async def yandex_connection_save(request: Request):
    """Save one private, unverified read-only connection; never call a provider."""
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.connections import FolderConnectionInputError, create_yandex_connection

    form = await request.form()
    token = form.get("_csrf", "")
    if not isinstance(token, str) or not _personal_access(request) or not ensure_csrf(request, token):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    expected = {"_csrf", "label", "root", "oauth_token", "scope_ack"}
    if set(form) != expected or any(len(form.getlist(key)) != 1 for key in form) or form.get("scope_ack") != "on":
        return HTMLResponse("Некорректная форма", status_code=400)
    try:
        await create_yandex_connection(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            label=form["label"],
            root=form["root"],
            oauth_token=form["oauth_token"],
        )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    except FolderConnectionInputError:
        add_flash(request, "error", "Проверьте путь папки и токен. Сохранённые токены не показываются.")
    except RuntimeError:
        return HTMLResponse("Не удалось безопасно сохранить подключение", status_code=503)
    else:
        add_flash(request, "success", "Подключение сохранено. Чтобы выбрать папку в задаче, проверьте доступ.")
    return RedirectResponse(_YANDEX_SETTINGS, status_code=303)


@router.post("/yandex-connections/{connection_id}/verify")
async def yandex_connection_verify(request: Request, connection_id: int):
    """Only an explicit, session-bound action may make a saved root available to tasks."""
    from app.integrations.file_workspace.yandex_disk import MetadataError
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.yandex_reader import verify_yandex_root

    try:
        form = await _cloud_form(request, max_fields=1)
        if set(form) != {"_csrf"}:
            raise ValueError
    except ValueError:
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    if not _personal_access(request) or not _verify_yandex_browse_csrf(request, form["_csrf"]):
        return _private_file_response(HTMLResponse("Недостаточно прав или сессия истекла", status_code=403))
    try:
        await verify_yandex_root(
            tenant_id=request.state.tenant_id, actor_id=request.state.web_user.id, connection_id=connection_id
        )
    except ConnectionDenied:
        return _private_file_response(HTMLResponse("Подключение недоступно", status_code=403))
    except MetadataError as exc:
        message = "Не удалось проверить доступ к папке. Проверьте путь и права токена или попробуйте позже."
        if str(exc) == "select_subfolder":
            message = "Для задачи подключите отдельную папку с путём до 1024 символов."
        add_flash(request, "error", message)
    else:
        add_flash(request, "success", "Доступ проверен. Теперь папку можно выбрать в задаче.")
    return _yandex_oauth_redirect()


@router.post("/yandex-connections/{connection_id}/disable")
async def yandex_connection_disable(request: Request, connection_id: int):
    return await _cloud_connection_disable(request, connection_id, "yandex_disk")


@router.post("/mailru-cloud-connections/{connection_id}/disable")
async def mailru_connection_disable(request: Request, connection_id: int):
    return await _cloud_connection_disable(request, connection_id, "mailru_cloud")


async def _cloud_connection_disable(request: Request, connection_id: int, provider: str):
    """Remove only the caller's credential for the provider on this route."""
    from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections

    form = await request.form()
    token = form.get("_csrf", "")
    if not isinstance(token, str) or not _personal_access(request) or not ensure_csrf(request, token):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    if set(form) != {"_csrf"} or len(form.getlist("_csrf")) != 1:
        return HTMLResponse("Некорректная форма", status_code=400)
    try:
        await workspace_connections.disable(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            connection_id=connection_id,
            expected_provider=provider,
        )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    if provider == "mailru_cloud":
        add_flash(request, "success", "Подключение отключено и пароль удалён. Его можно отозвать в аккаунте Mail.ru.")
        return _yandex_oauth_redirect(_MAILRU_SETTINGS)
    add_flash(request, "success", "Подключение отключено и токен удалён. Отзовите доступ приложения в Яндексе.")
    return _yandex_oauth_redirect()


def _yandex_browse_session_id(request: Request, *, create: bool) -> str | None:
    """Bind Yandex read and consent actions to the signed session, actor and active workspace."""
    from app.admin.csrf import SESSION_ID_KEY, ensure_session_id

    session_id = ensure_session_id(request) if create else request.session.get(SESSION_ID_KEY)
    actor = getattr(getattr(request.state, "web_user", None), "id", None)
    tenant = getattr(request.state, "tenant_id", None)
    if not isinstance(session_id, str) or type(actor) is not int or type(tenant) is not int:
        return None
    return f"yandex-browse:{session_id}:{actor}:{tenant}"


def _yandex_browse_csrf(request: Request) -> str:
    session_id = _yandex_browse_session_id(request, create=True)
    if not session_id:
        return ""
    return request.app.state.csrf_manager.generate_token(session_id=session_id)


def _verify_yandex_browse_csrf(request: Request, token: str) -> bool:
    session_id = _yandex_browse_session_id(request, create=False)
    return bool(session_id and request.app.state.csrf_manager.verify_token(token, session_id=session_id))


def _cloud_page(request, template, **context):
    import secrets

    from app.services.file_workspace.yandex_oauth import write_configured

    nonce = secrets.token_urlsafe(24)
    context["disk_write_configured"] = context.get("provider") == "yandex_disk" and write_configured()
    return _private_file_response(render(request, template, cloud_nonce=nonce, **context), cloud_nonce=nonce)


def _private_file_response(response: HTMLResponse, *, cloud_nonce=None) -> HTMLResponse:
    """Do not cache listings or load third-party scripts alongside file names."""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        + (f"; script-src 'nonce-{cloud_nonce}'" if cloud_nonce else "")
    )
    return response


@router.post("/yandex-connections/{connection_id}/browse")
async def yandex_connection_browse(request: Request, connection_id: int):
    return await _cloud_connection_browse(request, connection_id, "yandex_disk")


@router.post("/mailru-cloud-connections/{connection_id}/browse")
async def mailru_connection_browse(request: Request, connection_id: int):
    return await _cloud_connection_browse(request, connection_id, "mailru_cloud")


async def _cloud_connection_browse(request: Request, connection_id: int, provider: str):
    """Read one bounded metadata page after CSRF and fresh owner/policy checks."""
    from urllib.parse import parse_qsl

    from app.integrations.file_workspace.policy import _components
    from app.integrations.file_workspace.yandex_disk import MetadataError, _disk_path
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.yandex_reader import list_owned_folder

    if not _personal_access(request):
        return _private_file_response(HTMLResponse("Подключение недоступно", status_code=403))
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    # Bound even chunked requests before parsing; paths never appear in the URL.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
        body.extend(chunk)
    try:
        pairs = parse_qsl(
            body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=3, errors="strict"
        )
        form = dict(pairs)
        if len(pairs) != len(form) or set(form) not in ({"_csrf"}, {"_csrf", "folder", "offset"}):
            raise ValueError
        if "folder" in form:
            raw_offset = form["offset"]
            if not raw_offset.isascii() or not raw_offset.isdecimal() or len(raw_offset) > 7:
                raise ValueError
            offset = int(raw_offset)
            if offset > 1_000_000:
                raise ValueError
            folder = form["folder"]
        else:
            folder, offset = None, 0
    except (ValueError, UnicodeError):
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    if not _verify_yandex_browse_csrf(request, form["_csrf"]):
        return _private_file_response(HTMLResponse("Недостаточно прав или сессия истекла", status_code=403))
    access_view = {}

    async def read_access(session, connection):
        from app.services.file_workspace.folder_permissions import policy_view
        from app.web.deps import perms_can

        if connection.state == "verified" and perms_can(request, "source", "create"):
            view = policy_view(connection)
            if view["list_allowed"]:
                access_view.update(policy_revision=view["revision"], root_access=view["root_access"])

    try:
        page = await list_owned_folder(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            connection_id=connection_id,
            folder=folder,
            offset=offset,
            provider=provider,
            before_read=read_access if provider == "yandex_disk" else None,
        )
    except ConnectionDenied:
        return _private_file_response(HTMLResponse("Подключение или папка недоступны", status_code=403))
    except MetadataError as error:
        messages = {
            "reauthorization_required": "Войдите через Яндекс ID заново и выберите ту же папку.",
            "rate_limited": "Яндекс.Диск временно ограничил запросы. Попробуйте позже.",
            "response_too_large": "Ответ слишком большой для безопасного просмотра.",
            "invalid_page": "Некорректная страница списка.",
            "invalid_provider_response": "Не удалось обработать ответ Диска.",
        }
        if provider == "mailru_cloud":
            messages["rate_limited"] = "Облако Mail.ru временно ограничило запросы. Попробуйте позже."
            messages["reauthorization_required"] = "Облако Mail.ru отклонило доступ. Проверьте пароль приложения."
            messages["invalid_provider_response"] = "Не удалось обработать ответ Облака Mail.ru."
            messages["response_too_large"] = _MAILRU_FOLDER_TOO_LARGE
        settings_link = _MAILRU_SETTINGS if provider == "mailru_cloud" else _YANDEX_SETTINGS
        message = messages.get(str(error), "Не удалось получить список. Проверьте подключение и попробуйте позже.")
        # Provider failure is not a folder: the shared browse template carries the
        # sibling navigation legend and would look like a directory claim.
        return _private_file_response(
            HTMLResponse(
                '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
                '<meta name="referrer" content="no-referrer"><title>Папка недоступна</title></head>'
                f'<body><main><p role="alert">{escape(message)}</p>'
                f'<p><a href="{settings_link}">'
                "← К подключениям</a></p></main></body></html>",
                status_code=503,
            )
        )
    current, root = _components(page.current_path), _components(page.root_path)
    parent = _disk_path(current[:-1]) if len(current) > len(root) else None
    return _cloud_page(
        request,
        "web/yandex_file_browser.html",
        **access_view,
        connection_id=connection_id,
        provider=provider,
        page=page,
        parent=parent,
        offset=offset,
        previous_offset=max(0, offset - 100) if offset else None,
        error=None,
        csrf=_yandex_browse_csrf(request),
    )


async def _cloud_form(request: Request, *, max_fields: int) -> dict[str, str]:
    from urllib.parse import parse_qsl

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ValueError
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            raise ValueError
        body.extend(chunk)
    pairs = parse_qsl(
        body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=max_fields, errors="strict"
    )
    form = dict(pairs)
    if len(pairs) != len(form):
        raise ValueError
    return form


@router.post("/yandex-connections/{connection_id}/picker/{action}")
async def yandex_existing_picker(request: Request, connection_id: int, action: str):
    """Browse or explicitly save list/read mounts using a verified personal OAuth grant."""
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.file_workspace.yandex_disk import MetadataError
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.connections import FolderConnectionInputError
    from app.services.file_workspace.folder_permissions import FolderPolicyConflict
    from app.services.file_workspace.yandex_picker import browse_yandex_picker, save_yandex_picker

    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}

    def error(code, message, status=400):
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)

    tenant_id = getattr(request.state, "tenant_id", None)
    try:
        if not _workspace_access(request, tenant_id) or not all(
            perms_can(request, "source", op) for op in ("create", "view")
        ):
            raise ConnectionDenied()
        actor_id = request.state.web_user.id
        form = await _cloud_form(request, max_fields=6)
        if (
            not _verify_yandex_browse_csrf(request, form.pop("_csrf", ""))
            or form.pop("actor_id", "") != str(actor_id)
            or form.pop("tenant_id", "") != str(tenant_id)
            or request.headers.get("X-App-User") != str(actor_id)
            or request.headers.get("X-App-Workspace") != str(tenant_id)
            or "yandex_disk" in await hidden_for_user(request.state.web_user)
        ):
            raise ConnectionDenied()
        revision = form.pop("revision", "")
        if not revision or len(revision) > 256 or connection_id <= 0:
            raise ValueError
        identity = dict(tenant_id=tenant_id, actor_id=actor_id, connection_id=connection_id, revision=revision)
        set_current_user(request.state.web_user)
        with tenant_scope(tenant_id):
            if action == "select" and set(form) == {"folder_id"}:
                await save_yandex_picker(**identity, folders=[(form["folder_id"], "list")])
                return JSONResponse({"ok": True}, headers=headers)
            if action == "save" and set(form) == {"choices"}:
                folders = _folder_choices(form["choices"])
                if not folders or any(access not in {"list", "read"} for _, access in folders):
                    raise ValueError
                await save_yandex_picker(**identity, folders=folders)
                return JSONResponse({"ok": True}, headers=headers)
            if action != "browse" or set(form) - {"parent_id", "page_token"}:
                raise ValueError
            token = form.get("page_token", "0")
            if not token.isascii() or not token.isdecimal() or len(token) > 7 or int(token) > 1_000_000:
                raise ValueError
            page = await browse_yandex_picker(**identity, folder=form.get("parent_id", "/"), offset=int(token))
    except ConnectionDenied:
        return error("oauth_access_denied", "Проверьте доступ к подключению.", 403)
    except FolderPolicyConflict:
        return error("oauth_stale_grant", "Доступ изменился. Выберите папку заново.", 409)
    except FolderConnectionInputError:
        return error("invalid_folder", "Выберите другую папку. Проверьте, что она не пересекается с подключёнными.")
    except (MetadataError, TimeoutError) as exc:
        if str(exc) == "reauthorization_required":
            return error("oauth_reauth_required", "Войдите в Яндекс ID заново.", 401)
        return error("folder_unavailable", "Не удалось открыть папку. Попробуйте ещё раз.", 502)
    except ValueError:
        return error("invalid_request", "Проверьте выбранную папку.")
    return JSONResponse(
        {
            "folders": [
                {"id": item.path.removeprefix("disk:"), "name": item.name} for item in page.items if item.kind == "dir"
            ],
            "next_page_token": str(page.next_offset) if page.next_offset is not None else "",
        },
        headers=headers,
    )


@router.post("/yandex-connections/disconnect")
async def yandex_service_disconnect(request: Request):
    from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections

    try:
        form = await _cloud_form(request, max_fields=2)
        if set(form) != {"_csrf", "revision"}:
            raise ValueError
    except ValueError:
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    if not _personal_access(request) or not _verify_yandex_browse_csrf(request, form["_csrf"]):
        return _private_file_response(HTMLResponse("Недостаточно прав или сессия истекла", status_code=403))
    try:
        await workspace_connections.disable_yandex_service(
            tenant_id=request.state.tenant_id, actor_id=request.state.web_user.id, revision=form["revision"]
        )
    except ConnectionDenied:
        return _private_file_response(HTMLResponse("Проверьте права и обновите список папок", status_code=403))
    add_flash(request, "success", "Яндекс Диск отключён в этом пространстве")
    return _yandex_oauth_redirect()


async def _start_disk_change(request, change, *, from_sources=False):
    from app.admin.csrf import SESSION_ID_KEY
    from app.integrations.oauth.source_return import remember_source_return
    from app.services.file_workspace.yandex_oauth import YandexOAuthError, start_yandex_oauth

    try:
        url = await start_yandex_oauth(
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            session_id=request.session[SESSION_ID_KEY],
            change=change,
        )
    except YandexOAuthError as exc:
        if str(exc) == "write_not_configured":
            return _private_file_response(
                HTMLResponse("Для записи нужно отдельное подключение Яндекса. Права не изменены.", status_code=403)
            )
        add_flash(request, "error", "Вход через Яндекс пока не настроен. Права не изменены.")
        return _yandex_oauth_redirect()
    if from_sources:
        remember_source_return(request, "yandex_disk", url)
    # Keep form-action 'self' on the private picker. Only this explicit link
    # leaves the site, with a fixed OAuth authority and no folder names.
    return _cloud_page(
        request,
        "web/yandex_permission_consent.html",
        authorize_url=url,
        choices=change.choices,
        from_sources=from_sources,
        write=any(access == "read_write" for _, access in change.choices),
    )


@router.post("/yandex-connections/{connection_id}/access")
async def yandex_folder_access(request: Request, connection_id: int):
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.folder_permissions import (
        FolderPolicyConflict,
        FolderPolicyInputError,
        set_root_access,
    )

    try:
        form = await _cloud_form(request, max_fields=3)
        if set(form) != {"_csrf", "revision", "access"}:
            raise ValueError
    except ValueError:
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    if not _personal_access(request) or not _verify_yandex_browse_csrf(request, form["_csrf"]):
        return _private_file_response(HTMLResponse("Недостаточно прав или сессия истекла", status_code=403))
    try:
        from app.services.file_workspace.folder_picker import PendingFolder

        change = await set_root_access(
            binding=_yandex_browse_session_id(request, create=False),
            tenant_id=request.state.tenant_id,
            actor_id=request.state.web_user.id,
            connection_id=connection_id,
            access=form["access"],
            expected_revision=form["revision"],
        )
        if isinstance(change, PendingFolder):
            return await _start_disk_change(request, change)
    except ConnectionDenied:
        return _private_file_response(HTMLResponse("Подключение недоступно", status_code=403))
    except FolderPolicyConflict:
        return _private_file_response(HTMLResponse("Права уже изменились. Обновите список папок.", status_code=409))
    except FolderPolicyInputError:
        return _private_file_response(HTMLResponse("Не удалось применить права", status_code=400))
    add_flash(request, "success", "Доступ к папке обновлён")
    return _yandex_oauth_redirect()


def _folder_choices(raw):
    import json

    from app.services.file_workspace.connections import validate_yandex_folders

    def unique_fields(pairs):
        if len(pairs) != len(dict(pairs)):
            raise ValueError
        return dict(pairs)

    entries = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(entries, list) or any(
        not isinstance(item, dict) or set(item) != {"path", "access"} or not isinstance(item["path"], str)
        for item in entries
    ):
        raise ValueError
    return validate_yandex_folders([(item["path"], item["access"]) for item in entries]) if entries else []


@router.post("/cloud-folders/pick")
async def cloud_folder_pick(request: Request):
    try:
        form = await _cloud_form(request, max_fields=6)
        choices = _folder_choices(form.pop("choices", "[]"))
        if set(form) != {"_csrf", "handle", "folder", "offset", "action"}:
            raise ValueError
        offset = form["offset"]
        if not offset.isascii() or not offset.isdecimal() or len(offset) > 7 or int(offset) > 1_000_000:
            raise ValueError
        if form["action"] not in {"list", "confirm", "cancel", "save"} or len(form["handle"]) != 43:
            raise ValueError
        if (form["action"] == "save" and not choices) or (form["action"] == "confirm" and choices):
            raise ValueError
    except (ValueError, RecursionError):
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    if not _personal_access(request) or not _verify_yandex_browse_csrf(request, form["_csrf"]):
        return _private_file_response(HTMLResponse("Недостаточно прав или сессия истекла", status_code=403))
    return await _show_folder_picker(
        request,
        form["handle"],
        form["folder"],
        int(offset),
        form["action"],
        choices=choices,
        from_sources=request.query_params.get("from_sources") == "1",
    )


async def _show_folder_picker(
    request: Request, handle: str, folder: str, offset: int, action: str, *, from_sources: bool = False, choices=None
):
    import asyncio
    import json
    from datetime import datetime, timezone

    from app.integrations.file_workspace.mailru_webdav import list_mailru_folder
    from app.integrations.file_workspace.policy import ReadOnlyFolderPolicy, _components
    from app.integrations.file_workspace.yandex_disk import MetadataError, list_folder
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.file_workspace.connections import create_mailru_connection, create_yandex_connection
    from app.services.file_workspace.folder_picker import PickerExpired, discard, get
    from app.services.file_workspace.yandex_oauth import _authorize_setup
    from app.services.file_workspace.yandex_reader import YandexMetadataClient

    tenant, actor = request.state.tenant_id, request.state.web_user.id
    try:
        pending = get(handle, _yandex_browse_session_id(request, create=False), consume=action != "list")
    except PickerExpired:
        add_flash(request, "error", "Сеанс подключения истёк. Начните подключение заново.")
        return _yandex_oauth_redirect("/web/sources#connect" if from_sources else _YANDEX_SETTINGS)
    if pending.provider in await hidden_for_user(request.state.web_user):
        return _private_file_response(HTMLResponse("Сервис недоступен", status_code=403))
    mailru = pending.provider == "mailru_cloud"
    destination = _MAILRU_SETTINGS if mailru else _YANDEX_SETTINGS
    if from_sources:
        from app.integrations.oauth.source_return import SOURCES

        destination = SOURCES + ("mailru_cloud" if mailru else "yandex_disk")
    if action == "cancel":
        return _yandex_oauth_redirect(destination)
    if mailru and choices:
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    selected = [{"path": path, "access": access} for path, access in choices or ()]
    lookup = (
        action == "list"
        and pending.provider == "yandex_disk"
        and offset == 0
        and request.query_params.get("lookup") == "1"
    )

    def retry_lookup(message: str):
        # An expired or concurrently consumed handle must never reappear in a form.
        get(handle, _yandex_browse_session_id(request, create=False))
        return _cloud_page(
            request,
            "web/cloud_folder_picker.html",
            choices=selected,
            provider=pending.provider,
            from_sources=from_sources,
            csrf=_yandex_browse_csrf(request),
            handle=handle,
            folder="/",
            can_confirm=False,
            lookup_error=message,
            lookup_path=folder,
        )

    try:
        await _authorize_setup(tenant, actor, provider=pending.provider)
        if action == "save":
            from dataclasses import replace

            from app.services.file_workspace.connections import create_yandex_connections

            if any(access == "read_write" for _, access in choices):
                return await _start_disk_change(
                    request, replace(pending, choices=tuple(choices)), from_sources=from_sources
                )
            policy = ReadOnlyFolderPolicy(pending.root)
            slots = asyncio.Semaphore(3)

            async def check(path):
                async with slots:
                    await list_folder(
                        YandexMetadataClient(), token=pending.credential, folder=path, policy=policy, offset=0, limit=1
                    )

            async with asyncio.timeout(35):
                results = await asyncio.gather(*(check(path) for path, _ in choices), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            if pending.expires_at <= datetime.now(timezone.utc):
                raise PickerExpired
            await create_yandex_connections(
                tenant_id=tenant,
                actor_id=actor,
                folders=choices,
                oauth_token=pending.credential,
                disk_grant=pending.disk_grant,
            )
            add_flash(request, "success", "Папки подключены. Доступ проверен.")
            return _yandex_oauth_redirect(destination)
        try:
            parts = _components(folder)
        except ValueError:
            if not lookup:
                raise
            return retry_lookup("Проверьте путь. Укажите его от корня Диска без косой черты в конце.")
        if action == "confirm" and not parts and not mailru:
            raise ValueError
        folder = "/" + "/".join(parts)
        policy = ReadOnlyFolderPolicy(pending.root)
        limit = 1 if action == "confirm" else 100
        offset = 0 if action == "confirm" else offset
        async with asyncio.timeout(15):
            if mailru:
                account, password = json.loads(pending.credential)
                page = await list_mailru_folder(
                    account=account,
                    password=password,
                    folder=folder,
                    policy=policy,
                    offset=offset,
                    limit=limit,
                )
            else:
                try:
                    page = await list_folder(
                        YandexMetadataClient(),
                        token=pending.credential,
                        folder=folder,
                        policy=policy,
                        offset=offset,
                        limit=limit,
                    )
                except MetadataError as exc:
                    if not lookup or str(exc) != "folder_unavailable":
                        raise
                    return retry_lookup("Папка не найдена. Проверьте путь или выберите папку из списка.")
        if action == "confirm":
            if pending.expires_at <= datetime.now(timezone.utc):
                raise PickerExpired
            if mailru:
                await create_mailru_connection(tenant_id=tenant, actor_id=actor, root=folder, secret=pending.credential)
            else:
                await create_yandex_connection(
                    tenant_id=tenant,
                    actor_id=actor,
                    label="",
                    root=folder,
                    oauth_token=pending.credential,
                    folder_verified=True,
                    disk_grant=pending.disk_grant,
                )
        else:
            get(handle, _yandex_browse_session_id(request, create=False))
    except (ConnectionDenied, MetadataError, ValueError, RuntimeError, TimeoutError, PickerExpired) as exc:
        discard(handle)
        message = "Папка недоступна. Убедитесь, что она существует и у вашего аккаунта есть право на чтение."
        if isinstance(exc, PickerExpired):
            message = "Сеанс подключения истёк. Начните подключение заново."
        elif mailru and str(exc) == "reauthorization_required":
            message = "Облако Mail.ru отклонило вход. Проверьте адрес и пароль приложения с доступом к Облаку."
        elif mailru and str(exc) == "response_too_large":
            message = _MAILRU_FOLDER_TOO_LARGE
        add_flash(request, "error", message)
        return _yandex_oauth_redirect(destination)
    except BaseException:
        discard(handle)
        raise
    if action == "confirm":
        add_flash(request, "success", "Подключение сохранено. Доступ к папке проверен.")
        return _yandex_oauth_redirect(destination)
    return _cloud_page(
        request,
        "web/cloud_folder_picker.html",
        choices=selected,
        provider=pending.provider,
        from_sources=from_sources,
        csrf=_yandex_browse_csrf(request),
        handle=handle,
        folder=folder,
        can_confirm=bool(parts) or mailru,
        parent="/" + "/".join(parts[:-1]) if parts else None,
        items=[item for item in page.items if item.kind == "dir"],
        next_offset=page.next_offset,
        offset=offset,
    )


@router.post("/mailru-cloud-connections/start")
async def mailru_cloud_start(request: Request):
    import json
    from datetime import datetime, timedelta, timezone

    from app.integrations.file_workspace.mailru_webdav import credentials
    from app.integrations.oauth.state import DEFAULT_STATE_TTL_SECONDS
    from app.services.file_workspace.folder_picker import PendingFolder, issue

    try:
        form = await _cloud_form(request, max_fields=3)
        if set(form) != {"_csrf", "account", "password"}:
            raise ValueError
    except ValueError:
        return _private_file_response(HTMLResponse("Некорректная форма", status_code=400))
    binding = _yandex_browse_session_id(request, create=False)
    if not binding or not _personal_access(request) or not _verify_yandex_browse_csrf(request, form["_csrf"]):
        return _private_file_response(HTMLResponse("Недостаточно прав или сессия истекла", status_code=403))
    from_sources = request.query_params.get("from_sources") == "1"
    if "mailru_cloud" in await hidden_for_user(request.state.web_user):
        return _private_file_response(HTMLResponse("Сервис недоступен", status_code=403))
    try:
        account, password = credentials(form["account"], form["password"])
    except ValueError:
        add_flash(request, "error", "Проверьте адрес и пароль приложения Mail.ru.")
        return _yandex_oauth_redirect("/web/sources#connect-mailru_cloud" if from_sources else _MAILRU_SETTINGS)
    expires = datetime.now(timezone.utc) + timedelta(seconds=DEFAULT_STATE_TTL_SECONDS)
    handle = issue(PendingFolder(binding, "mailru_cloud", json.dumps([account, password]), expires))
    return await _show_folder_picker(request, handle, "/", 0, "list", from_sources=from_sources)


@router.post("/retention")
async def retention_update(
    request: Request,
    analysis_days: str = Form(""),
    raw_days: str = Form(""),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
):
    """Set independent storage windows for the concrete managed workspace."""
    tenant_id = action_tenant_id(request, tenant_id)
    denied = _guard_workspace_settings(request, tenant_id)
    if denied is not None:
        return denied
    if not ensure_csrf(request, token):
        raise HTTPException(403, "Invalid form")
    from app.models.managers.tenant_manager import tenants
    from app.services.result_retention import retention_days

    try:
        analysis = retention_days(analysis_days)
        raw = retention_days(raw_days)
    except ValueError:
        add_flash(request, "error", "Укажите срок от 1 до 3650 дней или оставьте поле пустым.")
        return RedirectResponse("/web/settings?tab=workspace#result-retention", status_code=303)
    if await tenants.get(id=tenant_id) is None:
        raise HTTPException(404, "Workspace unavailable")
    await tenants.update_by_id(tenant_id, analysis_retention_days=analysis, raw_retention_days=raw)
    add_flash(request, "success", "Сроки хранения сохранены. Фоновая очистка применит их автоматически.")
    return RedirectResponse("/web/settings?tab=workspace#result-retention", status_code=303)


_GCAL_SETTINGS = f"{BACK}?tab=connections#conn-ws-google_calendar"
_YCAL_SETTINGS = f"{BACK}?tab=connections#conn-ws-yandex_calendar"
_SLACK_SETTINGS = f"{BACK}?tab=connections#conn-ws-slack"


def _private_redirect(url: str) -> RedirectResponse:
    return RedirectResponse(
        url,
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _calendar_actor_scope(request: Request) -> tuple[int, object] | None:
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if (
        user is None
        or not getattr(user, "is_active", False)
        or type(getattr(user, "id", None)) is not int
        or type(tenant_id) is not int
        or tenant_id <= 0
    ):
        return None
    return tenant_id, user


@router.post("/calendar-connections/google/start")
async def google_calendar_start(request: Request):
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.service import OAuthFlowError
    from app.integrations.oauth.source_return import SOURCES, remember_source_return
    from app.services.calendar.contracts import CalendarError, GoogleConnect
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerConflict, PlannerUnavailable

    from_sources = request.query_params.get("from_sources") == "1"
    fallback_url = SOURCES + "google_calendar" if from_sources else _GCAL_SETTINGS
    try:
        form = await _cloud_form(request, max_fields=8)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "create"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    if "choose" in form:
        from app.admin.csrf import SESSION_ID_KEY
        from app.services.calendar import google_picker

        if set(form) != {"_csrf", "choose"} or form["choose"] != "1":
            return HTMLResponse("Некорректная форма", status_code=400)
        try:
            set_current_user(user)
            with tenant_scope(tenant_id):
                url = await google_picker.start(tenant_id, user.id, request.session.get(SESSION_ID_KEY))
        except (OAuthFlowError, PlannerUnavailable, PermissionError):
            add_flash(request, "error", "Не удалось начать подключение Google Календаря. Проверьте доступ.")
            return _private_redirect(fallback_url)
        if from_sources:
            remember_source_return(request, "google_calendar", url)
        return _private_redirect(url)
    calendar_id = (form.get("calendar_id") or "primary").strip()
    access_mode = (form.get("access_mode") or "read_only").strip()
    if access_mode not in {"read_only", "read_write"}:
        add_flash(request, "error", "Выберите корректный режим доступа к календарю.")
        return _private_redirect(fallback_url)
    read_only = access_mode == "read_only"
    write_consent = form.get("write_consent") == "on"
    raw_conn_id = (form.get("connection_id") or "").strip()
    connection_id = None
    if raw_conn_id:
        if not raw_conn_id.isdigit() or int(raw_conn_id) <= 0:
            add_flash(request, "error", "Некорректный идентификатор подключения календаря.")
            return _private_redirect(fallback_url)
        connection_id = int(raw_conn_id)
    try:
        payload = GoogleConnect(
            connection_id=connection_id,
            calendar_id=calendar_id,
            read_only=read_only,
            write_consent=write_consent,
        )
    except Exception:
        add_flash(
            request,
            "error",
            "Для режима записи нужно подтвердить согласие и указать корректный ID календаря.",
        )
        return _private_redirect(fallback_url)
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            started = await calendar_service.connect_google(payload)
    except (CalendarError, OAuthFlowError):
        add_flash(request, "error", "Подключение Google Calendar пока не настроено на этом сервере.")
        return _private_redirect(fallback_url)
    except PlannerConflict:
        add_flash(request, "error", "Нельзя сменить календарь при обновлении существующего подключения.")
        return _private_redirect(fallback_url)
    except (PlannerUnavailable, PermissionError, ValueError):
        add_flash(request, "error", "Не удалось запустить подключение Google Calendar. Проверьте права и параметры.")
        return _private_redirect(fallback_url)
    if from_sources:
        remember_source_return(request, "google_calendar", started["authorize_url"])
    return _private_redirect(started["authorize_url"])


@router.post("/calendar-connections/google/pick")
async def google_calendar_pick(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.service import OAuthFlowError
    from app.integrations.oauth.source_return import SOURCES
    from app.integrations.oauth.state import OAuthStateError
    from app.services.calendar import google_picker, yandex_picker
    from app.services.calendar.contracts import CalendarError
    from app.services.planner.tasks import PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=3)
        if set(form) != {"_csrf", "handle", "choice"} or not 0 < len(form["handle"]) <= 64:
            raise ValueError
        choice = form["choice"]
        if choice != "cancel" and not (choice.isascii() and choice.isdecimal() and len(choice) <= 4):
            raise ValueError
    except ValueError:
        return HTMLResponse("Некорректный выбор календаря", status_code=400)
    scope = _calendar_actor_scope(request)
    if not scope or not perms_can(request, "plannertask", "create") or not ensure_csrf(request, form["_csrf"]):
        return HTMLResponse("Доступ запрещён", status_code=403)
    tenant_id, user = scope
    target = _GCAL_SETTINGS
    try:
        binding = google_picker.binding(tenant_id, user.id, request.session.get(SESSION_ID_KEY))
        grant = yandex_picker.consume(form["handle"], **binding)
        if grant.from_sources:
            target = SOURCES + "google_calendar"
        if choice == "cancel":
            return _private_redirect(target)
        set_current_user(user)
        with tenant_scope(tenant_id):
            await google_picker.save(grant, int(choice))
    except OAuthStateError:
        add_flash(request, "error", "Сеанс подключения истёк. Начните вход заново.")
    except (CalendarError, OAuthFlowError, PermissionError, PlannerUnavailable) as exc:
        duplicate = getattr(exc, "code", "") == "calendar_already_connected"
        add_flash(
            request,
            "info" if duplicate else "error",
            "Этот календарь уже подключён." if duplicate else "Не удалось подключить календарь. Проверьте доступ.",
        )
    else:
        add_flash(request, "success", "Google Календарь подключён.")
    return _private_redirect(target)


@router.post("/calendar-connections/yandex/discover")
async def yandex_calendar_discover(request: Request):
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.calendar.contracts import CalendarError, YandexDiscovery
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=8)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "create"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    login = (form.get("login") or "").strip()
    app_password = form.get("app_password") or ""
    try:
        payload = YandexDiscovery(login=login, app_password=app_password)
    except Exception:
        add_flash(request, "error", "Укажите логин Яндекса и пароль приложения CalDAV.")
        return _private_redirect(_YCAL_SETTINGS)
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            found = await calendar_service.discover_yandex(payload)
    except (CalendarError, PlannerUnavailable, PermissionError, ValueError):
        add_flash(
            request,
            "error",
            "Не удалось получить список календарей Яндекса. Проверьте логин и пароль приложения CalDAV.",
        )
        return _private_redirect(_YCAL_SETTINGS)
    raw_items = list(found.get("items") or []) if isinstance(found, dict) else []
    mapped = _store_yandex_calendar_discovery(tenant_id, user.id, login, raw_items)
    if mapped:
        add_flash(
            request,
            "success",
            f"Найдено календарей: {len(mapped)}. Выберите нужный и введите пароль приложения для подключения.",
        )
    else:
        add_flash(request, "error", "Доступные календари в аккаунте Яндекса не найдены.")
    return _private_redirect(_YCAL_SETTINGS)


@router.post("/calendar-connections/yandex/connect")
async def yandex_calendar_connect(request: Request):
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.calendar.contracts import CalendarError, YandexConnect
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerConflict, PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=8)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "create"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    login = (form.get("login") or "").strip()
    app_password = form.get("app_password") or ""
    calendar_id = (form.get("calendar_id") or "").strip()
    access_mode = (form.get("access_mode") or "read_only").strip()
    if access_mode not in {"read_only", "read_write"}:
        add_flash(request, "error", "Выберите корректный режим доступа к календарю.")
        return _private_redirect(_YCAL_SETTINGS)
    read_only = access_mode == "read_only"
    write_consent = form.get("write_consent") == "on"
    try:
        connection_id = _connection_form_id(form.get("connection_id"))
    except ValueError:
        add_flash(request, "error", "Некорректный идентификатор подключения календаря.")
        return _private_redirect(_YCAL_SETTINGS)
    try:
        payload = YandexConnect(
            connection_id=connection_id,
            login=login,
            app_password=app_password,
            calendar_id=calendar_id,
            read_only=read_only,
            write_consent=write_consent,
        )
    except Exception:
        add_flash(
            request,
            "error",
            "Проверьте логин, пароль приложения, путь календаря и согласие (если включена запись).",
        )
        return _private_redirect(_YCAL_SETTINGS)
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            await calendar_service.connect_yandex(payload)
    except PlannerConflict:
        add_flash(request, "error", "Нельзя сменить календарь при обновлении существующего подключения.")
        return _private_redirect(_YCAL_SETTINGS)
    except (CalendarError, PlannerUnavailable, PermissionError, ValueError):
        add_flash(
            request,
            "error",
            "Не удалось подключить Яндекс Календарь. Проверьте логин, пароль приложения и путь календаря.",
        )
        return _private_redirect(_YCAL_SETTINGS)
    _clear_yandex_calendar_discovery(tenant_id, user.id)
    add_flash(
        request,
        "success",
        "Подключение Яндекс Календаря обновлено." if connection_id is not None else "Яндекс Календарь подключён.",
    )
    return _private_redirect(_YCAL_SETTINGS)


def _calendar_back_url(provider: str) -> str:
    return _YCAL_SETTINGS if provider == "yandex_calendar" else _GCAL_SETTINGS


@router.post("/calendar-connections/{connection_id}/choose")
async def calendar_connection_choose(request: Request, connection_id: int):
    if connection_id <= 0:
        return HTMLResponse("Некорректный идентификатор", status_code=400)
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.calendar.contracts import CalendarError
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=3)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "update"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    back = _calendar_back_url((form.get("provider") or "").strip())
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            await calendar_service.choose(connection_id)
    except (CalendarError, PlannerUnavailable, PermissionError, ValueError):
        add_flash(request, "error", "Не удалось выбрать основной календарь.")
    else:
        add_flash(request, "success", "Основной календарь обновлён.")
    return _private_redirect(back)


@router.post("/calendar-connections/{connection_id}/sync")
async def calendar_connection_sync(request: Request, connection_id: int):
    if connection_id <= 0:
        return HTMLResponse("Некорректный идентификатор", status_code=400)
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.calendar.contracts import CalendarError, ReauthRequired
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=3)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "update"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    back = _calendar_back_url((form.get("provider") or "").strip())
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            result = await calendar_service.sync(connection_id)
    except ReauthRequired:
        add_flash(request, "error", "Требуется повторная авторизация календаря.")
    except (CalendarError, PlannerUnavailable, PermissionError, ValueError):
        add_flash(request, "error", "Не удалось синхронизировать календарь. Повторите попытку позже.")
    else:
        if result.get("state") == "synced":
            add_flash(request, "success", "Синхронизация календаря выполнена.")
        elif result.get("state") == "reauth":
            add_flash(request, "error", "Требуется повторная авторизация календаря.")
        else:
            add_flash(request, "error", "Не удалось синхронизировать календарь. Повторите попытку позже.")
    return _private_redirect(back)


@router.post("/calendar-connections/yandex/disconnect-all")
async def yandex_calendar_disconnect_all(request: Request):
    return await _calendar_disconnect_all(request, "yandex_calendar")


@router.post("/calendar-connections/google/disconnect-all")
async def google_calendar_disconnect_all(request: Request):
    return await _calendar_disconnect_all(request, "google_calendar")


async def _calendar_disconnect_all(request: Request, provider: str):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.calendar import yandex_picker
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerConflict, PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=2)
        if set(form) != {"_csrf", "revision"} or len(form["revision"]) != 64:
            raise ValueError
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    scope = _calendar_actor_scope(request)
    if not scope or not perms_can(request, "plannertask", "delete") or not ensure_csrf(request, form["_csrf"]):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    tenant_id, user = scope
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            if provider == "google_calendar":
                await calendar_service.disconnect_provider(provider, form["revision"])
            else:
                await calendar_service.disconnect_yandex(form["revision"])
    except PlannerConflict:
        add_flash(request, "error", "Список календарей изменился. Проверьте его перед отключением.")
    except (PlannerUnavailable, PermissionError):
        add_flash(request, "error", "Нет доступа к отключению календарей.")
    else:
        if provider == "yandex_calendar":
            yandex_picker.clear(tenant_id=tenant_id, actor_id=user.id, session_id=request.session.get(SESSION_ID_KEY))
        elif request.session.get(SESSION_ID_KEY):
            from app.services.calendar.google_picker import binding

            yandex_picker.clear(**binding(tenant_id, user.id, request.session[SESSION_ID_KEY]))
        add_flash(request, "success", "Календари отключены.")
    return _private_redirect(_calendar_back_url(provider))


@router.post("/calendar-connections/{connection_id}/disconnect")
async def calendar_connection_disconnect(request: Request, connection_id: int):
    if connection_id <= 0:
        return HTMLResponse("Некорректный идентификатор", status_code=400)
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.calendar.contracts import CalendarError
    from app.services.calendar.service import calendar_service
    from app.services.planner.tasks import PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=3)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "delete"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    back = _calendar_back_url((form.get("provider") or "").strip())
    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            await calendar_service.disconnect(connection_id)
    except (CalendarError, PlannerUnavailable, PermissionError, ValueError):
        add_flash(request, "error", "Не удалось отключить календарь.")
    else:
        add_flash(request, "success", "Подключение календаря отключено, секреты удалены.")
    return _private_redirect(back)


@router.post("/slack-connections/{connection_id}/channels")
async def slack_connection_update_channels(request: Request, connection_id: int):
    if connection_id <= 0:
        return HTMLResponse("Некорректный идентификатор", status_code=400)
    import re

    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.models import WorkspaceConnection
    from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize

    try:
        form = await _cloud_form(request, max_fields=3)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not _personal_access(request):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    if "slack" in await hidden_for_user(user):
        return HTMLResponse("Сервис недоступен", status_code=403)
    raw_channels = (form.get("channels") or "").strip()
    channel_ids: list[str] = []
    if raw_channels:
        for token in re.split(r"[\s,;]+", raw_channels):
            clean = token.strip().upper()
            if not clean:
                continue
            if not re.fullmatch(r"[CG][A-Z0-9]{2,30}", clean):
                add_flash(
                    request,
                    "error",
                    "Некорректный ID канала Slack. Используйте идентификаторы вида C01234567 или G01234567.",
                )
                return _private_redirect(_SLACK_SETTINGS)
            if clean not in channel_ids:
                channel_ids.append(clean)
        if len(channel_ids) > 50:
            add_flash(request, "error", "Можно указать не более 50 каналов Slack.")
            return _private_redirect(_SLACK_SETTINGS)
    set_current_user(user)
    try:
        with tenant_scope(tenant_id):
            async with async_session_maker() as session, session.begin():
                await _authorize(session, tenant_id, user.id, write=True)
                row = await session.scalar(
                    select(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.id == connection_id,
                        WorkspaceConnection.tenant_id == tenant_id,
                        WorkspaceConnection.owner_user_id == user.id,
                        WorkspaceConnection.provider_id == "slack",
                        WorkspaceConnection.is_active.is_(True),
                    )
                    .with_for_update()
                )
                if row is None:
                    add_flash(request, "error", "Активное подключение Slack не найдено.")
                    return _private_redirect(_SLACK_SETTINGS)
                cfg = dict(row.config or {})
                cfg["resources"] = channel_ids
                row.config = cfg
    except ConnectionDenied:
        return HTMLResponse("Недостаточно прав", status_code=403)
    add_flash(request, "success", f"Список разрешённых каналов Slack обновлён ({len(channel_ids)}).")
    return _private_redirect(_SLACK_SETTINGS)


@router.post("/slack-connections/{connection_id}/disconnect")
async def slack_connection_disconnect(request: Request, connection_id: int):
    if connection_id <= 0:
        return HTMLResponse("Некорректный идентификатор", status_code=400)
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.models import WorkspaceConnection, WorkspaceConnectionSecret
    from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize

    try:
        form = await _cloud_form(request, max_fields=2)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not _personal_access(request):
        return HTMLResponse("Недостаточно прав", status_code=403)
    tenant_id, user = scope
    set_current_user(user)
    try:
        with tenant_scope(tenant_id):
            async with async_session_maker() as session, session.begin():
                await _authorize(session, tenant_id, user.id, write=True)
                row = await session.scalar(
                    select(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.id == connection_id,
                        WorkspaceConnection.tenant_id == tenant_id,
                        WorkspaceConnection.owner_user_id == user.id,
                        WorkspaceConnection.provider_id == "slack",
                    )
                    .with_for_update()
                )
                if row is None:
                    add_flash(request, "error", "Подключение Slack не найдено.")
                    return _private_redirect(_SLACK_SETTINGS)
                row.is_active = False
                row.state = "disabled"
                secret = await session.get(WorkspaceConnectionSecret, row.id)
                if secret is not None:
                    secret.secret_encrypted = ""
    except ConnectionDenied:
        return HTMLResponse("Недостаточно прав", status_code=403)
    add_flash(request, "success", "Подключение Slack отключено, секреты удалены.")
    return _private_redirect(_SLACK_SETTINGS)


def _mail_oauth_back(provider_id: str, *, from_sources: bool = False) -> str:
    if from_sources:
        from app.integrations.oauth.source_return import SOURCES

        return SOURCES + "email"
    return f"{BACK}?tab=connections#conn-ws-{provider_id}"


@router.post("/mail-connections/{provider_id}/oauth/start")
async def mail_oauth_start(request: Request, provider_id: str):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import remember_source_return
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.connections.provider_oauth import (
        MAIL_OAUTH_PROVIDERS,
        ProviderOAuthError,
        start_provider_oauth,
    )

    if provider_id not in MAIL_OAUTH_PROVIDERS:
        return HTMLResponse("Неподдерживаемый провайдер почты", status_code=404)
    try:
        form = await _cloud_form(request, max_fields=2)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")) or not _personal_access(request):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    session_id = request.session.get(SESSION_ID_KEY)
    if not isinstance(session_id, str) or not session_id:
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    from_sources = request.query_params.get("from_sources") == "1"
    fallback = _mail_oauth_back(provider_id, from_sources=from_sources)
    try:
        connection_id = _connection_form_id(form.get("connection_id"))
    except ValueError:
        return HTMLResponse("Некорректный идентификатор подключения почты", status_code=400)
    if connection_id is not None and provider_id != "yandex_mail":
        return HTMLResponse("Некорректный идентификатор подключения почты", status_code=400)
    set_current_user(request.state.web_user)
    try:
        with tenant_scope(request.state.tenant_id):
            url = await start_provider_oauth(
                provider_id=provider_id,
                tenant_id=request.state.tenant_id,
                actor_id=request.state.web_user.id,
                session_id=session_id,
                connection_id=connection_id,
            )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    except ProviderOAuthError:
        label = "Яндекс ID" if provider_id == "yandex_mail" else "Mail.ru"
        add_flash(request, "error", f"Вход через {label} для почты пока не настроен на сервере.")
        return _private_redirect(fallback)
    if from_sources:
        remember_source_return(request, provider_id, url)
    return _private_redirect(url)


@router.get("/mail-connections/{provider_id}/oauth/callback")
async def mail_oauth_callback(request: Request, provider_id: str):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import consume_source_return
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.connections.provider_oauth import (
        MAIL_OAUTH_PROVIDERS,
        ProviderOAuthError,
        complete_mail_oauth,
    )

    if provider_id not in MAIL_OAUTH_PROVIDERS:
        return _private_redirect(f"{BACK}?tab=connections")
    session_id = request.session.get(SESSION_ID_KEY)
    states = request.query_params.getlist("state")
    codes = request.query_params.getlist("code")
    errors = request.query_params.getlist("error")
    if (
        not _personal_access(request)
        or not isinstance(session_id, str)
        or len(states) != 1
        or len(states[0]) > 256
        or (len(codes), len(errors)) not in {(1, 0), (0, 1)}
    ):
        add_flash(request, "error", "Сеанс подключения почты истёк. Повторите вход.")
        return _private_redirect(_mail_oauth_back(provider_id))
    from_sources = consume_source_return(request, provider_id, states[0])
    target = _mail_oauth_back(provider_id, from_sources=from_sources)
    set_current_user(request.state.web_user)
    try:
        with tenant_scope(request.state.tenant_id):
            result = await complete_mail_oauth(
                provider_id=provider_id,
                tenant_id=request.state.tenant_id,
                actor_id=request.state.web_user.id,
                session_id=session_id,
                state=states[0],
                code=codes[0] if codes else "",
                cancelled=errors == ["access_denied"],
            )
    except ProviderOAuthError as exc:
        if exc.code == "cancelled":
            add_flash(request, "info", "Вход в почтовый аккаунт отменён.")
        elif exc.code == "invalid_state":
            add_flash(request, "error", "Сеанс подключения почты истёк. Начните заново.")
        elif exc.code == "account_mismatch":
            add_flash(request, "error", "Выбран другой почтовый ящик. Восстанавливаемое подключение не изменено.")
        elif exc.code == "mail_check_failed":
            add_flash(request, "error", "Не удалось проверить IMAP. Предыдущее подключение сохранено.")
        else:
            add_flash(request, "error", "Не удалось подтвердить OAuth-подключение почты. Попробуйте ещё раз.")
    except ConnectionDenied:
        add_flash(request, "error", "Подключение почты недоступно в этом пространстве.")
    else:
        if result["state"] == "verified":
            add_flash(request, "success", f"Почта {result['email']} подключена через OAuth 2.0 и проверена.")
        else:
            add_flash(
                request,
                "info",
                f"Аккаунт {result['email']} сохранён через OAuth 2.0. Проверьте доступ IMAP в настройках почтового ящика.",
            )
    return _private_redirect(target)


@router.post("/calendar-connections/yandex/oauth/start")
async def yandex_calendar_oauth_start(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import SOURCES, remember_source_return
    from app.services.connections.provider_oauth import ProviderOAuthError, start_provider_oauth
    from app.services.planner.tasks import PlannerUnavailable

    try:
        form = await _cloud_form(request, max_fields=6)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    scope = _calendar_actor_scope(request)
    if scope is None or not perms_can(request, "plannertask", "create"):
        return HTMLResponse("Недостаточно прав", status_code=403)
    session_id = request.session.get(SESSION_ID_KEY)
    if not isinstance(session_id, str) or not session_id:
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    tenant_id, user = scope
    from_sources = request.query_params.get("from_sources") == "1"
    fallback = SOURCES + "yandex_calendar" if from_sources else _YCAL_SETTINGS
    from app.services.connections.provider_oauth import yandex_calendar_write_enabled

    access_mode = form.get("access_mode", "read_only")
    consent = form.get("write_consent")
    if access_mode == "read_write":
        if consent != "on" or not yandex_calendar_write_enabled():
            add_flash(request, "error", "Для записи событий нужен доступ на запись и ваше согласие.")
            return _private_redirect(fallback)
    elif access_mode != "read_only" or consent is not None:
        add_flash(request, "error", "Проверьте выбранный режим доступа к календарю.")
        return _private_redirect(fallback)
    try:
        connection_id = _connection_form_id(form.get("connection_id"))
    except ValueError:
        return HTMLResponse("Некорректный идентификатор подключения календаря", status_code=400)
    setup = (access_mode, "")
    if "create_handle" in form:
        if set(form) != {"_csrf", "create_handle"} or not 1 <= len(form["create_handle"]) <= 64:
            return HTMLResponse("Некорректная форма", status_code=400)
        setup = ("new_calendar", form["create_handle"])
    elif connection_id is None and form.get("choose") == "1" and access_mode == "read_only":
        setup = ("choose_calendar", "")
    set_current_user(user)
    try:
        with tenant_scope(tenant_id):
            url = await start_provider_oauth(
                provider_id="yandex_calendar",
                tenant_id=tenant_id,
                actor_id=user.id,
                session_id=session_id,
                connection_id=connection_id,
                setup=setup,
            )
    except ProviderOAuthError as exc:
        _calendar_oauth_notice(request, exc.code)
        return _private_redirect(fallback)
    except (PlannerUnavailable, PermissionError):
        _calendar_oauth_notice(request, "connection_denied")
        return _private_redirect(fallback)
    if from_sources:
        remember_source_return(request, "yandex_calendar", url)
    return _private_redirect(url)


@router.get("/calendar-connections/yandex/oauth/callback")
async def yandex_calendar_oauth_callback(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import SOURCES, consume_source_return
    from app.services.connections.provider_oauth import ProviderOAuthError, complete_yandex_calendar_oauth
    from app.services.planner.tasks import PlannerUnavailable

    scope = _calendar_actor_scope(request)
    session_id = request.session.get(SESSION_ID_KEY)
    states = request.query_params.getlist("state")
    codes = request.query_params.getlist("code")
    errors = request.query_params.getlist("error")
    if (
        scope is None
        or not perms_can(request, "plannertask", "create")
        or not isinstance(session_id, str)
        or len(states) != 1
        or len(states[0]) > 256
        or (len(codes), len(errors)) not in {(1, 0), (0, 1)}
    ):
        add_flash(request, "error", "Сеанс подключения Яндекс Календаря истёк. Повторите вход.")
        return _private_redirect(_YCAL_SETTINGS)
    tenant_id, user = scope
    from_sources = consume_source_return(request, "yandex_calendar", states[0])
    target = SOURCES + "yandex_calendar" if from_sources else _YCAL_SETTINGS
    set_current_user(user)
    try:
        with tenant_scope(tenant_id):
            result = await complete_yandex_calendar_oauth(
                tenant_id=tenant_id,
                actor_id=user.id,
                session_id=session_id,
                state=states[0],
                code=codes[0] if codes else "",
                cancelled=errors == ["access_denied"],
                from_sources=from_sources,
            )
    except ProviderOAuthError as exc:
        _calendar_oauth_notice(request, exc.code)
    except (PlannerUnavailable, PermissionError):
        _calendar_oauth_notice(request, "connection_denied")
    else:
        _clear_yandex_calendar_discovery(tenant_id, user.id)
        if not result.get("picker"):
            from app.services.calendar import yandex_picker

            yandex_picker.clear(tenant_id=tenant_id, actor_id=user.id, session_id=session_id)
            add_flash(request, "success", "Яндекс Календарь подключён.")
    return _private_redirect(target)


def _calendar_picker_context(request, tenant_id, actor_id, provider="yandex_calendar"):
    from app.admin.csrf import SESSION_ID_KEY
    from app.services.calendar import yandex_picker

    session_id = request.session.get(SESSION_ID_KEY)
    if not session_id:
        return None
    if provider == "google_calendar":
        from app.services.calendar.google_picker import binding

        active = yandex_picker.current(**binding(tenant_id, actor_id, session_id))
    else:
        active = yandex_picker.current(tenant_id=tenant_id, actor_id=actor_id, session_id=session_id)
    if not active:
        return None
    handle, grant = active
    return {
        "handle": handle,
        "labels": [label for _, label in grant.calendars],
        "write_consent": grant.write_consent,
        "creating": bool(grant.create_bundle),
    }


def _calendar_oauth_notice(request, code):
    messages = {
        "cancelled": "Вход через Яндекс ID отменён.",
        "invalid_state": "Сеанс подключения истёк. Начните вход заново.",
        "client_changed": "Настройки входа изменились. Подключите календарь заново.",
        "calendar_write_disabled": "Запись событий сейчас отключена. Подключите календарь для чтения.",
        "calendar_not_writable": "Выберите календарь, в котором можно создавать события.",
        "calendar_reselect": "Подключите календарь заново и выберите его основным. Старое подключение сохранится.",
        "not_configured": "Вход через Яндекс ID для Календаря пока не настроен на сервере.",
        "calendar_already_connected": "Этот календарь уже подключён. Выберите его в списке.",
        "calendar_name_invalid": "Укажите название календаря.",
        "calendar_create_refused": "Яндекс не разрешил создать календарь.",
        "calendar_create_uncertain": "Не удалось подтвердить создание. Проверьте список календарей перед повтором.",
        "calendar_created_unlinked": "Календарь создан. Подключите его из списка в том же аккаунте Яндекса.",
        "calendar_not_found": "Календарь недоступен. Проверьте выбранный аккаунт Яндекса.",
        "calendar_discovery_failed": "Яндекс не вернул список календарей. Повторите подключение позже.",
        "calendar_rate_limited": "Яндекс временно ограничил запросы. Попробуйте позже.",
        "connection_denied": "Нет доступа к подключению календаря в этом пространстве.",
        "unexpected_scope": "Для подключения разрешите просмотр календарей и событий в Яндексе.",
        "reauth": "Яндекс не разрешил чтение календарей. Проверьте доступ и войдите заново.",
        "token_exchange_failed": "Яндекс не подтвердил код входа. Начните вход заново.",
    }
    kind = "info" if code in {"cancelled", "calendar_already_connected"} else "error"
    add_flash(request, kind, messages.get(code, "Не удалось завершить вход. Повторите подключение Яндекс Календаря."))


@router.post("/calendar-connections/yandex/pick")
async def yandex_calendar_pick(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import SOURCES
    from app.integrations.oauth.state import OAuthStateError
    from app.services.calendar import yandex_picker
    from app.services.connections.provider_oauth import (
        ProviderOAuthError,
        create_and_connect_yandex_calendar,
        retry_yandex_calendar_discovery,
        save_yandex_calendar,
    )
    from app.services.planner.tasks import PlannerUnavailable

    scope = _calendar_actor_scope(request)
    session_id = request.session.get(SESSION_ID_KEY)
    try:
        form = await _cloud_form(request, max_fields=4)
        choice = form.get("choice", "")
        fields = {"_csrf", "handle", "choice"}
        if choice == "create":
            fields.add("name")
        if set(form) != fields or len(form["handle"]) > 64:
            raise ValueError
        if choice not in {"cancel", "retry", "create"} and not (
            choice.isascii() and choice.isdecimal() and len(choice) <= 5
        ):
            raise ValueError
    except ValueError:
        return HTMLResponse("Некорректный выбор календаря", status_code=400)
    if (
        not scope
        or not session_id
        or not perms_can(request, "plannertask", "create")
        or not ensure_csrf(request, form["_csrf"])
    ):
        return HTMLResponse("Доступ запрещён", status_code=403)
    tenant_id, user = scope
    target = _YCAL_SETTINGS
    try:
        grant = yandex_picker.consume(form["handle"], tenant_id=tenant_id, actor_id=user.id, session_id=session_id)
        if grant.from_sources:
            target = SOURCES + "yandex_calendar"
        if choice == "cancel":
            _calendar_oauth_notice(request, "cancelled")
            return _private_redirect(target)
        set_current_user(user)
        with tenant_scope(tenant_id):
            if choice == "retry":
                await retry_yandex_calendar_discovery(grant)
                return _private_redirect(target)
            if choice == "create":
                await create_and_connect_yandex_calendar(grant, form["name"])
            else:
                await save_yandex_calendar(grant, int(choice))
    except OAuthStateError:
        _calendar_oauth_notice(request, "invalid_state")
    except ProviderOAuthError as exc:
        _calendar_oauth_notice(request, exc.code)
    except (PlannerUnavailable, PermissionError):
        _calendar_oauth_notice(request, "connection_denied")
    else:
        add_flash(request, "success", "Яндекс Календарь подключён.")
    return _private_redirect(target)


@router.post("/slack-connections/oauth/start")
async def slack_oauth_start(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import SOURCES, remember_source_return
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.connections.provider_oauth import ProviderOAuthError, start_provider_oauth

    try:
        form = await _cloud_form(request, max_fields=2)
    except ValueError:
        return HTMLResponse("Некорректная форма", status_code=400)
    if not ensure_csrf(request, form.get("_csrf", "")) or not _personal_access(request):
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    session_id = request.session.get(SESSION_ID_KEY)
    if not isinstance(session_id, str) or not session_id:
        return HTMLResponse("Недостаточно прав или сессия истекла", status_code=403)
    from_sources = request.query_params.get("from_sources") == "1"
    fallback = SOURCES + "slack" if from_sources else _SLACK_SETTINGS
    set_current_user(request.state.web_user)
    try:
        with tenant_scope(request.state.tenant_id):
            url = await start_provider_oauth(
                provider_id="slack",
                tenant_id=request.state.tenant_id,
                actor_id=request.state.web_user.id,
                session_id=session_id,
            )
    except ConnectionDenied:
        return HTMLResponse("Подключение недоступно", status_code=403)
    except ProviderOAuthError:
        add_flash(request, "error", "Подключение Slack через OAuth 2.0 пока не настроено на сервере.")
        return _private_redirect(fallback)
    if from_sources:
        remember_source_return(request, "slack", url)
    return _private_redirect(url)


@router.get("/slack-connections/oauth/callback")
async def slack_oauth_callback(request: Request):
    from app.admin.csrf import SESSION_ID_KEY
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.integrations.oauth.source_return import SOURCES, consume_source_return
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.services.connections.provider_oauth import ProviderOAuthError, complete_slack_oauth

    session_id = request.session.get(SESSION_ID_KEY)
    states = request.query_params.getlist("state")
    codes = request.query_params.getlist("code")
    errors = request.query_params.getlist("error")
    if (
        not _personal_access(request)
        or not isinstance(session_id, str)
        or len(states) != 1
        or len(states[0]) > 256
        or (len(codes), len(errors)) not in {(1, 0), (0, 1)}
    ):
        add_flash(request, "error", "Сеанс подключения Slack истёк. Начните подключение заново.")
        return _private_redirect(_SLACK_SETTINGS)
    from_sources = consume_source_return(request, "slack", states[0])
    target = SOURCES + "slack" if from_sources else _SLACK_SETTINGS
    set_current_user(request.state.web_user)
    try:
        with tenant_scope(request.state.tenant_id):
            result = await complete_slack_oauth(
                tenant_id=request.state.tenant_id,
                actor_id=request.state.web_user.id,
                session_id=session_id,
                state=states[0],
                code=codes[0] if codes else "",
                cancelled=errors == ["access_denied"],
            )
    except ProviderOAuthError as exc:
        if exc.code == "cancelled":
            add_flash(request, "info", "Подключение Slack отменено.")
        elif exc.code == "invalid_state":
            add_flash(request, "error", "Сеанс подключения Slack истёк. Повторите попытку.")
        else:
            add_flash(request, "error", "Не удалось подтвердить OAuth-подключение Slack.")
    except ConnectionDenied:
        add_flash(request, "error", "Подключение Slack недоступно в этом пространстве.")
    else:
        add_flash(request, "success", f"Рабочее пространство Slack ({result['hostname']}) подключено.")
    return _private_redirect(target)
