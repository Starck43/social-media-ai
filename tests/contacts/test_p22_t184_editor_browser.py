"""Render the real mail wizard and exercise the private positive-grant picker."""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from starlette.datastructures import FormData

from app.services.task_editor_drafts import clean_fields
from app.web.deps import templates

ROOT = Path(__file__).resolve().parents[2]
FIRST = "12345678-1234-4234-8234-123456789abc"
SECOND = "12345678-1234-4234-8234-123456789abd"


def _editor(*, enabled):
    options = {
        "platforms": {"vk": "ВКонтакте"},
        "sources": [],
        "scenarios": [],
        "connections": [
            {
                "id": 6,
                "is_correspondence": True,
                "label": "Mail",
                "account_key": "fixture",
                "contact_adoption_source": enabled,
            },
            {"id": 8, "is_correspondence": True, "label": "Telegram", "account_key": "synthetic"},
        ],
        "contact_adoption_workspace": 1 if enabled else None,
    }
    steps = templates.env.get_template("web/_task_editor_automation.html").render(
        values={"mail_connection_ids": ["6"], "task_type": "mail"},
        task_type="mail",
        human_fields=True,
        selected_sources=[],
        timezone_name="UTC",
        automation=options,
        can_connect=True,
    )
    return (
        '<form data-task-editor data-initial-step="mail" data-task-id="17">'
        '<input name="_csrf" value="fixture"><div data-task-step-controls></div>'
        "<div data-task-summary></div>" + steps + "</form>"
    )


def test_disabled_picker_has_no_grant_controls():
    assert "data-contact-adoption" not in _editor(enabled=False)
    assert 'name="mail_grants_present"' not in _editor(enabled=False)


def test_actor_grant_picker_posts_selected_sources_and_never_auto_selects(monkeypatch):
    from app.core.config import settings
    from app.services.contacts import shared_profiles
    from app.web import contact_profiles

    calls = []
    error_messages = []
    workspace = [1]
    monkeypatch.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", True)
    monkeypatch.setattr(contact_profiles, "current_tenant_id", lambda: workspace[0])
    monkeypatch.setattr(contact_profiles, "ensure_csrf", lambda request, token: token == "fixture")

    @asynccontextmanager
    async def session():
        yield object()

    monkeypatch.setattr(contact_profiles, "async_session_maker", session)
    monkeypatch.setattr(shared_profiles, "_authority", AsyncMock(return_value=(1, 2)))
    stale = SimpleNamespace(ref="stale")

    async def grant_page(session, tenant, actor, *, before_id, connection_ids):
        assert (tenant, actor, connection_ids) == (1, 2, [6])
        ref = SECOND if before_id else FIRST
        return ([SimpleNamespace(ref=ref), stale], None if before_id else 4)

    async def current_choice(session, tenant, actor, row):
        if row is stale:
            return None
        return {"ref": row.ref, "contact_id": 99, "label": "Разрешённый профиль", "state": "pending"}

    pager = AsyncMock(side_effect=grant_page)
    monkeypatch.setattr(shared_profiles, "_grant_page", pager)
    monkeypatch.setattr(shared_profiles, "_current_choice", current_choice)
    app = FastAPI()
    app.include_router(contact_profiles.router, prefix="/web")
    # Browser POST traverses the real route, Form/CSRF/workspace checks and choice
    # service. Only DB and authority reads are synthetic.
    with TestClient(app) as client, sync_playwright() as pw:
        executable = os.environ.get("CHROMIUM_PATH")
        browser = pw.chromium.launch(executable_path=executable) if executable else pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(4500)
        page.on("pageerror", lambda error: error_messages.append(str(error)))
        css = "".join((ROOT / f"app/static/css/{name}.css").read_text() for name in ("theme", "ui", "task-editor"))
        scripts = "".join(
            f"<script>{(ROOT / f'app/static/js/{name}.js').read_text()}</script>" for name in ("shell", "task-editor")
        )
        html = f'<html><style>{css}</style><body class="task-editor">{_editor(enabled=True)}{scripts}</body></html>'
        page.route("**/*", lambda route: route.abort())
        page.route(
            "http://editor.test/web/tasks/17/automation",
            lambda route: route.fulfill(body=html, content_type="text/html; charset=utf-8"),
        )

        def choices(route):
            raw = route.request.post_data or ""
            calls.append(parse_qs(raw))
            response = client.post(
                "/web/contacts/profiles/adoption-choices",
                content=raw,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if response.status_code == 200:
                assert response.headers["Cache-Control"] == "no-store"
                assert all(set(item) == {"ref", "contact_id", "label", "state"} for item in response.json()["items"])
            route.fulfill(status=response.status_code, body=response.content, content_type="application/json")

        page.route("**/web/contacts/profiles/adoption-choices", choices)
        page.goto("http://editor.test/web/tasks/17/automation")
        picker = page.locator("[data-contact-adoption]")
        expect(picker).to_be_visible()
        picker.locator("[data-contact-grant-refresh]").press("Enter")
        expect(picker.locator(f'input[value="{FIRST}"]')).to_be_visible()
        expect(picker.locator(f'input[value="{FIRST}"]')).not_to_be_checked()
        picker.locator(f'input[value="{FIRST}"]').press("Space")
        picker.locator("[data-contact-grant-more]").press("Enter")
        expect(picker.locator(f'input[value="{SECOND}"]')).not_to_be_checked()
        expect(picker.locator(f'input[value="{FIRST}"]')).to_be_checked()
        assert calls == [
            {"workspace_id": ["1"], "_csrf": ["fixture"], "connection_ids": ["6"]},
            {"workspace_id": ["1"], "_csrf": ["fixture"], "connection_ids": ["6"], "before_id": ["4"]},
        ]
        submitted = FormData(page.evaluate("Array.from(new FormData(document.querySelector('form')))"))
        assert submitted.getlist("mail_grant_refs") == [FIRST]
        assert FIRST not in str(clean_fields(submitted))
        page.locator('input[name="mail_connection_ids"][value="6"]').press("Space")
        expect(picker.locator(f'input[value="{FIRST}"]')).to_be_checked()
        expect(picker.locator(f'input[value="{SECOND}"]')).to_have_count(0)
        picker.locator("[data-contact-grant-refresh]").press("Enter")
        expect(picker.locator("[data-contact-grant-status]")).to_contain_text("Выберите от одного")
        assert len(calls) == 2
        page.locator('input[name="mail_connection_ids"][value="6"]').press("Space")
        page.locator('input[name="mail_connection_ids"][value="8"]').press("Space")
        picker.locator("[data-contact-grant-refresh]").press("Enter")
        expect(picker.locator("[data-contact-grant-status]")).to_contain_text("только почту")
        assert len(calls) == 2
        page.locator('input[name="mail_connection_ids"][value="8"]').press("Space")
        workspace[0] = 2
        picker.locator("[data-contact-grant-refresh]").press("Enter")
        expect(picker.locator("[data-contact-grant-status]")).to_contain_text("Не удалось загрузить")
        expect(picker.locator(f'input[value="{FIRST}"]')).to_be_checked()
        expect(picker.locator(f'input[value="{SECOND}"]')).to_have_count(0)
        assert pager.await_count == 2
        assert len(calls) == 3
        assert not error_messages
        browser.close()
