"""Provider presentation is local, truthful and cannot expose saved secrets."""

from pathlib import Path
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup

from app.integrations.catalog import CATALOG_VERSION, PROVIDERS, WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]

# Jira Cloud remains a passive descriptor with no generic web connector card or icon.
# Every other entry — including Google Calendar, Yandex Calendar, and Slack — must be presentable.
PASSIVE_DESCRIPTORS = {"jira_cloud"}


def test_registry_covers_all_providers_and_keeps_mail_version():
    assert CATALOG_VERSION == 1
    assert set(PROVIDERS) == {
        "vk",
        "telegram",
        "max",
        "yandex_mail",
        "mailru_mail",
        "gmail",
        "custom_mail",
        "yandex_disk",
        "mailru_cloud",
        "bitrix24",
        "onec",
        "google_calendar",
        "google_drive",
        "yandex_calendar",
        "slack",
        "jira_cloud",
        "local_gateway",
    }
    assert {p.id for p in WORKSPACE_PROVIDERS} == {"mailru_mail", "yandex_mail", "gmail", "custom_mail"}
    assert {p.id for p in PROVIDERS.values() if p.availability == "unavailable"} == {
        "yandex_disk",
        "mailru_cloud",
        "bitrix24",
        "jira_cloud",
        "local_gateway",
    }
    assert PROVIDERS["max"].availability == "workspace_social"
    assert PROVIDERS["max"].capabilities == ("max.posts.read",)
    assert PROVIDERS["onec"].availability == "workspace_health"
    assert PROVIDERS["onec"].capabilities == ("health_check",)
    assert PROVIDERS["google_calendar"].availability == "workspace_calendar"
    assert PROVIDERS["yandex_calendar"].availability == "workspace_calendar"
    assert PROVIDERS["slack"].availability == "workspace_work"
    assert all(
        not p.capabilities
        for p in PROVIDERS.values()
        if p.availability == "unavailable" and p.id not in PASSIVE_DESCRIPTORS
    )
    for provider in PROVIDERS.values():
        if provider.id in PASSIVE_DESCRIPTORS:
            assert provider.availability == "unavailable"
            assert not provider.description and not provider.icon_asset
            continue
        assert provider.description and provider.category and provider.setup_hint and provider.auth_protocol
        assert provider.methods
        if provider.id == "max":
            assert not provider.icon_asset
            mark = (
                environment()
                .from_string(
                    "{% from 'web/_settings_connector_mark.html' import connector_mark %}{{ connector_mark('max') }}"
                )
                .render()
            )
            doc = BeautifulSoup(mark, "html.parser")
            assert doc.select_one('[data-mark="max"][aria-hidden="true"] svg path')
            continue
        assert provider.icon_asset.startswith("icons/providers/")
        icon = ROOT / "app/static" / provider.icon_asset
        tree = ElementTree.parse(icon)
        assert tree.getroot().tag == "{http://www.w3.org/2000/svg}svg"
        assert "<script" not in icon.read_text().lower()
        assert "href=" not in icon.read_text().lower()


def test_shared_macros_escape_values_and_never_fill_secrets():
    template = environment().from_string("""
    {% from "web/components/provider.html" import provider_icon, provider_fields %}
    {{ provider_icon(provider) }}
    {{ provider_fields(provider.methods[0], "test", login) }}""")
    html = template.render(provider=PROVIDERS["mailru_mail"], login='x"><script>bad</script>')
    assert 'src="http://fixture.test/static/icons/providers/mailru-mail.svg"' in html
    assert 'aria-hidden="true"' in html and 'alt=""' in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'type="password"' in html
    password = html.split('name="app_password"', 1)[1].split(">", 1)[0]
    assert "value=" not in password


@pytest.mark.parametrize(
    ("provider_id", "status"),
    [
        ("bitrix24", "Скоро"),
        ("mailru_cloud", "Не подключено"),
        ("local_gateway", "В браузере"),
        ("google_calendar", "Не подключено"),
        ("google_drive", "Не подключено"),
    ],
)
def test_catalog_preview_has_no_save_or_connect_form(provider_id, status):
    provider = PROVIDERS[provider_id]
    ctx = context("connections")
    ctx["connections"] = [
        dict(
            platform=provider.id,
            provider=provider,
            title=provider.label,
            purpose=provider.description,
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
        )
    ]
    html = environment().get_template("web/settings.html").render(**ctx)
    doc = BeautifulSoup(html, "html.parser")
    mark = doc.select_one(f'[data-mark="{provider_id}"]')
    assert mark["aria-hidden"] == "true" and mark.select_one("svg")
    tile = mark.find_parent("section", class_="settings-connector-card")
    assert tile.select_one(".settings-connector-pill").get_text(strip=True) == status
    assert tile.select_one("form") is None
    for method in provider.methods:
        for field in method.fields:
            assert f'name="{field.name}"' not in html
    assert "/settings/workspace-connections" not in html


def test_yandex_disk_stays_read_only_without_the_write_capability():
    provider = PROVIDERS["yandex_disk"]
    ctx = context("connections")
    card = dict(
        platform=provider.platform,
        provider=provider,
        title=provider.label,
        purpose=provider.description,
        is_oauth=False,
        status=None,
        manual_kinds=[],
        rows=[],
        details=None,
        plan_allowed=True,
    )
    ctx.update(connections=[card], workspace_connection_write=False, yandex_oauth_configured=True)
    env = environment()
    tiles = env.get_template("web/settings.html").render(**ctx)
    assert 'data-source-connect="yandex_disk"' in tiles
    assert ">Не подключено</span>" in tiles
    dialog = env.get_template("web/_source_connect_card.html").render(
        **ctx, card=card, source_connect="yandex_disk", settings_dialog=True, service_state="unavailable"
    )
    assert "Только чтение. Запись и удаление недоступны" in dialog
    for method in provider.methods:
        for field in method.fields:
            assert f'name="{field.name}"' not in dialog
    assert "<form" not in dialog


@pytest.mark.parametrize(
    "provider_id",
    ["bitrix24", "onec", "yandex_disk", "mailru_cloud", "local_gateway", "google_calendar", "vk", "telegram"],
)
def test_workspace_manager_rejects_descriptors_outside_allowlist(provider_id):
    from app.integrations.catalog import InvalidConnectorInput
    from app.models.managers.workspace_connection_manager import _configuration

    with pytest.raises(InvalidConnectorInput, match="unsupported_provider"):
        _configuration(provider_id, "any", {}, "")
