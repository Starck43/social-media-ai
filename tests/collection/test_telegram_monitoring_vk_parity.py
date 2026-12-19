"""Comprehensive VK-parity tests for Telegram monitoring across all layers."""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import Settings
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.task_resource_pins import TelegramGrantPin
from app.integrations.task_resources import ResourceSelection
from app.services.collection.adapters.telegram import (
    TELEGRAM_CAPABILITIES,
    TelegramCollectionAdapter,
)
from app.services.collection.population import (
    KIND_COMMUNITY,
    KIND_PERSON,
    PopulationEntity,
    _entities_from_rows,
    _entity_href,
    preview_population,
)
from app.services.collection.task_telegram_discovery import (
    _derived_telegram_feed,
    collect_telegram_discovery,
)
from app.services.social.telegram_runtime import _read_only_rpc_types
from app.services.social.tg_client import TelegramClient
from app.services.task_execution_plans import _parse_preview_plan_for_actor
from app.services.task_run_operations import StepOutput
from app.types import PlatformType, SourceType

# ---------------------------------------------------------------------------
# Layer 1: Runtime security allowlist, client & adapter
# ---------------------------------------------------------------------------


def test_telegram_runtime_default_remains_disabled():
    assert Settings.model_fields["TELEGRAM_ACCOUNT_RUNTIME_ENABLED"].default is False


def test_read_only_rpc_allowlist_blocks_write_operations():
    from telethon.tl import functions

    allowed, metered = _read_only_rpc_types(functions)
    assert functions.messages.GetHistoryRequest in allowed
    assert functions.contacts.SearchRequest in allowed
    assert functions.messages.GetRepliesRequest in allowed
    assert functions.messages.SearchRequest in allowed
    assert functions.messages.SearchGlobalRequest in allowed
    assert functions.messages.GetHistoryRequest in metered
    # Zero write / send / join / leave RPCs permitted.
    for forbidden in (
        functions.messages.SendMessageRequest,
        functions.channels.JoinChannelRequest,
        functions.channels.LeaveChannelRequest,
        functions.messages.DeleteMessagesRequest,
    ):
        assert forbidden not in allowed
        assert forbidden not in metered


def test_telegram_client_normalize_comment():
    client = TelegramClient(None)
    source = SimpleNamespace(id=7, external_id="-100999888", source_type=SourceType.CHANNEL, name="News")
    parent = {"id": "42", "external_id": "-100999888_42"}
    reply = SimpleNamespace(
        id=105,
        text="Полезный комментарий",
        date=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        views=None,
        forwards=0,
        reactions=None,
        replies=None,
        is_channel=False,
        sender_id=777,
        peer_id=None,
        pinned=False,
        edit_date=None,
        media=None,
    )
    normalized = client._normalize_comment(reply, source, parent)
    assert normalized is not None
    assert normalized["content_type"] == "comment"
    assert normalized["parent_id"] == "42"
    assert normalized["parent_external_id"] == "-100999888_42"
    assert normalized["external_id"] == "-100999888_42_comment_105"
    assert normalized["platform"] == "telegram"


@pytest.mark.asyncio
async def test_telegram_adapter_capabilities_and_live_methods():
    assert TELEGRAM_CAPABILITIES.people_search is True
    assert TELEGRAM_CAPABILITIES.community_search is True
    assert TELEGRAM_CAPABILITIES.post_search is True
    assert TELEGRAM_CAPABILITIES.wall is True
    assert TELEGRAM_CAPABILITIES.comments is True
    assert TELEGRAM_CAPABILITIES.profiles is True
    assert TELEGRAM_CAPABILITIES.city_lookup is False
    assert TELEGRAM_CAPABILITIES.likes is False
    assert TELEGRAM_CAPABILITIES.reposts is False

    fake_client = SimpleNamespace(
        collect_data=AsyncMock(return_value=[]),
        search_groups=AsyncMock(
            return_value=[
                {
                    "external_id": "-100123456",
                    "name": "Дизайн Киров",
                    "screen_name": "design_kirov",
                    "members_count": 420,
                }
            ]
        ),
        search_users=AsyncMock(
            return_value=[{"external_id": "555111", "name": "Иван Петров", "screen_name": "ivan_p"}]
        ),
        search_posts=AsyncMock(return_value=[{"id": "9", "external_id": "-100123456_9", "text": "Новость"}]),
        fetch_comments=AsyncMock(return_value=[{"id": "11", "external_id": "-100123456_9_comment_11", "text": "Ок"}]),
        fetch_profiles=AsyncMock(
            return_value=[{"external_id": "-100123456", "name": "Дизайн Киров", "screen_name": "design_kirov"}]
        ),
    )
    adapter = TelegramCollectionAdapter(fake_client, tenant_id=1, actor_id=2, grant_id=3, authorization_revision=4)
    comm_page = await adapter.search_communities("дизайн", None, 10, None)
    people_page = await adapter.search_people("иван", None, 10, None)
    posts_page = await adapter.search_posts("новость", None, None, 10, None)
    comments_page = await adapter.fetch_comments({"id": "9", "source_external_id": "-100123456"}, 10, None)
    profiles = await adapter.fetch_profiles(["-100123456"])
    likes_page = await adapter.fetch_likes({}, 10, None)
    reposts_page = await adapter.fetch_reposts({}, 10, None)

    assert len(comm_page.items) == 1
    assert comm_page.items[0]["external_id"] == "-100123456"
    assert len(people_page.items) == 1
    assert people_page.items[0]["external_id"] == "555111"
    assert len(posts_page.items) == 1
    assert len(comments_page.items) == 1
    assert comments_page.items[0]["content_type"] == "comment"
    assert len(profiles) == 1 and profiles[0]["screen_name"] == "design_kirov"
    assert likes_page.unsupported_reason == "telegram_likes_unsupported"
    assert reposts_page.unsupported_reason == "telegram_reposts_unsupported"


# ---------------------------------------------------------------------------
# Layer 2: Discovery, population & canonical task plan expansion
# ---------------------------------------------------------------------------


def test_resource_selection_telegram_grant_property():
    pin = TelegramGrantPin(grant_id=12, authorization_revision=3)
    sel = ResourceSelection(ResourceKind.SOCIAL_SOURCE, 99, credential_pin=pin)
    assert sel.telegram_grant == pin
    assert sel.vk_access is None


def test_population_telegram_entities_and_safe_hrefs():
    entities = _entities_from_rows(
        [{"external_id": "-100777888", "name": "Канал", "screen_name": "my_channel"}],
        KIND_COMMUNITY,
        platform_key="telegram",
    )
    assert len(entities) == 1
    assert entities[0].external_id == "-100777888"
    assert _entity_href("telegram", entities[0]) == "https://t.me/my_channel"

    person = PopulationEntity(kind=KIND_PERSON, external_id="444555", numeric_id=444555, name="Анна", screen_name=None)
    assert _entity_href("telegram", person) == "tg://user?id=444555"

    unsafe = PopulationEntity(
        kind=KIND_COMMUNITY,
        external_id="-100123",
        numeric_id=-100123,
        name="Bad",
        screen_name="javascript:alert(1)",
    )
    assert _entity_href("telegram", unsafe) is None


@pytest.mark.asyncio
async def test_preview_population_telegram_returns_entities_and_city_warning(monkeypatch):
    fake_client = SimpleNamespace(
        search_groups=AsyncMock(
            return_value=[{"external_id": "-100500", "name": "ТГ Канал", "screen_name": "tg_chan"}]
        ),
        search_users=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr("app.services.collection.population.population_client", AsyncMock(return_value=fake_client))

    result = await preview_population(
        tenant_id=1,
        platform_key="telegram",
        queries=["дизайн"],
        kinds=[KIND_COMMUNITY],
        city_name="Киров",
        limit=10,
        owner_user_id=2,
    )
    assert result["platform"] == "telegram"
    assert result["city_ambiguous"] is False
    assert len(result["entities"]) == 1
    assert result["entities"][0]["href"] == "https://t.me/tg_chan"
    assert any("город" in w.lower() for w in result["warnings"])


@pytest.mark.asyncio
async def test_collect_telegram_discovery_preserves_grant_and_emits_lanes(monkeypatch):
    tg_source = SimpleNamespace(
        id=33,
        tenant_id=1,
        platform_id=2,
        platform=SimpleNamespace(platform_type=PlatformType.TELEGRAM),
        name="Поиск Telegram",
        external_id="tg_search:2:abc",
        source_type=SourceType.SEARCH,
        params={
            "mode": "user",
            "token_owner": 2,
            "telegram_authorization": {"grant_id": 15, "authorization_revision": 1},
        },
        last_checked=None,
    )
    feed, pin = _derived_telegram_feed(tg_source, "-100777", SourceType.CHANNEL, query="дизайн")
    assert pin is None
    assert feed.external_id == tg_source.external_id
    assert feed.params["_derived_external_id"] == "-100777"
    assert feed.params["telegram_authorization"] == {"grant_id": 15, "authorization_revision": 1}

    fake_session = SimpleNamespace(scalar=AsyncMock(return_value=tg_source))
    resource = SimpleNamespace(
        selection=ResourceSelection(
            ResourceKind.SOCIAL_SOURCE, 33, credential_pin=TelegramGrantPin(grant_id=15, authorization_revision=1)
        )
    )
    context = SimpleNamespace(tenant_id=1, principal_id=2, plan=SimpleNamespace(social_plan=None))
    step = SimpleNamespace(
        parameters={
            "collection": {
                "queries": ["дизайн"],
                "discovery": {"queries": ["дизайн"], "people": True, "communities": True},
            }
        }
    )

    async def fake_preview(**kwargs):
        if kwargs["kinds"] == ["person"]:
            return {"entities": [{"external_id": "9001"}], "limited": False}
        return {"entities": [{"external_id": "-100888"}], "limited": False}

    monkeypatch.setattr("app.services.collection.task_telegram_discovery.preview_population", fake_preview)

    read_calls = []

    async def fake_read(session, ctx, st, inp, res, *, derived=None):
        derived_feed, _ = derived(tg_source)
        read_calls.append(derived_feed.params.get("_derived_external_id") or derived_feed.params.get("query"))
        idx = len(read_calls)
        return StepOutput([[33, idx]], 1, references=({"kind": "collected", "id": idx, "source_ids": [33]},))

    result = await collect_telegram_discovery(fake_session, context, step, {}, (resource,), read=fake_read)
    assert result is not None
    assert result.count == 2
    assert "9001" not in read_calls
    assert any(row.get("content") == "profile_metadata_only" for row in result.coverage)
    lanes = {entry["lane"] for entry in result.coverage if "lane" in entry}
    assert {"telegram_person_search", "telegram_community_search", "telegram_post_search"}.issubset(lanes)


@pytest.mark.asyncio
async def test_parse_preview_plan_for_actor_telegram_collect_and_analyze():
    tg_source = SimpleNamespace(
        id=55,
        tenant_id=1,
        platform_id=2,
        is_active=True,
        external_id="design_chan",
        params={
            "mode": "user",
            "token_owner": 10,
            "telegram_authorization": {"grant_id": 7, "authorization_revision": 2},
        },
    )
    exec_result = MagicMock()
    exec_result.all.return_value = [(tg_source, PlatformType.TELEGRAM)]
    session = SimpleNamespace(execute=AsyncMock(return_value=exec_result))
    identity = (1, 10, "owner")

    # 1. Collect-only task
    collect_draft = json.dumps(
        {
            "social_plan": {
                "platforms": ["telegram"],
                "source_scope": "selected",
                "source_ids": [55],
                "collection": {"content_types": ["posts", "comments"], "limit": 50},
                "window": {"type": "rolling", "days": 7},
                "trigger": {"type": "once"},
            }
        }
    )
    plan, expanded = await _parse_preview_plan_for_actor(session, identity, collect_draft)
    assert expanded is True
    assert [step.operation for step in plan.steps] == ["social.collect"]
    assert plan.bindings[0].capability == "telegram.session.read"
    assert plan.bindings[0].resource_id == 55

    # 2. Collect + analyze task
    analyze_draft = json.dumps(
        {
            "social_plan": {
                "platforms": ["telegram"],
                "source_scope": "selected",
                "source_ids": [55],
                "scenario_id": 9,
                "collection": {"content_types": ["posts"], "limit": 50},
                "window": {"type": "rolling", "days": 7},
                "trigger": {"type": "once"},
            }
        }
    )
    plan2, expanded2 = await _parse_preview_plan_for_actor(session, identity, analyze_draft)
    assert expanded2 is True
    assert [step.operation for step in plan2.steps] == ["social.collect", "social.analyze"]
    assert plan2.steps[1].scenario_id == 9


# ---------------------------------------------------------------------------
# Layer 3: Web UI parity & sandbox prefill
# ---------------------------------------------------------------------------


def test_sandbox_prefill_telegram_and_template_parity():
    from app.web.task_surface import _apply_sandbox_prefill

    values = {}
    selected = []
    options = {
        "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
        "sources": [{"id": 88, "platform": "telegram", "external_id": "tg_design"}],
    }

    class FakeParams(dict):
        def getlist(self, key):
            val = self.get(key)
            return val if isinstance(val, list) else ([val] if val is not None else [])

    params = FakeParams(
        task_type="social",
        platform="telegram",
        queries="дизайн, ремонт",
        candidates=["tg_design", "new_channel"],
    )
    prefilled, unmatched = _apply_sandbox_prefill(values, selected, options, params)
    assert prefilled is True
    assert values["platform"] == "telegram"
    assert selected == [88]
    assert unmatched == ["new_channel"]
    assert "new_channel" in values["usernames"]


# ---------------------------------------------------------------------------
# Layer 4: Chat agent toolset & prompts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_sources_search_telegram_and_auth_action(monkeypatch):
    from app.agent.toolset import sources as sources_mod
    from app.services.social.credentials import AuthorizationRequired

    # Verify source_add signature contract (no params / tenant_id / owner_task_id kwargs)
    sig_params = set(inspect.signature(sources_mod.source_add).parameters)
    assert not (sig_params & {"params", "tenant_id", "owner_task_id"})

    fake_plat = SimpleNamespace(id=2, platform_type=PlatformType.TELEGRAM)
    fake_qs = SimpleNamespace(first=AsyncMock(return_value=fake_plat))
    monkeypatch.setattr("app.models.Platform.objects.filter", lambda **kw: fake_qs)
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 1)
    monkeypatch.setattr("app.core.permissions.get_current_user", lambda: SimpleNamespace(id=10))

    # 1. Successful Telegram search with city warning
    fake_client = SimpleNamespace(
        search_groups=AsyncMock(return_value=[{"external_id": "-10042", "name": "Канал", "screen_name": "chan42"}])
    )
    monkeypatch.setattr("app.services.social.factory.get_social_client", lambda _p: fake_client)
    res = await sources_mod.sources_search(platform="telegram", query="дизайн", kind="channel", city="Киров", limit=5)
    assert res["platform"] == "telegram"
    assert res["count"] == 1
    assert any("город" in w.lower() for w in res.get("warnings", []))

    # 2. Missing Telegram grant returns structured connect_telegram action
    err_client = SimpleNamespace(
        search_groups=AsyncMock(side_effect=AuthorizationRequired("Нужен Telegram", platform="telegram"))
    )
    monkeypatch.setattr("app.services.social.factory.get_social_client", lambda _p: err_client)
    err_res = await sources_mod.sources_search(platform="telegram", query="дизайн", kind="group", limit=5)
    assert err_res["needs_action"] == "connect_telegram"
    assert err_res["settings_url"] == "/web/settings/telegram-accounts/workspace"


@pytest.mark.asyncio
async def test_agent_task_telegram_connections_and_prompts(monkeypatch):
    from app.agent import prompts
    from app.agent.toolset import tasks as tasks_mod

    monkeypatch.setattr("app.core.permissions.get_current_user", lambda: SimpleNamespace(id=10))
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 1)
    monkeypatch.setattr(
        "app.services.social.telegram_runtime.telegram_connection_catalog",
        AsyncMock(
            return_value={
                "connected": True,
                "runtime_enabled": False,
                "connections": [{"grant_id": 7, "authorization_revision": 1, "label": "Telegram #7"}],
                "settings_url": "/web/settings/telegram-accounts/workspace",
            }
        ),
    )

    cat = await tasks_mod.task_telegram_connections()
    assert cat["connected"] is True
    assert cat["connections"][0]["label"] == "Telegram #7"
    assert "secret_encrypted" not in json.dumps(cat)
    assert "task_telegram_connections" in prompts.TASK_SECTION
    assert "Telegram" in prompts.SCENARIO_SECTION
