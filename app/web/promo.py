"""Public, read-only AI Assistant presentation."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.models.tenancy.tenant import Tenant

from .deps import templates
from .plan_display import plan_labels, plan_table
from .promo_routes import PROMO_EXAMPLE, PROMO_HOME, PROMO_TARIFFS

router = APIRouter(include_in_schema=False)


def _page(request: Request, page: str, **context: object) -> HTMLResponse:
    user = getattr(request.state, "web_user", None)
    # Pass the label only. This shell does not read user/workspace resources,
    # issue CSRF tokens, consume app flashes or run the private nav dependency.
    return templates.TemplateResponse(
        request=request,
        name=f"web/promo/{page}.html",
        context={
            "promo_page": page,
            "promo_username": user.username if user is not None else None,
            "promo_example_href": PROMO_EXAMPLE,
            "promo_tariffs_href": PROMO_TARIFFS,
            **context,
        },
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie", "Referrer-Policy": "same-origin"},
    )


@router.api_route(PROMO_HOME, methods=["GET", "HEAD"], response_class=HTMLResponse, name="promo_home")
async def home(request: Request) -> HTMLResponse:
    return _page(request, "home")


@router.api_route(PROMO_EXAMPLE, methods=["GET", "HEAD"], response_class=HTMLResponse, name="promo_example")
async def example(request: Request) -> HTMLResponse:
    return _page(request, "example")


@router.api_route(PROMO_TARIFFS, methods=["GET", "HEAD"], response_class=HTMLResponse, name="promo_tariffs")
async def tariffs(request: Request) -> HTMLResponse:
    public_keys = {
        "max_sources",
        "max_tasks",
        "max_scenarios",
        "max_channels",
        "max_team_members",
        "retention_days",
        "daily_cost_limit",
    }
    return _page(
        request,
        "tariffs",
        plans=Tenant.PLANS,
        plan_labels=plan_labels(),
        plan_rows=[row for row in plan_table() if row["key"] in public_keys],
    )
