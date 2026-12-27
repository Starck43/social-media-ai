"""Disk folder setup with real task publication, access checks and local browser assets."""

from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright, expect

from app.core.database import async_session_maker
from app.main import create_application
from app.models import WorkspaceConnection
from app.services.file_workspace.connections import create_mailru_connection, create_yandex_connection
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_source_eligibility import eligible_sources
from app.types import ActionType
from app.web.task_editor import editor_plan, load_editor_task, read_editor_plan
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_disk_selection_denies_stale_or_foreign_folder(workspace):
    with workspace.scope():
        target = dict(tenant_id=workspace.tenants[0].id, actor_id=workspace.user.id)
        await create_yandex_connection(**target, label="Pending", root="/pending", oauth_token="synthetic")
        assert not (await eligible_sources("documents"))["sources"]
        await create_mailru_connection(**target, root="/docs", secret='["user@mail.ru","synthetic"]')
        (choice,) = (await eligible_sources("documents"))["sources"]
        form = {"task_type": "documents", "disk_key": choice["disk_key"], "disk_limit": "10"}
        async with async_session_maker() as session, session.begin():
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            plan, _ = await editor_plan(
                session, identity, form | {"path": "/elsewhere", "cron_expr": "0 9 * * *", "schedule_timezone": "UTC"}
            )
            assert plan["bindings"][0]["path"] == "/docs"
            assert plan["trigger"]["type"] == "schedule"
            for limit in ("0", "1001", "1.5"):
                with pytest.raises(ValueError, match="invalid_disk_limit"):
                    await editor_plan(session, identity, form | {"disk_limit": limit})
            row = await session.get(WorkspaceConnection, choice["binding"]["resource_id"])
            row.config = {"file_policy": {"version": 1, "root": "/other", "restrictions": []}}
    for index in (0, 1):
        with workspace.scope(index):
            async with async_session_maker() as session:
                identity = await task_service.action_actor(session, ActionType.UPDATE)
                with pytest.raises(ValueError, match="disk_folder_required"):
                    await editor_plan(session, identity, form)


@pytest.mark.parametrize("width,theme,provider", [(375, "dark", "yandex_disk"), (1280, "light", "mailru_cloud")])
async def test_disk_wizard(workspace, width, theme, provider):
    tenant = workspace.tenants[0].id
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        client.cookies.set("session", session_cookie(workspace.user, tenant), domain="testserver.local")

        async def serve(route):
            request = route.request
            if urlsplit(request.url).hostname != "testserver" or request.method != "GET":
                await route.abort()
                return
            headers = {k: v for k, v in request.headers.items() if k == "x-source-connect"}
            response = await client.get(request.url, headers=headers)
            await route.fulfill(
                status=response.status_code, content_type=response.headers.get("content-type"), body=response.content
            )

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page(viewport={"width": width, "height": 860}, color_scheme=theme)
            page.set_default_timeout(6000)
            await page.route("**/*", serve)
            response = await page.goto("http://testserver/web/tasks/new")
            assert response.status == 200
            await page.evaluate("theme => document.documentElement.classList.toggle('dark', theme === 'dark')", theme)
            await page.fill("#create-title", "Disk test")
            await page.click('[aria-label="Мастер настройки"]')
            await page.locator('label:has(input[value="documents"][name="task_type"])').click()
            await page.click('[data-task-step="type"] [data-task-next]')
            section = page.locator('[data-task-step="documents"]')
            await section.locator("[data-task-next]").click()
            await expect(section.locator("[data-disk-status]")).to_contain_text("Выберите")
            await section.locator(f'[data-source-connect="{provider}"]').click()
            await expect(page.locator(f'#source-connect-dialog [data-connector-platform="{provider}"]')).to_be_visible()
            with workspace.scope():
                target = dict(tenant_id=tenant, actor_id=workspace.user.id, root="/docs")
                if provider == "yandex_disk":
                    conn = await create_yandex_connection(
                        **target, label="Reports", oauth_token="synthetic", folder_verified=True
                    )
                else:
                    conn = await create_mailru_connection(**target, secret='["user@mail.ru","synthetic"]')
            await page.click("#source-connect-dialog [data-dialog-close]")
            radio = section.locator('[name="disk_key"]')
            await expect(radio).to_have_count(1)
            await radio.focus()
            await page.keyboard.press("Space")
            await expect(radio).to_be_checked()
            await section.locator('[name="disk_limit"]').fill("17")
            await section.locator("[data-task-next]").click()
            submit = page.locator('[data-task-step="schedule"] [value="publish"]')
            await expect(submit).to_be_visible()
            body = await submit.evaluate("b => new URLSearchParams(new FormData(b.form,b)).toString()")
            await browser.close()
        saved = await client.post(
            "/web/tasks/new", content=body, headers={"content-type": "application/x-www-form-urlencoded"}
        )
        assert saved.status_code == 303
        task_id = int(urlsplit(saved.headers["location"]).path.split("/")[-1])
        with workspace.scope():
            task, fields = await load_editor_task(task_id)
            assert fields["task_type"] == "documents" and fields["disk_limit"] == "17"
            ref = await execution_plan_service.get_reference(task_id)
            admitted = await execution_plan_service.load_for_admission(task_id, ref.revision)
            (resource,) = admitted.resources
            assert resource.selection.resource_id == conn["id"] and resource.selection.path == "/docs"
            async with async_session_maker() as session:
                identity = await task_service.action_actor(session, ActionType.UPDATE)
                row = await task_service._task(session, task.id, identity)
                values, sources = await read_editor_plan(session, row, detail=True, identity=identity)
                assert values["disk_key"] == fields["disk_key"] and "/docs" in sources[0]["name"]
                assert "disk_key" not in (await read_editor_plan(session, row))[0]
