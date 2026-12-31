"""Exercise the receipt-bound action UI against synthetic calendar endpoint responses."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.web.deps import templates

__source_only__ = True
STATIC = Path(__file__).resolve().parents[2] / "app/static"
PAGE = "https://app.invalid/web/tasks/7"
TARGET = {
    "event_id": 21,
    "connection_id": 4,
    "title": "Синтетическое событие",
    "start": "2027-02-03T10:00",
    "end": "2027-02-03T11:00",
    "timezone": "Europe/Moscow",
    "destination": "Тестовый календарь",
}
BEFORE = {
    "title": TARGET["title"],
    "start": "03.02.2027 10:00",
    "end": "03.02.2027 11:00",
    "timezone": TARGET["timezone"],
}


@pytest.mark.parametrize("change", ["unavailable", "update", "delete"])
def test_receipt_bound_event_actions(change):
    page_html = templates.env.get_template("web/_task_event.html").render(
        task={"id": 7, "version": 3, "timezone": "UTC"}, csrf="synthetic", event_context="opaque"
    )
    page_html += templates.env.get_template("web/_confirm.html").render()
    page_html += '<script src="/static/js/ui-confirm.js"></script><script src="/static/js/task-event.js"></script>'
    requests = []

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        assert url.hostname == "app.invalid"
        if url.path.startswith("/static/"):
            return route.fulfill(path=STATIC / url.path.removeprefix("/static/"))
        if request.url == PAGE:
            return route.fulfill(content_type="text/html; charset=utf-8", body=page_html)
        assert request.method == "POST"
        operation = url.path.rsplit("/", 1)[-1]
        data = request.post_data
        requests.append(operation)
        for fragment in ['name="_csrf"\r\n\r\nsynthetic', 'name="context"\r\n\r\nopaque']:
            assert fragment in data
        if operation == "destinations":
            result = {"linked": "synced"}
            if change != "unavailable":
                result["editable"] = TARGET
            return route.fulfill(json=result)
        for field, value in {"change": change, "event_id": 21, "connection_id": 4}.items():
            assert f'name="{field}"\r\n\r\n{value}\r\n' in data
        if change == "delete":
            for field in ("title", "start", "end", "timezone"):
                assert f'name="{field}"' not in data
        else:
            for field, value in {
                "title": "Изменённое название",
                "start": "2027-02-03T12:00",
                "end": "2027-02-03T13:00",
                "timezone": TARGET["timezone"],
            }.items():
                assert f'name="{field}"\r\n\r\n{value}\r\n' in data
        if operation == "preview":
            assert 'name="confirm"' not in data
            return route.fulfill(
                json={
                    "change": change,
                    "destination": TARGET["destination"],
                    "before": BEFORE,
                    "title": "Изменённое название",
                    "start": "03.02.2027 12:00",
                    "end": "03.02.2027 13:00",
                    "timezone": TARGET["timezone"],
                    "confirmation": "synthetic-preview",
                }
            )
        assert operation == "confirm"
        assert 'name="confirmation"\r\n\r\nsynthetic-preview' in data and 'name="confirm"\r\n\r\nyes' in data
        return route.fulfill(json={"state": "succeeded"})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 860}, color_scheme="dark")
        page.set_default_timeout(4000)
        page.route("**/*", respond)
        page.goto(PAGE)
        page.locator("[data-task-event] > summary").press("Enter")
        form = page.locator("[data-event-form]")
        status = page.get_by_role("status")
        if change == "unavailable":
            expect(status).to_contain_text("Событие уже добавлено")
            expect(form).to_be_hidden()
            assert requests == ["destinations"]
            browser.close()
            return
        expect(form.get_by_label("Название")).to_have_value(TARGET["title"])
        expect(form.get_by_label("Начало")).to_have_value(TARGET["start"])
        expect(form.get_by_label("Окончание")).to_have_value(TARGET["end"])
        expect(form.get_by_label("Часовой пояс")).to_have_value(TARGET["timezone"])
        expect(form.get_by_text("Календарь для записи")).to_be_hidden()
        if change == "update":
            form.get_by_label("Название").fill("Изменённое название")
            form.get_by_label("Начало").fill("2027-02-03T12:00")
            form.get_by_label("Окончание").fill("2027-02-03T13:00")
            form.get_by_role("button", name="Проверить изменения").press("Enter")
        else:
            form.get_by_role("button", name="Удалить событие").press("Enter")
        review = page.locator("[data-event-review]")
        expect(review).to_contain_text(TARGET["title"])
        expect(review).to_contain_text(BEFORE["start"])
        expect(review).to_contain_text(TARGET["destination"])
        expect(review.get_by_role("heading")).to_be_focused()
        assert requests == ["destinations", "preview"]
        confirm = review.locator("[data-event-confirm]")
        if change == "delete":
            confirm.press("Enter")
            dialog = page.get_by_role("dialog")
            for text in (TARGET["title"], TARGET["destination"], BEFORE["start"], "Задача останется"):
                expect(dialog).to_contain_text(text)
            page.keyboard.press("Escape")
            expect(confirm).to_be_focused()
            assert requests == ["destinations", "preview"]
            confirm.press("Enter")
            dialog.get_by_role("button", name="Удалить событие").press("Enter")
            expect(status).to_contain_text("Событие удалено из календаря")
        else:
            expect(review).to_contain_text("Изменённое название")
            expect(review).to_contain_text("03.02.2027 12:00")
            confirm.evaluate("button => { button.click(); button.click(); }")
            expect(status).to_contain_text("Событие в календаре изменено")
        assert requests == ["destinations", "preview", "confirm"]
        browser.close()
