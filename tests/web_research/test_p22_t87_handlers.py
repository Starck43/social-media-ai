"""Authenticated API and chat handlers share one discovery gate + durable quota."""

import pytest
from fastapi import HTTPException

from app.agent.toolset.web_research import web_research
from app.api.v1.endpoints.web_research import get_web_research_status, run_web_research
from app.core.access_catalog import workspace_grants
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.services.web_research import (
    ProviderCapabilityConfig,
    WebResearchRefusal,
    WebSearchRequest,
    web_research_service,
)
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_handlers_admit_before_discovery_and_preserve_redacted_failures(personal_world, monkeypatch):
    require_isolated_schema()
    world = personal_world
    calls = []

    async def runner(query, limit):
        calls.append((query, limit))
        if query == "links":
            return [{"url": "https://93.184.216.34/doc", "title": "Readable title"}]
        if query == "throttle":
            raise WebResearchRefusal("rate_limited", host="must-not-leak")
        return [{"url": "http://127.0.0.1/hidden"}]

    tenant_id = world.tenants[0].id
    payload = WebSearchRequest(query="news")
    with tenant_scope(tenant_id), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        status = await get_web_research_status()
        assert status.yandex_state == "disabled"
        assert (await web_research("news"))["discovery_state"] == "stub"
        assert (await run_web_research(payload)).discovery_state == "stub"
        monkeypatch.setattr(web_research_service, "yandex_runner", runner)
        monkeypatch.setattr(
            web_research_service,
            "capability_config",
            ProviderCapabilityConfig(
                yandex_live_enabled=True, yandex_api_key="fixture-key", yandex_folder_id="fixture-folder"
            ),
        )
        assert (await get_web_research_status()).yandex_state == "ready"
        tool = await web_research("news")
        api = await run_web_research(payload)
        assert tool["provider_used"] == api.provider_used == "yandex_search_api"
        assert tool["discovery_state"] == api.discovery_state == "partial"
        assert tool["discarded_hits"] == api.discarded_hits == 1
        assert not tool["citations"] and not api.citations and "127.0.0.1" not in str(tool)
        # A literal public IP requires no DNS. Discovery-only budget prevents HTTP.
        monkeypatch.setattr(web_research_service.budget_tracker.default_budget, "max_fetches_per_run", 0)
        links = await web_research("links")
        found = await run_web_research(WebSearchRequest(query="links", fetch_top_n=0))
        assert links["discovery_state"] == found.discovery_state == "complete"
        assert links["search_hits"][0]["url"] == found.search_hits[0].url == "https://93.184.216.34/doc"
        assert not links["citations"] and not found.pages
        assert (await web_research("throttle"))["code"] == "rate_limited"
        with pytest.raises(HTTPException) as exc:
            await run_web_research(WebSearchRequest(query="throttle"))
        assert exc.value.status_code == 429 and "must-not-leak" not in str(exc.value.detail)
        assert (await get_web_research_status()).budget["daily_used"] == 8

    # Synthetic grants alone cannot make a non-member a workspace reader.
    with tenant_scope(tenant_id), permission_scope(world.users[3], member_grants=workspace_grants("owner")):
        assert (await web_research("news"))["code"] == "permission_denied"
        with pytest.raises(HTTPException) as denied:
            await run_web_research(payload)
        assert denied.value.status_code == 403
    assert calls == [("news", 3)] * 2 + [("links", 3)] * 2 + [("throttle", 3)] * 2
