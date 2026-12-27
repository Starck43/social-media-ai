"""P22-T30: VK search sandbox route, template, actor fencing, and /web/tasks/new handoff."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.datastructures import FormData
from starlette.middleware.sessions import SessionMiddleware

from app.services.collection import population
from app.types import ActionType
from app.web import task_editor, task_surface, web_router

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


class AsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeSession(AsyncContext):
    def __init__(self, scalar_value=None):
        self.scalar_value = scalar_value
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    async def scalar(self, _query):
        return self.scalar_value


class FakePermission:
    def __init__(self, granted):
        self.granted = set(granted)

    def __call__(self, _user, resource, action=None):
        if (resource, action) in self.granted:
            return True
        return resource in self.granted


class FakeClient:
    """Provider boundary double returning deterministic cities, communities and users."""

    def __init__(self, cities, users, groups):
        self.cities, self.users, self.groups = cities, users, groups
        self.calls = []

    async def get_cities(self, name, *, owner_user_id=None, count=10):
        self.calls.append(("cities", name, owner_user_id, count))
        return self.cities

    async def search_users(self, query, *, owner_user_id=None, city_id=None, count=10):
        self.calls.append(("users", query, city_id, count))
        return self.users

    async def search_groups(self, query, *, owner_user_id=None, city_id=None, count=10):
        self.calls.append(("groups", query, city_id, count))
        return self.groups


KIROV_10 = [
    {"id": 66, "title": "Киров", "region": "Кировская область", "country": "Россия"},
    {"id": 1919452, "title": "Киров", "region": "Калужская область", "country": "Россия"},
    {"id": 1003, "title": "Кировск", "region": "Мурманская область", "country": "Россия"},
    {"id": 1004, "title": "Кировск", "region": "Ленинградская область", "country": "Россия"},
    {"id": 1005, "title": "Кировград", "region": "Свердловская область", "country": "Россия"},
    {"id": 1006, "title": "Кирово-Чепецк", "region": "Кировская область", "country": "Россия"},
    {"id": 1007, "title": "Кировский", "region": "Приморский край", "country": "Россия"},
    {"id": 1008, "title": "Кировское", "region": "Крым", "country": "Россия"},
    {"id": 1009, "title": "Кироваул", "region": "Дагестан", "country": "Россия"},
    {"id": 1010, "title": "Кировская", "region": "Ростовская область", "country": "Россия"},
]


def _make_client(monkeypatch, *, perms=None):
    app = FastAPI()
    app.state.csrf_manager = NS(verify_token=lambda token: token == "ok", generate_token=lambda: "ok")
    app.mount("/static", StaticFiles(directory=str(ROOT / "app/static")), name="static")
    app.include_router(web_router, prefix="/web")

    @app.middleware("http")
    async def attach_state(request, call_next):
        request.state.web_user = NS(id=8, username="owner", role=None, has_admin_access=lambda: False)
        request.state.tenant = NS(id=1, name="Main", plan="pro", timezone="Europe/Moscow")
        request.state.web_perms = NS(
            is_owner=True,
            is_superuser_role=False,
            workspace_role="owner",
            can=lambda res, act=None: res in (perms or {"plannertask", "source"}),
            can_manage_workspace=lambda _id: False,
        )
        return await call_next(request)

    app.add_middleware(SessionMiddleware, secret_key="test-secret")

    granted = set(perms) if perms is not None else {"plannertask", "source"}
    perm_checker = FakePermission(granted)
    monkeypatch.setattr(task_surface, "has_permission", perm_checker)
    monkeypatch.setattr(task_surface, "get_current_user", lambda: NS(id=8, username="owner"))
    monkeypatch.setattr(task_surface, "_can_assist", AsyncMock(return_value=True))
    monkeypatch.setattr(task_editor, "_allowed", lambda resource, action: perm_checker(None, resource, action))
    return TestClient(app)


def _patch_vk_env(monkeypatch, client, *, own_sources=None, foreign_exists=None):
    session = FakeSession(scalar_value=foreign_exists)
    monkeypatch.setattr(task_editor, "async_session_maker", lambda: session)
    monkeypatch.setattr(task_editor.task_service, "action_actor", AsyncMock(return_value=(1, 8, "owner")))

    async def fake_sources(_session, _identity, ids=None):
        rows = list(own_sources or [])
        if ids is not None:
            return [row for row in rows if row["id"] in ids]
        return rows

    monkeypatch.setattr(task_editor, "_sources", fake_sources)
    monkeypatch.setattr(
        task_editor,
        "connection_catalog",
        AsyncMock(
            return_value={
                "connections": [
                    {"state": "connected", "mode": "user", "selection": {"mode": "user", "credential_id": 27}}
                ]
            }
        ),
    )
    monkeypatch.setattr(
        "app.services.social.vk_connections.check_canonical_read_access",
        AsyncMock(return_value=NS(allowed=False)),
    )
    monkeypatch.setattr(
        "app.models.Platform.objects",
        NS(filter=lambda **_kwargs: NS(first=AsyncMock(return_value=NS(platform_type="vk")))),
    )
    monkeypatch.setattr("app.services.social.factory.get_social_client", lambda _platform: client)
    return session


@pytest.mark.parametrize(
    ("submitted", "expected_id", "status"),
    [("", None, 200), ("7", 7, 200), ("0", None, 422), ("-1", None, 422), ("bad", None, 422)],
)
def test_sandbox_form_auto_source_accepts_only_blank_or_positive_id(monkeypatch, submitted, expected_id, status):
    client = _make_client(monkeypatch)
    sources = AsyncMock(return_value=[])
    discovery = AsyncMock(return_value={"entities": []})
    monkeypatch.setattr(task_editor, "sandbox_sources", sources)
    monkeypatch.setattr(task_editor, "editor_discovery", discovery)

    reply = client.get(
        "/web/tasks/discovery/sandbox",
        params={
            "run": "1",
            "platform": "telegram",
            "queries": "synthetic",
            "kinds": "community",
            "source_id": submitted,
        },
    )
    actual = (
        (reply.status_code, reply.json()["detail"][0]["loc"][:2])
        if reply.status_code == 422
        else (reply.status_code, None)
    )
    assert actual == (status, ["query", "source_id"] if status == 422 else None)
    if status == 200:
        sources.assert_awaited_once_with(source_id=expected_id, platform="telegram")
        discovery.assert_awaited_once()
        assert discovery.await_args.args[0] == expected_id
    else:
        sources.assert_not_awaited()
        discovery.assert_not_awaited()


def test_sandbox_requires_plannertask_and_source_view_and_sets_no_store(monkeypatch):
    denied_task = _make_client(monkeypatch, perms={"source"})
    assert denied_task.get("/web/tasks/discovery/sandbox").status_code == 403

    denied_source = _make_client(monkeypatch, perms={"plannertask"})
    assert denied_source.get("/web/tasks/discovery/sandbox").status_code == 403

    allowed = _make_client(monkeypatch, perms={"plannertask", "source"})
    monkeypatch.setattr(task_editor, "sandbox_vk_sources", AsyncMock(return_value=[]))
    res = allowed.get("/web/tasks/discovery/sandbox")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    assert "Песочница поиска ВКонтакте" in res.text
    assert "← К задачам" not in res.text


def test_sandbox_and_discovery_route_fence_foreign_source_403(monkeypatch):
    client = _make_client(monkeypatch)
    fake_vk = FakeClient(cities=[], users=[], groups=[])
    _patch_vk_env(monkeypatch, fake_vk, own_sources=[], foreign_exists=99)

    assert client.get("/web/tasks/discovery/sandbox?source_id=99").status_code == 403
    assert client.get("/web/tasks/discovery/sandbox?source_id=99&queries=дизайн&run=1").status_code == 403
    assert client.get("/web/tasks/discovery?source_id=99&queries=дизайн").status_code == 403


def test_sandbox_and_editor_preview_return_identical_preview_population_results(monkeypatch):
    client = _make_client(monkeypatch)
    fake_vk = FakeClient(
        cities=KIROV_10,
        users=[{"id": 7, "name": "Анна Дизайн", "screen_name": "anna_d"}],
        groups=[{"id": 101, "name": "Студия Киров", "screen_name": "studio_kirov"}],
    )
    session = _patch_vk_env(monkeypatch, fake_vk)

    api_res = client.get(
        "/web/tasks/discovery?queries=дизайн+интерьера,+ремонт%0Aмебель&queries_match=any&city=Киров&city_id=66"
    )
    assert api_res.status_code == 200
    assert api_res.headers["cache-control"] == "no-store"
    api_payload = api_res.json()
    api_calls = list(fake_vk.calls)

    fake_vk.calls.clear()
    # Submit the sandbox form's exact checkbox order (community first, then person),
    # matching GET /web/tasks/discovery with no kinds parameter.
    sandbox_res = client.get(
        "/web/tasks/discovery/sandbox?queries=дизайн+интерьера,+ремонт%0Aмебель&queries_match=any&city=Киров&city_id=66"
        "&kinds=community&kinds=person&limit=10&run=1"
    )
    assert sandbox_res.status_code == 200
    assert sandbox_res.headers["cache-control"] == "private, no-store"
    sandbox_calls = list(fake_vk.calls)

    assert api_calls == sandbox_calls
    assert [call[1] for call in api_calls if call[0] == "groups"] == ["дизайн интерьера", "ремонт", "мебель"]
    assert api_payload["city_id"] == 66
    assert f"id {api_payload['city_id']}" in sandbox_res.text
    rendered_positions = [sandbox_res.text.index(entity["href"]) for entity in api_payload["entities"]]
    assert rendered_positions == sorted(rendered_positions)
    for entity in api_payload["entities"]:
        assert entity["name"] in sandbox_res.text
        assert entity["href"] in sandbox_res.text
        assert f'value="{entity["external_id"]}"' in sandbox_res.text
    assert session.added == []


def test_sandbox_renders_ten_city_choices_and_supports_comma_lines_kinds_and_limit(monkeypatch):
    client = _make_client(monkeypatch)
    fake_vk = FakeClient(
        cities=KIROV_10,
        users=[{"id": 7, "name": "Иван", "screen_name": "ivan"}],
        groups=[
            {"id": 101, "name": "Дизайн 1", "screen_name": "d1"},
            {"id": 102, "name": "Дизайн 2", "screen_name": "d2"},
            {"id": 103, "name": "Дизайн 3", "screen_name": "d3"},
        ],
    )
    _patch_vk_env(monkeypatch, fake_vk)

    ambiguous = client.get(
        "/web/tasks/discovery/sandbox?queries=дизайн+интерьера&city=Киров&kinds=community&kinds=person&run=1"
    )
    assert ambiguous.status_code == 200
    assert "Найдено несколько городов (10)" in ambiguous.text
    for item in KIROV_10:
        assert f"id {item['id']}" in ambiguous.text
    assert "data-sandbox-handoff" not in ambiguous.text

    # Comma + newline phrases, community-only toggle, limit=2, resolved city_id=66.
    fake_vk.calls.clear()
    resolved = client.get(
        "/web/tasks/discovery/sandbox?queries=дизайн+интерьера,+ремонт%0Aмебель&city=Киров&city_id=66"
        "&kinds=community&limit=2&run=1"
    )
    assert resolved.status_code == 200
    assert "Выбранный город: <strong>id 66</strong>" in resolved.text
    assert "Дизайн 1" in resolved.text and "Дизайн 2" in resolved.text
    assert "Дизайн 3" not in resolved.text
    assert "Иван" not in resolved.text
    group_calls = [call for call in fake_vk.calls if call[0] == "groups"]
    assert [call[1] for call in group_calls] == ["дизайн интерьера", "ремонт", "мебель"]
    assert all(call[2] == 66 and call[3] == 2 for call in group_calls)
    assert not any(call[0] == "users" for call in fake_vk.calls)


@pytest.mark.parametrize(
    ("code", "hint", "expects_settings"),
    [
        ("api_5", "токен недействителен", True),
        ("api_6", "слишком много запросов в секунду", False),
        ("population_auth_required", "нужен личный токен платформы, чтобы искать", True),
    ],
)
def test_sandbox_renders_refusal_code_and_hint_without_empty_list(monkeypatch, code, hint, expects_settings):
    client = _make_client(monkeypatch)
    monkeypatch.setattr(task_editor, "sandbox_vk_sources", AsyncMock(return_value=[]))

    async def fail_discovery(*_args, **_kwargs):
        raise population.PopulationError(code, hint=hint)

    monkeypatch.setattr(task_editor, "editor_discovery", fail_discovery)
    res = client.get("/web/tasks/discovery/sandbox?queries=дизайн&city=Киров&city_id=66&run=1")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    assert "data-sandbox-refusal" in res.text
    assert code in res.text
    assert hint in res.text
    assert "data-sandbox-empty" not in res.text
    assert "Совпадений не найдено" not in res.text
    if expects_settings:
        assert "/web/settings?tab=connections" in res.text


def test_sandbox_refuses_empty_kinds_when_submitted(monkeypatch):
    client = _make_client(monkeypatch)
    fake_vk = FakeClient(cities=[], users=[], groups=[])
    _patch_vk_env(monkeypatch, fake_vk)

    res = client.get("/web/tasks/discovery/sandbox?queries=дизайн&run=1")
    assert res.status_code == 200
    assert "data-sandbox-refusal" in res.text
    assert "population_search_unsupported" in res.text
    assert "data-sandbox-empty" not in res.text
    assert "поддерживается" in task_surface._editor_error(ValueError("population_search_unsupported"))
    auth_message = task_surface._editor_error(ValueError("population_auth_required"))
    assert "личный аккаунт VK" in auth_message and "Подключите" in auth_message
    assert task_surface._editor_error_step(ValueError("population_auth_required"), {}) == "sources"


@pytest.mark.asyncio
async def test_sandbox_handoff_populates_canonical_task_new_entry_and_builds_social_plan(monkeypatch):
    client = _make_client(monkeypatch, perms={"plannertask", "source"})
    monkeypatch.setattr(
        task_surface,
        "has_permission",
        FakePermission({("plannertask", ActionType.CREATE), ("plannertask", ActionType.VIEW), "plannertask", "source"}),
    )
    own_sources = [
        {
            "id": 12,
            "external_id": "-101",
            "query_anchor": False,
            "name": "Студия Киров",
            "platform": "vk",
            "capability": "social.vk.wall",
            "pin": {"selection": {"mode": "user", "credential_id": 27}},
        }
    ]
    monkeypatch.setattr(
        task_editor,
        "editor_options",
        AsyncMock(
            return_value={
                "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
                "connections": [],
                "sources": own_sources,
                "scenarios": [],
                "can_create_scenario": False,
                "can_digest": False,
            }
        ),
    )

    from app.services.workspace import task_hub

    monkeypatch.setattr(task_hub, "members", AsyncMock(return_value=[]))

    res = client.get(
        "/web/tasks/new?task_type=social&platform=vk&queries=дизайн+интерьера%0Aремонт"
        "&queries_match=all&city=Киров&city_id=66&search_everywhere=yes&candidates=-101&candidates=7"
    )
    assert res.status_code == 200
    assert 'action="/web/tasks/new"' in res.text
    assert 'name="task_type" value="social" checked' in res.text
    # The wizard now allows multiple platforms. Only VK is selected for this handoff.
    platforms = re.findall(r'name="platforms" value="([^"]+)" checked', res.text)
    assert platforms == ["vk"]
    assert "дизайн интерьера\nремонт" in res.text
    assert 'data-popover-option="all" aria-selected="true"' in res.text
    assert 'name="city" maxlength="120" value="Киров"' in res.text
    assert 'name="city_id" value="66"' in res.text
    assert 'name="source_ids" value="12" checked' in res.text
    assert re.search(r'<textarea[^>]*name="usernames"[^>]*>id7</textarea>', res.text)
    assert "Проверьте новые источники перед сохранением задачи — id7" in res.text
    assert 'name="search_everywhere"' not in res.text
    assert 'name="source_types" value="search"' not in res.text
    assert "assist=1" not in res.text

    # A stale expansion flag or city must not expand a concrete selection.
    fake_vk = FakeClient(cities=KIROV_10, users=[], groups=[])
    session = _patch_vk_env(monkeypatch, fake_vk, own_sources=own_sources)
    produced = FormData(
        [
            ("task_type", "social"),
            ("platforms", platforms[0]),
            ("source_ids", "12"),
            ("usernames", ""),
            ("queries", "дизайн интерьера\nремонт"),
            ("queries_match", "all"),
            ("city", "Киров"),
            ("city_id", "66"),
            ("search_everywhere", "yes"),
            ("schedule_type", "once"),
            ("digest", "no"),
        ]
    )
    plan, selected = await task_editor.social_plan(session, (1, 8, "owner"), produced)
    assert selected == own_sources
    discovery = plan["steps"][0]["parameters"]["collection"]["discovery"]
    assert not discovery["queries"] and "city" not in discovery
    collection = plan["steps"][0]["parameters"]["collection"]
    assert collection["queries"] == ["дизайн интерьера", "ремонт"] and collection["queries_match"] == "all"


def test_sandbox_links_present_in_sources_and_omitted_from_wizard():
    auto_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
    sources_tpl = (ROOT / "app/web/templates/web/sources.html").read_text(encoding="utf-8")
    panel_tpl = (ROOT / "app/web/templates/web/_sources_connect_panel.html").read_text(encoding="utf-8")
    sandbox_tpl = (ROOT / "app/web/templates/web/task_discovery_sandbox.html").read_text(encoding="utf-8")
    dialog_tpl = (ROOT / "app/web/templates/web/_task_editor_dialog.html").read_text(encoding="utf-8")
    assert "/web/tasks/discovery/sandbox" not in auto_tpl
    assert "social.city_picker(values)" in auto_tpl
    assert "/web/tasks/vk-cities" in (ROOT / "app/web/templates/web/_social_fields.html").read_text(encoding="utf-8")
    assert "/web/tasks/discovery/sandbox" in panel_tpl
    assert "data-unified-task-editor" in panel_tpl
    assert 'data-unified-task-editor-variant="centered"' in panel_tpl
    assert "data-dialog-loader" in dialog_tpl
    assert "/web/tasks/discovery/sandbox" in sources_tpl and "data-source-sandbox-toggle" in sources_tpl
    assert "social.city_picker(" in sandbox_tpl
    assert "<select" not in sandbox_tpl
    assert "choice_check()" in sandbox_tpl
    assert "_task_editor_dialog.html" in sources_tpl
    assert "task-editor-dialog.js" in sources_tpl
    assert "task-editor.css" in sources_tpl
    assert "/web/scenarios" not in sources_tpl
    assert "← К задачам" not in sandbox_tpl
    assert 'name="embedded"' in sandbox_tpl and "data-embedded-field" in sandbox_tpl
    assert 'target="_top" data-sandbox-handoff' in sandbox_tpl
