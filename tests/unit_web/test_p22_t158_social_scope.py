"""P22-T158 — one scope per platform, shared by the wizard and inline editor."""

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from app.web.deps import templates

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "wizard,width,theme", [(True, 375, "dark"), (False, 1200, "light"), (True, 1200, "light"), (False, 375, "dark")]
)
def test_mixed_scope_submission(wizard, width, theme):
    macro = templates.env.get_template("web/_social_fields.html").module
    catalog = {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"}
    rows = [
        dict(id=4, platform="max", name="Чат MAX", source_type="chat"),
        dict(id=1, platform="vk", name="Группа", source_type="group"),
        dict(id=2, platform="telegram", name="Канал", source_type="channel"),
        dict(id=3, platform="vk", name="old-query", source_type="search", query_anchor=True),
    ]
    selected = ["vk", "telegram"]
    content = macro.platforms(catalog, selected) + macro.sources(rows, catalog, selected, [1, 3], {}, wizard=wizard)
    assert "search_everywhere" not in content and 'name="source_types"' not in content
    assert "old-query" not in content and 'name="source_ids" value="3"' not in content
    attr = "data-task-editor" if wizard else "data-inline-social-fields data-inline-plan-editor"
    css = "".join((ROOT / f"app/static/css/{name}.css").read_text() for name in ("theme", "ui", "shell", "task-editor"))
    scripts = "".join(
        f"<script>{(ROOT / f'app/static/js/{name}.js').read_text()}</script>"
        for name in ("shell", "task-editor-dialog")
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 780})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_content(
            f'<html class="{theme}" data-theme="{theme}"><style>{css}</style><body class="ui-shell">'
            f'<form {attr}>{content}<div data-inline-vk-city><input name="city"></div>'
            f"<div data-telegram-discovery>Telegram</div></form>{scripts}</body></html>"
        )
        page.set_default_timeout(2500)
        hint = page.locator("[data-scope-hint]")
        assert "Telegram" in hint.inner_text() and "фраз" in hint.inner_text()
        page.fill('[name="queries"]', "Киров")
        assert "ВКонтакте" in hint.inner_text() and "выбран" in hint.inner_text() and "Telegram" in hint.inner_text()
        assert not page.locator("[name=city]").is_enabled()
        assert page.locator("[data-telegram-discovery]").is_visible()
        page.locator('[name=source_ids][value="2"]').press("Space")
        assert not page.locator("[data-telegram-discovery]").is_visible()
        page.locator('[name=source_ids][value="1"]').press("Space")
        assert page.locator("[name=city]").is_enabled()
        data = page.evaluate("Array.from(new FormData(document.querySelector('form')))")
        assert ["source_ids", "2"] in data and ["source_ids", "1"] not in data
        assert ["queries", "Киров"] in data and ["platforms", "max"] not in data
        page.locator('[name=platforms][value="max"]').press("Space")
        assert "Глобального поиска в MAX нет" in hint.inner_text()
        assert page.locator("[data-max-setup]").is_visible()
        page.locator('[name=source_ids][value="4"]').press("Space")
        assert "MAX — поиск в выбранных" in hint.inner_text()
        page.fill('[name="queries"]', "")
        assert "MAX — все публикации" in hint.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        browser.close()


def test_explicit_save_uses_canonical_public_address():
    from app.services.workspace.task_results_view import _discovered_source_link

    assert _discovered_source_link("vk", {"external_id": "-51_2"}).endswith("source_type=group&external_id=club51")
    assert _discovered_source_link("telegram", {"permalink": "https://t.me/my_channel/42"}).endswith(
        "source_type=channel&external_id=my_channel"
    )
    assert not _discovered_source_link("telegram", {"permalink": "https://t.me/c/222/42"})
    assert not _discovered_source_link("vk", {"external_id": "51_2"})
    assert not _discovered_source_link("vk", {"external_id": "-51_2", "content_type": "comment"})
    assert not _discovered_source_link("max", {"external_id": "-51_2"})


def test_max_dialog_preserves_the_draft_and_selects_verified_chat():
    macro = templates.env.get_template("web/_social_fields.html").module
    catalog = {"max": "MAX"}
    content = macro.platforms(catalog, ["max"]) + macro.sources(
        [], catalog, ["max"], [], {"queries": "Смета"}, wizard=True
    )
    dialog = templates.env.get_template("web/_source_connect_dialog.html").render(
        icon=templates.env.get_template("web/_icons.html").module.icon
    )
    card = templates.env.get_template("web/_source_connect_card.html")

    def response(selected=None):
        return card.render(
            card={"platform": "max", "plan_allowed": True},
            workspace_connection_write=True,
            source_connect="max",
            service_state="connected" if selected else "add",
            max_source=selected,
            workspace_connection_rows=[],
            tenant={"id": 7},
            csrf="synthetic",
            flashes=[],
        )

    scripts = "".join(
        f"<script>{(ROOT / f'app/static/js/{name}.js').read_text()}</script>"
        for name in ("shell", "task-editor-dialog", "source-connect")
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 375, "height": 740})
        page.set_default_timeout(3500)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route(
            "https://app.test/",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"<html><body><form data-task-editor>{content}</form>{dialog}{scripts}</body></html>",
            ),
        )
        page.route(
            "**/web/settings?tab=connections",
            lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=response()),
        )

        def saved(route):
            assert route.request.method == "POST" and route.request.headers["x-source-connect"] == "max"
            assert "tenant_id=7" in route.request.post_data and "chat_id=-55" in route.request.post_data
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=response(dict(id=45, platform="max", name="Стройка", external_id="-55")),
            )

        page.route("**/web/sources/max/connect", saved)
        page.goto("https://app.test/")
        page.locator("[data-source-connect=max]").click()
        page.fill("[name=chat_id]", "-55")
        page.fill("[name=bot_token]", "synthetic-token")
        page.locator("#source-connect-dialog form button").click()
        page.wait_for_selector(".source-connect-success")
        page.locator("#source-connect-dialog [data-dialog-close]").click()
        assert page.locator("[name=source_ids]:checked").input_value() == "45"
        assert "MAX — поиск в выбранных" in page.locator("[data-scope-hint]").inner_text()
        assert page.locator("[name=queries]").input_value() == "Смета"
        assert "synthetic-token" not in page.content()
        assert not errors
        browser.close()
