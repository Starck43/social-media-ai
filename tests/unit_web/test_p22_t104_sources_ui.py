"""P22-T104: Source catalog & detail UI polish, actions menu, dependent settings, desktop sidebar."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from tests.unit_web.test_p22_t48_source_management import (
    ROOT,
    TEMPLATES,
    _detail_context,
    _source,
    _table_context,
)

__source_only__ = True

_CACHED_WEB_SOURCES = None

_SOURCE_TYPE_DEFS: tuple[tuple[str, str], ...] = (
    ("user", "Пользователь"),
    ("group", "Группа"),
    ("channel", "Канал"),
    ("chat", "Чат"),
    ("page", "Страница"),
    ("public", "Публичная страница"),
    ("event", "Мероприятие"),
    ("market", "Магазин"),
    ("album", "Альбом"),
    ("search", "Глобальный поиск"),
    ("supergroup", "Супергруппа"),
    ("bot", "Бот"),
    ("broadcast", "Рассылка"),
    ("drive_folder", "Папка облачного диска"),
)


class _StubSourceTypeValue:
    def __init__(self, db_value: str, display_name: str) -> None:
        self.db_value = db_value
        self.display_name = display_name

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _StubSourceTypeValue) and self.db_value == other.db_value

    def __hash__(self) -> int:
        return hash(self.db_value)


class _StubSourceTypeMeta(type):
    def __iter__(cls):
        return iter(cls._members.values())


class _StubSourceType(metaclass=_StubSourceTypeMeta):
    _members = {db_val: _StubSourceTypeValue(db_val, label) for db_val, label in _SOURCE_TYPE_DEFS}

    @classmethod
    def get_by_value(cls, value: str):
        return cls._members.get(value)


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    env.filters.update(human_dt=str, ui_label=str)
    env.globals.update(static_v=lambda path: "/static/" + path, url_for=lambda endpoint, path: "/static/" + path)
    return env


def _load_web_sources_module():
    """Load the real app/web/sources.py module for executable route handler tests.

    Uses the real ``app.web.sources`` import whenever runtime dependencies are
    installed; falls back to loading the exact source file via importlib with
    minimal boundary stubs in stripped no-DB environments.
    """
    global _CACHED_WEB_SOURCES
    if _CACHED_WEB_SOURCES is not None:
        return _CACHED_WEB_SOURCES

    try:
        from app.web import sources as web_sources

        _CACHED_WEB_SOURCES = web_sources
        return web_sources
    except ModuleNotFoundError:
        pass

    pkg_name = "_p22_t104_web_pkg"
    stub_modules: dict[str, types.ModuleType] = {}

    def _register(name: str, **attrs) -> types.ModuleType:
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        stub_modules[name] = mod
        return mod

    pkg = _register(pkg_name)
    pkg.__path__ = [str(ROOT / "app/web")]

    _register(
        f"{pkg_name}.deps",
        action_tenant_id=lambda _request, tid=None: tid,
        add_flash=lambda *_a, **_kw: None,
        ensure_csrf=lambda *_a, **_kw: True,
        guard_web=lambda *_a, **_kw: None,
        human_datetime=str,
        perms_can=lambda *_a, **_kw: True,
        render=lambda *_a, **_kw: None,
        safe_next=lambda val="": val if val.startswith("/") and not val.startswith("//") else "",
        tenant_filter_context=AsyncMock(return_value=(None, [])),
    )

    if "sqlalchemy" not in sys.modules:
        _register("sqlalchemy", func=NS(count=lambda x: x, coalesce=lambda a, b: a, sum=lambda x: x))

    boundary_names = [
        ("app", {}),
        ("app.models", {}),
        ("app.models.collection", {}),
        ("app.models.collection.collected_item", {"CollectedItem": NS(objects=NS())}),
        ("app.models.collection.source", {"Source": NS(objects=NS())}),
        ("app.services", {}),
        ("app.services.social", {}),
        (
            "app.services.social.connections",
            {
                "source_connection_status": AsyncMock(return_value=None),
                "source_connection_statuses": AsyncMock(return_value={}),
            },
        ),
        ("app.services.social.owner", {"resolve_source_owner": AsyncMock(return_value=None)}),
        ("app.services.social.vk_connections", {"without_vk_renewal": lambda: nullcontext()}),
        ("app.types", {"SourceType": _StubSourceType}),
    ]
    for mod_name, attrs in boundary_names:
        if mod_name not in sys.modules:
            _register(mod_name, **attrs)

    saved = {name: sys.modules.get(name) for name in stub_modules}
    sys.modules.update(stub_modules)
    try:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.sources", ROOT / "app/web/sources.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _CACHED_WEB_SOURCES = module
        return module
    finally:
        for name, prev in saved.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev
        sys.modules.pop(f"{pkg_name}.sources", None)


def _platform_row(pid: int, key: str, name: str):
    return NS(id=pid, name=name, platform_type=NS(db_value=key))


def _patch_lazy_app_boundaries(monkeypatch) -> None:
    """Provide no-DB tenant_scope / quota boundaries for direct handler execution."""
    try:
        import app.core.tenant_context as tenant_ctx

        monkeypatch.setattr(tenant_ctx, "tenant_scope", lambda *_a, **_kw: nullcontext())
    except ModuleNotFoundError:
        for pkg in ("app", "app.core"):
            if pkg not in sys.modules:
                m = types.ModuleType(pkg)
                m.__path__ = []
                monkeypatch.setitem(sys.modules, pkg, m)
        tc = types.ModuleType("app.core.tenant_context")
        tc.tenant_scope = lambda *_a, **_kw: nullcontext()
        monkeypatch.setitem(sys.modules, "app.core.tenant_context", tc)

    try:
        import app.models.managers.tenant_manager as tenant_mgr
        import app.services.tenancy.limits as limits_mod

        monkeypatch.setattr(tenant_mgr.tenants, "get", AsyncMock(return_value=None))
        monkeypatch.setattr(limits_mod, "check_source_limit", AsyncMock(return_value=None))
    except ModuleNotFoundError:
        for pkg in ("app", "app.models", "app.models.managers", "app.services", "app.services.tenancy"):
            if pkg not in sys.modules:
                m = types.ModuleType(pkg)
                m.__path__ = []
                monkeypatch.setitem(sys.modules, pkg, m)
        tm = types.ModuleType("app.models.managers.tenant_manager")
        tm.tenants = NS(get=AsyncMock(return_value=None))
        monkeypatch.setitem(sys.modules, "app.models.managers.tenant_manager", tm)
        lim = types.ModuleType("app.services.tenancy.limits")
        lim.check_source_limit = AsyncMock(return_value=None)
        monkeypatch.setitem(sys.modules, "app.services.tenancy.limits", lim)


def _setup_sources_handlers(monkeypatch, *, existing_source=None):
    """Wire real app/web/sources.py handlers with mocked DB/request boundaries."""
    web_sources = _load_web_sources_module()
    _patch_lazy_app_boundaries(monkeypatch)

    platforms = {
        "vk": _platform_row(1, "vk", "ВКонтакте"),
        "telegram": _platform_row(2, "telegram", "Telegram"),
        "max": _platform_row(3, "max", "MAX"),
        "yandex_disk": _platform_row(4, "yandex_disk", "Яндекс.Диск"),
    }

    async def _resolve_platform(key: str):
        return platforms.get(key)

    async def _objects_get(**kwargs):
        if "id" in kwargs and existing_source is not None and kwargs["id"] == existing_source.id:
            return existing_source
        return None

    manager = NS(
        get=AsyncMock(side_effect=_objects_get),
        create=AsyncMock(),
        update_by_id=AsyncMock(),
    )
    flashes: list[tuple[str, str]] = []

    monkeypatch.setattr(web_sources, "Source", NS(objects=manager))
    monkeypatch.setattr(web_sources, "_resolve_platform", _resolve_platform)
    monkeypatch.setattr(web_sources, "_workspace_members", AsyncMock(return_value=[NS(id=4, username="Иван")]))
    monkeypatch.setattr(web_sources, "ensure_csrf", Mock(return_value=True))
    monkeypatch.setattr(web_sources, "action_tenant_id", Mock(return_value=7))
    monkeypatch.setattr(web_sources, "guard_web", Mock(return_value=None))
    monkeypatch.setattr(web_sources, "add_flash", lambda _req, kind, msg: flashes.append((kind, msg)))
    return web_sources, platforms, manager, flashes


def test_req1_filter_pill_active_specificity_in_ui_css() -> None:
    css = (ROOT / "app/static/css/ui.css").read_text(encoding="utf-8")
    assert '.ui-shell button.ui-pill-btn[aria-pressed="true"]' in css
    assert ".ui-shell button.ui-pill-btn.is-active" in css
    assert ".ui-shell button.ui-pill-btn:hover" in css


def test_req2_req3_req4_req5_catalog_transparent_actions_menu_no_checked_col_and_consistent_modal() -> None:
    source = _source(3145, "Официальный канал")
    html = _env().get_template("web/sources.html").render(**_table_context(sources=[source]))

    # Req 2: "Сбор данных" table wrap has transparent modifier
    assert "sources-table-wrap--transparent" in html
    sd_css = (ROOT / "app/static/css/sources-dialog.css").read_text(encoding="utf-8")
    assert ".sources-table-wrap--transparent" in sd_css and "background: transparent;" in sd_css

    # Req 3: Row actions grouped inside "Действия" popover menu matching /web/scenarios
    assert "data-source-actions-menu" in html
    assert 'aria-haspopup="menu"' in html
    assert 'id="src-act-3145-popover"' in html
    assert 'role="menu"' in html
    assert html.count('role="menuitem"') >= 3
    assert "<span>Действия</span>" in html
    assert "<span>Карточка источника</span>" in html
    assert "<span>Проверить источник</span>" in html
    assert "<span>Удалить источник</span>" in html

    # Req 4: "Проверен" column is absent from table, while detail card retains last check
    assert ">Проверен<" not in html

    # Req 5: Both title link and "Карточка источника" button open the exact same modal URL
    dialog_url = 'data-source-dialog-url="/web/sources/3145/dialog"'
    assert html.count(dialog_url) == 2
    assert 'href="/web/sources/3145"' in html


@pytest.mark.parametrize("dialog_view", [False, True])
def test_req6_req8_req9_shared_detail_template_paused_tasks_link_header_toggle_and_sidebar(
    dialog_view: bool,
) -> None:
    source = _source(3145, "Паблик новостей")
    paused_task = NS(
        id=11,
        name="Ежедневный сбор",
        is_active=False,
        effective_active=False,
        cron_label="09:00",
        next_run_label="пауза",
    )
    ctx = _detail_context(
        source,
        dialog_view=dialog_view,
        is_ready=False,
        readiness_hint="Все задачи по этому источнику на паузе.",
        schedules=[paused_task],
        can_view_tasks=True,
    )
    ctx.update(
        section="sources",
        user=NS(username="Мария", has_admin_access=lambda: False),
        request=NS(query_params={}),
        members=[NS(id=3, username="Мария")],
        modes=[("pull", "API платформы"), ("push", "Бот-API (Telegram)"), ("user", "Личный аккаунт")],
        mode_labels={"pull": "API платформы", "push": "Бот-API", "user": "Личный аккаунт"},
    )
    template_name = "web/_source_detail_body.html" if dialog_view else "web/source_detail.html"
    html = _env().get_template(template_name).render(**ctx)

    # Req 6: single reused template, "К задачам" visible in paused notice on BOTH page and modal, no "Настройки" button
    assert 'href="#source-settings"' not in html
    assert "Все задачи по этому источнику на паузе." in html
    assert 'href="/web/tasks"' in html
    assert "К задачам" in html
    assert 'data-source-title="Паблик новостей"' in html

    # Req 7: transparent settings panel & serialized dependent field rules
    assert 'class="source-settings-panel"' in html
    assert "data-source-settings-form" in html
    assert "data-source-field-rules=" in html
    assert 'name="token_owner"' not in html and 'name="mode"' not in html

    # Req 8: toggle renamed "Активен" and placed inside header row alongside "Настройки источника"
    assert "Источник активен" not in html
    header = html.split('class="source-settings-header"', 1)[1].split("</div>", 1)[0]
    assert "Настройки источника" in header
    assert 'name="is_active"' in header
    assert ">Активен<" in header

    # Req 9: sidebar contains "Сбор и доступ" and "Связанные с источником задачи"
    assert 'class="source-workspace-grid"' in html
    sidebar = html.split('<aside class="source-detail-sidebar"', 1)[1].split("</aside>", 1)[0]
    assert "Сбор и доступ" in sidebar
    assert "Связанные с источником задачи" in sidebar


def test_req6_standalone_page_reuses_shared_partial_without_duplication() -> None:
    source_detail_tpl = (TEMPLATES / "web/source_detail.html").read_text(encoding="utf-8")
    assert '{% include "web/_source_detail_body.html" %}' in source_detail_tpl
    assert "Настройки</a>" not in source_detail_tpl
    shell_js = (ROOT / "app/static/js/shell.js").read_text(encoding="utf-8")
    assert "initSourceSettingsForms" in shell_js
    assert "syncPopoverAllowed(typeField, rule.source_types, preserveType)" in shell_js
    assert "syncAll();" in shell_js
    assert "initialMode = form.dataset.initialMode" not in shell_js


def test_req7_dependent_field_rules_exclude_telegram_bot_api_for_vk() -> None:
    web_sources = _load_web_sources_module()
    assert "push" not in web_sources.allowed_modes_for_platform("vk")
    assert "push" not in web_sources.allowed_modes_for_platform("max")
    assert "push" in web_sources.allowed_modes_for_platform("telegram")

    vk_types = web_sources.allowed_source_types_for_platform("vk")
    tg_types = web_sources.allowed_source_types_for_platform("telegram")
    assert "group" in vk_types and "public" in vk_types and "channel" not in vk_types and "supergroup" not in vk_types
    assert "channel" in tg_types and "supergroup" in tg_types and "public" not in tg_types

    platforms = [
        _platform_row(1, "vk", "ВКонтакте"),
        _platform_row(2, "telegram", "Telegram"),
        _platform_row(3, "max", "MAX"),
    ]
    source_types = [
        web_sources.SourceType.get_by_value(v)
        for v in ("user", "group", "public", "channel", "supergroup", "chat", "drive_folder")
    ]
    modes = [("pull", "API"), ("push", "Бот-API"), ("user", "Личный")]
    rules = web_sources.build_source_field_rules(platforms, source_types, modes)

    encoded = json.loads(json.dumps(rules))
    assert encoded["platforms"]["vk"]["modes"] == ["pull", "user"]
    assert encoded["platforms"]["telegram"]["modes"] == ["pull", "push", "user"]
    assert encoded["platforms"]["max"]["modes"] == ["pull", "user"]
    assert "channel" not in encoded["platforms"]["vk"]["source_types"]
    assert "public" not in encoded["platforms"]["telegram"]["source_types"]
    assert encoded["push_modes"] == ["push"]


@pytest.mark.asyncio
async def test_req7_source_edit_fails_closed_when_platform_changes_without_mode(monkeypatch) -> None:
    """Switching Telegram (push) -> VK without posting mode must fail closed, not persist vk+push."""
    web_sources = _load_web_sources_module()
    tg = _platform_row(2, "telegram", "Telegram")
    existing = NS(
        id=3145,
        tenant_id=7,
        name="TG Channel",
        platform=tg,
        platform_id=tg.id,
        external_id="@tg_chan",
        source_type=web_sources.SourceType.get_by_value("group"),
        is_active=True,
        params={"mode": "push"},
    )
    web_sources, _platforms, manager, flashes = _setup_sources_handlers(monkeypatch, existing_source=existing)
    request = NS(form=AsyncMock(return_value={"platform": "vk", "source_type": "group"}))

    resp = await web_sources.source_edit(
        request,
        3145,
        name="TG Channel",
        platform="vk",
        external_id="@tg_chan",
        source_type="group",
        is_active="on",
        mode="",
        token_owner="",
        token="csrf",
        tenant_id=7,
        dialog_view="",
    )

    assert resp.status_code == 302
    assert resp.headers["location"] == "/sources/3145"
    manager.update_by_id.assert_not_awaited()
    assert flashes and flashes[-1][0] == "error"
    assert "Бот-API" in flashes[-1][1] and "ВКонтакте" in flashes[-1][1]


@pytest.mark.asyncio
async def test_req7_source_edit_fails_closed_when_platform_changes_without_source_type(monkeypatch) -> None:
    """Switching Telegram (channel) -> VK without posting source_type must fail closed."""
    web_sources = _load_web_sources_module()
    tg = _platform_row(2, "telegram", "Telegram")
    existing = NS(
        id=3145,
        tenant_id=7,
        name="TG Channel",
        platform=tg,
        platform_id=tg.id,
        external_id="@tg_chan",
        source_type=web_sources.SourceType.get_by_value("channel"),
        is_active=True,
        params={"mode": "pull"},
    )
    web_sources, _platforms, manager, flashes = _setup_sources_handlers(monkeypatch, existing_source=existing)
    request = NS(form=AsyncMock(return_value={"platform": "vk", "mode": "pull"}))

    resp = await web_sources.source_edit(
        request,
        3145,
        name="TG Channel",
        platform="vk",
        external_id="@tg_chan",
        source_type="",
        is_active="on",
        mode="pull",
        token_owner="",
        token="csrf",
        tenant_id=7,
        dialog_view="",
    )

    assert resp.status_code == 302
    manager.update_by_id.assert_not_awaited()
    assert flashes and flashes[-1][0] == "error"
    assert "ВКонтакте" in flashes[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("posted_mode", "posted_source_type", "expected_fragment"),
    [
        ("push", "group", "Бот-API"),
        ("pull", "broadcast", "ВКонтакте"),
        ("bogus", "group", "Неизвестный режим сбора"),
    ],
)
async def test_req7_source_edit_rejects_incompatible_changes_on_same_platform(
    monkeypatch, posted_mode: str, posted_source_type: str, expected_fragment: str
) -> None:
    web_sources = _load_web_sources_module()
    vk = _platform_row(1, "vk", "ВКонтакте")
    existing = NS(
        id=3145,
        tenant_id=7,
        name="VK Group",
        platform=vk,
        platform_id=vk.id,
        external_id="-12345",
        source_type=web_sources.SourceType.get_by_value("group"),
        is_active=True,
        params={"mode": "pull"},
    )
    web_sources, _platforms, manager, flashes = _setup_sources_handlers(monkeypatch, existing_source=existing)
    request = NS(
        form=AsyncMock(return_value={"platform": "vk", "source_type": posted_source_type, "mode": posted_mode})
    )

    resp = await web_sources.source_edit(
        request,
        3145,
        name="VK Group",
        platform="vk",
        external_id="-12345",
        source_type=posted_source_type,
        is_active="on",
        mode=posted_mode,
        token_owner="",
        token="csrf",
        tenant_id=7,
        dialog_view="",
    )

    assert resp.status_code == 302
    manager.update_by_id.assert_not_awaited()
    assert flashes and flashes[-1][0] == "error"
    assert expected_fragment in flashes[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("posted_platform", "posted_source_type", "posted_mode"),
    [
        # Full-form submit where legacy vk + channel + push values are unchanged
        ("vk", "channel", "push"),
        # Quick edit omitting platform, source_type, and mode
        ("", "", ""),
    ],
)
async def test_req7_source_edit_is_legacy_safe_for_unchanged_vk_push_and_type(
    monkeypatch, posted_platform: str, posted_source_type: str, posted_mode: str
) -> None:
    """Editing unrelated fields on a legacy vk+push source must succeed and preserve legacy values."""
    web_sources = _load_web_sources_module()
    vk = _platform_row(1, "vk", "ВКонтакте")
    existing = NS(
        id=3145,
        tenant_id=7,
        name="Legacy VK",
        platform=vk,
        platform_id=vk.id,
        external_id="-999",
        source_type=web_sources.SourceType.get_by_value("channel"),
        is_active=True,
        params={"mode": "push", "keep_key": "yes"},
    )
    web_sources, _platforms, manager, flashes = _setup_sources_handlers(monkeypatch, existing_source=existing)
    request = NS(form=AsyncMock(return_value={"name": "Legacy VK Renamed"}))

    resp = await web_sources.source_edit(
        request,
        3145,
        name="Legacy VK Renamed",
        platform=posted_platform,
        external_id="-999",
        source_type=posted_source_type,
        is_active="",
        mode=posted_mode,
        token_owner="",
        token="csrf",
        tenant_id=7,
        dialog_view="",
    )

    assert resp.status_code == 302
    assert resp.headers["location"] == "/sources/3145"
    manager.update_by_id.assert_awaited_once()
    kwargs = manager.update_by_id.await_args.kwargs
    assert kwargs["name"] == "Legacy VK Renamed"
    assert kwargs["is_active"] is False
    assert kwargs["params"]["mode"] == "push"
    assert kwargs["params"]["keep_key"] == "yes"
    assert flashes and flashes[-1] == ("success", "Источник обновлён")


@pytest.mark.asyncio
async def test_req7_source_edit_allows_valid_migration_and_blocks_legacy_platform_switch_without_mode_fix(
    monkeypatch,
) -> None:
    web_sources = _load_web_sources_module()
    vk = _platform_row(1, "vk", "ВКонтакте")
    tg = _platform_row(2, "telegram", "Telegram")

    # 1) Legacy vk+push changing platform to MAX without fixing mode must fail closed
    legacy_vk = NS(
        id=3145,
        tenant_id=7,
        name="Legacy VK",
        platform=vk,
        platform_id=vk.id,
        external_id="-999",
        source_type=web_sources.SourceType.get_by_value("group"),
        is_active=True,
        params={"mode": "push"},
    )
    web_sources, _platforms, manager, flashes = _setup_sources_handlers(monkeypatch, existing_source=legacy_vk)
    request = NS(form=AsyncMock(return_value={"platform": "max"}))
    resp = await web_sources.source_edit(
        request,
        3145,
        name="Legacy VK",
        platform="max",
        external_id="-999",
        source_type="group",
        is_active="on",
        mode="",
        token_owner="",
        token="csrf",
        tenant_id=7,
        dialog_view="",
    )
    assert resp.status_code == 302
    manager.update_by_id.assert_not_awaited()
    assert flashes and flashes[-1][0] == "error"

    # 2) Valid cross-platform edit (telegram+channel+push -> vk+group+pull) in dialog succeeds
    tg_source = NS(
        id=3146,
        tenant_id=7,
        name="TG Source",
        platform=tg,
        platform_id=tg.id,
        external_id="@tg_src",
        source_type=web_sources.SourceType.get_by_value("channel"),
        is_active=True,
        params={"mode": "push"},
    )
    web_sources, platforms, manager2, flashes2 = _setup_sources_handlers(monkeypatch, existing_source=tg_source)
    request2 = NS(form=AsyncMock(return_value={"platform": "vk", "source_type": "group", "mode": "pull"}))
    resp2 = await web_sources.source_edit(
        request2,
        3146,
        name="Migrated VK",
        platform="vk",
        external_id="-777",
        source_type="group",
        is_active="on",
        mode="pull",
        token_owner="",
        token="csrf",
        tenant_id=7,
        dialog_view="1",
    )
    assert resp2.status_code == 302
    assert resp2.headers["location"] == "/sources/3146/dialog"
    manager2.update_by_id.assert_awaited_once()
    kwargs2 = manager2.update_by_id.await_args.kwargs
    assert kwargs2["platform_id"] == platforms["vk"].id
    assert kwargs2["source_type"].db_value == "group"
    assert kwargs2["params"]["mode"] == "pull"
    assert flashes2 and flashes2[-1] == ("success", "Источник обновлён")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "source_type", "mode", "expected_fragment"),
    [
        ("vk", "group", "push", "Бот-API"),
        ("vk", "broadcast", "pull", "ВКонтакте"),
        ("vk", "channel", "pull", "ВКонтакте"),
        ("max", "channel", "push", "Бот-API"),
        ("telegram", "public", "pull", "Telegram"),
    ],
)
async def test_req7_source_add_rejects_incompatible_platform_type_and_mode(
    monkeypatch, platform: str, source_type: str, mode: str, expected_fragment: str
) -> None:
    """source_add must apply the same platform/mode/type compatibility matrix fail-closed."""
    web_sources, _platforms, manager, flashes = _setup_sources_handlers(monkeypatch)
    request = NS(state=NS(web_user=NS(id=4)))

    resp = await web_sources.source_add(
        request,
        name="Bad Source",
        platform=platform,
        external_id="ext-bad",
        source_type=source_type,
        mode=mode,
        token_owner="",
        token="csrf",
        tenant_id=7,
        next="",
    )

    assert resp.status_code == 302
    assert resp.headers["location"] == "/sources"
    manager.create.assert_not_awaited()
    assert flashes and flashes[-1][0] == "error"
    assert expected_fragment in flashes[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "source_type", "mode"),
    [
        ("vk", "group", "pull"),
        ("vk", "user", "user"),
        ("telegram", "broadcast", "push"),
        ("max", "channel", "pull"),
    ],
)
async def test_req7_source_add_allows_compatible_platform_type_and_mode(
    monkeypatch, platform: str, source_type: str, mode: str
) -> None:
    web_sources, platforms, manager, flashes = _setup_sources_handlers(monkeypatch)
    request = NS(state=NS(web_user=NS(id=4)))

    resp = await web_sources.source_add(
        request,
        name="Valid Source",
        platform=platform,
        external_id="ext-ok",
        source_type=source_type,
        mode=mode,
        token_owner="",
        token="csrf",
        tenant_id=7,
        next="",
    )

    assert resp.status_code == 302
    assert resp.headers["location"] == "/sources"
    manager.create.assert_awaited_once()
    kwargs = manager.create.await_args.kwargs
    assert kwargs["platform_id"] == platforms[platform].id
    assert kwargs["source_type"].db_value == source_type
    assert kwargs["params"]["mode"] == ("auto" if platform == "vk" and mode == "pull" else mode)
    assert flashes and flashes[-1][0] == "success"


def test_req7_and_req9_source_detail_css_rules() -> None:
    css = (ROOT / "app/static/css/source-detail.css").read_text(encoding="utf-8")
    assert ".sources-detail .source-settings-panel" in css
    assert "background: transparent;" in css
    assert ".sources-detail--page .source-detail-sidebar" in css
    assert "border-inline-start: 1px solid var(--color-border);" in css
    assert "@media (min-width: 64rem)" in css
    assert ".sources-detail [data-popover-option][disabled]" in css


@pytest.mark.asyncio
async def test_source_edit_blocks_owner_reassignment_and_preserves_alias(monkeypatch):
    module = _load_web_sources_module()
    source = NS(
        id=12,
        tenant_id=7,
        name="Channel",
        platform=_platform_row(2, "telegram", "Telegram"),
        platform_id=2,
        external_id="ch",
        source_type=module.SourceType.get_by_value("channel"),
        is_active=True,
        params={"mode": "api", "token_owner": 4},
    )
    web, _, manager, flashes = _setup_sources_handlers(monkeypatch, existing_source=source)
    kwargs = dict(
        name="Channel",
        platform="telegram",
        external_id="ch",
        source_type="channel",
        is_active="on",
        mode="",
        token="csrf",
        tenant_id=7,
        dialog_view="",
        return_to="",
    )
    await web.source_edit(NS(form=AsyncMock(return_value={"token_owner": "5"})), 12, token_owner="5", **kwargs)
    manager.update_by_id.assert_not_awaited()
    assert flashes[-1][0] == "error"
    await web.source_edit(NS(form=AsyncMock(return_value={})), 12, token_owner="", **kwargs)
    assert manager.update_by_id.await_args.kwargs["params"] == source.params
