"""P22-T68 Playwright/Chromium & template contract tests for visual scope controls, sliders, styles & admin sync."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from app.core.analysis_constants import BUSINESS_TOPIC_PRESETS
from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
from app.services.ai.scenario_capabilities import social_analysis_catalog, task_type_focus_catalog
from app.services.ai.scenario_models import select_models_for_scenario
from app.services.ai.scenario_prompt_composer import prompt_specs_for_ui
from app.types import AnalysisType, ScenarioTaskType, ThinkingEffort
from app.web.scenarios import INTENT_PRESETS, SENTIMENT_PRESETS, TOXICITY_LEVELS, _extract_visual_scope

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


class _FakePerms:
    def __init__(self, *, create: bool = True, update: bool = True, delete: bool = True, superuser: bool = False):
        self._create = create
        self._update = update
        self._delete = delete
        self.is_superuser_role = superuser
        self.can_open_chat = True
        self.is_owner = True
        self.workspace_role = "owner"

    def can_manage_workspace(self, tenant_id: int) -> bool:
        return True

    def can(self, resource: str, action: str) -> bool:
        if resource == "agentscenario" and action == "create":
            return self._create
        if resource == "agentscenario" and action == "update":
            return self._update
        if resource == "agentscenario" and action == "delete":
            return self._delete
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
    env.globals["section"] = "scenarios"
    env.globals["csrf"] = "csrf-token-68"
    env.globals["flashes"] = []
    env.globals["workspaces"] = []
    env.globals["memberships"] = []
    env.globals["nav"] = []
    env.globals["member_level"] = None
    env.globals["user"] = _FakeUser()
    env.globals["tenant"] = SimpleNamespace(id=1, name="Workspace")
    env.globals["request"] = SimpleNamespace(query_params={})
    env.globals["pending_approvals_count"] = 0
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.filters["ui_label"] = str
    env.globals["icon"] = env.get_template("web/_macros.html").module.icon
    return env


def _render_editor(
    *,
    create: bool = False,
    scenario_id: int | None = 8,
    usage: dict | None = None,
    duplicate_from_name: str | None = None,
) -> str:
    env = _jinja_env()
    draft = ScenarioDraft(
        name="Мониторинг упоминаний бренда (копия 1)" if duplicate_from_name else "Мониторинг упоминаний бренда",
        description="Отслеживание упоминаний бренда, анализ контекста и тональности",
        task_type="social",
        thinking_effort="medium",
        is_active=True,
        content_types=ScenarioBuilder.content_types_for_media(True),
        analysis_types=["sentiment", "topics", "keywords", "toxicity", "intent"],
        scope={
            "prompt_variables": ["platform", "source_name"],
            "sentiment": {"categories": ["negative", "neutral", "positive"]},
            "topics": {
                "max_topics": 6,
                "preset_topics": ["Цены и тарифы", "Доставка и сроки"],
                "custom_topics": ["Возвраты"],
            },
            "keywords": {"max_keywords": 20, "custom_keywords": ["скидка", "брак"]},
            "toxicity": {"level": "medium", "threshold": 0.65},
            "intent": {"intent_types": ["purchase", "complaint"], "custom_intents": ["Партнёрство"]},
            "event_based": True,
            "relevance_filter": True,
            "min_confidence": 0.75,
        },
        base_prompt="Проанализируй упоминания бренда в публикациях и выдели ключевые проблемы.",
    )
    sel = select_models_for_scenario([], include_media=draft.include_media)
    task_types = [
        {"value": t.value, "label": t.label, "description": t.description} for t in ScenarioTaskType.ordered()
    ]
    efforts = [{"value": e.value, "label": e.label, "hint": e.hint} for e in ThinkingEffort.ordered()]
    social_catalog = social_analysis_catalog()
    focus_catalog = task_type_focus_catalog()
    prompt_specs = prompt_specs_for_ui()
    visual_scope = _extract_visual_scope(draft.scope)
    visual_scope_meta = {
        "sentiment": list(SENTIMENT_PRESETS),
        "businessTopics": list(BUSINESS_TOPIC_PRESETS),
        "toxicityLevels": list(TOXICITY_LEVELS),
        "intents": list(INTENT_PRESETS),
    }
    editor_config = {
        "create": create,
        "scenarioId": scenario_id,
        "initialTemplateSlug": "",
        "isDuplicateDraft": bool(duplicate_from_name),
        "duplicateFromName": duplicate_from_name or "",
        "taskType": draft.task_type,
        "includeMedia": draft.include_media,
        "selectedModelId": "",
        "thinkingEffort": draft.thinking_effort,
        "selectedPromptVariables": draft.prompt_variables,
        "selectedFocusOptions": [],
        "selectedAnalysisTypes": list(draft.analysis_types),
        "visualScope": visual_scope,
        "visualScopeMeta": visual_scope_meta,
        "models": [],
        "initialLimitationNote": "",
        "promptSpecs": prompt_specs,
        "taskTypeLabels": {t["value"]: t["label"] for t in task_types},
        "taskTypeDescriptions": {t["value"]: t["description"] for t in task_types},
        "effortHints": {e["value"]: e["hint"] for e in efforts},
        "effortLabels": {e["value"]: e["label"] for e in efforts},
        "socialPlatforms": social_catalog["platforms"],
        "availableVariables": ScenarioBuilder.base_variables(),
        "templates": [],
    }
    return env.get_template("web/scenario_wizard.html").render(
        perms=_FakePerms(),
        csrf="csrf-token-68",
        create=create,
        scenario_id=scenario_id,
        duplicate_from_name=duplicate_from_name,
        can_delete=True,
        usage=usage,
        draft=draft,
        selected_model_id=None,
        show_preview_step=False,
        task_types=task_types,
        task_type_options=[(t["value"], t["label"], t["description"]) for t in task_types],
        thinking_efforts=efforts,
        effort_options=[(e["value"], e["label"], e["hint"]) for e in efforts],
        model_options=[],
        social_catalog=social_catalog,
        focus_catalog=focus_catalog,
        prompt_specs=prompt_specs,
        base_templates=[],
        visual_scope=visual_scope,
        visual_scope_meta=visual_scope_meta,
        llm_models=[],
        model_selection=sel,
        editor_config=editor_config,
        pretty_json=lambda v: json.dumps(v or {}, ensure_ascii=False, indent=2),
    )


def _render_list() -> str:
    env = _jinja_env()
    return env.get_template("web/scenarios.html").render(
        perms=_FakePerms(superuser=True),
        has_scenarios=True,
        can_create=True,
        can_update=True,
        can_delete=True,
        can_create_task=True,
        can_view_tasks=True,
        is_superuser=True,
        my_count=1,
        templates_count=0,
        total_count=1,
        scenario_groups=[
            {
                "key": "social",
                "label": "Мониторинг соцсетей",
                "description": "Публикации и комментарии",
                "count": 1,
                "my_count": 1,
                "template_count": 0,
                "scenarios": [
                    {
                        "id": 8,
                        "slug": None,
                        "is_template": False,
                        "name": "Мониторинг упоминаний бренда",
                        "description": "Отслеживание упоминаний бренда/продукта, анализ контекста и тональности",
                        "task_type": "social",
                        "is_active": True,
                        "media_label": "Только текст",
                        "thinking_effort_label": "Сбалансированный",
                        "analysis_types": ["Анализ тональности", "Темы"],
                        "prompt_variable_labels": ["Площадка (VK / Telegram / MAX)"],
                        "prompt_excerpt": "Проанализируй упоминания бренда.",
                        "task_count": 2,
                    }
                ],
            }
        ],
    )


def _standalone_html(rendered_html: str) -> str:
    css = "\n".join(
        (ROOT / "app/static/css" / f).read_text()
        for f in ("theme.css", "ui.css", "shell.css", "task-list.css", "task-editor.css", "scenarios.css")
    )
    shell_js = (ROOT / "app/static/js/shell.js").read_text()
    scenario_js = (ROOT / "app/static/js/scenario-editor.js").read_text()
    main_match = re.search(r'<main id="page-content"[^>]*>(.*?)</main>', rendered_html, re.S)
    assert main_match is not None
    body_fragment = re.sub(
        r'<header class="shell-page-heading">.*?</header>', "", main_match.group(1), count=1, flags=re.S
    )
    head_actions_match = re.search(r'<template[^>]*x-teleport="#page-actions">(.*?)</template>', rendered_html, re.S)
    head_actions_html = head_actions_match.group(1) if head_actions_match else ""
    body_fragment = re.sub(r"<template[^>]*x-teleport=.*?</template>", "", body_fragment, flags=re.S)
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <style>[x-cloak] {{ display: none !important; }} {css}</style>
  <script>{shell_js}</script>
  <script>{scenario_js}</script>
</head>
<body class="ui-shell" data-shell-section="scenarios">
  <main id="page-content" class="shell-content">
    <header class="shell-page-heading">
      <h1 id="page-heading">Сценарии</h1>
      <div id="page-actions" class="shell-page-actions">{head_actions_html}</div>
    </header>
    {body_fragment}
  </main>
</body>
</html>"""


def test_user_facing_templates_hide_json_and_curly_vars_and_enforce_contracts():
    """AC1, AC2, AC3, AC4, AC5: no raw JSON scope, no {text}/{var} UI codes, immutable type, draft duplicate, confirm delete."""
    edit_html = _render_editor(
        create=False,
        scenario_id=8,
        usage={
            "total": 2,
            "tasks": [{"id": 1, "name": "Задача 1", "status_label": "В работе", "href": "/web/tasks/1"}],
        },
    )
    # Strip JSON config script before checking visible user-facing markup
    visible_html = re.sub(r"<script[^>]*>.*?</script>", "", edit_html, flags=re.S)
    assert "{text}" not in visible_html
    assert "sc-var-code" not in visible_html
    assert 'id="scope-input"' not in visible_html
    assert "Дополнительные параметры анализа (JSON)" not in visible_html

    # Visual scope controls & thinking slider present
    assert "data-visual-scope-panel" in visible_html
    assert 'data-scope-card="sentiment"' in visible_html
    assert 'data-scope-card="topics"' in visible_html
    assert 'data-scope-card="keywords"' in visible_html
    assert 'data-scope-card="toxicity"' in visible_html
    assert 'data-scope-card="intent"' in visible_html
    assert 'id="sc-effort-slider"' in visible_html
    assert 'id="sc-toxicity-slider"' in visible_html

    # Edit mode: immutable task_type (readonly badge, no dropdown), back link in header, confirm delete form in overview
    assert 'data-task-type-readonly="social"' in visible_html
    assert 'id="sc-task-type-select-trigger"' not in visible_html
    assert 'href="/web/scenarios"' in visible_html
    assert "К сценариям" in visible_html
    assert 'href="/web/scenarios/new?duplicate_from=8"' not in visible_html
    assert 'action="/web/scenarios/8/delete"' in visible_html
    assert 'data-confirm-title="Удалить сценарий?"' in visible_html
    assert "Связанные активные задачи (2) будут приостановлены" in visible_html

    # Duplicate draft mode shows draft banner
    dup_html = _render_editor(create=True, scenario_id=None, duplicate_from_name="Мониторинг упоминаний бренда")
    assert "data-duplicate-draft-banner" in dup_html
    assert "Мониторинг упоминаний бренда (копия 1)" in dup_html

    # List template: single description (not duplicated in drawer), Изменить, Деактивировать, draft Duplicate, confirm Delete
    list_html = _render_list()
    desc = "Отслеживание упоминаний бренда/продукта, анализ контекста и тональности"
    assert list_html.count(desc) == 2  # once in data-search-text, once in visible .scenario-row-subtitle
    assert "scenario-detail-desc" not in list_html
    assert "Открыть и изменить" not in list_html
    assert ">Изменить<" in list_html
    assert ">Деактивировать<" in list_html
    assert 'action="/web/scenarios/8/toggle-active"' in list_html
    assert 'href="/web/scenarios/new?duplicate_from=8"' in list_html
    assert 'action="/web/scenarios/8/delete"' in list_html
    assert "ui-button-soft" in list_html


def test_playwright_light_theme_contrast_compact_pills_popover_and_sliders():
    """Real Chromium verifies white primary button text, <=32px platform pills, non-wrapping list menu, and sliders."""
    edit_page_html = _standalone_html(_render_editor(create=False, scenario_id=8))
    list_page_html = _standalone_html(_render_list())

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        # 1. Check list page: primary button contrast, soft row button, non-wrapping Действия menu
        page.route("http://p22t68.test/list", lambda r: r.fulfill(content_type="text/html", body=list_page_html))
        page.route("http://p22t68.test/edit", lambda r: r.fulfill(content_type="text/html", body=edit_page_html))

        page.goto("http://p22t68.test/list")
        assert errors == []

        primary_color = page.evaluate("getComputedStyle(document.querySelector('.ui-button-primary')).color")
        assert (
            primary_color == "rgb(255, 255, 255)"
        ), f"Primary button text in light mode must be white, got {primary_color}"

        # Row «Создать задачу» uses calm .ui-button-soft, not solid .ui-button-primary
        row_create_classes = page.evaluate(
            "document.querySelector('.scenario-row-actions a[data-unified-task-editor]').className"
        )
        assert "ui-button-soft" in row_create_classes
        assert "ui-button-primary" not in row_create_classes

        # Open «Действия» popover -> menu width >= 200px and item height <= 44px (no vertical character break!)
        page.locator("#sc-act-8-trigger").click()
        menu = page.locator("#sc-act-8-popover")
        expect(menu).to_be_visible()
        menu_box = menu.bounding_box()
        assert menu_box is not None and menu_box["width"] >= 200, f"Actions menu squeezed: {menu_box}"
        edit_item_box = page.locator("#sc-act-8-popover a", has_text="Изменить").bounding_box()
        assert edit_item_box is not None and edit_item_box["height"] <= 44, f"Menu item wrapped: {edit_item_box}"

        # 2. Check edit page: compact platform pills (<= 32px), sliders, visual scope reactivity
        page.goto("http://p22t68.test/edit")
        page.evaluate(
            """() => {
            window.__ed = window.scenarioEditor();
            window.__ed.init();
            document.querySelector('[data-social-analysis-section]').removeAttribute('x-cloak');
        }"""
        )
        assert errors == []

        pill_box = page.locator(".scenario-platform-btn").first.bounding_box()
        assert pill_box is not None and pill_box["height"] <= 32, f"Platform pill too tall: {pill_box}"

        # Thinking effort slider transitions low -> medium -> high cleanly
        page.evaluate("window.__ed.setThinkingEffortByIndex(0)")
        assert page.evaluate("window.__ed.thinkingEffort") == "low"
        page.evaluate("window.__ed.setThinkingEffortByIndex(2)")
        assert page.evaluate("window.__ed.thinkingEffort") == "high"

        # Toxicity slider transitions low -> high cleanly
        page.evaluate("window.__ed.setToxicityByIndex(2)")
        assert page.evaluate("window.__ed.visualScope.toxicity_level") == "high"
        assert page.evaluate("window.__ed.currentToxicityLabel()") == "Только критичная"

        # Sentiment chips prevent unchecking the last remaining category
        page.evaluate(
            "window.__ed.visualScope.sentiment_categories = ['negative']; window.__ed.toggleSentiment('negative');"
        )
        assert page.evaluate("window.__ed.visualScope.sentiment_categories") == ["negative"]
        page.evaluate("window.__ed.toggleSentiment('positive');")
        assert page.evaluate("window.__ed.visualScope.sentiment_categories") == ["negative", "positive"]

        browser.close()


def test_dead_scenario_presets_deleted_and_style_guide_linked():
    """AC6 & AC7: dead scenario_presets module removed, UI_STYLE_GUIDE created and linked."""
    assert not (ROOT / "app/core/scenario_presets.py").exists()
    guide = ROOT / "docs/product/UI_STYLE_GUIDE.md"
    assert guide.exists()
    text = guide.read_text()
    assert ".ui-button-soft" in text
    assert ".ui-pill-btn" in text
    assert "popover_select" in text
    assert "UI_STYLE_GUIDE.md" in (ROOT / "docs/product/DESIGN.md").read_text()
    assert "UI_STYLE_GUIDE.md" in (ROOT / "docs/product/WORKSPACE_UX.md").read_text()
    assert (ROOT / "app/templates/sqladmin/scenario_template_form.html").exists()
    assert (ROOT / "app/templates/sqladmin/scenario_template_create.html").exists()
    assert (ROOT / "app/templates/sqladmin/scenario_template_edit.html").exists()
