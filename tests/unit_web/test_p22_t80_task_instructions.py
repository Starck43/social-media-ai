"""P22-T80: offline Chromium checks of the real task drawer and same-origin task iframe."""

import os
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _pages(editable=True):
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
        visibility="private",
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
        models=[dict(id=12, name="Модель 12", source_label="Своя", capability_label="Только текст")],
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
    rendered = env.get_template("web/task_hub_detail.html").render(
        task=task,
        actions={"actions": [{"reference": "edit"}], "pending_decisions": []},
        embedded_editor=True,
        methodology_panel=panel,
        automation=dict(
            platforms={"vk": "ВКонтакте"},
            sources=[dict(id=n, name=f"Источник {n}", platform="vk") for n in range(1, 13)],
        ),
        can_manage=editable,
        receipts=[],
        members=[],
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
            expect(toggle).to_contain_text("Инструкции агента · v4")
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
            if editable:
                panel.locator('[data-rollback-btn="3"]').click()
                expect(task.locator("#ui-confirm-message")).to_contain_text("v5")
                task.locator("[data-confirm-cancel]").click()
                expect(panel).to_be_visible()
                panel.locator("[data-methodology-close]").focus()
                page.keyboard.press("Escape")
                expect(task.locator('#task-edit input[name="title"]')).to_have_value("Несохранённая задача")
            else:
                expect(panel.locator("[data-rollback-btn], [data-methodology-save-btn]")).to_have_count(0)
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
