"""Isolated unit tests for P12-T02 workspace connectors, PlatformType & cloud drive mounting."""

from __future__ import annotations

import runpy
import secrets
import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from bs4 import BeautifulSoup

from tests.source_import_isolation import load_isolated_source

__source_only__ = True
SAMPLE_SECRET = secrets.token_hex(18)
ROOT = Path(__file__).resolve().parents[2]


def _load_platform_types():
    fake_config = types.ModuleType("app.core.config")
    fake_config.settings = NS(DB_SCHEMA="test_schema")
    db_enums = load_isolated_source(
        "_p12_t02_db_enums",
        ROOT / "app/utils/db_enums.py",
        {"app.core.config": fake_config},
    )
    return load_isolated_source(
        "_p12_t02_platform_types",
        ROOT / "app/types/enums/platform_types.py",
        {"app.utils.db_enums": db_enums},
    )


def _load_platform_config():
    return load_isolated_source(
        "_p12_t02_platform_config",
        ROOT / "app/services/social/platform_config.py",
    )


def _load_connections():
    platform_types = _load_platform_types()
    platform_config = _load_platform_config()
    fake_config = types.ModuleType("app.core.config")
    fake_config.settings = NS(VK_APP_ID="vk-app-test")
    return load_isolated_source(
        "_p12_t02_connections",
        ROOT / "app/services/social/connections.py",
        {
            "app.core.config": fake_config,
            "app.services.social.platform_config": platform_config,
            "app.types.enums.platform_types": platform_types,
        },
    )


def test_platform_type_and_source_type_drive_folder_expansion():
    mod = _load_platform_types()
    PlatformType = mod.PlatformType
    SourceType = mod.SourceType

    expected_platforms = {
        "vk": "ВКонтакте",
        "telegram": "Telegram",
        "email": "Почта IMAP/SMTP",
        "bitrix24": "Битрикс24 CRM",
        "onec": "1С:Предприятие OData",
        "yandex_disk": "Яндекс.Диск",
        "mailru_cloud": "Облако Mail.ru",
        "local_gateway": "Локальный шлюз",
        "max": "MAX",
    }
    assert {p.db_value: p.display_name for p in PlatformType} == expected_platforms
    for db_val in expected_platforms:
        member = PlatformType.get_by_value(db_val)
        assert member is not None
        assert member.emoji
        assert member.display_name in member.label

    drive_folder = SourceType.get_by_value("drive_folder")
    assert drive_folder is SourceType.DRIVE_FOLDER
    assert drive_folder.display_name == "Папка облачного диска"
    assert drive_folder.emoji == "📁"


def test_platform_config_bootstrap_covers_all_eight_platforms():
    platform_types = _load_platform_types()
    platform_config = _load_platform_config()

    for member in platform_types.PlatformType:
        params = platform_config.initial_platform_params(member)
        api_base = platform_config.require_config_param(params, "api_base_url")
        assert api_base.startswith("https://")
        assert params.get("auth_type")
        assert params.get("category") in {"social", "mail", "crm", "erp", "cloud_drive", "gateway"}
        assert params.get("data_boundary") in {"cloud", "company", "local_only"}
        assert "write_capabilities" not in params
        assert "rate_limit_per_hour" not in params

    # Catalog constants remain uniform across all eight platforms
    for read_only_kind in ("vk", "yandex_disk", "mailru_cloud", "local_gateway"):
        params = platform_config.catalog_platform_config(read_only_kind)
        assert params["data_boundary"] in {"cloud", "company", "local_only"}


def test_drive_folder_mounting_and_path_traversal_guards():
    connections = _load_connections()

    descriptor = connections.build_drive_folder_source_params(
        platform_type="yandex_disk",
        folder_path="disk:/Договоры 2026/Поставщики/",
        credential_id=42,
        tenant_id=7,
        allowed_extensions=["pdf", ".docx"],
    )
    assert descriptor == {
        "source_type": "drive_folder",
        "platform_type": "yandex_disk",
        "external_id": "disk:/Договоры 2026/Поставщики",
        "params": {
            "credential_id": 42,
            "tenant_id": 7,
            "sync_mode": "watch_folder",
            "allowed_extensions": [".pdf", ".docx"],
        },
    }

    for unsafe_path in ("", "   ", "disk:/../etc/passwd", "/srv/contracts/../../root", "disk:/a\b"):
        with pytest.raises(ValueError):
            connections.normalize_drive_folder_path(unsafe_path)

    with pytest.raises(ValueError, match="drive_folder_platform_unsupported"):
        connections.build_drive_folder_source_params(
            platform_type="vk",
            folder_path="disk:/Docs",
            credential_id=42,
            tenant_id=7,
        )


def test_workspace_connectors_tenant_scoping_and_secret_redaction():
    connections = _load_connections()

    credentials = [
        NS(
            id=11,
            platform="yandex_disk",
            kind="oauth_token",
            is_active=True,
            meta={
                "tenant_id": 7,
                "mounted_folders": ["disk:/Договоры 2026/Спецификации"],
                "watermark": "disk_rev=2026-11-01T12:00Z",
                "oauth_token": "secret-token-must-not-leak",
                "webdav_password": SAMPLE_SECRET,
            },
        ),
        NS(
            id=12,
            platform="bitrix24",
            kind="webhook_secret",
            is_active=True,
            meta={
                "tenant_id": 999,  # Belongs to another workspace
                "watermark": "foreign-workspace-watermark",
            },
        ),
    ]

    cards = connections.build_workspace_connectors(
        credentials=credentials,
        statuses={},
        tenant_id=7,
        username="sergey",
    )
    by_platform = {c["platform_type"]: c for c in cards}
    assert set(by_platform) == {
        "vk",
        "telegram",
        "max",
        "email",
        "bitrix24",
        "onec",
        "yandex_disk",
        "mailru_cloud",
        "local_gateway",
        "google_calendar",
        "yandex_calendar",
        "slack",
    }

    yd = by_platform["yandex_disk"]
    assert yd["health_status"] == "connected"
    assert yd["credential_owner"] == "sergey (текущее пространство)"
    assert yd["mounted_folders"] == ["disk:/Договоры 2026/Спецификации"]
    assert yd["watermark"] == "disk_rev=2026-11-01T12:00Z"
    assert "secret-token-must-not-leak" not in str(yd)
    assert SAMPLE_SECRET not in str(yd)

    # Bitrix24 credential for tenant 999 must not activate tenant 7 card
    bx = by_platform["bitrix24"]
    assert bx["health_status"] == "unconfigured"
    assert bx["watermark"] != "foreign-workspace-watermark"


def test_settings_template_renders_workspace_connectors_catalog():
    connections = _load_connections()
    fixtures = runpy.run_path(str(ROOT / "tests/shared/settings_layout_fixtures.py"))
    ctx = fixtures["context"]("connections")
    ctx["workspace_connection_write"] = True
    # One card per connector: the catalog facts ride along with the operator card
    # instead of rendering a second, read-only list. This is the shape
    # `settings_page` builds, so the template is exercised as it ships.
    details = {
        card["platform_type"]: card
        for card in connections.build_workspace_connectors(
            credentials=[
                NS(
                    id=21,
                    platform="yandex_disk",
                    kind="oauth_token",
                    is_active=True,
                    meta={"tenant_id": 7, "mounted_folders": ["disk:/Договоры 2026"]},
                )
            ],
            statuses={},
            tenant_id=7,
            username="sergey",
        )
    }
    ctx["connections"] = [
        dict(
            platform=spec.platform,
            title=spec.title,
            purpose=spec.purpose,
            is_oauth=spec.is_oauth,
            manual_hint=spec.manual_hint,
            status=(
                NS(
                    platform=spec.platform,
                    tone="ok",
                    state="connected",
                    label="Подключено",
                    detail="действует до 01.12.2026",
                    is_configured=True,
                    can_connect=True,
                )
                if spec.platform == "vk"
                else None
            ),
            manual_kinds=[("user_token", spec.title)] if spec.platform == "vk" else [],
            rows=[],
            details=details.get(spec.platform),
        )
        for spec in connections.CONNECTIONS
    ]

    env = fixtures["environment"]()
    html = env.get_template("web/settings.html").render(**ctx)
    assert 'data-p12-connectors="workspace-connectors"' in html
    assert "Битрикс24 CRM" in html
    assert "1С:Предприятие OData" not in html
    assert "Яндекс.Диск" in html
    assert "Облако Mail.ru" in html
    assert "Локальный диск" in html and 'data-source-connect="local_gateway"' in html
    assert "disk:/Договоры 2026" not in html
    for internal in ("PlatformType", "UserCredential.meta.tenant_id", "SourceType.DRIVE_FOLDER", "Технические детали"):
        assert internal not in html

    # All provider tiles use one dialog; technical facts are not embedded in a
    # second catalog, and action forms are fetched only for the selected tile.
    doc = BeautifulSoup(html, "html.parser")
    (grid,) = doc.select('[data-p12-connectors="workspace-connectors"]')
    (vk_tile,) = doc.select("#conn-ws-vk")
    assert doc.select_one("#conn-ws-onec .settings-connector-title").get_text(strip=True) == "1С"
    assert len(grid.select('button[data-source-connect][data-dialog-open="source-connect-dialog"]')) == len(
        ctx["connections"]
    )
    assert not grid.select(".settings-connector-body, form")
    assert SAMPLE_SECRET not in html

    vk = next(card for card in ctx["connections"] if card["platform"] == "vk")
    vk["rows"] = [NS(id=22, is_active=True, kind="user_token", label=SAMPLE_SECRET)]
    vk_result = env.get_template("web/_source_connect_card.html").render(
        **ctx, card=dict(vk, plan_allowed=True), source_connect="vk", service_state="connected", settings_dialog=True
    )
    assert vk_tile.select_one('[data-source-connect="vk"]')
    assert "/connections/vk/disconnect" in vk_result
    assert "/web/settings/credentials/22/disable" in vk_result
    assert SAMPLE_SECRET not in vk_result
    settings_css = (ROOT / "app/static/css/settings.css").read_text()
    assert ".settings-connectors-col" in settings_css
    assert ".settings-connector-toggle:focus-visible" in settings_css
    assert '"settings-connectors-col"' in (ROOT / "app/static/js/settings.js").read_text()


@pytest.mark.asyncio
async def test_settings_page_connections_tab_populates_workspace_connectors(monkeypatch):
    import ast
    import sys

    from starlette.responses import HTMLResponse, RedirectResponse

    import app.models
    from app.services.connections import provider_oauth
    from app.services.file_workspace import yandex_oauth
    from app.web import source_connect

    for key in ("yandex_mail", "mailru_mail", "slack", "yandex_calendar"):
        monkeypatch.setattr(provider_oauth, key + "_oauth_configured", lambda: True)
    monkeypatch.setattr(source_connect, "google_calendar_oauth_configured", lambda: True)
    monkeypatch.setattr(yandex_oauth, "oauth_configured", lambda: True)
    monkeypatch.setattr(yandex_oauth, "write_configured", lambda: False)
    connections = _load_connections()
    source_path = ROOT / "app/web/settings.py"
    tree = ast.parse(source_path.read_text())

    names = {"_personal_access", "_workspace_access", "_visible_tabs", "_visible_tab", "_tab_of", "settings_page"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for node in nodes:
        node.decorator_list = []

    self_service_kinds = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "SELF_SERVICE_KINDS":
            self_service_kinds = ast.literal_eval(node.value)

    # Business descriptors must not enable generic secret collection. Telegram
    # personal accounts now connect through their own page (P12-T14), so only the
    # VK user token remains a self-service kind here.
    assert set(self_service_kinds) == {"vk"}
    allowed_kinds = {kind for kinds in self_service_kinds.values() for kind, _ in kinds}
    for forbidden in ("bot_token", "app_id", "client_secret"):
        assert forbidden not in allowed_kinds

    class FakeVault:
        async def web_metadata_for_user(self, *, user_id):
            return [
                NS(
                    id=501,
                    platform="yandex_disk",
                    kind="oauth_token",
                    label="Yandex Docs",
                    is_active=True,
                    meta={"tenant_id": 7, "mounted_folders": ["disk:/Договоры 2026"]},
                )
            ]

    async def fake_statuses(uid):
        return [NS(platform="vk", state="connected", detail="VK OK", is_configured=True, tone="ok", label="Подключено")]

    vault_mod = types.ModuleType("app.models.managers.user_credential_manager")
    vault_mod.user_credentials = FakeVault()
    conn_mod = types.ModuleType("app.services.social.connections")
    conn_mod.CONNECTIONS = connections.CONNECTIONS
    conn_mod.connection_status = connections.connection_status
    conn_mod.connection_statuses = fake_statuses
    conn_mod.build_workspace_connectors = connections.build_workspace_connectors
    conn_mod.credential_matches_workspace = connections.credential_matches_workspace

    monkeypatch.setitem(sys.modules, "app.models.managers.user_credential_manager", vault_mod)
    monkeypatch.setitem(sys.modules, "app.services.social.connections", conn_mod)

    # Keep this catalog fixture independent of Gmail's live credential manager.
    gmail_mod = types.ModuleType("app.integrations.email.gmail_connection")
    gmail_mod.METHOD = "oauth2_metadata"
    gmail_mod.PROVIDER_ID = "gmail_api"
    gmail_mod.gmail_configured = lambda: True
    monkeypatch.setitem(sys.modules, "app.integrations.email.gmail_connection", gmail_mod)

    workspace_mod = types.ModuleType("app.models.managers.workspace_connection_manager")

    class Denied(PermissionError):
        pass

    requested_folder_projection = []

    class FakeConnections:
        async def list_for_actor(self, *, tenant_id, actor_id, include_yandex_folder=False):
            assert (tenant_id, actor_id) == (7, 101)
            requested_folder_projection.append(include_yandex_folder)
            row = {"id": 900, "provider_id": "yandex_disk", "state": "unverified", "is_active": True}
            if include_yandex_folder:
                row["working_folder"] = "disk:/Selected folder"
            return [row], True

    workspace_mod.ConnectionDenied = Denied
    workspace_mod.workspace_connections = FakeConnections()
    workspace_mod.yandex_service_revision = lambda ids: tuple(ids)
    monkeypatch.setitem(sys.modules, "app.models.managers.workspace_connection_manager", workspace_mod)

    ns = {
        "TABS": ("account", "connections", "models", "workspace", "team", "agent", "channels"),
        "MANAGER_TABS": frozenset({"agent", "channels"}),
        "BACK": "/settings",
        "HTMLResponse": HTMLResponse,
        "RedirectResponse": RedirectResponse,
        "SELF_SERVICE_KINDS": self_service_kinds,
        "_yandex_browse_csrf": lambda request: "cloud-setup-csrf",
        "render": lambda request, template, **ctx: NS(headers={}, context=ctx),
    }
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(
                    body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes],
                    type_ignores=[],
                )
            ),
            str(source_path),
            "exec",
        ),
        ns,
    )

    req = NS(
        query_params={"tab": "connections"},
        state=NS(
            tenant_id=7,
            tenant=NS(id=7, is_active=True, name="WS", timezone="UTC"),
            web_user=NS(id=101, username="sergey", is_active=True),
            memberships=[NS(tenant_id=7, user_id=101, channel="web", is_active=True)],
            web_perms=NS(can_manage_workspace=lambda tid: tid == 7, can=lambda model, action: False),
        ),
    )
    resp = await ns["settings_page"](req)
    assert resp.context["tab"] == "connections"
    assert resp.context["workspace_connection_rows"] == [
        {"id": 900, "provider_id": "yandex_disk", "state": "unverified", "is_active": True}
    ]
    mail_cards = [c for c in resp.context["connections"] if c["platform"] == "email"]
    assert len(mail_cards) == 4
    assert {c["card_key"] for c in mail_cards} == {
        "yandex_mail",
        "mailru_mail",
        "gmail",
        "custom_mail",
    }
    assert all(c["manual_kinds"] == () and [p.id for p in c["provider_forms"]] == [c["card_key"]] for c in mail_cards)
    assert "workspace_connectors" not in resp.context
    assert len(resp.context["connections"]) == len(connections.CONNECTIONS) - 1 + len(mail_cards)
    yd_card = next(c for c in resp.context["connections"] if c["platform"] == "yandex_disk")
    assert yd_card["details"]["health_status"] == "connected"
    assert yd_card["details"]["mounted_folders"] == ["disk:/Договоры 2026"]
    # The personal rows follow the active workspace only.
    assert [row.id for row in yd_card["rows"]] == [501]
    req.headers = {"X-Source-Connect": "local_gateway", "X-Connector-Surface": "settings"}
    dialog = await ns["settings_page"](req)
    assert dialog.context["settings_dialog"] and dialog.context["card"]["platform"] == "local_gateway"
    assert dialog.headers["Cache-Control"] == "private, no-store"

    req.headers = {"X-Source-Connect": "yandex_disk"}
    source = await ns["settings_page"](req)
    assert not source.context["settings_dialog"]
    assert "working_folder" not in source.context["workspace_connection_rows"][0]

    req.headers.update({"X-Connector-Surface": "settings", "X-App-Workspace": "7", "X-App-User": "101"})
    disk = await ns["settings_page"](req)
    assert disk.context["settings_dialog"]
    assert disk.context["yandex_service_revision"] == (900,)
    assert disk.context["workspace_connection_rows"][0]["working_folder"] == "disk:/Selected folder"
    assert disk.headers["Cache-Control"] == "private, no-store"

    req.headers["X-App-User"] = "102"
    mismatch = await ns["settings_page"](req)
    assert mismatch.status_code == 409
    assert requested_folder_projection == [False, False, False, True]
