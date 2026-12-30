"""Offline Google origin and cloud selection contracts."""

import pytest
from bs4 import BeautifulSoup

from app.integrations.oauth.google_origin import google_origin
from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True


@pytest.mark.parametrize("base", ["http://localhost", "http://127.0.0.1:8000", "http://[::1]", "https://example.org"])
def test_google_callback_origin(base):
    assert google_origin(base + "/") == google_origin(base, gmail=True) == base


@pytest.mark.parametrize(
    "base",
    [
        "http://example.org",
        "http://localhost.example",
        "http://localhost@host",
        "http://localhost/path",
        "http://localhost:0",
        "http://localhost:bad",
        "http://localhost?query",
        "http://localhost#x",
        "http://localhost\\",
        "http://local\nhost",
        "https://user@localhost",
    ],
)
def test_invalid_google_origin(base):
    assert google_origin(base) is None and google_origin(base, gmail=True) is None


def test_google_https_ports():
    assert google_origin("https://example.org:8443", gmail=True) is None
    assert google_origin("https://example.org:8443") == "https://example.org:8443"


def test_choose_without_opening():
    page = environment().get_template("web/cloud_folder_picker.html")
    html = page.render(
        folder="/",
        handle="pending",
        csrf="token",
        parent=None,
        can_confirm=False,
        items=[dict(name="A & B", path="/A & B")],
        next_offset=None,
        offset=0,
        from_sources=True,
    )
    doc = BeautifulSoup(html, "html.parser")
    assert "Весь Яндекс Диск подключить нельзя" in doc.text
    assert len(doc.select('button[value="confirm"]')) == 1
    lookup = doc.select_one('details form')
    assert lookup.select_one('input[name="folder"][type="text"][required]')
    assert lookup.select_one('button[name="action"]')["value"] == "list"
    assert lookup["method"] == "post" and lookup.select_one('[name="_csrf"]')["value"] == "token"
    doc = doc.select_one(".row")
    for action in ("confirm", "list"):
        form = doc.select_one(f'button[value="{action}"]').find_parent("form")
        assert form["action"] == "/web/settings/cloud-folders/pick?from_sources=1"
        assert form.select_one('[name="folder"]')["value"] == "/A & B"
        assert form.select_one('[name="_csrf"]')["value"] == "token"
        assert form.select_one('[name="handle"]')["value"] == "pending"


@pytest.mark.parametrize("configured", [True, False])
def test_yandex_connection_offers_only_oauth(configured):
    ctx = context("connections")
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **ctx,
            card={"platform": "yandex_disk", "plan_allowed": True},
            source_connect="yandex_disk",
            settings_dialog=True,
            service_state="add",
            workspace_connection_write=True,
            yandex_oauth_configured=configured,
            yandex_browse_csrf="opaque",
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    assert doc.select_one('[name="oauth_token"], [name="scope_ack"], input[type="password"]') is None
    forms = doc.select("form")
    if configured:
        [form] = forms
        assert form["method"] == "post"
        assert form["action"] == "/web/settings/yandex-connections/oauth/start"
        assert form.has_attr("data-connect-navigate") and not form.has_attr("target")
        assert form.select_one('[name="_csrf"]')["value"] == "opaque"
        button = form.select_one("button")
        assert button.get_text(strip=True) == "Подключить через Яндекс ID"
        assert "чтение всего Диска" in doc.find(id=button["aria-describedby"]).get_text()
    else:
        assert not forms
        assert "временно недоступно" in doc.select_one('[role="status"]').get_text()
