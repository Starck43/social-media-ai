"""Strict template regressions only; never import the application or its DB."""

# Source-only: every app boundary is isolated or a pure context helper; tests use doubles, not storage.
__source_only__ = True

import runpy
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
fixtures = runpy.run_path(str(ROOT / "tests/shared/settings_layout_fixtures.py"))


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.forms = []
        self.form = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "form":
            assert self.form is None, "Forms must never be nested"
            self.form = [attrs, []]
            self.forms.append(self.form)
        elif self.form is not None:
            self.form[1].append((tag, attrs))

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None


def render(mode, **overrides):
    c = fixtures["context"](mode)
    c.update(overrides)
    return fixtures["environment"]().get_template("web/settings.html").render(**c)


@pytest.mark.parametrize("mode", fixtures["MODES"])
def test_every_settings_state_has_one_navigation_and_safe_independent_forms(mode):
    doc = Document(render(mode))
    assert sum(tag == "nav" and a.get("aria-label") == "Разделы настроек" for tag, a in doc.tags) == 1
    assert not any(a.get("class", "").startswith("ui-segments") for _, a in doc.tags)
    selected = [
        a
        for tag, a in doc.tags
        if tag == "a" and a.get("href", "").startswith("/web/settings?tab=") and a.get("aria-current") == "page"
    ]
    assert len(selected) == 1
    ids = [a["id"] for _, a in doc.tags if "id" in a]
    assert len(ids) == len(set(ids))
    for form, fields in doc.forms:
        if form.get("method", "").lower() == "post":
            assert sum(a.get("name") == "_csrf" for _, a in fields) == 1


def test_connection_fixture_exposes_connect_action_when_allowed():
    from bs4 import BeautifulSoup

    doc = BeautifulSoup(render("connections"), "html.parser")
    action = 'button[data-source-connect="vk"]'
    assert len(doc.select(action)) == 2
    (connect,) = doc.select("#conn-ws-vk " + action)
    (renew,) = doc.select("#search-pauses-dialog " + action)
    assert connect["data-dialog-open"] == renew["data-dialog-open"] == "source-connect-dialog"
    assert not connect.has_attr("data-search-renew") and not connect.has_attr("hidden")
    assert renew.has_attr("data-search-renew") and renew.has_attr("hidden") and renew["data-service-state"] == "renew"
    assert not doc.select('a[href="/connections/vk/authorize"]')


def test_team_compact_controls_preserve_actions_roles_and_owner_protection():
    doc = Document(render("owner-team"))
    assert not any(tag == "table" for tag, _ in doc.tags)
    forms = {form.get("action", ""): fields for form, fields in doc.forms}
    for member in (2, 3):
        assert f"/web/settings/members/{member}/role" in forms
        assert f"/web/settings/members/{member}/ai" in forms
        assert f"/web/settings/members/{member}/disable" in forms
    assert "/web/settings/members/1/role" not in forms
    assert "/web/settings/members/1/disable" not in forms
    assert "/web/settings/members/1/ai" not in forms
    assert next(a["value"] for _, a in forms["/web/settings/members/2/ai"] if a.get("name") == "enabled") == "0"
    assert next(a["value"] for _, a in forms["/web/settings/members/3/ai"] if a.get("name") == "enabled") == "1"
    assert any(
        tag == "form" and a.get("data-confirm") for tag, a in doc.tags if a.get("action", "").endswith("/disable")
    )


@pytest.mark.parametrize("mode", ["member-team", "member-workspace", "operator", "no-workspace"])
def test_non_managers_do_not_render_privileged_controls(mode):
    html = render(mode)
    doc = Document(html)
    assert "data-team-members" not in html
    assert 'name="daily_cost_limit"' not in html
    assert 'name="agent_system_prompt"' not in html
    assert not any(form.get("action", "").startswith("/web/settings/members/") for form, _ in doc.forms)
    assert not any(tag == "a" and a.get("href") == "/web/settings?tab=agent" for tag, a in doc.tags)


def test_probe_actions_live_in_drawer_and_real_submit_requires_confirmation():
    html = render("agent")
    assert 'id="agent-settings"' not in html and "Агент для чата" not in html
    assert "<h2>ИИ-модели</h2>" in html and "Личные провайдеры" not in html
    drawer = html.split('<dialog class="llm-drawer"')[1].split("</dialog>")[0]
    assert 'data-result="31"' in html and 'role="status"' not in drawer
    assert 'role="status"' in render("agent-error")
    assert 'id="probe-31-local"' in drawer and 'id="probe-31-real"' in drawer
    assert 'name="consent"' not in drawer
    assert 'name="consent" value="yes"' in html.split('<dialog class="llm-confirm"')[1]
    assert 'type="checkbox" name="consent"' not in html


def test_names_and_confirmation_text_remain_escaped():
    payload = '"><img src=x onerror="bad()">'
    html = render("owner-team", member_names={101: "Owner", 102: payload, 103: "Viewer"})
    assert "&lt;img" in html
    doc = Document(html)
    assert not any(tag == "img" for tag, _ in doc.tags)
    assert any(payload in a.get("data-confirm", "") for _, a in doc.tags)


@pytest.mark.parametrize("state", ["open", "empty", "issued"])
def test_compact_invitation_states_keep_issue_revoke_and_one_time_result(state):
    html = fixtures["environment"]().get_template("web/_invite_dialog.html").render(**fixtures["invite_context"](state))
    doc = Document(html)
    assert not any(tag == "table" for tag, _ in doc.tags)
    assert any(form["action"] == "/web/settings/invites" for form, _ in doc.forms)
    assert ("data-issued-invite" in html) == (state == "issued")
    assert any(form["action"].endswith("/revoke") and form.get("data-confirm") for form, _ in doc.forms) == (
        state != "empty"
    )
    for _, fields in doc.forms:
        assert sum(a.get("name") == "_csrf" for _, a in fields) == 1


def test_probe_status_follows_tested_model_even_before_save():
    result = dict(model_id=32, model_name="Unsaved", mode="local", text="Failed", limit_hint=dict(message="Quota"))
    html = render("agent", model_probe_result=result)
    agent = html.split('data-result="32"')[1].split("</dialog>")[0]
    assert html.count("Unsaved") == 1
    assert "Unsaved" in agent and "Failed" in agent and "Quota" in agent
