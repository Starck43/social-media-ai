"""Drive membership is a task draft, not a second editor of Settings grants."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment
from tests.unit_web.test_p23_t04_folder_dialog import CSRF, ROOT_REF, ROOT_ROW, SCOPE, DialogTransport

__source_only__ = True
EDITOR = "https://fixture.test/web/tasks/13?edit=1"
DRAFT = "a" * 32


def _folder(provider, slot, key):
    return {
        "disk_key": key,
        "disk_name": provider + " · Reports",
        "provider": provider,
        "binding": {"resource_id": slot},
    }


@pytest.mark.parametrize("width", [390, 1280])
def test_task_inputs_survive_refresh_without_reassigning_equal_names(width):
    transport = DialogTransport()
    first = _folder("google_drive", 41, "first")
    second = _folder("google_drive", 41, "second")
    yandex = _folder("yandex_disk", 22, "third")
    choices = [first, second, yandex]
    calls = []
    dialog = (
        environment()
        .get_template("web/_task_folder_dialog.html")
        .render(request={"state": {"tenant_id": 20, "web_user": {"id": 10}}})
    )
    panel = environment().get_template("web/_task_folder_panel.html")
    html = panel.render(
        picker_id=13,
        values={"task_type": "documents", "disk_key": "first"},
        automation={"disk_folders": choices, "drive_visible": True},
    )

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "fixture.test"
        if req.url == EDITOR:
            return route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""
                <!doctype html><style>svg {{width:1em;height:1em}}</style>
                <form id="task"><input type="hidden" name="task_type" value="documents">
                <input type="hidden" name="_csrf" value="fixture">{html}</form>{dialog}""",
            )
        if url.path == "/web/tasks/eligible-sources":
            assert req.method == "GET" and url.query == "task_kind=documents"
            return route.fulfill(json={"sources": choices, "truncated": False})
        assert req.method == "POST" and url.path == "/web/tasks/folders/22/select"
        form = {k: v[0] for k, v in parse_qs(req.post_data, keep_blank_values=True).items()}
        assert (form["task_id"], form["key"], form["access"], form["_csrf"]) == ("13", "third", "list", "fixture")
        calls.append(form["action"])
        if form["action"] == "open":
            return route.fulfill(json=dict(transport.view(), draft=DRAFT))
        assert (form["browser"], form["scope"], form["draft"]) == (CSRF, SCOPE, DRAFT)
        if form["action"] == "list":
            return route.fulfill(
                json={
                    "current": ROOT_ROW,
                    "parent": None,
                    "items": [],
                    "next_offset": None,
                    "revision": transport.revision,
                }
            )
        assert form["action"] == "return" and json.loads(form["choices"]) == [ROOT_ROW["choice"]]
        return route.fulfill(json={"refs": [ROOT_REF]})

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 800})
        page.set_default_timeout(4000)
        page.route("**/*", serve)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(EDITOR)
        for script in ("folder-selection.js", "task-folders.js"):
            page.add_script_tag(path=ROOT / "app/static/js" / script)
        form = page.locator("#task")

        def selected():
            return form.evaluate("form=>new FormData(form).getAll('disk_key')")

        assert selected() == ["first"]
        third = form.locator('input[value="third"]')
        third.press("Space")
        check = page.locator("[data-fs-check]")
        expect(check).to_be_enabled()
        check.press("Space")
        page.keyboard.press("Escape")
        assert selected() == ["first"] and calls == ["open", "list"]
        third.press("Space")
        check.press("Space")
        page.locator("[data-fs-apply]").click()
        expect(form.locator("[name=disk_draft]")).to_have_value(DRAFT)
        assert selected() == ["first", "third"]
        form.locator('input[value="second"]').press("Space")
        assert selected() == ["first", "third", "second"]
        assert calls == ["open", "list", "open", "list", "return"]
        # Revoke only one of two identically labelled resources in Settings.
        choices.remove(first)
        form.locator("[data-refresh-disks]").click()
        expect(form.locator("[data-disk-status]")).to_contain_text("Источник недоступен")
        assert selected() == ["first", "third", "second"]
        form.locator('input[value="first"]').press("Space")
        assert selected() == ["third", "second"]
        form.locator("[data-refresh-disks]").click()
        expect(form.locator('input[value="first"]')).to_have_count(0)
        assert selected() == ["third", "second"] and not errors
        browser.close()
