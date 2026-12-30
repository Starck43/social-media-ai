"""Unit and template tests for Today borderless broken-connections & unified empty states."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape

ROOT = Path(__file__).resolve().parents[2]


def _templates() -> Environment:
    env = Environment(
        loader=ChoiceLoader([FileSystemLoader(ROOT / "app/web/templates")]),
        autoescape=select_autoescape(("html", "htm", "xml"), default_for_string=True),
        undefined=StrictUndefined,
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda value, **kwargs: str(value or "")
    env.filters["source_badge"] = lambda value: str(value or "")
    env.globals["static_v"] = lambda path: "/static/" + path
    env.globals["url_for"] = lambda name, path="": "/static/" + path
    return env


def _dashboard_context(perms, snapshot) -> dict:
    from tests.shared.template_shell import shell_user

    return {
        "today": snapshot,
        "next_step": None,
        "section": "dashboard",
        "tenant": {"id": 7, "name": "Workspace 7"},
        "user": shell_user(id=10, username="alice"),
        "nav": [],
        "mobile_nav": [],
        "workspaces": [],
        "connection_alerts": [],
        "unread_notifications": 0,
        "flashes": [],
        "csrf": "csrf-token-123",
        "can_open_chat": True,
        "is_superuser": False,
        "tenants": [],
        "filter_tenant_id": None,
        "_tz": "Europe/Moscow",
        "request": NS(url=NS(path="/web/", query=""), query_params={}),
        "perms": perms,
        "member_level": None,
    }


@pytest.mark.asyncio
async def test_today_connections_surfaces_only_broken_configured_services_with_1click_reconnect():
    from app.services.workspace.today import TodayProjection
    from tests.unit_web.test_p20_t07_today_home import ALL_RIGHTS, FakePerms

    class Repo:
        async def brief(self, *_a):
            return None

        async def pending_actions(self, *_a, **_k):
            return []

        async def pending_commands(self, *_a, **_k):
            return []

        async def command_decisions(self, *_a, **_k):
            return []

        async def pending_outbox(self, *_a, **_k):
            return []

        async def planner_tasks(self, *_a, **_k):
            return []

        async def followups(self, *_a, **_k):
            return []

        async def upcoming_agent_tasks(self, *_a, **_k):
            return []

        async def personal_connections(self, *_a):
            return []

        async def personal_connections_overview(self, *_a):
            return [
                NS(platform="vk", state="renewable", needs_action=True, can_connect=True, detail=""),
                NS(platform="telegram", state="missing", needs_action=True, can_connect=True, detail=""),
                NS(platform="max", state="runtime_disabled", needs_action=True, can_connect=False, detail=""),
            ]

        async def workspace_connections(self, *_a, **_k):
            return [
                NS(
                    tenant_id=7,
                    id=11,
                    provider_id="google_calendar",
                    platform="google_calendar",
                    label="Календарь команды",
                    state="reauth_required",
                    last_error_code="invalid_grant",
                    updated_at=None,
                ),
                NS(
                    tenant_id=7,
                    id=12,
                    provider_id="slack",
                    platform="slack",
                    label="Slack Рабочий",
                    state="verified",
                    last_error_code=None,
                    updated_at=None,
                ),
                NS(
                    tenant_id=7,
                    id=13,
                    provider_id="yandex_disk",
                    platform="yandex_disk",
                    label="Яндекс.Диск",
                    state="error",
                    last_error_code="token_revoked",
                    updated_at=None,
                ),
                NS(
                    tenant_id=7,
                    id=14,
                    provider_id="yandex_mail",
                    platform="email",
                    label="Яндекс Почта",
                    state="reauth",
                    last_error_code="token_revoked",
                    updated_at=None,
                ),
            ]

        async def digest_runs(self, *_a, **_k):
            return []

        async def budget_status(self, *_a):
            return None

    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=Repo(),
        now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
    ).snapshot(merged_results=[])

    items = snap["by_key"]["attention"]["items"]
    platforms = [it.get("connect_platform") for it in items]
    # Broken VK + broken Google Calendar + broken Yandex Disk and Mail are shown;
    # missing Telegram, runtime_disabled MAX, healthy Slack are excluded.
    assert platforms == ["vk", "google_calendar", "yandex_disk", "email"]
    assert items[0]["connect_state"] == "renew"
    assert items[1]["connect_state"] == "renew"

    # The real base owns the shared dialog, the dashboard supplies its launcher script.
    html = _templates().get_template("web/dashboard.html").render(**_dashboard_context(perms, snap))
    dom = BeautifulSoup(html, "html.parser")
    section = dom.select_one("[data-today-sidebar] #today-attention")
    assert section is not None and not section.has_attr("hidden")
    assert "today-section-attention" in section["class"] and "ui-card" not in section["class"]
    buttons = section.select('button[data-dialog-open="source-connect-dialog"][data-source-connect]')
    assert [button["data-source-connect"] for button in buttons] == platforms
    disabled = _templates().get_template("web/dashboard.html").render(
        **_dashboard_context(perms, snap),
        unconfigured_connectors=["vk", "google_calendar", "yandex_disk", "yandex_mail"],
    )
    hidden = BeautifulSoup(disabled, "html.parser")
    assert not hidden.select("#today-attention [data-source-connect], button[data-search-renew]")
    assert len(hidden.select('#today-attention a.today-connection-btn[href="/web/settings?tab=connections"]')) == 4
    assert len(dom.select("dialog#source-connect-dialog")) == 1
    assert len(dom.select('script[src$="/source-connect.js"]')) == 1


@pytest.mark.asyncio
async def test_today_attention_hides_auto_renewable_vk_without_needs_action():
    """P22-T140-F1: quiet UI skips renewal_unverified/renewable when needs_action=False."""
    from app.services.workspace.today import TodayProjection
    from tests.unit_web.test_p20_t07_today_home import ALL_RIGHTS, FakePerms

    class AutoRenewRepo:
        async def brief(self, *_a):
            return {"tenant_id": 7, "summary": "ok"}

        async def pending_actions(self, *_a, **_k):
            return []

        async def pending_commands(self, *_a, **_k):
            return []

        async def command_decisions(self, *_a, **_k):
            return []

        async def pending_outbox(self, *_a, **_k):
            return []

        async def unread_threads(self, *_a, **_k):
            return []

        async def planner_tasks(self, *_a, **_k):
            return []

        async def followups(self, *_a, **_k):
            return []

        async def upcoming_agent_tasks(self, *_a, **_k):
            return []

        async def personal_connections(self, *_a):
            return []

        async def personal_connections_overview(self, *_a):
            return [
                NS(platform="vk", state="renewal_unverified", needs_action=False, can_connect=True, detail=""),
                NS(platform="telegram", state="renewable", needs_action=False, can_connect=True, detail=""),
            ]

        async def workspace_connections(self, *_a, **_k):
            return []

        async def digest_runs(self, *_a, **_k):
            return []

        async def budget_status(self, *_a):
            return None

    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=AutoRenewRepo(),
        now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
    ).snapshot(merged_results=[])
    assert snap["by_key"]["attention"]["items"] == []

    class ReauthRepo(AutoRenewRepo):
        async def personal_connections_overview(self, *_a):
            return [NS(platform="vk", state="reauth", needs_action=True, can_connect=True, detail="")]

    reauth_snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=ReauthRepo(),
        now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
    ).snapshot(merged_results=[])
    items = reauth_snap["by_key"]["attention"]["items"]
    assert len(items) == 1 and items[0]["platform"] == "vk" and items[0]["connect_state"] == "renew"


def test_unified_illustrated_empty_state_macro_and_key_pages():
    from jinja2 import DictLoader

    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader(
                    {"web/base.html": "{% from 'web/_icons.html' import icon %}{% block content %}{% endblock %}"}
                ),
                FileSystemLoader(ROOT / "app/web/templates"),
            ]
        ),
        autoescape=select_autoescape(("html", "htm", "xml"), default_for_string=True),
        undefined=StrictUndefined,
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda value, **kwargs: str(value or "")
    env.globals["static_v"] = lambda path: "/static/" + path
    env.globals["url_for"] = lambda name, path="": "/static/" + path

    # 1. Macro renders illustrated card matching first-task visual language
    macro_tpl = env.from_string(
        '{% from "web/_macros.html" import empty_state_card %}'
        '{{ empty_state_card("Пусто", hint="Подсказка", cta_label="Создать", cta_href="/web/tasks", art="scenarios", attrs={"data-test-empty": ""}) }}'
    )
    rendered_macro = macro_tpl.render()
    assert "ui-empty-card" in rendered_macro
    assert "ui-empty-card-art" in rendered_macro
    assert "data-test-empty" in rendered_macro
    assert 'href="/web/tasks"' in rendered_macro

    # 2. Scenarios empty state uses illustrated card
    perms = NS(can_open_chat=True, can=lambda *a: True)
    scenarios_html = env.get_template("web/scenarios.html").render(
        request=NS(query_params={}),
        user=NS(id=10),
        tenant=NS(name="Demo"),
        perms=perms,
        section="scenarios",
        can_create_task=True,
        has_scenarios=False,
        scenario_groups=[],
    )
    assert "ui-empty-card" in scenarios_html
    assert "ui-empty-card-art" in scenarios_html

    # 3. Contacts empty state preserves role="status" and copy inside illustrated card
    contacts_html = env.get_template("web/contacts.html").render(
        request=NS(query_params={}),
        user=NS(id=10),
        tenant=NS(name="Demo"),
        perms=perms,
        section="contacts",
        items=[],
        next_before_id=None,
        can_update=False,
        csrf="test-csrf",
    )
    assert "ui-empty-card" in contacts_html
    assert 'role="status"' in contacts_html
    assert "Контактов пока нет." in contacts_html

    # 4. Digests empty state preserves heading and illustrated card
    digests_html = env.get_template("web/digests.html").render(
        request=NS(query_params={}),
        csrf="test-csrf",
        can_view=True,
        can_create=True,
        subscriptions=[],
        available_tasks=[],
        history=[],
        runs=[],
        preview_text=None,
        periods=[("day", "День"), ("week", "Неделя")],
    )
    assert "ui-empty-card" in digests_html
    assert "Рассылок пока нет" in digests_html
