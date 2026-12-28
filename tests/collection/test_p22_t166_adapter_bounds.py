"""Offline Telegram and MAX batch boundaries. No live policy, vault or provider."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet

from app.core.config import settings
from app.services import task_search_batches as batches
from app.services.collection.planner import item_identity
from app.services.monitoring.selection import SelectionScope
from app.services.social import max_collection
from app.services.social.telegram_grant_access import source_grant_selection
from app.services.social.telegram_runtime import _history, _send_guarded
from app.services.task_run_worker import TaskStepUnavailable
from app.types import SourceType

__source_only__ = True
pytestmark = pytest.mark.asyncio
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(hours=1)
LAST = END - timedelta(milliseconds=1)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 3)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)

    async def revision(query):
        assert query.column_descriptions[0]["name"] == "revision"
        return 1

    # Only the current revision lookup is external to this adapter exercise.
    monkeypatch.setattr(batches, "async_session_maker", lambda: nullcontext(SimpleNamespace(scalar=revision)))


@contextmanager
def _batch(*, previous=None, requests=10, scanned=10, saved=10, comments=4):
    if previous is None:
        cursor = batches._encode({"feeds": {"feed": {}}, "seen": []})
    else:
        cursor = batches._encode({"feeds": {"feed": previous.feed}, "seen": sorted(previous.seen)})
    row = SimpleNamespace(tenant_id=1, task_id=2, revision=1, cursor_encrypted=cursor)
    budget = dict(
        limits=dict(requests=requests, scanned=scanned, saved=saved, comments=comments, inputs=0),
        seconds=60,
        day=datetime.now(timezone.utc).date().isoformat(),
        policy=None,
    )
    batch = batches.Batch(row, budget)
    batch.feed = batch.cursor["feeds"]["feed"]
    token = batches.current_batch.set(batch)
    try:
        yield batch
    finally:
        batches.current_batch.reset(token)


def _source(kind, external_id):
    return SimpleNamespace(
        id=1,
        tenant_id=2,
        platform_id=3,
        owner_user_id=4,
        source_type=kind,
        external_id=external_id,
        search_bounds=(START, END),
        search_full=False,
        params={
            "cli_dates": {"start_date": START.isoformat(), "end_date": LAST.isoformat()},
            "collection": {"limit": 10},
            "telegram_authorization": {"grant_id": 5, "authorization_revision": 1},
        },
    )


def _message(number, second, peer=-100101, text="selected", replies=0):
    return SimpleNamespace(
        id=number,
        chat_id=peer,
        text=text,
        date=START + timedelta(seconds=second),
        chat=SimpleNamespace(broadcast=True, username="public"),
        replies=SimpleNamespace(replies=replies),
    )


async def _telegram(source, pages, **kwargs):
    fence = SimpleNamespace(
        _pin=SimpleNamespace(selection=source_grant_selection(source)),
        _subject_key="4",
        _inspect=AsyncMock(),
        _request=nullcontext,
    )
    target = object()

    class Client:
        async def get_me(self):
            return SimpleNamespace(id=4, bot=False)

        async def get_entity(self, ref):
            assert ref == "@channel"
            return target

        async def send(self, request, *, ordered):
            expected, messages = pages.pop(0)
            assert not ordered and request == dict(expected, wait_time=0)
            assert len(messages) <= request["limit"]
            return messages

        async def iter_messages(self, entity, **params):
            assert entity is (None if source.source_type == SourceType.SEARCH else target)
            for message in await _send_guarded(self, fence, params, False, history_request=True):
                yield message

    items = await _history(Client(), fence, source, 10, **kwargs)
    assert not pages and fence._inspect.await_count >= 2
    return items


async def test_telegram_global_replays_boundary_second_and_counts_filtered_peers():
    source = _source(SourceType.SEARCH, "search:4")
    page = [_message(9, 4, peer=10), _message(7, 3)]
    with _batch(scanned=2) as first:
        items = await _telegram(
            source, [(dict(search="phrase", limit=2, offset_date=END), page)], search_query="phrase"
        )
        assert [item["external_id"] for item in items] == ["-100101_7"]
        assert first.counts["scanned"] == 2 and first.counts["requests"] == 1
        assert source.search_full and first.feed == {"upper": (START + timedelta(seconds=4)).isoformat()}
        first.seen.update(map(item_identity, items))
    # A different public peer can have the same timestamp and the same local ID.
    source = _source(SourceType.SEARCH, "search:4")
    overlap = [_message(7, 3), _message(7, 3, peer=-100202)]
    with _batch(previous=first, scanned=3) as resumed:
        params = dict(search="phrase", limit=3, offset_date=START + timedelta(seconds=4))
        items = await _telegram(source, [(params, overlap)], search_query="phrase")
        assert [item["external_id"] for item in items] == ["-100202_7"]
        assert resumed.counts["scanned"] == 2 and not source.search_full and resumed.reason is None


async def test_telegram_global_page_stuck_on_one_second_is_unknown():
    source = _source(SourceType.SEARCH, "search:4")
    with _batch(scanned=2) as batch:
        params = dict(search="phrase", limit=2, offset_date=END)
        page = [_message(8, 3599, peer=7), _message(7, 3599, peer=9)]
        assert await _telegram(source, [(params, page)], search_query="phrase") == []
        assert source.search_full and batch.reason == "unknown" and batch.counts["scanned"] == 2


async def test_telegram_channel_resumes_after_last_raw_id_even_if_filtered():
    source = _source(SourceType.CHANNEL, "channel")
    with _batch(saved=2) as first:
        page = [_message(9, 4), _message(8, 4, text="")]
        items = await _telegram(source, [(dict(limit=2, offset_date=END), page)])
        assert [item["id"] for item in items] == ["9"]
        assert first.feed == {"offset": 8} and first.counts["scanned"] == 2 and source.search_full
    source = _source(SourceType.CHANNEL, "channel")
    with _batch(previous=first) as resumed:
        page = [_message(7, 4), _message(6, -1)]
        items = await _telegram(source, [(dict(limit=10, offset_date=END, offset_id=8), page)])
        assert [item["id"] for item in items] == ["7"]
        assert resumed.counts["scanned"] == 2 and not source.search_full and resumed.reason is None


@pytest.mark.parametrize("saved,comments,text", [(10, 1, "reply"), (2, 5, "")])
async def test_telegram_last_parent_capped_replies_are_incomplete(saved, comments, text):
    source = _source(SourceType.CHANNEL, "channel")
    with _batch(saved=saved, comments=comments) as batch:
        batch.comments_enabled = True
        batch.selection_scope = SelectionScope(keywords=("selected",))
        pages = [
            (dict(limit=saved, offset_date=END), [_message(9, 5, text="other", replies=5), _message(8, 4, replies=3)]),
            (dict(limit=1, reply_to=8), [_message(3, 7, text=text)]),
        ]
        summary = {}
        items = await _telegram(source, pages, include_comments=True, comments_out=summary)
        assert [item["id"] for item in items] == (["8", "3"] if text else ["8"])
        assert batch.counts["requests"] == 2 and batch.counts["comments"] == 1 and batch.counts["scanned"] == 2
        assert batch.reason == "unknown"
        assert summary["limit_reached"] or summary["per_post_limit_reached"]
        assert batch.replies == {"channel_8": {"offset": 3}}
        # Model the worker handoff. Replay the unconfirmed parent page while
        # resuming its discussion after the last raw reply, even if filtered.
        batch.seen.update(map(item_identity, items))
        batch.feed = {"replies": batch.replies}
    source = _source(SourceType.CHANNEL, "channel")
    with _batch(previous=batch, saved=3, comments=3) as resumed:
        resumed.comments_enabled = True
        resumed.replies = resumed.feed.pop("replies")
        resumed.selection_scope = batch.selection_scope
        pages = [
            (dict(limit=3, offset_date=END), [_message(9, 5, text="other", replies=5), _message(8, 4, replies=3)]),
            (dict(limit=3, reply_to=8, offset_id=3), [_message(2, 6), _message(1, 5)]),
        ]
        items = await _telegram(source, pages, include_comments=True)
        fresh = [item["external_id"] for item in items if item_identity(item) not in resumed.seen]
        assert fresh == ["channel_8_comment_2", "channel_8_comment_1"]
        assert resumed.counts["comments"] == 2 and resumed.counts["requests"] == 2
        assert not resumed.replies and not source.search_full and resumed.reason is None


def _ms(stamp):
    return int(stamp.timestamp() * 1000)


@pytest.fixture
def max_api(monkeypatch):
    calls, pages = [], []

    def respond(request):
        assert request.headers["Authorization"] == "synthetic-bot"
        calls.append(request.url.path)
        if request.url.path == "/me":
            return httpx.Response(200, json={"user_id": 123, "is_bot": True})
        if request.url.path == "/chats/-17":
            return httpx.Response(200, json={"chat_id": -17, "status": "active", "type": "channel"})
        assert request.url.path == "/messages"
        upper, count, entries = pages.pop(0)
        assert dict(request.url.params) == {
            "chat_id": "-17",
            "from": str(upper),
            "to": str(_ms(START)),
            "count": str(count),
        }
        messages = [
            {"recipient": {"chat_id": -17}, "timestamp": stamp, "body": {"mid": mid, "text": text}}
            for stamp, mid, text in entries
        ]
        return httpx.Response(200, json={"messages": messages})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        max_collection.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    yield calls, pages
    assert not pages


async def _max(source):
    return await max_collection.MaxReader("synthetic-bot", 123, -17).collect_data(source, "posts")


@pytest.mark.parametrize("requests", [1, 2])
async def test_max_identity_and_chat_share_page_request_allowance(max_api, requests):
    calls, _ = max_api
    source = _source(SourceType.CHANNEL, "-17")
    with _batch(requests=requests) as batch:
        if requests == 1:
            with pytest.raises(TaskStepUnavailable, match="social_collection_limit"):
                await _max(source)
            assert batch.reason == "more"
        else:
            assert await _max(source) == [] and source.search_full
        assert calls == ["/me", "/chats/-17"][:requests]
        assert batch.left("requests") == 0 and batch.counts["scanned"] == 0


async def test_max_restart_overlaps_oldest_millisecond_and_charges_every_raw_post(max_api):
    calls, pages = max_api
    upper = _ms(LAST)
    edge = upper - 2
    pages.append((upper, 2, [(upper - 1, "empty", " "), (edge, "a", "selected")]))
    source = _source(SourceType.CHANNEL, "-17")
    with _batch(scanned=2) as first:
        items = first.parents(await _max(source))
        assert [item["external_id"] for item in items] == ["a"]
        assert first.counts["scanned"] == 2 and first.counts["requests"] == 3
        assert source.search_full and first.feed == {"upper": edge}
        first.seen.update(map(item_identity, items))
    pages.append((edge, 3, [(edge, "a", "selected"), (edge, "b", "selected")]))
    source = _source(SourceType.CHANNEL, "-17")
    with _batch(previous=first) as resumed:
        items = resumed.parents(await _max(source))
        assert [item["external_id"] for item in items] == ["b"]
        assert resumed.counts["scanned"] == 2 and not source.search_full and resumed.reason is None
        assert calls == ["/me", "/chats/-17", "/messages"] * 2


async def test_max_full_page_without_timestamp_progress_is_unknown(max_api):
    _, pages = max_api
    upper = _ms(LAST)
    pages.append((upper, 3, [(upper, key, "selected") for key in ("a", "b", "c")]))
    source = _source(SourceType.CHANNEL, "-17")
    with _batch() as batch:
        assert len(await _max(source)) == 3
        assert source.search_full and batch.reason == "unknown" and batch.counts["scanned"] == 3


async def test_max_second_page_is_bounded_by_remaining_scans(max_api):
    calls, pages = max_api
    upper = _ms(LAST)
    edge = upper - 3
    pages.extend(
        [
            (upper, 3, [(upper - 1, "a", "selected"), (upper - 2, "b", "selected"), (edge, "c", "selected")]),
            (edge, 2, [(edge, "c", "selected")]),
        ]
    )
    source = _source(SourceType.CHANNEL, "-17")
    with _batch(scanned=5, requests=4) as batch:
        assert [item["external_id"] for item in await _max(source)] == ["a", "b", "c"]
        assert calls == ["/me", "/chats/-17", "/messages", "/messages"]
        assert batch.counts["scanned"] == 4 and batch.left("requests") == 0
        assert not source.search_full and batch.reason is None


@pytest.mark.parametrize("stale", [False, True])
async def test_vk_resume_inside_opaque_page_without_skipping_a_tied_post(monkeypatch, stale):
    from app.services.social.vk_client import VKClient

    client = VKClient(SimpleNamespace(params={"api_version": "5.199"}, platform_type="vk"))
    calls = []

    async def provider(method, params):
        assert method == "newsfeed.search"
        calls.append(params.get("start_from"))
        if len(calls) == 1:
            return {"response": {"items": [post(3)], "next_from": "opaque", "total_count": 3}}
        assert params["start_from"] == "opaque" and "offset" not in params
        return {"response": {"items": [post(2), post(4 if stale and len(calls) > 2 else 1)], "total_count": 3}}

    def post(number):
        return dict(owner_id=-101, id=number, date=int(START.timestamp()), text=str(number))

    def source():
        value = _source(SourceType.SEARCH, "search")
        value.last_checked = None
        value.params.update(query="phrase", collection={"limit": 2})
        return value

    monkeypatch.setattr(client, "_make_request", provider)
    with _batch() as first:
        initial = source()
        items = first.parents(await client._scheduled_posts(initial, "newsfeed.search"))
        assert initial.search_full and [item["id"] for item in items] == ["3", "2"]
        first.seen.update(map(item_identity, items))
        assert first.counts["scanned"] == 3 and first.feed["cursor"] == "opaque"
    with _batch(previous=first) as next_batch:
        replay = source()
        items = next_batch.parents(await client._scheduled_posts(replay, "newsfeed.search"))
        assert next_batch.counts["scanned"] == 2 and calls == [None, "opaque", "opaque"]
        if stale:
            assert not items and replay.search_full and next_batch.reason == "unknown" and not next_batch.feed
        else:
            assert [item["id"] for item in items] == ["1"] and not replay.search_full
