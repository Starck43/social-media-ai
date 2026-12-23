"""Sources-originated connection setup, without a live provider."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1.endpoints import social
from app.core.permissions import service_permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.oauth import source_return
from app.models.managers.agent_task_manager import AgentTaskManager
from app.web import connections
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.legacy_task_deletion import delete_legacy_schedule
from tests.web.test_p22_t102_source_catalog import catalog_owner  # noqa: F401


@pytest.mark.parametrize("origin", ["settings", "vk"])
async def test_vk_return_only_after_a_matched_sources_launch(monkeypatch, origin):
    request = SimpleNamespace(session={}, state=SimpleNamespace(tenant_id=1, web_user=SimpleNamespace(id=2)))
    start = AsyncMock(return_value="https://id.vk.ru/authorize?state=random-state")
    complete = AsyncMock(return_value={})
    monkeypatch.setattr("app.services.social.vk_oauth.build_authorize_url", start)
    monkeypatch.setattr(social, "complete_authorization", complete)
    next_page = "/web/sources#connect-vk" if origin == "vk" else "/web/settings?tab=connections"
    response = await connections.connection_authorize(request, "vk", next=next_page)
    start.assert_awaited_once_with(1, user_id=2)
    assert response.headers["location"] == start.return_value
    assert "random-state" not in str(request.session)
    assert not source_return.consume_source_return(request, "vk", "another-state")
    result = await social.vk_callback(code="code", state="random-state", request=request)
    complete.assert_awaited_once_with("code", "random-state", device_id=None)
    if origin == "vk":
        assert result.status_code == 303 and result.headers["location"] == next_page
    else:
        assert result.status_code == 200 and b"/settings?tab=connections" in result.body
    assert not request.session


def test_return_hint_is_provider_scoped_and_expires(monkeypatch):
    request = SimpleNamespace(session={})
    source_return.remember_source_return(request, "yandex_disk", "https://example.invalid/?state=opaque")
    assert not source_return.consume_source_return(request, "vk", "opaque")
    assert not source_return.consume_source_return(request, "yandex_disk", "wrong")
    monkeypatch.setattr(source_return, "time", SimpleNamespace(time=lambda: 10**11))
    assert not source_return.consume_source_return(request, "yandex_disk", "opaque")
    assert not request.session


@pytest.mark.tenancy
async def test_usage_and_type_choices_are_independent_of_delete_menu(catalog_owner):
    client, source, _ = catalog_owner
    page = await client.get("/web/sources")
    assert "Без привязки" not in page.text
    assert "data-source-usage" not in page.text
    with tenant_scope(source.tenant_id), service_permission_scope("agenttask", "create"):
        task = await create_legacy_schedule(
            tenant_id=source.tenant_id, name="Linked reader", job_type="collect", cron_expr="0 9 * * *", payload={}
        )
    try:
        with tenant_scope(source.tenant_id), service_permission_scope("agenttask", "update"):
            assert await AgentTaskManager().add_sources(task.id, [source.id]) == 1
        listing = await client.get("/web/sources")
        row = listing.text.split(f'<a href="/web/sources/{source.id}"', 1)[1].split("</tr>", 1)[0]
        assert 'title="Связанных задач: 1"' in row.split("data-source-actions-menu")[0]
        assert "В задачах" not in row.split("data-source-actions-menu")[1]
        detail = await client.get(f"/web/sources/{source.id}/dialog")
        assert "ID или имя группы" in detail.text and "Что отслеживать" in detail.text
        for key in ("max", "broadcast", "page", "market", "album", "bot", "drive_folder", "search"):
            assert f'data-popover-option="{key}"' not in detail.text
    finally:
        with tenant_scope(source.tenant_id), service_permission_scope("agenttask", "delete"):
            await delete_legacy_schedule(task.id)
