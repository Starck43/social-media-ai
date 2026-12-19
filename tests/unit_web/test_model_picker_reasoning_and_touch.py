"""Desktop diagonal-hover reasoning selection & touch sequential 2-step model picker."""

from __future__ import annotations

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[2]


def _render_picker_page(selected: int | None = 20, effort: str | None = "none") -> str:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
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
    picker_html = macro(models, selected, effort, "chat", "Mercury 3" if selected == 20 else "DeepSeek 4.1 Flash")
    css = "\n".join(
        (ROOT / "app/static/css" / name).read_text(encoding="utf-8")
        for name in ("theme.css", "ui.css", "shell.css", "chat.css", "model-picker.css")
    )
    js = (ROOT / "app/static/js/model-picker.js").read_text(encoding="utf-8")
    return f"""<!DOCTYPE html>
<html class="dark" data-theme="dark"><head><meta charset="utf-8">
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
  <div class="chat-composer-bar"><div class="chat-composer-tools">{picker_html}</div></div>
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


def test_desktop_diagonal_hover_and_touch_two_step_picker():
    playwright = pytest.importorskip("playwright.sync_api")
    html = _render_picker_page(selected=20, effort="none")

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            # 1. Desktop: hover DeepSeek 4.1 Flash, move diagonally over Mercury 3 to "Высокая", click -> submits 10:high
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html)
            page.click(".chat-model-trigger")
            row_box = page.locator('[data-chat-model-option][data-id="10"]').bounding_box()
            assert row_box is not None
            page.mouse.move(row_box["x"] + 60, row_box["y"] + row_box["height"] / 2)
            eff_btn = page.locator('[data-detail="10"] .chat-effort button[value="10:high"]')
            eff_box = eff_btn.bounding_box()
            assert eff_box is not None
            page.mouse.move(eff_box["x"] + eff_box["width"] / 2, eff_box["y"] + eff_box["height"] / 2, steps=15)
            assert eff_btn.is_visible()
            page.mouse.click(eff_box["x"] + eff_box["width"] / 2, eff_box["y"] + eff_box["height"] / 2)
            submitted = page.evaluate("() => window.__submitted")
            assert submitted and submitted[-1]["model_id"] == "10:high"
            assert not page.evaluate("() => Boolean(window.__composerSubmitted)")
            page.close()

            # 2. Mobile/touch: Step 1 list only -> tap model with efforts -> Step 2 reasoning -> Back -> tap effort -> submits 10:max
            mobile = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
            mobile.set_content(html)
            mobile.click(".chat-model-trigger")
            assert mobile.locator(".chat-model-picker-list").is_visible()
            assert not mobile.locator(".chat-model-detail").is_visible()

            mobile.click('[data-chat-model-option][data-id="10"]')
            assert mobile.evaluate("() => window.__submitted.length") == 0
            assert not mobile.locator(".chat-model-picker-list").is_visible()
            assert mobile.locator(".chat-model-detail").is_visible()
            assert mobile.locator("[data-chat-model-back]").is_visible()

            mobile.click("[data-chat-model-back]")
            assert mobile.locator(".chat-model-picker-list").is_visible()
            assert not mobile.locator(".chat-model-detail").is_visible()

            mobile.click('[data-chat-model-option][data-id="10"]')
            mobile.click('[data-detail="10"] .chat-effort button[value="10:max"]')
            submitted_mobile = mobile.evaluate("() => window.__submitted")
            assert submitted_mobile and submitted_mobile[-1]["model_id"] == "10:max"

            # Model without efforts submits directly from Step 1
            mobile.click("[data-chat-model-back]")
            mobile.click('[data-chat-model-option][data-id="30"]')
            submitted_mobile = mobile.evaluate("() => window.__submitted")
            assert submitted_mobile[-1]["model_id"] == "30"
            mobile.close()
        finally:
            browser.close()
