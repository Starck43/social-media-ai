"""P22-T80: offline Chromium checks of the real task drawer and same-origin task iframe."""

import os
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _pages(editable=True, *, embedded=True, source_count=12, team=False, chat=False, preview=False):
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"), extensions=["jinja2.ext.do"], autoescape=True
    )
    env.globals.update(
        static_v=lambda path: f"/static/{path}",
        url_for=lambda name, **kw: f"/static/{kw['path']}",
        section="tasks",
        request=SimpleNamespace(query_params={"embedded": "1", "edit": "1"}),
        user=SimpleNamespace(id=1, username="reviewer"),
        csrf="synthetic",
    )
    env.filters.update(human_dt=lambda value, tz=None: str(value), ui_label=str)
    task = dict(
        id=80,
        title="Сбор публикаций",
        version=8,
        status="in_progress",
        status_label="В работе",
        priority="medium",
        visibility="shared" if team else "private",
        can_share=editable,
        has_scenario=True,
        scenario_name="Мониторинг",
        plan_values={"task_type": "social", "scenario_id": 5, "platforms": ["vk"]},
        commitment={"is_commitment": False},
    )
    panel = dict(
        current_revision=4,
        scenario_id=5,
        scenario_exists=True,
        scenario_name="Мониторинг",
        draft=dict(task_type="social", thinking_effort="medium", base_prompt="Проверь публикации"),
        visual_scope={},
        visual_scope_meta={},
        social_catalog={},
        history_scope="2:1:80",
        models=[
            dict(
                id=12,
                name="Модель 12",
                source_label="Своя",
                capability_label="Только текст",
                call_health="good",
                analyze=["text"],
            )
        ],
        revisions=[
            dict(
                revision=4,
                is_current=True,
                origin_label="сценарий",
                comparison=dict(
                    previous=3,
                    tags=["промпт"],
                    changes=[dict(label="Текст инструкции", before="<b>Текст</b>", after="Новая инструкция")],
                ),
            ),
            dict(revision=3, is_current=False, origin_label="правка в задаче", diff_tags=["модель"]),
        ],
    )
    if preview:
        panel.update(scenario_id=7, template_signature="a" * 64)
        panel["draft"].update(base_prompt="Новая инструкция", thinking_effort="high", include_media=True)
    rendered = env.get_template("web/task_hub_detail.html").render(
        task=task,
        actions={
            "actions": [{"reference": "edit"}] + ([{"reference": "open_task_chat"}] if chat else []),
            "pending_decisions": [],
        },
        embedded_editor=embedded,
        methodology_panel=panel,
        automation=dict(
            platforms={"vk": "ВКонтакте"},
            scenarios=[(5, "Мониторинг"), (7, "Новости")],
            scenario_defaults={"7": {"comments": True}},
            sources=[dict(id=n, name=f"Источник {n}", platform="vk") for n in range(1, source_count + 1)],
        ),
        can_manage=editable,
        receipts=[],
        members=[dict(id=n, username=f"Коллега {n}") for n in range(1, 41)] if editable else [],
    )
    body = rendered.split("<body", 1)[1].split(">", 1)[1].rsplit("</body>", 1)[0]
    parent = env.get_template("web/_task_editor_dialog.html").render()
    css = "\n".join(
        (ROOT / f"app/static/css/{name}.css").read_text(encoding="utf-8")
        for name in ("theme", "ui", "shell", "task-list", "task-editor", "task-run-modal", "model-picker")
    )
    style = f"<style>*,*::before,*::after{{box-sizing:border-box}}body,p{{margin:0}}{css}</style>"

    def scripts(*names):
        return "".join(
            "<script>" + (ROOT / f"app/static/js/{name}.js").read_text(encoding="utf-8") + "</script>" for name in names
        )

    shell = '<!doctype html><html lang="ru">' + style + '<body class="ui-shell" data-shell-section="tasks">'
    return (
        shell + '<div class="shell-layout"><aside class="shell-sidebar"></aside>'
        '<a href="/web/tasks/80" data-unified-task-editor>Открыть задачу</a></div>'
        + parent
        + scripts("task-editor-dialog"),
        shell + body + scripts("shell", "ui-confirm", "task-editor-dialog", "model-picker", "task-methodology-sidebar"),
    )


def test_task_instructions_embedded_drawer():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_BIN"))
        for width, editable in [(1440, True), (390, True), (390, False)]:
            parent, child = _pages(editable)
            page = browser.new_page(viewport={"width": width, "height": 820})
            page.route(
                "**/*",
                lambda route: (
                    route.fulfill(
                        content_type="text/html; charset=utf-8",
                        body=child if "/web/tasks/80" in route.request.url else parent,
                    )
                    if route.request.resource_type == "document"
                    else route.abort()
                ),
            )
            page.goto("https://tasks.invalid/")
            page.set_default_timeout(5000)
            page.locator("[data-unified-task-editor]").click()
            dialog = page.locator("[data-unified-editor-dialog]")
            task = page.frame_locator("[data-unified-editor-dialog] iframe")
            toggle = task.locator("[data-methodology-toggle]")
            panel = task.locator("[data-methodology-sidebar]")
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(toggle).to_have_attribute("aria-label", "Инструкции агента · v4")
            expect(toggle).to_have_text("")
            expect(toggle.locator("svg.ui-icon")).to_have_count(1)
            expect(task.locator('[role="tablist"] [data-methodology-toggle]')).to_have_count(0)
            for dark in (False, True):
                for html in (page.locator("html"), task.locator("html")):
                    html.evaluate("(el, dark) => el.classList.toggle('dark', dark)", dark)
                surface = dialog.locator("header").evaluate("e => getComputedStyle(e).backgroundColor")
                expect(task.locator("body")).to_have_css("background-color", surface)
            if editable:
                task.locator('#task-edit input[name="title"]').fill("Несохранённая задача")
            toggle.click()
            expect(panel).to_be_visible()
            expect(panel).to_contain_text("Мониторинг")
            expect(dialog).to_have_css("border-top-left-radius", "0px")
            if width > 1000:
                nav = page.locator(".shell-sidebar")
                assert abs(dialog.bounding_box()["x"] - nav.bounding_box()["width"]) < 2
                expect(panel).to_have_css("border-left-width", "1px")
                assert panel.bounding_box()["x"] >= toggle.bounding_box()["x"] + toggle.bounding_box()["width"]
                page.locator("html").evaluate("el => el.dataset.sidebarCollapsed = 'true'")
                expect(dialog).to_have_css("width", f"{width - 64}px")
            else:
                expect(task.locator(".task-instructions-layer:modal")).to_be_visible()
                assert abs(panel.bounding_box()["width"] - width) <= 2
                assert panel.bounding_box()["y"] < 2
            panel.locator("[data-revision-trigger]").click()
            expect(panel.locator('[data-revision-item="3"]')).to_contain_text("модель")
            panel.locator("[data-revision-compare]").click()
            comparison = task.locator("[data-revision-dialog]")
            expect(comparison.locator("#task-diff-title")).to_contain_text("Мониторинг")
            expect(comparison.locator("pre").first).to_have_text("<b>Текст</b>")
            expect(comparison.locator("pre b")).to_have_count(0)
            page.keyboard.press("Escape")
            expect(comparison).to_be_hidden()
            expect(panel.locator("[data-revision-compare]")).to_be_focused()
            expect(panel.locator('[data-revision-item="4"] [data-revision-hide]')).to_have_count(0)
            if editable:
                panel.locator("[data-revision-hide]").click()
                task.locator("[data-confirm-accept]").click()
                expect(panel.locator('[data-revision-item="3"]')).to_be_hidden()
                panel.locator("[data-revision-reveal]").click()
                expect(panel.locator('[data-revision-item="3"]')).to_be_visible()
                panel.locator('[data-rollback-btn="3"]').click()
                expect(task.locator("#ui-confirm-message")).to_contain_text("v5")
                task.locator("[data-confirm-cancel]").click()
                expect(panel).to_be_visible()
                panel.locator("[data-scenario-open]").click()
                scenario = task.locator("[data-scenario-dialog]")
                expect(scenario.locator("iframe")).to_have_attribute(
                    "src", "https://tasks.invalid/web/scenarios/5?embedded=1"
                )
                scenario.locator("button").click()
                expect(panel.locator("[data-scenario-open]")).to_be_focused()
                model = panel.locator("[data-chat-model-picker]")
                model.locator("summary").click()
                expect(model.locator("[data-id='12']")).to_contain_text("Своя · Только текст")
                expect(model.locator("[data-health='good']")).to_be_visible()
                expect(model.locator(".chat-model-cap--text")).to_be_visible()
                expect(model.locator(".chat-model-detail")).to_have_count(0)
                expect(panel.locator('input[role="switch"][name="include_media"]')).to_have_count(1)
                model.locator("[data-id='12']").click()
                expect(model.locator("input[name='llm_model_id']")).to_have_value("12")
                panel.locator("[data-methodology-close]").focus()
                page.keyboard.press("Escape")
                expect(task.locator('#task-edit input[name="title"]')).to_have_value("Несохранённая задача")
            else:
                expect(
                    panel.locator("[data-rollback-btn], [data-methodology-save-btn], [data-revision-hide]")
                ).to_have_count(0)
                panel.locator("[data-methodology-close]").click()
            expect(panel).to_be_hidden()
            expect(toggle).to_be_focused()
            expect(dialog).to_be_visible()
            if width > 1000:
                expect(dialog).to_have_css("width", "640px")
            # A new document must not inherit the previous iframe's expanded layout.
            toggle.click()
            expect(panel).to_be_visible()
            task.locator("body").evaluate("() => location.reload()")
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(panel).to_be_hidden()
            dialog.locator("header form button").click()
            expect(dialog).to_be_hidden()
            page.locator("[data-unified-task-editor]").click()
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(panel).to_be_hidden()
            page.close()
        browser.close()


def test_standalone_panel_space_and_paged_source_selection():
    _, child = _pages(embedded=False, source_count=30)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": 1600, "height": 800})
        page.set_default_timeout(4000)
        page.route(
            "**/*",
            lambda route: (
                route.fulfill(content_type="text/html; charset=utf-8", body=child)
                if route.request.resource_type == "document"
                else route.abort()
            ),
        )
        page.goto("https://tasks.invalid/web/tasks/80?edit=1")
        panel = page.locator("[data-methodology-sidebar]")
        expect(panel).to_be_visible()
        assert page.locator(".shell-content").bounding_box()["width"] > 1500
        assert panel.evaluate("el => el.scrollHeight === el.clientHeight")
        expect(panel).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        grid = page.locator(".task-workspace-grid")
        shell = page.locator(".task-workspace-grid > .task-drawer-shell")
        expect(shell).to_have_css("border-top-width", "1px")
        # With the panel open the divider stops at the panel's inline border:
        # it is drawn by the card column, never across the side panel.
        shell_box, panel_box = shell.bounding_box(), panel.bounding_box()
        assert shell_box["x"] + shell_box["width"] <= panel_box["x"] + 1
        expect(page.locator("[data-member-picker] button")).to_be_disabled()
        expect(page.locator("[data-hub-agent-frame]")).to_have_count(0)
        save = panel.locator("[data-methodology-save-btn]")
        page.locator(".shell-content").evaluate("el => el.scrollTop = el.scrollHeight")
        expect(save).to_be_in_viewport()
        assert save.bounding_box()["y"] + save.bounding_box()["height"] < 720
        page.locator("[data-type-toggle]").click()
        rows = page.locator("[data-source-platform]:visible")
        expect(rows).to_have_count(6)
        expect(rows.first.locator('svg[aria-label="ВКонтакте"]')).to_be_visible()
        expect(page.locator("[data-task-save]")).to_be_disabled()
        page.locator("[data-source-more]").click()
        expect(rows).to_have_count(12)
        page.locator("[data-source-more]").click()
        page.locator("[data-source-more]").click()
        expect(rows).to_have_count(24)
        page.locator('input[name="source_ids"][value="20"]').check()
        expect(page.locator("[data-task-save]")).to_be_enabled()
        page.locator("[data-source-search]").fill("Источник 30")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Источник 30")
        page.locator("[data-type-close]").first.click()
        assert page.locator("#task-edit").evaluate("el => new FormData(el).getAll('source_ids')") == ["20"]
        # The horizontal divider belongs to the card column, not the open
        # panel: it must survive removal of the open-sidebar state. (The
        # harness loads the sidebar script twice, so toggle-close is not
        # exercised here; the class removal is what showPanel(null) does.)
        grid.evaluate("el => el.classList.remove('has-open-sidebar')")
        expect(shell).to_have_css("border-top-width", "1px")
        page.set_viewport_size({"width": 820, "height": 800})
        page.locator("[data-type-toggle]").click()
        expect(page.locator("dialog:modal [data-type-sidebar]")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("[data-type-toggle]")).to_be_focused()
        browser.close()


def test_task_shared_controls_dirty_state_and_lazy_chat():
    _, child = _pages(embedded=False, team=True, chat=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": 1440, "height": 800}, reduced_motion="reduce")
        page.set_default_timeout(4000)
        page.route(
            "**/*",
            lambda route: (
                route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=child if "/web/tasks/" in route.request.url else "<main>Диалог по задаче</main>",
                )
                if route.request.resource_type == "document"
                else route.abort()
            ),
        )
        page.goto("https://tasks.invalid/web/tasks/80?edit=1")
        save = page.locator("[data-task-save]")
        title = page.locator("#task-edit-name")
        expect(save).to_be_disabled()
        title.fill("Задача с правкой")
        expect(save).to_be_enabled()
        title.fill("Сбор публикаций")
        expect(save).to_be_disabled()
        members = page.locator("[data-member-picker]")
        members.locator("button").click()
        members.locator("input[type=search]").fill("Коллега 34")
        expect(save).to_be_disabled()
        expect(members.locator("[data-member-option]:visible")).to_have_count(1)
        selected = members.locator("[data-member-option]:visible")
        selected.click()
        expect(selected.locator("input")).to_be_checked()
        expect(selected.locator(".sc-choice-circle svg")).to_be_visible()
        expect(save).to_be_enabled()
        expect(members.locator("[data-member-summary]")).to_have_text("Коллега 34")
        page.keyboard.press("Escape")
        page.locator("[data-type-toggle]").click()
        expect(page.locator("#edit-task-scenario-trigger")).to_have_count(0)
        address = page.locator("[data-source-address-row] input[name=usernames]")
        expect(address).to_be_disabled()
        page.locator("[data-source-address-row] label").click()
        expect(address).to_be_enabled()
        address.fill("vk.com/club123")
        page.locator("[data-source-address-row] label").click()
        expect(address).to_be_disabled()
        page.locator("[data-type-close]").first.click()
        assert page.locator("#task-edit").evaluate(
            """el => ['scenario_id', 'collaborator_ids'].map(name => new FormData(el).getAll(name))"""
        ) == [["5"], ["34"]]
        frame = page.locator("[data-hub-agent-frame]")
        assert frame.get_attribute("src") is None
        page.locator('[data-hub-tab-btn="chat"]').click()
        expect(frame).to_have_attribute("src", "/web/chat?conversation=task:80&embedded=1")
        expect(page.frame_locator("[data-hub-agent-frame]").locator("main")).to_have_text("Диалог по задаче")
        page.locator('[data-hub-tab-btn="edit"]').click()
        expect(save).to_be_enabled()
        expect(members.locator("[data-member-summary]")).to_have_text("Коллега 34")
        browser.close()


def test_instruction_template_draft_discard():
    _, child = _pages(embedded=False)
    _, preview = _pages(embedded=False, preview=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_BIN"))
        page = browser.new_page(reduced_motion="reduce")
        page.set_default_timeout(4000)
        page.route(
            "**/*",
            lambda route: (
                route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=preview if "instruction-template" in route.request.url else child,
                )
                if route.request.resource_type in {"document", "fetch"}
                else route.abort()
            ),
        )
        page.goto("https://tasks.invalid/web/tasks/80?edit=1")
        for width, theme in ((1200, "light"), (375, "dark")):
            page.set_viewport_size({"width": width, "height": 800})
            page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
            toggle = page.locator("[data-methodology-toggle]").first
            toggle.click()
            panel = page.locator("[data-methodology-sidebar]")
            prompt = panel.locator("[name=base_prompt]")
            expect(prompt).to_have_value("Проверь публикации")
            panel.locator("#instruction-template-trigger").click()
            panel.locator('[data-popover-option="7"]').click()
            expect(prompt).to_have_value("Новая инструкция")
            expect(panel.locator("[data-effort-input]")).to_have_value("high")
            expect(panel.locator("[name=include_media]")).to_be_checked()
            expect(panel.locator("[data-methodology-save-btn]")).to_be_visible()
            prompt.fill("Изменено")
            panel.locator("[data-methodology-close]").click()
            expect(panel).to_be_hidden()
            toggle.click()
            expect(prompt).to_have_value("Проверь публикации")
            expect(panel.locator("[data-methodology-save-btn]")).to_be_hidden()
            panel.locator("[data-methodology-close]").click()
            expect(panel).to_be_hidden()
        browser.close()
