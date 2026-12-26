"""City selector in both collection surfaces with a deterministic directory."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2] / "app"


@pytest.mark.parametrize("wizard", [True, False])
@pytest.mark.parametrize("width,theme", [(375, "dark"), (1200, "light")])
def test_city_submission(wizard, width, theme):
    macro = Environment(loader=FileSystemLoader(ROOT / "web/templates")).get_template("web/_social_fields.html").module
    catalog = {"vk": "ВКонтакте"}
    content = macro.platforms(catalog, ["vk"]) + macro.sources([], catalog, ["vk"], [], {}, wizard=wizard)
    scope = "data-task-editor" if wizard else "data-inline-social-fields"
    block = "data-vk-city-box" if wizard else "data-inline-vk-city"
    picker = macro.city_picker({"city": "Москва", "city_id": 1})
    css = "".join((ROOT / f"static/css/{name}.css").read_text() for name in ("theme", "ui", "shell", "task-editor"))
    js = "".join(
        f"<script>{(ROOT / f'static/js/{name}.js').read_text()}</script>" for name in ("shell", "task-editor-dialog")
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 780})
        page.set_default_timeout(3000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("""window.fetch = async url => {
            const q = new URL(url).searchParams.get("q");
            if (q === "ст") {
                await new Promise(resolve => setTimeout(resolve, 500));
                return {ok:true,json:async()=>({cities:[{id:2,title:"Устаревший"}]})};
            }
            const cities = q ? [{id:66,title:"Киров",region:"Кировская область"},
                {id:67,title:"Киров",region:"Калужская область"}] : [{id:1,title:"Москва"}];
            return {ok:true,json:async()=>({cities})};
        }""")
        page.route(
            "**/*",
            lambda r: r.fulfill(
                content_type="text/html",
                body=(
                    f'<html class="{theme}" data-theme="{theme}"><meta charset="utf-8"><style>{css}</style><body class="ui-shell">'
                    f"<form {scope}>{content}<div {block}>{picker}</div></form>{js}</body></html>"
                ),
            ),
        )
        page.goto("http://local.test/")
        root = page.locator("[data-vk-cities-endpoint]")
        trigger = root.locator("[data-popover-trigger]")
        assert trigger.inner_text().strip() == "Москва"
        trigger.click()
        root.locator('[data-title="Москва"]').wait_for()
        search = root.locator("input[type=search]")
        search.fill("ст")
        page.wait_for_timeout(300)
        search.fill("кир")
        root.get_by_text("Калужская область").wait_for()
        page.wait_for_timeout(300)
        assert not root.locator('[data-title="Устаревший"]').count()
        search.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        data = "Object.fromEntries(new FormData(document.querySelector('form')))"
        assert page.evaluate(data)["city_id"] == "67"
        assert page.evaluate(data)["city"] == "Киров"
        assert trigger.inner_text().strip() == "Киров"
        root.get_by_label("Очистить город").click()
        assert page.evaluate(data)["city"] == page.evaluate(data)["city_id"] == ""
        assert trigger.inner_text().strip() == "Все города"
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()
