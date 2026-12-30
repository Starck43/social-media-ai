"""Source-only credit projections and the real picker in offline Chromium."""

from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import ANY, AsyncMock

import pytest
from sqlalchemy import Column, Integer, MetaData, Table
from sqlalchemy.orm import registry

from tests.shared.settings_layout_fixtures import environment
from tests.source_import_isolation import load_isolated_source

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _view(**imports):
    credits = load_isolated_source("credit_rates", ROOT / "app/services/ai/plan_credits.py")
    return load_isolated_source(
        "credit_projection", ROOT / "app/web/account_limits.py", {"app.services.ai.plan_credits": credits, **imports}
    )


def _table(name, fields):
    columns = [Column("row_id", Integer, primary_key=True), *(Column(key) for key in fields.split())]
    model = type(name, (), {})
    registry().map_imperatively(model, Table(name, MetaData(), *columns))
    return model


def test_exact_credit_boundaries_and_refresh():
    view = _view()
    near = view._balance(100_000, 92_999, 2_001)
    assert near["remaining"] == "5" and near["progress"] == 95_000 and "5%" in near["warning"]
    over = view._balance(99, 104, 2)
    assert over["remaining"] == "0" and over["used"] == "0,104" and over["progress"] == 99
    unlimited = view._balance(None, 42, 0)
    assert unlimited["remaining"] == "без ограничения" and "maximum" not in unlimited
    template = environment().get_template("web/_account_tariff.html")
    html = template.render(account_limits={"plan": dict(near, name="Pro", days=30)})
    assert "Период начнётся с первого запроса" in html and "UTC" not in html
    assert 'value="95000" max="100000"' in html and "92,999" in html and "2,001" in html
    html = template.render(account_limits={"plan": {"name": "Pro"}, "enabled": True})
    assert "Данные об ИИ-кредитах недоступны" in html and "без ограничения" not in html and "<progress" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", [8, 9])
async def test_workspace_sponsor_is_checked_before_showing_any_balance(holder):
    session = NS(scalar=AsyncMock(return_value=None))
    policy = NS(
        resource_limits={"label": "Starter"},
        owned_workspace_limit_configured=False,
        token_policy=NS(unit="token", token_limit=1_000_000),
    )
    resolve = AsyncMock(return_value=NS(plan_holder_user_id=holder, policy=policy))
    view = _view(
        **{
            "app.core.database": NS(async_session_maker=lambda: nullcontext(session)),
            "app.services.tenancy.service_plan_policy": NS(resolve_holder_context=resolve),
            "app.services.ai.atomic_admission": NS(TOKEN_CYCLE=timedelta(days=30), TOKEN_ALLOWANCE_POOL="managed"),
            "app.models": NS(
                LLMDispatchReservationState=None,
                LLMTokenAllowanceReservation=None,
                LLMTokenAllowanceCycle=_table(
                    "cycles", "plan_holder_user_id allowance_pool cycle_started_at cycle_ends_at"
                ),
            ),
        }
    )
    result = await view._plan(8, details=False, metering=True, tenant_id=11)
    resolve.assert_awaited_once_with(session, 11, 8, now=ANY)
    if holder == 8:
        session.scalar.assert_awaited_once()
        assert result["remaining"] == "1 000" and result["used"] == "0" and "until" not in result
    else:
        session.scalar.assert_not_awaited()
        assert result == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("metering", [True, False])
async def test_provider_usage_is_grouped_without_price_or_cross_owner_rows(metering):
    session = NS(execute=AsyncMock(return_value=[(38, "api-model", 0), (41, "other", 1234)]))
    models = NS(
        LLMAttempt=_table(
            "attempts", "tenant_id created_at model_id llm_model_row_id provider_name prompt_tokens completion_tokens"
        ),
        LLMModel=_table("models", "id model_id provider_id owner_user_id"),
        LLMProvider=_table("providers", "id name owner_user_id"),
        LLMDispatchReservationState=_table("states", "dispatch_id status actual_tokens"),
        LLMTokenAllowanceReservation=_table(
            "reservations",
            "model_row_id model_id dispatch_id tenant_id actor_user_id plan_holder_user_id funding_class created_at",
        ),
    )
    view = _view(**{"app.core.database": NS(async_session_maker=lambda: nullcontext(session)), "app.models": models})
    result = await view._provider_usage(8, 11, metering=metering)
    assert result == {(38, "api-model"): "0", (41, "other"): "1 234"}
    session.execute.assert_awaited_once()
    query = str(session.execute.await_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "tenant_id = 11" in query and "GROUP BY" in query and "cost" not in query
    if metering:
        assert "actor_user_id = 8" in query and "plan_holder_user_id = 8" in query
        assert "funding_class = 'personal'" in query and "states.status IN ('settled', 'unresolved')" in query
        assert "actual_tokens IS NOT NULL" in query and "credit_rate" not in query
    else:
        assert "models.owner_user_id = 8" in query and "providers.owner_user_id = 8" in query
        assert "prompt_tokens IS NOT NULL" in query and "completion_tokens IS NOT NULL" in query


def _picker(mode):
    view = _view()
    models = [
        dict(
            id=key,
            source=source,
            name=f"Model {key}",
            model_id=str(key),
            provider_name="Example",
            is_active=True,
            analyze=["text"],
            source_label=source,
            capability_label="Текст",
            efforts={"low": "Низкая", "high": "Высокая"} if key == 1 else {},
            description="",
        )
        for key, source in [(1, "platform"), (2, "personal"), (3, "personal")]
    ]
    plan = dict(view._balance(10_000, 1_004, 2_000), until="13.01.2027 11:45")
    limits = dict(
        enabled=True,
        rates=dict(view.__isolated_imports__["app.services.ai.plan_credits"].EFFORT_RATES),
        plan=plan,
        personal={2: "5 678", 3: None},
    )
    picker = (
        environment().get_template("web/_model_picker.html").module.model_picker(models, 1, "high", mode, limits=limits)
    )
    css = "".join(
        (ROOT / f"app/static/css/{name}.css").read_text() for name in ("theme", "ui", "model-picker", "task-editor")
    )
    js = (ROOT / "app/static/js/model-picker.js").read_text()
    return f"""<!DOCTYPE html><meta name="viewport" content="width=device-width, initial-scale=1">
    <style>{css}</style><body><form class="task-methodology-panel" style="position:relative;margin-top:{'540px' if mode=='chat' else '1rem'}">
    {picker}</form><script>{js}</script></body>"""


@pytest.mark.parametrize(
    "mode, width, dark", [("chat", 1120, False), ("chat", 375, True), ("scenario", 375, False), ("task", 1120, True)]
)
def test_switching_model_and_effort_replaces_visible_balance(mode, width, dark):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runtime, runtime.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": width, "height": 850}, has_touch=width < 400)
        page.set_default_timeout(3500)
        page.set_content(_picker(mode))
        page.evaluate("value => document.documentElement.classList.toggle('dark', value)", dark)
        picker = page.locator("[data-chat-model-picker]")
        picker.locator("summary").press("Enter")
        status = picker.get_by_role("status")
        bar = status.get_by_role("progressbar", name="ИИ-кредиты с учётом резерва")
        expect(bar).to_have_attribute("value", "3004")
        expect(bar).to_have_attribute("max", "10000")
        expect(status).to_contain_text("Осталось 6,996")
        expect(status).to_contain_text("13.01.2027 11:45 UTC")
        expect(status).to_contain_text("×3")
        assert status.evaluate("el => el.scrollWidth <= el.clientWidth")
        if mode == "chat":
            picker.evaluate(
                """el => el.dispatchEvent(new CustomEvent('model-picker:saved', {
                    bubbles: true, detail: {model_id: 1, effort: 'low', attachment_policy: {}}
                }))"""
            )
            picker.locator("summary").press("Enter")
        else:
            picker.evaluate(
                "el => el.dispatchEvent(new CustomEvent('model-picker:effort', {bubbles:true,detail:'low'}))"
            )
        expect(status).to_contain_text("×1")
        picker.locator('[data-id="2"]').focus()
        if mode != "chat":
            picker.locator('[data-id="2"]').press("Enter")
            expect(picker.locator('input[name="llm_model_id"]')).to_have_value("2")
            expect(picker.locator("summary")).to_contain_text("Свой ключ")
            picker.locator("summary").press("Enter")
        expect(status).to_contain_text("5 678")
        expect(bar).not_to_be_visible()
        assert "6,996" not in status.inner_text()
        picker.locator('[data-id="3"]').focus()
        expect(status).to_contain_text("Нет данных о расходе от провайдера")
        assert "5 678" not in status.inner_text()
        picker.locator('[data-id=""]').focus()
        expect(status).to_contain_text("Автовыбор")
        expect(bar).not_to_be_visible()
        picker.locator('[data-id=""]').press("Escape")
        expect(picker.locator("summary")).to_be_focused()


@pytest.mark.parametrize("width, dark", [(1120, False), (375, True)])
def test_chat_picker_popover_does_not_shift_when_previewing_auto_vs_models(width, dark):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runtime, runtime.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": width, "height": 850}, has_touch=width < 400)
        page.set_default_timeout(3500)
        page.set_content(_picker("chat"))
        page.evaluate("value => document.documentElement.classList.toggle('dark', value)", dark)
        picker = page.locator("[data-chat-model-picker]")
        picker.locator("summary").click()
        popover = picker.locator(".chat-model-popover")
        credits = picker.locator(".chat-model-credits")
        auto_row = picker.locator('[data-id=""]')

        def measure():
            return (
                popover.bounding_box(),
                credits.bounding_box(),
                auto_row.bounding_box(),
            )

        base_pop, base_cred, base_auto = measure()
        for model_id in ("", "1", "2", "3", ""):
            option = picker.locator(f'[data-id="{model_id}"]')
            if width >= 478:
                option.hover()
            else:
                option.focus()
            pop, cred, auto_box = measure()
            assert abs(pop["y"] - base_pop["y"]) <= 1, f"Popover jumped for {model_id!r}: {base_pop} -> {pop}"
            assert abs(pop["height"] - base_pop["height"]) <= 1, f"Popover height changed: {base_pop} -> {pop}"
            assert abs(cred["height"] - base_cred["height"]) <= 1, f"Footer height changed: {base_cred} -> {cred}"
            assert abs(auto_box["y"] - base_auto["y"]) <= 1, f"Option row shifted: {base_auto} -> {auto_box}"
