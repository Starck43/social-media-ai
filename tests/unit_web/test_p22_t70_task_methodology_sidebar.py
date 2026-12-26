"""P22-T70 Playwright/Chromium & template contract tests for task methodology sidebar, drift banner, revision popover & rollback confirm."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from app.core.analysis_constants import BUSINESS_TOPIC_PRESETS
from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
from app.services.ai.scenario_capabilities import social_analysis_catalog, task_type_focus_catalog
from app.types import ThinkingEffort
from app.web.scenarios import INTENT_PRESETS, SENTIMENT_PRESETS, TOXICITY_LEVELS, _extract_visual_scope

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


class _FakePerms:
    is_superuser_role = False
    can_open_chat = True
    is_owner = True
    workspace_role = "owner"

    def can_manage_workspace(self, tenant_id: int) -> bool:
        return True

    def can(self, resource: str, action: str) -> bool:
        return True


class _FakeUser:
    id = 1
    username = "owner"
    first_name = "Owner"
    role = None

    def has_admin_access(self) -> bool:
        return False


def _jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"),
        extensions=["jinja2.ext.do"],
        autoescape=True,
    )
    env.globals["static_v"] = lambda path: f"/static/{path}"
    env.globals["url_for"] = lambda name, **kw: f"/static/{kw.get('path', '')}"
    env.globals["section"] = "tasks"
    env.globals["csrf"] = "csrf-token-70"
    env.globals["flashes"] = []
    env.globals["workspaces"] = []
    env.globals["memberships"] = []
    env.globals["nav"] = []
    env.globals["member_level"] = None
    env.globals["user"] = _FakeUser()
    env.globals["tenant"] = SimpleNamespace(id=1, name="Workspace")
    env.globals["request"] = SimpleNamespace(query_params={"edit": "1"})
    env.globals["pending_approvals_count"] = 0
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.filters["ui_label"] = str
    env.globals["icon"] = env.get_template("web/_macros.html").module.icon
    return env


def _build_offline_html(rendered: str, *, include_scenario_js: bool = False) -> str:
    """Wrap rendered page body with local CSS/JS and #ui-confirm without external CDN dependencies."""
    ui_css = (ROOT / "app/static/css/ui.css").read_text(encoding="utf-8")
    list_css = (ROOT / "app/static/css/task-list.css").read_text(encoding="utf-8")
    editor_css = (ROOT / "app/static/css/task-editor.css").read_text(encoding="utf-8")
    sc_css = (ROOT / "app/static/css/scenarios.css").read_text(encoding="utf-8") if include_scenario_js else ""
    shell_js = (ROOT / "app/static/js/shell.js").read_text(encoding="utf-8")
    confirm_js = (ROOT / "app/static/js/ui-confirm.js").read_text(encoding="utf-8")
    sidebar_js = (ROOT / "app/static/js/task-methodology-sidebar.js").read_text(encoding="utf-8")
    body = rendered.split("<body", 1)[1].split(">", 1)[1].rsplit("</body>", 1)[0]
    body = body.replace('src="https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js"', "")
    return (
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        f"<style>{ui_css}\n{list_css}\n{editor_css}\n{sc_css}</style>"
        "</head><body class='ui-shell' data-shell-section='tasks'>"
        f"{body}"
        f"<script>{shell_js}</script>"
        f"<script>{confirm_js}</script>"
        f"<script>{sidebar_js}</script>"
        "</body></html>"
    )


def _render_task_detail_with_sidebar() -> str:
    env = _jinja_env()
    draft = ScenarioDraft(
        name="Мониторинг отзывов",
        task_type="social",
        thinking_effort="medium",
        is_active=True,
        content_types=ScenarioBuilder.content_types_for_media(True),
        analysis_types=["sentiment", "toxicity"],
        scope={
            "prompt_variables": ["platform"],
            "sentiment": {"categories": ["negative", "positive"]},
            "toxicity": {"level": "medium", "threshold": 0.65},
        },
        base_prompt="Анализируй отзывы клиентов в публикациях.",
        text_llm_model_id=10,
    )
    methodology_panel = {
        "scenario_id": 5,
        "scenario_name": "Мониторинг отзывов",
        "scenario_exists": True,
        "scenario_is_active": True,
        "current_revision": 3,
        "is_task_override": True,
        "drift": {
            "scenario_id": 5,
            "scenario_name": "Мониторинг отзывов",
            "show_banner": True,
            "diff_tags": ["промпт", "глубина"],
            "diff_summary": "промпт, глубина",
            "is_task_override": False,
        },
        "draft": draft,
        "selected_model_id": 10,
        "model_options": [
            ("10", "Gemini Flash", "По тарифу · Текст, фото и видео"),
            ("11", "GPT-4o mini", "Своя · Текст и фото (без видео)"),
        ],
        "model_limitation_note": "",
        "thinking_efforts": [{"value": e.value, "label": e.label, "hint": e.hint} for e in ThinkingEffort.ordered()],
        "social_catalog": social_analysis_catalog(),
        "focus_catalog": task_type_focus_catalog(),
        "visual_scope": _extract_visual_scope(draft.scope),
        "visual_scope_meta": {
            "sentiment": list(SENTIMENT_PRESETS),
            "businessTopics": list(BUSINESS_TOPIC_PRESETS),
            "toxicityLevels": list(TOXICITY_LEVELS),
            "intents": list(INTENT_PRESETS),
        },
        "revisions": [
            {
                "revision": 3,
                "created_at": "2026-12-12T18:00:00+00:00",
                "is_current": True,
                "source": "task_override",
                "origin_label": "правка в задаче",
                "actor_username": "owner",
                "is_task_override": True,
                "rolled_back_from": None,
                "diff_tags": ["промпт"],
                "scenario_name": "Мониторинг отзывов",
                "thinking_effort": "medium",
            },
            {
                "revision": 2,
                "created_at": "2026-12-12T16:00:00+00:00",
                "is_current": False,
                "source": "scenario_sync",
                "origin_label": "сценарий",
                "actor_username": "owner",
                "is_task_override": False,
                "rolled_back_from": None,
                "diff_tags": ["модель", "глубина"],
                "scenario_name": "Мониторинг отзывов",
                "thinking_effort": "high",
            },
            {
                "revision": 1,
                "created_at": "2026-12-12T14:00:00+00:00",
                "is_current": False,
                "source": "initial",
                "origin_label": "правка в задаче",
                "actor_username": "owner",
                "is_task_override": False,
                "rolled_back_from": None,
                "diff_tags": ["начальная версия"],
                "scenario_name": "Мониторинг отзывов",
                "thinking_effort": "low",
            },
        ],
        "can_update_scenario": True,
        "can_create_scenario": True,
        "other_linked_tasks": [
            {"id": 99, "title": "Связанная задача #99", "status_label": "В работе", "is_task_override": False}
        ],
    }
    task = {
        "id": 70,
        "title": "Мониторинг отзывов VK",
        "description": "Проверка карточки и боковой панели методики",
        "status": "in_progress",
        "status_label": "В работе",
        "priority": "medium",
        "priority_label": "Обычный",
        "visibility": "private",
        "visibility_label": "Личная",
        "version": 4,
        "assignee_id": None,
        "timezone": "UTC",
        "recurrence": None,
        "due_at": None,
        "due_date": None,
        "due_input": "",
        "due_time_input": "",
        "can_share": False,
        "has_scenario": True,
        "scenario_name": "Мониторинг отзывов",
        "run_revision": 3,
        "plan_values": {"task_type": "social", "platforms": ["vk"], "scenario_id": 5},
        "editor_draft": {},
        "source_names": ["Группа VK"],
        "task_type_label": "Мониторинг соцсетей",
        "platform_label": "ВКонтакте",
        "trigger": None,
        "participants": [],
        "commitment": {"is_commitment": False},
    }
    actions = {
        "actions": [{"reference": "edit", "label": "Редактировать"}],
        "pending_decisions": [],
        "latest_run": None,
    }
    return env.get_template("web/task_hub_detail.html").render(
        perms=_FakePerms(),
        csrf="csrf-token-70",
        task=task,
        actions=actions,
        receipts=[],
        automation={
            "platforms": {"vk": "ВКонтакте"},
            "source_types": {},
            "sources": [],
            "scenarios": [(5, "Мониторинг отзывов")],
        },
        methodology_panel=methodology_panel,
        members=[],
        digest_link=None,
        edit_step="main",
        form_values={},
        form_error=None,
        embedded_editor=False,
        setup_saved=False,
        run_key="rk-70",
        can_manage=True,
    )


def test_task_methodology_sidebar_interactions_in_chromium():
    rendered = _render_task_detail_with_sidebar()
    assert "Сценарий обновлён" in rendered
    assert "Применить обновление" in rendered
    assert "Изменён для задачи" in rendered
    assert "Сохранить как новый сценарий" in rendered
    assert "Версия v3" in rendered
    assert "<select" not in rendered.split('id="task-methodology-sidebar"')[1].split("</aside>")[0]

    html = _build_offline_html(rendered)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.set_content(html, wait_until="domcontentloaded")

        # 1. Right sidebar visible, collapsible and expandable
        sidebar = page.locator("[data-methodology-sidebar]")
        toggle_btn = page.locator("[data-methodology-toggle]")
        expect(sidebar).to_be_hidden()
        toggle_btn.click()
        expect(sidebar).to_be_visible()
        expect(toggle_btn).to_have_attribute("aria-expanded", "true")

        page.locator("[data-methodology-close]").click()
        expect(sidebar).to_be_hidden()
        expect(toggle_btn).to_have_attribute("aria-expanded", "false")

        toggle_btn.click()
        expect(sidebar).to_be_visible()
        expect(toggle_btn).to_have_attribute("aria-expanded", "true")

        # 2. Thinking effort slider updates hidden input & badge
        effort_badge = page.locator("[data-effort-badge]")
        expect(effort_badge).to_have_text("Сбалансированный")
        page.locator("[data-effort-stop='2']").click()
        expect(effort_badge).to_have_text("Глубокий")
        assert page.locator("[data-effort-input]").input_value() == "high"

        # 3. Ownership radio cards toggle other_linked_tasks list
        other_sync = page.locator("[data-other-tasks-sync]")
        expect(other_sync).to_be_hidden()
        page.locator("[data-save-mode-card='update_scenario']").click()
        expect(other_sync).to_be_visible()
        page.locator("[data-save-mode-card='task_override']").click()
        expect(other_sync).to_be_hidden()

        # 4. Analysis direction checkbox reveals/hides contextual subblock
        topics_block = page.locator("[data-scope-block='topics']")
        expect(topics_block).to_be_hidden()
        page.locator("[data-methodology-choice-toggle]").first.click()
        page.locator("[data-analysis-pill='topics'] label").click()
        expect(topics_block).to_be_visible()

        # 5. Revision popover opens and rollback triggers #ui-confirm modal (cancel vs accept)
        page.evaluate("""() => {
                window.__rollbackSubmitted = false;
                const form = document.querySelector('[data-rollback-btn="1"]')?.closest('form');
                if (form) {
                    form.addEventListener('submit', (e) => {
                        e.preventDefault();
                        window.__rollbackSubmitted = true;
                    });
                }
            }""")
        page.locator("[data-revision-trigger]").click()
        rev_menu = page.locator(".task-rev-menu")
        expect(rev_menu).to_be_visible()
        expect(page.locator("[data-revision-item='1']")).to_be_visible()

        page.locator("[data-rollback-btn='1']").click()
        confirm_dialog = page.locator("#ui-confirm")
        expect(confirm_dialog).to_be_visible()
        expect(page.locator("#ui-confirm-title")).to_contain_text("Вернуться к версии v1?")
        page.locator("[data-confirm-cancel]").click()
        expect(confirm_dialog).to_be_hidden()
        assert page.evaluate("() => window.__rollbackSubmitted") is False

        page.locator("[data-revision-trigger]").click()
        expect(rev_menu).to_be_visible()
        page.locator("[data-rollback-btn='1']").click()
        expect(confirm_dialog).to_be_visible()
        page.locator("[data-confirm-accept]").click()
        expect(confirm_dialog).to_be_hidden()
        assert page.evaluate("() => window.__rollbackSubmitted") is True

        browser.close()


def test_scenario_wizard_variant_a_sync_panel_contract():
    from app.services.ai.scenario_models import select_models_for_scenario
    from app.services.ai.scenario_prompt_composer import prompt_specs_for_ui
    from app.types import ScenarioTaskType

    env = _jinja_env()
    env.globals["section"] = "scenarios"
    env.globals["request"] = SimpleNamespace(query_params={})
    draft = ScenarioDraft(
        name="Мониторинг отзывов",
        task_type="social",
        thinking_effort="medium",
        is_active=True,
        content_types=ScenarioBuilder.content_types_for_media(True),
        analysis_types=["sentiment"],
        scope={"prompt_variables": ["platform"], "sentiment": {"categories": ["negative", "positive"]}},
        base_prompt="Анализируй отзывы.",
    )
    sel = select_models_for_scenario([], include_media=True)
    task_types = [
        {"value": t.value, "label": t.label, "description": t.description} for t in ScenarioTaskType.ordered()
    ]
    efforts = [{"value": e.value, "label": e.label, "hint": e.hint} for e in ThinkingEffort.ordered()]
    social_catalog = social_analysis_catalog()
    focus_catalog = task_type_focus_catalog()
    visual_scope = _extract_visual_scope(draft.scope)
    visual_scope_meta = {
        "sentiment": list(SENTIMENT_PRESETS),
        "businessTopics": list(BUSINESS_TOPIC_PRESETS),
        "toxicityLevels": list(TOXICITY_LEVELS),
        "intents": list(INTENT_PRESETS),
    }
    sync_tasks = [
        {
            "id": 101,
            "name": "Задача 1",
            "status_label": "В работе",
            "href": "/web/tasks/101",
            "is_canonical": True,
            "can_edit": True,
            "is_task_override": False,
            "revision": 2,
        },
        {
            "id": 102,
            "name": "Задача 2",
            "status_label": "Ожидает",
            "href": "/web/tasks/102",
            "is_canonical": True,
            "can_edit": False,
            "is_task_override": True,
            "revision": 1,
        },
    ]
    editor_config = {
        "create": False,
        "scenarioId": 5,
        "initialTemplateSlug": "",
        "isDuplicateDraft": False,
        "duplicateFromName": "",
        "taskType": "social",
        "includeMedia": True,
        "selectedModelId": "",
        "thinkingEffort": "medium",
        "selectedPromptVariables": ["platform"],
        "selectedFocusOptions": [],
        "selectedAnalysisTypes": ["sentiment"],
        "visualScope": visual_scope,
        "visualScopeMeta": visual_scope_meta,
        "models": [],
        "initialLimitationNote": "",
        "promptSpecs": prompt_specs_for_ui(),
        "taskTypeLabels": {t["value"]: t["label"] for t in task_types},
        "taskTypeDescriptions": {t["value"]: t["description"] for t in task_types},
        "effortHints": {e["value"]: e["hint"] for e in efforts},
        "effortLabels": {e["value"]: e["label"] for e in efforts},
        "socialPlatforms": social_catalog["platforms"],
        "availableVariables": ScenarioBuilder.base_variables(),
        "templates": [],
    }
    html = env.get_template("web/scenario_wizard.html").render(
        perms=_FakePerms(),
        csrf="csrf-token-70",
        create=False,
        scenario_id=5,
        initial_template_slug=None,
        duplicate_from_name=None,
        can_delete=True,
        show_preview_step=False,
        usage={"total": 2, "tasks": sync_tasks},
        canonical_sync_tasks=sync_tasks,
        draft=draft,
        selected_model_id=None,
        task_types=task_types,
        task_type_options=[(t["value"], t["label"], t["description"]) for t in task_types],
        thinking_efforts=efforts,
        effort_options=[(e["value"], e["label"], e["hint"]) for e in efforts],
        model_options=[],
        social_catalog=social_catalog,
        focus_catalog=focus_catalog,
        prompt_specs=editor_config["promptSpecs"],
        base_templates=[],
        visual_scope=visual_scope,
        visual_scope_meta=visual_scope_meta,
        llm_models=[],
        model_selection=sel,
        editor_config=editor_config,
        pretty_json=lambda v: "{}",
    )
    assert "data-scenario-sync-panel" in html
    assert "Применить изменения к активным задачам (2)" in html
    assert 'data-sync-task-checkbox="101"' in html
    assert 'data-sync-task-checkbox="102"' in html
    assert "нет прав на изменение" in html
    assert "своя версия" in html
