"""Account menu and payer projection, using synthetic data with no app bootstrap or database."""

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
    assert "data-account-summary" in html and "foreign-plan" not in html
    assert ('href="/admin/"' in html) == (mode == "operator")
    assert ("data-invite-open" in html) == (mode == "owner-team")
    assert 'action="/web/logout"' in html and 'href="/web/settings/telegram-accounts"' in html
    switcher = html.split('<details class="shell-workspace-switcher"', 1)[1].split("</details>", 1)[0]
    assert "open" not in switcher.split(">", 1)[0]
    assert 'action="/workspaces/new"' in switcher
    if ctx["tenant"]:
        assert 'href="/web/settings?tab=account#account-tariff"' in html
        assert 'action="/workspaces/select"' in switcher and 'name="tenant_id" value="99"' in switcher
        assert "&lt;other&gt;" in switcher and switcher.count('name="_csrf" value="fixture-csrf"') == 2
    else:
        assert 'href="/settings?tab=account#account-tariff"' in html and 'href="/web/invite"' in switcher


def test_account_tariff_does_not_substitute_workspace_plan_or_missing_spend():
    ctx = context("account")
    ctx["tenant"].plan = "foreign-plan"
    html = environment().get_template("web/settings.html").render(**ctx)
    assert 'id="account-tariff"' in html and "Личные лимиты не подключены" in html
    assert "foreign-plan" not in html and "data-account-summary" not in html
    assert "Списано" not in html and "без ограничения" not in html


def test_model_usage_stays_in_details_and_does_not_become_a_model_limit():
    data = {
        "plan": {
            "name": "Pro",
            "days": 30,
            "used": "54",
            "limit": "80",
            "reserved": "12",
            "until": "16.12.2026 12:00",
            "models": [("<private-model>", "41")],
        }
    }
    summary = _view()["menu_summary"](data)
    assert "54 / 80" in summary and "private-model" not in summary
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
        *(column(k) for k in ("plan_holder_user_id", "actor_user_id", "cycle_id", "model_id", "dispatch_id")),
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
        token_policy=NS(unit="token", token_limit=0),
    )
    holder = AsyncMock(return_value=(object(), policy))
    active = NS(id=73, consumed_tokens=42, reserved_tokens=7, cycle_ends_at=datetime.now(timezone.utc))
    session = NS(scalar=AsyncMock(return_value=active), execute=AsyncMock(return_value=[("my-model", Decimal(31))]))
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
    assert plan["used"] == "42" and plan["limit"] == "0"
    if not details:
        session.execute.assert_not_awaited()
        assert "models" not in plan
        return
    model_sql = str(session.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "reservations.plan_holder_user_id = 101" in model_sql and "reservations.actor_user_id = 101" in model_sql
    assert "reservations.cycle_id = 73" in model_sql and "states.actual_tokens IS NOT NULL" in model_sql
    assert "states.status = 'settled'" in model_sql
    assert plan["models"] == [("my-model", "31")]
