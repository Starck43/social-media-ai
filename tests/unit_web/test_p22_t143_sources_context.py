"""Contextual source onboarding contract, with entirely synthetic records."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup

from app.types import SourceType
from app.web import sources as sources_view
from tests.unit_web.test_p22_t103_source_detail import render
from tests.unit_web.test_p22_t48_source_management import Perms, _connection, _table_context
from tests.unit_web.test_q_33_menu_and_connect import _editor_markup

__source_only__ = True


@pytest.mark.parametrize("permitted", [False, True])
def test_empty_catalog_only_offers_source_creation_to_creators(permitted):
    page = BeautifulSoup(
        render("sources", **_table_context(sources=[], perms=Perms(permitted))),
        "html.parser",
    )
    card = page.select_one("[data-sources-empty-card]")
    assert card is not None
    cta = card.select_one("a")
    if permitted:
        assert cta["href"] == "/web/sources/new"
        assert cta.get_text(strip=True) == "Создать источник"
    else:
        assert cta is None
    assert not page.select(
        "[data-source-search], [data-source-filter], [data-sources-connect-panel], [data-task-type-connect-sources]"
    )


def test_partial_inventory_is_not_presented_as_confirmed_empty():
    page = BeautifulSoup(render("sources", **_table_context(sources=[], limited=True)), "html.parser")
    assert page.select_one("[data-sources-empty-card]") is None
    assert "Состояние списка может быть неполным." in page.get_text()


async def test_source_create_route_checks_permissions_before_catalog_lookup(monkeypatch):
    platforms = AsyncMock(return_value=[])
    monkeypatch.setattr(sources_view, "_platforms", platforms)
    req = NS(state=NS(web_perms=Perms(False)), session={})
    denied = await sources_view.source_create_form(req)
    platforms.assert_not_awaited()
    assert denied.headers["location"] == "/web/sources"


def test_new_source_form_posts_through_the_existing_gated_route():
    page = BeautifulSoup(
        render(
            "source_create",
            platforms=[NS(name="ВКонтакте", platform_type=NS(db_value="vk"))],
            source_types=[next(kind for kind in SourceType if kind.db_value == "group")],
            source_field_rules={"platforms": {"vk": {"source_types": ["group"]}}},
        ),
        "html.parser",
    )
    form = page.select_one("form[data-source-create-form]")
    assert (form["method"], form["action"]) == ("post", "/web/sources")
    assert form.select_one('input[name="_csrf"]')["value"]
    assert form.select_one('input[name="next"]')["value"] == "/web/sources/new"
    assert form.select_one('input[name="external_id"]').has_attr("required")


@pytest.mark.parametrize("viewer", [3, 4])
def test_external_sources_sidebar_never_lets_a_peer_reconnect_another_owners_vk(viewer):
    page = BeautifulSoup(
        render(
            owner_connection=_connection(),
            source_owner_id=3,
            viewer_id=viewer,
            mode=NS(is_push=False, label="Автоматически", hint=""),
        ),
        "html.parser",
    )
    sidebar = page.select_one(".source-detail-sidebar")
    assert "Внешние источники" in sidebar.get_text()
    assert bool(sidebar.select_one("[data-vk-reconnect]")) is (viewer == 3)


def test_connectors_live_in_the_relevant_task_wizard_steps():
    page = BeautifulSoup(_editor_markup(False), "html.parser")
    assert not page.select('[data-task-step="type"] [data-dialog-open]')
    for step, expected in (("platform", {"vk", "telegram"}), ("mail", {"email", "telegram"}), ("web", set())):
        assert {
            node["data-source-connect"] for node in page.select(f'[data-task-step="{step}"] [data-source-connect]')
        } == expected
