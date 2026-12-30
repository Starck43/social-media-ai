"""Settings template contract; no DB, credentials or provider calls."""

from bs4 import BeautifulSoup

from app.integrations.catalog import WORKSPACE_PROVIDERS
from app.web.source_connect import workspace_state
from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True


def render_dialog(ctx, platform):
    card = next(card for card in ctx["connections"] if card["platform"] == platform)
    return (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **ctx,
            card={**card, "plan_allowed": True},
            source_connect=platform,
            settings_dialog=True,
            service_state=workspace_state(
                platform, ctx["workspace_connection_rows"], ctx["workspace_connection_write"]
            ),
        )
    )


def test_yandex_setup_is_separate_from_mail_and_never_displays_secret():
    ctx = context("connections")
    ctx.update(
        workspace_connection_write=True,
        yandex_browse_csrf="session-bound-browse-token",
        workspace_providers=WORKSPACE_PROVIDERS,
        workspace_connection_rows=[
            dict(
                id=91,
                label="Disk & safe",
                provider_id="yandex_disk",
                is_active=True,
                state="unverified",
                secret_encrypted="DO-NOT-RENDER",
            ),
            dict(
                id=92,
                label="Mail",
                provider_id="yandex_mail",
                provider_label="Mail",
                auth_method="app_password",
                account_login="mock@example.test",
                state_label="Saved",
                checked_at=None,
                is_active=True,
                check_detail="",
            ),
        ],
    )
    ctx["connections"] = [
        dict(
            platform="email",
            title="Почта",
            purpose="Почта",
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
            provider_forms=WORKSPACE_PROVIDERS,
        ),
        dict(
            platform="yandex_disk",
            title="Яндекс.Диск",
            purpose="Файлы",
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
            provider_forms=(),
        ),
    ]
    html = render_dialog(ctx, "yandex_disk")
    assert 'action="/web/settings/yandex-connections"' not in html
    assert 'name="oauth_token"' not in html
    assert 'name="scope_ack"' not in html
    assert 'action="/web/settings/yandex-connections/91/browse"' in html
    assert 'value="session-bound-browse-token"' in html
    assert 'data-yandex-connection="91"' in html and 'data-workspace-connection="91"' not in html
    assert 'data-workspace-connection="92"' not in html and 'data-yandex-connection="92"' not in html
    assert "mock@example.test" not in html
    assert "Disk &amp; safe" in html and "DO-NOT-RENDER" not in html
    assert "доступ не проверен" in html and "Запись и удаление отключены" in html


def test_viewer_does_not_get_connection_form():
    ctx = context("connections")
    ctx.update(workspace_connection_write=False, workspace_connection_rows=[], yandex_oauth_configured=True)
    ctx["connections"] = [
        dict(
            platform="yandex_disk",
            title="Яндекс.Диск",
            purpose="Файлы",
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
            provider_forms=(),
        )
    ]
    html = render_dialog(ctx, "yandex_disk")
    assert "<form" not in html
    assert "Создавать и отключать свои подключения" in html


def test_cloud_cards_explain_consent_and_separate_provider_actions():
    ctx = context("connections")
    ctx.update(
        workspace_connection_write=True,
        yandex_oauth_configured=True,
        file_catalog_enabled=True,
        yandex_browse_csrf="personal-token",
        workspace_connection_rows=[
            dict(id=11, label="Disk", provider_id="yandex_disk", is_active=True, state="unverified"),
            dict(id=12, label="Cloud", provider_id="mailru_cloud", is_active=True, state="verified"),
            dict(id=13, label="Old", provider_id="yandex_disk", is_active=False, state="verified"),
        ],
        connections=[
            dict(
                platform=platform,
                title=platform,
                purpose="Файлы",
                is_oauth=False,
                status=None,
                rows=[],
                manual_kinds=[],
            )
            for platform in ("yandex_disk", "mailru_cloud")
        ],
    )
    template = environment().get_template("web/settings.html")
    tiles = BeautifulSoup(template.render(**ctx), "html.parser")
    disk_tile = tiles.select_one("#conn-ws-yandex_disk")
    assert disk_tile.select_one('[data-source-connect="yandex_disk"]')["aria-controls"] == "source-connect-dialog"
    assert disk_tile.select_one(".settings-connector-pill").get_text(strip=True) == "Доступ не проверен"
    assert disk_tile.select_one("form") is None
    disk = render_dialog(ctx, "yandex_disk")
    cloud = render_dialog(ctx, "mailru_cloud")
    disk_doc = BeautifulSoup(disk, "html.parser")
    oauth_start = disk_doc.select_one('form[action="/web/settings/yandex-connections/oauth/start"] button')
    assert oauth_start.get_text(strip=True) == "Настроить папки и доступ"
    assert "Яндекс может разрешить чтение всего Диска" in disk_doc.find(id=oauth_start["aria-describedby"]).get_text()
    assert disk.index("Яндекс может разрешить чтение всего Диска") < disk.index("Настроить папки и доступ")
    assert 'aria-describedby="yandex-read-scope"' in disk and "выбранными папками" in disk
    assert "Сохранено · доступ не проверен" in disk and "Пилот" not in disk
    assert "/knowledge/folders/11/permissions" in disk and "/permissions" not in cloud
    for action in ("browse", "disable"):
        assert disk.count(f'/settings/yandex-connections/11/{action}"') == 1
        assert cloud.count(f'/settings/mailru-cloud-connections/12/{action}"') == 1
        assert f"/13/{action}" not in disk
    assert "/mailru-cloud-connections/" not in disk and "/yandex-connections/" not in cloud
    ctx["workspace_connection_rows"][0]["state"] = "verified"
    assert ">Подключено</span>" in template.render(**ctx).split('id="conn-ws-mailru_cloud"', 1)[0]
