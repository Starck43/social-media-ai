"""Authenticated, browser-driven task activation with local ASGI and PostgreSQL only."""

import json
import os
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright, expect

from app.main import create_application
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_prerequisites import activation_service
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("width,theme", [(375, "dark"), (1280, "light")])
async def test_manage_activation_confirmation_and_csrf(workspace, width, theme):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        before = await task_service.create(CreateTask(title="Review"))
        after = await task_service.create(CreateTask(title="Prepare"))
        ref = await execution_plan_service.publish(
            after.id, after.version, json.dumps(mail_plan(*await _connection(workspace)))
        )
        await dependency_service.apply(
            DependencyEdit(
                expected_versions={before.id: before.version, after.id: ref.task_version},
                changes=[
                    DependencyChange(
                        operation="add", predecessor_id=before.id, successor_id=after.id, requires="success"
                    )
                ],
            )
        )
    root = "http://testserver"
    target = f"/web/tasks/{after.id}"
    action = target + "/activation/activate"
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url=root) as client:
        client.cookies.set("session", session_cookie(workspace.user, tenant), domain="testserver.local")
        assert (await client.post(action + "/preview", data={"_csrf": "invalid"})).status_code == 403

        async def serve(route):
            request = route.request
            if urlsplit(request.url).hostname != "testserver" or request.method != "GET":
                await route.abort()
                return
            response = await client.get(request.url)
            await route.fulfill(
                status=response.status_code, content_type=response.headers.get("content-type"), body=response.content
            )

        async with async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
            try:
                page = await browser.new_page(viewport={"width": width, "height": 860}, color_scheme=theme)
                page.set_default_timeout(8000)
                await page.route("**/*", serve)
                card = root + target + "?tab=manage"
                assert (await page.goto(card)).status == 200
                await page.evaluate(
                    "theme => document.documentElement.classList.toggle('dark',theme === 'dark')", theme
                )
                panel = page.locator("[data-task-activation]")
                await expect(panel).to_contain_text("нужно отдельное подтверждение")
                button = panel.get_by_role("button", name="Включить запуск по условиям")
                await button.focus()
                await expect(button).to_be_focused()
                assert await panel.evaluate("p => p.scrollWidth <= p.clientWidth + 1")
                headers = {"content-type": "application/x-www-form-urlencoded"}
                form = "b => new URLSearchParams(new FormData(b.form,b)).toString()"
                preview = await client.post(action + "/preview", content=await button.evaluate(form), headers=headers)
                assert preview.status_code == 200 and "Ждём завершения предыдущих задач" in preview.text
                with workspace.scope():
                    assert (await activation_service.status(after.id))["reason"] == "activation_required"
                await page.set_content(preview.text)
                submit = page.locator(f'form[action="{action}"] button[type="submit"]')
                await expect(submit).to_be_visible()
                body = await submit.evaluate(form)
                assert (await client.post(action, content=body + "&confirm=yes", headers=headers)).status_code == 403
                assert (
                    await client.post(action, content=body.replace("confirm=yes", "confirm=no"), headers=headers)
                ).status_code == 422
                assert (await client.post(action, content=body, headers=headers)).status_code == 303
                assert (await page.goto(card)).status == 200
                await expect(panel).to_contain_text("Ждём завершения предыдущих задач")
                await expect(panel.get_by_role("button", name="Приостановить ожидание")).to_be_visible()
                await expect(panel.get_by_role("button", name="Отменить запуск по условиям")).to_be_visible()
                assert await panel.evaluate("p => p.scrollWidth <= p.clientWidth + 1")
            finally:
                await browser.close()
