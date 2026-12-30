"""Shared helpers for `/app` HTML routes: rendering, flash messages, CSRF.

`render()` injects the UI context built by `TenantUIMiddleware` (user,
memberships, active workspace) plus a fresh CSRF token and pending flashes,
so templates never call into session internals.
"""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.config import settings
from app.models import Tenant
from app.types import ActionType

from .nav import MOBILE_NAV_ITEMS, NAV_ITEMS, allows
from .result_answers import describe as result_answer_view

_j2_env = Environment(
    loader=FileSystemLoader(str(Path(__file__).resolve().parent / "templates"), encoding="UTF-8"),
    extensions=["jinja2.ext.do"],
    # Stored names, prompts and errors are text, never template-authored HTML.
    autoescape=select_autoescape(("html", "htm", "xml"), default_for_string=True),
    auto_reload=True,  # recompile templates on change
)
templates = Jinja2Templates(env=_j2_env)
templates.env.globals["result_answer_view"] = result_answer_view
# Keep Cyrillic readable in the HTML source: |tojson escapes non-ASCII to \uXXXX
# by default, which turns every reply into escape noise in the markup.
# `<`, `>`, `&` and `'` are still escaped by Jinja's htmlsafe_json_dumps.
templates.env.policies["json.dumps_kwargs"] = {"sort_keys": True, "ensure_ascii": False}


def plural(n: int, one: str, few: str, many: str) -> str:
    """Russian count form: 1 запись / 2 записи / 5 записей.

    Lives here rather than in one page because every count in the UI needs it,
    and a handwritten conditional in a template gets it wrong the same way
    every time (there is no simple `n == 1` rule in Russian).
    """
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def human_choice_label(value: Any) -> str:
    """Plain labels for native select options, which cannot render inline SVG."""
    text = str(value or "")
    return "".join(
        c
        for c in text
        if not (0x1F000 <= ord(c) <= 0x1FAFF or 0x2600 <= ord(c) <= 0x27BF or ord(c) in (0xFE0F, 0x200D))
    ).strip()


def human_datetime(value: Any, *, empty: str = "—", tz: str = "Europe/Moscow") -> str:
    """Render a timestamp the way a person reads it: `сегодня, 14:30`.

    The pages had five handwritten `strftime` formats between them — a task
    list showing `01.10.2026 09:00` next to a digest list showing `01.10 09:00`
    for the same kind of event. One filter keeps them comparable, and "сегодня"
    answers the only question a reader has about a recent run.

    Accepts `datetime`, `date` and `None`; naive values are read as UTC so the
    output does not depend on the server's local zone. UTC times are converted
    to the caller's timezone (default: Europe/Moscow) so the displayed clock
    matches the user's wall clock.
    """
    if value is None:
        return empty
    if isinstance(value, datetime):
        # Naive → UTC; then convert to the tenant's zone.
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        try:
            tzinfo = ZoneInfo(tz)
        except Exception:
            tzinfo = timezone.utc
        moment = moment.astimezone(tzinfo)
        today = datetime.now(tzinfo).date()
        if moment.date() == today:
            return f"сегодня, {moment:%H:%M}"
        if moment.date() == today - timedelta(days=1):
            return f"вчера, {moment:%H:%M}"
        return moment.strftime("%d.%m.%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    return str(value)


templates.env.filters["human_dt"] = human_datetime
templates.env.globals["plural"] = plural
templates.env.filters["ui_label"] = human_choice_label


def static_v(path: str) -> str:
    """Static URL carrying the file's mtime as a cache-buster.

    StaticFiles sends no Cache-Control, so browsers heuristic-cache
    stylesheets and scripts: an edited chat.css keeps painting the old
    composer until a hard refresh. The mtime changes with the file, so a
    normal reload picks the new one up.
    """
    root = Path(__file__).resolve().parents[1] / "static"
    try:
        version = int((root / path).stat().st_mtime)
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


templates.env.globals["static_v"] = static_v


def add_flash(request: Request, kind: str, text: str) -> None:
    """Queue a one-shot message (kinds: success | error | info)."""
    flashes = request.session.get("_flashes", [])
    flashes.append({"kind": kind, "text": text})
    request.session["_flashes"] = flashes


def pop_flashes(request: Request) -> list[dict[str, str]]:
    flashes = request.session.get("_flashes", [])
    if flashes:
        request.session["_flashes"] = []
    return flashes


def csrf_token(request: Request) -> str:
    return request.app.state.csrf_manager.generate_token()


def ensure_csrf(request: Request, token: str | None) -> bool:
    manager = getattr(request.app.state, "csrf_manager", None)
    return manager is not None and manager.verify_token(token or "")


def safe_next(raw: str | None) -> str | None:
    """Only same-site /app paths survive, so `?next=` cannot become an open redirect."""
    if raw and raw.startswith("/app") and not raw.startswith("//"):
        return raw
    return None


async def tenant_filter_context(request: Request, is_superuser: bool) -> tuple[int | None, list]:
    """Resolve the superuser tenant filter (`?tenant_id=`) + tenant list.

    Returns `(filter_tenant_id, tenants)`. A regular user gets `(None, [])` —
    they always see their own tenant. A superuser may narrow to one tenant;
    `tenants` powers the dropdown.
    """
    return None, []


def action_tenant_id(request: Request, posted_tenant_id: int | None = None) -> int | None:
    """Resolve the workspace a superuser action should act on.

    A superuser's active workspace (`request.state.tenant_id`) is independent of
    the `?tenant_id=` list filter. POST forms carry the selected tenant as a
    hidden field so that create/toggle/run/delete act on the workspace the user
    is *viewing*, not the one they happen to have active. A regular user always
    acts on their own active workspace.
    """
    user = getattr(request.state, "web_user", None)
    if False:
        return posted_tenant_id
    return getattr(request.state, "tenant_id", None)


def guard_web(
    request: Request,
    model_name: str,
    action: ActionType | str,
    *,
    back: str,
    reason: str = "Недостаточно прав для этого действия",
) -> RedirectResponse | None:
    """Gate a mutation: None when the caller may act, else flash + redirect to `back`.

    Hiding a button in the template is not a check — every POST handler calls
    this first. The rule lives in `app/web/perms.py` (workspace owner or the
    platform role's model rights; superusers pass).
    """
    perms = getattr(request.state, "web_perms", None)
    if perms is not None and perms.can(model_name, action):
        return None
    add_flash(request, "error", reason)
    return RedirectResponse(back, status_code=302)


def guard_superuser(
    request: Request,
    *,
    back: str,
    reason: str = "Недостаточно прав для этого действия",
) -> RedirectResponse | None:
    """Refuse legacy platform-only sections in the ordinary workspace web UI.

    `guard_web` answers "may this caller do this to this model?"; some pages — the
    billing exposure report — are operator-only whatever the model rights say, so the question
    is *who* the caller is rather than *what* they may do. Same rule as
    everywhere else: hiding the nav item is not a check, so every route of the
    section calls this first (after CSRF, so an expired session still says so).
    """
    perms = getattr(request.state, "web_perms", None)
    if perms is not None and perms.is_superuser_role:
        return None
    add_flash(request, "error", reason)
    return RedirectResponse(back, status_code=302)


def perms_can(request: Request, model_name: str, action: ActionType | str) -> bool:
    """The same rule as `guard_web`, as a plain boolean.

    For the server side of a page: a delete confirmation that warns about the
    cascade should not be rendered for someone who cannot delete, and a template
    `perms` check alone would not stop the POST from being described. Returns
    False when the request carries no `WebPerms` — fail closed.
    """
    perms = getattr(request.state, "web_perms", None)
    return perms is not None and perms.can(model_name, action)


def _visible_nav(items: tuple, perms: Any, admin_plus: bool) -> tuple:
    # Default-off file catalog stays hidden from sidebar nav so users never hit a dead 404 entry.
    return tuple(
        item for item in items if allows(item, perms) and (item.key != "files" or settings.FILE_CATALOG_UI_ENABLED)
    )


def member_level(request: Request) -> Any:
    """The caller's access level in the active workspace (`member_roles.MemberRole`), or None."""
    from app.services.tenancy import member_roles

    tenant_id = getattr(request.state, "tenant_id", None)
    memberships = getattr(request.state, "memberships", []) or []
    membership = next((m for m in memberships if m.tenant_id == tenant_id), None)
    if membership is None:
        return None
    key = member_roles.key_of(membership)
    return member_roles.BY_KEY.get(key) if key else None


def render_section_denied(request: Request, item: Any):
    """403 page for a section the caller's workspace role does not open."""
    return render(
        request,
        "web/section_denied.html",
        status_code=403,
        section=item.key,
        denied_section=item.label,
    )


async def pending_approvals_badge(request: Request) -> None:
    """F5: populate the header/nav badge on every authenticated `/app` page.

    The count comes from the same authorized projection the inbox list uses, so
    it can never exceed what this viewer may open, and it walks every page so a
    long queue is not undercounted. Anything unexpected leaves the badge at zero
    rather than failing the page.
    """
    request.state.pending_approvals_count = 0
    if request.method not in {"GET", "HEAD"}:
        return
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" not in accept or "application/json" in accept:
        return
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    perms = getattr(request.state, "web_perms", None)
    if user is None or type(tenant_id) is not int or tenant_id <= 0 or perms is None:
        return
    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope
    from app.services.commands import approval_inbox

    try:
        set_current_user(user)
        with tenant_scope(tenant_id):
            request.state.pending_approvals_count = await approval_inbox.count_pending(perms=perms)
    except Exception:
        request.state.pending_approvals_count = 0


def request_timezone(request: Request) -> str:
    """Timezone for human_dt: the tenant's own zone or the global default."""
    tenant_tz = getattr(request.state, "tenant", None)
    if tenant_tz is None:
        tenant_tz = getattr(request.state, "_tenant_tz", "Europe/Moscow")
    if isinstance(tenant_tz, Tenant):
        tenant_tz = tenant_tz.timezone or "Europe/Moscow"
    return tenant_tz or "Europe/Moscow"


def render(request: Request, name: str, status_code: int = 200, **extra: Any):
    perms = getattr(request.state, "web_perms", None)
    admin_plus = perms is not None and perms.is_superuser_role
    tenant_tz = request_timezone(request)
    unavailable = []
    if getattr(request.state, "web_user", None):
        from app.web.settings_connector_cards import connector_readiness

        unavailable = [key for key, configured in connector_readiness().items() if not configured]

    context: dict[str, Any] = {
        "unconfigured_connectors": unavailable,
        "file_catalog_enabled": settings.FILE_CATALOG_UI_ENABLED,
        "task_outcome_toast_ms": settings.TASK_OUTCOME_TOAST_SECONDS * 1000,
        "account_limits_enabled": settings.USER_SERVICE_PLANS_ENABLED or settings.PERSONAL_BILLING_ENABLED,
        "user": getattr(request.state, "web_user", None),
        "memberships": getattr(request.state, "memberships", []) or [],
        "workspaces": getattr(request.state, "workspaces", []) or [],
        "tenant": getattr(request.state, "tenant", None),
        "unread_notifications": getattr(request.state, "unread_notifications", 0) or 0,
        "pending_approvals_count": getattr(request.state, "pending_approvals_count", 0) or 0,
        # Personal connections this person must act on; empty in a healthy setup.
        "connection_alerts": getattr(request.state, "connection_alerts", []) or [],
        "perms": perms,
        # Access level in the active workspace: pages explain what it allows.
        "member_level": member_level(request),
        # Navigation uses only the active membership's resource permissions.
        "nav": _visible_nav(NAV_ITEMS, perms, admin_plus),
        "mobile_nav": _visible_nav(MOBILE_NAV_ITEMS, perms, admin_plus),
        "csrf": csrf_token(request),
        "flashes": pop_flashes(request),
        "path": request.url.path,
        # Tier names, for `plan_badge` on any page. A constant of the deployment,
        # not per-request state, so it belongs here rather than in every handler
        # that might render a badge.
        "plan_labels": {plan: Tenant.PLAN_LIMITS[plan]["label"] for plan in Tenant.PLANS},
        # Timezone for the human_dt filter — templates use {{ value|human_dt(tz=_tz) }}
        "_tz": tenant_tz,
    }
    context.update(extra)
    section_key = context.get("section")
    if isinstance(section_key, str) and "section_services" not in context:
        from .section_services import section_panel_meta

        for key, value in section_panel_meta(section_key).items():
            context.setdefault(key, value)
        context.setdefault("connector_states", {})
    # The browser folder dialog shares the signed-in shell. Only our local
    # scripts and the explicitly pinned shell libraries can run alongside it.
    nonce = secrets.token_urlsafe(24) if context.get("user") and context.get("tenant") else None
    context["shell_nonce"] = nonce
    frame_policy = ""
    if name in {"web/login.html", "web/register.html", "web/social_reauth.html", "web/settings.html"}:
        from app.services.auth.social_login import widget_origins

        origins = widget_origins()
        if origins and str(request.base_url).rstrip("/") == origins[0]:
            context["social_widget_origin"] = origins[1]
            frame_policy = f"; frame-src 'self' {origins[1]}"
    response = templates.TemplateResponse(request=request, name=name, context=context, status_code=status_code)
    if nonce:
        response.headers["Referrer-Policy"] = "no-referrer"
        # Alpine evaluates expressions. Existing inline form handlers are allowed
        # separately from script elements. Embedded task chat is same-origin.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'self'; "
            f"script-src 'self' 'nonce-{nonce}' 'unsafe-eval'; script-src-attr 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; "
            f"media-src 'self' blob: https:; connect-src 'self'{frame_policy}"
        )
    response.headers["Cache-Control"] = "private, no-store"
    return response
