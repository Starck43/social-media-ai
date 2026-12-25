"""Task analysis choices: compact summaries and independent nested disclosures."""

import os
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True


@pytest.mark.parametrize("width", [390, 1440])
def test_compact_analysis_hides_blank_topics_but_keeps_payload_and_nested_controls(width):
    root = Path(__file__).resolve().parents[2]
    template = Environment(loader=FileSystemLoader(root / "app/web/templates"), autoescape=True)
    social_panel = template.get_template("web/_task_methodology_sidebar.html").render(
        editable=True,
        method="post",
        csrf="test",
        _emb_q="",
        task={"id": 135, "version": 1},
        methodology_panel={
            "current_revision": 3,
            "draft": {"task_type": "social", "thinking_effort": "medium", "analysis_types": ["sentiment", "topics"]},
            "selected_model_id": None,
            "social_catalog": {
                "groups": [
                    {"items": [{"value": "sentiment", "label": "Тональность"}, {"value": "topics", "label": "Темы"}]}
                ]
            },
            "visual_scope": {"sentiment_categories": ["positive"], "toxicity_level": "medium", "custom_topics": "  "},
            "visual_scope_meta": {"sentiment": [{"value": "positive", "tone": "positive", "label": "Позитивный"}]},
            "revisions": [],
        },
    )
    markup = render()
    start = markup.index('<dialog class="task-instructions-layer" aria-labelledby="task-methodology-title">')
    end = markup.index('<dialog class="task-workspace-dialog" data-revision-dialog', start)
    markup = markup[:start] + social_panel + markup[end:]
    # The partial also includes the revision dialog; keep just one instance.
    soup = BeautifulSoup(markup, "html.parser")
    for duplicate in soup.select("[data-revision-dialog]")[1:]:
        duplicate.decompose()
    markup = str(soup)

    def serve(route):
        url = route.request.url.split("?", 1)[0]
        if url.startswith("https://task.test/static/"):
            asset = root / "app" / url.split("task.test/", 1)[1]
            if asset.is_file():
                return route.fulfill(path=asset)
        elif url == "https://task.test/web/tasks/135":
            return route.fulfill(body=markup, content_type="text/html; charset=utf-8")
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE"))
        page = browser.new_page(
            viewport={"width": width, "height": 900}, has_touch=width < 768, reduced_motion="reduce"
        )
        page.route("**/*", serve)
        page.goto("https://task.test/web/tasks/135?edit=1")
        panel = page.locator("[data-methodology-sidebar]")
        if not panel.is_visible():
            page.locator("[data-methodology-toggle]").click()
        toggle = panel.locator("[data-methodology-choice-toggle]")
        topics = panel.locator("[data-analysis-pill='topics']")
        sentiment = panel.locator("[data-analysis-pill='sentiment']")
        nested = panel.locator("[data-scope-block='sentiment']")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(toggle).to_have_text("Показать все")
        expect(toggle.locator(".ui-circular-chevron")).to_have_css("width", "28px")
        expect(toggle).to_have_css("border-top-width", "0px")
        assert toggle.bounding_box()["height"] >= (44 if width < 768 else 38)
        expect(sentiment).to_be_visible()
        expect(topics).to_be_hidden()
        expect(nested).to_be_visible()
        sentiment_toggle = sentiment.locator("[data-methodology-nested-toggle]")
        sentiment_toggle.press("Enter")
        expect(nested).to_be_hidden()
        sentiment_toggle.press("Enter")
        expect(nested.get_by_label("Позитивный")).to_be_checked()
        expect(nested).to_be_visible()
        circle = sentiment.locator(".sc-choice-circle").first.bounding_box()
        line = nested.bounding_box()
        assert abs(line["x"] + 1 - circle["x"] - circle["width"] / 2) <= 1
        assert sentiment_toggle.bounding_box()["x"] > circle["x"] + circle["width"]
        toggle.press("Enter")
        expect(toggle).to_have_text("Скрыть")
        expect(topics).to_be_visible()
        topic_toggle = topics.locator("[data-methodology-nested-toggle]")
        topic_field = topics.locator('[name="scope_custom_topics"]')
        expect(topic_field).to_be_visible()
        topic_toggle.press("Space")
        expect(topic_field).to_be_hidden()
        topic_toggle.press("Space")
        expect(topic_field).to_be_visible()
        expect(nested).to_be_visible()  # Opening one section does not close another.
        expect(topic_field).to_have_value("  ")
        toggle.press("Space")
        expect(topics).to_be_hidden()
        assert (
            panel.locator("form[data-methodology-form]").evaluate(
                """form => {
              const fields = new FormData(form);
              return [fields.getAll('analysis_types'), fields.get('scope_custom_topics'),
                      fields.getAll('scope_sentiment_categories')];
            }"""
            )
            == [["sentiment", "topics"], "  ", ["positive"]]
        )
        toggle.press("Enter")
        topic_field.fill("Рынок")
        toggle.press("Space")
        expect(topics).to_be_visible()
        sentiment_toggle.press("Enter")
        expect(nested).to_be_hidden()
        expect(topic_field).to_be_visible()
        browser.close()
