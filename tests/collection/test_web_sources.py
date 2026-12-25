"""Sources v2: the collection mode and token owner are visible and editable.

Before this, `params["mode"]` (which layer fetches — API, bot updates, or a
personal L2 session) and `params["token_owner"]` (whose personal token collects)
existed in the data model and were honoured by `app/services/social/owner.py`,
but the web UI never showed them: a user could not see why a source was silent,
let alone fix it.

These tests pin what was actually broken — the values reach `params`, a foreign
`token_owner` is refused instead of silently stored, an unknown mode is named
rather than coerced — plus the detail page that answers "why is nothing
collected from it?".
"""

from __future__ import annotations

import re
import secrets

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import Platform, Role, Source, User
from app.models.managers.tenant_manager import TenantUserManager, tenants
from app.types import PlatformRoleType, WorkspaceRoleType
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.legacy_task_deletion import delete_legacy_schedule
from tests.shared.legacy_task_edits import update_legacy_schedule

CSRF_RE = re.compile(r'name="_csrf" value="([^"]+)"')
DENIED = "Недостаточно прав для этого действия"


async def _client() -> AsyncClient:
    app = create_application()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", follow_redirects=True)


def _name(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(4)}"


async def _csrf(client: AsyncClient, path: str) -> str:
    page = await client.get(path)
    assert page.status_code == 200
    match = CSRF_RE.search(page.text)
    assert match, f"no csrf input on {path}"
    return match.group(1)


async def _register(client: AsyncClient, prefix: str) -> tuple[User, int]:
    username = _name(prefix)
    token = await _csrf(client, "/register")
    resp = await client.post(
        "/register",
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": "secret-password-1",
            "workspace": f"{prefix} workspace",
            "_csrf": token,
        },
    )
    assert resp.status_code == 200
    user = await User.objects.get(username=username)
    memberships = await TenantUserManager().web_memberships(user.id)
    assert user is not None and memberships
    return user, memberships[0].tenant_id


async def _login(client: AsyncClient, username: str, password: str = "secret-password-1") -> None:
    token = await _csrf(client, "/login")
    resp = await client.post("/login", data={"username": username, "password": password, "_csrf": token})
    assert resp.status_code == 200


async def _invitee(prefix: str, role_type: WorkspaceRoleType, tenant_id: int) -> User:
    """A standard platform user with the supplied workspace membership role."""
    role = await Role.objects.get(codename=PlatformRoleType.USER.value)
    username = _name(prefix)
    user = await User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="secret-password-1",
        role_id=role.id,
    )
    await TenantUserManager().add_web_member(tenant_id=tenant_id, user_id=user.id, role=role_type.value)
    return user


async def _platform_value() -> str:
    platform = await Platform.objects.filter(is_active=True).first()
    assert platform is not None, "the test database seeds platforms"
    return platform.platform_type.db_value


async def _drop(user: User | None, tenant_id: int | None) -> None:
    # The registering user owns the workspace, so the workspace goes first:
    # deleting the account while it still holds a tenant is refused (409).
    if tenant_id is not None:
        await tenants.delete_by_id(tenant_id)
    if user is not None:
        await User.objects.delete_user(user.id)


async def _make_source(client: AsyncClient, name: str, mode: str = "pull", owner_id: int | None = None) -> int:
    """Create a source through the real add form and return its id."""
    external_id = secrets.token_hex(6)
    token = await _csrf(client, "/sources")
    resp = await client.post(
        "/sources",
        data={
            "name": name,
            "platform": await _platform_value(),
            "external_id": external_id,
            "source_type": "user",
            "mode": mode,
            "token_owner": str(owner_id or ""),
            "_csrf": token,
        },
    )
    assert resp.status_code == 200, "the add form refused a valid source"
    with tenant_scope(bypass=True):
        source = await Source.objects.filter(external_id=external_id).first()
    assert source is not None
    return source.id


async def _drop_source(source_id: int | None) -> None:
    if source_id is not None:
        with tenant_scope(bypass=True):
            await Source.objects.delete(id=source_id)


async def test_the_sources_page_does_not_push_the_vk_login():
    """The sources page no longer carries a VK badge; Settings owns that state.

    What it must still get right is *silence*: with no source that needs a
    personal token, nothing about VK is shown at all. A login button parked on
    this page was noise for everyone whose collection works with the community
    token alone.
    """
    client = await _client()
    user, tenant_id = await _register(client, "vkbadge")
    try:
        await _login(client, user.username)

        from app.models.managers.user_credential_manager import user_credentials

        page = await client.get("/sources")
        assert page.status_code == 200
        assert "Войти через VK ID" not in page.text

        await user_credentials.store(
            user_id=user.id,
            platform="vk",
            kind="user_token",
            secret="test-token",
            label="VK test",
        )
        page = await client.get("/sources")
        assert page.status_code == 200
        assert "Войти через VK ID" not in page.text
    finally:
        await _drop(user, tenant_id)


def _lane_delete_control(page, source_id, *, reason=None):
    """The action must belong to this source's menu, regardless of attribute order."""
    row = BeautifulSoup(page.text, "html.parser").select_one(f'tr[data-source-id="{source_id}"]')
    assert row is not None and row.select_one(f'a[href="/web/sources/{source_id}"]')
    (button,) = row.select('button.sources-delete[role="menuitem"]')
    form = row.select_one(f'form[action="/web/sources/{source_id}/delete"]')
    if reason is not None:
        assert button["type"] == "button" and button.has_attr("disabled")
        assert button["title"] == button["aria-label"] == reason
        assert form is None
    else:
        assert button["type"] == "submit" and not button.has_attr("disabled")
        assert form is not None and button.find_parent("form") is form
        assert form["data-source-review"] == f"/web/sources/{source_id}/delete-review"


async def test_task_scoped_query_lane_is_listed_with_its_owning_task_named():
    """A task's search lane is on the list, marked as its task's own search.

    The row is real (staged items keep a stable `source_id`), so hiding it
    made the page show fewer sources than a task actually reads. It stays
    distinct from a workspace source: the badge names the owning task, and
    the list offers no delete for it — the lane is removed in its task.
    """
    from app.types import SourceType

    client = await _client()
    user, tenant_id = await _register(client, "lanefilter")
    task = lane = visible = None
    try:
        await _login(client, user.username)
        platform = await Platform.objects.filter(is_active=True).first()
        assert platform is not None
        with tenant_scope(bypass=True):
            task = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("lane-task"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
            )
            lane = await Source.objects.create(
                tenant_id=tenant_id,
                platform_id=platform.id,
                name=_name("lane-query"),
                external_id=secrets.token_hex(6),
                source_type=SourceType.SEARCH,
                owner_task_id=task.id,
            )
            visible = await Source.objects.create(
                tenant_id=tenant_id,
                platform_id=platform.id,
                name=_name("known-wall"),
                external_id=secrets.token_hex(6),
                source_type=SourceType.GROUP,
            )

        page = await client.get("/sources")
        assert page.status_code == 200
        assert lane.name in page.text, "a task-owned lane is listed with the workspace sources"
        assert "Поиск задачи" in page.text, "the lane row is badged as a task's own search"
        assert task.name in page.text, "the badge names the owning task"
        assert f'href="/web/tasks/legacy/agent/{task.id}"' in page.text, "the badge links to the owning task"
        assert visible.name in page.text
        # The owner is active, so list and detail render a disabled delete
        # control with the same task-specific reason. The source remains
        # visible beside a deletable ordinary source.
        reason = (
            f"Используется активной задачей №{task.id} «{task.name}» — "
            "остановите поиск или удалите источник в задаче"
        )
        _lane_delete_control(page, lane.id, reason=reason)
        assert f'action="/web/sources/{visible.id}/delete"' in page.text
        detail = await client.get(f"/sources/{lane.id}")
        assert detail.status_code == 200
        assert f'title="{reason}"' in detail.text

        # The lane is also outside the "all active sources" fallback: it belongs
        # to one task and must not become another task's collection target.
        from types import SimpleNamespace

        from app.jobs.handlers import _resolve_sources
        from app.models.managers.agent_task_manager import AgentTaskManager

        with tenant_scope(tenant_id):
            active = await AgentTaskManager().get_workspace_active_source_ids()
            resolved = await _resolve_sources(SimpleNamespace(id=task.id, tenant_id=tenant_id, sources=[], payload={}))
        assert visible.id in active
        assert lane.id not in active
        resolved_ids = {source.id for source in resolved}
        assert visible.id in resolved_ids
        assert lane.id not in resolved_ids
    finally:
        with tenant_scope(bypass=True):
            if task is not None:
                await delete_legacy_schedule(task.id)
            if visible is not None:
                await Source.objects.delete(id=visible.id)
        await _drop(user, tenant_id)


# ── delete ───────────────────────────────────────────────────────────────────


async def _row_source(tenant_id: int, name: str, **extra) -> Source:
    """A Source row in a given workspace, for tests that run under the real guard.

    In tenancy mode `Source.objects.create` is permission-gated and stamps the
    tenant from the active scope, so the row is created inside the workspace's
    scope with the `source.create` service grant — the same pattern the
    tenancy-marked detail tests use.
    """
    from app.core.permissions import service_permission_scope
    from app.types import SourceType

    platform = await Platform.objects.filter(is_active=True).first()
    assert platform is not None, "the test database seeds platforms"
    extra.setdefault("source_type", SourceType.GROUP)
    with tenant_scope(tenant_id), service_permission_scope("source", "create"):
        return await Source.objects.create(
            tenant_id=tenant_id,
            platform_id=platform.id,
            name=name,
            external_id=_name("del-ext"),
            is_active=True,
            **extra,
        )


@pytest.mark.tenancy
async def test_delete_removes_a_workspace_source_and_lands_on_the_list():
    """Deleting a source: confirm on the page, land on the list, cascade named.

    Both pages that show a source offer the delete through the shared confirm
    dialog; the successful delete redirects to `/sources`, the flash names
    the cascade (analytics go with the row), and the row is gone from the list.
    """
    client = await _client()
    user, tenant_id = await _register(client, "SrcDelRow")
    name = _name("doomed")
    source = None
    try:
        await _login(client, user.username)
        source = await _row_source(tenant_id, name)

        detail = await client.get(f"/sources/{source.id}")
        assert detail.status_code == 200
        assert f'action="/web/sources/{source.id}/delete"' in detail.text
        assert 'data-confirm-title="Удалить источник?"' in detail.text
        listing = await client.get("/sources")
        assert f'action="/web/sources/{source.id}/delete"' in listing.text
        # The list's delete action is an icon (a trash SVG with title and
        # aria-label), not a text button: the shared confirm dialog carries
        # the wording, so the bare icon stays safe.
        delete_form = re.search(
            rf'<form[^>]*action="/web/sources/{source.id}/delete".*?</form>',
            listing.text,
            re.DOTALL,
        )
        assert delete_form, "the list still offers the delete for a workspace source"
        assert "<svg" in delete_form.group(0), "the delete control is the trash icon"
        assert f'aria-label="Удалить источник {name}"' in delete_form.group(0)
        assert ">Удалить</button>" not in re.sub(r"\s+", "", delete_form.group(0))

        token = await _csrf(client, f"/sources/{source.id}")
        refused = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
        assert "подтвердите удаление заново" in refused.text
        preview = await client.post(f"/sources/{source.id}/delete-review", data={"_csrf": token})
        assert preview.status_code == 200 and preview.headers["cache-control"] == "no-store"
        resp = await client.post(
            f"/sources/{source.id}/delete", data={"_csrf": token, "confirmation": preview.json()["confirmation"]}
        )
        assert resp.status_code == 200
        assert str(resp.url).endswith("/sources")
        assert "удалён вместе с его аналитикой" in resp.text
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is None
        listing = await client.get("/sources")
        assert name not in listing.text
    finally:
        if source is not None:
            await _drop_source(source.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_delete_refuses_the_last_source_of_a_running_task():
    """The last named source of a running task is not deleted under it.

    An empty link set means "all active sources", so letting the last explicit
    source disappear would silently repoint a running task at the whole
    workspace. The POST is refused with a flash naming the task and the way
    out — remove the source inside the task; the row, the link and the running
    task are all untouched.
    """
    from app.core.permissions import service_permission_scope
    from app.models import AgentTask
    from app.models.managers.agent_task_manager import AgentTaskManager

    client = await _client()
    user, tenant_id = await _register(client, "SrcDelScope")
    task = source = None
    try:
        await _login(client, user.username)
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "create"):
            task = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("only-source-task"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
            )
        source = await _row_source(tenant_id, _name("last-source"))
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "update"):
            assert await AgentTaskManager().add_sources(task.id, [source.id]) == 1

        token = await _csrf(client, f"/sources/{source.id}")
        resp = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})

        assert resp.status_code == 200
        assert str(resp.url).endswith(f"/sources/{source.id}")
        assert "используется активной задачей" in resp.text
        assert f"№{task.id}" in resp.text
        assert "удалите его в задаче" in resp.text
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
        # The task was neither paused nor widened: still running, still on
        # exactly the source the operator chose, with no pause note written.
        with tenant_scope(tenant_id):
            row = await AgentTask.objects.get(id=task.id)
        assert row is not None
        assert row.is_active is True
        assert row.last_error is None
        with tenant_scope(tenant_id):
            assert await AgentTaskManager().get_sources(task.id) == [source.id]
    finally:
        if source is not None:
            await _drop_source(source.id)
        if task is not None:
            with tenant_scope(tenant_id), service_permission_scope("agenttask", "delete"):
                await delete_legacy_schedule(task.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_delete_refuses_a_paused_tasks_last_source_and_preserves_scope():
    """A paused task cannot lose its last explicit source and later widen."""
    from app.core.permissions import service_permission_scope
    from app.models import AgentTask
    from app.models.managers.agent_task_manager import AgentTaskManager

    client = await _client()
    user, tenant_id = await _register(client, "SrcDelPaused")
    task = source = None
    try:
        await _login(client, user.username)
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "create"):
            task = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("paused-reader"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
            )
        source = await _row_source(tenant_id, _name("paused-source"))
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "update"):
            assert await AgentTaskManager().add_sources(task.id, [source.id]) == 1
            await AgentTaskManager().update_by_id(task.id, is_active=False)

        token = await _csrf(client, f"/sources/{source.id}")
        resp = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})

        assert resp.status_code == 200
        assert str(resp.url).endswith(f"/sources/{source.id}")
        assert f"№{task.id}" in resp.text
        assert "удалите" in resp.text.lower()
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
        with tenant_scope(tenant_id):
            row = await AgentTask.objects.get(id=task.id)
            assert row is not None and row.is_active is False
            assert await AgentTaskManager().get_sources(task.id) == [source.id]
        from types import SimpleNamespace

        from app.jobs.handlers import _resolve_sources

        with tenant_scope(tenant_id), service_permission_scope("agenttask", "update"):
            await update_legacy_schedule(task.id, is_active=True)
        with tenant_scope(tenant_id):
            resolved = await _resolve_sources(SimpleNamespace(id=task.id, tenant_id=tenant_id, sources=[], payload={}))
        assert {row.id for row in resolved} == {source.id}
    finally:
        if source is not None:
            await _drop_source(source.id)
        if task is not None:
            with tenant_scope(tenant_id), service_permission_scope("agenttask", "delete"):
                await delete_legacy_schedule(task.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_delete_refusal_names_every_active_task_in_the_plural():
    """Two running tasks read the source: the flash names both, in plural.

    Every task standing in the way has to give the source up inside itself,
    so the operator must see all of them at once — the refusal lists every
    active reader, not just the first.
    """
    from app.core.permissions import service_permission_scope
    from app.models import AgentTask
    from app.models.managers.agent_task_manager import AgentTaskManager

    client = await _client()
    user, tenant_id = await _register(client, "SrcDelPlural")
    first = second = None
    source = None
    try:
        await _login(client, user.username)
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "create"):
            first = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("plural-reader-one"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
            )
            second = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("plural-reader-two"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
            )
        source = await _row_source(tenant_id, _name("shared-source"))
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "update"):
            assert await AgentTaskManager().add_sources(first.id, [source.id]) == 1
            assert await AgentTaskManager().add_sources(second.id, [source.id]) == 1

        token = await _csrf(client, f"/sources/{source.id}")
        resp = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})

        assert resp.status_code == 200
        assert str(resp.url).endswith(f"/sources/{source.id}")
        assert "используется активными задачами" in resp.text
        assert f"№{first.id}, №{second.id}" in resp.text
        assert "удалите их в задачах" in resp.text
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
        with tenant_scope(tenant_id):
            rows = {task_id: await AgentTask.objects.get(id=task_id) for task_id in (first.id, second.id)}
        assert all(row is not None and row.is_active is True for row in rows.values())
    finally:
        if source is not None:
            await _drop_source(source.id)
        for task in (first, second):
            if task is not None:
                with tenant_scope(tenant_id), service_permission_scope("agenttask", "delete"):
                    await delete_legacy_schedule(task.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_delete_refuses_another_workspaces_source():
    """The workspace boundary holds on delete: not-found abroad, row survives.

    B owns a workspace of their own, so the route's guard is the tenant filter —
    A's source is simply not in B's scope, and the row stays A's.
    """
    owner = other = None
    owner_tenant = other_tenant = None
    source = None
    try:
        async with await _client() as owner_client:
            owner, owner_tenant = await _register(owner_client, "SrcDelOwn")
        async with await _client() as intruder_client:
            other, other_tenant = await _register(intruder_client, "SrcDelOth")
        source = await _row_source(owner_tenant, _name("private"))

        async with await _client() as intruder_client:
            await _login(intruder_client, other.username)
            detail = await intruder_client.get(f"/sources/{source.id}")
            assert detail.status_code == 200
            assert f'action="/web/sources/{source.id}/delete"' not in detail.text

            token = await _csrf(intruder_client, "/sources")
            resp = await intruder_client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
            assert resp.status_code == 200
            assert "Источник не найден" in resp.text

        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
    finally:
        if source is not None:
            await _drop_source(source.id)
        if other is not None:
            await _drop(other, other_tenant)
        if owner is not None:
            await _drop(owner, owner_tenant)


@pytest.mark.tenancy
async def test_delete_refuses_a_task_owned_query_lane():
    """An active lane owner blocks deletion and both pages show the reason.

    Ownership alone does not block a paused orphan lane. While its task runs,
    however, the source is a live query target; both pages show a disabled
    control, and a direct POST is refused without changing the task.
    """
    from app.core.permissions import service_permission_scope
    from app.types import SourceType

    client = await _client()
    user, tenant_id = await _register(client, "SrcDelLane")
    task = None
    source = None
    try:
        await _login(client, user.username)
        platform = await Platform.objects.filter(is_active=True).first()
        assert platform is not None
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "create"):
            task = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("lane-task"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
            )
        source = await _row_source(tenant_id, _name("lane-query"), owner_task_id=task.id, source_type=SourceType.SEARCH)

        detail = await client.get(f"/sources/{source.id}")
        assert detail.status_code == 200
        assert f'action="/web/sources/{source.id}/delete"' not in detail.text
        reason = (
            f"Используется активной задачей №{task.id} «{task.name}» — "
            "остановите поиск или удалите источник в задаче"
        )
        assert f'title="{reason}"' in detail.text
        listing = await client.get("/sources")
        _lane_delete_control(listing, source.id, reason=reason)

        token = await _csrf(client, f"/sources/{source.id}")
        resp = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
        assert resp.status_code == 200
        assert f"используется активной задачей №{task.id}" in resp.text
        assert "удалите его в задаче" in resp.text
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
    finally:
        if source is not None:
            await _drop_source(source.id)
        if task is not None:
            with tenant_scope(tenant_id), service_permission_scope("agenttask", "delete"):
                await delete_legacy_schedule(task.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_a_paused_orphan_lane_keeps_enabled_delete_controls():
    """A paused owner with no explicit link leaves a deletable orphan lane."""
    from app.core.permissions import service_permission_scope
    from app.models.managers.agent_task_manager import AgentTaskManager
    from app.types import SourceType

    client = await _client()
    user, tenant_id = await _register(client, "SrcDelOrph")
    task = source = None
    try:
        await _login(client, user.username)
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "create"):
            task = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("paused-lane-task"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
                is_active=False,
            )
        source = await _row_source(
            tenant_id, _name("orphan-lane"), owner_task_id=task.id, source_type=SourceType.SEARCH
        )

        listing = await client.get("/sources")
        _lane_delete_control(listing, source.id)
        detail = await client.get(f"/sources/{source.id}")
        assert f'action="/web/sources/{source.id}/delete"' in detail.text

        token = await _csrf(client, f"/sources/{source.id}")
        refused = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
        assert "подтвердите удаление заново" in refused.text
        preview = await client.post(f"/sources/{source.id}/delete-review", data={"_csrf": token})
        assert preview.status_code == 200 and preview.headers["cache-control"] == "no-store"
        response = await client.post(
            f"/sources/{source.id}/delete", data={"_csrf": token, "confirmation": preview.json()["confirmation"]}
        )
        assert response.status_code == 200
        assert str(response.url).endswith("/sources")
        assert "удалён вместе с его аналитикой" in response.text
        with tenant_scope(tenant_id):
            assert await Source.objects.get(id=source.id) is None
            paused = await AgentTaskManager().get(id=task.id)
        source = None
        assert paused is not None and paused.is_active is False and paused.last_error is None
    finally:
        if source is not None:
            await _drop_source(source.id)
        if task is not None:
            with tenant_scope(tenant_id), service_permission_scope("agenttask", "delete"):
                await delete_legacy_schedule(task.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_delete_refuses_a_source_an_active_task_reads():
    """An active task's source is not deletable from the source pages.

    The delete would silently drain the running task's scope, so the POST is
    refused with a flash naming the task, and the detail page states the
    reason instead of offering a button that can only fail later. A paused
    task no longer blocks: its schedule is off, the source may be retired.
    """
    from app.core.permissions import service_permission_scope
    from app.models.managers.agent_task_manager import AgentTaskManager

    client = await _client()
    user, tenant_id = await _register(client, "SrcDelActive")
    task = None
    source = None
    try:
        await _login(client, user.username)
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "create"):
            task = await create_legacy_schedule(
                tenant_id=tenant_id,
                name=_name("reader-task"),
                job_type="collect",
                cron_expr="0 9 * * *",
                payload={},
                is_active=True,
            )
        source = await _row_source(tenant_id, _name("in-use"))
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "update"):
            assert await AgentTaskManager().add_sources(task.id, [source.id]) == 1

        # The page says so up front: no delete action, the task named instead.
        detail = await client.get(f"/sources/{source.id}")
        assert detail.status_code == 200
        assert f'action="/web/sources/{source.id}/delete"' not in detail.text
        assert "Используется активной задачей" in detail.text
        assert f"№{task.id}" in detail.text
        assert "удалите источник в настройках задачи" in detail.text

        # The POST is refused with a flash naming the task; the row survives.
        token = await _csrf(client, f"/sources/{source.id}")
        resp = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
        assert resp.status_code == 200
        assert "используется активной задачей" in resp.text
        assert f"№{task.id}" in resp.text
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None

        # A paused task is still blocked when this is its last explicit source.
        with tenant_scope(tenant_id), service_permission_scope("agenttask", "update"):
            await AgentTaskManager().update_by_id(task.id, is_active=False)
        token = await _csrf(client, f"/sources/{source.id}")
        resp = await client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
        assert resp.status_code == 200
        assert str(resp.url).endswith(f"/sources/{source.id}")
        assert f"№{task.id}" in resp.text
        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
        with tenant_scope(tenant_id):
            assert await AgentTaskManager().get_sources(task.id) == [source.id]
    finally:
        if source is not None:
            await _drop_source(source.id)
        if task is not None:
            with tenant_scope(tenant_id), service_permission_scope("agenttask", "delete"):
                await delete_legacy_schedule(task.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_delete_requires_the_source_delete_permission():
    """Without `source.delete` the button is gone and the POST is refused.

    A viewer may look at a source but not delete it: the detail page hides the
    form, and the POST hits `guard_web`, which flashes the standing denial and
    redirects back — the row survives.
    """
    client = await _client()
    owner, tenant_id = await _register(client, "SrcDelPerm")
    source = None
    member = None
    try:
        await _login(client, owner.username)
        source = await _row_source(tenant_id, _name("protected"))
        member = await _invitee("SrcDelNope", WorkspaceRoleType.VIEWER, tenant_id)

        async with await _client() as viewer_client:
            await _login(viewer_client, member.username)
            detail = await viewer_client.get(f"/sources/{source.id}")
            assert detail.status_code == 200
            assert f'action="/web/sources/{source.id}/delete"' not in detail.text

            token = await _csrf(viewer_client, "/sources")
            resp = await viewer_client.post(f"/sources/{source.id}/delete", data={"_csrf": token})
            assert resp.status_code == 200
            assert str(resp.url).endswith("/sources")
            assert DENIED in resp.text

        with tenant_scope(bypass=True):
            assert await Source.objects.get(id=source.id) is not None
    finally:
        if source is not None:
            await _drop_source(source.id)
        if member is not None:
            await User.objects.delete_user(member.id)
        await _drop(owner, tenant_id)


# ── freshness ───────────────────────────────────────────────────────────────


async def _checked_at(source: Source, when) -> None:
    """Set a source's last check without going through the collector."""
    with tenant_scope(bypass=True):
        await Source.objects.update_by_id(source.id, last_checked=when)


@pytest.mark.tenancy
async def test_sources_page_reports_stale_and_never_checked_sources():
    """A quiet source is the operator's real question: which one, and since when.

    The window is `SOURCE_STALE_HOURS`; a source that was never checked is
    counted separately, because "older than N hours" would claim a check that
    never happened. An inactive source is not stale — nothing is expected of it.
    """
    from datetime import datetime, timedelta, timezone

    client = await _client()
    user, tenant_id = await _register(client, "SrcFresh")
    created = []
    try:
        await _login(client, user.username)
        now = datetime.now(timezone.utc)
        fresh = await _row_source(tenant_id, _name("fresh"))
        created.append(fresh.id)
        await _checked_at(fresh, now - timedelta(hours=1))
        stale = await _row_source(tenant_id, _name("stale"))
        created.append(stale.id)
        await _checked_at(stale, now - timedelta(hours=30))
        never = await _row_source(tenant_id, _name("never"))
        created.append(never.id)
        paused = await _row_source(tenant_id, _name("paused"))
        created.append(paused.id)
        with tenant_scope(bypass=True):
            await Source.objects.update_by_id(paused.id, is_active=False, last_checked=now - timedelta(hours=100))

        page = await client.get("/sources")
        assert page.status_code == 200
        assert "Ожидают проверки: 2 из 3." in page.text
        assert "Ещё не проверяли: 1." in page.text
        # Per-row state: the stale one and the never-checked one are marked, the
        # fresh one is not.
        assert "Без проверки более 24 ч" in page.text
        assert "Проверок ещё не было" in page.text
        assert f'<a href="/web/sources/{fresh.id}"' in page.text
        fresh_row = page.text.split(f'<a href="/web/sources/{fresh.id}"', 1)[1].split("</tr>", 1)[0]
        assert "Без проверки более 24 ч" not in fresh_row and "Проверок ещё не было" not in fresh_row
    finally:
        for source_id in created:
            await _drop_source(source_id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_sources_page_hides_the_freshness_banner_when_everything_is_checked():
    from datetime import datetime, timezone

    client = await _client()
    user, tenant_id = await _register(client, "SrcFreshOk")
    source = None
    try:
        await _login(client, user.username)
        source = await _row_source(tenant_id, _name("checked"))
        await _checked_at(source, datetime.now(timezone.utc))

        page = await client.get("/sources")
        assert page.status_code == 200
        assert "Ожидают проверки:" not in page.text
    finally:
        if source is not None:
            await _drop_source(source.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_the_freshness_window_comes_from_the_setting(monkeypatch):
    """The hours are configured, not hard-coded in the page or the template."""
    from datetime import datetime, timedelta, timezone

    from app.core.config import settings

    monkeypatch.setattr(settings, "SOURCE_STALE_HOURS", 2)
    client = await _client()
    user, tenant_id = await _register(client, "SrcFreshWin")
    source = None
    try:
        await _login(client, user.username)
        source = await _row_source(tenant_id, _name("three-hours"))
        await _checked_at(source, datetime.now(timezone.utc) - timedelta(hours=3))

        page = await client.get("/sources")
        assert "Без проверки более 2 ч" in page.text
    finally:
        if source is not None:
            await _drop_source(source.id)
        await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_the_freshness_signal_is_hidden_without_source_view(monkeypatch):
    """`source.view` gates the signal, not just the page's navigation entry."""
    from datetime import datetime, timedelta, timezone

    from app.web import sources as sources_web

    client = await _client()
    user, tenant_id = await _register(client, "SrcFreshAcl")
    source = None
    try:
        await _login(client, user.username)
        source = await _row_source(tenant_id, _name("stale-hidden"))
        await _checked_at(source, datetime.now(timezone.utc) - timedelta(hours=48))

        original = sources_web.perms_can
        monkeypatch.setattr(
            sources_web,
            "perms_can",
            lambda request, model, action: False if model == "source" else original(request, model, action),
        )

        page = await client.get("/sources")
        assert page.status_code == 200
        assert "Ожидают проверки:" not in page.text
        assert "Без проверки более 24 ч" not in page.text
    finally:
        if source is not None:
            await _drop_source(source.id)
        await _drop(user, tenant_id)


async def _platform_id(db_value: str) -> int:
    for platform in await Platform.objects.filter(is_active=True):
        if platform.platform_type.db_value == db_value:
            return platform.id
    raise AssertionError(f"the test database seeds the {db_value} platform")


async def _source_on_platform(tenant_id: int, name: str, db_value: str) -> Source:
    from app.core.permissions import service_permission_scope
    from app.types import SourceType

    platform_id = await _platform_id(db_value)
    with tenant_scope(tenant_id), service_permission_scope("source", "create"):
        return await Source.objects.create(
            tenant_id=tenant_id,
            platform_id=platform_id,
            name=name,
            external_id=_name("dialog-ext"),
            source_type=SourceType.GROUP,
            is_active=True,
        )


async def test_the_wizard_dialog_route_filters_by_the_requested_platform():
    """The wizard URL is the filter: the fragment never lists another platform."""
    client = await _client()
    user, tenant_id = await _register(client, "SrcDialog")
    vk = telegram = None
    try:
        await _login(client, user.username)
        vk = await _source_on_platform(tenant_id, _name("dialog-vk"), "vk")
        telegram = await _source_on_platform(tenant_id, _name("dialog-tg"), "telegram")

        page = await client.get("/web/sources/dialog?platform=telegram")

        assert page.status_code == 200
        assert telegram.name in page.text
        assert vk.name not in page.text
        assert "Источники выбранной платформы (Telegram)" in page.text
        assert f'data-source-review="/web/sources/{telegram.id}/delete-review"' in page.text
        assert 'type="hidden" name="confirmation" value=""' in page.text
        assert 'name="return_to" value="/web/sources/dialog?platform=telegram"' in page.text
        # The fragment is the compact modal body, not the standalone page.
        assert 'id="sources-dialog-table"' in page.text
        assert "Создан" not in page.text
    finally:
        for source in (vk, telegram):
            if source is not None:
                await _drop_source(source.id)
        await _drop(user, tenant_id)


async def test_retired_sources_tab_opens_the_grouped_catalog():
    """Follow the old bookmark through the authorized catalog route."""
    client = await _client()
    user, tenant_id = await _register(client, "SrcSettings")
    vk = telegram = None
    try:
        await _login(client, user.username)
        vk = await _source_on_platform(tenant_id, _name("settings-vk"), "vk")
        telegram = await _source_on_platform(tenant_id, _name("settings-tg"), "telegram")

        page = await client.get("/web/settings?tab=sources")
        assert page.history[0].status_code == 302
        assert page.url.path == "/web/sources"
        assert "data-source-catalog" in page.text

        assert page.status_code == 200
        assert vk.name in page.text and telegram.name in page.text
        assert page.text.index(vk.name) < page.text.index(telegram.name), "ВКонтакте sorts before Телеграм"
        assert "Создан" not in page.text
        assert f'data-source-dialog-url="/web/sources/{telegram.id}/dialog"' in page.text
        assert f'action="/web/sources/{telegram.id}/delete"' in page.text
        assert f'data-source-review="/web/sources/{telegram.id}/delete-review"' in page.text
        assert 'type="hidden" name="confirmation" value=""' in page.text
        assert 'name="return_to" value="/web/sources"' in page.text
    finally:
        for source in (vk, telegram):
            if source is not None:
                await _drop_source(source.id)
        await _drop(user, tenant_id)
