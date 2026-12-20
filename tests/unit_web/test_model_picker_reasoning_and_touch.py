"""Browser checks for the shared model-picker macro and composer form boundary."""

from __future__ import annotations

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.web.deps import human_choice_label

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _render_picker_page(mode: str = "chat") -> str:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["ui_label"] = human_choice_label
    env.globals["static_v"] = lambda path: f"/static/{path}"
    models = [
        {
            "id": 10,
            "name": "DeepSeek 4.1 Flash",
            "label": "DeepSeek 4.1 Flash",
            "model_id": "deepseek-v4.1-flash",
            "provider_name": "ZRO",
            "description": "",
            "efforts": {
                "none": "Без размышлений",
                "low": "Низкая",
                "high": "Высокая",
                "max": "Максимальная",
            },
            "analyze": ["text", "image"],
            "call_health": "fair",
            "is_default": True,
            "is_effective_default": True,
        },
        {
            "id": 20,
            "name": "Mercury 3",
            "label": "Mercury 3",
            "model_id": "mercury-3",
            "provider_name": "ZRO",
            "description": "",
            "efforts": {"none": "Без размышлений", "low": "Низкая", "high": "Высокая"},
            "analyze": ["text"],
            "call_health": "fair",
            "is_default": False,
            "is_effective_default": False,
        },
        {
            "id": 30,
            "name": "Openrouter Free (Auto)",
            "label": "Openrouter Free (Auto)",
            "model_id": "openrouter/free",
            "provider_name": "OpenRouter",
            "description": "",
            "efforts": {},
            "analyze": ["text", "image"],
            "call_health": "poor",
            "is_default": False,
            "is_effective_default": False,
        },
    ]
    macro = env.get_template("web/_model_picker.html").module.model_picker
    picker_html = macro(models, 20, "none", mode, "Mercury 3")
    stylesheets = ["theme.css", "ui.css", "shell.css", "chat.css", "model-picker.css"]
    if mode == "task":
        stylesheets.append("task-editor.css")
    css = "\n".join((ROOT / "app/static/css" / name).read_text(encoding="utf-8") for name in stylesheets)
    js = (ROOT / "app/static/js/model-picker.js").read_text(encoding="utf-8")
    return f"""<!DOCTYPE html>
<html class="dark" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{css}
body {{ margin: 0; padding: 480px 16px 24px; }}
.chat-composer-bar {{ justify-content: flex-end; }}
</style></head><body class="ui-shell">
<form id="chat-model-form" method="post" action="/chat/model">
  <input type="hidden" name="_csrf" value="tok">
  <input type="hidden" name="conversation" value="task:17">
  <input type="hidden" name="embedded" value="1">
</form>
<form class="chat-composer" onsubmit="event.preventDefault(); window.__composerSubmitted = true;">
  <input type="hidden" name="thinking_effort" value="high">
  <div class="chat-composer-bar">
    <div class="chat-composer-tools {'task-methodology-panel' if mode == 'task' else ''}">{picker_html}</div>
  </div>
</form>
<script>{js}</script>
<script>
window.__submitted = [];
document.getElementById('chat-model-form').addEventListener('submit', (event) => {{
  event.preventDefault();
  const data = new FormData(event.target, event.submitter);
  window.__submitted.push(Object.fromEntries(data.entries()));
}});
</script>
</body></html>"""


@pytest.fixture
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw, pw.chromium.launch() as browser:
        yield browser


@pytest.mark.parametrize("composer_width", [500, 620])
def test_desktop_diagonal_hover_submits_effort(browser, composer_width):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.set_content(_render_picker_page())
    page.locator(".chat-composer-bar").evaluate("(bar, width) => bar.style.width = width + 'px'", composer_width)
    page.locator(".chat-model-trigger").click()
    page.locator('[data-chat-model-option][data-id="10"]').hover()
    high = page.locator('[data-detail="10"] button[value="10:high"]')
    high.wait_for(state="visible")
    box = high.bounding_box()
    assert box is not None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y, steps=15)
    assert high.is_visible()
    page.mouse.click(x, y)
    assert page.evaluate("window.__submitted") == [
        {"_csrf": "tok", "conversation": "task:17", "embedded": "1", "model_id": "10:high"}
    ]
    assert not page.evaluate("Boolean(window.__composerSubmitted)")
    page.close()


def test_chat_picker_follows_composer_width_without_window_resize(browser):
    from playwright.sync_api import expect

    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.set_content(_render_picker_page())
    picker = page.locator("[data-chat-model-picker]")
    detail = picker.locator("[data-chat-model-detail]")
    trigger = picker.locator("summary")
    row = picker.locator('[data-chat-model-option][data-id="10"]')
    high = detail.locator('button[value="10:high"]')

    def set_width(width):
        page.locator(".chat-composer-bar").evaluate("(bar, width) => bar.style.width = width + 'px'", width)

    set_width(470)
    trigger.click()
    expect(detail).to_be_hidden()
    row.click()
    expect(high).to_be_visible()
    assert page.evaluate("window.__submitted") == []
    high.click()
    assert page.evaluate("window.__submitted.at(-1).model_id") == "10:high"

    trigger.click()
    trigger.click()
    for width, layout in [(450, "stepped"), (478, "stepped"), (479, "split"), (500, "split"), (470, "stepped")]:
        set_width(width)
        expect(picker).to_have_attribute("data-picker-layout", layout)
        if layout == "split":
            expect(detail).to_be_visible()
        else:
            expect(detail).to_be_hidden()

    assert page.evaluate("innerWidth") == 1280
    row.focus()
    row.press("ArrowRight")
    expect(detail).to_be_visible()
    detail.locator('button[value="10:max"]').press("Enter")
    assert page.evaluate("window.__submitted.at(-1).model_id") == "10:max"
    detail.locator('button[value="10:max"]').press("Escape")
    expect(row).to_be_focused()
    expect(detail).to_be_hidden()
    row.press("Escape")
    expect(trigger).to_be_focused()
    assert not page.evaluate("Boolean(window.__composerSubmitted)")
    page.close()


def test_touch_opens_effort_step_and_leaves_no_effort_models_direct(browser):
    page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    page.set_content(_render_picker_page())
    trigger = page.locator(".chat-model-trigger")
    model_list = page.locator(".chat-model-picker-list")
    detail = page.locator(".chat-model-detail")
    row = page.locator('[data-chat-model-option][data-id="10"]')
    trigger.tap()
    assert model_list.is_visible() and not detail.is_visible()
    row.tap()
    assert page.evaluate("window.__submitted") == []
    assert detail.is_visible() and not model_list.is_visible()
    page.locator("[data-chat-model-back]").tap()
    assert model_list.is_visible() and not detail.is_visible()
    row.tap()
    detail.locator('button[value="10:max"]').tap()
    assert page.evaluate("window.__submitted.at(-1).model_id") == "10:max"
    page.locator("[data-chat-model-back]").tap()
    page.locator('[data-chat-model-option][data-id="30"]').tap()
    assert page.evaluate("window.__submitted.at(-1).model_id") == "30"
    page.close()


@pytest.mark.parametrize("mode", ["scenario", "task"])
def test_model_only_picker_keeps_its_parent_reasoning_control(browser, mode):
    page = browser.new_page(viewport={"width": 768, "height": 1024}, has_touch=True, is_mobile=True)
    page.set_content(_render_picker_page(mode))
    picker = page.locator("[data-chat-model-picker]")
    picker.locator("summary").tap()
    assert picker.locator("[data-chat-model-detail]").count() == 0
    picker.locator('[data-chat-model-option][data-id="10"]').tap()
    assert picker.locator('input[name="llm_model_id"]').input_value() == "10"
    assert page.locator('input[name="thinking_effort"]').input_value() == "high"
    assert page.evaluate("window.__submitted") == []
    page.close()
