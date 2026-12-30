"""Inspect retained canonical VK SEARCH identities after actual history compaction."""

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.pii import decrypt_pii, encrypt_pii
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resources import ResolutionIssue, ResourceSelection, resolve_task_resource
from app.models import CollectedItem, Job, Platform, SocialSource
from app.models.planner import TaskEffectReceipt, TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.collection.source_deletion import shared_result_sources
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social.vk_access import VKSelection
from app.services.task_run_triggers import task_trigger_service
from app.types import PlatformType, SourceType

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

D0 = datetime(2035, 1, 3, 9, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def _isolated_history_target():
    if not (socket := os.environ.get("T105_HISTORY_SOCKET")):
        pytest.skip("dedicated T105 history drill not requested")
    url = make_url(settings.POSTGRES_URL)
    assert url.host is None and url.database == "t105_history" and url.query.get("host") == socket
    assert settings.DB_SCHEMA == "test_schema"
    async with async_session_maker() as db:
        assert await db.scalar(
            text(
                """
            SELECT current_database() = 't105_history' AND inet_server_addr() IS NULL
              AND current_setting('listen_addresses') = ''
              AND current_setting('cluster_name') = 't105_private_history'
              AND (SELECT version_num FROM test_schema.alembic_version) = '0005'
        """
            )
        )


async def _history(db, key, actor, *, status):
    db.add(TaskPlanRevision(**key, scheduled_principal_id=actor, definition_encrypted="inert"))
    await db.flush()
    trigger = TaskTrigger(**key, principal_id=actor, cron_expression="0 9 * * *", timezone_name="UTC", enabled=False)
    db.add(trigger)
    await db.flush()
    run = TaskRun(
        **key,
        principal_id=actor,
        payer_user_id=actor,
        trigger_id=trigger.id,
        occurrence_at=D0,
        effective_at=D0,
        status=status,
        fingerprint="a" * 64,
        admitted_inputs_encrypted="inert",
        checkpoint_encrypted=encrypt_pii('{"collect":{"count":1}}'),
        result={"count": 1},
    )
    db.add(run)
    await db.flush()
    job = Job(
        tenant_id=key["tenant_id"],
        task_run_id=run.id,
        initiated_by_user_id=actor,
        job_type="task.execute",
        status="done",
        run_at=D0,
        payload={"synthetic": True},
        result={"count": 1},
    )
    db.add(job)
    await db.flush()
    run.job_id = job.id
    # Force ordinary compaction with later manual runs that consume no schedule slot.
    for number in range(settings.TASK_RUN_HISTORY_LIMIT):
        db.add(
            TaskRun(
                **key,
                manual_actor_id=actor,
                request_key=f"later-{key['task_id']}-{number}",
                fingerprint="b" * 64,
                status="done",
                effective_at=D0,
                admitted_inputs_encrypted="inert",
            )
        )
    return trigger.id, run.id, job.id


@pytest.mark.parametrize("status", ["done", "unknown"])
async def test_private_search_compaction_preserves_exact_lineage_without_authority(workspace, status):
    tenant, actor = workspace.tenants[0].id, workspace.user.id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Private SEARCH history"))
        control = await task_service.create(CreateTask(title="Unrelated history"))
        key = dict(tenant_id=tenant, task_id=task.id, revision=1)
        async with async_session_maker() as db, db.begin():
            _, other_run, other_job = await _history(db, {**key, "task_id": control.id}, actor, status="done")
            trigger_id, run_id, job_id = await _history(db, key, actor, status=status)
            assert run_id != job_id
            platform = await db.scalar(select(Platform.id).filter_by(platform_type=PlatformType.VK))
            fields = dict(
                tenant_id=tenant,
                platform_id=platform,
                source_type=SourceType.SEARCH,
                name="Same phrase",
                params={"query": "same synthetic query"},
                owner_user_id=actor,
            )
            private = SocialSource(
                **fields, external_id="original", lane_private=True, owner_card_id=task.id, is_active=False
            )
            shared = SocialSource(**fields, external_id="lookalike", is_active=True)
            db.add_all([private, shared])
            await db.flush()
            db.add(TaskPlanBinding(**key, name="vk", kind="social_source", source_id=private.id))
            # task_run_social passes the producer Job ID to the collector.
            item = CollectedItem(tenant_id=tenant, source_id=private.id, run_id=job_id, content_hash="c" * 64)
            db.add(item)
            await db.flush()
            original, lookalike, item_id = private.id, shared.id, item.id

        # Both ordinary scheduler passes run compaction. D0 is a review position,
        # never an instruction to requeue the occurrence or reconstruct D1.
        with permission_scope(None):
            for now in (D0, D0 + timedelta(days=1)):
                assert await task_trigger_service.tick(tenant, now) == {"due": 0, "enqueued": 0, "failed": 0}

        async with async_session_maker() as db, db.begin():
            assert (await db.get(TaskRun, other_run)).result == {"history_expired": True}
            assert (await db.get(Job, other_job)).payload == {}
            run = await db.get(TaskRun, run_id)
            job = await db.get(Job, job_id)
            assert (run.status, run.trigger_id, run.occurrence_at, run.job_id) == (status, trigger_id, D0, job_id)
            assert (run.tenant_id, run.task_id, run.revision, run.principal_id, run.payer_user_id) == (
                tenant,
                task.id,
                1,
                actor,
                actor,
            )
            assert (job.tenant_id, job.task_run_id, job.status, job.initiated_by_user_id) == (
                tenant,
                run_id,
                "done",
                actor,
            )
            if status == "done":
                assert (run.admitted_inputs_encrypted, run.checkpoint_encrypted, run.result) == (
                    "",
                    None,
                    {"history_expired": True},
                )
                assert (job.payload, job.result) == ({}, None)
            else:
                assert run.admitted_inputs_encrypted == "inert"
                assert decrypt_pii(run.checkpoint_encrypted) == '{"collect":{"count":1}}'
                assert (job.payload, job.result) == ({"synthetic": True}, {"count": 1})
            assert list(await db.scalars(select(TaskRun.id).filter_by(tenant_id=tenant, trigger_id=trigger_id))) == [
                run_id
            ]
            assert list(await db.scalars(select(Job.id).filter_by(tenant_id=tenant, task_run_id=run_id))) == [job_id]
            trigger = await db.get(TaskTrigger, trigger_id)
            assert not trigger.enabled and trigger.next_due_at is None
            assert (await db.get(TaskPlanBinding, {**key, "name": "vk"})).source_id == original
            retained = await db.get(CollectedItem, item_id)
            assert (retained.tenant_id, retained.source_id, retained.run_id) == (tenant, original, job_id)
            source = await db.get(SocialSource, original)
            assert source.lane_private and not source.is_active
            assert (source.owner_card_id, source.owner_user_id) == (task.id, actor)
            assert await db.scalar(select(TaskEffectReceipt.id).filter_by(tenant_id=tenant, run_id=run_id)) is None
            assert await shared_result_sources(db, tenant, {original, lookalike}, {task.id}) == {original}
            assert list(
                await db.scalars(select(SocialSource.id).where(SocialSource.available_for_task_binding(tenant)))
            ) == [lookalike]
            issue = await resolve_task_resource(
                db,
                tenant_id=tenant,
                actor_id=actor,
                capability_id="vk.posts.search",
                direction=Direction.READ,
                selection=ResourceSelection(ResourceKind.SOCIAL_SOURCE, original, vk_access=VKSelection("user", 99)),
                canonical_vk=True,
            )
            assert issue == ResolutionIssue.UNAVAILABLE
