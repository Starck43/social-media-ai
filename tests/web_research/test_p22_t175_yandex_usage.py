"""Yandex workspace attempts across real dispatch paths with only external HTTP replaced."""

import base64
import json
from datetime import timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select, text, update

from app.agent.toolset.web_research import web_research
from app.api.v1.endpoints.web_research import run_web_research
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import PlatformRole, TenantUser, User, WorkspaceConnection
from app.services.task_run_web import search_pages
from app.services.web_research import WebResearchBudget, WebResearchRefusal, WebSearchRequest, web_research_service
from app.services.web_research.exa import ENDPOINT as EXA
from app.services.web_research.models import WebResearchQuota
from app.services.web_research.policy import PROVIDER, YANDEX_ACCOUNT_KEY, yandex_usage
from app.services.web_research.yandex import ENDPOINT as YANDEX
from app.services.web_research.yandex import YandexSettings
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def enabled_world(personal_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    world = personal_world
    operator = world.users[0]
    settings = YandexSettings(
        _env_file=None, enabled=False, tenant_id=0, daily_limit=0, folder_id="fixture", api_key="fixture"
    )
    monkeypatch.setattr(web_research_service, "deployment", settings)
    async with async_session_maker() as session, session.begin():
        role_id = await session.scalar(select(PlatformRole.id).where(PlatformRole.codename == "superuser"))
        await session.execute(update(User).where(User.id == operator.id).values(role_id=role_id))
        for tenant in world.tenants:
            session.add(
                WorkspaceConnection(
                    tenant_id=tenant.id,
                    owner_user_id=operator.id,
                    platform="web",
                    provider_id=PROVIDER,
                    auth_method="deployment",
                    schema_version=1,
                    label="Yandex Search API",
                    account_key="yandex-search-v2",
                    state="verified",
                    config={"access": "workspace", "daily_limit": 4},
                )
            )
    try:
        yield world
    finally:
        async with async_session_maker() as session, session.begin():
            await session.execute(update(User).where(User.id == operator.id).values(role_id=operator.role_id))
        # The owned tenants in personal_world cascade to both connections and quotas.


async def test_one_attempt_per_dispatch_across_api_chat_and_worker(enabled_world, monkeypatch):
    world = enabled_world
    tid, other = (tenant.id for tenant in world.tenants)
    user = world.users[1]
    calls = []

    async def send(self, request):
        assert request.method == "POST"
        payload = json.loads(request.content)
        if request.url == EXA:
            assert payload["params"]["arguments"]["query"] == "free"
            calls.append("free")
            data = {"id": 1, "result": {"content": []}}
        else:
            assert request.url == YANDEX and request.headers["authorization"] == "Api-Key fixture"
            query = payload["query"]["queryText"]
            calls.append(query)
            # A fresh connection sees the single committed attempt even before the provider responds.
            async with async_session_maker() as probe:
                usage = await yandex_usage(probe, tid, user.id)
                assert usage["used"] == len(calls)
            if query == "failed":
                return httpx.Response(429)
            xml = b"<yandexsearch><response><results/></response></yandexsearch>"
            data = {"rawData": base64.b64encode(xml).decode()}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(data).encode()))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with tenant_scope(tid), permission_scope(user, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session, session.begin():
            await session.execute(text("SET TRANSACTION READ ONLY"))
            now = (await session.scalar(select(func.clock_timestamp()))).astimezone(timezone.utc)
            reset = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            assert await yandex_usage(session, tid, user.id) == {
                "limit": 4,
                "used": 0,
                "reset_at": reset,
                "unit": "request",
                "price": None,
            }
            assert await session.get(WebResearchQuota, (tid, YANDEX_ACCOUNT_KEY)) is None
        api = await run_web_research(WebSearchRequest(query="api", provider="yandex_search_api"))
        assert api.provider_used == "yandex_search_api"
        assert (await web_research("chat"))["provider_used"] == "yandex_search_api"
        context = SimpleNamespace(tenant_id=tid, principal_id=user.id)
        step = SimpleNamespace(operation="web.search", parameters={"source": "global_web", "query": "worker"})
        with permission_scope(user, member_grants=frozenset()), pytest.raises(PermissionError):
            await search_pages(None, context, step, {}, {})
        result = await search_pages(None, context, step, {}, {})
        assert result.output[0]["discovery_state"] == "empty"
        assert (await web_research("failed"))["code"] == "rate_limited"
        assert (await web_research("blocked"))["code"] == "budget_exhausted"
        assert (await web_research("free", provider="exa"))["provider_used"] == "exa"
        assert calls == ["api", "chat", "worker", "failed", "free"]
    with tenant_scope(tid), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        async with async_session_maker() as session:
            summary = await yandex_usage(session, tid, world.users[0].id)
            assert summary["used"] == 4
            assert (await session.get(WebResearchQuota, (tid, "default"))).daily_used == 6
    with tenant_scope(other), permission_scope(world.users[0], member_grants=workspace_grants("manager")):
        async with async_session_maker() as session:
            assert (await yandex_usage(session, other, world.users[0].id))["used"] == 0
            assert await yandex_usage(session, tid, world.users[0].id) is None


async def test_usage_is_read_only_and_follows_current_policy(enabled_world):
    world = enabled_world
    tid, user = world.tenants[0].id, world.users[1]
    with tenant_scope(tid), permission_scope(user, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session, session.begin():
            today = (await session.scalar(select(func.clock_timestamp()))).astimezone(timezone.utc)
            await web_research_service.budget_tracker.consume_durable(
                session,
                tid,
                YANDEX_ACCOUNT_KEY,
                cost=3,
                budget=WebResearchBudget(daily_quota=4),
                now=today - timedelta(days=1),
            )
            meter = await session.get(WebResearchQuota, (tid, YANDEX_ACCOUNT_KEY))
            assert (await yandex_usage(session, tid, user.id))["used"] == 0
            await session.refresh(meter)
            assert meter.daily_used == 3 and meter.day_key == (today.date() - timedelta(days=1)).isoformat()
            meter.day_key = today.date().isoformat()
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.tenant_id == tid, WorkspaceConnection.provider_id == PROVIDER)
                .values(config={"access": "workspace", "daily_limit": 2})
            )
            await session.flush()
            usage = await yandex_usage(session, tid, user.id)
            assert usage["used"] == 3 and usage["limit"] == 2
            await session.refresh(meter)
            assert meter.daily_quota == 4 and meter.daily_used == 3
            for account in (YANDEX_ACCOUNT_KEY, f" {YANDEX_ACCOUNT_KEY} "):
                with pytest.raises(WebResearchRefusal) as refused:
                    await web_research_service.status_async(session=session, account_key=account)
                assert refused.value.code == "permission_denied"
                with pytest.raises(WebResearchRefusal) as refused:
                    await web_research_service.research({"query": "blocked"}, session=session, account_key=account)
                assert refused.value.code == "permission_denied"


async def test_access_rechecked_for_every_read(enabled_world, monkeypatch):
    world = enabled_world
    tid, user, operator = world.tenants[0].id, world.users[1], world.users[0]
    with tenant_scope(tid), permission_scope(user, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session:
            assert await yandex_usage(session, tid, operator.id) is None
            with monkeypatch.context() as patch:
                patch.setattr(web_research_service.deployment, "folder_id", " ")
                assert await yandex_usage(session, tid, user.id) is None
            with tenant_scope(tid, bypass=True):
                assert await yandex_usage(session, tid, user.id) is None
            with permission_scope(user, member_grants=frozenset()):
                assert await yandex_usage(session, tid, user.id) is None
            with permission_scope(world.users[3], member_grants=workspace_grants("owner")):
                assert await yandex_usage(session, tid, world.users[3].id) is None
            change = update(WorkspaceConnection).where(
                WorkspaceConnection.tenant_id == tid, WorkspaceConnection.provider_id == PROVIDER
            )
            await session.execute(change.values(config={"access": "superuser", "daily_limit": 7}))
            assert await yandex_usage(session, tid, user.id) is None
            with permission_scope(operator, member_grants=workspace_grants("owner")):
                assert (await yandex_usage(session, tid, operator.id))["limit"] == 7
            for access, limit in (("disabled", 7), ("workspace", 0), ("invalid", 7)):
                await session.execute(change.values(config={"access": access, "daily_limit": limit}))
                assert await yandex_usage(session, tid, user.id) is None
            await session.execute(change.values(config={"access": "workspace", "daily_limit": 7}))
            assert (await yandex_usage(session, tid, user.id))["limit"] == 7
            membership = update(TenantUser).where(TenantUser.tenant_id == tid, TenantUser.user_id == user.id)
            await session.execute(membership.values(is_active=False))
            assert await yandex_usage(session, tid, user.id) is None
            await session.execute(membership.values(is_active=True))
            await session.execute(update(User).where(User.id == operator.id).values(role_id=operator.role_id))
            assert await yandex_usage(session, tid, user.id) is None


async def test_tariff_page_obeys_live_operator_policy(enabled_world):
    from bs4 import BeautifulSoup

    from app.main import create_application
    from tests.shared.web_session import session_cookie

    workspace = enabled_world.tenants[0]
    user = enabled_world.users[1]
    transport = httpx.ASGITransport(app=create_application())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        client.cookies.set("session", session_cookie(user, workspace.id), domain="testserver.local")
        url = "/web/settings?tab=tariff"
        response = await client.get(url)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        page = BeautifulSoup(response.text, "html.parser")
        bar = page.select_one("#yandex-usage progress")
        assert bar and bar["value"] == "0" and bar["max"] == "4"
        assert "Цена не установлена" in page.select_one("#yandex-usage").get_text()
        assert 'id="yandex-usage"' not in (await client.get("/web/settings?tab=account")).text
        with tenant_scope(workspace.id):
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(WorkspaceConnection)
                    .where(WorkspaceConnection.tenant_id == workspace.id, WorkspaceConnection.provider_id == PROVIDER)
                    .values(config={"access": "superuser", "daily_limit": 4})
                )
        hidden = await client.get(url)
        assert hidden.status_code == 200 and 'id="account-tariff"' in hidden.text
        assert 'id="yandex-usage"' not in hidden.text and "Поиск Яндекса" not in hidden.text
