"""DB-exempt unit, route, template, and Chromium desktop/mobile tests for P22-T94.

Covers:
- Menu and route reconciliation invariants (nav.py vs UX contract, no nav rewrite, no AgentTask dependency)
- Cases vertical slice: authorized evidence -> task/context -> result link + optional scenario customization
- Explicit ready and unavailable states (boundary gating, chat owner gating, task/source permission gating,
  comparison/approval follow-up disclosure)
- Unauthorized route handling (403 section_denied on /web/cases, 403/404 fail-closed on origin=case)
- Desktop (1280x800) and mobile (390x844) Chromium rendering & interactive drawer/dock checks (mocked HTTP/HTML)
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from starlette.middleware.sessions import SessionMiddleware

from app.services.cases import handoff as case_handoff
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace import task_surface as surface
from app.web import nav
from app.web.middleware import TenantUIMiddleware

ROOT = Path(__file__).resolve().parents[2]


class NS(SimpleNamespace):
    def __getitem__(self, item):
        return getattr(self, item)


class FakePerms:
    def __init__(
        self,
        allowed: set[tuple[str, str]] | None = None,
        *,
        can_open_chat: bool = False,
        is_owner: bool = False,
        workspace_role: str = "member",
    ) -> None:
        self._allowed = set(allowed or ())
        self.can_open_chat = can_open_chat
        self.is_owner = is_owner
        self.is_superuser_role = False
        self.workspace_role = workspace_role

    def can(self, resource: str, action: str) -> bool:
        action_val = getattr(action, "db_value", str(action))
        return (resource, action_val) in self._allowed

    def can_manage_workspace(self, _tenant_id: int) -> bool:
        return self.is_owner


class FakeScalarsResult:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


class FakeSession:
    def __init__(self, *, scalar_values=None, scalars_batches=None):
        self._scalar_values = list(scalar_values or [])
        self._scalars_batches = list(scalars_batches or [])
        self.scalar = AsyncMock(side_effect=self._next_scalar)
        self.scalars = AsyncMock(side_effect=self._next_scalars)

    async def _next_scalar(self, _stmt):
        if not self._scalar_values:
            return None
        return self._scalar_values.pop(0)

    async def _next_scalars(self, _stmt):
        if not self._scalars_batches:
            return FakeScalarsResult([])
        return FakeScalarsResult(self._scalars_batches.pop(0))


def _jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"),
        autoescape=select_autoescape(("html", "htm", "xml"), default_for_string=True),
        undefined=StrictUndefined,
        extensions=["jinja2.ext.do"],
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda val, **kw: str(val or "")
    env.globals["static_v"] = lambda path: "/static/" + path
    env.globals["url_for"] = lambda name, path: "/static/" + path
    env.globals["plural"] = lambda n, one, few, many: one if n == 1 else many
    return env


def _sample_evidence(case_id: int = 17, boundary: str = "cloud") -> dict:
    return {
        "id": case_id,
        "context_type": "case",
        "context_id": str(case_id),
        "title": "КП ООО «ТехПолимер» на полипропилен",
        "source_ref": "mail:inbox/uid-412",
        "citation_anchor": "attachment:price_2026.xlsx#B4",
        "data_boundary": boundary,
        "acl_scope": "public",
        "revision_hash": "sha256:aa11bb22cc33",
        "excerpt": "Поставка 12 тонн, 142 000 ₽/т с НДС, срок 10 дней.",
        "extraction_limit_note": "",
        "chat_url": f"/chat?context_type=case&context_id={case_id}&boundary={boundary}",
    }


def _render_cases_html(**overrides) -> str:
    perms = overrides.pop(
        "perms",
        FakePerms(
            {
                ("botaction", "view"),
                ("scheduling.action", "view"),
                ("source", "view"),
                ("plannertask", "view"),
                ("plannertask", "create"),
                ("agentscenario", "view"),
                ("agentscenario", "create"),
            },
            can_open_chat=True,
            is_owner=True,
            workspace_role="owner",
        ),
    )
    visible_nav = tuple(item for item in nav.NAV_ITEMS if nav.allows(item, perms))
    mobile_nav = tuple(item for item in nav.MOBILE_NAV_ITEMS if nav.allows(item, perms))
    ctx = {
        "user": NS(id=1, username="buyer", has_admin_access=lambda: False),
        "tenant": NS(id=10, name="Закупки ООО"),
        "perms": perms,
        "member_level": NS(label="Владелец", hint="Полный доступ"),
        "workspaces": [],
        "nav": visible_nav,
        "mobile_nav": mobile_nav,
        "csrf": "test-csrf",
        "flashes": [],
        "section": "cases",
        "request": NS(query_params={}),
        "pending_approvals_count": 0,
        "unread_notifications": 0,
        "connection_alerts": [],
        "evidence_rows": [_sample_evidence(17, "cloud")],
        "boundary": "cloud",
        "can_view_sources": True,
        "can_create_task": True,
        "can_view_tasks": True,
        "can_view_scenarios": True,
        "can_create_scenario": True,
        "can_open_chat": True,
        "linked_tasks_by_case": {
            17: [
                {
                    "id": 305,
                    "title": "Проверить условия поставки ТехПолимер",
                    "status": "in_progress",
                    "status_label": "В работе",
                    "task_url": "/web/tasks/305",
                    "results_url": "/web/tasks/305/results",
                    "latest_run_id": 91,
                    "latest_run_status": "done",
                    "latest_run_label": "Готов результат",
                }
            ]
        },
        "linked_documents_by_case": {
            17: [
                {
                    "id": 88,
                    "title": "Проект договора поставки",
                    "document_type": "contract",
                    "data_boundary": "cloud",
                    "url": "/web/documents/manage/88?boundary=cloud",
                }
            ]
        },
        "tasks_access_state": "available",
        "documents_access_state": "available",
        "scenario_choices": [{"id": 12, "name": "Анализ условий КП"}],
        "capability_states": case_handoff.CASES_CAPABILITY_STATES,
    }
    ctx.update(overrides)
    return _jinja_env().get_template("web/cases.html").render(**ctx)


# ---------------------------------------------------------------------------
# 1. Menu & Route Reconciliation Matrix Contract
# ---------------------------------------------------------------------------


def test_menu_contract_preserved_without_nav_rewrite():
    keys = [item.key for item in nav.NAV_ITEMS]
    assert keys == [
        "dashboard",
        "tasks",
        "chat",
        "sources",
        "analytics",
        "digests",
        "scenarios",
        "communications",
        "contacts",
        "documents",
        "knowledge",
        "files",
        "cases",
    ]
    assert nav.SOURCES_SECTION.href == "/web/sources"
    assert keys.index("sources") == keys.index("chat") + 1
    assert keys.index("sources") < keys.index("analytics")
    assert nav.MOBILE_NAV_KEYS == ("dashboard", "tasks", "chat", "communications")

    cases_item = next(item for item in nav.NAV_ITEMS if item.key == "cases")
    assert cases_item.href == "/web/cases"
    assert cases_item.ready is True
    assert cases_item.required_permission == "scheduling.action.view"
    assert nav.section_of("/web/cases") == cases_item
    assert nav.section_of("/cases") == cases_item


def test_in_scope_routes_exist_in_web_router_and_no_agenttask_in_cases():
    from app.web import web_router

    def _walk_routes(routes, prefix=""):
        out = set()
        for top in routes:
            candidates = top.effective_candidates() if type(top).__name__ == "_IncludedRouter" else (top,)
            for route in candidates:
                ctx = getattr(route, "include_context", None)
                sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
                original = getattr(route, "original_router", None)
                if original is not None:
                    out |= _walk_routes(getattr(original, "routes", ()), sub_prefix)
                    continue
                path = getattr(route, "path", "")
                if isinstance(path, str) and path:
                    out.add(sub_prefix + path)
        return out

    registered = _walk_routes(web_router.routes)
    for required_path in (
        "/",
        "/today/item-state",
        "/analytics",
        "/analytics/{analysis_id}",
        "/digests",
        "/digests/morning",
        "/digests/subscriptions",
        "/scenarios",
        "/scenarios/new",
        "/scenarios/{scenario_id}",
        "/cases",
        "/tasks/new",
        "/tasks/{task_id:int}",
        "/tasks/{task_id:int}/results",
    ):
        assert required_path in registered, f"Missing expected route {required_path}"

    import ast

    for rel in ("app/services/cases/handoff.py", "app/web/cases.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
            alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names
        }
        assert "AgentTask" not in names, f"Forbidden AgentTask reference in {rel}"


def test_p22_t94_card_records_menu_matrix_and_followups():
    card = (ROOT / "docs/archive/tasks/p22-t94.md").read_text(encoding="utf-8")
    for token in (
        "## Menu and route gap matrix",
        "**Today**",
        "**Analytics**",
        "**Digests**",
        "**Scenarios**",
        "**Cases (Закупки)**",
        "P22-T94-F1",
        "P22-T94-F2",
        "P22-T94-F3",
        "P22-T94-F4",
        "P22-T94-F5",
        "P22-T94-F6",
    ):
        assert token in card


# ---------------------------------------------------------------------------
# 2. Pure Cases Handoff & Origin Authorization
# ---------------------------------------------------------------------------


def test_case_ids_from_text_matches_exact_anchors_only():
    text = (
        "Сравнить предложения\n\n"
        "/web/cases?boundary=cloud#case-1\n"
        "/cases#case-10\n"
        "/web/cases?boundary=company#case-1\n"
        "/web/documents/manage/7#case-999"
    )
    assert case_handoff.case_ids_from_text(text) == (1, 10)
    assert case_handoff.case_ids_from_text("") == ()
    assert case_handoff.case_ids_from_text(None) == ()


def test_case_href_builders_validate_inputs():
    assert case_handoff.case_anchor_href(7, "company") == "/web/cases?boundary=company#case-7"
    assert (
        case_handoff.case_task_create_href(7, "cloud", scenario_id=12)
        == "/web/tasks/new?origin=case&origin_id=7&boundary=cloud&scenario_id=12"
    )
    with pytest.raises(ValueError):
        case_handoff.case_anchor_href(0, "cloud")
    with pytest.raises(ValueError):
        case_handoff.case_anchor_href(7, "invalid")
    with pytest.raises(ValueError):
        case_handoff.case_task_create_href(7, "cloud", scenario_id=0)


@pytest.mark.asyncio
async def test_quick_origin_case_authorizes_and_uses_stored_boundary(monkeypatch):
    snippet = NS(
        id=17,
        tenant_id=10,
        context_type="case",
        title="КП ТехПолимер",
        source_ref="mail:uid-412",
        data_boundary="cloud",
    )
    session = FakeSession(scalar_values=[snippet])
    monkeypatch.setattr(case_handoff, "get_current_user", lambda: NS(id=1, is_active=True))
    monkeypatch.setattr(case_handoff, "has_permission", lambda _u, _m, _a: True)
    monkeypatch.setattr(case_handoff, "permitted_scopes", lambda: ("scheduling.action.view",))
    monkeypatch.setattr(surface, "actor_identity", AsyncMock(return_value=(10, 1, "owner")))

    result = await surface.quick_origin(origin="case", origin_id=17, boundary="local_only", session=session)

    assert result == {
        "kind": "case",
        "id": 17,
        "title": "КП ТехПолимер",
        "source_ref": "mail:uid-412",
        "boundary": "cloud",
        "href": "/web/cases?boundary=cloud#case-17",
    }
    stmt = session.scalar.await_args.args[0]
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "knowledge_snippets.tenant_id = 10" in sql
    assert "knowledge_snippets.id = 17" in sql
    assert "knowledge_snippets.context_type = 'case'" in sql


@pytest.mark.asyncio
async def test_quick_origin_case_denies_without_action_or_source_permission(monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(case_handoff, "get_current_user", lambda: NS(id=1, is_active=True))
    monkeypatch.setattr(
        case_handoff,
        "has_permission",
        lambda _u, model, _a: model == "source",  # lacks botaction.view
    )
    with pytest.raises(PermissionError, match="case_origin_denied"):
        await surface.quick_origin(origin="case", origin_id=17, boundary="cloud", session=session)
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_quick_origin_case_missing_or_cross_tenant_fails_closed(monkeypatch):
    session = FakeSession(scalar_values=[None])
    monkeypatch.setattr(case_handoff, "get_current_user", lambda: NS(id=1, is_active=True))
    monkeypatch.setattr(case_handoff, "has_permission", lambda _u, _m, _a: True)
    monkeypatch.setattr(case_handoff, "permitted_scopes", lambda: ("scheduling.action.view",))
    monkeypatch.setattr(surface, "actor_identity", AsyncMock(return_value=(10, 1, "owner")))

    with pytest.raises(PlannerUnavailable, match="origin_unavailable"):
        await surface.quick_origin(origin="case", origin_id=999, boundary="cloud", session=session)


@pytest.mark.asyncio
async def test_linked_outputs_for_cases_reads_canonical_tasks_runs_and_docs(monkeypatch):
    task_with_run = NS(
        id=305, title="Проверить КП", status="in_progress", description="Детали\n\n/web/cases?boundary=cloud#case-17"
    )
    task_without_run = NS(id=306, title="Уточнить сроки", status="todo", description="/cases#case-17")
    unrelated_task = NS(id=307, title="Чужое дело", status="todo", description="/web/cases?boundary=cloud#case-170")
    latest_run = NS(id=91, task_id=305, status="done")
    linked_doc = NS(
        id=88,
        title="Проект договора",
        document_type="contract",
        case_evidence_id=17,
        data_boundary="cloud",
    )

    session = FakeSession(
        scalars_batches=[[task_with_run, task_without_run, unrelated_task], [latest_run], [linked_doc]]
    )
    monkeypatch.setattr(case_handoff, "current_tenant_id", lambda: 10)
    monkeypatch.setattr(case_handoff, "permitted_scopes", lambda: ("collection.source.view",))

    from app.services.planner.canonical_tasks import task_service

    monkeypatch.setattr(task_service, "action_actor", AsyncMock(return_value=(10, 1, "owner")))
    monkeypatch.setattr(task_service, "project", lambda row: row)

    perms = FakePerms({("plannertask", "view"), ("source", "view")})
    out = await case_handoff.linked_outputs_for_cases([17], boundary="cloud", perms=perms, session=session)

    assert out["tasks_access_state"] == "available"
    assert out["documents_access_state"] == "available"
    tasks = out["tasks_by_case"][17]
    assert [t["id"] for t in tasks] == [305, 306]
    assert tasks[0]["task_url"] == "/web/tasks/305"
    assert tasks[0]["results_url"] == "/web/tasks/305/results"
    assert tasks[0]["latest_run_label"] == "Готов результат"
    assert tasks[1]["results_url"] is None
    docs = out["documents_by_case"][17]
    assert len(docs) == 1 and docs[0]["url"] == "/web/documents/manage/88?boundary=cloud"

    # Confirm canonical query excludes legacy_agent system schedules
    first_stmt = session.scalars.await_args_list[0].args[0]
    first_sql = str(first_stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "recurrence_source = 'planner'" in first_sql


@pytest.mark.asyncio
async def test_linked_outputs_denies_tasks_without_plannertask_view(monkeypatch):
    session = FakeSession(scalars_batches=[[]])
    monkeypatch.setattr(case_handoff, "current_tenant_id", lambda: 10)
    monkeypatch.setattr(case_handoff, "permitted_scopes", lambda: ("collection.source.view",))

    perms = FakePerms({("source", "view")})  # no plannertask.view
    out = await case_handoff.linked_outputs_for_cases([17], boundary="cloud", perms=perms, session=session)

    assert out["tasks_access_state"] == "denied"
    assert out["tasks_by_case"] == {17: []}


# ---------------------------------------------------------------------------
# 3. Route & Template Behavior (Authorized, Gated, Unauthorized)
# ---------------------------------------------------------------------------


def test_cases_template_renders_full_vertical_slice_and_explicit_unavailable_states():
    html = _render_cases_html()
    assert 'id="case-17"' in html
    assert 'data-case-id="17"' in html
    assert 'href="/web/cases" aria-label="Закупки" data-tooltip="Закупки" aria-current="page"' in html
    assert "data-evidence-chat-link" in html
    assert 'href="/web/tasks/new?origin=case&amp;origin_id=17&amp;boundary=cloud"' in html
    assert 'data-case-customize-scenario="17"' in html
    assert 'data-case-scenario-form="17"' in html
    assert 'href="/web/tasks/305"' in html
    assert 'href="/web/tasks/305/results"' in html
    assert 'href="/web/documents/manage/88?boundary=cloud"' in html
    assert 'data-case-capability="comparison_and_approval_workflow" data-case-capability-status="ready"' in html
    assert "не создаёт заказ и не проводит оплату" in html
    from bs4 import BeautifulSoup

    assert not BeautifulSoup(html, "html.parser").select('form[action*="purchase"],form[action*="payment"]')


def test_cases_template_shows_explicit_reasons_when_boundary_or_permissions_block_actions():
    limited_perms = FakePerms({("botaction", "view"), ("source", "view")}, can_open_chat=False)
    html = _render_cases_html(
        perms=limited_perms,
        evidence_rows=[_sample_evidence(21, "local_only")],
        boundary="local_only",
        can_create_task=False,
        can_view_tasks=False,
        can_view_scenarios=False,
        can_create_scenario=False,
        can_open_chat=False,
        linked_tasks_by_case={},
        linked_documents_by_case={},
        tasks_access_state="denied",
        scenario_choices=[],
    )
    assert "data-evidence-chat-link" not in html
    assert 'data-case-chat-unavailable="boundary"' in html
    assert "data-case-create-task=" not in html
    assert 'data-case-task-unavailable="permission"' in html
    assert "data-case-tasks-denied" in html

    # Non-owner on cloud record gets explicit chat permission reason
    cloud_non_owner = _render_cases_html(
        perms=limited_perms,
        evidence_rows=[_sample_evidence(22, "cloud")],
        boundary="cloud",
        can_open_chat=False,
        can_create_task=False,
        can_view_tasks=False,
        linked_tasks_by_case={},
        linked_documents_by_case={},
        tasks_access_state="denied",
        scenario_choices=[],
    )
    assert 'data-case-chat-unavailable="permission"' in cloud_non_owner


def test_cases_empty_state_explains_missing_source_view_right():
    html = _render_cases_html(
        evidence_rows=[],
        can_view_sources=False,
        linked_tasks_by_case={},
        linked_documents_by_case={},
    )
    assert "data-case-sources-denied" in html
    assert "collection.source.view" in html


def test_unauthorized_cases_route_returns_403_without_leaking_evidence(monkeypatch):
    from app.web import cases as cases_web

    app = FastAPI()
    app.state.csrf_manager = NS(generate_token=lambda: "test-csrf", verify_token=lambda t: t == "test-csrf")
    app.mount("/static", StaticFiles(directory=str(ROOT / "app/static")), name="static")
    app.add_middleware(SessionMiddleware, secret_key=os.environ["SECRET_KEY"])
    app.include_router(cases_web.router, prefix="/web")

    denied_perms = FakePerms({("plannertask", "view")})  # lacks scheduling.action.view / botaction.view

    @app.middleware("http")
    async def attach_state(request, call_next):
        request.state.web_user = NS(id=2, username="viewer", has_admin_access=lambda: False)
        request.state.tenant = NS(id=10, name="Закупки ООО", timezone="Europe/Moscow")
        request.state.tenant_id = 10
        request.state.web_perms = denied_perms
        request.state.memberships = []
        request.state.workspaces = []
        return await call_next(request)

    snippet_spy = AsyncMock(return_value=[_sample_evidence(17, "cloud")])
    monkeypatch.setattr(cases_web, "snippet_rows", snippet_spy)

    # Verify both middleware gate AND route-level fail-closed guard
    fake_req = NS(method="GET", state=NS(web_user=NS(id=2), web_perms=denied_perms))
    assert TenantUIMiddleware._denied_section(fake_req, "/cases") is not None
    assert TenantUIMiddleware._denied_section(fake_req, "/web/cases") is not None

    import asyncio

    async def _call():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            return await client.get("/web/cases")

    resp = asyncio.run(_call())
    assert resp.status_code == 403
    assert "data-section-denied" in resp.text
    assert "ТехПолимер" not in resp.text
    snippet_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_quick_create_supports_case_origin_and_optional_scenario(monkeypatch):
    from app.web import task_surface as routes

    app = FastAPI()
    app.state.csrf_manager = NS(generate_token=lambda: "test-csrf", verify_token=lambda t: t == "test-csrf")
    app.mount("/static", StaticFiles(directory=str(ROOT / "app/static")), name="static")
    app.add_middleware(SessionMiddleware, secret_key=os.environ["SECRET_KEY"])
    app.include_router(routes.router)
    app.include_router(routes.router, prefix="/web")

    perms = FakePerms(
        {
            ("botaction", "view"),
            ("source", "view"),
            ("plannertask", "view"),
            ("plannertask", "create"),
            ("agentscenario", "view"),
        },
        can_open_chat=True,
        is_owner=True,
    )

    @app.middleware("http")
    async def attach_state(request, call_next):
        request.state.web_user = NS(id=1, username="buyer", has_admin_access=lambda: False)
        request.state.tenant = NS(id=10, name="Закупки ООО", timezone="Europe/Moscow")
        request.state.tenant_id = 10
        request.state.web_perms = perms
        request.state.memberships = []
        request.state.workspaces = []
        return await call_next(request)

    monkeypatch.setattr(routes, "has_permission", lambda _u, _m, _a: True)
    monkeypatch.setattr(routes, "get_current_user", lambda: NS(id=1, is_active=True))
    monkeypatch.setattr(routes, "_can_assist", AsyncMock(return_value=False))
    monkeypatch.setattr(
        surface,
        "quick_origin",
        AsyncMock(
            return_value={
                "kind": "case",
                "id": 17,
                "title": "КП ТехПолимер",
                "source_ref": "mail:uid-412",
                "boundary": "cloud",
                "href": "/web/cases?boundary=cloud#case-17",
            }
        ),
    )
    from app.services.workspace import task_hub as hub
    from app.web import task_editor

    monkeypatch.setattr(hub, "members", AsyncMock(return_value=[]))
    monkeypatch.setattr(hub, "workspace_owner_id", AsyncMock(return_value=1))
    monkeypatch.setattr(
        task_editor,
        "editor_options",
        AsyncMock(
            return_value={
                "platforms": {},
                "sources": [],
                "scenarios": [(12, "Анализ условий КП")],
                "scenario_task_types": {"12": "general"},
                "has_crm_connection": False,
                "crm_connections": [],
                "mail_connections": [],
            }
        ),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        resp = await client.get("/web/tasks/new?origin=case&origin_id=17&boundary=cloud&scenario_id=12")

    assert resp.status_code == 200
    assert 'Из <a href="/web/cases?boundary=cloud#case-17">закупки: КП ТехПолимер</a>' in resp.text
    assert 'name="origin" value="case"' in resp.text
    assert 'name="origin_id" value="17"' in resp.text
    assert 'data-prefilled-scenario="12"' in resp.text


@pytest.mark.asyncio
async def test_task_quick_create_returns_403_and_404_for_unauthorized_or_missing_case(monkeypatch):
    from app.web import task_surface as routes

    app = FastAPI()
    app.state.csrf_manager = NS(generate_token=lambda: "test-csrf", verify_token=lambda t: t == "test-csrf")
    app.mount("/static", StaticFiles(directory=str(ROOT / "app/static")), name="static")
    app.add_middleware(SessionMiddleware, secret_key=os.environ["SECRET_KEY"])
    app.include_router(routes.router, prefix="/web")

    @app.middleware("http")
    async def attach_state(request, call_next):
        request.state.web_user = NS(id=1, username="buyer", has_admin_access=lambda: False)
        request.state.tenant = NS(id=10, name="Закупки ООО", timezone="Europe/Moscow")
        request.state.tenant_id = 10
        request.state.web_perms = FakePerms({("plannertask", "create")})
        return await call_next(request)

    monkeypatch.setattr(routes, "has_permission", lambda _u, _m, _a: True)
    monkeypatch.setattr(routes, "get_current_user", lambda: NS(id=1, is_active=True))

    monkeypatch.setattr(surface, "quick_origin", AsyncMock(side_effect=PermissionError("case_origin_denied")))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        r403 = await client.get("/web/tasks/new?origin=case&origin_id=17&boundary=cloud")
    assert r403.status_code == 403

    monkeypatch.setattr(surface, "quick_origin", AsyncMock(side_effect=PlannerUnavailable("origin_unavailable")))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        r404 = await client.get("/web/tasks/new?origin=case&origin_id=999&boundary=cloud")
    assert r404.status_code == 404


# ---------------------------------------------------------------------------
# 4. Desktop & Mobile Browser Verification (Chromium via Playwright, mocked HTML)
# ---------------------------------------------------------------------------


def _find_chromium_executable() -> str | None:
    candidates = [
        os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", ""),
        "/ms-playwright/chromium_headless_shell-1247/chrome-headless-shell-linux64/chrome-headless-shell",
    ]
    for path in candidates:
        if path and Path(path).exists():
            return path
    return None


def test_cases_desktop_and_mobile_browser_journeys():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    executable = _find_chromium_executable()
    if executable is None:
        pytest.skip("Chromium headless binary not installed in this environment")

    cases_html = _render_cases_html()
    denied_html = (
        _jinja_env()
        .get_template("web/section_denied.html")
        .render(
            user=NS(id=2, username="viewer", has_admin_access=lambda: False),
            tenant=NS(id=10, name="Закупки ООО"),
            perms=FakePerms({("plannertask", "view")}),
            member_level=NS(label="Наблюдатель", hint="Только просмотр задач"),
            workspaces=[],
            nav=tuple(item for item in nav.NAV_ITEMS if nav.allows(item, FakePerms({("plannertask", "view")}))),
            mobile_nav=(),
            csrf="test-csrf",
            flashes=[],
            section="cases",
            denied_section="Закупки",
            request=NS(query_params={}),
            pending_approvals_count=0,
            unread_notifications=0,
            connection_alerts=[],
        )
    )
    static_files = {
        "/static/css/theme.css": ("text/css", ROOT / "app/static/css/theme.css"),
        "/static/css/ui.css": ("text/css", ROOT / "app/static/css/ui.css"),
        "/static/css/ui-connectors.css": ("text/css", ROOT / "app/static/css/ui-connectors.css"),
        "/static/css/shell.css": ("text/css", ROOT / "app/static/css/shell.css"),
        "/static/js/theme.js": ("application/javascript", ROOT / "app/static/js/theme.js"),
        "/static/js/ui-confirm.js": ("application/javascript", ROOT / "app/static/js/ui-confirm.js"),
        "/static/js/shell.js": ("application/javascript", ROOT / "app/static/js/shell.js"),
        "/static/js/context_panel.js": ("application/javascript", ROOT / "app/static/js/context_panel.js"),
    }

    def route_handler(route):
        url = route.request.url
        if url.startswith("http://cases.test/web/cases"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=cases_html)
            return
        if url.startswith("http://cases.test/web/denied"):
            route.fulfill(status=403, content_type="text/html; charset=utf-8", body=denied_html)
            return
        for prefix, (ctype, fpath) in static_files.items():
            if url.startswith("http://cases.test" + prefix) and fpath.exists():
                route.fulfill(status=200, content_type=ctype, body=fpath.read_text(encoding="utf-8"))
                return
        if url.startswith("https://cdn.tailwindcss.com"):
            route.fulfill(status=200, content_type="application/javascript", body="window.tailwind = {};")
            return
        route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True)
        try:
            # Desktop 1280x800
            desktop_ctx = browser.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
            desktop_ctx.route("**/*", route_handler)
            page = desktop_ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto("http://cases.test/web/cases", wait_until="domcontentloaded")

            assert page.locator('aside.shell-sidebar a[href="/web/cases"][aria-current="page"]').is_visible()
            assert page.locator('[data-case-create-task="17"]').is_visible()
            assert page.locator('[data-case-result-link="305"]').is_visible()
            assert page.locator('[data-case-capability="comparison_and_approval_workflow"]').is_visible()

            # Evidence drawer opens with authoritative metadata & chat handoff link
            page.locator("[data-evidence-trigger]").first.click()
            panel = page.locator("#context-panel")
            assert panel.evaluate("el => el.open") is True
            assert panel.locator("[data-evidence-ref]").inner_text() == "mail:inbox/uid-412"
            handoff_href = panel.locator("[data-chat-handoff]").get_attribute("href")
            assert handoff_href and "context_type=case" in handoff_href and "context_id=17" in handoff_href
            panel.locator("[data-dialog-close]").click()

            # Chat dock opens with cases-section default suggestion
            page.locator("#chat-dock-toggle").click()
            dock = page.locator("#chat-dock-drawer")
            assert dock.evaluate("el => el.open") is True
            assert "Сравнить предложения" in dock.inner_text()
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth") is True
            assert errors == []
            desktop_ctx.close()

            # Mobile 390x844
            mobile_ctx = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            mobile_ctx.route("**/*", route_handler)
            mpage = mobile_ctx.new_page()
            merrors: list[str] = []
            mpage.on("pageerror", lambda err: merrors.append(str(err)))
            mpage.goto("http://cases.test/web/cases", wait_until="domcontentloaded")

            assert mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth") is True
            mpage.locator('button[data-dialog-open="navigation-drawer"]').click()
            drawer = mpage.locator("#navigation-drawer")
            assert drawer.evaluate("el => el.open") is True
            assert drawer.locator('a[href="/web/cases"][aria-current="page"]').is_visible()
            drawer.locator("[data-dialog-close]").click()
            assert mpage.locator('[data-case-create-task="17"]').is_visible()
            assert mpage.locator('[data-case-result-link="305"]').is_visible()

            # Unauthorized 403 rendering on mobile
            resp = mpage.goto("http://cases.test/web/denied", wait_until="domcontentloaded")
            assert resp is not None and resp.status == 403
            assert mpage.locator("[data-section-denied]").is_visible()
            assert "ТехПолимер" not in mpage.content()
            assert merrors == []
            mobile_ctx.close()
        finally:
            browser.close()
