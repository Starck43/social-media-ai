"""Collection-time selection decisions and staged-row metadata."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.ai.dedup import item_hash
from app.services.monitoring.selection import (
    CITY_MISMATCH,
    CITY_UNKNOWN,
    STATUS_NEEDS_REVIEW,
    STATUS_REJECTED,
    STATUS_SELECTED,
    CityScope,
    SelectionScope,
    select_for_collection,
)
from app.utils.collected_content import build_staged_rows


def _post(external_id="1_1", text="", author="1", content_type="post", parent=None, city=None):
    item = {
        "platform": "vk",
        "external_id": external_id,
        "text": text,
        "content_type": content_type,
        "author": {"platform": "vk", "external_id": author, "id": int(author)},
    }
    if city is not None:
        item["author"]["city"] = city
    if parent:
        item["parent_external_id"] = parent
    return item


def test_collection_selection_returns_per_item_status_and_reason():
    selected = _post("1_1", "Поездка в Италию")
    rejected = _post("1_2", "Совсем другое")

    result = select_for_collection([selected, rejected], SelectionScope(keywords=("Италия",)))

    assert result.selected == [selected]
    assert result.rejected == [rejected]
    assert [(d.status, d.reason) for d in result.decisions] == [
        (STATUS_SELECTED, "text_matched"),
        (STATUS_REJECTED, "no_text_match"),
    ]
    assert result.reasons == {"text_matched": 1, "no_text_match": 1}


def test_thread_keeps_post_when_comment_matches():
    post = _post("1_1", "пост без фразы")
    comment = _post("1_1:9", "в комментарии Италия", author="2", content_type="comment", parent="1_1")

    result = select_for_collection([post, comment], SelectionScope(keywords=("Италия",)), thread=True)

    assert result.selected == [post, comment]
    assert result.rejected == []
    assert [(d.status, d.reason) for d in result.decisions] == [
        (STATUS_SELECTED, "thread_matched"),
        (STATUS_SELECTED, "thread_comment_matched"),
    ]


def test_thread_keeps_comment_when_post_matches():
    post = _post("1_1", "Италия в посте")
    comment = _post("1_1:9", "обычный комментарий", author="2", content_type="comment", parent="1_1")

    result = select_for_collection([post, comment], SelectionScope(keywords=("Италия",)), thread=True)

    assert result.selected == [post, comment]
    assert all(decision.status == STATUS_SELECTED for decision in result.decisions)


def test_thread_rejects_the_whole_thread_when_no_member_matches():
    post = _post("1_1", "пост")
    comment = _post("1_1:9", "комментарий", author="2", content_type="comment", parent="1_1")

    result = select_for_collection([post, comment], SelectionScope(keywords=("Италия",)), thread=True)

    assert result.selected == []
    assert result.rejected == [post, comment]
    assert [decision.reason for decision in result.decisions] == ["no_text_match", "no_text_match"]


def test_staged_rows_carry_selection_status_and_comment_parent():
    post = _post("1_1", "Италия")
    comment = _post("1_1:9", "комментарий", author="2", content_type="comment", parent="1_1")
    result = select_for_collection([post, comment], SelectionScope(keywords=("Италия",)), thread=True)
    selection = {item_hash(decision.item): (decision.status, decision.reason) for decision in result.decisions}
    source = SimpleNamespace(id=7, params={}, platform=SimpleNamespace(code="vk"))

    rows = build_staged_rows([post, comment], source, run_id=42, selection=selection)

    assert rows[0]["content_type"] == "post"
    assert rows[0]["selection_status"] == "selected"
    assert rows[1]["content_type"] == "comment"
    assert rows[1]["parent_external_id"] == "1_1"
    assert rows[1]["selection_reason"] == "thread_matched"


# ---------------------------------------------------------------------------
# City layer: declared by a profile, decided after the author and text layers.
# ---------------------------------------------------------------------------


def test_city_prefer_keeps_a_known_mismatch_and_does_not_block_the_unknown():
    """`prefer` never parks an item on the city: a known mismatch is noted,
    an unknown city is kept with a reason that says so."""
    inside = _post("1_1", "пост", city="Киров")
    outside = _post("1_2", "пост", city="Москва")
    unknown = _post("1_3", "пост")

    result = select_for_collection(
        [inside, outside, unknown],
        SelectionScope(),
        city=CityScope(name="Киров"),
    )

    assert result.selected == [inside, outside, unknown]
    assert result.needs_review == []
    assert result.rejected == []
    assert result.city_matched == 1
    assert result.count(CITY_UNKNOWN) == 1
    assert [(decision.status, decision.reason) for decision in result.decisions] == [
        (STATUS_SELECTED, "no_tracked_users"),
        (STATUS_SELECTED, CITY_MISMATCH),
        (STATUS_SELECTED, CITY_UNKNOWN),
    ]


def test_city_require_rejects_a_known_mismatch():
    outside = _post("1_1", "пост", city="Москва")
    unknown = _post("1_2", "пост")

    result = select_for_collection([outside, unknown], SelectionScope(), city=CityScope(name="Киров", mode="require"))

    assert result.selected == []
    assert result.rejected == [outside]
    assert result.needs_review == [unknown]
    assert [decision.reason for decision in result.decisions] == [CITY_MISMATCH, CITY_UNKNOWN]


def test_city_review_still_parks_the_unknown_for_an_operator():
    """`review` keeps its meaning: unknown → на проверку, a known mismatch is kept."""
    outside = _post("1_1", "пост", city="Москва")
    unknown = _post("1_2", "пост")

    result = select_for_collection([outside, unknown], SelectionScope(), city=CityScope(name="Киров", mode="review"))

    assert result.selected == [outside]
    assert result.needs_review == [unknown]
    assert result.rejected == []
    assert [(decision.status, decision.reason) for decision in result.decisions] == [
        (STATUS_SELECTED, CITY_MISMATCH),
        (STATUS_NEEDS_REVIEW, CITY_UNKNOWN),
    ]


def test_city_does_not_reopen_an_item_rejected_by_the_text_layer():
    unmatched = _post("1_1", "Совсем другое")

    result = select_for_collection(
        [unmatched],
        SelectionScope(keywords=("Италия",)),
        city=CityScope(name="Киров"),
    )

    assert result.rejected == [unmatched]
    assert result.needs_review == []
    assert result.decisions[0].reason == "no_text_match"


def test_city_prefer_selects_a_thread_whose_post_city_is_unknown():
    """`prefer` must not park a community thread: the post's unknown city keeps it."""
    post = _post("1_1", "пост без фразы")
    comment = _post("1_1:9", "в комментарии Италия", author="2", content_type="comment", parent="1_1", city="Киров")

    result = select_for_collection(
        [post, comment],
        SelectionScope(keywords=("Италия",)),
        thread=True,
        city=CityScope(name="Киров"),
    )

    # The thread is decided by its post, so the matching commenter cannot make
    # the city count as matched — but in `prefer` an unknown post city only
    # renames the reason, it no longer waits for an operator.
    assert result.selected == [post, comment]
    assert result.needs_review == []
    assert result.reasons.get(CITY_UNKNOWN) == 2
    assert [(decision.status, decision.reason) for decision in result.decisions] == [
        (STATUS_SELECTED, CITY_UNKNOWN),
        (STATUS_SELECTED, CITY_UNKNOWN),
    ]


def test_city_review_parks_a_thread_whose_post_city_is_unknown():
    post = _post("1_1", "пост без фразы")
    comment = _post("1_1:9", "в комментарии Италия", author="2", content_type="comment", parent="1_1", city="Киров")

    result = select_for_collection(
        [post, comment],
        SelectionScope(keywords=("Италия",)),
        thread=True,
        city=CityScope(name="Киров", mode="review"),
    )

    # The post's author is unknown, so in `review` the thread waits for an
    # operator even though the matching commenter declares the task's city.
    assert result.selected == []
    assert result.needs_review == [post, comment]
    assert [decision.reason for decision in result.decisions] == [CITY_UNKNOWN, CITY_UNKNOWN]


def test_city_require_rejects_a_thread_whose_post_is_elsewhere():
    post = _post("1_1", "Италия", city="Москва")
    comment = _post("1_1:9", "Италия тоже", author="2", content_type="comment", parent="1_1")

    result = select_for_collection(
        [post, comment],
        SelectionScope(keywords=("Италия",)),
        thread=True,
        city=CityScope(name="Киров", mode="require"),
    )

    assert result.rejected == [post, comment]
    assert [decision.reason for decision in result.decisions] == [CITY_MISMATCH, CITY_MISMATCH]


def test_city_matching_is_case_and_spacing_insensitive():
    post = _post("1_1", "пост", city="  КИРОВ ")

    result = select_for_collection([post], SelectionScope(), city=CityScope(name="Киров"))

    assert result.selected == [post]
    assert result.city_matched == 1


def test_city_id_matches_across_languages_and_rejects_mismatch():
    from app.services.monitoring.selection import CITY_MATCHED, CITY_MISMATCH, CITY_REQUIRE, CITY_UNKNOWN

    kirov_ru = {
        "external_id": "-1_1",
        "text": "дизайн",
        "author": {"external_id": "-1", "city": "Киров", "city_id": 66},
    }
    murmansk = {
        "external_id": "-2_1",
        "text": "дизайн",
        "author": {"external_id": "-2", "city": "Мурманск", "city_id": 87},
    }
    unknown = {"external_id": "-3_1", "text": "дизайн", "author": {"external_id": "-3"}}

    result = select_for_collection(
        [kirov_ru, murmansk, unknown],
        SelectionScope(),
        city=CityScope(name="Kirov", mode=CITY_REQUIRE, city_id=66),
    )

    assert result.selected == [kirov_ru]
    assert result.rejected == [murmansk]
    assert result.needs_review == [unknown]
    assert result.city_matched == 1
    assert result.count(CITY_MATCHED) == 0  # city_matched is counted apart from pass reasons
    assert result.count(CITY_MISMATCH) == 1
    assert result.count(CITY_UNKNOWN) == 1


def test_collector_city_scope_derives_require_from_discovery_city():
    from types import SimpleNamespace

    from app.services.monitoring.collector import _city_scope
    from app.services.monitoring.selection import CITY_REQUIRE

    context = SimpleNamespace(
        intent=SimpleNamespace(
            city=None,
            discovery=SimpleNamespace(city=SimpleNamespace(name="Kirov", id=66)),
        )
    )
    scope = _city_scope(context)

    assert scope == CityScope(name="Kirov", mode=CITY_REQUIRE, city_id=66)


def test_collector_city_scope_normalizes_non_positive_discovery_city_id():
    from types import SimpleNamespace

    from app.services.monitoring.collector import _city_scope
    from app.services.monitoring.selection import CITY_REQUIRE

    context = SimpleNamespace(
        intent=SimpleNamespace(
            city=None,
            discovery=SimpleNamespace(city=SimpleNamespace(name="Kirov", id=0)),
        )
    )
    assert _city_scope(context) == CityScope(name="Kirov", mode=CITY_REQUIRE, city_id=None)


@pytest.mark.asyncio
async def test_collect_from_source_selected_hashes_excludes_rejected_and_needs_review(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.ai.dedup import item_hash
    from app.services.monitoring.collector import ContentCollector
    from app.services.monitoring.selection import CITY_REQUIRE
    from app.types import PlatformType, SourceType

    kirov_post = {
        "external_id": "-1_1",
        "text": "дизайнер интерьера",
        "date": datetime(2026, 12, 9, tzinfo=timezone.utc),
        "platform": "vk",
        "author": {"platform": "vk", "external_id": "-1", "name": "Киров"},
    }
    murmansk_post = {
        "external_id": "-2_1",
        "text": "дизайнер интерьера",
        "date": datetime(2026, 12, 9, tzinfo=timezone.utc),
        "platform": "vk",
        "author": {"platform": "vk", "external_id": "-2", "name": "Мурманск"},
    }
    unknown_post = {
        "external_id": "-3_1",
        "text": "дизайнер интерьера",
        "date": datetime(2026, 12, 9, tzinfo=timezone.utc),
        "platform": "vk",
        "author": {"platform": "vk", "external_id": "-3", "name": "Без города"},
    }

    async def fake_collect_data(source, content_type="posts"):
        return [kirov_post, murmansk_post, unknown_post]

    async def fake_fetch_profiles(ids):
        return [
            {"platform": "vk", "external_id": "-1", "city": "Киров", "city_id": 66},
            {"platform": "vk", "external_id": "-2", "city": "Мурманск", "city_id": 87},
        ]

    monkeypatch.setattr(
        "app.services.monitoring.collector.get_social_client",
        lambda _platform: SimpleNamespace(collect_data=fake_collect_data),
    )
    monkeypatch.setattr(ContentCollector, "_profile_fetch", lambda self, _ctx, _client: fake_fetch_profiles)
    monkeypatch.setattr(ContentCollector, "_count_new_items", AsyncMock(return_value=3))
    monkeypatch.setattr(ContentCollector, "_stage_items", AsyncMock(return_value=2))
    monkeypatch.setattr("app.services.monitoring.selection_store.record_collection_selection", AsyncMock())
    monkeypatch.setattr("app.models.Source.objects.update_last_checked", AsyncMock())

    source = SimpleNamespace(
        id=3190,
        name="VK Search",
        tenant_id=1,
        platform_id=1,
        source_type=SourceType.SEARCH,
        external_id="search:1:abc",
        params={},
        last_checked=None,
        platform=SimpleNamespace(platform_type=PlatformType.VK, params={}),
    )
    context = SimpleNamespace(
        intent=SimpleNamespace(
            limit=100,
            engagement_types=(),
            city=None,
            discovery=SimpleNamespace(city=SimpleNamespace(name="Kirov", id=66)),
        ),
        summary=lambda: {},
    )

    result = await ContentCollector().collect_from_source(source, analyze=False, run_id=16, collection_context=context)

    assert result["selection"]["city"] == {
        "name": "Kirov",
        "mode": CITY_REQUIRE,
        "matched": 1,
        "unknown": 1,
        "mismatch": 1,
    }
    assert result["selected_hashes"] == [item_hash(kirov_post)]
    assert result["content_hashes"] == [item_hash(kirov_post), item_hash(murmansk_post), item_hash(unknown_post)]


@pytest.mark.asyncio
async def test_read_sources_filters_by_selected_hashes(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.integrations.catalog.task_capabilities import ResourceKind
    from app.integrations.task_resources import ResourceSelection
    from app.services.task_run_social import _read_sources
    from app.types import SourceType

    source = SimpleNamespace(
        id=3190,
        name="VK Search",
        tenant_id=1,
        platform_id=1,
        source_type=SourceType.SEARCH,
        external_id="search:1:abc",
        params={},
        last_checked=None,
        platform=SimpleNamespace(name="vk", platform_type="vk", params={}),
    )
    captured_queries = []

    class FakeSession:
        async def scalar(self, _query):
            return source

        async def scalars(self, query):
            captured_queries.append(query)
            return [SimpleNamespace(id=101, content_hash="h_kirov")]

    monkeypatch.setattr(
        "app.services.monitoring.collector.ContentCollector.collect_from_source",
        AsyncMock(
            return_value={
                "staged": 1,
                "content_hashes": ["h_kirov", "h_murmansk", "h_unknown"],
                "selected_hashes": ["h_kirov"],
            }
        ),
    )

    context = SimpleNamespace(
        tenant_id=1,
        principal_id=2,
        job_id=99,
        effective_at=datetime(2026, 12, 9, 19, tzinfo=timezone.utc),
        plan=SimpleNamespace(social_plan=None),
    )
    step = SimpleNamespace(
        operation="social.collect",
        parameters=None,
        window=None,
        max_items=100,
    )
    resource = SimpleNamespace(selection=ResourceSelection(ResourceKind.SOCIAL_SOURCE, 3190))

    output = await _read_sources(FakeSession(), context, step, {}, (resource,))

    assert output.output == [[3190, 101]]
    compiled_params = list(captured_queries[0].compile().params.values())
    assert ["h_kirov"] in compiled_params
    assert "h_murmansk" not in str(compiled_params)
    assert "h_unknown" not in str(compiled_params)
