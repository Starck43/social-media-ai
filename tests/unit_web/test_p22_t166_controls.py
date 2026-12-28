"""Offline Russian controls in both themes, including keyboard and read-only rendering."""

import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2] / "app"


def render(*, owner=True, blocked=False, review=False, query_editor=False, update=True):
    env = Environment(loader=FileSystemLoader(ROOT / "web/templates"), autoescape=True, extensions=["jinja2.ext.do"])
    env.filters.update(ui_label=str, human_dt=str)
    search = dict(
        owner=owner,
        can_configure=owner and update,
        edit=(owner or query_editor) and update,
        runner=owner and not review and update,
        waiting=not review,
        review=review,
        blocked=blocked or review,
        report="Не подтверждено · 28.12.2026 03:01 UTC · запросов 3",
        limits=dict(scanned=17, inputs=9, requests=3, saved=9, comments=10),
        eligible=True,
        revision=3,
        parent=22,
        remaining=17,
        options=dict(daily=75, scanned=33),
    )
    return env.get_template("web/_search_batch.html").render(
        user=NS(id=10),
        tenant=NS(id=4),
        task=NS(id=44, query_fields=[{}] if query_editor else []),
        editable=owner and update,
        csrf="offline",
        search=search,
    )


@pytest.mark.parametrize(("width", "theme"), [(360, "light"), (360, "dark"), (1280, "light"), (1280, "dark")])
def test_controls(width, theme):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 760}, color_scheme=theme)
        page.route("**/*", lambda route: route.abort())
        page.set_content(f'<html class="{theme}"><body>{render()}</body></html>')
        for filename in ("theme.css", "ui.css"):
            page.add_style_tag(path=ROOT / "static/css" / filename)
        expect(page.get_by_text("Проверить до 17 публикаций", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Загрузить ещё до 17")).to_be_visible()
        expect(page.get_by_role("link", name="Уточнить запрос")).to_be_visible()
        page.locator("summary").focus()
        page.keyboard.press("Enter")
        expect(page.locator("[name=daily]")).to_have_value("75")
        expect(page.locator("[name=scanned]")).to_have_value("33")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.set_content(render(blocked=True))
        expect(page.get_by_role("button", name="Загрузить ещё до 17")).to_be_disabled()
        page.set_content(render(owner=False))
        expect(page.locator("form")).to_have_count(0)
        expect(page.get_by_text("Не подтверждено", exact=False)).to_be_visible()
        page.set_content(render(review=True))
        expect(page.get_by_text("Повтор заблокирован", exact=False)).to_be_visible()
        expect(page.get_by_text("Доступная квота исчерпана", exact=False)).to_have_count(0)
        expect(page.locator("[name=command][value=continue], [name=command][value=stop]")).to_have_count(0)
        expect(page.get_by_role("link", name="Уточнить запрос")).to_have_attribute(
            "href", "/web/tasks/44?edit=1#task-queries"
        )
        support = page.locator("summary").filter(has_text="Как обратиться в поддержку")
        support.focus()
        expect(support).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_text("задаче №44, запуск №22", exact=False)).to_be_visible()
        expect(page.get_by_text("Дождитесь ответа", exact=False)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.set_content(render(owner=False, review=True, query_editor=True))
        expect(page.get_by_role("link", name="Уточнить запрос")).to_have_attribute(
            "href", "/web/tasks/44?tab=manage#task-query-editor"
        )
        expect(page.locator("form")).to_have_count(0)
        page.set_content(render(owner=False, review=True))
        expect(page.get_by_text("Как обратиться в поддержку")).to_be_visible()
        expect(page.locator("form, a")).to_have_count(0)
        page.set_content(render(owner=True, review=True, update=False))
        expect(page.get_by_text("восстановить право", exact=False)).to_be_visible()
        expect(page.locator("form, a")).to_have_count(0)
        browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("actor, workspace", [(10, 7), (11, 4)])
async def test_batch_form_rejects_switched_actor_or_workspace(monkeypatch, actor, workspace):
    from fastapi import HTTPException
    from starlette.datastructures import FormData

    from app.web import task_surface

    async def form():
        return FormData({"actor": "10", "workspace": "4", "_csrf": "offline"})

    monkeypatch.setattr(task_surface, "ensure_csrf", lambda request, value: value == "offline")
    monkeypatch.setattr(task_surface, "get_current_user", lambda: NS(id=actor))
    with pytest.raises(HTTPException) as error:
        await task_surface.search_batch_action(NS(form=form, state=NS(tenant_id=workspace)), 44, 3, 22, "continue")
    assert error.value.status_code == 409
