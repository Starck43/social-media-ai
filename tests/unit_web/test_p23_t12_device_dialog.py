"""Real Chromium UI, IndexedDB and Web Locks. OPFS replaces the OS picker and HTTP is synthetic."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.browser_folder_fixtures import ORIGIN, PAGE, PICKER, Progress, workspace
from tests.shared.settings_layout_fixtures import ROOT
from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True


def test_close_keeps_read_alive_then_reopen_recovers_the_same_job():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        launcher = page.get_by_text("Open", exact=True)
        launcher.click()
        page.evaluate("async () => {await write('slow.md', 'local only'); window.hold='slow.md';}")
        page.locator("[data-bf=choose]").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
        expect(page.locator("[data-browser-body] > *")).to_have_count(0)
        with page.expect_response("**/browser-folders/heartbeat"):
            page.evaluate("window.beat()")
        assert server.calls == ["start", "heartbeat"]
        launcher.click()
        expect(page.locator("[data-bf=pause]")).to_be_visible()
        page.get_by_label("Закрыть поиск").click()
        with page.expect_response("**/browser-folders/complete"):
            page.evaluate("window.release()")
        launcher.click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert server.calls == ["start", "heartbeat", "complete"]
        assert page.evaluate("window.reads") == ["slow.md"] and len(context.pages) == 1


@pytest.mark.parametrize("reason", ["sleep", "offline"])
def test_interrupted_read_reconnect_and_recover_scoped_bookmark(reason):
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.get_by_text("Open", exact=True).click()
        page.evaluate("""async () => {
            await write("a.txt","personal A");
            await write("b.txt","personal B");
            for await (const name of (await navigator.storage.getDirectory()).keys()) window.hold = name;
        }""")
        page.locator("[data-bf=choose]").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        held = page.evaluate("window.hold")
        if reason == "sleep":
            page.evaluate("const now = Date.now(); Date.now = () => now + 91000; window.beat()")
        else:
            page.evaluate("window.dispatchEvent(new Event('offline'))")
        expect(page.locator("[data-bf=progress]")).to_contain_text("Приостановлено")
        assert server.row["processed"] == 1
        page.evaluate("window.release(); window.dispatchEvent(new Event('online'))")
        page.close()
        resumed = context.new_page()
        resumed.goto(PAGE + "?browser_folder=" + server.row["folder_id"])
        expect(resumed.locator("[data-bf=scan]")).to_have_text("Продолжить")
        assert resumed.url == PAGE and server.calls == ["start", "pause"]
        resumed.locator("[data-bf=scan]").click()
        expect(resumed.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert resumed.evaluate("window.reads") == [held]
        assert server.starts == [server.row["folder_id"]] * 2
        assert server.calls == ["start", "pause", "start", "complete"]


@pytest.mark.parametrize("width,theme,draft", [(390, "dark", False), (1366, "light", False), (390, "light", True)])
def test_scoped_card_preserves_edits_cancel_and_grant_selection(width, theme, draft):
    doc = render(
        draft=draft,
        task_overrides={
            "can_scan_folder": True,
            "can_edit_plan": True,
            "editor_draft": {"task_type": "documents"} if draft else {},
            "plan_values": {} if draft else {"task_type": "documents", "disk_limit": "19", "cron_expr": "@once"},
        },
    )
    progress = Progress(task_id=135, csrf="fixture-csrf", user_id=1, tenant_id=2)
    unexpected = []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if request.url.startswith(ORIGIN + "/web/browser-folders/"):
            return progress.route(route)
        if url.path == "/web/tasks/135" and request.method == "GET":
            return route.fulfill(content_type="text/html", body=doc)
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if request.method == "POST" or url.query:
            unexpected.append(url.path)
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 830}, color_scheme=theme)
        page.set_default_timeout(4000)
        page.add_init_script(PICKER)
        page.route("**/*", serve)
        page.goto(ORIGIN + "/web/tasks/135?edit=1")
        title = page.locator("#task-edit-name")
        title.fill("Новое название")
        if not draft:
            page.locator('[data-task-resource-open="disk.list_folder"]').click()
        launcher = page.locator('[data-browser-task="135"]')
        before = page.evaluate("JSON.stringify([...new FormData(document.getElementById('task-edit'))])")
        launcher.click()
        dialog = page.locator("#browser-folder-dialog")
        expect(dialog).to_be_visible()
        page.evaluate("""async () => {
            await write('private.md', 'unique text');
            const grants = FolderDeviceGrants.forScope(1, 2);
            await grants.choose();
            window.showDirectoryPicker = () => {throw new DOMException('Cancel', 'AbortError');};
        }""")
        dialog.locator("[data-bf=choose]").click()
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
        assert progress.calls == []
        launcher.click()
        dialog.locator("[data-bf=granted]").click()
        page.locator("[data-fs-label]").click()
        page.locator("[data-fs-apply]").click()
        expect(dialog.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        query = dialog.locator("[data-bf=query]")
        assert query.evaluate("el => !el.form && !el.name")
        query.fill("unique")
        query.press("Enter")
        expect(dialog.locator("article")).to_have_count(1)
        expect(dialog.get_by_text("Вставить фрагмент в черновик")).to_have_count(0)
        assert dialog.locator("[data-browser-body]").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.evaluate("JSON.stringify([...new FormData(document.getElementById('task-edit'))])") == before
        expect(query).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(launcher).to_be_focused()
        expect(title).to_have_value("Новое название")
        assert len(page.context.pages) == 1 and progress.calls == ["start", "complete"] and not unexpected
        browser.close()
