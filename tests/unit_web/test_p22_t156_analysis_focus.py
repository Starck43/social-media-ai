"""Task analysis choices: compact summaries and independent nested disclosures."""

import os
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True


@pytest.mark.parametrize(("width", "motion"), [(390, "reduce"), (1440, "no-preference")])
def test_compact_analysis_hides_blank_topics_but_keeps_payload_and_nested_controls(width, motion):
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
                    {
                        "items": [
                            {"value": "sentiment", "label": "Анализ тональности"},
                            {"value": "topics", "label": "Темы"},
                            {"value": "keywords", "label": "Ключевые слова для анализа публикаций"},
                            {"value": "trends", "label": "Тренды"},
                            {"value": "engagement", "label": "Вовлечённость"},
                        ]
                    }
                ]
            },
            "visual_scope": {
                "sentiment_categories": ["positive"],
                "toxicity_level": "medium",
                "custom_topics": "  ",
                "max_topics": 5,
                "custom_keywords": "",
                "max_keywords": 10,
            },
            "visual_scope_meta": {
                "sentiment": [
                    {"value": "negative", "tone": "negative", "label": "Негативный"},
                    {"value": "positive", "tone": "positive", "label": "Позитивный"},
                ]
            },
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

    writes = []

    def serve(route):
        if route.request.method != "GET":
            writes.append(route.request.method)
            return route.abort()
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
        page = browser.new_page(viewport={"width": width, "height": 900}, has_touch=width < 768, reduced_motion=motion)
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
        # Sentiment uses colored dots without duplicate checkmarks or redundant heading.
        expect(nested.locator(".sc-choice-circle")).to_have_count(0)
        expect(nested.locator(".task-methodology-sublabel")).to_have_count(0)
        # Collapsed by default: only selected child option is visible until expanded.
        sentiment_toggle = sentiment.locator(".ui-choice-control > [data-methodology-nested-toggle]")
        expect(sentiment_toggle).to_have_attribute("aria-expanded", "false")
        expect(sentiment_toggle).to_have_css("border-top-width", "0px")
        expect(sentiment_toggle).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        expect(sentiment_toggle.locator(".ui-circular-chevron")).to_have_count(0)
        expect(nested.get_by_label("Позитивный")).to_be_visible()
        expect(nested.get_by_label("Позитивный")).to_be_checked()
        expect(nested.get_by_label("Негативный")).to_be_hidden()
        # Direction pill stays auto-width (compact) rather than stretching across the row.
        sentiment_pill = sentiment.locator(".ui-choice-control").first.bounding_box()
        assert sentiment_pill["width"] < sentiment.bounding_box()["width"] - 20
        assert sentiment_pill["height"] <= (32 if width < 768 else 34)
        label = sentiment.locator(".ui-choice-control > label").bounding_box()
        assert abs(sentiment_toggle.bounding_box()["x"] - label["x"] - label["width"]) < 1
        sentiment_toggle.press("Enter")
        expect(sentiment_toggle).to_have_attribute("aria-expanded", "true")
        expect(sentiment.get_by_role("checkbox", name="Анализ тональности")).to_be_checked()
        expect(nested.get_by_label("Негативный")).to_be_visible()
        sentiment_toggle.press("Enter")
        expect(sentiment_toggle).to_have_attribute("aria-expanded", "false")
        expect(nested.get_by_label("Позитивный")).to_be_visible()
        expect(nested.get_by_label("Негативный")).to_be_hidden()
        circle = sentiment.locator(".sc-choice-circle").first.bounding_box()
        line = nested.bounding_box()
        assert abs(line["x"] + 1 - circle["x"] - circle["width"] / 2) <= 1
        assert sentiment_toggle.bounding_box()["x"] > circle["x"] + circle["width"]
        toggle.press("Enter")
        expect(toggle).to_have_text("Скрыть")
        expect(topics).to_be_visible()
        # Plain directions without inline inputs wrap onto the same row.
        trends_box = panel.locator("[data-analysis-pill='trends']").bounding_box()
        engagement_box = panel.locator("[data-analysis-pill='engagement']").bounding_box()
        assert abs(trends_box["y"] - engagement_box["y"]) < 2
        topic_toggle = topics.locator("[data-methodology-nested-toggle]")
        topic_field = topics.get_by_role("textbox", name="Темы (до 5)")
        # Blank inline input starts collapsed until expanded.
        expect(topic_toggle).to_have_attribute("aria-expanded", "false")
        expect(topic_field).to_be_hidden()
        topic_toggle.press("Space")
        expect(topic_field).to_be_visible()
        # Controls are siblings inside one surface, not nested inside each other.
        assert topics.evaluate("""row => {
            const pill = row.querySelector('.ui-choice-control');
            return [...pill.children].map(el => el.tagName).join(',') === 'LABEL,DIV,BUTTON' &&
                !pill.querySelector('label').contains(pill.querySelector('[name=scope_custom_topics]'));
        }""")
        expect(topic_field).to_have_css("border-top-width", "0px")
        topic_toggle.press("Space")
        expect(topic_field).to_be_hidden()
        topic_toggle.press("Space")
        expect(topic_field).to_be_visible()
        expect(nested).to_be_visible()  # Opening one section does not close another.
        expect(topic_field).to_have_value("  ")
        toggle.press("Space")
        expect(topics).to_be_hidden()
        assert panel.locator("form[data-methodology-form]").evaluate("""form => {
              const fields = new FormData(form);
              return [fields.getAll('analysis_types'), fields.get('scope_custom_topics'),
                      fields.getAll('scope_sentiment_categories')];
            }""") == [["sentiment", "topics"], "  ", ["positive"]]
        toggle.press("Enter")
        long_text = "Рынок, предметы интерьера, методы анализа " * 4
        topic_field.fill(long_text)
        topic_field.evaluate("e => Promise.allSettled(e.parentElement.getAnimations().map(a => a.finished))")
        geometry = topics.evaluate("""row => {
            const pill = row.querySelector('.ui-choice-control');
            const name = pill.querySelector('.task-direction-name');
            const field = pill.querySelector('[name=scope_custom_topics]');
            const slot = field.parentElement;
            const b = pill.getBoundingClientRect();
            const f = field.getBoundingClientRect();
            return {
                row: row.getBoundingClientRect().width, pill: b.width, pillHeight: b.height,
                input: f.width, inputHeight: f.height, outline: getComputedStyle(pill).outlineStyle,
                tinted: getComputedStyle(slot).backgroundColor !== getComputedStyle(pill).backgroundColor,
                scroll: pill.scrollWidth, client: pill.clientWidth,
                nameOverflow: name.scrollWidth > name.clientWidth + 1,
            };
        }""")
        assert abs(geometry["row"] - geometry["pill"]) < 1, geometry
        assert abs(geometry["inputHeight"] + 2 - geometry["pillHeight"]) < 1, geometry
        assert geometry["input"] > 44 and geometry["tinted"] and geometry["outline"] == "solid", geometry
        assert geometry["scroll"] <= geometry["client"] + 1, geometry
        assert not geometry["nameOverflow"], geometry
        dirty = panel.locator("[data-methodology-dirty-only]").first
        expect(dirty).to_be_visible()
        topic_field.press("Escape")
        expect(topic_field).to_be_hidden()
        expect(topic_toggle).to_be_focused()
        expect(topic_toggle).to_have_attribute("aria-expanded", "false")
        expect(dirty).to_be_visible()
        assert (
            panel.locator("form[data-methodology-form]").evaluate(
                'form => new FormData(form).get("scope_custom_topics")'
            )
            == long_text
        )
        topic_toggle.press("Enter")
        expect(topic_field).to_have_value(long_text)
        keyword = panel.locator("[data-analysis-pill='keywords']")
        pill = keyword.locator(".ui-choice-control")
        before_height = pill.bounding_box()["height"]
        keyword.get_by_role("checkbox").press("Space")
        pill.evaluate("el => Promise.allSettled(el.getAnimations({subtree: true}).map(a => a.finished))")
        assert abs(pill.bounding_box()["height"] - before_height) < 1
        expect(keyword.get_by_role("checkbox")).to_have_accessible_name("Ключевые слова для анализа публикаций")
        keyword_input = keyword.get_by_role("textbox", name="Ключевые слова (до 10)")
        expect(keyword_input).to_be_visible()
        keyword_input.fill("архитектура")
        assert (
            panel.locator("form[data-methodology-form]").evaluate(
                'form => new FormData(form).get("scope_custom_keywords")'
            )
            == "архитектура"
        )
        toggle.press("Space")
        expect(topics).to_be_visible()
        sentiment_toggle.press("Enter")
        expect(nested.get_by_label("Негативный")).to_be_visible()
        expect(topic_field).to_be_visible()
        assert not writes
        browser.close()
