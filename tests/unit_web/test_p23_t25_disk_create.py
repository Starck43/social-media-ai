"""Inert Disk commands and real form parsing, without database or provider access."""

from urllib.parse import urlencode

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

from app.admin.csrf import CSRFTokenManager, issue_token
from app.core.config import Settings, settings
from app.core.tenant_context import tenant_scope
from app.services.file_workspace.disk_create import DiskCreateRequest, disk_create_enabled
from app.web.deps import templates
from app.web.task_disk_create import _form, router

ROOT = "/web/tasks/12/runs/34/disk-create"


def _configure(monkeypatch):
    monkeypatch.setattr(settings, "YANDEX_DISK_CREATE_ENABLED", True)
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://testserver")
    for key, label in (("", "reader"), ("WRITE_", "writer")):
        monkeypatch.setattr(settings, f"YANDEX_DISK_{key}CLIENT_ID", label)
        monkeypatch.setattr(settings, f"YANDEX_DISK_{key}CLIENT_SECRET", SecretStr("fixture"))


def test_default_off_and_requires_independent_configured_client(monkeypatch):
    assert Settings.model_fields["YANDEX_DISK_CREATE_ENABLED"].default is False
    _configure(monkeypatch)
    with tenant_scope(1):
        assert disk_create_enabled()
        for key, value in (
            ("YANDEX_DISK_CREATE_ENABLED", False),
            ("YANDEX_DISK_WRITE_CLIENT_ID", "READER"),
            ("YANDEX_DISK_WRITE_CLIENT_SECRET", SecretStr("")),
            ("YANDEX_DISK_CLIENT_ID", ""),
            ("PUBLIC_BASE_URL", ""),
        ):
            with monkeypatch.context() as change:
                change.setattr(settings, key, value)
                assert not disk_create_enabled()
    with tenant_scope(1, bypass=True):
        assert not disk_create_enabled()


@pytest.mark.asyncio
async def test_gate_and_csrf_reject_before_authorization(monkeypatch):
    _configure(monkeypatch)
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager("fixture")
    app.add_middleware(SessionMiddleware, secret_key="fixture")
    app.include_router(router, prefix="/web")
    with tenant_scope(1):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as client:
            for action in ("/preview", "/confirm", "/reconcile"):
                assert (await client.get(ROOT + action)).status_code == 405
                assert (await client.post(ROOT + action, data={"_csrf": "invalid"})).status_code == 403
                assert (await client.post(ROOT + action, json={})).status_code == 415
                assert (await client.post(ROOT + action, data={"text": "a" * 65537})).status_code == 413
            monkeypatch.setattr(settings, "YANDEX_DISK_CREATE_ENABLED", False)
            assert (await client.get(ROOT)).status_code == 404
            for action in ("/preview", "/confirm", "/reconcile"):
                assert (await client.post(ROOT + action, data={"_csrf": "invalid"})).status_code == 404


@pytest.mark.asyncio
async def test_exact_text_escaping_and_session_bound_form(monkeypatch):
    _configure(monkeypatch)
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager("fixture")
    body = b""

    async def receive():
        return {"type": "http.request", "body": body}

    scope = dict(type="http", app=app, session={}, headers=[(b"content-type", b"application/x-www-form-urlencoded")])
    csrf = issue_token(Request(scope))
    text = "\n</textarea><script>bad()</script>\nСтрока 2  "
    body = urlencode(dict(_csrf=csrf, name="one.txt", connection_id="7", text=text.replace("\n", "\r\n"))).encode()
    with tenant_scope(1):
        draft, confirmation = await _form(Request(scope, receive), 12, 34)
    assert confirmation is None and draft == DiskCreateRequest(12, 34, 7, "one.txt", text)
    render = templates.get_template("web/_task_disk_create.html").render
    context = dict(task_id=12, run_id=34, csrf=csrf, draft=draft, folders=[(7, "disk:/target", "")])
    preview = dict(
        target="disk:/target/one.txt",
        revision=1,
        folder_revision=9,
        size=len(text.encode()),
        sha256="a" * 64,
        confirmation="signed",
    )
    html = BeautifulSoup(render(**context, status="preview", preview=preview), "html.parser")
    form = html.select_one("form")
    assert form["action"] == ROOT + "/confirm" and form["method"] == "post"
    assert form.select_one("[name=approved][required]:not([checked])")
    assert form.select_one("textarea[name=text][readonly]").text == "\n" + text
    assert preview["target"] in html.text and preview["sha256"] in html.text
    assert not html.select("script") and "всём Диске" in html.text
    for status in ("pending", "unknown"):
        html = BeautifulSoup(render(**context, status=status, preview=None), "html.parser")
        assert html.form["action"] == ROOT + "/reconcile"
        assert not html.select("[name=approved],[name=confirmation]")
    for status in ("created", "conflict", "content_verified"):
        html = BeautifulSoup(render(**context, status=status, preview=None), "html.parser")
        assert html.select_one("[role=status]") and not html.select("form")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["", "/preview", "/confirm", "/reconcile"])
@pytest.mark.parametrize("field", ["12", "34"])
async def test_path_ids_checked_before_disk_command(monkeypatch, action, field):
    # Even the feature gate must not run before path validation.
    monkeypatch.setattr(settings, "YANDEX_DISK_CREATE_ENABLED", False)
    app = FastAPI()
    app.include_router(router, prefix="/web")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as client:
        for value in ("0", "bad", "2147483648"):
            url = ROOT.replace(f"/{field}/", f"/{value}/") + action
            response = await client.request("POST" if action else "GET", url)
            assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
async def test_connection_id_checked_before_service(monkeypatch, confirm):
    _configure(monkeypatch)
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager("fixture")
    scope = dict(type="http", app=app, session={}, headers=[(b"content-type", b"application/x-www-form-urlencoded")])
    values = {"_csrf": issue_token(Request(scope)), "text": "example", "name": "one.txt"}
    if confirm:
        values.update(confirmation="signed", approved="yes")

    async def receive():
        return {"type": "http.request", "body": urlencode(values).encode()}

    with tenant_scope(1):
        values["connection_id"] = "2147483647"
        draft, _ = await _form(Request(scope, receive), 12, 34, confirm=confirm)
        assert draft.connection_id == 2147483647
        for value in ("0", "-1", "a", "2147483648", "9999999999"):
            values["connection_id"] = value
            with pytest.raises(HTTPException) as error:
                await _form(Request(scope, receive), 12, 34, confirm=confirm)
            assert error.value.status_code == 400


def test_return_link_targets_visible_run_history_even_for_collapsed_older_run():
    html = templates.get_template("web/_task_disk_create.html").render(task_id=12, run_id=34, status="created")
    link = BeautifulSoup(html, "html.parser").find("a", string="Вернуться к задаче")
    assert link["href"] == "/web/tasks/12?tab=manage#task-management-runs"
