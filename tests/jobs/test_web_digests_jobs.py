"""`/digests` and `/jobs` — the two "what happened?" pages (stage E).

Both pages expose history plus one mutation, and the tests below aim at the
three things that could quietly be wrong:

* **scope** — an ordinary member must see only their workspace's rows. The
  managers' tenant guard is bypassed in tests (`tests/conftest.py`), so this is
  asserted through the page's own predicate, with two workspaces on screen.
* **the mutation is not a free action** — a read-only member gets no button and
  a refused direct POST (no `digest_runs` / `jobs` row written).
* **the distinction the pages exist for** — a preview never publishes and
  never summarises, and a non-retryable job cannot be re-run.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import DigestRun, Job, User
from app.models.managers.tenant_manager import TenantUserManager
from app.types import PlatformRoleType, WorkspaceRoleType
from app.web.digests import valid_period

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.scheduling.agent_task import AgentTask

CSRF_RE = re.compile(r'name="_csrf" value="([^"]+)"')
DENIED = "Недостаточно прав"
PASSWORD = "secret-password-1"


# ── pure rules ─────────────────────────────────────────────────────────────


def test_valid_period_falls_back_instead_of_passing_through() -> None:
    # `period` reaches the builder, which maps it to a date window — an unknown
    # value must not become a window, so it degrades to the default.
    assert valid_period("week") == "week"
    assert valid_period("month") == "month"
    assert valid_period("nonsense") == "day"
    assert valid_period(None) == "day"
    assert valid_period("../../../etc/passwd") == "day"


def test_nav_ships_both_pages() -> None:
    from app.web.nav import NAV_ITEMS

    ready = {item.key: item.href for item in NAV_ITEMS if item.ready}
    assert ready["digests"] == "/digests"
    assert ready["jobs"] == "/jobs"


# ── fixtures ───────────────────────────────────────────────────────────────


async def _client() -> AsyncClient:
    app = create_application()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", follow_redirects=True)


async def _csrf(client: AsyncClient, path: str) -> str:
    page = await client.get(path)
    assert page.status_code == 200, f"{path} -> {page.status_code}"
    match = CSRF_RE.search(page.text)
    assert match, f"no csrf input on {path}"
    return match.group(1)


async def _register(client: AsyncClient, prefix: str) -> tuple[User, int]:
    """Sign up: the new user owns a fresh workspace (membership role `owner`)."""
    username = _name(prefix)
    token = await _csrf(client, "/register")
    resp = await client.post(
        "/register",
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": PASSWORD,
            "workspace": f"{prefix} workspace",
            "_csrf": token,
        },
    )
    assert resp.status_code == 200
    user = await User.objects.get(username=username)
    memberships = await TenantUserManager().web_memberships(user.id)
    assert memberships
    return user, memberships[0].tenant_id


async def _invitee(username: str, role: WorkspaceRoleType, tenant_id: int, password: str = PASSWORD) -> User:
    """Create a user and attach them to `tenant_id` with a platform role."""
    from app.models import PlatformRole

    role_row = await PlatformRole.objects.get(codename=PlatformRoleType.USER.value)
    user = await User.objects.create_user(
        username=_name(username),
        email=f"{_name(username)}@example.com",
        password=password,
        role_id=role_row.id,
    )
    await TenantUserManager().add_web_member(tenant_id=tenant_id, user_id=user.id, role=role.value)
    return user


async def _login(client: AsyncClient, username: str, password: str = PASSWORD) -> None:
    token = await _csrf(client, "/login")
    resp = await client.post("/login", data={"username": username, "password": password, "_csrf": token})
    assert resp.status_code == 200


def _name(prefix: str) -> str:
    import secrets

    return f"{prefix}{secrets.token_hex(4)}"


async def _cleanup(*users: User | None) -> None:
    """Remove the test users and the workspaces they signed up into.

    The workspace matters as much as the user: `jobs` and `digest_runs` rows
    hang off the tenant, so leaving it behind would leak these fixtures into
    the next test's page.
    """
    from sqlalchemy import delete

    from app.core.database import async_session_maker
    from app.models import UserServicePlan
    from app.models.managers.tenant_manager import tenants

    for user in users:
        if user is None:
            continue
        memberships = await TenantUserManager().web_memberships(user.id)
        tenant_ids = [m.tenant_id for m in memberships]
        for tenant_id in tenant_ids:
            await tenants.delete_by_id(tenant_id)
        # Synthetic registration owns a service-plan row. Remove its fixture
        # before exercising the guarded account deletion lane.
        async with async_session_maker() as session, session.begin():
            await session.execute(delete(UserServicePlan).where(UserServicePlan.user_id == user.id))
        await User.objects.delete_user(user.id)


async def _seed_job(
    tenant_id: int,
    status: str,
    job_type: str = "collect",
    error: str | None = None,
    agent_task_id: int | None = None,
) -> Job:
    """A job row in an explicit workspace (bypass: the tests disable the guard)."""
    with tenant_scope(bypass=True):
        return await Job.objects.create(
            tenant_id=tenant_id,
            job_type=job_type,
            status=status,
            run_at=datetime.now(timezone.utc),
            error=error,
            agent_task_id=agent_task_id,
        )


async def _seed_task(tenant_id: int, name: str = "Сбор VK") -> "AgentTask":
    from app.models.scheduling.agent_task import AgentTask

    with tenant_scope(bypass=True):
        return await AgentTask.objects.create(
            tenant_id=tenant_id,
            name=name,
            job_type="collect",
            cron_expr="0 * * * *",
            is_active=False,
        )


async def _seed_digest_run(tenant_id: int, status: str, channel: str = "telegram") -> DigestRun:
    today = date.today()
    with tenant_scope(bypass=True):
        return await DigestRun.objects.create(
            tenant_id=tenant_id,
            period="day",
            period_start=today,
            period_end=today + timedelta(days=1),
            channel=channel,
            chat_id="-100123",
            status=status,
            content="содержимое дайджеста",
            llm_cost=0.02 if status == "sent" else None,
        )


async def _as_admin_plus(user: User) -> User:
    """Assign platform ADMIN without granting web access across workspace scope."""
    from app.models import PlatformRole

    role = await PlatformRole.objects.get_by_codename(PlatformRoleType.ADMIN)
    await User.objects.update_by_id(user.id, role_id=role.id)
    return user


# ── /digests ───────────────────────────────────────────────────────────


async def test_digest_history_keeps_unlinked_transport_runs() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "DigOwner")
            await _seed_digest_run(tenant_id, "sent")
            await _seed_digest_run(tenant_id, "failed")
            await _seed_digest_run(tenant_id, "built", channel="web")

            page = await client.get("/digests")
            assert page.status_code == 200
            assert "Рассылки" in page.text
            assert "Доставка без привязки к задаче" in page.text
            assert "0.02" in page.text and "telegram" in page.text
            assert "Отправок ещё не было" not in page.text
            assert "содержимое дайджеста" not in page.text
            assert "ожидает доставки" not in page.text
    finally:
        await _cleanup(owner)


@pytest.mark.tenancy
async def test_digest_history_does_not_leak_another_workspace() -> None:
    owner: User | None = None
    other: User | None = None
    try:
        async with await _client() as mine, await _client() as theirs:
            owner, _my_tenant = await _register(mine, "DigMine")
            other, their_tenant = await _register(theirs, "DigTheirs")
            await _seed_digest_run(their_tenant, "sent")

            page = await mine.get("/digests")
            assert page.status_code == 200
            # The other workspace has a real `sent` run; it must not appear here.
            assert "Отправок ещё не было" in page.text
    finally:
        await _cleanup(other, owner)


async def test_preview_without_subscription_is_rejected_without_writes() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "DigPrev")

            page = await client.get("/digests/preview?period=week")
            assert page.status_code == 422

            with tenant_scope(bypass=True):
                runs = list(await DigestRun.objects.filter(tenant_id=tenant_id))
            assert runs == [], "a preview must not create a digest_runs row"
    finally:
        await _cleanup(owner)


async def test_workspace_preview_cannot_bypass_subscription_selection() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, _ = await _register(client, "DigPeriod")
            resp = await client.get("/digests/preview?period=../../etc")
            assert resp.status_code == 422
    finally:
        await _cleanup(owner)


async def test_read_only_member_cannot_send_a_digest() -> None:
    owner: User | None = None
    viewer: User | None = None
    tenant_id = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "DigROwner")
            viewer = await _invitee("DigRViewer", WorkspaceRoleType.VIEWER, tenant_id)

        async with await _client() as client:
            await _login(client, viewer.username)
            page = await client.get("/digests")
            assert page.status_code == 200
            # No send button for a role without the `digestrun.create` right.
            assert 'action="/digests/send-now"' not in page.text

            # The button is not the check: a crafted POST is refused and publishes nothing.
            token = CSRF_RE.search(page.text).group(1)
            resp = await client.post(
                "/digests/send-now", data={"period": "day", "_csrf": token}, follow_redirects=False
            )
            assert resp.status_code == 302 and resp.headers["location"] == "/digests"
            assert "Недостаточно прав для этого действия" in (await client.get("/digests")).text
            with tenant_scope(bypass=True):
                assert list(await DigestRun.objects.filter(tenant_id=tenant_id)) == []
    finally:
        await _cleanup(viewer, owner)


# ── /jobs ──────────────────────────────────────────────────────────────


@pytest.mark.tenancy
async def test_workspace_owner_can_open_queue() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobGate")
            await _seed_job(tenant_id, "failed", error="visible")
            page = await client.get("/jobs")
            assert page.status_code == 200
            assert "visible" in page.text
            assert "Очередь задач" in page.text
    finally:
        await _cleanup(owner)


@pytest.mark.tenancy
async def test_jobs_page_lists_queue_health_and_failures() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobOwner")
            pending = await _seed_job(tenant_id, "pending")
            failed = await _seed_job(tenant_id, "failed", error="connection reset by peer")

            page = await client.get("/jobs")
            assert page.status_code == 200
            assert "Задания" in page.text
            assert f"#{pending.id}" in page.text
            assert f"#{failed.id}" in page.text
            # The error text is the whole point of the page.
            assert "connection reset by peer" in page.text
    finally:
        await _cleanup(owner)


@pytest.mark.tenancy
async def test_jobs_page_does_not_leak_another_workspace() -> None:
    owner: User | None = None
    other: User | None = None
    try:
        async with await _client() as mine, await _client() as theirs:
            owner, _my_tenant = await _register(mine, "JobMine")
            other, their_tenant = await _register(theirs, "JobTheirs")
            await _seed_job(their_tenant, "failed", error="СОСЕДНИЙ-ВОРКСПЕЙС")

            page = await mine.get("/jobs")
            assert page.status_code == 200
            assert "СОСЕДНИЙ-ВОРКСПЕЙС" not in page.text
    finally:
        await _cleanup(other, owner)


async def test_only_failed_jobs_offer_a_rerun_button() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobBtn")
            failed = await _seed_job(tenant_id, "failed", error="boom")
            done = await _seed_job(tenant_id, "done")

            page = await client.get("/jobs")
            assert f'action="/jobs/{failed.id}/run"' in page.text
            # A finished job is not offered a re-run — that would be a no-op.
            assert f'action="/jobs/{done.id}/run"' not in page.text
    finally:
        await _cleanup(owner)


async def test_rerun_refuses_a_job_that_is_not_failed() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobNoRun")
            done = await _seed_job(tenant_id, "done")

            token = await _csrf(client, "/jobs")
            resp = await client.post(f"/jobs/{done.id}/run", data={"_csrf": token})
            assert resp.status_code == 200
            assert "перезапуск не требуется" in resp.text

            with tenant_scope(bypass=True):
                assert (await Job.objects.get(id=done.id)).status == "done"
    finally:
        await _cleanup(owner)


@pytest.mark.tenancy
async def test_platform_admin_as_workspace_viewer_cannot_open_queue() -> None:
    owner: User | None = None
    viewer: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobPlatformViewer")
            viewer = await _invitee("JobPlatformViewer", WorkspaceRoleType.VIEWER, tenant_id)
            await _as_admin_plus(viewer)
            job = await _seed_job(tenant_id, "failed", error="workspace-only")

        async with await _client() as client:
            await _login(client, viewer.username)
            refused = await client.get("/jobs", follow_redirects=False)
            assert refused.status_code == 403
            dash = await client.get("/")
            assert "Очередь задач" not in dash.text
            token = CSRF_RE.search(dash.text).group(1)
            resp = await client.post(f"/jobs/{job.id}/delete", data={"_csrf": token})
            assert DENIED in resp.text
            with tenant_scope(bypass=True):
                assert await Job.objects.get(id=job.id) is not None
    finally:
        await _cleanup(viewer, owner)


@pytest.mark.tenancy
async def test_read_only_member_cannot_rerun_a_job() -> None:
    """A workspace viewer cannot access the queue or rerun jobs."""
    owner: User | None = None
    viewer: User | None = None
    tenant_id = None
    job_id = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobROwner")
            viewer = await _invitee("JobRViewer", WorkspaceRoleType.VIEWER, tenant_id)
            job = await _seed_job(tenant_id, "failed", error="boom")
            job_id = job.id

        async with await _client() as client:
            await _login(client, viewer.username)
            # The page itself refuses — hiding the sidebar item is not the check.
            refused = await client.get("/jobs", follow_redirects=False)
            assert refused.status_code == 403
            dash = await client.get("/")
            assert "Очередь задач" not in dash.text, "the sidebar must not offer the queue"
            token = CSRF_RE.search(dash.text).group(1)

            # Refused, and the failed row stays failed — no execution happened.
            resp = await client.post(f"/jobs/{job_id}/run", data={"_csrf": token})
            assert DENIED in resp.text
            with tenant_scope(bypass=True):
                assert (await Job.objects.get(id=job_id)).status == "failed"
    finally:
        await _cleanup(viewer, owner)


# ── /jobs — cleanup ─────────────────────────────────────────────────────


async def test_row_delete_button_on_every_row_but_a_running_one() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobDel")
            pending = await _seed_job(tenant_id, "pending")
            failed = await _seed_job(tenant_id, "failed", error="boom")
            done = await _seed_job(tenant_id, "done")
            running = await _seed_job(tenant_id, "running")

            page = await client.get("/jobs")
            assert page.status_code == 200
            for job in (pending, failed, done):
                assert f'action="/jobs/{job.id}/delete"' in page.text
            # A claimed row belongs to the worker — no button, and the handler
            # refuses it too (see the next test).
            assert f'action="/jobs/{running.id}/delete"' not in page.text
    finally:
        await _cleanup(owner)


async def test_row_delete_removes_only_that_job() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobDelOne")
            target = await _seed_job(tenant_id, "done")
            neighbour = await _seed_job(tenant_id, "done")

            token = await _csrf(client, "/jobs")
            resp = await client.post(f"/jobs/{target.id}/delete", data={"_csrf": token})
            assert resp.status_code == 200
            assert f"#{target.id} удалено" in resp.text

            with tenant_scope(bypass=True):
                assert await Job.objects.get(id=target.id) is None
                assert await Job.objects.get(id=neighbour.id) is not None
    finally:
        await _cleanup(owner)


async def test_row_delete_refuses_a_running_job() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobDelRun")
            job = await _seed_job(tenant_id, "running")

            token = await _csrf(client, "/jobs")
            resp = await client.post(f"/jobs/{job.id}/delete", data={"_csrf": token})
            assert resp.status_code == 200
            assert "нельзя удалить" in resp.text

            with tenant_scope(bypass=True):
                assert (await Job.objects.get(id=job.id)).status == "running"
    finally:
        await _cleanup(owner)


async def test_clear_empties_the_queue_but_keeps_running_jobs() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobClear")
            await _seed_job(tenant_id, "done")
            await _seed_job(tenant_id, "failed", error="boom")
            await _seed_job(tenant_id, "pending")
            running = await _seed_job(tenant_id, "running")

            token = await _csrf(client, "/jobs")
            resp = await client.post("/jobs/clear", data={"_csrf": token})
            assert resp.status_code == 200
            # The count is what was removed, and the survivor is named — a
            # «clean slate» that silently kept a row would read as a bug.
            assert "Очищено: 3 задания" in resp.text
            assert "выполняющихся оставлено — 1" in resp.text

            with tenant_scope(bypass=True):
                left = list(await Job.objects.filter(tenant_id=tenant_id))
            assert [j.id for j in left] == [running.id]
    finally:
        await _cleanup(owner)


@pytest.mark.tenancy
async def test_clear_does_not_reach_another_workspace() -> None:
    owner: User | None = None
    other: User | None = None
    try:
        async with await _client() as mine, await _client() as theirs:
            owner, _my_tenant = await _register(mine, "JobClearMine")
            other, their_tenant = await _register(theirs, "JobClearTheirs")
            await _seed_job(their_tenant, "done")

            token = await _csrf(mine, "/jobs")
            resp = await mine.post("/jobs/clear", data={"_csrf": token})
            assert resp.status_code == 200
            assert "Очищено: 0 заданий" in resp.text

            with tenant_scope(bypass=True):
                assert len(list(await Job.objects.filter(tenant_id=their_tenant))) == 1
    finally:
        await _cleanup(other, owner)


async def test_clear_button_is_hidden_on_an_empty_queue() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, _tenant_id = await _register(client, "JobClearEmpty")

            page = await client.get("/jobs")
            assert page.status_code == 200
            # Nothing to clear → no destructive control on an idle page.
            assert 'action="/jobs/clear"' not in page.text
    finally:
        await _cleanup(owner)


async def test_read_only_member_can_neither_delete_rows_nor_clear() -> None:
    owner: User | None = None
    viewer: User | None = None
    tenant_id = None
    job_id = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobDelOwner")
            viewer = await _invitee("JobDelViewer", WorkspaceRoleType.VIEWER, tenant_id)
            job = await _seed_job(tenant_id, "done")
            job_id = job.id

        async with await _client() as client:
            await _login(client, viewer.username)
            # The queue page refuses below the required workspace grant...
            refused = await client.get("/jobs", follow_redirects=False)
            assert refused.status_code == 302

            # ...and a crafted POST is refused too — the hidden nav is not the check.
            dash = await client.get("/")
            token = CSRF_RE.search(dash.text).group(1)
            resp = await client.post(f"/jobs/{job_id}/delete", data={"_csrf": token})
            assert DENIED in resp.text
            resp = await client.post("/jobs/clear", data={"_csrf": token})
            assert DENIED in resp.text

            with tenant_scope(bypass=True):
                assert await Job.objects.get(id=job_id) is not None
    finally:
        await _cleanup(viewer, owner)


async def test_cleanup_without_csrf_is_refused() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobDelCsrf")
            job = await _seed_job(tenant_id, "done")

            resp = await client.post(f"/jobs/{job.id}/delete", data={"_csrf": ""})
            assert resp.status_code == 200
            assert "Сессия истекла" in resp.text

            resp = await client.post("/jobs/clear", data={"_csrf": ""})
            assert "Сессия истекла" in resp.text

            with tenant_scope(bypass=True):
                assert await Job.objects.get(id=job.id) is not None
    finally:
        await _cleanup(owner)


@pytest.mark.tenancy
async def test_row_delete_does_not_reach_another_workspace() -> None:
    owner: User | None = None
    other: User | None = None
    try:
        async with await _client() as mine, await _client() as theirs:
            owner, _my_tenant = await _register(mine, "JobDelMine")
            other, their_tenant = await _register(theirs, "JobDelTheirs")
            theirs_job = await _seed_job(their_tenant, "done")

            token = await _csrf(mine, "/jobs")
            resp = await mine.post(f"/jobs/{theirs_job.id}/delete", data={"_csrf": token})
            assert resp.status_code == 200
            assert "не найдено" in resp.text

            with tenant_scope(bypass=True):
                assert await Job.objects.get(id=theirs_job.id) is not None
    finally:
        await _cleanup(other, owner)


# ── /jobs → the task's own page ─────────────────────────────────────────


async def test_queue_row_links_to_that_task_not_to_the_task_list() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobLink")
            task = await _seed_task(tenant_id)
            await _seed_job(tenant_id, "done", agent_task_id=task.id)

            page = await client.get("/jobs")
            assert page.status_code == 200
            # The row answers «which task ran and what happened», so the link has
            # to land on that task — `/tasks` alone dropped the reader on the
            # list with nothing selected.
            assert f'href="/tasks/{task.id}?from=jobs"' in page.text
    finally:
        await _cleanup(owner)


async def test_a_one_off_job_says_so_instead_of_a_broken_link() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobOneOff")
            await _seed_job(tenant_id, "done")

            page = await client.get("/jobs")
            assert page.status_code == 200
            # No `agent_task_id` → there is no task page to link to.
            assert "разовая" in page.text
            assert 'href="/tasks?' not in page.text
    finally:
        await _cleanup(owner)


async def test_task_card_opens_and_sends_you_back_to_the_queue() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobCard")
            task = await _seed_task(tenant_id)
            await _seed_job(tenant_id, "done", agent_task_id=task.id)

            link = re.search(r'href="(/tasks/\d+\?from=jobs)"', (await client.get("/jobs")).text).group(1)

            card = await client.get(link)
            assert card.status_code == 200
            # Regression: the card used to 500 here for EVERY task — the m2m
            # lookup read a column that does not exist.
            assert task.name in card.text
            # Arrived from the queue → the way back is the queue, not the list.
            assert "← Очередь заданий" in card.text
            assert "← Задачи" not in card.text

            # Opened directly, the breadcrumb is the task list as before.
            direct = await client.get(f"/tasks/{task.id}")
            assert "← Задачи" in direct.text
            assert "← Очередь заданий" not in direct.text
    finally:
        await _cleanup(owner)


async def test_unknown_from_parameter_does_not_become_a_link() -> None:
    owner: User | None = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "JobSpoof")
            task = await _seed_task(tenant_id)

            resp = await client.get(f"/tasks/{task.id}?from=../../etc/passwd")
            assert resp.status_code == 200
            # The parameter names a page, not a URL: an unknown value falls back
            # to the task list instead of being echoed into an href.
            assert "← Задачи" in resp.text
            assert "/etc/passwd" not in resp.text
    finally:
        await _cleanup(owner)
