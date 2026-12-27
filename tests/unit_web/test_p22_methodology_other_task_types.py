"""DB-backed & Playwright verification for non-social task instruction sidebars and unified wizard steps."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from app.api.v2 import tasks as tasks_v2
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, TaskPlanRevision
from app.schemas.work_tasks import WorkTaskCreate
from app.services.task_execution_plans import methodology_snapshot_from_scenario
from tests.security.test_web_permissions import _client, _drop, _register

ROOT = Path(__file__).resolve().parents[2]


async def _seed_task_with_scenario(
    tenant_id: int,
    user,
    *,
    task_type: str,
    scenario_task_type: str,
    focus_options: list[str],
    title: str,
) -> int:
    with tenant_scope(tenant_id), permission_scope(user, member_grants=workspace_grants("owner")):
        scenario = await AgentScenario.objects.create(
            tenant_id=tenant_id,
            name=f"Сценарий {scenario_task_type}",
            task_type=scenario_task_type,
            thinking_effort="medium",
            content_types=["text"],
            analysis_types=[],
            scope={"focus_options": focus_options},
            base_prompt=f"Инструкция для {scenario_task_type}",
            is_active=True,
        )
        task = await tasks_v2.create_task(WorkTaskCreate(title=title))
        operation = {
            "mail": "correspondence.triage",
            "web": "web.analyze",
            "crm": "crm.read",
        }.get(task_type, "web.analyze")
        plan_doc = {
            "plan": {
                "task_type": task_type,
                "steps": [{"id": "s1", "operation": operation, "scenario_id": scenario.id}],
            },
            "methodology": {
                "scenarios": {str(scenario.id): methodology_snapshot_from_scenario(scenario)},
            },
        }
        async with async_session_maker() as session, session.begin():
            session.add(
                TaskPlanRevision(
                    tenant_id=tenant_id,
                    task_id=task.id,
                    revision=1,
                    scheduled_principal_id=user.id,
                    definition_encrypted=encrypt_pii(json.dumps(plan_doc, ensure_ascii=False)),
                )
            )
        return task.id


@pytest.mark.asyncio
async def test_other_task_types_render_consistent_methodology_sidebar_from_db():
    user = None
    tenant_id = None
    cases = [
        ("mail", "mail", ["urgent_requests", "commitments"], "Разбор входящей почты"),
        ("web", "documents", ["key_terms", "risks_discrepancies"], "Анализ договора"),
        ("web", "general", ["key_facts"], "Сводка по рынку"),
        ("crm", "crm", [], "Аудит сделок CRM"),
    ]
    pages: dict[str, str] = {}
    new_task_html = ""
    try:
        async with await _client() as client:
            user, tenant_id = await _register(client, "other_types")
            new_resp = await client.get("/web/tasks/new")
            assert new_resp.status_code == 200
            new_task_html = new_resp.text
            assert "<select" not in new_task_html.split("data-schedule-builder")[0]
            for task_type, sc_type, focus, title in cases:
                task_id = await _seed_task_with_scenario(
                    tenant_id,
                    user,
                    task_type=task_type,
                    scenario_task_type=sc_type,
                    focus_options=focus,
                    title=title,
                )
                resp = await client.get(f"/web/tasks/{task_id}?edit=1")
                assert resp.status_code == 200, (sc_type, resp.status_code)
                pages[sc_type] = resp.text

        def _make_handler(page_url: str, body: str):
            async def _serve(route):
                url = route.request.url.split("?", 1)[0]
                if url.startswith("https://task.test/static/"):
                    asset = ROOT / "app" / url.split("task.test/", 1)[1]
                    if asset.is_file():
                        await route.fulfill(path=asset)
                        return
                elif url == page_url:
                    await route.fulfill(body=body, content_type="text/html; charset=utf-8")
                    return
                await route.abort()

            return _serve

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE"))
            for sc_type, html in pages.items():
                page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
                await page.add_init_script("localStorage.setItem('theme', 'dark');")
                await page.route("**/*", _make_handler("https://task.test/web/tasks/mock", html))
                await page.goto("https://task.test/web/tasks/mock")
                await page.locator("[data-methodology-toggle]").click()
                panel = page.locator("#task-methodology-sidebar")
                await expect(panel).to_be_visible()
                await expect(panel.locator("textarea[name='base_prompt']")).to_have_value(f"Инструкция для {sc_type}")
                await expect(panel.locator("input[name='include_media'][role='switch']")).to_be_attached()
                if sc_type in ("mail", "documents", "general"):
                    toggle = panel.locator("[data-methodology-choice-toggle]")
                    await expect(toggle).to_have_attribute("aria-expanded", "false")
                    await toggle.click()
                    await expect(toggle).to_have_attribute("aria-expanded", "true")
                    pills = panel.locator("#tm-focus-choices > label.ui-choice-control")
                    await expect(pills).to_have_count(4)
                    first_box = await pills.first.bounding_box()
                    assert first_box["height"] <= 32, (sc_type, first_box)
                    assert first_box["width"] < 340, (sc_type, first_box)
                else:
                    await expect(panel.locator("#tm-focus-choices")).to_have_count(0)
                assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), sc_type
                await page.close()

            wpage = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            await wpage.add_init_script("localStorage.setItem('theme', 'dark');")
            await wpage.route("**/*", _make_handler("https://task.test/web/tasks/new", new_task_html))
            await wpage.goto("https://task.test/web/tasks/new")
            assert await wpage.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await wpage.get_by_role("button", name="Мастер настройки").click()
            await expect(wpage.locator("[data-task-step='type'] .sc-choice-circle")).to_have_count(5)
            await wpage.locator("[data-task-step='type'] label", has_text="Мониторинг соцсетей").click()
            await wpage.locator("[data-task-step='type'] [data-task-next]").click()
            await expect(wpage.locator("[data-task-step='platform']")).to_be_visible()
            assert await wpage.evaluate("document.documentElement.scrollWidth <= innerWidth")
            first_platform = wpage.locator("[data-task-step='platform'] input[name='platforms']").first
            if await first_platform.count() > 0:
                if not await first_platform.is_checked():
                    await wpage.locator("[data-task-step='platform'] label.ui-choice-control").first.click()
                await wpage.locator("[data-task-step='platform'] [data-task-next]").click()
                await expect(wpage.locator("[data-task-step='sources']")).to_be_visible()
                await expect(wpage.locator("[data-task-step='sources'] .task-sources-group")).to_be_visible()
                await expect(wpage.locator("[data-task-step='sources'] .ui-choice-with-input")).to_be_attached()
                assert await wpage.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await wpage.close()
            await browser.close()
    finally:
        await _drop(user, tenant_id)


def test_wizard_templates_use_shared_controls_and_no_raw_selects():
    quick = (ROOT / "app/web/templates/web/task_quick_create.html").read_text(encoding="utf-8")
    auto = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
    social = (ROOT / "app/web/templates/web/_social_fields.html").read_text(encoding="utf-8")

    assert "<select" not in quick
    assert "<select" not in auto
    assert 'class="task-sources-group"' in social
    assert "ui-choice-with-input" in social
    assert 'textarea class="ui-control task-editor-input" name="usernames"' not in social
