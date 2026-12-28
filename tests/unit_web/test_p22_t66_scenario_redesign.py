"""P22-T66 unit & Playwright/Chromium checks for redesigned scenario UX, task prefill, and Ask-Agent draft handoff."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
from app.services.ai.scenario_capabilities import social_analysis_catalog
from app.services.ai.scenario_models import select_models_for_scenario
from app.services.ai.scenario_prompt_composer import prompt_specs_for_ui
from app.types import AnalysisType, ScenarioTaskType, ThinkingEffort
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
    env.globals["csrf"] = "csrf-token-1"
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
    models=None,
    active: bool = True,
    task_create: bool = True,
):
    env = _jinja_env()
    models_list = _sample_models() if models is None else models
    draft = ScenarioDraft(
        name="" if create else "Мониторинг бренда",
        description="Отзывы клиентов",
        task_type="social",
        thinking_effort="medium",
        is_active=active,
        content_types=ScenarioBuilder.content_types_for_media(True),
        analysis_types=["sentiment", "keywords"],
        base_prompt="Проанализируй отзывы: {text}" if not create else None,
        text_llm_model_id=None if create else (models_list[0]["id"] if models_list else None),
    )
    sel = select_models_for_scenario(
        models_list,
        include_media=draft.include_media,
        selected_model_id=draft.llm_model_id,
    )
    selected_id = draft.llm_model_id or (sel["recommended_model_id"] if create else None)
    task_types = [
        {"value": t.value, "label": t.label, "description": t.description} for t in ScenarioTaskType.ordered()
    ]
    efforts = [{"value": e.value, "label": e.label, "hint": e.hint} for e in ThinkingEffort.ordered()]
    social_catalog = social_analysis_catalog()
    prompt_specs = prompt_specs_for_ui()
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
        "initialTemplateSlug": "",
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
        "templates": [],
    }
    html = env.get_template("web/scenario_wizard.html").render(
        perms=_FakePerms(task_create=task_create),
        csrf="csrf-token-1",
        create=create,
        scenario_id=scenario_id,
        can_delete=True,
        usage=usage,
        draft=draft,
        selected_model_id=selected_id,
        show_preview_step=False,
        task_types=task_types,
        task_type_options=[(t["value"], t["label"], t["description"]) for t in task_types],
        thinking_efforts=efforts,
        effort_options=[(e["value"], e["label"], e["hint"]) for e in efforts],
        model_options=[
            (str(m["id"]), m["name"], f"{m['source_label']} · {m['capability_label']}") for m in sel["models"]
        ],
        social_catalog=social_catalog,
        focus_catalog={},
        prompt_specs=prompt_specs,
        base_templates=[],
        visual_scope=visual_scope,
        visual_scope_meta=visual_scope_meta,
        llm_models=models_list,
        model_selection=sel,
        editor_config=editor_config,
        pretty_json=lambda v: json.dumps(v or {}, ensure_ascii=False, indent=2),
    )
    return html


def test_list_template_renders_flat_task_type_groups_without_nesting():
    env = _jinja_env()
    html = env.get_template("web/scenarios.html").render(
        perms=_FakePerms(),
        has_scenarios=True,
        can_view_tasks=True,
        scenario_groups=[
            {
                "key": "social",
                "label": "Мониторинг соцсетей",
                "description": "Посты и комментарии",
                "count": 1,
                "scenarios": [
                    {
                        "id": 11,
                        "name": "Отзывы VK",
                        "description": "Слежение",
                        "is_active": True,
                        "media_label": "Текст и медиа",
                        "thinking_effort_label": "Сбалансированный",
                        "analysis_types": ["Тональность"],
                        "task_count": 2,
                    }
                ],
            },
            {
                "key": "mail",
                "label": "Почта и переписка",
                "description": "Разбор писем",
                "count": 1,
                "scenarios": [
                    {
                        "id": 22,
                        "name": "Срочные письма",
                        "description": "",
                        "is_active": True,
                        "media_label": "Только текст",
                        "thinking_effort_label": "Глубокий",
                        "analysis_types": [],
                        "task_count": 0,
                    }
                ],
            },
        ],
    )
    assert html.index("Мониторинг соцсетей") < html.index("Отзывы VK")
    assert html.index("Почта и переписка") < html.index("Срочные письма")
    assert 'data-scenario-group="social"' in html
    assert 'data-scenario-group="mail"' in html
    # The account menu has its own workspace disclosure outside the scenario list.
    hub = BeautifulSoup(html, "html.parser").select_one(".scenario-hub")
    assert hub and len(hub.select("[data-scenario-group]")) == 2
    assert not hub.select("details") and not hub.find_parent("details"), "scenario groups must remain flat"


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("task_create", [True, False])
def test_saved_scenario_header_uses_back_link_and_moves_delete_to_overview(active, task_create):
    page = _render_editor(create=False, scenario_id=15, usage={"total": 0}, active=active, task_create=task_create)
    soup = BeautifulSoup(page, "html.parser")
    # Header has «К сценариям» and never duplicates Создать задачу / Дублировать / Удалить
    back = soup.select_one('a.scenario-header-back[href="/web/scenarios"]')
    assert back is not None and "К сценариям" in back.get_text()
    assert not soup.select('a[href^="/web/tasks/new"]')
    assert not soup.select('a[href^="/web/scenarios/new?duplicate_from="]')
    # Delete lives in the first overview card alongside the active switch
    overview = soup.select_one("[data-scenario-overview]")
    assert overview is not None
    assert overview.select_one('input[name="is_active"]') is not None
    delete_btn = overview.select_one('[data-delete-scenario-btn][form="scenario-delete-form"]')
    assert delete_btn is not None
    delete_form = soup.select_one('form#scenario-delete-form[action="/web/scenarios/15/delete"]')
    assert delete_form is not None


def test_editor_template_contracts_header_buttons_and_clean_controls():
    unsaved_html = _render_editor(create=True, scenario_id=None, usage=None)
    assert "Создать задачу" not in unsaved_html
    assert "Дублировать" not in unsaved_html
    assert 'id="scenario-usage-panel"' not in unsaved_html
    assert 'aria-controls="scenario-usage-panel"' not in unsaved_html
    assert 'name="is_default"' not in unsaved_html
    assert 'name="max_tokens"' not in unsaved_html
    assert "Модели LLM" not in unsaved_html
    assert "Сгенерировать" not in unsaved_html
    assert "data-ask-agent-trigger" in unsaved_html

    saved_no_usage = _render_editor(create=False, scenario_id=15, usage=None)
    assert "Создать задачу" not in saved_no_usage
    assert "Дублировать" not in saved_no_usage
    assert 'href="/web/scenarios"' in saved_no_usage
    assert "К сценариям" in saved_no_usage
    assert 'action="/web/scenarios/15/delete"' in saved_no_usage
    assert 'id="scenario-usage-panel"' not in saved_no_usage
    assert 'aria-controls="scenario-usage-panel"' not in saved_no_usage
    # Single-page edit layout has no tab switcher hiding prompt/model sections
    assert "data-scenario-tab=" not in saved_no_usage
    assert 'data-scenario-pane="main"' in saved_no_usage
    assert 'data-scenario-pane="prompt"' in saved_no_usage
    assert 'data-scenario-pane="model"' in saved_no_usage

    saved_with_usage = _render_editor(
        create=False,
        scenario_id=15,
        usage={
            "total": 2,
            "tasks": [{"id": 7, "name": "Мониторинг", "status_label": "В работе", "href": "/web/tasks/7"}],
        },
    )
    assert 'id="scenario-usage-panel"' in saved_with_usage
    assert 'aria-controls="scenario-usage-panel"' in saved_with_usage
    assert "Использование сценария" in saved_with_usage
    assert "Мониторинг" in saved_with_usage


def test_task_editor_automation_renders_scenario_description_hints():
    env = _jinja_env()
    html = env.get_template("web/_task_editor_automation.html").render(
        editing_task=None,
        create_action=True,
        form_action="/web/tasks/new",
        card_return_href="/web/tasks",
        csrf="csrf",
        selected_platforms=["vk"],
        source_types_selected=["community"],
        source_ids_selected=[],
        source_type_choices=[],
        has_sources=True,
        selected_scenario="11",
        errors={},
        values={"platforms": ["vk"], "source_ids": [], "queries_match": "any", "window_type": "since"},
        automation={
            "platforms": {"vk": "ВКонтакте"},
            "source_types": {},
            "sources": [],
            "scenarios": [(11, "Бренд VK")],
            "scenario_descriptions": {"11": "Отслеживает упоминания и вопросы клиентов"},
            "scenario_task_types": {"11": "social"},
            "scenario_defaults": {"11": {"collect_images": True, "collect_videos": False}},
            "can_create_scenario": True,
            "can_digest": False,
        },
        selected_schedule="daily",
        selected_window="since",
        selected_days="",
        selected_queries=[],
        digest_on=False,
        queries_text="",
        run_now_checked=False,
    )
    assert "Отслеживает упоминания и вопросы клиентов" in html


def test_playwright_scenario_editor_reactivity_dock_handoff_and_task_prefill():
    """Real Chromium executes scenario-editor.js, context_panel.js, and task-editor.js on rendered templates."""
    saved_html = _render_editor(
        create=False,
        scenario_id=15,
        usage={
            "total": 1,
            "tasks": [{"id": 7, "name": "Мониторинг", "status_label": "В работе", "href": "/web/tasks/7"}],
        },
        models=_sample_models(),
    )
    cfg_match = re.search(
        r'<script type="application/json" id="scenario-editor-config">(.*?)</script>', saved_html, re.S
    )
    assert cfg_match is not None
    config_expr = cfg_match.group(1)
    css = "\n".join(
        (ROOT / "app/static/css" / f).read_text()
        for f in ("theme.css", "ui.css", "shell.css", "scenarios.css", "model-picker.css")
    )
    model_picker_js = (ROOT / "app/static/js/model-picker.js").read_text()
    scenario_js = (ROOT / "app/static/js/scenario-editor.js").read_text()
    context_js = (ROOT / "app/static/js/context_panel.js").read_text()
    task_editor_js = (ROOT / "app/static/js/task-editor.js").read_text()

    env = _jinja_env()
    dock_html = env.get_template("web/_chat_dock.html").render(
        csrf="dock-csrf",
        user=SimpleNamespace(id=1, username="owner"),
        tenant=SimpleNamespace(id=1, name="Workspace"),
        perms=SimpleNamespace(can_open_chat=True),
        request=SimpleNamespace(query_params={}),
        section="scenarios",
        chat_dock_section_defaults={"scenarios": []},
    )
    main_match = re.search(r'<main id="page-content"[^>]*>(.*?)</main>', saved_html, re.S)
    assert main_match is not None
    body_fragment = re.sub(
        r'<header class="shell-page-heading">.*?</header>', "", main_match.group(1), count=1, flags=re.S
    )
    body_fragment = re.sub(r"<template x-teleport=.*?</template>", "", body_fragment, flags=re.S)
    # Render a standalone page with header actions, form body, and chat dock
    head_actions_match = re.search(r'<template x-teleport="#page-actions">(.*?)</template>', saved_html, re.S)
    head_actions_html = head_actions_match.group(1) if head_actions_match else ""

    page_html = f"""<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"><style>{css}</style></head>
<body>
  <header class="shell-page-heading">
    <h1 id="page-heading">Редактор</h1>
    <div id="page-actions" class="shell-page-actions">{head_actions_html}</div>
  </header>
  {body_fragment}
  {dock_html}
  <script>{model_picker_js}</script>
  <script>{scenario_js}</script>
  <script>{context_js}</script>
  <script>
    window.__ed = window.scenarioEditor({config_expr});
    window.__ed.init();
  </script>
</body>
</html>"""

    # Also prepare a task-editor fragment to verify sessionStorage cannot override prefilled scenario
    task_page_html = f"""<!doctype html>
<html lang="ru">
<body>
  <form data-task-editor data-prefilled-scenario="42" data-task-id="">
    <input type="hidden" name="scenario_id" value="42">
    <input type="radio" name="task_type" value="social">
    <input type="radio" name="task_type" value="mail" checked>
    <input type="hidden" name="window_type" value="since">
    <input type="checkbox" name="include_images">
    <input type="checkbox" name="include_videos">
  </form>
  <script>
    window.sessionStorage.setItem('task-editor:draft:new', JSON.stringify({{
      values: {{ scenario_id: '9', task_type: 'social', window_type: 'rolling' }}
    }}));
  </script>
  <script>{task_editor_js}</script>
</body>
</html>"""

    posted_chat: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        for viewport in [{"width": 1440, "height": 900}, {"width": 390, "height": 844}]:
            page = browser.new_page(viewport=viewport)

            def _route(route):
                req = route.request
                if req.url.endswith("/web/chat") and req.method == "POST":
                    posted_chat.append(req.post_data or "")
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "messages": [
                                    {
                                        "role": "assistant",
                                        "content": "Готово, подбираю параметры",
                                        "options": ["Только текст"],
                                    }
                                ]
                            }
                        ),
                    )
                else:
                    route.fulfill(content_type="text/html", body=page_html)

            page.route("http://scenario.test/**", _route)
            page.goto("http://scenario.test/web/scenarios/15")

            # 1. Verify zero horizontal overflow on desktop & mobile
            overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
            assert overflow is False

            # 2. Model filtering & substitution + limitation comment
            # Initially model 101 ("Text Only Fast") is incompatible -> substituted to 303 ("Gemini Full")
            assert page.evaluate("window.__ed.selectedModelId") == "303"
            # Picking tier-2 Vision Photo (id 202) triggers partial media limitation warning
            page.evaluate("window.__ed.selectedModelId = '202'; window.__ed.refreshModels(false);")
            assert "не поддерживает видео" in page.evaluate("window.__ed.modelLimitationNote")
            # Switching includeMedia OFF allows Text Only Fast (id 101) cleanly with empty limitation note
            page.evaluate(
                "window.__ed.includeMedia = false; window.__ed.selectedModelId = '101'; window.__ed.refreshModels(false);"
            )
            assert page.evaluate("window.__ed.modelLimitationNote") == ""
            option_ids = page.evaluate(
                "Array.from(document.querySelectorAll('[data-chat-model-picker] .chat-model-popover [data-id]')).map(o => o.dataset.id)"
            )
            assert "101" in option_ids
            # Turning includeMedia ON substitutes Text Only Fast -> Gemini Full (303)
            page.evaluate("window.__ed.includeMedia = true; window.__ed.refreshModels(true);")
            assert page.evaluate("window.__ed.selectedModelId") == "303"
            assert "заменена на" in page.evaluate("window.__ed.modelLimitationNote")

            # 3. Typed PromptVariable toggle adds variable cleanly
            page.evaluate("window.__ed.togglePromptVar('total_comments');")
            assert "total_comments" in page.evaluate("window.__ed.selectedPromptVariables")

            # 4. Usage panel state persists across sessionStorage toggle
            assert page.evaluate("window.__ed.usagePanelOpen") is True
            page.evaluate("window.__ed.toggleUsagePanel();")
            assert page.evaluate("window.__ed.usagePanelOpen") is False
            assert page.evaluate("window.sessionStorage.getItem('scenario.usage.panel.15')") == "closed"

            # 5. "Настроить с агентом" opens #chat-dock-drawer and forwards draft_context on AJAX send
            page.fill("#sc-name", "Живой черновик")
            page.locator("[data-ask-agent-trigger]").first.click()
            drawer = page.locator("#chat-dock-drawer")
            expect(drawer).to_have_attribute("open", "")
            draft_val = page.locator("[data-dock-input-draft]").input_value()
            assert "Живой черновик" in draft_val
            assert "Глубина размышлений:" in draft_val
            page.locator("[data-dock-input]").fill("Помоги выбрать модель")
            page.locator("[data-dock-send]").click()
            expect(page.locator("[data-dock-messages]")).to_contain_text("Готово, подбираю параметры")
            page.close()

        # Verify task-editor prefill cannot be clobbered by stale sessionStorage
        task_page = browser.new_page(viewport={"width": 1280, "height": 800})
        task_page.route(
            "http://taskprefill.test/**", lambda r: r.fulfill(content_type="text/html", body=task_page_html)
        )
        task_page.goto("http://taskprefill.test/web/tasks/new?scenario_id=42")
        assert task_page.locator('input[name="scenario_id"]').input_value() == "42"
        task_page.close()
        browser.close()

    assert posted_chat and any("Живой черновик" in body and "draft_context" in body for body in posted_chat)
