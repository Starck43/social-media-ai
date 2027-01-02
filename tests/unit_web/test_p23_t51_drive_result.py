"""Use the shared run controls in Chromium against both providers’ actual form endpoints."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib.util import find_spec
from unittest.mock import AsyncMock, call
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright, expect

from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
from app.web import task_disk_create as disk
from app.web.deps import templates

__source_only__ = True

HAS_T49 = (
    find_spec("app.services.file_workspace.drive_tasks") is not None
    or find_spec("tests.unit_services.test_p23_t49_google_tasks") is not None
)
if HAS_T49:
    from app.services.file_workspace.drive_tasks import drive_summaries
    from tests.unit_services.test_p23_t49_google_tasks import IDENTITY
    from tests.unit_services.test_p23_t49_google_tasks import environment as _environment
    from tests.unit_services.test_p23_t49_google_tasks import execute
    from tests.unit_services.test_p23_t49_google_tasks import slot as _slot

    # Reuse T49's worker and the same shared, network-free Drive transport.
    slot = _slot
    drive_case = _environment
BASE = "https://fixture.test"
TASK = "/web/tasks/1011"
RESULTS = TASK + "/results?run_id=90"


def _app():
    app = FastAPI()
    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    app.include_router(disk.router, prefix="/web")
    app.state.csrf_manager = CSRFTokenManager("fixture-session-key")

    @app.middleware("http")
    async def session(request, call_next):
        request.scope["session"] = {SESSION_ID_KEY: "test-session"}
        return await call_next(request)

    return app


@asynccontextmanager
async def _run_page(state=None):
    app = _app()
    token = app.state.csrf_manager.generate_token(session_id="test-session")
    history = templates.env.get_template("web/_task_run_history.html").render(
        task_id=1011,
        csrf=token,
        receipts=[
            dict(
                run_id=90, status="done", can_create_disk_file=True, effective_at=datetime.now(timezone.utc), phases=[]
            )
        ],
    )
    results = templates.env.get_template("web/_task_results_content.html")

    async def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.test" or req.resource_type != "document":
            return await route.abort()
        if url.path == TASK:
            body = history
        elif state is not None and req.url == BASE + RESULTS:
            reviews = await drive_summaries(state.session, IDENTITY, state.task, [state.run])
            body = results.render(
                task={"id": 1011}, mode="documents", drive_reviews=reviews, selected_run_id=90, csrf=token
            )
        else:
            assert url.path.startswith(TASK + "/runs/90/")
            response = await web.request(
                req.method,
                req.url,
                content=req.post_data_buffer,
                headers={"content-type": req.headers.get("content-type", "")},
            )
            assert response.headers["cache-control"] == "private, no-store"
            return await route.fulfill(
                status=response.status_code, body=response.content, content_type="text/html; charset=utf-8"
            )
        await route.fulfill(
            body="<!doctype html><style>svg{width:1em;height:1em}</style>" + body,
            content_type="text/html; charset=utf-8",
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE) as web, async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        page.set_default_timeout(4000)
        await page.route("**/*", serve)
        await page.goto(BASE + TASK)
        try:
            yield page
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not HAS_T49, reason="Requires P23-T49; include #801 in the acceptance tree")
@pytest.mark.parametrize("changed", [False, True])
async def test_open_result_and_explicit_file_actions(drive_case, changed):
    state = drive_case
    await execute(state, "read_write")

    def media():
        return sum("alt" in req.url.params for req in state.calls)

    def uploads():
        return sum(req.method == "POST" for req in state.calls)

    async with _run_page(state) as page:
        await page.locator("[data-task-run-view-result]").click()
        await expect(page.locator("[data-drive-result]")).to_contain_text("Google Диск · Reports")
        await page.reload()
        await expect(page.locator("[data-drive-result]")).to_contain_text("Файлов .txt: 1")
        assert "file.txt" not in await page.content()
        await page.get_by_role("button", name="Показать файлы").click()
        await expect(page.get_by_text("file.txt", exact=True)).to_be_visible()
        assert not media() and not uploads()
        if changed:
            state.file["parents"] = ["another"]
        await page.get_by_role("button", name="Прочитать текст").click()
        if changed:
            await expect(page.get_by_role("alert")).to_contain_text("недоступны")
            assert not media() and not uploads()
            return
        await expect(page.locator("pre")).to_have_text("hello")
        assert media() == 1
        await page.get_by_role("link", name="К результатам", exact=True).click()
        await expect(page.locator("[data-drive-result]")).to_be_visible()
        await page.goto(BASE + TASK)
        await _create(page, uploads, "Google Диск", "на Google Диске")
        assert uploads() == 1 and media() == 1


async def _create(page, uploads, label, created):
    await page.locator("[data-disk-create-link]").click()
    for cancel in (True, False):
        form = page.locator('[data-disk-create="edit"]')
        await form.locator("[name=name]").fill("new.txt")
        await form.locator("[name=text]").fill("new text")
        await form.get_by_role("button", name="Предпросмотр").click()
        preview = page.locator('[data-disk-create="preview"]')
        await expect(preview).to_contain_text(label)
        await expect(preview).to_contain_text("new.txt")
        await expect(preview.locator("textarea")).to_have_value("new text")
        assert not uploads()
        if cancel:
            await preview.get_by_role("link", name="Начать заново").click()
    confirm = preview.get_by_role("button", name="Создать файл")
    await confirm.click()
    await expect(preview).to_be_visible()
    assert not uploads()
    await preview.locator("[name=approved]").check()
    await confirm.click()
    await expect(page.locator('[data-disk-create="created"]')).to_contain_text(created)


@pytest.mark.asyncio
async def test_yandex_preview_requires_fresh_consent_after_cancel(monkeypatch):
    # The T15 provider/receipt boundary has its own tests. Here verify what the browser submits.
    preview = dict(
        target="disk:/target/new.txt", revision=1, folder_revision=9, size=8, sha256="a" * 64, confirmation="signed"
    )
    monkeypatch.setattr(disk, "disk_create_enabled", lambda: True)
    monkeypatch.setattr(disk, "disk_create_folders", AsyncMock(return_value=[(7, "disk:/target", "")]))
    monkeypatch.setattr(disk.disk_create, "preview", AsyncMock(return_value=preview))
    submit = AsyncMock(return_value="created")
    monkeypatch.setattr(disk.disk_create, "confirm", submit)
    async with _run_page() as page:
        await _create(page, lambda: submit.await_count, "disk:/target/new.txt", "на Яндекс Диске")
    draft = disk.DiskCreateRequest(1011, 90, 7, "new.txt", "new text")
    assert disk.disk_create_folders.await_args_list == [call(1011, 90)] * 2
    assert disk.disk_create.preview.await_args_list == [call(draft)] * 2
    submit.assert_awaited_once_with(draft, confirmation="signed", approved=True)
