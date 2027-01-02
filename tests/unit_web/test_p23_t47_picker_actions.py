"""Synthetic Settings HTTP boundary. No provider calls, stored credentials or database."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
from app.integrations.file_workspace.yandex_disk import DiskItem, DiskPage, MetadataError
from app.services.file_workspace import yandex_picker
from app.services.file_workspace.folder_permissions import FolderPolicyConflict
from app.web import settings as web

__source_only__ = True


@pytest.mark.asyncio
async def test_existing_disk_picker_actor_binding_directories_and_list_only_save(monkeypatch):
    app = FastAPI()
    app.include_router(web.router)
    app.state.csrf_manager = CSRFTokenManager("fixture-csrf-key")
    state = {"member": True, "view": True}
    page = DiskPage((DiskItem("disk:/Notes", "Notes", "dir"), DiskItem("disk:/private", "private", "file")), 100)
    browse, save = AsyncMock(return_value=page), AsyncMock(return_value=[{"id": 98}])
    hidden = AsyncMock(return_value=set())
    monkeypatch.setattr(web, "hidden_for_user", hidden)
    monkeypatch.setattr(yandex_picker, "browse_yandex_picker", browse)
    monkeypatch.setattr(yandex_picker, "save_yandex_picker", save)

    @app.middleware("http")
    async def workspace(request, call_next):
        request.scope["session"] = {SESSION_ID_KEY: "synthetic"}
        request.state.tenant_id = 7
        request.state.tenant = SimpleNamespace(id=7, is_active=True)
        request.state.web_user = SimpleNamespace(id=101, is_active=True)
        request.state.memberships = [
            SimpleNamespace(user_id=101, tenant_id=7, channel="web", is_active=state["member"])
        ]
        request.state.web_perms = SimpleNamespace(can=lambda model, action: action != "view" or state["view"])
        return await call_next(request)

    path = "/settings/yandex-connections/17/picker/"
    headers = {"X-App-Workspace": "7", "X-App-User": "101"}
    form = {
        "_csrf": app.state.csrf_manager.generate_token(session_id="yandex-browse:synthetic:101:7"),
        "actor_id": "101",
        "tenant_id": "7",
        "revision": "v1",
    }
    identity = dict(tenant_id=7, actor_id=101, connection_id=17, revision="v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://fixture.test", headers=headers
    ) as client:
        for field in ("actor_id", "tenant_id", "_csrf"):
            assert (await client.post(path + "browse", data={**form, field: "999"})).status_code == 403
        for flag in state:
            state[flag] = False
            assert (await client.post(path + "browse", data=form)).status_code == 403
            state[flag] = True
        hidden.return_value = {"yandex_disk"}
        assert (await client.post(path + "browse", data=form)).status_code == 403
        hidden.return_value = set()
        assert (await client.post(path + "browse", data={**form, "page_token": "-1"})).status_code == 400
        browse.assert_not_called()
        reply = await client.post(path + "browse", data=form)
        assert reply.json() == {"folders": [{"id": "/Notes", "name": "Notes"}], "next_page_token": "100"}
        assert reply.headers["cache-control"] == "private, no-store"
        browse.assert_awaited_once_with(**identity, folder="/", offset=0)
        choice = {**form, "folder_id": "/Notes"}
        assert (await client.post(path + "select", data={**choice, "access": "read_write"})).status_code == 400
        save.assert_not_called()
        assert (await client.post(path + "select", data=choice)).json() == {"ok": True}
        save.assert_awaited_once_with(**identity, folders=[("/Notes", "list")])
        save.reset_mock()
        for invalid in (
            [{"path": "/", "access": "read"}],
            [{"path": "/Notes", "access": "read_write"}],
            [{"path": "/Notes", "access": "list"}, {"path": "/Notes/Nested", "access": "read"}],
        ):
            assert (await client.post(path + "save", data={**form, "choices": json.dumps(invalid)})).status_code == 400
        save.assert_not_called()
        choices = [{"path": "/Notes", "access": "list"}, {"path": "/Work", "access": "read"}]
        assert (await client.post(path + "save", data={**form, "choices": json.dumps(choices)})).json() == {"ok": True}
        save.assert_awaited_once_with(**identity, folders=[("/Notes", "list"), ("/Work", "read")])
        save.side_effect = FolderPolicyConflict("policy_changed")
        assert (await client.post(path + "select", data=choice)).status_code == 409
        browse.side_effect = MetadataError("reauthorization_required")
        reply = await client.post(path + "browse", data=form)
        assert reply.status_code == 401 and reply.json()["error"]["code"] == "oauth_reauth_required"
