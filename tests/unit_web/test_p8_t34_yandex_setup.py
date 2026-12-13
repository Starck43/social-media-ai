"""Settings template contract; no DB, credentials or provider calls."""

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True


def test_yandex_setup_is_separate_from_mail_and_never_displays_secret():
    ctx = context("connections")
    ctx.update(
        workspace_connection_write=True,
        yandex_browse_csrf="session-bound-browse-token",
        workspace_providers=WORKSPACE_PROVIDERS,
        workspace_connection_rows=[
            dict(
                id=91, label="Disk & safe", provider_id="yandex_disk", is_active=True, secret_encrypted="DO-NOT-RENDER"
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
    html = environment().get_template("web/settings.html").render(**ctx)
    assert 'action="/web/settings/yandex-connections"' in html
    assert 'name="oauth_token" type="password"' in html
    assert 'name="scope_ack"' in html and "может охватывать весь диск" in html
    assert 'action="/web/settings/yandex-connections/91/browse"' in html
    assert 'value="session-bound-browse-token"' in html
    assert 'data-yandex-connection="91"' in html and 'data-workspace-connection="91"' not in html
    assert 'data-workspace-connection="92"' in html and 'data-yandex-connection="92"' not in html
    assert "Disk &amp; safe" in html and "DO-NOT-RENDER" not in html
    assert "доступ не проверен" in html and "ещё в разработке" in html


def test_viewer_does_not_get_connection_form():
    ctx = context("connections")
    ctx.update(workspace_connection_write=False, workspace_connection_rows=[])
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
    html = environment().get_template("web/settings.html").render(**ctx)
    assert 'action="/web/settings/yandex-connections"' not in html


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
    html = template.render(**ctx)
    disk, cloud = html.split('id="conn-ws-mailru_cloud"', 1)
    assert disk.index("Яндекс может разрешить чтение всего Диска") < disk.index("Подключить через Яндекс")
    assert 'aria-describedby="yandex-read-scope"' in disk and "без сценария" in disk
    assert "Доступ не проверен · Пилот" in disk and "Подключено · Пилот" not in disk
    assert "/knowledge/folders/11/permissions" in disk and "/permissions" not in cloud
    for action in ("browse", "disable"):
        assert disk.count(f'/settings/yandex-connections/11/{action}"') == 1
        assert cloud.count(f'/settings/mailru-cloud-connections/12/{action}"') == 1
        assert f"/13/{action}" not in html
    assert "/mailru-cloud-connections/" not in disk and "/yandex-connections/" not in cloud
    ctx["workspace_connection_rows"][0]["state"] = "verified"
    assert "Подключено · Пилот" in template.render(**ctx)
