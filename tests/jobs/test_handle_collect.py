"""Tests for the collect job handler: scenario-conditioned source selection.

Verifies that `handle_collect` correctly applies the task's m2m sources,
tracked-user selection is a filter over the source's own content, and the
the retired excluded_users key has no reader (docs/connectors/COLLECTION.md#task-selection-contract).
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.core.tenant_context import tenant_scope
from app.models import AgentTask, Job, Source, Tenant
from app.types import SourceType
from tests.shared.legacy_web_form import _activate_selected_sources, _replace_task_sources
from tests.shared.platform_catalog import shared_platform


@pytest.fixture
async def platform():
    p = await shared_platform("vk")
    yield p


@pytest.fixture
async def sources(platform):
    # Capability receipts outlive jobs. Own their workspace for the whole test.
    tenant = await Tenant.objects.create(name="Collect fixture", slug=f"collect-{uuid.uuid4().hex}", plan="business")
    try:
        with tenant_scope(tenant.id):
            items = []
            for name in ("alpha", "beta", "skipme"):
                source = await Source.objects.create(
                    platform_id=platform.id,
                    name=name,
                    source_type=SourceType.CHANNEL.name,
                    external_id=name,
                    is_active=True,
                )
                items.append(source)
            yield items
    finally:
        await Tenant.objects.delete_by_id(tenant.id)


async def _run_collect(task):
    from app.jobs.handlers import handle_collect

    now = datetime.now(timezone.utc)
    job = await Job.objects.create(
        job_type="collect",
        agent_task_id=task.id,
        status="running",
        payload={},
        run_at=now,
        started_at=now,
        attempts=1,
    )
    return await handle_collect({"agent_task_id": task.id, "job_id": job.id})


async def test_historical_form_activates_only_selected_sources(sources):
    selected, other = sources[:2]
    for source in (selected, other):
        await Source.objects.update_by_id(source.id, is_active=False)

    await _activate_selected_sources(selected.tenant_id, [selected.id])

    assert (await Source.objects.get(id=selected.id)).is_active
    assert not (await Source.objects.get(id=other.id)).is_active


def _fake_result(content_count=3):
    return {"content_count": content_count, "analyzed": True, "analytics_count": 1}


async def test_handle_collect_uses_m2m_sources(platform, sources, monkeypatch):
    """Sources come from the task's m2m set, not every active source."""
    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload={},
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [sources[0].id], task.tenant_id)

        called = []

        async def fake_collect(
            self,
            source,
            analyze=True,
            content_type="posts",
            force_reanalyze=False,
            run_id=None,
            dry_run=False,
            selection_scope=None,
            task_id=None,
            collection_context=None,
            seen_items=None,
        ):
            called.append(source.id)
            return _fake_result()

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        stats = await _run_collect(task)
        assert called == [sources[0].id]
        assert stats["sources"] == 1
        assert stats["items"] == 3
    finally:
        await AgentTask.objects.delete_by_id(task.id)


async def test_the_collect_notification_separates_received_from_new(platform, sources, monkeypatch):
    """The 'добавлено или обновлено записей' line was never true.

    It printed `items` — the size of the platform's response — under a heading
    that claims rows were written. For a source that re-serves the same wall
    every hour it announced "32 added" on every run while writing nothing.
    """
    from app.jobs.dispatcher import _job_success_message

    job = type("J", (), {"job_type": "collect"})()
    job.result = {
        "sources": 1,
        "collected": 1,
        "empty": 0,
        "error": 0,
        "items": 32,
        "new_items": 0,
        "collected_sources": ["Кигель"],
    }
    msg = _job_success_message(job, job.result)
    assert "добавлено или обновлено" not in msg
    assert "Получено от источников: 32" in msg
    assert "Новых нет" in msg

    job.result["new_items"] = 5
    msg = _job_success_message(job, job.result)
    assert "новых, ранее не виденных: 5" in msg


async def test_the_collect_notification_admits_an_unmeasured_counter(platform, sources, monkeypatch):
    """A missing `new_items` means 'not measured', not '0 new'."""
    from app.jobs.dispatcher import _job_success_message

    job = type("J", (), {"job_type": "collect"})()
    job.result = {"sources": 1, "collected": 1, "items": 12, "collected_sources": ["Кигель"]}
    msg = _job_success_message(job, job.result)
    assert "не подсчитано" in msg
    assert "Новых нет" not in msg


async def test_handle_collect_passes_lane_evidence_per_source(platform, sources, monkeypatch):
    """Comment and candidate evidence reach the per-source report unchanged."""
    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload={},
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [sources[0].id], task.tenant_id)

        comments = {"posts": 1, "fetched": 3, "limit_reached": False, "warnings": [], "errors": 0, "error_codes": []}
        candidates = {"fetched": 4, "stored": 2, "by_lane": {"likes": 4}, "confirm": "manual"}
        profiles = {"city": "Киров", "mode": "prefer", "requested": 2, "resolved": 1, "unknown": 1}

        async def fake_collect(self, source, **kwargs):  # noqa: ARG001 - handler call shape
            return {
                "content_count": 2,
                "new_items": 2,
                "staged": 3,
                "comments": comments,
                "candidates": candidates,
                "profiles": profiles,
            }

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        stats = await _run_collect(task)

        row = stats["per_source"][0]
        assert row["comments"] == comments
        assert row["candidates"] == candidates
        assert row["profiles"] == profiles
    finally:
        await AgentTask.objects.delete_by_id(task.id)


async def test_handle_collect_records_a_per_source_breakdown(platform, sources, monkeypatch):
    """Each source's own yield must survive the run, not just the run total.

    `result["items"]` is a single number for the whole run, so with several
    sources there was no way to tell *which* one produced what — the question a
    source page has to answer. `per_source` keeps the breakdown, and a failing
    source is recorded too (as an error) rather than vanishing from the report.
    """
    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload={},
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [sources[0].id, sources[1].id], task.tenant_id)

        async def fake_collect(
            self,
            source,
            analyze=True,
            content_type="posts",
            force_reanalyze=False,
            run_id=None,
            dry_run=False,
            selection_scope=None,
            task_id=None,
            collection_context=None,
            seen_items=None,
        ):
            if source.id == sources[1].id:
                raise RuntimeError("токен истёк")
            return {"content_count": 7, "analyzed": True, "analytics_count": 2}

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        stats = await _run_collect(task)

        by_id = {row["source_id"]: row for row in stats["per_source"]}
        assert set(by_id) == {sources[0].id, sources[1].id}
        assert by_id[sources[0].id]["items"] == 7
        assert by_id[sources[0].id]["outcome"] == "collected"
        # collect analyses inline, so the stored analysis count is reported here.
        assert by_id[sources[0].id]["analyzed"] == 2
        assert by_id[sources[1].id]["outcome"] == "error"
        # The run-level totals keep working — the breakdown is additive.
        assert stats["items"] == 7
        assert stats["error"] == 1
    finally:
        await AgentTask.objects.delete_by_id(task.id)


async def test_handle_collect_reports_an_empty_source_as_empty(platform, sources, monkeypatch):
    """A source that yielded nothing is still an outcome worth recording."""
    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload={},
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [sources[0].id], task.tenant_id)

        async def fake_collect(
            self,
            source,
            analyze=True,
            content_type="posts",
            force_reanalyze=False,
            run_id=None,
            dry_run=False,
            selection_scope=None,
            task_id=None,
            collection_context=None,
            seen_items=None,
        ):
            return None

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        stats = await _run_collect(task)

        assert stats["empty"] == 1
        assert stats["per_source"][0]["outcome"] == "empty"
        assert stats["per_source"][0]["items"] == 0
    finally:
        await AgentTask.objects.delete_by_id(task.id)


async def test_handle_collect_ignores_the_removed_excluded_users_key(platform, sources, monkeypatch):
    """The retired `excluded_users` key has no reader: every source collects.

    The field was removed from algorithms/forms/CLI together with
    blacklist/whitelist; a leftover payload key must not silently skip sources.
    """
    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload={"excluded_users": ["skipme"]},
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [s.id for s in sources], task.tenant_id)

        called = []

        async def fake_collect(
            self,
            source,
            analyze=True,
            content_type="posts",
            force_reanalyze=False,
            run_id=None,
            dry_run=False,
            selection_scope=None,
            task_id=None,
            collection_context=None,
            seen_items=None,
        ):
            called.append(source.id)
            return _fake_result()

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        stats = await _run_collect(task)
        assert called == [s.id for s in sources]
        assert stats["excluded"] == 0
        assert stats["sources"] == len(sources)
    finally:
        await AgentTask.objects.delete_by_id(task.id)


async def test_handle_collect_passes_task_collection_context(platform, sources, monkeypatch):
    """The parsed intent and provider capabilities reach the collector."""
    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload={
            "collection": {
                "content_types": ["posts", "comments"],
                "engagement_types": ["likes"],
                "comments": {"max_per_post": 5, "total": 40},
                "city": {"name": "Киров", "mode": "prefer"},
            }
        },
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [sources[0].id], task.tenant_id)
        captured = {}

        async def fake_collect(
            self,
            source,
            analyze=True,
            content_type="posts",
            force_reanalyze=False,
            run_id=None,
            dry_run=False,
            selection_scope=None,
            task_id=None,
            collection_context=None,
            seen_items=None,
        ):
            captured["context"] = collection_context
            return _fake_result()

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        stats = await _run_collect(task)

        context = captured["context"]
        assert context.platform == "vk"
        assert context.includes_comments is True
        assert context.engagement_types == ("likes",)
        row = stats["per_source"][0]
        assert row["collection"]["comments"] == {"enabled": True, "max_per_post": 5, "total": 40}
        assert row["collection"]["city"] == {"name": "Киров", "mode": "prefer"}
    finally:
        await AgentTask.objects.delete_by_id(task.id)


@pytest.mark.parametrize("invalid_at", ["admission", "source"])
async def test_handle_collect_rejects_a_malformed_collection_block(platform, sources, monkeypatch, invalid_at):
    """Reject bad intent before discovery and report any later per-source parse failure."""
    from app.services.collection.context import build_collection_context
    from app.services.collection.intent import CollectionIntentError

    invalid = {"collection": {"limit": 0}}
    if invalid_at == "source":
        # Simulate malformed input at the source boundary after valid admission.
        def invalid_context(payload, **kwargs):
            return build_collection_context(invalid, **kwargs)

        monkeypatch.setattr("app.services.collection.context.build_collection_context", invalid_context)

    task = await AgentTask.objects.create(
        name=f"t_{uuid.uuid4().hex[:6]}",
        job_type="collect",
        cron_expr="@once",
        payload=invalid if invalid_at == "admission" else {},
        is_active=True,
    )
    try:
        await _replace_task_sources(task.id, [sources[0].id], task.tenant_id)
        called = []

        async def fake_collect(self, *args, **kwargs):
            called.append(True)

        monkeypatch.setattr("app.services.monitoring.collector.ContentCollector.collect_from_source", fake_collect)

        if invalid_at == "admission":
            with pytest.raises(CollectionIntentError, match="^collection_limit_out_of_range$"):
                await _run_collect(task)
            assert called == []
            return

        stats = await _run_collect(task)

        assert called == []
        assert stats["error"] == 1
        assert stats["per_source"][0]["error_code"] == "collection_intent_invalid"
        assert stats["per_source"][0]["error_hint"] == "collection_limit_out_of_range"
    finally:
        await AgentTask.objects.delete_by_id(task.id)
