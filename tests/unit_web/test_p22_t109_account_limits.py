"""Account menu and payer projection, using synthetic data with no app bootstrap or database."""

import os
import runpy
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _view():
    return runpy.run_path(str(ROOT / "app/web/account_limits.py"))


@pytest.mark.parametrize("mode", ["account", "owner-team", "operator", "no-workspace"])
@pytest.mark.parametrize("menu_id", ["desktop", "mobile"])
def test_menu_keeps_scope_and_actions_while_collapsing_switches(mode, menu_id):
    ctx = context(mode)
    ctx.update(menu_id=menu_id, account_limits_enabled=True)
    if ctx["tenant"]:
        ctx["tenant"].plan = "foreign-plan"
        ctx["workspaces"] = [
            NS(active=True, tenant=ctx["tenant"], role="viewer"),
            NS(active=False, tenant=NS(id=99, name="<other>"), role="viewer"),
        ]
    html = environment().get_template("web/_shell_nav.html").render(**ctx)
    assert "data-account-summary" not in html and "foreign-plan" not in html
    assert "shell-account-tariff" not in html
    assert ('href="/admin/"' in html) == (mode == "operator")
    assert ("data-invite-open" in html) == (mode == "owner-team")
    assert 'action="/web/logout"' in html and "Настройки аккаунта" in html
    assert 'href="/web/settings/telegram-accounts"' not in html
    switcher = html.split("data-shell-workspace-group>", 1)[1].split('<div class="shell-menu-group">', 1)[0]
    if ctx["tenant"]:
        assert 'class="shell-workspaces-inline"' in switcher
    else:
        assert '<details class="shell-workspace-switcher"' in switcher
        assert "open" not in switcher.split(">", 1)[0]
    assert 'action="/workspaces/new"' in switcher
    if ctx["tenant"]:
        assert 'href="/web/settings?tab=account"' in html
        assert 'action="/workspaces/select"' in switcher and 'name="tenant_id" value="99"' in switcher
        assert "&lt;other&gt;" in switcher and switcher.count('name="_csrf" value="fixture-csrf"') == 2
    else:
        assert 'href="/settings?tab=account"' in html and 'href="/web/invite"' in switcher


def test_account_tariff_does_not_substitute_workspace_plan_or_missing_spend():
    ctx = context("account")
    ctx["tenant"].plan = "foreign-plan"
    ctx["tab"] = "tariff"
    html = environment().get_template("web/settings.html").render(**ctx)
    assert 'id="account-tariff"' in html and "Личные лимиты не подключены" in html
    assert "foreign-plan" not in html and "data-account-summary" not in html
    assert "Списано" not in html and "без ограничения" not in html
    assert "Профиль</h3>" not in html
    ctx["tab"] = "account"
    profile = environment().get_template("web/settings.html").render(**ctx)
    assert "Профиль</h3>" in profile and 'id="account-tariff"' not in profile


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,status,label",
    [
        (None, "active", "Действует"),
        ("missing_plan", "unassigned", "Не назначен"),
        ("plan_inactive", "inactive", "Неактивен"),
        ("plan_expired", "expired", "Истёк"),
        ("missing_policy", "unavailable", "Статус недоступен"),
        ("read_error", "unavailable", "Статус недоступен"),
    ],
)
async def test_personal_plan_status_is_based_on_validated_assignment(monkeypatch, reason, status, label):
    class PolicyError(ValueError):
        def __init__(self, reason):
            self.reason = reason

    monkeypatch.setitem(
        sys.modules,
        "app.core.config",
        NS(
            settings=NS(
                USER_SERVICE_PLANS_ENABLED=True, LLM_DISPATCH_SEAM_ENABLED=False, PERSONAL_BILLING_ENABLED=False
            )
        ),
    )
    monkeypatch.setitem(sys.modules, "app.services.tenancy.service_plan_policy", NS(ServicePlanPolicyError=PolicyError))
    resolver = AsyncMock(
        return_value={"name": "<my plan>"},
        side_effect=RuntimeError() if reason == "read_error" else PolicyError(reason) if reason else None,
    )
    limits = _view()["account_limits"]
    monkeypatch.setitem(limits.__globals__, "_plan", resolver)
    data = await limits(101, details=False)
    resolver.assert_awaited_once_with(101, details=False, metering=False)
    assert data["plan_status"] == status
    html = environment().get_template("web/_account_tariff.html").render(account_limits=data)
    assert label in html
    assert ("&lt;my plan&gt;" in html) == (reason is None)
    assert "Оплачен" not in html


def test_model_usage_stays_in_details_and_does_not_become_a_model_limit():
    data = {
        "plan": {
            "name": "Pro",
            "days": 30,
            "used": "54",
            "limit": "80",
            "reserved": "12",
            "remaining": "14",
            "until": "16.12.2026 12:00",
            "models": [("<private-model>", "41")],
        }
    }
    summary = _view()["menu_summary"](data)
    assert "ИИ-кредиты" in summary and "54 / 80" in summary and "private-model" not in summary
    html = environment().get_template("web/_account_tariff.html").render(account_limits=data)
    assert "&lt;private-model&gt;" in html and "41" in html and "общий лимит" in html
    assert "12" in html and "16.12.2026 12:00 UTC" in html


@pytest.mark.asyncio
@pytest.mark.parametrize("payer", [101, 202])
async def test_budget_discloses_only_viewer_totals_and_marks_incomplete_data(monkeypatch, payer):
    account = NS(user_id=payer, is_active=True, configured_at=object(), daily_limit_usd=Decimal("0"))
    spend = {
        "settled_usd": "0.00000001",
        "reserved_usd": "0.20",
        "by_workspace": [{"workspace": "private-workspace"}],
        "complete": False,
    }
    billing = NS(
        current_personal_account=AsyncMock(return_value=account),
        current_personal_spend_summary=AsyncMock(return_value=spend),
    )
    monkeypatch.setitem(sys.modules, "app.services.billing", billing)
    view = _view()
    budget = await view["_budget"](101)
    billing.current_personal_account.assert_awaited_once_with()
    if payer != 101:
        assert budget is None
        billing.current_personal_spend_summary.assert_not_awaited()
        return
    billing.current_personal_spend_summary.assert_awaited_once_with()
    assert budget == {"used": "0,00000001", "reserved": "0,2", "limit": "без ограничения", "complete": False}
    summary = view["menu_summary"]({"budget": budget})
    assert "данные неполные" in summary and "private-workspace" not in summary


@pytest.mark.asyncio
@pytest.mark.parametrize("details", [False, True])
async def test_plan_uses_viewer_cycle_and_only_details_group_own_requests(monkeypatch, details):
    from contextlib import nullcontext
    from datetime import datetime, timedelta, timezone
    from unittest.mock import ANY

    from sqlalchemy import column, table

    cycle = table(
        "cycles", *(column(k) for k in ("plan_holder_user_id", "allowance_pool", "cycle_started_at", "cycle_ends_at"))
    )
    reservations = table(
        "reservations",
        *(
            column(k)
            for k in (
                "plan_holder_user_id",
                "actor_user_id",
                "cycle_id",
                "model_id",
                "dispatch_id",
                "credit_rate",
                "funding_class",
            )
        ),
    )
    state = table("states", column("dispatch_id"), column("actual_tokens"), column("status"))
    models = NS(
        LLMTokenAllowanceCycle=cycle, LLMTokenAllowanceReservation=reservations.c, LLMDispatchReservationState=state
    )
    for name in cycle.c.keys():
        setattr(cycle, name, cycle.c[name])
    for name in state.c.keys():
        setattr(state, name, state.c[name])
    policy = NS(
        resource_limits={"label": "Pro"},
        owned_workspace_limit_configured=False,
        search=None,
        token_policy=NS(unit="token", token_limit=0),
    )
    holder = AsyncMock(return_value=(object(), policy))
    active = NS(id=73, consumed_tokens=42, reserved_tokens=7, cycle_ends_at=datetime.now(timezone.utc))
    session = NS(scalar=AsyncMock(return_value=active), execute=AsyncMock(return_value=[("my-model", 3, Decimal(93))]))
    monkeypatch.setitem(
        sys.modules, "app.services.ai.plan_credits", NS(**runpy.run_path(str(ROOT / "app/services/ai/plan_credits.py")))
    )
    monkeypatch.setitem(sys.modules, "app.core.database", NS(async_session_maker=lambda: nullcontext(session)))
    monkeypatch.setitem(sys.modules, "app.models", models)
    monkeypatch.setitem(sys.modules, "app.services.tenancy.service_plan_policy", NS(_holder_policy=holder))
    monkeypatch.setitem(
        sys.modules,
        "app.services.ai.atomic_admission",
        NS(TOKEN_ALLOWANCE_POOL="tokens", TOKEN_CYCLE=timedelta(days=30)),
    )
    plan = await _view()["_plan"](101, details=details, metering=True)
    holder.assert_awaited_once_with(session, 101, now=ANY, lock_holder=False)
    cycle_sql = str(session.scalar.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "cycles.plan_holder_user_id = 101" in cycle_sql and "cycles.allowance_pool = 'tokens'" in cycle_sql
    assert plan["used"] == "0,042" and plan["limit"] == "0"
    assert plan["reserved"] == "0,007" and plan["remaining"] == "0" and "maximum" not in plan
    if not details:
        session.execute.assert_not_awaited()
        assert "models" not in plan
        return
    model_sql = str(session.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "reservations.plan_holder_user_id = 101" in model_sql and "reservations.actor_user_id = 101" in model_sql
    assert "reservations.cycle_id = 73" in model_sql and "states.actual_tokens IS NOT NULL" in model_sql
    assert "states.status IN ('settled', 'unresolved')" in model_sql
    assert "reservations.funding_class = 'platform'" in model_sql
    assert "sum(states.actual_tokens * reservations.credit_rate)" in model_sql
    assert plan["models"] == [("my-model · ×3", "0,093")]


@pytest.mark.parametrize("width,dark", [(1440, False), (390, True)])
def test_tariff_is_separate_from_account_and_not_in_workspace_menu_in_browser(width, dark):
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import expect, sync_playwright

    ctx = context("account")
    ctx.update(
        tab="tariff",
        account_limits_enabled=True,
        account_limits={"enabled": False, "plan": {"name": "Pro"}, "plan_status": "active"},
        workspaces=[
            NS(active=True, tenant=ctx["tenant"], role="viewer"),
            NS(active=False, tenant=NS(id=99, name="Соседнее пространство"), role="viewer"),
            NS(active=False, tenant=NS(id=100, name="Третье пространство"), role="viewer"),
            NS(active=False, tenant=NS(id=101, name="Четвёртое пространство"), role="viewer"),
        ],
    )
    html = environment().get_template("web/settings.html").render(**ctx)
    gets, posts = [], []

    def handle(route):
        request = route.request
        path = urlsplit(request.url).path
        if path == "/web/settings":
            route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            route.fulfill(path=ROOT / "app" / path[1:])
        elif path == "/web/settings/account/limits":
            gets.append(request.method)
            route.fulfill(json={"summary": "Pro · ИИ-кредиты: 42 / 100"})
        elif path == "/workspaces/select":
            posts.append((request.method, parse_qs(request.post_data)))
            route.fulfill(body="ok", content_type="text/html")
        else:
            route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.set_default_timeout(5000)
        page.route("**/*", handle)
        page.goto("http://fixture.test/web/settings?tab=tariff#account-tariff")
        page.evaluate("dark => document.documentElement.classList.toggle('dark',dark)", dark)
        tariff = page.locator(".settings-body > section").first
        expect(tariff).to_have_attribute("id", "account-tariff")
        expect(tariff.get_by_text("Действует", exact=True)).to_be_visible()
        expect(tariff.get_by_role("heading", name="Личный тариф · Pro")).to_be_visible()
        assert tariff.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if width < 768:
            page.locator(".shell-mobile-toggle").click()
        assert not gets
        page.locator(".shell-account-trigger:visible").click()
        menu = page.locator(".shell-account-panel:visible")
        expect(menu.locator(".shell-account-tariff")).to_have_count(0)
        expect(menu.get_by_role("link", name="Настройки аккаунта", exact=True)).to_be_visible()
        assert not gets
        expect(menu.locator(".shell-workspaces")).not_to_be_visible()
        toggle = menu.locator(".shell-workspace-switcher > summary")
        toggle.press("Enter")
        expect(menu.locator(".shell-workspaces")).to_be_visible()
        toggle.press("Escape")
        expect(toggle).to_be_focused()
        expect(menu.locator(".shell-workspaces")).not_to_be_visible()
        toggle.click()
        menu.get_by_role("button", name="Переключиться в пространство «Соседнее пространство»").click()
        page.wait_for_url("**/workspaces/select")
        assert posts == [("POST", {"_csrf": ["fixture-csrf"], "tenant_id": ["99"]})]
        browser.close()
