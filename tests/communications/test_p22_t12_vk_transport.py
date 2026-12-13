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
    with pytest.raises(VKHistoryUnavailable) as error:
        await fetch_history("only-this-token", 91, start=end - timedelta(days=1), end=end, limit=1000)
    assert "private body" not in str(error.value) and "only-this-token" not in str(error.value)
    assert calls[0] == ("users.get", {})
    if fault == "identity":
        assert len(calls) == 1
    elif fault == "incomplete":
        assert calls[-1][0] == "messages.getConversations"
    else:
        assert calls[-1][1]["peer_id"] == "71"
