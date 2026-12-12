"""No-DB checks for the P22-T09 connector setup view: layers, redaction, scope."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.exceptions import HTTPException

from app.admin import connector_setup as module
from app.integrations.catalog.task_capabilities import CAPABILITIES
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.types import PlatformType

SECRET = "123456:TOPSECRET-token"


class Templates:
    async def TemplateResponse(self, request, template, context):
        self.template, self.context = template, context
        return SimpleNamespace(headers={})


def platform(active=True):
    return SimpleNamespace(is_active=active)


def config(**values):
    base = {key: None for keys in module.DEPLOYMENT_KEYS.values() for key in keys}
    return SimpleNamespace(**{**base, **values})


def view():
    return SimpleNamespace(
        is_accessible=lambda request: module.ConnectorSetupAdmin.is_accessible(None, request),
        templates=Templates(),
        name="Настройка подключений",
    )


def request(actor, selected=4):
    return SimpleNamespace(state=SimpleNamespace(admin_user=actor), session={"app_tenant_id": selected})


def actor():
    return SimpleNamespace(id=7, is_active=True, has_admin_access=lambda: True)


def test_services_report_presence_only_and_never_render_a_value():
    rows = module.installed_services(
        config(TELEGRAM_BOT_TOKEN=SECRET), {PlatformType.TELEGRAM: platform(), PlatformType.VK: platform()}
    )
    by_provider = {row["provider"]: row for row in rows}
    telegram = {item["key"]: item["status"] for item in by_provider["telegram"]["deployment"]}
    assert telegram["TELEGRAM_BOT_TOKEN"] == "configured"
    assert telegram["TELEGRAM_API_HASH"] == "missing"
    assert "VK_SERVICE_KEY" in by_provider["vk"]["missing"]
    assert "TOPSECRET" not in repr(rows) and "123456" not in repr(rows)


def test_every_catalog_provider_appears_once_with_its_catalog_methods():
    rows = module.installed_services(config(), {})
    assert [row["provider"] for row in rows] == sorted(
        {c.provider for c in CAPABILITIES.values()}, key=[c.provider for c in CAPABILITIES.values()].index
    )
    listed = {method["capability"] for row in rows for method in row["methods"]}
    assert listed == set(CAPABILITIES)
    vk = next(row for row in rows if row["provider"] == "vk")
    assert {"platform:missing"} <= set(vk["missing"])
    assert any(f["owner"] == "platform" for f in vk["fields"])


@pytest.mark.parametrize(
    ("kwargs", "layer"),
    [
        ({"installation_ok": False, "account_state": "active", "binding_active": True}, "installation_missing"),
        ({"installation_ok": True, "account_state": "revoked", "binding_active": True}, "account_revoked"),
        ({"installation_ok": True, "account_state": None, "binding_active": True}, "account_revoked"),
        ({"installation_ok": True, "account_state": "active", "binding_active": False}, "binding_unavailable"),
        ({"installation_ok": True, "account_state": "active", "binding_active": None}, "ok"),
    ],
)
def test_diagnosis_names_the_outermost_missing_layer(kwargs, layer):
    assert module.diagnose_layer(**kwargs) == layer


@pytest.mark.asyncio
async def test_two_accounts_are_diagnosed_to_different_layers_without_private_fields(monkeypatch):
    @contextmanager
    def scope(tenant_id=None):
        yield

    accounts = [{"authorization_id": 11, "state": "active", "login": "+7999", "subject_key": "secret-subject"}]
    connections = [
        {
            "id": 5,
            "label": "Рабочая почта",
            "provider_id": "yandex_mail",
            "state": "reauth",
            "config": {"password": SECRET},
        }
    ]
    grants = [{"grant_id": 1, "authorization_id": 11, "is_active": False}]
    monkeypatch.setattr(module, "tenant_scope", scope)
    monkeypatch.setattr(module.connector_authorizations, "list_personal", AsyncMock(return_value=accounts))
    monkeypatch.setattr(module.connector_authorizations, "list_grants", AsyncMock(return_value=grants))
    monkeypatch.setattr(module.workspace_connections, "list_for_actor", AsyncMock(return_value=(connections, None)))
    monkeypatch.setattr(module, "is_bypass", lambda: True)
    monkeypatch.setattr(module, "current_tenant_id", lambda: None)
    monkeypatch.setattr(
        module, "settings", config(TELEGRAM_BOT_TOKEN=SECRET, TELEGRAM_API_ID="1", TELEGRAM_API_HASH="h")
    )
    monkeypatch.setattr(module, "_platforms", AsyncMock(return_value={PlatformType.TELEGRAM: platform()}))
    response = await module.ConnectorSetupAdmin.connector_setup(view_ := view(), request(actor()))
    context = view_.templates.context
    assert view_.templates.template == "sqladmin/connector_setup.html"
    assert response.headers["Cache-Control"] == "no-store"
    layers = {(row["kind"], row["id"]): row["layer"] for row in context["diagnostics"]}
    assert layers == {("personal", 11): "binding_unavailable", ("workspace", 5): "account_revoked"}
    assert set(context["diagnostics"][0]) == {"kind", "id", "label", "layer", "layer_label", "remedy", "mutable_by"}
    assert "TOPSECRET" not in repr(context) and "secret-subject" not in repr(context) and "+7999" not in repr(context)


@pytest.mark.asyncio
async def test_a_stale_workspace_exposes_no_connections_or_grants(monkeypatch):
    @contextmanager
    def scope(tenant_id=None):
        yield

    monkeypatch.setattr(module, "tenant_scope", scope)
    monkeypatch.setattr(module.connector_authorizations, "list_personal", AsyncMock(return_value=[]))
    grants = AsyncMock(return_value=[{"grant_id": 1, "authorization_id": 1, "is_active": True}])
    monkeypatch.setattr(module.connector_authorizations, "list_grants", grants)
    monkeypatch.setattr(module.workspace_connections, "list_for_actor", AsyncMock(side_effect=ConnectionDenied("x")))
    monkeypatch.setattr(module, "is_bypass", lambda: True)
    monkeypatch.setattr(module, "_platforms", AsyncMock(return_value={}))
    page = view()
    await module.ConnectorSetupAdmin.connector_setup(page, request(actor(), selected=99))
    assert page.templates.context["workspace_available"] is False
    assert page.templates.context["diagnostics"] == []
    grants.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, SimpleNamespace(id=7, is_active=False, has_admin_access=lambda: True)])
async def test_an_inaccessible_actor_is_refused(bad):
    with pytest.raises(HTTPException) as caught:
        await module.ConnectorSetupAdmin.connector_setup(view(), request(bad))
    assert caught.value.status_code == 403
