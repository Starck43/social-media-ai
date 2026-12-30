"""P22-T67 Playwright/Chromium & template contract tests for redesigned scenario list, wizard, editor & SelectBoxes."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
from app.services.ai.scenario_capabilities import social_analysis_catalog, task_type_focus_catalog
from app.services.ai.scenario_models import select_models_for_scenario
from app.services.ai.scenario_prompt_composer import prompt_specs_for_ui
from app.services.ai.scenario_templates import TEMPLATES, _static_preset_item
from app.types import AnalysisType, PromptVariable, ScenarioTaskType, ThinkingEffort
from app.web.scenarios import INTENT_PRESETS, SENTIMENT_PRESETS, TOXICITY_LEVELS, _extract_visual_scope

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


class _FakePerms:
    def __init__(self, *, create: bool = True, update: bool = True, task_create: bool = True, superuser: bool = False):
        self._create = create
        self._update = update
        self._task_create = task_create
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
        if resource == "plannertask" and action == "create":
            return self._task_create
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
    env.globals["csrf"] = "csrf-token-67"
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


def _sample_models() -> list[dict]:
    return [
        {
            "id": 101,
            "name": "Text Only Fast",
            "model_id": "openai/gpt-text-fast",
            "provider_name": "OpenRouter",
            "source": "plan",
            "source_label": "Тариф",
            "is_active": True,
            "is_default": False,
            "use_count": 20,
            "fail_count": 0,
            "capabilities": ["text"],
            "supports_text": True,
            "supports_image": False,
            "supports_video": False,
            "supports_media": False,
            "media_tier": 0,
            "capability_label": "Только текст",
        },
        {
            "id": 202,
            "name": "Vision Photo",
            "model_id": "openai/gpt-vision",
            "provider_name": "OpenRouter",
            "source": "plan",
            "source_label": "Тариф",
            "is_active": True,
            "is_default": True,
            "use_count": 15,
            "fail_count": 0,
            "capabilities": ["text", "image"],
            "supports_text": True,
            "supports_image": True,
            "supports_video": False,
            "supports_media": True,
            "media_tier": 2,
            "capability_label": "Текст и фото (без видео)",
        },
        {
            "id": 303,
            "name": "Gemini Full",
            "model_id": "google/gemini-2.5",
            "provider_name": "OpenRouter",
            "source": "personal",
            "source_label": "Свой провайдер",
            "is_active": True,
            "is_default": False,
            "use_count": 12,
            "fail_count": 0,
            "capabilities": ["text", "image", "video"],
            "supports_text": True,
            "supports_image": True,
            "supports_video": True,
            "supports_media": True,
            "media_tier": 3,
            "capability_label": "Текст, фото и видео",
        },
    ]


def _render_editor(
    *,
    create: bool = True,
    scenario_id: int | None = None,
    usage: dict | None = None,
    models: list[dict] | None = None,
    initial_template_slug: str | None = None,
) -> str:
    env = _jinja_env()
    models_list = _sample_models() if models is None else models
    draft = ScenarioDraft(
        name="" if create else "Отслеживание активности пользователей по дням",
        description="Хронология событий и реакций",
        task_type="social",
        thinking_effort="medium",
        is_active=True,
        content_types=ScenarioBuilder.content_types_for_media(True),
        analysis_types=["sentiment", "topics"],
        scope={"prompt_variables": ["platform", "source_name", "date_range", "user_activity_summary"]},
        base_prompt=None if create else "Проанализируй активность пользователей по дням.",
        text_llm_model_id=None if create else 101,
    )
    sel = select_models_for_scenario(
        models_list, include_media=draft.include_media, selected_model_id=draft.llm_model_id
    )
    selected_id = draft.llm_model_id or (sel["recommended_model_id"] if create else None)
    task_types = [
        {"value": t.value, "label": t.label, "description": t.description} for t in ScenarioTaskType.ordered()
    ]
    efforts = [{"value": e.value, "label": e.label, "hint": e.hint} for e in ThinkingEffort.ordered()]
    social_catalog = social_analysis_catalog()
    focus_catalog = task_type_focus_catalog()
    prompt_specs = prompt_specs_for_ui()
    base_templates = [_static_preset_item(k, v) for k, v in TEMPLATES.items()] if create else []
    model_options = [(str(m["id"]), m["name"], f"{m['source_label']} · {m['capability_label']}") for m in sel["models"]]
    effort_options = [(e["value"], e["label"], e["hint"]) for e in efforts]
    task_type_options = [(t["value"], t["label"], t["description"]) for t in task_types]
    from app.core.analysis_constants import BUSINESS_TOPIC_PRESETS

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
        "initialTemplateSlug": initial_template_slug or "",
        "isDuplicateDraft": False,
        "taskType": draft.task_type,
        "includeMedia": draft.include_media,
        "selectedModelId": str(selected_id) if selected_id else "",
        "thinkingEffort": draft.thinking_effort,
        "selectedPromptVariables": draft.prompt_variables,
        "selectedFocusOptions": draft.focus_options,
        "selectedAnalysisTypes": list(draft.analysis_types or []),
        "visualScope": visual_scope,
        "visualScopeMeta": visual_scope_meta,
        "models": models_list,
        "initialLimitationNote": sel.get("limitation_note") or "",
        "promptSpecs": prompt_specs,
        "taskTypeLabels": {t["value"]: t["label"] for t in task_types},
        "taskTypeDescriptions": {t["value"]: t["description"] for t in task_types},
        "effortHints": {e["value"]: e["hint"] for e in efforts},
        "effortLabels": {e["value"]: e["label"] for e in efforts},
        "socialPlatforms": social_catalog["platforms"],
        "availableVariables": ScenarioBuilder.base_variables(),
        "analysisDefaults": {},
        "allAnalysisTypes": [a.db_value for a in AnalysisType],
        "templates": [{**tpl, "visual_scope": _extract_visual_scope(tpl.get("scope"))} for tpl in base_templates],
    }
    return env.get_template("web/scenario_wizard.html").render(
        perms=_FakePerms(),
        csrf="csrf-token-67",
        create=create,
        scenario_id=scenario_id,
        initial_template_slug=initial_template_slug,
        can_delete=True,
        usage=usage,
        draft=draft,
        selected_model_id=selected_id,
        show_preview_step=False,
        task_types=task_types,
        task_type_options=task_type_options,
        thinking_efforts=efforts,
        effort_options=effort_options,
        model_options=model_options,
        social_catalog=social_catalog,
        focus_catalog=focus_catalog,
        prompt_specs=prompt_specs,
        base_templates=base_templates,
        visual_scope=visual_scope,
        visual_scope_meta=visual_scope_meta,
        llm_models=models_list,
        model_selection=sel,
        editor_config=editor_config,
        pretty_json=lambda v: json.dumps(v or {}, ensure_ascii=False, indent=2),
    )


def _extract_standalone_html(rendered_html: str) -> str:
    css = "\n".join(
        (ROOT / "app/static/css" / f).read_text()
        for f in (
            "theme.css",
            "ui.css",
            "shell.css",
            "task-list.css",
            "task-editor.css",
            "scenarios.css",
            "model-picker.css",
        )
    )
    shell_js = (ROOT / "app/static/js/shell.js").read_text()
    model_picker_js = (ROOT / "app/static/js/model-picker.js").read_text()
    scenario_js = (ROOT / "app/static/js/scenario-editor.js").read_text()
    context_js = (ROOT / "app/static/js/context_panel.js").read_text()

    main_match = re.search(r'<main id="page-content"[^>]*>(.*?)</main>', rendered_html, re.S)
    assert main_match is not None
    body_fragment = re.sub(
        r'<header class="shell-page-heading">.*?</header>', "", main_match.group(1), count=1, flags=re.S
    )
    head_actions_match = re.search(r'<template x-teleport="#page-actions">(.*?)</template>', rendered_html, re.S)
    head_actions_html = head_actions_match.group(1) if head_actions_match else ""
    body_fragment = re.sub(r"<template[^>]*x-teleport=.*?</template>", "", body_fragment, flags=re.S)

    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <style>[x-cloak] {{ display: none !important; }} {css}</style>
  <script>{shell_js}</script>
  <script>{model_picker_js}</script>
  <script>{scenario_js}</script>
  <script>{context_js}</script>
</head>
<body class="ui-shell" data-shell-section="scenarios">
  <main id="page-content" class="shell-content">
    <header class="shell-page-heading">
      <h1 id="page-heading">Сценарий</h1>
      <div id="page-actions" class="shell-page-actions">{head_actions_html}</div>
    </header>
    {body_fragment}
  </main>
</body>
</html>"""


def test_editor_html_uses_json_script_config_with_zero_broken_xdata_quotes():
    """AC1 regression guard: x-data must NEVER embed unescaped `| tojson` double quotes."""
    for create, sid in ((True, None), (False, 10)):
        html = _render_editor(
            create=create,
            scenario_id=sid,
            usage=(
                None
                if create
                else {
                    "total": 2,
                    "tasks": [
                        {
                            "id": 1,
                            "name": "Кто из дизайнеров Кирова был на мероприятиях",
                            "status_label": "В работе",
                            "href": "/web/tasks/1",
                        },
                        {
                            "id": 2,
                            "name": "Сбор публикаций Анны Стрижовой",
                            "status_label": "В работе",
                            "href": "/web/tasks/2",
                        },
                    ],
                }
            ),
        )
        assert 'x-data="scenarioEditor()"' in html
        assert 'id="scenario-editor-config"' in html
        cfg_match = re.search(r'<script type="application/json" id="scenario-editor-config">(.*?)</script>', html, re.S)
        assert cfg_match is not None
        parsed = json.loads(cfg_match.group(1))
        assert parsed["taskType"] == "social"
        assert "user_activity_summary" in parsed["selectedPromptVariables"]
        # Ensure custom SelectBox popover for Model, thinking effort slider, and task_type control (select on create, readonly on edit)
        assert 'id="sc-model-id-trigger"' in html
        assert 'id="sc-effort-slider"' in html
        if create:
            assert 'id="sc-task-type-select-trigger"' in html
        else:
            assert 'data-task-type-readonly="social"' in html
        assert "<select" not in html


def test_compact_scenario_list_renders_task_style_rows_and_base_templates():
    """AC5 & AC6: compact task-list aesthetic with flat groups, pills, base templates & expand drawer."""
    env = _jinja_env()
    html = env.get_template("web/scenarios.html").render(
        perms=_FakePerms(superuser=True),
        has_scenarios=True,
        can_create=True,
        can_create_task=True,
        can_view_tasks=True,
        is_superuser=True,
        my_count=1,
        templates_count=1,
        total_count=2,
        scenario_groups=[
            {
                "key": "social",
                "label": "Мониторинг соцсетей",
                "description": "Публикации, комментарии и активность",
                "count": 2,
                "my_count": 1,
                "template_count": 1,
                "scenarios": [
                    {
                        "id": 10,
                        "slug": None,
                        "is_template": False,
                        "name": "Отслеживание активности",
                        "description": "Активность по дням",
                        "task_type": "social",
                        "is_active": True,
                        "media_label": "Текст и медиа",
                        "thinking_effort_label": "Глубокий",
                        "analysis_types": ["Анализ тональности", "Темы"],
                        "prompt_variable_labels": ["Площадка (VK / Telegram / MAX)", "Сводка активности пользователя"],
                        "prompt_excerpt": "Проанализируй активность авторов по дням.",
                        "task_count": 2,
                    },
                    {
                        "id": None,
                        "slug": "brand_monitoring",
                        "is_template": True,
                        "name": "Мониторинг бренда",
                        "description": "Базовый шаблон бренда",
                        "task_type": "social",
                        "is_active": True,
                        "media_label": "Текст и медиа",
                        "thinking_effort_label": "Сбалансированный",
                        "analysis_types": ["Упоминания бренда"],
                        "prompt_variable_labels": ["Площадка (VK / Telegram / MAX)"],
                        "prompt_excerpt": "Найди все упоминания бренда.",
                        "task_count": None,
                    },
                ],
            }
        ],
    )
    assert 'data-scenario-group-panel="social"' in html
    assert "Базовый шаблон" in html
    assert 'href="/web/scenarios/new?template=brand_monitoring"' in html
    assert 'href="/web/tasks/new?scenario_id=10"' in html
    assert 'href="/admin/scenario-template/list"' in html
    assert "Задач: 2" in html
    assert "Сводка активности пользователя" in html


def test_playwright_edit_mode_sidebar_tabs_selectboxes_and_prompt_vars():
    """Real Chromium verifies edit mode sidebar divider/width/toggle, SelectBoxes, and vertical-line vars."""
    edit_html = _render_editor(
        create=False,
        scenario_id=10,
        usage={
            "total": 2,
            "tasks": [
                {
                    "id": 1,
                    "name": "Кто из дизайнеров Кирова был на мероприятиях",
                    "status_label": "В работе",
                    "href": "/web/tasks/1",
                },
                {"id": 2, "name": "Сбор публикаций Анны Стрижовой", "status_label": "В работе", "href": "/web/tasks/2"},
            ],
        },
    )
    page_html = _extract_standalone_html(edit_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.route("http://scenario67.test/**", lambda r: r.fulfill(content_type="text/html", body=page_html))
        page.goto("http://scenario67.test/web/scenarios/10")

        # Initialize editor controller and mount interactive UI cleanly
        page.evaluate(
            """() => {
                window.__ed = window.scenarioEditor();
                window.__ed.init();
            }"""
        )

        assert errors == [], f"Unexpected page errors: {errors}"

        # AC1: Right usage sidebar visible by default, compact width (<= 290px), vertical left divider
        panel = page.locator("#scenario-usage-panel")
        expect(panel).to_be_visible()
        expect(panel).to_contain_text("Кто из дизайнеров Кирова был на мероприятиях")
        expect(panel).to_contain_text("Сбор публикаций Анны Стрижовой")
        box = panel.bounding_box()
        assert box is not None
        assert box["width"] <= 290, f"Sidebar should be compact, got {box['width']}px"
        border_left = page.evaluate("getComputedStyle(document.getElementById('scenario-usage-panel')).borderLeftWidth")
        assert border_left != "0px", "Sidebar must have a visible vertical divider"

        # AC1: Collapse toggle works and persists to sessionStorage
        assert page.evaluate("window.__ed.usagePanelOpen") is True
        page.evaluate("window.__ed.toggleUsagePanel()")
        assert page.evaluate("window.__ed.usagePanelOpen") is False
        assert page.evaluate("window.sessionStorage.getItem('scenario.usage.panel.10')") == "closed"

        # AC2: «Что анализировать» present with VK / Telegram / MAX filtering
        assert page.locator("[data-social-analysis-section]").count() == 1
        assert page.locator(".analysis-cb").count() >= 10
        assert page.evaluate("window.__ed.isAnalysisDimmed('vk')") is False
        page.evaluate("window.__ed.socialPlatformFilter = 'telegram'")
        assert page.evaluate("window.__ed.isAnalysisDimmed('vk')") is True
        assert page.evaluate("window.__ed.isAnalysisDimmed('vk,telegram')") is False

        # The shared model picker rebuilds its options when media inclusion changes.
        # Single-page edit layout keeps main, prompt, and model panes visible simultaneously without tabs.
        expect(page.locator('[data-scenario-pane="main"]')).to_be_visible()
        expect(page.locator('[data-scenario-pane="prompt"]')).to_be_visible()
        expect(page.locator('[data-scenario-pane="model"]')).to_be_visible()
        # Two-column desktop layout places Main and Prompt & Data side by side.
        main_box = page.locator('[data-scenario-pane="main"]').bounding_box()
        prompt_box = page.locator('[data-scenario-pane="prompt"]').bounding_box()
        assert abs(main_box["y"] - prompt_box["y"]) < 2
        assert prompt_box["x"] > main_box["x"] + main_box["width"] - 1
        # Border-only focus on inputs (no outer focus outline).
        page.locator("#sc-name").focus()
        assert page.locator("#sc-name").evaluate("el => getComputedStyle(el).outlineStyle") == "none"
        # Model 101 was incompatible with includeMedia=True -> substituted to 303
        assert page.evaluate("window.__ed.selectedModelId") == "303"
        # Toggle includeMedia OFF -> Text Only Fast (101) appears in the model picker and can be clicked!
        page.evaluate("window.__ed.includeMedia = false; window.__ed.refreshModels(false);")
        page.locator("#sc-model-id-trigger").click()
        opt_101 = page.locator('[data-chat-model-picker] .chat-model-popover [data-id="101"]')
        expect(opt_101).to_be_visible()
        opt_101.click()
        assert page.locator('input[name="llm_model_id"]').input_value() == "101"
        assert "Text Only Fast" in page.locator("#sc-model-id-trigger").inner_text()

        # Thinking Effort color-coded range slider works cleanly
        page.evaluate("window.__ed.setThinkingEffortByIndex(2)")
        assert page.evaluate("window.__ed.thinkingEffort") == "high"
        assert page.locator("#sc-effort-slider").count() == 1

        # AC3: Vertical-line prompt variables container has left border and typed Russian variables
        page.evaluate(
            """() => {
                document.querySelector('[data-advanced-settings]').setAttribute('open', '');
                document.getElementById('sc-prompt-vars-tree').removeAttribute('x-cloak');
            }"""
        )
        var_groups = page.evaluate("window.__ed.currentPromptVarGroups()")
        all_labels = [item["label"] for grp in var_groups for item in grp["items"]]
        assert "Площадка (VK / Telegram / MAX)" in all_labels
        assert "Сводка активности пользователя" in all_labels
        tree_border = page.evaluate("getComputedStyle(document.getElementById('sc-prompt-vars-tree')).borderLeftWidth")
        assert tree_border != "0px", "Prompt variable tree must display vertical left line"

        # Toggle variable selection cleanly
        page.evaluate("window.__ed.togglePromptVar('total_comments')")
        assert "total_comments" in page.evaluate("window.__ed.selectedPromptVariables")

        browser.close()


def test_playwright_create_wizard_template_and_task_type_collapse():
    """AC7: Progressive creation wizard supports template prefill and task-type radio -> collapsed SelectBox."""
    create_html = _render_editor(create=True, scenario_id=None, usage=None)
    page_html = _extract_standalone_html(create_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1280, "height": 860})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.route("http://scenario67create.test/**", lambda r: r.fulfill(content_type="text/html", body=page_html))
        page.goto("http://scenario67create.test/web/scenarios/new")

        page.evaluate("window.__ed = window.scenarioEditor(); window.__ed.init();")
        assert errors == []

        # Step 1: startMode='scratch' opens Task Type radio cards; choosing 'social' collapses to SelectBox
        page.evaluate("window.__ed.chooseStartMode('scratch')")
        assert page.evaluate("window.__ed.taskTypeCollapsed") is False
        assert page.evaluate("window.__ed.wizardStage") == 2

        page.evaluate("window.__ed.chooseTaskType('social')")
        assert page.evaluate("window.__ed.taskTypeCollapsed") is True
        assert page.evaluate("window.__ed.wizardStage") >= 4
        assert page.locator('input[name="task_type"]').input_value() == "social"

        # Applying global template populates clean text-only prompt, analysis types, variables, and effort
        page.evaluate("window.__ed.applyTemplate('user_activity_tracker')")
        assert page.locator("#sc-name").input_value() == "Отслеживание активности и мероприятий"
        prompt_val = page.locator("#sc-prompt-text").input_value()
        assert "Проанализируй активность авторов" in prompt_val
        assert "{text}" not in prompt_val, "Template prompt should be clean text without {text} boilerplate"
        assert page.evaluate("window.__ed.thinkingEffort") == "high"
        assert "user_activity_summary" in page.evaluate("window.__ed.selectedPromptVariables")
        assert page.evaluate("window.__ed.thinkingEffortIndex()") == 2

        browser.close()
