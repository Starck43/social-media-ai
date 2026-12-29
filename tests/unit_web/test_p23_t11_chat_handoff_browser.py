"""Browser verification of the embedded task-chat -> T08 folder picker handoff (P23-T11)."""

from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
CHAT_JS = (ROOT / "app/static/js/chat.js").read_text(encoding="utf-8")
SIDEBAR_JS = (ROOT / "app/static/js/task-methodology-sidebar.js").read_text(encoding="utf-8")


def _extract_chat_click_block() -> str:
    start = CHAT_JS.index("// Event delegation for JSON copy buttons and embedded T08 resource handoff links")
    end = CHAT_JS.index("// The page scrolls inside .shell-content", start)
    return CHAT_JS[start:end]


def _extract_sidebar_handoff_block() -> str:
    start = SIDEBAR_JS.index('if (chatFrame) {\n        window.addEventListener("message"')
    end = SIDEBAR_JS.index("const questions = context?.querySelector", start)
    return SIDEBAR_JS[start:end]


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 390, "height": 844}])
def test_embedded_chat_handoff_opens_t08_control_or_falls_back_to_recovery_url(viewport):
    chat_block = _extract_chat_click_block()
    sidebar_block = _extract_sidebar_handoff_block()

    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page(viewport=viewport)

            # Serve parent task card + same-origin embedded chat iframe via route interception.
            chat_html = f"""<!doctype html>
<html><body>
<div id="messages">
  <a id="good-link" href="/web/tasks/42/automation?step=documents">Настроить папку диска</a>
  <a id="wrong-task" href="/web/tasks/99/automation?step=documents">Чужая задача</a>
  <a id="wrong-step" href="/web/tasks/42/automation?step=erp">Неподдерживаемый шаг</a>
</div>
<script>
const ctx = {{ conversation: {{ kind: 'task', task_id: 42 }}, notice: '' }};
(function() {{
  {chat_block}
}}).call(ctx);
</script>
</body></html>"""

            parent_html = f"""<!doctype html>
<html><body>
<div data-task-drawer-root data-task-id="42">
  <button type="button" data-hub-tab-btn="edit">Редактировать</button>
  <button type="button" data-task-resource-open="disk.list_folder" aria-expanded="false">Настроить источники</button>
  <iframe data-hub-agent-frame src="http://handoff.local/chat"></iframe>
</div>
<script>
window.__events = [];
const root = document.querySelector("[data-task-drawer-root]");
const grid = root;
const taskId = 42;
const embedded = true;
const chatFrame = root.querySelector("[data-hub-agent-frame]");
grid.querySelector('[data-hub-tab-btn="edit"]').addEventListener("click", () => window.__events.push("tab:edit"));
grid.querySelector('[data-task-resource-open="disk.list_folder"]').addEventListener("click", (ev) => {{
  ev.currentTarget.setAttribute("aria-expanded", "true");
  window.__events.push("open:disk.list_folder");
}});
{sidebar_block}
</script>
</body></html>"""

            def handle(route):
                url = route.request.url
                if url == "http://handoff.local/task":
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=parent_html)
                elif url == "http://handoff.local/chat":
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=chat_html)
                elif url.startswith("http://handoff.local/web/tasks/42/automation?step=documents"):
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<h1>T08 Documents</h1>")
                else:
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<h1>Other</h1>")

            page.route("http://handoff.local/**", handle)
            page.goto("http://handoff.local/task", wait_until="networkidle")
            frame = page.frame(url="http://handoff.local/chat")
            assert frame is not None

            # Wrong anchor / wrong step links must NOT trigger parent T08 picker.
            page.evaluate("""() => {
                window.postMessage({type: 'task-chat:open-resource-picker', taskId: 99, operation: 'disk.list_folder'}, location.origin);
                window.postMessage({type: 'task-chat:open-resource-picker', taskId: 42, operation: 'erp.sync'}, location.origin);
            }""")
            assert page.evaluate("window.__events") == []

            # Clicking the valid T08 link inside embedded chat opens Edit + [data-task-resource-open="disk.list_folder"].
            frame.locator("#good-link").click()
            page.wait_for_function("window.__events.length === 2")
            assert page.evaluate("window.__events") == ["tab:edit", "open:disk.list_folder"]
            assert page.locator('[data-task-resource-open="disk.list_folder"]').get_attribute("aria-expanded") == "true"

            # Clicking again while already expanded keeps it open instead of toggling closed.
            frame.locator("#good-link").click()
            page.wait_for_timeout(100)
            assert page.locator('[data-task-resource-open="disk.list_folder"]').get_attribute("aria-expanded") == "true"

            # When the task card has no inline Edit control yet (unconfigured draft), falls back to T08 recovery URL.
            page.evaluate(
                """() => { document.querySelector('[data-task-resource-open="disk.list_folder"]').remove(); }"""
            )
            frame.locator("#good-link").click()
            page.wait_for_url("http://handoff.local/web/tasks/42/automation?step=documents&embedded=1")
            assert "T08 Documents" in page.content()
        finally:
            browser.close()
