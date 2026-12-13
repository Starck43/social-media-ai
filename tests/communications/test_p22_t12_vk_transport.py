"""Exercise the VK correspondence boundary with synthetic, external HTTP responses."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest

from app.services.communications.vk_history import VKHistoryUnavailable
from app.services.social.vk_client import VKClient
from app.types import SourceType


@pytest.mark.parametrize("kind", [SourceType.CHAT, SourceType.BROADCAST])
def test_legacy_collectors_cannot_read_private_vk(kind):
    with pytest.raises(PermissionError, match="vk_history_consent_required"):
        VKClient._get_api_method(None, kind, "messages")


@pytest.fixture
def provider(monkeypatch):
    calls = []
    now = int(datetime.now(timezone.utc).timestamp()) - 30
    item = {"id": 42, "peer_id": 71, "date": now, "out": 0, "from_id": 71, "text": "private body"}
    responses = {
        "users.get": [{"id": 91}],
        "messages.getConversations": {
            "count": 1,
            "items": [{"conversation": {"peer": {"id": 71}, "in_read": 42}, "last_message": dict(item)}],
        },
        "messages.getHistory": {"count": 1, "items": [item]},
    }
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def respond(self, request):
        if request.url.host != "api.vk.com":
            return await original(self, request)
        data = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        method = request.url.path.split("/")[-1]
        assert request.method == "POST" and request.url.scheme == "https" and not request.url.query
        assert data.pop("access_token") == "only-this-token" and data.pop("v") == "5.199"
        calls.append((method, data))
        if hook := responses.pop("after_" + method, None):
            await hook()
        if method == "messages.getHistory" and data.get("peer_id") == "91" and "error" not in responses[method]:
            return httpx.Response(200, json={"response": {"count": 0, "items": []}})
        response = responses[method]
        return httpx.Response(200, json=response if "error" in response else {"response": response})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return calls, responses


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["count", "peer", "duplicate", "old", "out", "denied", "identity", "incomplete", "newer"]
)
async def test_history_refuses_untrusted_or_incomplete_pages(provider, fault):
    from app.services.communications.vk_transport import fetch_history

    calls, responses = provider
    page = responses["messages.getHistory"]
    if fault == "count":
        page["count"] = True
    if fault == "peer":
        page["items"][0]["peer_id"] = 111
    if fault == "duplicate":
        page["items"] *= 2
        page["count"] = 2
    if fault == "old":
        page["items"][0]["date"] -= 100
    if fault == "out":
        page["items"][0]["out"] = 2
    if fault == "denied":
        page["error"] = {"error_code": 15, "error_msg": "private body only-this-token"}
    if fault == "identity":
        responses["users.get"][0]["id"] = 100
    if fault == "incomplete":
        responses["messages.getConversations"]["count"] = 300
    if fault == "newer":
        page["items"][0]["id"] = 43
    end = datetime.now(timezone.utc)

    async def recheck():
        assert calls and calls[-1][0] in ("users.get", "messages.getConversations")

    with pytest.raises(VKHistoryUnavailable) as error:
        await fetch_history("only-this-token", 91, start=end - timedelta(days=1), end=end, limit=1000, recheck=recheck)
    assert "private body" not in str(error.value) and "only-this-token" not in str(error.value)
    assert calls[0] == ("users.get", {})
    if fault == "identity":
        assert len(calls) == 1
    elif fault == "incomplete":
        assert calls[-1][0] == "messages.getConversations"
    else:
        assert calls[-1][1]["peer_id"] == "71"


pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)


async def _login_vk(user_id):
    from app.services.social.vk_oauth import _store_vault_token

    await _store_vault_token(
        user_id=user_id, access_token="only-this-token", refresh_token=None, expires_in=3600, meta={"user_id": 91}
    )


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_personal_vk_worker_and_reauthorization(workspace, provider):
    from app.api.v2 import tasks as api
    from app.core.database import async_session_maker
    from app.jobs.dispatcher import _execute_claimed
    from app.models import WorkspaceConnection
    from app.models.managers.job_manager import JobManager
    from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
    from app.services.communications.inbox import list_inbox_threads
    from app.services.communications.vk_history import vk_history_grant
    from app.services.communications.vk_personal import disable_history, enable_history

    actor = workspace.user.id
    tenant = workspace.tenants[0].id
    calls, responses = provider

    async def dispatch(key):
        receipt = await api.run_task(task.id, key)
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        assert (await _execute_claimed(job))["status"] == "done"
        return await api.run_results(receipt.run_id)

    with workspace.scope():
        await _login_vk(actor)
        for t, u in [(workspace.tenants[1].id, actor), (tenant, workspace.other_user.id)]:
            with pytest.raises(VKHistoryUnavailable):
                await enable_history(t, u)
        assert not calls
        connection_id = await enable_history(tenant, actor)
        assert calls == [
            ("users.get", {}),
            ("messages.getHistory", {"peer_id": "91", "count": "1"}),
            ("messages.getConversations", {"count": "1", "filter": "all"}),
        ]
        async with async_session_maker() as session:
            connection = await session.get(WorkspaceConnection, connection_id)
            grant = vk_history_grant(connection)
            assert grant and "only-this-token" not in repr(connection.config)
        assert await enable_history(tenant, actor) == connection_id
        plan = {
            "steps": [
                {
                    "name": "read",
                    "operation": "messages.read_connected",
                    "account_scope": "selected",
                    "connection_ids": [connection_id],
                    "parameters": {"window": {"type": "rolling", "days": 2}},
                },
                {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
            ]
        }
        task = await api.create_task(WorkTaskCreate(title="VK personal history"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        first = await dispatch("personal-1")
        assert first["sources"][0]["refresh"] == "refreshed"
        assert first["sources"][0]["count"] == 1
        assert calls[-1] == ("messages.getHistory", {"peer_id": "71", "rev": "0", "count": "200"})
        assert first["items"] and "private body" not in repr(first)
        assert (await dispatch("personal-2"))["items"] == first["items"]
        async with async_session_maker() as session:
            assert len((await list_inbox_threads(session, channel="vk"))["items"]) == 1
        await _login_vk(actor)
        size = len(calls)
        assert (await dispatch("after-rotation"))["items"] == []
        assert len(calls) == size
        async with async_session_maker() as session:
            assert not (await list_inbox_threads(session, channel="vk"))["items"]
        assert await enable_history(tenant, actor) == connection_id
        async with async_session_maker() as session:
            assert vk_history_grant(await session.get(WorkspaceConnection, connection_id)) != grant
        responses["messages.getHistory"]["error"] = {"error_code": 15}
        assert (await dispatch("denied-history"))["items"] == []
        assert calls[-1][1]["peer_id"] == "71"
        async with async_session_maker() as session:
            assert (await session.get(WorkspaceConnection, connection_id)).state == "reauth"
        await disable_history(tenant, actor)
        async with async_session_maker() as session:
            assert not (await session.get(WorkspaceConnection, connection_id)).is_active


@pytest.mark.asyncio
async def test_settings_checks_owner_consent_and_denial(provider):
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import WorkspaceConnection
    from tests.web.test_web_settings import _cleanup, _client, _csrf, _register

    calls, responses = provider
    async with await _client() as client:
        user, tenant = await _register(client, "VkOpt")
        try:
            await _login_vk(user.id)
            path = "/settings/vk-history/enable"
            page = await client.get("/settings?tab=connections")
            assert path in page.text
            token = await _csrf(client, "/settings?tab=connections")
            data = {"tenant_id": str(tenant), "_csrf": token}
            for invalid in [dict(data, _csrf="broken"), dict(data, tenant_id="0"), dict(data, owner="1")]:
                assert (await client.post(path, data=invalid)).status_code in (400, 403)
            assert calls == []
            responses["messages.getHistory"]["error"] = {"error_code": 15, "error_msg": "private body only-this-token"}
            denied = await client.post(path, data=data)
            assert (
                "VK отклонил доступ" in denied.text
                and "private body" not in denied.text
                and "only-this-token" not in denied.text
            )
            assert calls[-1][0] == "messages.getHistory" and len(calls) == 2
            async with async_session_maker() as session:
                assert not await session.scalar(
                    select(WorkspaceConnection.id).where(WorkspaceConnection.tenant_id == tenant)
                )
            del responses["messages.getHistory"]["error"]
            data["_csrf"] = await _csrf(client, "/settings?tab=connections")
            success = await client.post(path, data=data)
            assert "/settings/vk-history/disable" in success.text
            assert calls[-1][0] == "messages.getConversations"
            data["_csrf"] = await _csrf(client, "/settings?tab=connections")
            disabled = await client.post("/settings/vk-history/disable", data=data)
            assert "/settings/vk-history/disable" not in disabled.text
        finally:
            await _cleanup(user)


@pytest.mark.tenancy
@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["denied", "disable_during_probe", "disable_during_read"])
async def test_personal_renewal_cannot_restore_revoked_access(workspace, provider, event):
    from app.core.database import async_session_maker
    from app.models import WorkspaceConnection
    from app.services.communications.vk_history import vk_history_grant
    from app.services.communications.vk_personal import disable_history, enable_history, read_personal

    actor = workspace.user.id
    tenant = workspace.tenants[0].id
    calls, responses = provider

    async def disable():
        await disable_history(tenant, actor)

    with workspace.scope():
        await _login_vk(actor)
        key = await enable_history(tenant, actor)
        calls.clear()
        if event == "disable_during_read":
            responses["after_messages.getConversations"] = disable
            async with async_session_maker() as session:
                grant = vk_history_grant(await session.get(WorkspaceConnection, key))
                with pytest.raises(VKHistoryUnavailable):
                    await read_personal(
                        session,
                        tenant_id=tenant,
                        actor_id=actor,
                        connection_id=key,
                        grant_id=grant,
                        start=None,
                        end=datetime.now(timezone.utc),
                        limit=1000,
                    )
            assert [name for name, _ in calls] == ["users.get", "messages.getConversations"]
        else:
            if event == "denied":
                responses["messages.getHistory"]["error"] = {"error_code": 15}
            else:
                responses["after_messages.getHistory"] = disable
            with pytest.raises(VKHistoryUnavailable):
                await enable_history(tenant, actor)
            assert [name for name, _ in calls] == ["users.get", "messages.getHistory"]
        async with async_session_maker() as session:
            row = await session.get(WorkspaceConnection, key)
            assert row.state == ("reauth" if event == "denied" else "disabled")
