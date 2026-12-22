"""Browser-local workspace preference. Membership, not this hint, grants access."""

from starlette.requests import Request
from starlette.responses import RedirectResponse

COOKIE = "web_last_workspace"
MAX_AGE = 365 * 24 * 60 * 60


def remember_workspace(request: Request, response: RedirectResponse, user_id: int, tenant_id: int):
    request.session["app_tenant_id"] = tenant_id
    response.set_cookie(
        COOKIE,
        f"{user_id}:{tenant_id}",
        max_age=MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


def preferred_workspace(request: Request, user_id: int | None, ids: list[int]) -> int | None:
    if not ids:
        return None
    selected = request.session.get("app_tenant_id")
    if selected in ids:
        return selected
    hint = request.cookies.get(COOKIE) if user_id is not None else None
    return next((tenant_id for tenant_id in ids if hint == f"{user_id}:{tenant_id}"), ids[0])
