"""P22-T146: incremental collection windows, empty-range short-circuit, and preserved force_refresh."""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.social.base import BaseClient, _end_of_day_if_date_only, effective_collection_window
from app.services.social.vk_client import VKClient
from app.types import SourceType
from app.utils.date_parsing import to_unix_timestamp, universal_date_parser

__source_only__ = True


class _FakePlatform:
    params = {"api_base_url": "https://api.vk.com/method", "api_version": "5.199"}
    platform_type = "vk"


class _StubClient(BaseClient):
    def __init__(self, pages):
        super().__init__(_FakePlatform())
        self.pages = list(pages)
        self.calls = 0

    def _get_api_method(self, source_type, content_type):
        return "wall.get"

    def _build_params(self, source, method):
        return {}

    async def _fetch_page(self, method, params):
        self.calls += 1
        return {"response": {"items": self.pages[self.calls - 1] if self.calls <= len(self.pages) else []}}

    def _extract_items_from_response(self, res):
        return res["response"]["items"]

    def _should_stop_pagination(self, res, items, page_size, collected_count):
        return self.calls >= len(self.pages)

    def _build_paginated_response(self, items):
        return {"response": {"items": items}}

    def _normalize_response(self, res, source_type):
        return res["response"]["items"]


def test_end_of_day_distinguishes_date_only_from_timestamp():
    assert _end_of_day_if_date_only(date(2026, 12, 23), universal_date_parser(date(2026, 12, 23))) == datetime(
        2026, 12, 23, 23, 59, 59, tzinfo=timezone.utc
    )
    assert _end_of_day_if_date_only("2026-12-23", universal_date_parser("2026-12-23")) == datetime(
        2026, 12, 23, 23, 59, 59, tzinfo=timezone.utc
    )
    ts = "2026-12-23T14:15:00+00:00"
    assert _end_of_day_if_date_only(ts, universal_date_parser(ts)) == datetime(
        2026, 12, 23, 14, 15, 0, tzinfo=timezone.utc
    )


def test_effective_collection_window_rules():
    now = datetime(2026, 12, 24, 19, 34, 0, tzinfo=timezone.utc)
    # Closed past window already covered by last_checked -> empty.
    eff_from, right, is_empty = effective_collection_window(
        "2026-12-22",
        "2026-12-23",
        datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc),
        now=now,
    )
    assert is_empty is True
    assert right == datetime(2026, 12, 23, 23, 59, 59, tzinfo=timezone.utc)
    assert eff_from >= right

    # Same-day re-run shifts left bound to last_checked and keeps tail [last_checked, now].
    eff_from, right, is_empty = effective_collection_window(
        "2026-12-01",
        "2026-12-24",
        datetime(2026, 12, 24, 19, 30, 0, tzinfo=timezone.utc),
        now=now,
    )
    assert is_empty is False
    assert eff_from == datetime(2026, 12, 24, 19, 30, 0, tzinfo=timezone.utc)
    assert right == now

    # Explicit force_refresh=True bypasses last_checked and empty-window short-circuit.
    eff_from, right, is_empty = effective_collection_window(
        "2026-12-22",
        "2026-12-23",
        datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc),
        force_refresh=True,
        now=now,
    )
    assert is_empty is False
    assert eff_from == datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_collect_full_short_circuits_empty_window_and_preserves_force_refresh():
    closed_source = SimpleNamespace(
        id=1,
        name="wall",
        source_type=SourceType.GROUP,
        last_checked=datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc),
        params={"cli_dates": {"start_date": "2026-12-22", "end_date": "2026-12-23"}},
    )
    item_dec23 = {"id": 10, "date": int(datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc).timestamp())}
    client = _StubClient([[item_dec23]])
    assert await client.collect_data(closed_source) == []
    assert client.calls == 0

    forced_source = SimpleNamespace(
        id=1,
        name="wall",
        source_type=SourceType.GROUP,
        last_checked=datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc),
        params={"force_refresh": True, "cli_dates": {"start_date": "2026-12-22", "end_date": "2026-12-23"}},
    )
    forced_items = await client.collect_data(forced_source)
    assert forced_items == [item_dec23]
    assert client.calls == 1


@pytest.mark.asyncio
async def test_collect_full_filters_out_items_before_last_checked():
    old_item = {"id": 1, "date": int(datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc).timestamp())}
    new_item = {"id": 2, "date": int(datetime(2026, 12, 24, 18, 0, 0, tzinfo=timezone.utc).timestamp())}
    source = SimpleNamespace(
        id=2,
        name="wall",
        source_type=SourceType.GROUP,
        last_checked=datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc),
        params={"cli_dates": {"start_date": "2026-12-01", "end_date": "2026-12-24"}},
    )
    client = _StubClient([[new_item, old_item]])
    assert await client.collect_data(source) == [new_item]
    assert client.calls == 1


def test_vk_build_params_uses_max_of_start_date_and_last_checked_without_force_refresh():
    client = VKClient(_FakePlatform())
    client._access_token = "TEST"
    # start_date newer than last_checked -> start_date wins.
    s_newer = SimpleNamespace(
        id=1,
        external_id="search",
        source_type=SourceType.SEARCH,
        last_checked=datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc),
        params={"cli_dates": {"start_date": "2026-12-10", "end_date": "2026-12-24"}},
    )
    params = client._build_params(s_newer, "newsfeed.search")
    assert params["start_time"] == to_unix_timestamp("2026-12-10")

    # last_checked newer than start_date -> last_checked wins.
    s_older = SimpleNamespace(
        id=1,
        external_id="search",
        source_type=SourceType.SEARCH,
        last_checked=datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc),
        params={"cli_dates": {"start_date": "2026-12-10", "end_date": "2026-12-24"}},
    )
    params2 = client._build_params(s_older, "newsfeed.search")
    assert params2["start_time"] == to_unix_timestamp(datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc))

    # force_refresh=True still overrides last_checked (CLI/API/agent tools).
    s_forced = SimpleNamespace(
        id=1,
        external_id="search",
        source_type=SourceType.SEARCH,
        last_checked=datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc),
        params={"force_refresh": True, "cli_dates": {"start_date": "2026-12-10", "end_date": "2026-12-24"}},
    )
    params3 = client._build_params(s_forced, "newsfeed.search")
    assert params3["start_time"] == to_unix_timestamp("2026-12-10")


@pytest.mark.asyncio
async def test_read_sources_drops_force_refresh_shifts_cursor_and_skips_closed_window(monkeypatch):
    from app.services import task_run_social
    from app.services.collection.context import build_collection_context
    from app.services.monitoring import collector as collector_mod
    from app.services.social.telegram_runtime import _date_bound

    seen_calls = []
    cursor_updates = []

    class FakeCollector:
        async def collect_from_source(self, source, **_kwargs):
            seen_calls.append(
                {
                    "params": dict(source.params or {}),
                    "last_checked": getattr(source, "last_checked", None),
                }
            )
            return dict(state["result"])

    state = {"result": {"selected_hashes": [], "content_hashes": [], "staged": 0, "limit_reached": False}}

    class FakeScalars:
        def all(self):
            return []

        def __iter__(self):
            return iter([])

    class FakeSession:
        async def scalar(self, *_a, **_k):
            return db_source

        async def scalars(self, *_a, **_k):
            return []

    async def fake_update_cursor(source_id, feed_key, *, covered_from, covered_to, expected_identity):
        assert expected_identity == task_run_social.SocialSource.objects.collection_cursor_identity(db_source)
        cursor_updates.append((source_id, feed_key, covered_from, covered_to))

    monkeypatch.setattr(collector_mod, "ContentCollector", FakeCollector)
    monkeypatch.setattr(task_run_social.SocialSource.objects, "update_collection_cursor", fake_update_cursor)

    platform = SimpleNamespace(platform_type="vk")

    def _collection(query):
        return {
            "version": 1,
            "content_types": ["posts"],
            "engagement_types": [],
            "limit": 1000,
            "queries": [query],
            "queries_match": "any",
            "discovery": {"people": True, "communities": False, "queries": [query], "queries_match": "any"},
            "comments": {"max_per_post": 100, "total": 2000},
            "candidates": {"limit": 100, "confirm": "manual"},
        }

    collection_payload = {
        "window": {"type": "fixed", "start": "2026-12-01", "end": "2026-12-24"},
        "collection": _collection("дизайнер"),
    }
    db_source = SimpleNamespace(
        id=3190,
        tenant_id=2,
        platform_id=1,
        platform=platform,
        name="Search",
        external_id="search:1",
        source_type=SourceType.SEARCH,
        params={"query": "дизайнер", "force_refresh": True},
        last_checked=datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc),
        last_item_id=None,
    )
    step = SimpleNamespace(
        operation="social.collect",
        parameters=collection_payload,
        window=None,
        max_items=100,
        scenario_id=None,
    )
    context = SimpleNamespace(
        tenant_id=2,
        principal_id=7,
        job_id=99,
        effective_at=datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc),
        plan=SimpleNamespace(social_plan=None, dry_run=False, effect_preview=None, effect_rehearsal=None),
    )
    resource = SimpleNamespace(
        actor_id=context.principal_id, selection=SimpleNamespace(resource_id=3190, vk_access=None, telegram_grant=None)
    )

    # 1. No cursor yet on SEARCH source: ignores shared last_checked, strips force_refresh, writes cursor.
    await task_run_social._read_sources(FakeSession(), context, step, {}, (resource,))
    assert len(seen_calls) == 1
    assert "force_refresh" not in seen_calls[0]["params"]
    assert seen_calls[0]["last_checked"] is None
    assert seen_calls[0]["params"]["cli_dates"] == {"start_date": "2026-12-01", "end_date": "2026-12-24"}
    assert len(cursor_updates) == 1
    feed_key = cursor_updates[0][1]

    # 2. Cursor covers up to 10:00Z today: shifts start_date and promotes end_date to end-of-day ISO.
    db_source.params["_collection_cursors"] = {
        feed_key: {
            "covered_from": "2026-12-01T00:00:00+00:00",
            "covered_to": "2026-12-24T10:00:00+00:00",
        }
    }
    await task_run_social._read_sources(FakeSession(), context, step, {}, (resource,))
    assert len(seen_calls) == 2
    shifted = seen_calls[1]["params"]["cli_dates"]
    assert shifted["start_date"] == "2026-12-24T10:00:00+00:00"
    assert shifted["end_date"] == "2026-12-24T23:59:59+00:00"
    assert _date_bound(shifted["start_date"]) <= _date_bound(shifted["end_date"])

    # 3. Closed past window already covered -> 0 collector calls!
    step_closed = SimpleNamespace(
        operation="social.collect",
        parameters={
            "window": {"type": "fixed", "start": "2026-12-10", "end": "2026-12-20"},
            "collection": _collection("дизайнер"),
        },
        window=None,
        max_items=100,
        scenario_id=None,
    )
    out = await task_run_social._read_sources(FakeSession(), context, step_closed, {}, (resource,))
    assert len(seen_calls) == 2
    assert out.output == []
    assert out.coverage == ({"source_id": 3190, "staged_items": 0},)

    # A different principal must not inherit coverage for the first principal.
    context.principal_id = 8
    await task_run_social._read_sources(FakeSession(), context, step_closed, {}, (resource,))
    assert len(seen_calls) == 3 and len(cursor_updates) == 3
    assert cursor_updates[-1][1] != feed_key
    context.principal_id = 7

    # 4. Different query -> distinct feed_key -> collects full window again.
    step_new_q = SimpleNamespace(
        operation="social.collect",
        parameters={
            "window": {"type": "fixed", "start": "2026-12-10", "end": "2026-12-20"},
            "collection": _collection("маркетолог"),
        },
        window=None,
        max_items=100,
        scenario_id=None,
    )
    state["result"] = {"selected_hashes": [], "content_hashes": [], "staged": 0, "limit_reached": True}
    await task_run_social._read_sources(FakeSession(), context, step_new_q, {}, (resource,))
    assert len(seen_calls) == 4
    assert seen_calls[3]["params"]["cli_dates"] == {"start_date": "2026-12-10", "end_date": "2026-12-20"}
    # Truncated run (limit_reached=True) must NOT advance cursor!
    assert len(cursor_updates) == 3

    # 5. Widened start_date earlier than covered_from -> must NOT reuse covered_to.
    step_wider = SimpleNamespace(
        operation="social.collect",
        parameters={
            "window": {"type": "fixed", "start": "2026-11-15", "end": "2026-12-24"},
            "collection": _collection("дизайнер"),
        },
        window=None,
        max_items=100,
        scenario_id=None,
    )
    state["result"] = {"selected_hashes": [], "content_hashes": [], "staged": 0, "limit_reached": False}
    await task_run_social._read_sources(FakeSession(), context, step_wider, {}, (resource,))
    assert len(seen_calls) == 5
    assert seen_calls[4]["params"]["cli_dates"] == {"start_date": "2026-11-15", "end_date": "2026-12-24"}

    # Confirm build_collection_context agrees on query normalization.
    ctx = build_collection_context(collection_payload, platform="vk", source_id=3190)
    assert ctx.intent.queries == ("дизайнер",)


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("derived", [True, False])
def test_incremental_views_retain_telegram_selection(explicit, derived):
    from app.services.collection.task_telegram_discovery import _derived_telegram_feed
    from app.services.social.telegram_grant_access import source_grant_selection
    from app.services.task_run_social import _source_without_last_checked

    params = {"telegram_authorization": {"grant_id": 90, "authorization_revision": 2}}
    if explicit:
        params["token_owner"] = 23
    source = SimpleNamespace(
        id=11,
        platform_id=24,
        tenant_id=7,
        owner_user_id=23,
        platform=None,
        name="test",
        params=params,
        external_id="synthetic",
        source_type=SourceType.SEARCH,
        last_checked=datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    selection = source_grant_selection(source)
    if derived:
        view, _ = _derived_telegram_feed(source, "another", SourceType.SEARCH, query="synthetic")
    else:
        view = _source_without_last_checked(source, dict(params))
    assert view.last_checked is None and source.last_checked is not None
    assert source_grant_selection(view) == selection
