"""Task methodology editor: compact choices and dirty-only save controls."""

import os
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t135_task_context import render


def test_task_instruction_panel_keeps_own_revision_without_template_link():
    panel = BeautifulSoup(render(), "html.parser").select_one("[data-methodology-sidebar]")
    assert "Версия v3" in panel.get_text()
    assert panel.select_one("[data-revision-switcher]")
    assert "Общий сценарий:" not in panel.get_text()
    assert panel.select_one('label[for="tm-base-prompt"]').get_text(strip=True) == "Инструкция для агента"
    assert len(panel.select("[data-methodology-dirty-only]")) == 2


def test_task_instruction_destination_tracks_real_edits_and_reverts():
    root = Path(__file__).resolve().parents[2]
    markup = render()

    def serve(route):
        url = route.request.url.split("?", 1)[0]
        if url.startswith("https://task.test/static/"):
            file = root / "app" / url.split("task.test/", 1)[1]
            if file.is_file():
                return route.fulfill(path=file)
        elif url == "https://task.test/web/tasks/135":
            return route.fulfill(body=markup, content_type="text/html; charset=utf-8")
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.route("**/*", serve)
        page.goto("https://task.test/web/tasks/135?edit=1")
        editor = page.locator("[data-methodology-sidebar]")
        if not editor.is_visible():
            page.locator("[data-methodology-toggle]").click()
        prompt = editor.get_by_label("Инструкция для агента")
        original = prompt.input_value()
        destination = editor.locator("[data-save-mode-group]")
        expect(destination).to_be_hidden()
        prompt.fill("   " + original + "   ")
        expect(destination).to_be_hidden()
        prompt.fill(original + "Проверить выводы.")
        expect(destination).to_be_visible()
        prompt.fill(original)
        expect(destination).to_be_hidden()
        editor.locator("[data-effort-stop='2']").click()
        expect(destination).to_be_visible()
        editor.locator("[data-effort-stop='1']").click()
        expect(destination).to_be_hidden()
        browser.close()


@pytest.mark.parametrize(
    "outcome",
    ["failure", "success", "different_tenant", "wrong_attempt", "conflict", "new_task", "new_plan", "new_scenario"],
)
def test_only_matching_methodology_failure_restores_form_in_current_scope(outcome):
    root = Path(__file__).resolve().parents[2]

    def card(*, valid_scope=True, updated=False):
        return render(
            task_version=4 if updated and outcome in ("conflict", "new_task") else 3,
            methodology_overrides={
                "models": [
                    {"id": "11", "name": "Model A", "model_id": "A", "provider_name": "Fixture", "analyze": []},
                    {"id": "22", "name": "Model B", "model_id": "B", "provider_name": "Fixture", "analyze": []},
                ],
                "selected_model_id": "22" if updated and outcome in ("conflict", "new_task", "new_plan") else "11",
                "history_scope": "actor:tenant:135" if valid_scope else "actor:other:135",
                "current_revision": 4 if updated and outcome in ("conflict", "new_task", "new_plan") else 3,
                "scenario_edit_stamp": "scenario-B" if updated and outcome == "new_scenario" else "scenario-A",
                "can_update_scenario": True,
                "other_linked_tasks": [{"id": 42, "title": "Другая задача", "status_label": "Ожидает"}],
            },
        )

    posted = []

    def serve(route):
        request = route.request
        url = request.url.split("?", 1)[0]
        if url.startswith("https://task.test/static/"):
            file = root / "app" / url.split("task.test/", 1)[1]
            if file.is_file():
                return route.fulfill(path=file)
        elif url == "https://task.test/web/tasks/135/methodology" and request.method == "POST":
            posted.append(parse_qs(request.post_data))
            return route.fulfill(body="Simulated save response", content_type="text/plain")
        elif url == "https://task.test/web/tasks/135":
            markup = card(valid_scope=not (posted and outcome == "different_tenant"), updated=bool(posted))
            return route.fulfill(body=markup, content_type="text/html; charset=utf-8")
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.route("**/*", serve)
        page.goto("https://task.test/web/tasks/135?edit=1")
        editor = page.locator("[data-methodology-sidebar]")
        prompt = editor.get_by_label("Инструкция для агента")
        original = prompt.input_value()
        page.locator("[data-methodology-toggle]").click()
        prompt.fill("Несохранённые инструкции")
        editor.locator("[data-save-mode-card='update_scenario']").click()
        editor.get_by_text("Другая задача").click()
        with page.expect_navigation():
            editor.locator("[data-methodology-save-btn]").click()
        assert len(posted) == 1
        assert posted[0]["save_mode"] == ["update_scenario"]
        assert posted[0]["sync_task_ids"] == ["42"]
        assert posted[0]["llm_model_id"] == ["11"]
        nonce = posted[0]["_methodology_attempt"][0]
        if outcome == "wrong_attempt":
            nonce = "00000000-0000-4000-8000-000000000000"
        # The server redirect is covered separately; drive its landing URL here.
        if outcome == "conflict":
            landing = "?edit=1"
        elif outcome == "success":
            landing = "?edit=1&saved=1"
        else:
            landing = "?edit=1&methodology_failed=" + nonce
        page.goto("https://task.test/web/tasks/135" + landing)
        expect(prompt).to_have_value("Несохранённые инструкции" if outcome == "failure" else original)
        expect(editor.locator("input[name=save_mode][value=task_override]")).to_be_checked()
        expect(editor.locator("input[name=sync_task_ids][value='42']")).not_to_be_checked()
        if outcome == "failure":
            page.locator("[data-methodology-toggle]").click()
            expect(editor.locator("[data-methodology-save-btn]")).to_be_visible()
        elif outcome in ("conflict", "new_task", "new_plan"):
            # B's model is the current canonical value. A cannot silently save a
            # clean stale form and an explicit new edit submits B's model.
            model = editor.locator("input[name=llm_model_id]")
            expect(model).to_have_value("22")
            page.locator("[data-methodology-toggle]").click()
            expect(editor.locator("[data-methodology-save-btn]")).to_be_hidden()
            prompt.fill("Заново проверенный текст")
            with page.expect_navigation():
                editor.locator("[data-methodology-save-btn]").click()
            assert len(posted) == 2
            assert posted[-1]["llm_model_id"] == ["22"]
            assert posted[-1]["base_prompt"] == ["Заново проверенный текст"]
            assert posted[-1]["expected_version"] == (["3"] if outcome == "new_plan" else ["4"])
            assert posted[-1]["save_mode"] == ["task_override"]
            assert "sync_task_ids" not in posted[-1]
        browser.close()


def test_social_directions_keep_selected_sentiment_and_form_values_when_collapsed():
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
            "draft": {"task_type": "social", "thinking_effort": "medium", "analysis_types": ["sentiment"]},
            "selected_model_id": None,
            "social_catalog": {
                "groups": [
                    {"items": [{"value": "sentiment", "label": "Тональность"}, {"value": "topics", "label": "Темы"}]}
                ]
            },
            "visual_scope": {"sentiment_categories": ["positive"], "toxicity_level": "medium"},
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
        page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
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
        expect(sentiment).to_be_visible()
        expect(topics).to_be_hidden()
        expect(nested.get_by_label("Позитивный")).to_be_checked()
        assert nested.bounding_box()["x"] > sentiment.bounding_box()["x"]
        toggle.press("Enter")
        expect(topics).to_be_visible()
        topics.locator("label").click()
        topics.locator('[name="scope_custom_topics"]').fill("Рынок")
        toggle.press("Space")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(topics).to_be_visible()
        assert (
            panel.locator("form[data-methodology-form]").evaluate(
                """form => {
              const fields = new FormData(form);
              return [fields.getAll('analysis_types'), fields.getAll('scope_sentiment_categories')];
            }"""
            )
            == [["sentiment", "topics"], ["positive"]]
        )
        selected_input = sentiment.locator("[data-analysis-checkbox]")
        selected_input.focus()
        selected_input.press("Space")
        expect(sentiment).to_be_hidden()
        expect(toggle).to_be_focused()
        page.keyboard.press("Tab")
        expect(topics.locator("[data-analysis-checkbox]")).to_be_focused()
        browser.close()
