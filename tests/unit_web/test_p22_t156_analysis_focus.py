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
        # Plain/collapsed directions flex-wrap onto shared rows instead of stretching full-width.
        panel.locator("#tm-analysis-choices").evaluate(
            "el => Promise.allSettled(el.getAnimations({subtree: true}).map(a => a.finished))"
        )
        row_tops = {
            round(panel.locator(f"[data-analysis-pill='{key}']").bounding_box()["y"] / 8)
            for key in ("topics", "keywords", "trends", "engagement")
        }
        assert len(row_tops) < 4
        topic_toggle = topics.locator("[data-methodology-nested-toggle]")
        topic_field = topics.get_by_role("textbox", name="Темы (до 5)")
        topic_subblock = topics.locator("[data-scope-block='topics']")
        # Blank topic subblock starts collapsed until expanded.
        expect(topic_toggle).to_have_attribute("aria-expanded", "false")
        expect(topic_field).to_be_hidden()
        topic_toggle.press("Space")
        expect(topic_field).to_be_visible()
        # Text input drops down inside the subblock beneath the checkbox pill, not inside the pill.
        assert topics.evaluate(
            """row => {
            const pill = row.querySelector('.ui-choice-control');
            const sub = row.querySelector('[data-scope-block="topics"]');
            return sub.contains(row.querySelector('[name=scope_custom_topics]')) &&
                !pill.contains(row.querySelector('[name=scope_custom_topics]')) &&
                sub.getBoundingClientRect().top >= pill.getBoundingClientRect().bottom - 1;
        }"""
        )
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
        topic_toggle.press("Space")
        entered_topics = "Рынок, предметы интерьера, методы анализа"
        topic_field.fill(entered_topics)
        # Focus uses border color only, without a double outer outline ring.
        assert (
            topics.evaluate(
                """row => {
            const pill = row.querySelector('.ui-choice-control');
            const field = row.querySelector('[name=scope_custom_topics]');
            return {
                pillOutline: getComputedStyle(pill).outlineStyle,
                fieldOutline: getComputedStyle(field).outlineStyle,
                scroll: row.scrollWidth, client: row.clientWidth,
            };
        }"""
            )["fieldOutline"]
            == "none"
        )
        dirty = panel.locator("[data-methodology-dirty-only]").first
        expect(dirty).to_be_visible()
        topic_field.press("Escape")
        expect(topic_field).to_be_hidden()
        expect(topic_toggle).to_be_focused()
        expect(topic_toggle).to_have_attribute("aria-expanded", "false")
        # Entered comma-separated values appear as selected word chips when collapsed.
        expect(topic_subblock.locator(".task-methodology-token-chip")).to_have_text(
            ["Рынок", "предметы интерьера", "методы анализа"]
        )
        expect(dirty).to_be_visible()
        assert (
            panel.locator("form[data-methodology-form]").evaluate(
                'form => new FormData(form).get("scope_custom_topics")'
            )
            == entered_topics
        )
        topic_toggle.press("Enter")
        expect(topic_field).to_be_visible()
        expect(topic_field).to_have_value(entered_topics)
        keyword = panel.locator("[data-analysis-pill='keywords']")
        pill = keyword.locator(".ui-choice-control")
        before_height = pill.bounding_box()["height"]
        keyword.get_by_role("checkbox").press("Space")
        assert abs(pill.bounding_box()["height"] - before_height) < 1
        expect(keyword.get_by_role("checkbox")).to_have_accessible_name("Ключевые слова для анализа публикаций")
        keyword_input = keyword.get_by_role("textbox", name="Ключевые слова (до 10)")
        expect(keyword_input).to_be_visible()
        keyword_input.fill("архитектура, свет")
        assert (
            panel.locator("form[data-methodology-form]").evaluate(
                'form => new FormData(form).get("scope_custom_keywords")'
            )
            == "архитектура, свет"
        )
        # Collapsing the top-level directions collapses open inputs into selected word chips.
        toggle.press("Space")
        expect(topics).to_be_visible()
        expect(keyword).to_be_visible()
        expect(topic_field).to_be_hidden()
        expect(keyword_input).to_be_hidden()
        expect(topic_subblock.locator(".task-methodology-token-chip")).to_have_text(
            ["Рынок", "предметы интерьера", "методы анализа"]
        )
        expect(keyword.locator(".task-methodology-token-chip")).to_have_text(["архитектура", "свет"])
        sentiment_toggle.press("Enter")
        expect(nested.get_by_label("Негативный")).to_be_visible()
        assert not writes
        browser.close()
