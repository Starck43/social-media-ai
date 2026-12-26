"""Q-26 social source selection and discovery stay separate."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from playwright.sync_api import sync_playwright
from starlette.datastructures import FormData

from app.web import task_editor
from app.web.deps import templates

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["vk", "telegram", "max"])
async def test_phrases_filter_bound_sources(platform):
    source = dict(
        id=3, platform=platform, query_anchor=False, capability="vk.posts.read", pin={"selection": {"mode": "user"}}
    )
    fields = [("platforms", platform), ("source_ids", "3"), ("queries", "Киров")]
    with patch.object(task_editor, "_sources", AsyncMock(return_value=[source])):
        plan, _ = await task_editor.social_plan(object(), (1, 1, "admin"), FormData(fields))
        collection = plan["steps"][0]["parameters"]["collection"]
        assert collection["queries"] == ["Киров"]
        assert not collection.get("discovery", {}).get("queries")
        fields.append(("search_everywhere", "yes"))
        plan, _ = await task_editor.social_plan(object(), (1, 1, "admin"), FormData(fields))
        discovery = plan["steps"][0]["parameters"]["collection"].get("discovery", {})
        assert not discovery.get("queries")
        assert plan["steps"][0]["parameters"]["search_platforms"] == []
        unfiltered, _ = await task_editor.social_plan(object(), (1, 1, "admin"), FormData(fields[:2]))
        assert unfiltered["steps"][0]["parameters"]["collection"]["queries"] == []


def test_picker_submission_in_both_surfaces():
    macro = templates.env.get_template("web/_social_fields.html").module
    catalog = {"vk": "ВКонтакте", "telegram": "Telegram"}
    rows = [
        dict(id=i, platform="vk", name=f"Группа {i}", source_type="group", source_type_label="Группа")
        for i in range(1, 11)
    ]
    rows.append(dict(id=11, platform="vk", name="old-query", source_type="search", query_anchor=True))
    bound = macro.sources(rows, catalog, ["vk"], [11], {}, {"search_everywhere": "yes", "source_types": ["group"]})
    assert 'name="source_ids" value="11"' not in bound and "old-query" not in bound
    assert 'name="source_types"' not in bound
    css = "".join((ROOT / f"app/static/css/{name}.css").read_text() for name in ("ui", "shell", "task-editor"))
    scripts = "".join(
        f"<script>{(ROOT / f'app/static/js/{name}.js').read_text()}</script>"
        for name in ("shell", "task-editor-dialog")
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for wizard, width, theme in [(True, 375, "dark"), (False, 1200, "light")]:
            attrs = "data-task-editor" if wizard else "data-inline-social-fields data-inline-plan-editor"
            page = browser.new_page(viewport={"width": width, "height": 780})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            content = (
                macro.platforms(catalog, ["vk"])
                + macro.sources(rows, catalog, ["vk"], [], {}, wizard=wizard)
                + macro.period("since")
            )
            assert "old-query" not in content and "Глобальный поиск" not in content
            page.set_content(
                f'<html class="{theme}" data-theme="{theme}"><style>{css}</style><body class="ui-shell">'
                f"<form {attrs}>{content}</form>{scripts}</body></html>"
            )
            page.set_default_timeout(2000)
            assert page.locator("[data-source-platform]:visible").count() == 6
            assert not page.locator("[data-vk-expand]").is_visible()
            page.locator("[data-source-more]").click()
            page.keyboard.press("Space")
            assert page.locator("input[name=source_ids]:checked").input_value() == "7"
            page.locator("[data-source-search]").fill("Группа 1")
            assert page.locator("[data-source-platform]:visible").count() == 2
            page.locator('[name="queries"]').fill("Киров")
            assert "выбран" in page.locator("[data-scope-hint]").inner_text()
            page.locator("#social-match-trigger").click()
            page.locator('[data-popover-option="all"]').click()
            data = page.evaluate("Array.from(new FormData(document.querySelector('form')))")
            assert (
                ["source_ids", "7"] in data
                and ["queries", "Киров"] in data
                and all(key != "search_everywhere" for key, _ in data)
                and ["queries_match", "all"] in data
            )
            page.locator("input[value=vk]").press("Space")
            assert not page.evaluate("new FormData(document.querySelector('form')).has('search_everywhere')")
            assert not page.evaluate("new FormData(document.querySelector('form')).has('source_ids')")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors
            page.close()
        browser.close()
