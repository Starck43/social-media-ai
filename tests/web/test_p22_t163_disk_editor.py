"""Disk folder setup with real task publication, access checks and local browser assets."""

import re
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient, MockTransport, Response
from playwright.async_api import async_playwright, expect

from app.core.database import async_session_maker
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.main import create_application
from app.models import WorkspaceConnection
from app.models.managers.workspace_connection_manager import workspace_connections
from app.services.file_workspace import yandex_reader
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
    # The same key must still be valid for its owner when the other workspace rejects it.
    with workspace.scope(1):
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            with pytest.raises(ValueError, match="disk_folder_required"):
                await editor_plan(session, identity, form)
    with workspace.scope():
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
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            with pytest.raises(ValueError, match="disk_folder_required"):
                await editor_plan(session, identity, form)


def _csrf(html, action):
    assert f'action="{action}"' in html
    form = html.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]
    return re.search(r'name="_csrf" value="([^"]+)"', form).group(1)


async def test_manual_folder_requires_explicit_successful_check(workspace, monkeypatch):
    tenant = workspace.tenants[0].id
    calls = []
    token = "synthetic-read-token"

    def metadata(request):
        assert request.method == "GET" and request.url.host == "cloud-api.yandex.net"
        assert request.headers["Authorization"] == f"OAuth {token}"
        assert request.url.params["limit"] == "1" and request.url.params["offset"] == "0"
        calls.append(request.url.params["path"])
        return Response(403) if len(calls) == 1 else Response(200, json={"type": "dir", "path": "disk:/work"})

    async with (
        AsyncClient(transport=MockTransport(metadata)) as provider,
        AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client,
    ):
        monkeypatch.setattr(yandex_reader, "YandexMetadataClient", lambda: provider)
        client.cookies.set("session", session_cookie(workspace.user, tenant), domain="testserver.local")
        settings = "/web/settings?tab=connections"
        headers = {"X-Source-Connect": "yandex_disk"}
        save = "/web/settings/yandex-connections"
        dialog = await client.get(settings, headers=headers)
        form = {
            "_csrf": _csrf(dialog.text, save),
            "root": "/work",
            "label": "Manual",
            "scope_ack": "on",
            "oauth_token": token,
        }
        assert (await client.post(save, data=form)).status_code == 303
        dialog = await client.get(settings, headers=headers)
        assert token not in dialog.text and 'data-service-state="saved"' in dialog.text
        cid = int(re.search(r'data-yandex-connection="(\d+)"', dialog.text).group(1))
        check = f"{save}/{cid}/verify"
        csrf = _csrf(dialog.text, check)
        assert (await client.post(check, data={"_csrf": "bad"})).status_code == 403
        assert (await client.post(check, data={"_csrf": csrf, "root": "/other"})).status_code == 400
        with workspace.scope(1):
            with pytest.raises(PermissionError):
                await yandex_reader.verify_yandex_root(
                    tenant_id=workspace.tenants[1].id, actor_id=workspace.user.id, connection_id=cid
                )
        with workspace.scope():
            target = dict(tenant_id=tenant, actor_id=workspace.user.id)
            whole = await create_yandex_connection(**target, label="Whole", root="disk:/", oauth_token=token)
            with pytest.raises(MetadataError, match="select_subfolder"):
                await yandex_reader.verify_yandex_root(**target, connection_id=whole["id"])
            await workspace_connections.disable(**target, connection_id=whole["id"])
        with workspace.scope():
            async with async_session_maker() as session, session.begin():
                row = await session.get(WorkspaceConnection, cid)
                row.config = {
                    "file_policy": {
                        "version": 1,
                        "root": "/work",
                        "restrictions": [{"path": "/work", "deny": ["list"]}],
                    }
                }
            with pytest.raises(PermissionError):
                await yandex_reader.verify_yandex_root(**target, connection_id=cid)
            async with async_session_maker() as session, session.begin():
                row = await session.get(WorkspaceConnection, cid)
                row.config = {"file_policy": {"version": 1, "root": "/work", "restrictions": []}}
        assert calls == []
        assert (await client.post(check, data={"_csrf": csrf})).status_code == 303
        with workspace.scope():
            assert (await eligible_sources("documents"))["sources"] == []
        assert calls == ["disk:/work"]
        assert (await client.post(check, data={"_csrf": csrf})).status_code == 303
        assert calls == ["disk:/work", "disk:/work"]
        dialog = await client.get(settings, headers=headers)
        assert token not in dialog.text and 'data-service-state="connected"' in dialog.text
        assert f'action="{check}"' not in dialog.text
        with workspace.scope():
            (source,) = (await eligible_sources("documents"))["sources"]
            assert source["binding"]["resource_id"] == cid and source["binding"]["path"] == "/work"
            await workspace_connections.disable(tenant_id=tenant, actor_id=workspace.user.id, connection_id=cid)
        assert (await client.post(check, data={"_csrf": csrf})).status_code == 403
        assert len(calls) == 2


@pytest.mark.parametrize("width,theme,provider", [(375, "dark", "yandex_disk"), (1280, "light", "mailru_cloud")])
async def test_disk_wizard(workspace, width, theme, provider, monkeypatch):
    def metadata(request):
        assert request.url.params["path"] == "disk:/docs"
        return Response(200, json={"type": "dir", "path": "disk:/docs", "_embedded": {"items": [], "offset": 0}})

    upstream = AsyncClient(transport=MockTransport(metadata))
    monkeypatch.setattr(yandex_reader, "YandexMetadataClient", lambda: upstream)
    tenant = workspace.tenants[0].id
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        client.cookies.set("session", session_cookie(workspace.user, tenant), domain="testserver.local")

        async def serve(route):
            request = route.request
            if request.resource_type == "script" and urlsplit(request.url).hostname != "testserver":
                # A substituted CDN response must not execute beside local files.
                assert not request.headers.get("referer")
                await route.fulfill(
                    content_type="application/javascript",
                    headers={"Access-Control-Allow-Origin": "*"},
                    body="window.untrustedScriptRan = true",
                )
                return
            if urlsplit(request.url).hostname != "testserver" or (
                request.method != "GET" and "/tasks/folders/" not in request.url
            ):
                await route.abort()
                return
            headers = {k: v for k, v in request.headers.items() if k == "x-source-connect"}
            if request.method == "POST":
                headers["content-type"] = request.headers["content-type"]
            response = await client.request(
                request.method, request.url, headers=headers, content=request.post_data_buffer
            )
            await route.fulfill(
                status=response.status_code,
                headers={
                    k: v
                    for k, v in response.headers.items()
                    if k in {"content-type", "content-security-policy", "referrer-policy"}
                },
                body=response.content,
            )

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page(viewport={"width": width, "height": 860}, color_scheme=theme)
            page.set_default_timeout(6000)
            await page.route("**/*", serve)
            response = await page.goto("http://testserver/web/tasks/new")
            assert response.status == 200
            assert "script-src 'self'" in response.headers["content-security-policy"]
            assert response.headers["referrer-policy"] == "no-referrer"
            assert await page.locator("script[integrity]").count() >= 3
            assert not await page.evaluate("Boolean(window.untrustedScriptRan)")
            await page.evaluate("theme => document.documentElement.classList.toggle('dark', theme === 'dark')", theme)
            await page.fill("#create-title", "Disk test")
            await page.click('[aria-label="Мастер настройки"]')
            await page.locator('label:has(input[value="documents"][name="task_type"])').click()
            await page.click('[data-task-step="type"] [data-task-next]')
            section = page.locator('[data-task-step="documents"]')
            assert await section.locator("dialog").evaluate("d=>d.matches(':modal')") == (width < 1024)
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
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
            if provider == "yandex_disk":
                await page.locator("[data-fs-cancel]").click()
                await expect(radio).not_to_be_checked()
                await radio.press("Space")
                await page.locator("[data-fs-list] label").first.click()
                await page.locator("[data-fs-apply]").click()
            await expect(radio).to_be_checked()
            await section.locator("[data-task-go=type]").click()
            await page.locator('label:has(input[value="manual"][name="task_type"])').click()
            assert await page.locator("[data-task-editor]").evaluate("f=>!new FormData(f).has('disk_key')")
            await page.locator('label:has(input[value="documents"][name="task_type"])').click()
            await page.click('[data-task-step="type"] [data-task-next]')
            await expect(radio).to_be_checked()
            await section.locator('[name="disk_limit"]').fill("17")
            await section.locator("[data-task-next]").click()
            submit = page.locator('[data-task-step="schedule"] [value="publish"]')
            await expect(submit).to_be_visible()
            body = await submit.evaluate("b => new URLSearchParams(new FormData(b.form,b)).toString()")
            if provider == "yandex_disk":
                from urllib.parse import parse_qs

                original = parse_qs(body)["disk_draft"][0]
                denied = await client.post(
                    "/web/tasks/new",
                    content=body.replace(original, "0" * 32),
                    headers={"content-type": "application/x-www-form-urlencoded"},
                )
                assert denied.status_code != 303 and "заново подтвердите" in denied.text
            save_url = "/web/tasks/new"
            if provider == "yandex_disk":
                from bs4 import BeautifulSoup

                preview = await client.post(
                    save_url,
                    content=body.replace("intent=publish", "intent=preview"),
                    headers={"content-type": "application/x-www-form-urlencoded"},
                )
                review = BeautifulSoup(preview.text, "html.parser").select_one("[data-task-editor]")
                save_url = review["action"]
                body += (
                    "&expected_version="
                    + review.select_one("[name=expected_version]")["value"]
                    + "&confirmation="
                    + review.select_one("[name=confirmation]")["value"]
                )
            saved = await client.post(
                save_url, content=body, headers={"content-type": "application/x-www-form-urlencoded"}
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
                    from sqlalchemy import select

                    from app.models.planner.task_run import TaskRun

                    assert not await session.scalar(select(TaskRun.id).where(TaskRun.task_id == task_id))
                    row = await task_service._task(session, task.id, identity)
                    values, sources = await read_editor_plan(session, row, detail=True, identity=identity)
                    assert values["disk_key"] == fields["disk_key"] and "/docs" in sources[0]["name"]
                    assert "disk_key" not in (await read_editor_plan(session, row))[0]

            # Reopen through the actual published card, including embedded navigation.
            embedded = "&embedded=1" if width == 375 else ""
            card = f"http://testserver/web/tasks/{task_id}?edit=1{embedded}"
            await page.goto(card)
            link = page.get_by_role("link", name="Настроить папку диска")
            await expect(page.locator("[data-folder-fallback]")).to_have_attribute(
                "href", f"/web/tasks/{task_id}/automation?step=documents{embedded}"
            )
            await page.locator("[data-type-toggle]").click()
            panel = page.locator("[data-type-sidebar] [data-folder-panel]")
            await expect(panel).to_be_visible()
            await expect(panel.locator('[name="disk_key"]')).to_be_checked()
            await expect(panel.locator('[name="disk_limit"]')).to_have_value("17")
            if provider == "yandex_disk":
                with workspace.scope():
                    extra = await create_mailru_connection(
                        tenant_id=tenant, actor_id=workspace.user.id, root="/extra", secret='["extra@mail.ru","test"]'
                    )
                await panel.locator("[data-refresh-disks]").click()
                await panel.get_by_text("/extra", exact=False).click()
                await expect(panel.locator("[data-disk-selected] input")).to_have_count(2)

                async def save_panel():
                    action, payload = await page.locator("#task-edit").evaluate(
                        "f=>[f.action,new URLSearchParams(new FormData(f)).toString()]"
                    )
                    result = await client.post(
                        action, content=payload, headers={"content-type": "application/x-www-form-urlencoded"}
                    )
                    assert result.status_code == 303

                await save_panel()
                with workspace.scope():
                    _, saved_fields = await load_editor_task(task_id)
                    assert saved_fields["disk_key"][0] == fields["disk_key"] and len(saved_fields["disk_key"]) == 2
                await page.goto(card)
                await page.locator("[data-type-toggle]").click()
                await panel.get_by_text("/extra", exact=False).click()
                await save_panel()
                with workspace.scope():
                    _, saved_fields = await load_editor_task(task_id)
                    assert saved_fields["disk_key"] == fields["disk_key"]
                    assert len((await eligible_sources("documents"))["sources"]) == 2
                    await workspace_connections.disable(
                        tenant_id=tenant, actor_id=workspace.user.id, connection_id=extra["id"]
                    )
                # Re-add a folder, then lose that permission. Basic edits must not drop its pin.
                with workspace.scope():
                    another = await create_mailru_connection(
                        tenant_id=tenant, actor_id=workspace.user.id, root="/again", secret='["another@mail.ru","test"]'
                    )
                await page.goto(card)
                await page.locator("[data-type-toggle]").click()
                await panel.get_by_text("/again", exact=False).click()
                await save_panel()
                with workspace.scope():
                    await workspace_connections.disable(
                        tenant_id=tenant, actor_id=workspace.user.id, connection_id=another["id"]
                    )
                    before = await execution_plan_service.get_reference(task_id)
                await page.goto(card)
                await page.locator("#task-edit [name=title]").fill("Renamed")
                await save_panel()
                with workspace.scope():
                    assert (await execution_plan_service.get_reference(task_id)).revision == before.revision
                await page.goto(card)
                await page.locator("[data-type-toggle]").click()
                await expect(panel.locator("[name=remove_unavailable]")).to_be_visible()
                retry = {
                    "intent": "publish",
                    "task_type": "documents",
                    "disk_key": fields["disk_key"],
                    "disk_limit": "17",
                }
                for route_name in ("automation", "compose"):
                    url = f"/web/tasks/{task_id}/{route_name}"
                    with workspace.scope():
                        snapshot, _ = await load_editor_task(task_id)
                    retry.update(_csrf=parse_qs(body)["_csrf"][0], expected_version=str(snapshot.version))
                    rejected = await client.post(url, data=retry)
                    assert rejected.status_code == 422
                    retry_form = BeautifulSoup(rejected.text, "html.parser").select_one("[data-task-editor]")
                    assert retry_form.select_one("[name=remove_unavailable][value=yes]")
                    assert retry_form.select_one("[name=disk_key][checked]")["value"] == fields["disk_key"]
                retry.update(
                    remove_unavailable="yes", expected_version=retry_form.select_one("[name=expected_version]")["value"]
                )
                assert (await client.post(url, data=retry)).status_code == 303
                with workspace.scope():
                    assert (await load_editor_task(task_id))[1]["disk_key"] == fields["disk_key"]
            with workspace.scope():
                await workspace_connections.disable(
                    tenant_id=tenant, actor_id=workspace.user.id, connection_id=conn["id"]
                )
                replacement = await create_mailru_connection(
                    tenant_id=tenant, actor_id=workspace.user.id, root="/new", secret='["new@mail.ru","synthetic"]'
                )
            await page.goto(card)
            await expect(page.locator("#task-editor-automation")).not_to_contain_text("/docs")
            await link.click()
            await expect(section).to_be_visible()
            await expect(radio).to_have_count(1)
            await expect(radio).not_to_be_checked()
            await section.get_by_text("/new", exact=False).click()
            await section.locator("[data-task-next]").click()
            await expect(submit).to_be_visible()
            action, body = await submit.evaluate(
                "b => [b.form.action, new URLSearchParams(new FormData(b.form,b)).toString()]"
            )
            updated = await client.post(
                action, content=body, headers={"content-type": "application/x-www-form-urlencoded"}
            )
            assert updated.status_code == 303
            assert urlsplit(updated.headers["location"]).path == f"/web/tasks/{task_id}"
            with workspace.scope():
                updated_ref = await execution_plan_service.get_reference(task_id)
                assert updated_ref.revision > ref.revision
                updated_plan = await execution_plan_service.load_for_admission(task_id, updated_ref.revision)
                (new_resource,) = updated_plan.resources
                assert new_resource.selection.resource_id == replacement["id"]
                assert new_resource.selection.path == "/new"
            await browser.close()
    await upstream.aclose()
