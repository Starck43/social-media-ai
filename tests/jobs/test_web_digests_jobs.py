"""Digest access and public navigation after queue retirement.

P22-T82 moves queue health, per-row mutations, visibility and race checks to
tests/admin/test_p22_t82_job_controls.py. The public route now refuses every
role, including owners. The canonical task route remains independent.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import TYPE_CHECKING

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import DigestRun, User
from app.models.managers.tenant_manager import TenantUserManager
from app.types import PlatformRoleType, WorkspaceRoleType
from app.web.digests import valid_period
from tests.shared.legacy_task_creation import create_legacy_schedule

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


def test_nav_ships_digests_but_no_operator_queue() -> None:
    from app.web.nav import NAV_ITEMS

    ready = {item.key: item.href for item in NAV_ITEMS if item.ready}
    assert ready["digests"] == "/web/digests"
    assert "jobs" not in ready and "/web/jobs" not in ready.values()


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


async def _seed_task(tenant_id: int, name: str = "Сбор VK") -> "AgentTask":
    with tenant_scope(bypass=True):
        return await create_legacy_schedule(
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
