"""Exercise the actual scenario cards and shared dock with synthetic data, offline."""

import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

APP = Path(__file__).resolve().parents[2] / "app"
TITLE = 'Обзор "Рынок" & спрос'
BASE = """{% from 'web/_icons.html' import icon %}
{% block content %}{% endblock %}
{% include 'web/_chat_dock.html' %}"""


def render(*, chat=True, view=True, embedded=False, **changes):
    env = Environment(
        loader=ChoiceLoader([DictLoader({"web/base.html": BASE}), FileSystemLoader(APP / "web/templates")]),
        autoescape=True,
    )
    rows = [
        dict(id=17, name="Первый", is_template=False, is_active=True),
        dict(id=29, name=TITLE, is_template=False, is_active=False, prompt_excerpt="Private prompt"),
        dict(id=33, name="Шаблон", is_template=True, slug="example"),
    ]
    context = dict(
        request=SimpleNamespace(query_params={"embedded": "1"} if embedded else {}),
        user=SimpleNamespace(id=3),
        tenant=SimpleNamespace(name="Demo"),
        perms=SimpleNamespace(
            can_open_chat=chat,
            can=lambda model, action: (model, action) == ("agentscenario", "view") and view,
        ),
        section="scenarios",
        can_create_task=True,
        has_scenarios=True,
        scenario_groups=[dict(key="general", label="Общие", scenarios=rows)],
    )
    return env.get_template("web/scenarios.html").render(context | changes)


@pytest.mark.parametrize(
    "changes",
    [{"chat": False}, {"view": False}, {"perms": None}, {"user": None}, {"tenant": None}, {"embedded": True}],
)
def test_unavailable_context_has_no_trigger(changes):
    assert "data-ask-agent-trigger" not in render(**changes)


def test_only_saved_cards_offer_a_discussion():
    html = render()
    assert html.count("data-ask-agent-trigger") == 2
    assert "data-ask-agent-trigger" not in html.split('data-scenario-row="tpl-example"')[1]


def test_card_keyboard_handoff_uses_the_shared_dock_without_sending():
    playwright = pytest.importorskip("playwright.sync_api")
    html = render()
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_BIN"))
        page = browser.new_page()
        page.set_default_timeout(2000)
        page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
        page.add_init_script(path=APP / "static/js/shell.js")
        page.goto("https://workspace.invalid/web/scenarios")
        requests, errors = [], []
        page.on("request", lambda req: requests.append(req.url))
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        for css in ("theme", "ui", "shell", "task-list", "scenarios"):
            page.add_style_tag(path=APP / f"static/css/{css}.css")
        page.add_script_tag(path=APP / "static/js/context_panel.js")
        dock = page.locator("[data-chat-dock]")
        for width, height in ((390, 844), (1440, 900)):
            page.set_viewport_size(dict(width=width, height=height))
            for dark in (False, True):
                page.evaluate("dark => document.documentElement.classList.toggle('dark', dark)", dark)
                for scenario_id, title in ((29, TITLE), (17, "Первый")):
                    button = page.locator(f'[data-scenario-row="sc-{scenario_id}"] [data-ask-agent-trigger]')
                    assert button.inner_text().strip() == "Обсудить в чате"
                    assert "Private prompt" not in button.evaluate("el => el.outerHTML")
                    assert button.evaluate("el => el.getBoundingClientRect().right <= innerWidth")
                    assert page.locator(".scenario-row-actions").evaluate_all(
                        "rows => rows.every(el => el.getBoundingClientRect().right <= innerWidth)"
                    )
                    button.press("Enter")
                    assert dock.is_visible()
                    assert dock.locator("[data-dock-chip-title]").inner_text() == title
                    values = dock.locator("form").evaluate("el => Object.fromEntries(new FormData(el))")
                    assert values["context_type"] == "scenario"
                    assert values["context_id"] == str(scenario_id)
                    assert values["boundary"] == "cloud"
                    assert not values["conversation"] and not values["draft_context"] and not values["text"]
                    link = dock.locator("[data-dock-open-full]").get_attribute("href")
                    assert parse_qs(urlsplit(link).query) == {
                        "context_type": ["scenario"],
                        "context_id": [str(scenario_id)],
                        "boundary": ["cloud"],
                    }
                    dock.locator("[data-dock-remove-chip]").click()
                    assert dock.locator("[data-dock-input-id]").input_value() == ""
                    page.keyboard.press("Escape")
                    dock.wait_for(state="hidden")
                    playwright.expect(button).to_be_focused()
        page.locator("[data-chat-dock-toggle]").click()
        assert dock.locator("[data-dock-input-id]").input_value() == ""
        assert not requests and not errors
        browser.close()
