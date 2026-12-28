"""Rendered-template checks for the settings cleanup (P22-T43).

The owner asked for the settings entry tab to be «Аккаунт», and for the
account/connections/workspace clutter (start-page picker, integration catalogue
hero, raw capability policy JSON) to disappear without losing the per-platform
cards or the plan comparison table.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape

ROOT = Path(__file__).resolve().parents[2]


class Perms:
    def can_manage_workspace(self, tenant_id):
        return True

    def can(self, model, verb):
        return False


@pytest.fixture
def env():
    environment = Environment(
        loader=ChoiceLoader(
            [
                DictLoader(
                    {
                        "web/base.html": "<html>{% block content %}{% endblock %}</html>",
                        "web/_notification_preferences.html": "<p>Показ уведомлений: фикстура</p>",
                    }
                ),
                FileSystemLoader(ROOT / "app/web/templates"),
            ]
        ),
        autoescape=select_autoescape(("html", "htm", "xml"), default_for_string=True),
        undefined=StrictUndefined,
    )
    environment.filters["ui_label"] = str
    environment.globals["static_v"] = lambda path: "/static/" + path
    environment.globals["url_for"] = lambda name, **kw: "/static/" + kw.get("path", "")
    return environment


def _render(env, tab, **context):
    base = {
        "tab": tab,
        "visible_tabs": ["account", "connections", "workspace"],
        "user": NS(id=10, username="alice", email="alice@example.com", has_admin_access=lambda: False),
        "perms": Perms(),
        "csrf": "csrf-123",
    }
    base.update(context)
    return env.get_template("web/settings.html").render(**base)


def test_settings_intro_line_is_gone(env):
    html = _render(env, "account")
    assert "Личные настройки принадлежат вам" not in html
    assert "Аккаунт" in html and "Профиль" in html


def test_account_has_no_start_page_picker(env):
    html = _render(env, "account")
    assert "Стартовая страница" not in html
    assert "data-settings-start-page" not in html
    assert "/web/settings/start-page" not in html
    assert "Показ уведомлений" not in html
    assert "Показ уведомлений" in _render(env, "notifications")


def test_connections_drop_catalog_hero_but_keep_cards(env):
    connection = NS(
        platform="vk",
        title="ВКонтакте",
        purpose="Сбор сообщений",
        plan_allowed=True,
        status=NS(state="missing", tone="neutral", label="Не подключено", can_connect=True),
        details=None,
        provider=None,
        rows=[],
        manual_kinds=(),
        provider_forms=[],
        is_oauth=True,
    )
    html = _render(
        env,
        "connections",
        connections=[connection],
        workspace_connection_rows=[],
        tenant=NS(id=7, plan="business"),
        workspace_connection_write=True,
    )
    assert "Каталог интеграций" not in html
    assert "Быстрое подключение в один клик" not in html
    assert "из 1 активн." not in html
    assert "Тариф и лимиты" not in html
    card = BeautifulSoup(html, "html.parser").select_one("#conn-ws-vk")
    assert card.select_one(".settings-connector-title").get_text(strip=True) == "ВКонтакте"
    assert card.select_one(".settings-connector-desc").get_text(strip=True) == "Публикации и сообщества"
    assert connection.purpose.lower() in card["data-connector-search"]
    (action,) = card.select('button[data-source-connect="vk"]')
    assert (
        action["data-dialog-open"] == "source-connect-dialog" and action.get_text(strip=True) == "Подключить в 1 клик"
    )


def test_workspace_has_no_capability_policy_json_and_uses_shared_controls(env):
    tenant = NS(
        id=7,
        name="Workspace",
        timezone="Europe/Moscow",
        daily_cost_limit="5.0",
        slug="workspace",
        max_sources=5,
        plan="business",
    )
    plan_rows = [{"key": "max_sources", "label": "Источники", "starter": 1, "pro": 3, "business": 9}]
    html = _render(
        env,
        "workspace",
        tenant=tenant,
        settings_manage=True,
        plans=["starter", "pro", "business"],
        plan_labels={"starter": "Starter", "pro": "Pro", "business": "Business"},
        plan_rows=plan_rows,
        plan_usage={},
        is_superuser=False,
    )
    assert "Product capability policy" not in html
    assert "product_capabilities" not in html
    assert "connector.telegram.read" not in html
    assert "ui-button ui-button-primary" in html
    assert 'class="ui-control w-full' in html
    assert "bg-cyan-500" not in html
    assert "settings-plans-heading" not in html
    tariff = _render(
        env,
        "tariff",
        tenant=tenant,
        settings_manage=True,
        workspace_plan="business",
        workspace_budget=5,
        plans=["starter", "pro", "business"],
        plan_labels={"starter": "Starter", "pro": "Pro", "business": "Business"},
        plan_rows=plan_rows,
        plan_usage={},
    )
    assert "Источники" in tariff and "product_capabilities" not in tariff
