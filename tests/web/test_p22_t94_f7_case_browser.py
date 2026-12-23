"""Real Cases forms, links and decisions on a disposable PostgreSQL fixture.

Only identity bootstrapping is test-owned. HTML, native form POST/303/GET,
CSRF, state, catalog/command writes and navigation use the loopback ASGI app.
"""

import asyncio
import os
import shutil
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.admin.csrf import CSRFTokenManager
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.web.cases import router
from tests.web.test_p22_t94_f7_case_approval_db import personal_world, quote_case  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@asynccontextmanager
async def local_origin(app):
    # Chromium must follow the actual 303, rather than an intercepted/fabricated page.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", proxy_headers=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Loopback fixture stopped before serving")
                    await asyncio.sleep(0.02)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)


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

    traffic = []

    @app.middleware("http")
    async def fixture_identity(request, call_next):
        with tenant_scope(tenant), permission_scope(world.users[0], is_owner=True):
            response = await call_next(request)
            traffic.append((request.method, request.url.path, response.status_code))
            return response

    async with local_origin(app) as origin, async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH") or shutil.which("chromium") or None, args=["--no-sandbox"]
        )
        page = await browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme)

        async def route(r):
            if urlsplit(r.request.url).netloc != urlsplit(origin).netloc:
                return await r.abort()
            return await r.continue_()

        await page.route("**/*", route)
        try:
            url = f"{origin}/web/cases/{case_id}/comparisons?boundary=cloud"
            await page.goto(url)
            assert not any(m == "POST" for m, _, _ in traffic)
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
            navigations = [(m, path, status) for m, path, status in traffic if path.startswith("/web/cases/")]
            posts = [i for i, (method, _, _) in enumerate(navigations) if method == "POST"]
            assert len(posts) == 3 and navigations[posts[-1]][1].endswith("/approve")
            for i in posts:
                assert navigations[i][2] == 303
                assert navigations[i + 1] == ("GET", f"/web/cases/{case_id}/comparisons", 200)
        finally:
            await browser.close()
