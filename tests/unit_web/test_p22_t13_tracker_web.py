"""Exercise the actual Tasks ASGI routes; replace storage and the app shell, not form checks or signing."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from jinja2 import ChoiceLoader, DictLoader
from starlette.middleware.sessions import SessionMiddleware

from app.admin.csrf import CSRFTokenManager
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.external_tasks.contract import ExternalTaskRef, ExternalTaskSummary, TransitionOption
from app.services.task_chat import task_chat_service
from app.services.workspace import task_hub
from app.web import deps, task_surface, tracker_tasks
from tests.shared.tracker_http import HTTP, LINK, SITE, TEAM

PATH = "/web/tasks/tracker"
ISSUE = ExternalTaskRef(SITE.connection_id, "cloud-a:19")
JIRA_BACK = "/web/tasks?" + urlencode({"jira": SITE.connection_id, "jira_issue": ISSUE.key})


@pytest.fixture
def surface(monkeypatch):
    app = FastAPI()
    app.include_router(task_surface.router, prefix="/web")
    app.add_middleware(SessionMiddleware, secret_key="test-session")
    app.state.csrf_manager = CSRFTokenManager("test-csrf")
    http = HTTP()
    app.state.task_provider_transport = http
    actor = SimpleNamespace(id=SITE.actor_id, is_active=True)

    @app.middleware("http")
    async def scoped(request, call_next):
        with tenant_scope(SITE.tenant_id), permission_scope(actor, is_owner=True):
            return await call_next(request)

    # Keep the actual tracker templates, autoescaping and request-generated CSRF.
    shell = DictLoader(
        {
            "web/base.html": "{% block content %}{% endblock %}",
            "web/task_hub.html": '{% include "web/_task_tracker.html" %}',
        }
    )
    env = deps.templates.env.overlay(loader=ChoiceLoader([shell, deps.templates.env.loader]))
    monkeypatch.setattr(deps, "templates", Jinja2Templates(env=env))
    installed = AsyncMock(return_value={SITE.connection_id: SITE, TEAM.connection_id: TEAM})
    save = AsyncMock(return_value=37)
    issue = ExternalTaskSummary(ISSUE, "Review <x>", "Open")
    preview = AsyncMock(
        return_value=dict(id=71, hash="digest", summary=issue, option=TransitionOption("7", "Finish", "Done"))
    )
    submit = AsyncMock(return_value=ExternalTaskSummary(ISSUE, "Review <x>", "Done"))
    window = SimpleNamespace(
        adapter=SimpleNamespace(installation=SITE),
        open=AsyncMock(return_value=(issue, ())),
        preview=preview,
        submit=submit,
    )
    monkeypatch.setattr(tracker_tasks, "installations", installed)
    monkeypatch.setattr(tracker_tasks, "WorkspaceGateway", lambda transport: transport)
    monkeypatch.setattr(tracker_tasks, "jira_window", AsyncMock(return_value=window))
    monkeypatch.setattr(tracker_tasks, "save_context", save)
    with TestClient(app, follow_redirects=False) as client:
        yield SimpleNamespace(
            client=client,
            http=http,
            installed=installed,
            save=save,
            window=window,
            csrf=app.state.csrf_manager.generate_token(),
        )


def test_tasks_list_cache_policy(surface, monkeypatch):
    listing = AsyncMock(return_value={"items": []})
    decisions = AsyncMock(return_value={"items": []})
    available = AsyncMock(return_value=False)
    monkeypatch.setattr(task_hub, "task_list", listing)
    monkeypatch.setattr(task_hub, "pending_decisions", decisions)
    monkeypatch.setattr(task_chat_service, "ai_chat_available", available)
    response = surface.client.get("/web/tasks")
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert SITE.hostname in response.text and TEAM.hostname in response.text
    listing.assert_awaited_once_with(scope="mine", before_id=None, status="open", priority=None)
    decisions.assert_awaited_once_with(perms=None)
    available.assert_awaited_once_with()
    surface.installed.assert_awaited_once_with(surface.http)
    assert not surface.http.calls


@pytest.mark.parametrize("kind", ["missing", "invalid", "duplicate", "operation"])
def test_invalid_form_rejected_before_provider_access(surface, kind):
    fields = {"operation": "followup", "slack": TEAM.connection_id, "url": LINK, "title": "Local"}
    if kind != "missing":
        fields["_csrf"] = "bad" if kind == "invalid" else surface.csrf
    if kind == "duplicate":
        fields["_csrf"] = [surface.csrf, surface.csrf]
    if kind == "operation":
        fields["operation"] = ["followup", "link"]
    response = surface.client.post(
        PATH, content=urlencode(fields, doseq=True), headers={"content-type": "application/x-www-form-urlencoded"}
    )
    assert response.status_code == 403
    surface.installed.assert_not_awaited()
    assert not surface.http.calls
    surface.save.assert_not_awaited()
    surface.window.submit.assert_not_awaited()


def preview_form(surface, operation):
    fields = {"_csrf": surface.csrf, "operation": operation}
    if operation != "followup":
        fields["target"] = ISSUE.key
    if operation == "transition":
        fields.update(transition="7", seen_token="v1")
    else:
        fields.update(slack=TEAM.connection_id, url=LINK, title="Local" if operation == "followup" else "")
    response = surface.client.post(PATH, data=fields)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert '<form action="/web/tasks/tracker" method="post">' in response.text
    if operation == "transition":
        surface.window.preview.assert_awaited_once_with(ISSUE, "7", "v1")
        assert "Open → Done" in response.text
    else:
        assert "Never run &lt;script&gt;" in response.text
        assert "<script>" not in response.text
    if operation != "followup":
        assert "Review &lt;x&gt;" in response.text
    surface.save.assert_not_awaited()
    surface.window.submit.assert_not_awaited()
    return dict(re.findall(r'<input type="hidden" name="(_csrf|confirmation)" value="([^"]+)">', response.text))


@pytest.mark.parametrize("operation", ["transition", "followup", "link"])
@pytest.mark.parametrize("invalid", ["tampered", "expired"])
def test_bad_confirmation_has_no_effect(surface, monkeypatch, operation, invalid):
    form = preview_form(surface, operation)
    if invalid == "expired":
        # Advance only after issuing both tokens. CSRF is still valid for 30 min.
        timestamp = TimestampSigner.get_timestamp
        monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda signer: timestamp(signer) + 901)
    assert set(form) == {"_csrf", "confirmation"}
    if invalid == "tampered":
        form["confirmation"] += "x"
    surface.http.calls.clear()
    response = surface.client.post(PATH, data=form)
    assert response.status_code == 303 and response.headers["location"] == "/web/tasks"
    assert response.headers["cache-control"] == "private, no-store"
    surface.save.assert_not_awaited()
    surface.window.submit.assert_not_awaited()
    assert not surface.http.calls


@pytest.mark.parametrize("operation", ["transition", "followup", "link"])
def test_confirm_preserves_signed_destination(surface, operation):
    form = preview_form(surface, operation)
    assert set(form) == {"_csrf", "confirmation"}
    if operation == "link":
        surface.save.return_value = None
    form.update(operation="other", target="external:9:other:1", title="not approved")
    response = surface.client.post(PATH, data=form)
    assert response.status_code == 303
    assert response.headers["location"] == ("/web/tasks/37" if operation == "followup" else JIRA_BACK)
    assert response.headers["cache-control"] == "private, no-store"
    if operation == "transition":
        surface.window.submit.assert_awaited_once_with(ISSUE, 71, "digest")
        surface.save.assert_not_awaited()
    else:
        surface.save.assert_awaited_once()
        gateway, slack, message = surface.save.await_args.args
        assert gateway is surface.http and slack.installation == TEAM and message.permalink == LINK
        assert surface.save.await_args.kwargs == (
            {"issue": None, "title": "Local"} if operation == "followup" else {"issue": (SITE, ISSUE), "title": ""}
        )
        surface.window.submit.assert_not_awaited()
        assert sum(url.endswith("/conversations.history") for _, url, _, _ in surface.http.calls) == 2
        assert not surface.http.posts
