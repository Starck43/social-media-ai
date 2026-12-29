"""P22-T31: the legacy admin analytics pages are removed, their URLs only redirect.

Prepared ASGI routing test: neither the redirect nor these assertions touch the
database or a template, so the module runs without the test schema.
"""

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app, create_application

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/topic-chains"])
@pytest.mark.parametrize("factory", [lambda: app, create_application], ids=["singleton", "factory"])
async def test_legacy_analytics_urls_redirect_to_the_product_entry(factory, path: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=factory()), base_url="http://testserver") as client:
        result = await client.get(path, follow_redirects=False)
    assert result.status_code == 301
    assert result.headers["location"] == "/web/"


def test_no_route_serves_the_legacy_analytics_paths() -> None:
    paths = {getattr(route, "path", "") for route in app.routes}
    assert not {path for path in paths if path.startswith("/dashboard")}


@pytest.mark.parametrize(
    "relative",
    [
        "app/templates/analytics_dashboard.html",
        "app/templates/topic_chains_dashboard.html",
        "app/templates/dashboard_topic_chains.html.unused",
        "app/static/js/dashboard.js",
        "app/static/css/dashboard.css",
    ],
)
def test_the_legacy_dashboard_assets_are_deleted(relative: str) -> None:
    assert not (ROOT / relative).exists(), relative
