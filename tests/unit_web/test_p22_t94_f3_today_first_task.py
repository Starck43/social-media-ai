"""Today route and rendered first step; synthetic membership and SQL boundary, no database."""

from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import exists, select
from sqlalchemy.exc import SQLAlchemyError

from app.core import database
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models.planner import Task
from app.services.planner.canonical_tasks import task_service
from app.services.workspace.today import TodayProjection
from app.types import ActionType
from app.web import dashboard, nav
from app.web.perms import WebPerms

VIEW = ("plannertask", ActionType.VIEW)
CREATE = ("plannertask", ActionType.CREATE)
BOTH = frozenset({VIEW, CREATE})


@pytest.fixture
def home(monkeypatch):
    user = NS(id=7, is_active=True, username="synthetic", role=None, has_admin_access=lambda: False)
    member = NS(tenant_id=11, user_id=7, channel="web", is_active=True, is_owner=False, role=NS(codename="analyst"))
    state = NS(grants=BOTH, role="analyst", tenant=11, actor=user, bypass=False, visible=False, reads=[])
    app = FastAPI()
    app.include_router(dashboard.router, prefix="/web")
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "app/static"), name="static")
    app.state.csrf_manager = NS(generate_token=lambda: "synthetic")

    @app.middleware("http")
    async def workspace(request, call_next):
        request.scope["session"] = {}
        request.state.web_user = user
        request.state.tenant_id = 11
        state.perms = request.state.web_perms = WebPerms(user, [member], 11, state.grants)
        with tenant_scope(state.tenant, bypass=state.bypass), permission_scope(state.actor, member_grants=state.grants):
            return await call_next(request)

    @asynccontextmanager
    async def storage():
        # Keep action_actor and visibility real. Only the scalar storage responses are synthetic.
        session = NS(scalar=AsyncMock(side_effect=[7, 11, NS(role_id=2), state.role, state.visible]))
        session.begin = nullcontext
        state.reads.append(session.scalar)
        yield session

    monkeypatch.setattr(database, "async_session_maker", storage)
    monkeypatch.setattr(TodayProjection, "snapshot", AsyncMock(return_value={}))
    state.sources = Mock(return_value=NS(count=AsyncMock(return_value=0)))
    monkeypatch.setattr(dashboard.Source.objects, "filter", state.sources)

    async def get():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/web/")
        assert response.status_code == 200
        return response.text

    state.get = get
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [False, True, None, SQLAlchemyError("unavailable")])
async def test_first_step_uses_only_authorized_existence(home, visible):
    home.visible = visible
    html = await home.get()
    assert ("data-home-next-step" in html) is (visible is False)
    if visible is False:
        assert "Настройте первую задачу" in html and 'href="/web/tasks"' in html.split("data-home-next-step")[1]
        assert nav.allows(nav.section_of("/web/tasks"), home.perms)
    (read,) = home.reads
    statement = read.await_args.args[0]
    expected = select(exists().where(Task.tenant_id == 11, task_service.visibility(7, "analyst")))
    assert statement.compare(expected)
    home.sources.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", [None, frozenset(), {VIEW}, {CREATE}])
async def test_missing_or_partial_grants_skip_first_task_query(home, grants):
    home.grants = grants
    assert "data-home-next-step" not in await home.get()
    assert not home.reads


@pytest.mark.asyncio
async def test_source_first_short_circuits_task_lookup(home):
    home.grants = BOTH | {("source", ActionType.VIEW), ("source", ActionType.CREATE)}
    html = await home.get()
    assert "Подключите первый источник" in html and "Настройте первую задачу" not in html
    home.sources.assert_called_once_with(tenant_id=11)
    assert not home.reads


@pytest.mark.asyncio
async def test_existing_source_continues_to_task_step(home):
    home.grants = BOTH | {("source", ActionType.VIEW), ("source", ActionType.CREATE)}
    home.sources.return_value.count.return_value = 1
    html = await home.get()
    assert "Настройте первую задачу" in html and "Подключите первый источник" not in html
    home.sources.assert_called_once_with(tenant_id=11)
    assert len(home.reads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"tenant": 12}, {"actor": NS(id=8, is_active=True)}, {"bypass": True}])
async def test_wrong_scope_never_looks_up_tasks(home, change):
    vars(home).update(change)
    assert "data-home-next-step" not in await home.get()
    assert not home.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["viewer", None])
async def test_revoked_create_or_unknown_role_does_not_probe_task_table(home, role):
    home.role = role
    assert "data-home-next-step" not in await home.get()
    (read,) = home.reads
    assert read.await_count == 4


def test_legacy_grants_are_not_planner_grants():
    legacy = NS(can=lambda model, action: model == "agenttask")
    assert not dashboard._offers(legacy)["add_task"]
