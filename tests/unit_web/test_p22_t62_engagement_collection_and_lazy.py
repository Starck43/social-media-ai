"""Source-only unit tests for P22-T62: scenario defaults, adapter parsing, per-post expansion, and lazy engagement HTML."""

from __future__ import annotations

__source_only__ = True

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from cryptography.fernet import Fernet
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.datastructures import FormData

from app.core.config import settings
from app.core.pii import encrypt_pii
from app.services.collection.adapters.vk import VKCollectionAdapter
from app.services.collection.candidates import CandidateBudget, expand_candidates
from app.services.collection.pages import Page
from app.services.social.vk_client import VKClient
from app.web import task_editor

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _pii_key(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())


def _templates() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app" / "web" / "templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["ui_label"] = str
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: (
        f"{value:%d.%m %H:%M}" if hasattr(value, "strftime") else str(value)
    )
    env.globals["static_v"] = lambda path: f"/static/{path}"
    env.globals["url_for"] = lambda _name, path="": f"/static/{path}"
    env.globals["csrf_token"] = lambda request=None: "test-csrf"
    return env


def test_scenario_collection_defaults_and_editor_override_roundtrip():
    assert task_editor._scenario_collection_defaults(["posts", "comments", "reactions", "mentions"]) == {
        "comments": True,
        "likes": True,
        "reposts": True,
    }
    assert task_editor._scenario_collection_defaults(["posts", "comments"]) == {
        "comments": True,
        "likes": False,
        "reposts": False,
    }
    assert task_editor._scenario_collection_defaults(["posts"]) == {
        "comments": False,
        "likes": False,
        "reposts": False,
    }

    # Implicit derivation from scenario when checkboxes were not explicitly sent
    ct, et = task_editor._selected_collection_details(
        FormData([("scenario_id", "10")]),
        scenario_defaults={"comments": True, "likes": True, "reposts": True},
    )
    assert ct == ["posts", "comments"]
    assert et == ["likes", "reposts"]

    # Explicit uncheck overrides scenario defaults when collection_details_present=1
    ct_override, et_override = task_editor._selected_collection_details(
        FormData(
            [("scenario_id", "10"), ("collection_details_present", "1"), ("collection_engagement_types", "likes")]
        ),
        scenario_defaults={"comments": True, "likes": True, "reposts": True},
    )
    assert ct_override == ["posts"]
    assert et_override == ["likes"]

    # Explicit full uncheck produces posts-only and empty engagement_types
    ct_empty, et_empty = task_editor._selected_collection_details(
        FormData([("scenario_id", "10"), ("collection_details_present", "1")]),
        scenario_defaults={"comments": True, "likes": True, "reposts": True},
    )
    assert ct_empty == ["posts"]
    assert et_empty == []


@pytest.mark.asyncio
async def test_social_plan_and_decode_roundtrip_with_comments_and_engagement():
    form = FormData(
        [
            ("platforms", "vk"),
            ("source_ids", "10"),
            ("source_types", "user"),
            ("window_type", "since"),
            ("start_date", "2026-11-15"),
            ("scenario_id", "10"),
            ("collection_details_present", "1"),
            ("collection_content_types", "comments"),
            ("collection_engagement_types", "likes"),
            ("collection_engagement_types", "reposts"),
        ]
    )
    fake_sources = [
        {
            "id": 10,
            "name": "Анна Стрижова",
            "platform": "vk",
            "source_type": "user",
            "query_anchor": False,
            "capability": "vk.posts.read",
            "pin": {"kind": "vk_credential", "selection": {"mode": "user", "credential_id": 27}},
        }
    ]
    fake_session = SimpleNamespace(scalar=AsyncMock(return_value=["posts", "comments", "reactions"]))
    with patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)):
        plan, _ = await task_editor.social_plan(fake_session, (1, 1, "admin"), form)

    coll = plan["steps"][0]["parameters"]["collection"]
    assert coll["content_types"] == ["posts", "comments"]
    assert coll["engagement_types"] == ["likes", "reposts"]

    stored = SimpleNamespace(revision=4, definition_encrypted=encrypt_pii(json.dumps({"plan": plan})))
    decoded = task_editor._decode_editor_plan(stored)
    assert decoded["collection_content_types"] == ["posts", "comments"]
    assert decoded["collection_engagement_types"] == ["likes", "reposts"]

    # Without collection_details_present, social_plan auto-derives from scenario content_types
    auto_form = FormData(
        [
            ("platforms", "vk"),
            ("source_ids", "10"),
            ("source_types", "user"),
            ("window_type", "since"),
            ("start_date", "2026-11-15"),
            ("scenario_id", "10"),
        ]
    )
    with patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)):
        auto_plan, _ = await task_editor.social_plan(fake_session, (1, 1, "admin"), auto_form)
    assert auto_plan["steps"][0]["parameters"]["collection"]["content_types"] == ["posts", "comments"]
    assert auto_plan["steps"][0]["parameters"]["collection"]["engagement_types"] == ["likes", "reposts"]


def test_post_evidence_list_lazy_attributes_and_body_escaping():
    env = _templates()
    post_lazy = {
        "id": 1,
        "source_id": 2939,
        "external_id": "19149862_2382",
        "metrics": {"reactions": 80, "comments": 1},
        "reaction_people": [],
        "saved_comments": [],
        "can_lazy_reactions": True,
        "can_lazy_comments": True,
    }
    post_zero = {
        "id": 2,
        "source_id": 2939,
        "external_id": "19149862_2384",
        "metrics": {"reactions": 0, "comments": 0},
        "reaction_people": [],
        "saved_comments": [],
        "can_lazy_reactions": False,
        "can_lazy_comments": False,
    }
    html = env.get_template("web/_post_evidence_list.html").render(
        posts=[post_lazy, post_zero],
        task={"id": 2},
    )
    assert (
        'data-lazy-engagement="reactions" '
        'data-lazy-engagement-url="/web/tasks/2/results/engagement?source_id=2939&amp;external_id=19149862_2382&amp;kind=reactions"'
    ) in html
    assert (
        'data-lazy-engagement="comments" '
        'data-lazy-engagement-url="/web/tasks/2/results/engagement?source_id=2939&amp;external_id=19149862_2382&amp;kind=comments"'
    ) in html
    assert "19149862_2384" not in html.split("data-lazy-engagement-url", 2)[-1].split(">", 1)[0]

    # Live partial escapes untrusted text and renders live notes
    live_reactions = env.get_template("web/_post_engagement_body.html").render(
        kind="reactions",
        source="live",
        partial=False,
        message=None,
        items=[{"name": "<script>xss</script>", "url": "https://vk.com/id1", "label": "Нравится"}],
    )
    assert "&lt;script&gt;xss&lt;/script&gt;" in live_reactions
    assert "<script>" not in live_reactions
    assert "Показаны загруженные из VK участники." in live_reactions

    live_comments = env.get_template("web/_post_engagement_body.html").render(
        kind="comments",
        source="live",
        partial=True,
        message=None,
        items=[
            {
                "author_name": "Иван",
                "published_at": datetime(2026, 11, 26, 14, 30, tzinfo=timezone.utc),
                "text": "<b>Комментарий</b>",
                "permalink": "https://vk.com/wall1_2?reply=5",
            }
        ],
    )
    assert "&lt;b&gt;Комментарий&lt;/b&gt;" in live_comments
    assert "Показаны загруженные из VK комментарии. Список может быть неполным." in live_comments


@pytest.mark.asyncio
async def test_vk_adapter_fetch_reposts_and_comments_extended_profiles_and_groups():
    platform = SimpleNamespace(
        platform_type="vk",
        name="VK",
        params={"api_base_url": "https://api.vk.com/method", "api_version": "5.199"},
    )
    client = VKClient(platform)
    client._access_token = "tok"
    client._fetch_page = AsyncMock(
        side_effect=[
            {
                "response": {
                    "count": 2,
                    "items": [
                        {"id": 100, "from_id": 11, "owner_id": 11},
                        {"id": 101, "from_id": -77, "owner_id": -77},
                    ],
                    "profiles": [{"id": 11, "first_name": "Ольга", "last_name": "Иванова", "screen_name": "olga"}],
                    "groups": [{"id": 77, "name": "Дизайн Бюро", "screen_name": "design_bureau"}],
                }
            },
            {
                "response": {
                    "count": 1,
                    "items": [{"id": 500, "from_id": -77, "date": 1700000000, "text": "Ответ сообщества"}],
                    "profiles": [],
                    "groups": [{"id": 77, "name": "Дизайн Бюро"}],
                }
            },
        ]
    )
    adapter = VKCollectionAdapter(client)
    reposts = await adapter.fetch_reposts({"external_id": "19149862_2382"}, 50, None)
    assert [c["name"] for c in reposts.items] == ["Ольга Иванова", "Дизайн Бюро"]
    assert [c["url"] for c in reposts.items] == ["https://vk.com/olga", "https://vk.com/design_bureau"]

    comments = await adapter.fetch_comments({"external_id": "19149862_2382"}, 50, None)
    assert comments.items[0]["author"]["name"] == "Дизайн Бюро"
    assert comments.items[0]["text"] == "Ответ сообщества"


@pytest.mark.asyncio
async def test_expand_candidates_collect_per_post_preserves_shared_liker_across_posts():
    posts = [
        {"platform": "vk", "content_type": "post", "external_id": "1_10"},
        {"platform": "vk", "content_type": "post", "external_id": "1_20"},
    ]
    shared_liker = {
        "platform": "vk",
        "kind": "person",
        "external_id": "5",
        "name": "Анна",
        "url": "https://vk.com/id5",
    }
    second_liker = {
        "platform": "vk",
        "kind": "person",
        "external_id": "6",
        "name": "Борис",
        "url": "https://vk.com/id6",
    }

    async def fetch_likes(post, limit, cursor):  # noqa: ARG001
        if post["external_id"] == "1_10":
            return Page(items=(shared_liker,), next_cursor=None, limit_reached=False, total_available=1, warnings=())
        return Page(
            items=(shared_liker, second_liker),
            next_cursor=None,
            limit_reached=False,
            total_available=2,
            warnings=(),
        )

    expansion = await expand_candidates(
        posts,
        [("likes", fetch_likes)],
        budget=CandidateBudget(limit=1),
        collect_per_post=True,
        per_post_limit=100,
    )
    # Candidate discovery stays capped at budget.limit=1
    assert len(expansion.items) == 1
    # Per-post lists retain shared_liker on BOTH posts regardless of cross-post dedupe or budget exhaustion
    assert [p["name"] for p in expansion.by_post["1_10"]] == ["Анна"]
    assert [p["name"] for p in expansion.by_post["1_20"]] == ["Анна", "Борис"]
