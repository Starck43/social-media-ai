"""Historical web form comparisons for targets, collect conversion and digest grouping."""

from __future__ import annotations

import re
import secrets

import pytest
from httpx import AsyncClient

from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, AgentTask, User
from app.models.managers.tenant_manager import TenantUserManager, tenants
from tests.shared.account_cleanup import purge_account  # noqa: E402
from tests.shared.legacy_task_adapters import historical_web_client
from tests.shared.legacy_task_deletion import delete_legacy_schedules

CSRF_RE = re.compile(r'name="_csrf" value="([^"]+)"')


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


async def _make_scenario(tenant_id: int, analysis_types: list[str]) -> AgentScenario:
    with tenant_scope(bypass=True):
        return await AgentScenario.objects.create(
            name=_name("scenario"),
            analysis_types=analysis_types,
            is_active=True,
            tenant_id=tenant_id,
        )


@pytest.fixture
async def client():
    async with historical_web_client() as c:
        yield c


@pytest.mark.tenancy
async def test_create_stores_targets_for_the_bound_scenario(client: AsyncClient) -> None:
    """The add modal posts its target fields into AgentTask.payload.

    Filled fields become lists split on commas only — a target may contain
    a space — and a scenario that expects brands gets them instead of a
    "brands не переданы" warning on the landing page.
    """
    user, tenant_id = await _register(client, "AddStore")
    scenario = created = None
    try:
        scenario = await _make_scenario(tenant_id, ["brand_mentions", "keywords"])
        csrf = await _csrf(client, "/tasks")
        name = _name("task")
        resp = await client.post(
            "/web/fixture-tasks",
            data={
                "name": name,
                "job_type": "collect",
                "cron_custom": "0 9 * * *",
                "scenario_id": str(scenario.id),
                "start_date": "2026-09-01",
                "brands": "Coca Cola, Sprite",
                "keywords_list": "жалоба",
                "force_refresh": "on",
                "force_reanalyze": "on",
                "_csrf": csrf,
            },
        )
        assert resp.status_code == 200
        with tenant_scope(bypass=True):
            created = await AgentTask.objects.filter(name=name).first()
        assert created is not None
        assert created.tenant_id == tenant_id
        assert created.job_type == "analyze"
        assert created.agent_scenario_id == scenario.id
        assert created.payload["collect_before_analyze"] is True
        assert created.payload["brands"] == ["Coca Cola", "Sprite"]
        assert created.payload["keywords_list"] == ["жалоба"]
        assert created.payload["force_refresh"] is False
        assert created.payload["force_reanalyze"] is False
        assert "укажите в параметрах задачи" not in resp.text
    finally:
        if created is not None:
            with tenant_scope(bypass=True):
                await delete_legacy_schedules(id=created.id)
        if scenario is not None:
            with tenant_scope(bypass=True):
                await AgentScenario.objects.delete(id=scenario.id)
        # Fixture account sponsors its workspace; purge_account follows the
        # accepted teardown order.
        await purge_account(user.id)


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_legacy_collect_creation_becomes_unified_analysis_and_warns(client: AsyncClient) -> None:
    """Legacy form submissions use the unified web analysis workflow."""
    user, tenant_id = await _register(client, "LegacyCollect")
    scenario = created = None
    try:
        scenario = await _make_scenario(tenant_id, ["brand_mentions"])
        csrf = await _csrf(client, "/tasks")
        name = _name("task")
        resp = await client.post(
            "/web/fixture-tasks",
            data={
                "name": name,
                "job_type": "collect",
                "cron_custom": "0 9 * * *",
                "scenario_id": str(scenario.id),
                "start_date": "2026-09-01",
                "_csrf": csrf,
            },
        )
        assert resp.status_code == 200
        with tenant_scope(bypass=True):
            created = await AgentTask.objects.filter(name=name).first()
        assert created is not None
        assert created.tenant_id == tenant_id
        assert created.job_type == "analyze"
        assert created.payload["collect_before_analyze"] is True
        assert "укажите в параметрах задачи" in resp.text
    finally:
        if created is not None:
            with tenant_scope(bypass=True):
                await delete_legacy_schedules(id=created.id)
        if scenario is not None:
            with tenant_scope(bypass=True):
                await AgentScenario.objects.delete(id=scenario.id)
        with tenant_scope(bypass=True):
            await purge_account(user.id)
            await tenants.delete_by_id(tenant_id)


@pytest.mark.tenancy
async def test_create_digest_task_stores_grouping_params(client: AsyncClient) -> None:
    """A digest task created from the modal carries period and grouping axis."""
    user, tenant_id = await _register(client, "AddDigest")
    scenario = created = None
    try:
        scenario = await _make_scenario(tenant_id, ["themes"])
        csrf = await _csrf(client, "/tasks")
        name = _name("task")
        resp = await client.post(
            "/web/fixture-tasks",
            data={
                "name": name,
                "job_type": "digest",
                "cron_custom": "0 9 * * *",
                "scenario_id": str(scenario.id),
                "digest_period": "week",
                "digest_group_by": "sources",
                "digest_time_breakdown": "on",
                "_csrf": csrf,
            },
        )
        assert resp.status_code == 200
        with tenant_scope(bypass=True):
            created = await AgentTask.objects.filter(name=name).first()
        assert created is not None
        assert created.tenant_id == tenant_id
        assert created.payload["period"] == "week"
        assert created.payload["group_by"] == "sources"
        assert created.payload["time_breakdown"] is True
    finally:
        if created is not None:
            with tenant_scope(bypass=True):
                await delete_legacy_schedules(id=created.id)
        if scenario is not None:
            with tenant_scope(bypass=True):
                await AgentScenario.objects.delete(id=scenario.id)
        with tenant_scope(bypass=True):
            await purge_account(user.id)
            await tenants.delete_by_id(tenant_id)
