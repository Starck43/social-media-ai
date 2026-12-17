"""Real workspace access and durable quota; external providers replaced in tests."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app.admin import search_policy as admin
from app.admin.csrf import CSRFTokenManager, issue_token
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import PlatformRole, User
from app.services.web_research import WebResearchRefusal
from app.services.web_research.exa import parse_results
from app.services.web_research.service import configured_service
from app.services.web_research.yandex import YandexRunner, YandexSettings
from app.web.task_editor import web_plan
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.web_research.test_p20_t12_db import _scoped, research_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_exa_contract():
    body = json.dumps(
        {
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "Title: A\nURL: https://a.org/\n\nTitle: B\nURL: https://b.org/"}]
            },
        }
    )
    assert len(parse_results(("event: message\ndata: " + body).encode(), 2)) == 2
    with pytest.raises(WebResearchRefusal):
        parse_results(b'{"id":1,"result":{"isError":true}}', 1)
    for mode in ("exa", "exa_and_urls"):
        p, bindings = await web_plan(None, (1, 2), dict(web_mode=mode, web_query="public", web_urls="https://a.org/"))
        assert not bindings and p["steps"][0]["parameters"]["source"] == "exa"


async def test_owner_settings_and_durable_dispatch(research_world, monkeypatch):
    world = research_world
    tid = world.tenants[0].id
    settings = YandexSettings(
        _env_file=None, enabled=False, tenant_id=0, daily_limit=0, folder_id="test", api_key="fixture"
    )
    monkeypatch.setattr(admin, "deployment_settings", settings)
    paid = AsyncMock(return_value=[])
    free = AsyncMock(return_value=[])
    monkeypatch.setattr(YandexRunner, "__call__", paid)
    monkeypatch.setattr("app.services.web_research.exa.search", free)
    service = configured_service(settings)
    service.deployment = settings
    view = admin.SearchPolicyAdmin()
    actor = SimpleNamespace(id=world.users[0].id, is_superuser=False)
    req = SimpleNamespace(
        state=SimpleNamespace(admin_user=actor),
        app=SimpleNamespace(state=SimpleNamespace(csrf_manager=CSRFTokenManager("fixture"))),
        session={},
        method="POST",
    )
    fields = {"tenant_id": str(tid), "access": "superuser", "daily_limit": "1"}
    req.form = AsyncMock(return_value=fields)
    with pytest.raises(HTTPException):
        await view.search_policy(req)
    actor.is_superuser = True
    with pytest.raises(HTTPException):
        await view.search_policy(req)
    fields["csrf_token"] = issue_token(req)
    with pytest.raises(HTTPException):
        await view.search_policy(req)
    async with async_session_maker() as session, session.begin():
        role = await session.scalar(select(PlatformRole.id).where(PlatformRole.codename == "superuser"))
        await session.execute(update(User).where(User.id == actor.id).values(role_id=role))
    with tenant_scope(bypass=True):
        assert (await view.search_policy(req)).status_code == 303
    data = dict(query="public", fetch_top_n=0)
    with _scoped(world, role="manager"):
        assert (await service.research(data, require_durable=True)).provider_used == "exa"
        with pytest.raises(WebResearchRefusal):
            await service.research(dict(data, provider="yandex_search_api"), require_durable=True)
    paid.assert_not_awaited()
    fields["access"] = "workspace"
    with tenant_scope(bypass=True):
        assert (await view.search_policy(req)).status_code == 303
    with _scoped(world, role="manager"):
        assert (await service.research(data, require_durable=True)).provider_used == "yandex_search_api"
        with pytest.raises(WebResearchRefusal) as err:
            await service.research(data, require_durable=True)
        assert err.value.code == "budget_exhausted"
        assert (await service.research(dict(data, provider="exa"), require_durable=True)).provider_used == "exa"
    assert paid.await_count == 1 and free.await_count == 2
