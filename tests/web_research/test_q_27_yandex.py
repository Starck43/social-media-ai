"""Offline Yandex transport and paid-call admission checks."""

import base64
import json
import socket

import httpx
import pytest

from app.core.tenant_context import tenant_scope
from app.services.web_research import WebResearchRefusal
from app.services.web_research.service import configured_service
from app.services.web_research.yandex import ENDPOINT, YandexSettings, parse_results

__source_only__ = True


def service(**kwargs):
    values = dict(enabled=True, tenant_id=9, daily_limit=3, api_key="test-secret", folder_id="folder")
    return configured_service(YandexSettings(_env_file=None, **(values | kwargs)))


def payload(xml):
    return json.dumps({"rawData": base64.b64encode(xml.encode()).decode()}).encode()


@pytest.mark.parametrize(
    "missing", [dict(enabled=False), dict(tenant_id=0), dict(daily_limit=0), dict(api_key=""), dict(folder_id=" ")]
)
def test_requires_all_settings(missing):
    with tenant_scope(9), pytest.raises(WebResearchRefusal):
        service(**missing).task_search_provider()


def test_workspace_and_malformed_response():
    with tenant_scope(8), pytest.raises(WebResearchRefusal):
        service().task_search_provider()
    with pytest.raises(WebResearchRefusal):
        parse_results(payload("<!DOCTYPE yandexsearch><yandexsearch><response><results/></response></yandexsearch>"), 1)
    with pytest.raises(WebResearchRefusal):
        parse_results(payload('<yandexsearch><response><error code="42"/></response></yandexsearch>'), 1)


@pytest.mark.asyncio
async def test_durable_shared_limit_before_transport(monkeypatch):
    instance = service()
    calls = []

    async def charge(tid, account, *, cost, budget, require_create):
        if account == "yandex-search-v2":
            assert tid == 9 and cost == 1 and budget.daily_quota == 3
            if calls:
                raise WebResearchRefusal("budget_exhausted")
            calls.append("quota")
        return {}

    async def send(request):
        assert request.url == ENDPOINT and request.headers["authorization"] == "Api-Key test-secret"
        assert json.loads(request.content)["query"]["queryText"] == "Киров"
        calls.append("post")
        xml = """<yandexsearch><response><results><grouping><group><doc>
        <url>https://example.org/</url><title>Город <hlword>Киров</hlword></title>
        </doc></group></grouping></results></response></yandexsearch>"""
        return httpx.Response(200, stream=httpx.ByteStream(payload(xml)))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(send), **kw))
    monkeypatch.setattr(instance, "_authorize_and_consume_durable", charge)

    def resolver(host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    data = dict(query="Киров", fetch_top_n=0)
    with tenant_scope(9):
        assert instance.task_search_provider() == "yandex_search_api"
        with pytest.raises(WebResearchRefusal):
            await instance.research(data, resolver=resolver)
        assert not calls
        result = await instance.research(data, require_durable=True, resolver=resolver)
        assert result.search_hits[0].title == "Город Киров" and not result.is_stub
        with pytest.raises(WebResearchRefusal) as exc:
            await instance.research(data, require_durable=True, resolver=resolver, account_key="another")
        assert exc.value.code == "budget_exhausted"
        assert calls == ["quota", "post"]


def test_generic_status_cannot_select_the_yandex_meter():
    with tenant_scope(9), pytest.raises(WebResearchRefusal) as refused:
        service().status(account_key=" yandex-search-v2 ")
    assert refused.value.code == "permission_denied"
