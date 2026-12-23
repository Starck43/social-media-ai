"""Historical web form normalization of the collection block and legacy dates."""

from __future__ import annotations

import re
import secrets

import pytest
from httpx import AsyncClient

from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, AgentTask, User
from app.models.managers.tenant_manager import TenantUserManager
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


async def _make_scenario(tenant_id: int, analysis_types: list[str] | None = None) -> AgentScenario:
    with tenant_scope(bypass=True):
        return await AgentScenario.objects.create(
            name=_name("scenario"),
            analysis_types=analysis_types or ["keywords"],
            is_active=True,
            tenant_id=tenant_id,
        )


async def _cleanup(user: User, tenant_id: int, *rows) -> None:
    with tenant_scope(bypass=True):
        for model, row in rows:
            if model is AgentTask:
                await delete_legacy_schedules(id=row.id)
            else:
                await model.objects.delete(id=row.id)
    # The fixture account sponsors its workspace; purge_account follows the
    # accepted teardown order (payer consents, audit events, tenant, tariff,
    # account).
    await purge_account(user.id)


@pytest.fixture
async def client():
    async with historical_web_client() as c:
        yield c


def _collection_form(**overrides) -> dict:
    data = {
        "collection_configured": "1",
        "collection_queries": "Древиз, Италия поездка",
        "collection_queries_match": "any",
        "collection_content_types": ["posts", "comments"],
        "collection_engagement_types": ["likes"],
        "collection_limit": "500",
        "collection_discovery_queries": "дизайн интерьера, ремонт",
        "collection_discovery_queries_match": "all",
        "collection_discovery_city": "Киров",
        "collection_discovery_city_id": "45",
        "collection_people": "on",
        "collection_communities": "on",
        "collection_comments_max_per_post": "50",
        "collection_comments_total": "1500",
        "collection_candidates_limit": "20",
        "collection_candidates_confirm": "auto",
    }
    data.update(overrides)
    return data


EXPECTED_COLLECTION = {
    "version": 1,
    "content_types": ["posts", "comments"],
    "engagement_types": ["likes"],
    "limit": 500,
    "queries": ["Древиз", "Италия поездка"],
    "queries_match": "any",
    "discovery": {
        "people": True,
        "communities": True,
        "queries": ["дизайн интерьера", "ремонт"],
        "queries_match": "all",
        "city": {"name": "Киров", "id": 45},
    },
    "comments": {"max_per_post": 50, "total": 1500},
    "candidates": {"limit": 20, "confirm": "auto"},
    "date_window": {"start": "2026-09-01", "end": None},
}


async def test_create_stores_the_canonical_collection_block(client: AsyncClient) -> None:
    user, tenant_id = await _register(client, "CollectCreate")
    scenario = task = None
    try:
        scenario = await _make_scenario(tenant_id)
        name = _name("collect")
        csrf = await _csrf(client, "/tasks")
        resp = await client.post(
            "/web/fixture-tasks",
            data={
                "name": name,
                "job_type": "analyze",
                "cron_custom": "0 * * * *",
                "scenario_id": str(scenario.id),
                "start_date": "2026-09-01",
                "_csrf": csrf,
                **_collection_form(),
            },
        )
        assert resp.status_code == 200
        with tenant_scope(bypass=True):
            task = await AgentTask.objects.get(name=name)
        assert task is not None
        assert task.payload["collection"] == EXPECTED_COLLECTION
        # The legacy date keys stay in sync: other readers still use them.
        assert task.payload["cli_dates"] == {"start_date": "2026-09-01"}
    finally:
        if task is not None and scenario is not None:
            await _cleanup(user, tenant_id, (AgentTask, task), (AgentScenario, scenario))
        elif scenario is not None:
            await _cleanup(user, tenant_id, (AgentScenario, scenario))
