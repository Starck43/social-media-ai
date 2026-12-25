"""Real home acceptance on the existing approved target, without DB bootstrap.

Run under the shared schema lock with root conftest. Resolve the target
before application imports and remove only this module's own synthetic rows.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

# Make the project root importable when pytest runs as a script (pare-test).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest
from sqlalchemy import event, text, update

from scripts.setup_test_db import (
    check_existing_schema,
    resolve_and_redirect,
    resolve_test_schema,
    resolve_test_url,
)

_APPROVED_TARGET = ("localhost", 5432, "/social_manager", "test_schema")


def _resolve_approved_target() -> tuple[str, str]:
    """Return the approved (target_url, test_schema), redirecting only once.

    The standalone no-conftest run resolves and redirects here. Under pytest the
    conftest module already redirected the process to the same approved target,
    so a second resolve_and_redirect would reject it as the working schema.
    Detect that exact redirected state and reuse it instead.
    """

    def _identity(url: str) -> tuple:
        endpoint = urlsplit(url)
        return endpoint.hostname, endpoint.port or 5432, endpoint.path

    test_url = resolve_test_url()
    working_url = os.environ.get("POSTGRES_URL", "").strip()
    test_schema = resolve_test_schema()
    redirect_already_applied = (
        bool(test_url)
        and bool(working_url)
        and test_schema == _APPROVED_TARGET[3]
        and _identity(test_url) == _APPROVED_TARGET[:3]
        and _identity(working_url) == _APPROVED_TARGET[:3]
        and os.environ.get("DB_SCHEMA", "").strip() == _APPROVED_TARGET[3]
    )
    if redirect_already_applied:
        return test_url, test_schema
    _, redirected_test_url, redirected_schema = resolve_and_redirect()
    return redirected_test_url, redirected_schema


_target, _schema = _resolve_approved_target()
_endpoint = urlsplit(_target)
if (_endpoint.hostname, _endpoint.port or 5432, _endpoint.path, _schema) != _APPROVED_TARGET:
    raise RuntimeError("Home acceptance requires the owner-approved existing test target")

from app.core.access_catalog import workspace_grants  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import async_engine, async_session_maker  # noqa: E402
from app.core.permissions import operator_permission_scope, permission_scope  # noqa: E402
from app.core.tenant_context import tenant_scope  # noqa: E402
from app.models import (  # noqa: E402
    AgentScenario,
    AIAnalytics,
    DigestRun,
    Job,
    ModelType,
    Permission,
    Platform,
    Role,
    Source,
    Tenant,
    TenantUser,
    User,
    WorkspaceRole,
)
from app.models.base import Base  # noqa: E402
from app.models.identity.role import role_permission  # noqa: E402
from app.models.managers.tenant_manager import TenantUserManager  # noqa: E402
from app.models.planner import Task, TaskPlanRevision, TaskRun, TaskTrigger  # noqa: E402
from app.models.scheduling.agent_task import agent_task_sources  # noqa: E402
from app.services.collection.schedule_sources import add_schedule_sources
from app.services.planner.canonical_tasks import CreateTask, task_service  # noqa: E402
from app.types import PlatformRoleType, SourceType, WorkspaceRoleType  # noqa: E402
from app.web import dashboard  # noqa: E402
from tests.shared.account_cleanup import purge_account  # noqa: E402
from tests.shared.legacy_schedules import AgentTask  # noqa: E402
from tests.shared.legacy_task_creation import create_legacy_schedule  # noqa: E402
from tests.shared.legacy_task_deletion import delete_legacy_schedule, delete_legacy_schedules  # noqa: E402
from tests.shared.platform_catalog import shared_platform
from tests.web.test_p22_t132_feed_db import _record  # noqa: E402
from tests.web.test_web_settings import PASSWORD, _client, _login, _name, _register  # noqa: E402

pytestmark = pytest.mark.tenancy


@pytest.fixture(scope="module", autouse=True)
async def existing_target():
    assert settings.DB_SCHEMA == _schema
    try:
        async with async_engine.connect() as connection:
            async with connection.begin():
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                # Unwired subsystems are not prerequisites of home acceptance.
                # Keep the shared guards on every existing table, and require
                # the actual auth/home dependencies before creating test data.
                await check_existing_schema(connection, Base.metadata, _schema)
                present = {
                    row[0]
                    for row in await connection.execute(
                        text("SELECT table_name FROM information_schema.tables WHERE table_schema = :schema"),
                        {"schema": _schema},
                    )
                }
                required = {
                    model.__table__.name
                    for model in (
                        User,
                        Role,
                        Permission,
                        ModelType,
                        Tenant,
                        TenantUser,
                        Platform,
                        Source,
                        AIAnalytics,
                        DigestRun,
                        Job,
                        Task,
                        TaskPlanRevision,
                        TaskRun,
                        TaskTrigger,
                        AgentTask,
                    )
                } | {role_permission.name, agent_task_sources.name}
                assert not required - present, f"Missing home/auth tables: {sorted(required - present)}"
        yield
    finally:
        await async_engine.dispose()


@pytest.fixture
async def home():
    """Two private workspaces, an owner and owned cleanup even on assertions."""
    users, tenant_ids, sources, inactive_sources, tasks, digests, scenarios = [], [], [], [], [], [], []
    platform = None
    try:
        for prefix in ("HomeAccept", "HomeForeign"):
            async with await _client() as client:
                user, tenant_id = await _register(client, prefix)
                users.append(user)
                tenant_ids.append(tenant_id)
        platform = await shared_platform("telegram")
        with tenant_scope(bypass=True), operator_permission_scope():
            for index, tenant_id in enumerate(tenant_ids):
                next_run = datetime.now(timezone.utc) + timedelta(hours=1)
                source = await Source.objects.create(
                    tenant_id=tenant_id,
                    platform_id=platform.id,
                    name=_name(f"HomeSource{index}"),
                    source_type=SourceType.CHANNEL.name,
                    external_id=_name("home-source"),
                    is_active=True,
                )
                sources.append(source)
                inactive_source = await Source.objects.create(
                    tenant_id=tenant_id,
                    platform_id=platform.id,
                    name=_name(f"InactiveHomeSource{index}"),
                    source_type=SourceType.CHANNEL.name,
                    external_id=_name("inactive-home-source"),
                    is_active=False,
                )
                inactive_sources.append(inactive_source)
                for offset in range(6):
                    await AIAnalytics.objects.create(
                        tenant_id=tenant_id,
                        source_id=source.id,
                        analysis_date=date.today() - timedelta(days=offset),
                        summary_data={
                            "analysis_title": f"{source.name}-result-{offset}",
                            "analysis_summary": "<script>homeStoredText()</script>",
                            "analysis_metadata": {"analysis_complete": False},
                        },
                    )
                digests.append(
                    await DigestRun.objects.create(
                        tenant_id=tenant_id,
                        period="week",
                        period_start=date.today() - timedelta(days=7),
                        period_end=date.today(),
                        channel="telegram",
                        status="failed",
                        error="partial_delivery_requires_review",
                        content=f"{source.name}-digest-content",
                        created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
                    )
                )
                for offset in range(4):
                    task = await create_legacy_schedule(
                        tenant_id=tenant_id,
                        name=f"{source.name}-task-{offset}",
                        job_type="collect",
                        cron_expr="0 9 * * *",
                        is_active=True,
                        next_run_at=next_run,
                    )
                    tasks.append(task)
                paused = await create_legacy_schedule(
                    tenant_id=tenant_id,
                    name=f"{source.name}-paused",
                    job_type="collect",
                    cron_expr="0 9 * * *",
                    is_active=False,
                    next_run_at=next_run - timedelta(minutes=10),
                )
                tasks.append(paused)
                once = await create_legacy_schedule(
                    tenant_id=tenant_id,
                    name=f"{source.name}-completed-once",
                    job_type="digest",
                    cron_expr="@once",
                    is_active=False,
                    next_run_at=None,
                )
                tasks.append(once)
                inactive_scenario = await AgentScenario.objects.create(
                    tenant_id=tenant_id,
                    name=_name("InactiveScenario"),
                    is_active=False,
                )
                scenarios.append(inactive_scenario)
                scenario_task = await create_legacy_schedule(
                    tenant_id=tenant_id,
                    name=f"{source.name}-inactive-scenario",
                    job_type="digest",
                    cron_expr="0 9 * * *",
                    is_active=True,
                    next_run_at=next_run - timedelta(minutes=5),
                    agent_scenario_id=inactive_scenario.id,
                )
                tasks.append(scenario_task)
                linked_task = await create_legacy_schedule(
                    tenant_id=tenant_id,
                    name=f"{source.name}-inactive-linked-source",
                    job_type="collect",
                    cron_expr="0 9 * * *",
                    is_active=True,
                    next_run_at=next_run - timedelta(minutes=2),
                )
                tasks.append(linked_task)
                await add_schedule_sources(linked_task.id, [inactive_source.id])
        yield users, tenant_ids, sources
    finally:
        with tenant_scope(bypass=True), operator_permission_scope():
            for task in tasks:
                await delete_legacy_schedule(task.id)
            for scenario in scenarios:
                await AgentScenario.objects.delete_by_id(scenario.id)
            for digest in digests:
                await DigestRun.objects.delete_by_id(digest.id)
            for source in sources:
                await AIAnalytics.objects.filter(source_id=source.id).delete()
                await Source.objects.delete_by_id(source.id)
            for source in inactive_sources:
                await Source.objects.delete_by_id(source.id)
            # Each registered account sponsors its workspace; purge_account
            # follows the accepted teardown order (payer consents, audit
            # events, tenant, tariff, account).
            for user in users:
                await purge_account(user.id)


async def actor(home, level):
    users, tenant_ids, _ = home
    if level == "owner":
        return users[0]
    user_role = await Role.objects.get(codename=PlatformRoleType.USER.value)
    if level == "admin":
        user_role = await Role.objects.get(codename=PlatformRoleType.ADMIN.value)
    viewer = user_role
    assert viewer is not None, "Existing Viewer reference role is required; never seed here"
    username = _name("HomeActor")
    user = await User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=PASSWORD,
        role_id=viewer.id,
    )
    users.append(user)
    role_code = WorkspaceRoleType.VIEWER.value if level == "admin" else WorkspaceRoleType(level).value
    role = await WorkspaceRole.objects.get(codename=role_code)
    assert role is not None, "Existing membership role is required; never seed here"
    await TenantUserManager().add_web_member(tenant_id=tenant_ids[0], user_id=user.id, role_id=role.id)
    return user


async def _card(home, index, title, visibility):
    users, tenants, _ = home
    owner = users[index]
    with tenant_scope(tenants[index]), permission_scope(owner, member_grants=workspace_grants("owner")):
        task = await task_service.create(CreateTask(title=title, visibility=visibility))
    return SimpleNamespace(tenant_id=tenants[index], id=task.id, title=task.title)


async def _unread(home, index, *, count=1):
    """Only completed, individually readable runs qualify for the personal feed."""
    title = _name("Readable") + " <script>homeStoredText()</script>"
    task = await _card(home, index, title, "workspace")
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    runs = []
    for offset in range(count):
        done = [("done", "done", now - timedelta(seconds=offset))]
        runs.append(await _record(task, home[0][index], completions=done))
    return task, runs


async def _shared_schedules(home):
    owner = home[0][0]
    due = datetime.now(timezone.utc) + timedelta(hours=1)
    tasks = []
    for index in range(4):
        task = await _card(home, 0, _name("SharedSchedule"), "shared")
        await _record(task, owner, completions=[], scheduled=True)
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TaskTrigger)
                .where(TaskTrigger.tenant_id == task.tenant_id, TaskTrigger.task_id == task.id)
                .values(enabled=True, next_due_at=due + timedelta(minutes=index))
            )
        tasks.append(task.id)
    return tasks


async def _check_sources(client, sources):
    directory = await client.get("/web/sources")
    assert directory.status_code == 200
    assert sources[0].name in directory.text and sources[1].name not in directory.text


def _check_feed(page, own, foreign, sources):
    task, runs = own
    other, hidden = foreign
    assert page.status_code == 200
    assert [int(v) for v in re.findall(r'data-fresh-run="(\d+)"', page.text)] == runs[:12]
    assert f'href="/web/tasks/{task.id}/results"' in page.text
    assert task.title.split()[0] in page.text and other.title.split()[0] not in page.text
    assert all(f'data-fresh-run="{run}"' not in page.text for run in hidden)
    assert "&lt;script&gt;homeStoredText()&lt;/script&gt;" in page.text
    assert "<script>homeStoredText()</script>" not in page.text
    assert sources[1].name not in page.text
    # Loose analytics, bodies of failed digests and old cron entries are not a run receipt.
    assert f"{sources[0].name}-digest-content" not in page.text
    assert f"{sources[0].name}-result-" not in page.text
    for suffix in ("task-0", "task-3", "paused", "inactive-scenario", "inactive-linked-source", "completed-once"):
        assert f"{sources[0].name}-{suffix}" not in page.text
    assert "run-now" not in page.text and "data-home-tasks" not in page.text
    assert "data-home-next-step" not in page.text


@pytest.mark.parametrize("level", ["viewer", "manager", "owner", "admin"])
async def test_real_home_role_matrix_and_bounded_private_results(home, level):
    user = await actor(home, level)
    _, tenant_ids, sources = home
    own = await _unread(home, 0, count=13)
    foreign = await _unread(home, 1)
    async with await _client() as client:
        await _login(client, user.username)
        page = await client.get(f"/?tenant_id={tenant_ids[0]}")
        _check_feed(page, own, foreign, sources)
        await _check_sources(client, sources)


async def test_legacy_results_preserve_partial_delivery_and_incomplete_coverage(home):
    """The historical projection is independently scoped and bounded, outside the personal feed."""
    users, tenants, sources = home
    with tenant_scope(tenants[0]), permission_scope(users[0], member_grants=workspace_grants("owner")):
        analyses = await dashboard._recent_results(tenants[0], is_superuser=False, show_sources=True)
        digests = await dashboard._recent_digests(tenants[0])
    rows = dashboard._merge_result_feed(analyses, digests)
    assert len(rows) == 5
    assert rows[0]["kind"] == "digest"
    assert rows[0]["summary"] == f"{sources[0].name}-digest-content"
    assert rows[0]["delivery_status"] == "Доставлен частично"
    assert all(row["source_name"] == sources[0].name and row["analysis_incomplete"] for row in rows[1:])
    assert sources[1].name not in str(rows)


async def _check_foreign_filter(home, level):
    user = await actor(home, level)
    _, tenant_ids, sources = home
    own = await _unread(home, 0)
    foreign = await _unread(home, 1)
    async with await _client() as client:
        await _login(client, user.username)
        page = await client.get(f"/?tenant_id={tenant_ids[1]}")
        _check_feed(page, own, foreign, sources)
        await _check_sources(client, sources)


async def test_non_operator_cannot_widen_home_with_foreign_workspace_filter(home):
    await _check_foreign_filter(home, "manager")


async def test_platform_admin_cannot_use_home_filter_to_cross_workspaces(home):
    await _check_foreign_filter(home, "admin")


async def test_missing_membership_rights_hides_data_and_skips_home_queries(home, monkeypatch):
    user = await actor(home, "viewer")
    _, tenant_ids, sources = home
    _, runs = await _unread(home, 0)
    membership = (await TenantUserManager().web_memberships(user.id))[0]
    await TenantUserManager().update_by_id(membership.id, role_id=None)
    results = AsyncMock(wraps=dashboard._recent_results)
    tasks = AsyncMock(wraps=dashboard._recent_tasks)
    monkeypatch.setattr(dashboard, "_recent_results", results)
    monkeypatch.setattr(dashboard, "_recent_tasks", tasks)
    async with await _client() as client:
        await _login(client, user.username)
        page = await client.get(f"/?tenant_id={tenant_ids[0]}")
        assert page.status_code == 200
        assert all(source.name not in page.text for source in sources)
        assert f'data-fresh-run="{runs[0]}"' not in page.text
        assert "data-home-tasks" not in page.text and "data-home-next-step" not in page.text
        assert 'href="/analytics' not in page.text and 'href="/sources' not in page.text
        assert 'href="/web/analytics' not in page.text and 'href="/web/sources' not in page.text
        results.assert_not_awaited()
        tasks.assert_not_awaited()
        assert (await client.get("/sources")).status_code == 403


@pytest.mark.parametrize(
    "role_code, expected_tasks",
    [(WorkspaceRoleType.VIEWER.value, 0), (WorkspaceRoleType.MANAGER.value, 3)],
)
async def test_fixed_workspace_role_presets_bound_home_queries(home, role_code, expected_tasks, monkeypatch):
    user = await actor(home, "viewer")
    membership = (await TenantUserManager().web_memberships(user.id))[0]
    original_role_id = membership.role_id
    schedule_ids = await _shared_schedules(home)
    source_reads = []
    schedules = []
    recent_tasks = dashboard._recent_tasks

    async def observe_tasks(tenant_id):
        rows = await recent_tasks(tenant_id)
        schedules.append([row["id"] for row in rows])
        return rows

    def observe_sources(connection, cursor, statement, parameters, context, executemany):
        sql = statement.replace('"', "").lower()
        if re.search(r"\b(?:from|join)\s+" + re.escape(settings.DB_SCHEMA.lower()) + r"\.social_sources\b", sql):
            source_reads.append(True)

    try:
        role = await WorkspaceRole.objects.get(codename=role_code)
        assert role is not None, "Fixed workspace role is seeded"
        await TenantUserManager().update_by_id(membership.id, role_id=role.id)
        async with await _client() as client:
            await _login(client, user.username)
            monkeypatch.setattr(dashboard, "_recent_tasks", observe_tasks)
            event.listen(async_engine.sync_engine, "before_cursor_execute", observe_sources)
            try:
                page = await client.get("/")
            finally:
                event.remove(async_engine.sync_engine, "before_cursor_execute", observe_sources)
            assert page.status_code == 200
            assert schedules == [schedule_ids[:expected_tasks]]
            assert source_reads
            assert "Статус расписаний с источниками неизвестен" not in page.text
            assert 'href="/web/sources"' in page.text
            await _check_sources(client, home[2])
    finally:
        await TenantUserManager().update_by_id(membership.id, role_id=original_role_id)


@pytest.mark.parametrize(
    "role_id, role_name, owner",
    [(None, None, False), (None, "owner", False), (1, None, False), (1, "viewer", False), (1, "owner", True)],
)
def test_ownership_requires_an_explicit_resolved_membership_role(role_id, role_name, owner):
    membership = TenantUser(role_id=role_id)
    membership.role = WorkspaceRole(id=role_id or 1, codename=role_name) if role_name is not None else None
    assert membership.is_owner is owner


async def test_empty_owner_home_has_one_permitted_setup_step(home):
    users, _, sources = home
    with tenant_scope(bypass=True), operator_permission_scope():
        await AIAnalytics.objects.filter(source_id=sources[0].id).delete()
        await DigestRun.objects.filter(tenant_id=sources[0].tenant_id).delete()
        await delete_legacy_schedules(tenant_id=sources[0].tenant_id)
        await Source.objects.filter(tenant_id=sources[0].tenant_id).delete()
    async with await _client() as client:
        await _login(client, users[0].username)
        page = await client.get("/")
        assert page.status_code == 200
        assert "data-today-onboarding-only" in page.text
        assert "С чего начать" in page.text and "data-fresh-run=" not in page.text
        assert page.text.count("data-home-next-step") == 1
        assert "Подключить источник" in page.text and 'href="/web/sources"' in page.text
        assert "Создать задачу" in page.text and 'href="/web/tasks/new"' in page.text
