"""Real Cases forms, links and decisions on a disposable PostgreSQL fixture.

Only identity bootstrapping and the browser-to-ASGI transport are test-owned;
HTML, form handling, CSRF, state, catalog/command writes and redirects are real.
"""

import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.admin.csrf import CSRFTokenManager
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.web.cases import router
from tests.web.test_p22_t94_f7_case_approval_db import personal_world, quote_case  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.mark.parametrize("width,theme", [(1440, "light"), (390, "dark")])
async def test_reopen_and_review_in_browser(quote_case, width, theme):  # noqa: F811
    from playwright.async_api import async_playwright, expect

    world, tenant, case_id, offers = quote_case
    app = FastAPI()
    app.include_router(router, prefix="/web")
    app.add_middleware(SessionMiddleware, secret_key="Synthetic session only")
    app.state.csrf_manager = CSRFTokenManager("F7 fixture CSRF")
    static = Path("app/static").resolve()
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.middleware("http")
    async def fixture_identity(request, call_next):
        with tenant_scope(tenant), permission_scope(world.users[0], is_owner=True):
            return await call_next(request)

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://case.test") as client,
        async_playwright() as pw,
    ):
        browser = await pw.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH") or shutil.which("chromium") or None, args=["--no-sandbox"]
        )
        page = await browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme)
        writes = []

        async def route(r):
            parsed = urlsplit(r.request.url)
            if parsed.netloc != "case.test":
                return await r.abort()
            if parsed.path.startswith("/static/"):
                asset = (static / parsed.path.removeprefix("/static/")).resolve()
                if asset.is_relative_to(static) and asset.is_file():
                    return await r.fulfill(path=asset)
                return await r.abort()
            if not parsed.path.startswith("/web/cases/"):
                return await r.abort()
            if r.request.method == "POST":
                writes.append(parsed.path)
            resp = await client.request(
                r.request.method, r.request.url, content=r.request.post_data_buffer, headers=r.request.headers
            )
            headers = {
                k: v for k, v in resp.headers.items() if k not in ("content-length", "set-cookie", "content-encoding")
            }
            return await r.fulfill(status=resp.status_code, headers=headers, body=resp.content)

        await page.route("**/*", route)
        try:
            url = f"http://case.test/web/cases/{case_id}/comparisons?boundary=cloud"
            await page.goto(url)
            assert writes == []
            await page.locator('[name="sku"]').fill("TEST-SKU")
            await page.locator('[name="quantity"]').fill("7")
            for i, o in enumerate(offers[:2]):
                await page.locator(f'[name="pin_{i}"]').select_option(f"{o.document_id}:{o.revision_id}")
                await page.locator(f'[name="supplier_{i}"]').fill(o.supplier)
                await page.locator(f'[name="pack_{i}"]').fill(str(o.units_per_pack))
                await page.locator(f'[name="price_{i}"]').fill(str(o.pack_price))
                await page.locator(f'[name="vat_{i}"]').select_option("with_vat")
                await page.locator(f'[name="vat_rate_{i}"]').fill("20")
            await page.get_by_role("button", name="Сохранить и сравнить").click()
            result = page.get_by_role("region", name="Результат сравнения")
            await expect(result).to_contain_text("5600.00")
            await expect(result).to_contain_text("11520.00")
            assert "comparison_id=" in page.url
            saved = page.url
            await page.reload()
            await expect(result).to_contain_text("8400.00")
            await expect(result).to_contain_text(f"ревизия №{offers[0].revision_id}")
            assert page.url == saved
            await result.get_by_role("button", name="Передать эту версию на согласование").click()
            await expect(result).to_contain_text("На рассмотрении")
            await result.get_by_role("button", name="Согласовать этот расчёт").focus()
            await page.keyboard.press("Enter")
            await expect(result).to_contain_text("Согласовано")
            assert await page.locator("main").evaluate("(e) => e.scrollWidth <= e.clientWidth + 1")
            assert len(writes) == 3 and writes[-1].endswith("/approve")
        finally:
            await browser.close()
