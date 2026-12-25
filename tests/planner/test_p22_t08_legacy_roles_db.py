"""Same-ID legacy links and role-specific compatibility on real PostgreSQL."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import PlannerTask, User
from app.models.managers.tenant_manager import tenant_users
from app.services.planner.legacy_migration import project_legacy_task
from app.types import ActionType
from app.web.deps import render_section_denied
from app.web.middleware import TenantUIMiddleware
from app.web.perms import WebPerms
from app.web.planner import router as planner_router
from app.web.task_surface import router as hub_router
from app.web.tasks import router as agent_router
from scripts.migrations.schedule_transfer import compatibility_writer
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import seed_legacy_mirror

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("prefix", ["", "/web"])
async def test_colliding_legacy_routes_respect_role_envelopes(workspace, prefix):
    tenant = workspace.tenants[0]
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            planner_row = PlannerTask(
                tenant_id=tenant.id,
                owner_user_id=workspace.user.id,
                title_encrypted="Legacy planner fixture",
                timezone="UTC",
                priority="medium",
                status="todo",
                version=1,
                occurrence_key="once",
                series_template_encrypted="{}",
            )
            session.add(planner_row)
            await session.flush()
            planner_task = await compatibility_writer.planner(session, planner_row)
        planner_target = await project_legacy_task(tenant.id, "planner", planner_row.id)
        async with async_session_maker() as session, session.begin():
            agent = AgentTask(
                id=planner_row.id,
                tenant_id=tenant.id,
                name="Legacy agent fixture",
                job_type="collect",
                cron_expr="0 8 * * *",
                is_active=False,
            )
            session.add(agent)
            await session.flush()
            agent_target = await seed_legacy_mirror(session, agent, owner_user_id=workspace.user.id)
    assert planner_target.id != agent_target.id

    actor = await User.objects.prefetch_related("role.permissions").get(id=workspace.user.id)
    memberships = await tenant_users.web_memberships(actor.id)
    app = FastAPI()
    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    for router in (planner_router, hub_router, agent_router):
        app.include_router(router)
        app.include_router(router, prefix="/web")
    app.state.csrf_manager = SimpleNamespace(generate_token=lambda: "legacy-role-test-token")

    envelopes = {
        "both": workspace_grants("owner"),
        "planner-only": workspace_grants("viewer"),
        # No workspace preset currently grants agent access by itself.
        "agent-only": frozenset({("agenttask", ActionType.VIEW)}),
    }

    @app.middleware("http")
    async def interactive_envelope(request: Request, call_next):
        grants = envelopes[request.headers["X-Test-Envelope"]]
        request.state.web_user = actor
        request.state.memberships = memberships
        request.state.tenant_id = tenant.id
        request.state.tenant = tenant
        request.state.web_perms = WebPerms(actor, memberships, tenant.id, grants)
        # An owner fixture supplies the persisted membership. The interactive
        # permission envelope is intentionally narrowed without requesting owner bypass.
        with tenant_scope(tenant.id), permission_scope(actor, member_grants=grants):
            denied = TenantUIMiddleware._denied_section(request, request.url.path)
            if denied is not None:
                return render_section_denied(request, denied)
            return await call_next(request)

    app.add_middleware(SessionMiddleware, secret_key="legacy-role-test-session")
    planner_legacy_url = f"{prefix}/planner/{planner_row.id}/edit"
    agent_legacy_url = f"{prefix}/tasks/{planner_row.id}/edit"
    planner_card = f"/web/tasks/{planner_target.id}"
    agent_card = f"/web/tasks/{agent_target.id}"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://legacy.test") as client:
        both = {"X-Test-Envelope": "both"}
        planner_redirect = await client.get(planner_legacy_url, headers=both)
        assert planner_redirect.status_code == 302
        assert planner_redirect.headers["location"] == f"{planner_card}?edit=1#task-editor-summary"
        agent_redirect = await client.get(agent_legacy_url, headers=both)
        assert agent_redirect.status_code == 302
        assert agent_redirect.headers["location"] == f"{agent_card}?edit=1#task-editor-summary"
        agent_edit = await client.get(f"{prefix}/tasks/?task_id={planner_row.id}", headers=both)
        assert agent_edit.status_code == 302
        assert agent_edit.headers["location"] == f"{agent_card}?edit=1#task-editor-summary"
        rendered_agent = await client.get(agent_card, headers=both)
        assert rendered_agent.status_code == 200 and "Legacy agent fixture" in rendered_agent.text

        planner_only = {"X-Test-Envelope": "planner-only"}
        planned = await client.get(planner_legacy_url, headers=planner_only, follow_redirects=True)
        assert planned.status_code == 200 and "Legacy planner fixture" in planned.text
        assert str(planned.url.path) == planner_card
        denied_agent = await client.get(agent_legacy_url, headers=planner_only)
        assert denied_agent.status_code == 403 and "Legacy agent fixture" not in denied_agent.text

        denied_mirror = await client.get(agent_card, headers=planner_only)
        assert denied_mirror.status_code == 403 and "Legacy agent fixture" not in denied_mirror.text

        agent_only = {"X-Test-Envelope": "agent-only"}
        denied_planner = await client.get(planner_legacy_url, headers=agent_only)
        assert denied_planner.status_code == 403 and "Legacy planner fixture" not in denied_planner.text
        canonical = await client.get(agent_card, headers=agent_only)
        assert canonical.status_code == 403 and "Legacy agent fixture" not in canonical.text
        legacy = await client.get(agent_legacy_url, headers=agent_only)
        # No canonical permission: preserve the existing list fallback without a mapped ID.
        assert legacy.status_code == 303 and legacy.headers["location"] == "/web/tasks"
        assert "Legacy agent fixture" not in legacy.text
