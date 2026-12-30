"""Authenticated browser scan leases and personal recovery on PostgreSQL."""

import asyncio
from uuid import UUID, uuid4

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from app.core.database import async_session_maker
from app.main import create_application
from app.models import TenantUser, WorkspaceRole
from app.models.integrations.browser_folder import browser_folder_runs as runs
from app.models.planner import Task
from app.services.planner.canonical_tasks import CreateTask, UpdateParticipation, task_service
from app.services.task_editor_drafts import save_draft
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
ROOT = "/web/browser-folders"


def _client(user, tenant_id):
    client = AsyncClient(transport=ASGITransport(app=create_application()), base_url="https://testserver")
    client.cookies.set("session", session_cookie(user, tenant_id), domain="testserver.local")
    return client


async def _form(client, user, tenant_id, task_id=None):
    bookmark = await client.get(ROOT, params={"task_id": task_id} if task_id else {})
    assert bookmark.status_code == 303
    expected = f"/web/tasks/{task_id}" if task_id else "/web/"
    assert bookmark.headers["location"] == expected + "?browser_folder=open"
    assert bookmark.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in bookmark.headers["cache-control"]
    page = await client.get(bookmark.headers["location"])
    assert page.status_code == 200
    assert page.headers["referrer-policy"] == "no-referrer"
    policy = page.headers["content-security-policy"]
    assert "connect-src 'self'" in policy and "https:" not in policy.split("script-src ", 1)[1].split(";")[0]
    soup = BeautifulSoup(page.text, "html.parser")
    external = [script for script in soup.select("script[src]") if page.url.join(script["src"]).host != page.url.host]
    assert len(external) >= 3
    for script in external:
        assert script["integrity"].startswith("sha384-") and script["crossorigin"] == "anonymous"
        assert f"'nonce-{script['nonce']}'" in policy
    main = soup.select_one("dialog#browser-folder-dialog[data-csrf]")
    assert main["data-user-id"] == str(user.id)
    assert main["data-tenant-id"] == str(tenant_id)
    if task_id:
        assert BeautifulSoup(page.text, "html.parser").select_one(f"button[data-browser-task='{task_id}']")
    form = {"_csrf": main["data-csrf"], "user_id": user.id, "tenant_id": tenant_id, "folder_id": str(uuid4())}
    if task_id:
        form["task_id"] = task_id
    return form


async def _notices(client, form):
    headers = {"X-App-User": str(form["user_id"]), "X-App-Workspace": str(form["tenant_id"])}
    response = await client.get("/web/notifications", headers=headers)
    assert response.status_code == 200
    return response.json()["browser_pauses"]


async def _items(client):
    response = await client.get(ROOT + "/status")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    return response.json()["items"]


async def test_signed_in_invite_uses_the_pinned_shell_libraries(workspace):
    async with _client(workspace.user, workspace.tenants[0].id) as client:
        page = await client.get("/web/invite")
        assert page.status_code == 200
        policy = page.headers["content-security-policy"]
        soup = BeautifulSoup(page.text, "html.parser")
        assert soup.select_one('form[action="/web/invite"]')
        external = [tag for tag in soup.select("script[src]") if page.url.join(tag["src"]).host != page.url.host]
        assert len(external) == 2
        for tag in external:
            assert tag["integrity"].startswith("sha384-") and tag["crossorigin"] == "anonymous"
            assert f"'nonce-{tag['nonce']}'" in policy
        local_tailwind = [tag for tag in soup.select("script[src]") if "tailwindcss-3.4.17.js" in tag["src"]]
        assert len(local_tailwind) == 1
        assert page.url.join(local_tailwind[0]["src"]).host == page.url.host
        assert local_tailwind[0]["integrity"].startswith("sha384-")
        assert f"'nonce-{local_tailwind[0]['nonce']}'" in policy
        config = next(tag for tag in soup.select("script:not([src])") if "tailwind.config" in tag.text)
        assert f"'nonce-{config['nonce']}'" in policy


async def test_expiry_without_unload_resume_and_fencing(workspace):
    user, tenant_id = workspace.user, workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic manual scan"))
        await save_draft(task.id, task.version, {"task_type": "documents"})
    async with _client(user, tenant_id) as client:
        form = await _form(client, user, tenant_id, task.id)
        begun = await client.post(ROOT + "/start", data=form)
        assert begun.status_code == 200 and "no-store" in begun.headers["cache-control"]
        stale = form | {"lease": begun.json()["lease"], "processed": 12}
        assert (await client.post(ROOT + "/heartbeat", data=stale)).json()["processed"] == 12
        assert await _notices(client, form) == []
        # Simulate power loss. No browser callback runs before the lease ends.
        async with async_session_maker() as db, db.begin():
            key = dict(user_id=user.id, tenant_id=tenant_id, folder_id=UUID(form["folder_id"]))
            row = (await db.execute(select(runs).filter_by(**key))).one()
            assert row.lease_hash != stale["lease"]
            assert 0 < (row.expires_at - await db.scalar(select(func.clock_timestamp()))).total_seconds() <= 90
            await db.execute(runs.update().filter_by(**key).values(expires_at=func.clock_timestamp()))
        assert (await client.post(ROOT + "/heartbeat", data=stale)).status_code == 409
        summary = dict(folder_id=form["folder_id"], task_id=task.id, processed=12)
        incident = summary | {"incident_id": str(row.incident_id)}
        assert await _notices(client, form) == [incident]
        assert await _notices(client, form) == [incident]
        assert await _items(client) == [summary | {"state": "paused"}]
        link = {"task_id": task.id, "folder_id": form["folder_id"]}
        recovery = await client.get(ROOT, params=link | {"draft": "1", "name": "ignored"})
        assert recovery.status_code == 303
        assert recovery.headers["location"] == f"/web/tasks/{task.id}?browser_folder={form['folder_id']}"
        assert (await client.get(ROOT, params={"folder_id": form["folder_id"]})).status_code == 404
        assert (await client.post(ROOT + "/start", data=form | {"task_id": ""})).status_code == 409
        resumed = (await client.post(ROOT + "/start", data=form)).json()
        assert resumed["processed"] == 12 and resumed["lease"] != stale["lease"]
        assert await _notices(client, form) == []
        for action in ("heartbeat", "pause", "complete"):
            assert (await client.post(f"{ROOT}/{action}", data=stale)).status_code == 409
        current = form | {"lease": resumed["lease"], "processed": 17}
        assert (await client.post(ROOT + "/complete", data=current)).json() == {
            "state": "complete",
            "processed": 17,
            "lease": "",
        }
        assert await _notices(client, form) == []
        assert await _items(client) == [summary | {"state": "complete", "processed": 17}]
    with workspace.scope():
        unchanged = await task_service.get(task.id)
        assert (unchanged.version, unchanged.status, unchanged.paused_at) == (task.version, task.status, None)


async def test_simultaneous_starts_pause_remove_and_scope(workspace):
    user, tenant_id = workspace.user, workspace.tenants[0].id
    async with _client(user, tenant_id) as client:
        form = await _form(client, user, tenant_id)
        for bad, status in (
            ({"_csrf": "invalid"}, 403),
            ({"tenant_id": workspace.tenants[1].id}, 403),
            ({"user_id": workspace.other_user.id}, 403),
            ({"folder_id": "file.txt"}, 400),
            ({"path": "private.txt"}, 400),
            ({"query": "private query"}, 400),
            ({"text": "private document"}, 400),
        ):
            assert (await client.post(ROOT + "/start", data=form | bad)).status_code == status
        assert await _items(client) == []
        attempts = await asyncio.gather(*(client.post(ROOT + "/start", data=form) for _ in range(2)))
        assert sorted(response.status_code for response in attempts) == [200, 409]
        lease = next(response.json()["lease"] for response in attempts if response.status_code == 200)
        active = form | {"lease": lease, "processed": 4}
        assert (await client.post(ROOT + "/heartbeat", data=active)).status_code == 200
        paused = await client.post(ROOT + "/pause", data=active | {"processed": 1})
        assert paused.json() == {"state": "paused", "lease": "", "processed": 4}
        (incident,) = await _notices(client, form)
        assert incident["task_id"] is None and incident["processed"] == 4
        for person, space in ((workspace.other_user, tenant_id), (user, workspace.tenants[1].id)):
            async with _client(person, space) as foreign:
                own = await _form(foreign, person, space)
                assert await _items(foreign) == []
                assert await _notices(foreign, own) == []
                assert (await foreign.get(ROOT, params={"folder_id": form["folder_id"]})).status_code == 404
                assert (await foreign.post(ROOT + "/remove", data=form)).status_code == 403
                own["folder_id"] = form["folder_id"]
                assert (await foreign.post(ROOT + "/start", data=own)).status_code == 200
                assert (await foreign.post(ROOT + "/remove", data=own)).status_code == 200
        assert await _notices(client, form) == [incident]
        fresh = (await client.post(ROOT + "/start", data=form)).json()
        assert (await client.post(ROOT + "/pause", data=active | {"lease": fresh["lease"]})).status_code == 200
        (next_incident,) = await _notices(client, form)
        assert next_incident["incident_id"] != incident["incident_id"]
        assert (await client.post(ROOT + "/remove", data=form)).json()["state"] == "removed"
        assert await _notices(client, form) == []
        assert await _items(client) == []
        assert (await client.post(ROOT + "/complete", data=active)).status_code == 409


async def _task_controls(client, task_id, *, allowed):
    response = await client.get(f"/web/tasks/{task_id}?embedded=1")
    assert response.status_code == 200
    dom = BeautifulSoup(response.text, "html.parser")
    assert bool(dom.select_one(f'[data-browser-pauses="{task_id}"][data-browser-embedded]')) is allowed
    assert not dom.select_one(f'a[href="{ROOT}?task_id={task_id}"]')
    assert not dom.select_one(f'button[data-browser-task="{task_id}"]')  # Manual task: recovery only.


async def test_task_role_participation_and_deletion_rechecked(workspace):
    user, tenant_id = workspace.other_user, workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Shared work", visibility="workspace"))
        grant = UpdateParticipation(
            expected_version=task.version, user_id=user.id, role="collaborator", enabled=True, can_run=True
        )
        task = await task_service.set_participant(task.id, grant)
    member = update(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == user.id)
    async with _client(user, tenant_id) as client:
        # Even an explicit collaborator grant cannot elevate a viewer.
        form = await _form(client, user, tenant_id)
        form["task_id"] = task.id
        assert (await client.get(ROOT, params={"task_id": task.id})).status_code == 404
        assert (await client.post(ROOT + "/start", data=form)).status_code == 404
        async with async_session_maker() as db, db.begin():
            analyst = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "analyst"))
            await db.execute(member.values(role_id=analyst))
        await _task_controls(client, task.id, allowed=True)
        assert (await client.get(ROOT, params={"task_id": task.id})).status_code == 404
        assert (await client.post(ROOT + "/start", data=form)).status_code == 404
        # An interrupted P18 scan may predate the Documents-only gate.
        async with async_session_maker() as db, db.begin():
            await db.execute(
                runs.insert().values(
                    user_id=user.id,
                    tenant_id=tenant_id,
                    folder_id=UUID(form["folder_id"]),
                    task_id=task.id,
                    state="paused",
                    processed=3,
                    incident_id=uuid4(),
                )
            )
        link = {"task_id": task.id, "folder_id": form["folder_id"]}
        assert (await client.get(ROOT, params=link)).status_code == 303
        assert (await client.get(ROOT + "/status", params={"task_id": task.id})).json()["can_start"] is False
        assert (await client.post(ROOT + "/start", data=form | {"folder_id": str(uuid4())})).status_code == 404
        run = (await client.post(ROOT + "/start", data=form)).json()
        active = form | {"lease": run["lease"], "processed": 5}
        async with async_session_maker() as db, db.begin():
            await db.execute(member.values(role_id=workspace.viewer_role))
        assert await _items(client) == []
        await _task_controls(client, task.id, allowed=False)
        for action in ("heartbeat", "pause", "complete", "remove"):
            assert (await client.post(f"{ROOT}/{action}", data=active)).status_code == 404
        async with async_session_maker() as db, db.begin():
            await db.execute(member.values(role_id=analyst))
        assert (await client.post(ROOT + "/pause", data=active)).status_code == 200
        assert len(await _notices(client, form)) == 1
        with workspace.scope():
            revoke = grant.model_copy(update={"expected_version": task.version, "can_run": False})
            task = await task_service.set_participant(task.id, revoke)
        await _task_controls(client, task.id, allowed=False)
        assert await _notices(client, form) == []
        assert await _items(client) == []
        assert (await client.post(ROOT + "/start", data=form)).status_code == 404
        with workspace.scope():
            await task_service.set_participant(task.id, grant.model_copy(update={"expected_version": task.version}))
        assert len(await _items(client)) == 1
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Task).where(Task.id == task.id).values(deleted_at=func.clock_timestamp()))
        assert await _items(client) == []
        assert await _notices(client, form) == []
        assert (await client.post(ROOT + "/start", data=form)).status_code == 404


async def test_saved_folder_limit_serializes_last_slot(workspace):
    user, tenant_id = workspace.user, workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        await db.execute(
            runs.insert(),
            [
                dict(
                    tenant_id=tenant_id,
                    user_id=user.id,
                    folder_id=uuid4(),
                    state="complete",
                    processed=2,
                    incident_id=uuid4(),
                )
                for _ in range(31)
            ],
        )
    async with _client(user, tenant_id) as client:
        form = await _form(client, user, tenant_id)
        attempts = await asyncio.gather(
            client.post(ROOT + "/start", data=form),
            client.post(ROOT + "/start", data=form | {"folder_id": str(uuid4())}),
        )
        assert sorted(response.status_code for response in attempts) == [200, 429]
        items = await _items(client)
        assert len(items) == 32
        saved = next(item for item in items if item["state"] == "complete")
        existing = form | {"folder_id": saved["folder_id"]}
        assert (await client.post(ROOT + "/start", data=existing)).json()["processed"] == 0
        assert (await client.post(ROOT + "/remove", data=existing)).status_code == 200
        assert (await client.post(ROOT + "/start", data=form | {"folder_id": str(uuid4())})).status_code == 200


@pytest.mark.parametrize("change", ["crm", "done", "cancelled"])
async def test_new_manual_scan_requires_current_document_scope_and_no_cloud_run(workspace, change):
    from app.models.planner.task_run import TaskRun

    user, tenant_id = workspace.user, workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Scope changes"))
        await save_draft(task.id, task.version, {"task_type": "crm"})
    async with _client(user, tenant_id) as client:
        form = await _form(client, user, tenant_id)
        form["task_id"] = task.id
        assert (await client.get(ROOT, params={"task_id": task.id})).status_code == 404
        assert (await client.post(ROOT + "/start", data=form)).status_code == 404
        with workspace.scope():
            await save_draft(task.id, task.version, {"task_type": "documents"})
        assert (await client.get(ROOT + "/status", params={"task_id": task.id})).json()["can_start"] is True
        begun = await client.post(ROOT + "/start", data=form)
        assert begun.status_code == 200
        active = form | {"lease": begun.json()["lease"], "processed": 1}
        assert (await client.post(ROOT + "/pause", data=active)).status_code == 200
        if change == "crm":
            with workspace.scope():
                await save_draft(task.id, task.version, {"task_type": "crm"})
        else:
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(Task)
                    .where(Task.id == task.id, Task.tenant_id == tenant_id)
                    .values(status=change, completed_at=func.clock_timestamp() if change == "done" else None)
                )
        assert (await client.get(ROOT + "/status", params={"task_id": task.id})).json()["can_start"] is False
        assert (await client.get(ROOT, params={"task_id": task.id})).status_code == 404
        assert (await client.get(ROOT, params={"task_id": task.id, "folder_id": form["folder_id"]})).status_code == 303
        assert (await client.post(ROOT + "/start", data=form | {"folder_id": str(uuid4())})).status_code == 404
        resumed = (await client.post(ROOT + "/start", data=form)).json()
        assert resumed["processed"] == 1
        assert (await client.post(ROOT + "/complete", data=active | {"lease": resumed["lease"]})).status_code == 200
        assert (await client.post(ROOT + "/start", data=form)).status_code == 404
    async with async_session_maker() as db:
        assert await db.scalar(select(func.count()).select_from(TaskRun).where(TaskRun.task_id == task.id)) == 0
