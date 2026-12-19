"""Exercise bounded native dry-run receipts on the actual local queue."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.agent.toolset.work_tasks import work_task_results, work_task_runs
from app.api.v2 import tasks as api_tasks
from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaimLostError
from app.jobs.dispatcher import _execute_claimed
from app.models import BotAction, CollectedItem, Job, LLMAttempt, LLMOutcomeEvent, Source, TenantUser
from app.models.identity.user_credential import UserCredential
from app.models.llm.llm_dispatch_receipt import LLMDispatchReceipt
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_effect_preview import MAX_EFFECT_PREVIEW_TEXT
from app.web.task_progress import canonical_run_progress
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

FILTER = {"keywords": ["ремонт", "проект"], "mode": "all", "rate_limit_per_hour": 2, "cooldown_seconds": 60}
TEXT_WITH_MATCH = "Ремонт: проект. Synthetic content not in any receipt."


def _raw(source_id, *, preview=True):
    raw = {
        "dry_run": True,
        "bindings": [
            {
                "name": "cached",
                "capability": "vk.posts.read",
                "resource_id": source_id,
                "vk_access": {"mode": "api"},
            }
        ],
        "steps": [{"name": "review", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
    }
    if preview:
        raw["effect_preview"] = FILTER
    return json.dumps(raw)


@pytest.fixture
def no_remote(monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    forbid = AsyncMock(side_effect=AssertionError("a local preview must never collect from a provider"))
    monkeypatch.setattr(ContentCollector, "collect_from_source", forbid)
    yield
    forbid.assert_not_called()


async def _capture_cache(tenant_ids):
    async with async_session_maker() as session:
        return (
            await session.execute(
                select(
                    CollectedItem.tenant_id,
                    CollectedItem.source_id,
                    CollectedItem.content_hash,
                    CollectedItem.text,
                    CollectedItem.analyze_attempts,
                )
                .where(CollectedItem.tenant_id.in_(tenant_ids))
                .order_by(CollectedItem.id)
            )
        ).all()


async def _seed_cache(workspace, vk_sources):
    ids = [tenant.id for tenant in workspace.tenants]
    contents = ((ids[0], vk_sources[0], TEXT_WITH_MATCH), (ids[0], vk_sources[0], "Ремонт без второго слова"))
    contents += ((ids[1], vk_sources[1], "Ремонт и проект другого пространства"),)
    async with async_session_maker() as session, session.begin():
        for tenant, source, value in contents:
            session.add(
                CollectedItem(
                    tenant_id=tenant,
                    source_id=source,
                    content_hash=sha256(value.encode()).hexdigest(),
                    platform="vk",
                    text=value,
                )
            )
    return await _capture_cache(ids)


async def _publish(workspace, source_id, *, preview=True):
    require_isolated_schema()
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic T99 effect preview"))
        if preview:
            draft = await execution_plan_service.preview(task.id, _raw(source_id))
            assert draft["runnable"] is True
        ref = await execution_plan_service.publish(
            task.id, task.version, _raw(source_id, preview=preview), require_runnable=True
        )
        receipt = await task_run_service.admit_manual(
            task.id, expected_revision=ref.revision, request_key="t99-preview"
        )
    return task, ref, receipt


async def _assert_no_effects(tenant_id):
    async with async_session_maker() as session:
        for ledger in (BotAction, LLMAttempt, LLMDispatchReceipt, LLMOutcomeEvent):
            assert (
                await session.scalar(select(func.count()).select_from(ledger).where(ledger.tenant_id == tenant_id)) == 0
            )


async def test_claimed_preview_is_once_scoped_and_never_charged(workspace, vk_sources, no_remote, monkeypatch):
    from app.integrations import task_resources
    from app.services.social import vk_connections

    checked = []
    canonical = task_resources.check_canonical_read_access
    renew = AsyncMock(side_effect=AssertionError("neither a preview nor a passive read may refresh"))
    guarded = (True, False)  # ContextVar disables renewal; normal live-metadata checks still apply.
    passive = (False, True)  # Stored-result readers independently disable renewal with allow_expired.

    async def observe(*args, **kwargs):
        checked.append((vk_connections._read_only.get(), kwargs.get("allow_expired", False)))
        return await canonical(*args, **kwargs)

    monkeypatch.setattr(task_resources, "check_canonical_read_access", observe)
    monkeypatch.setattr(vk_connections, "_renew_if_expiring", renew)
    before = await _seed_cache(workspace, vk_sources)
    task, ref, receipt = await _publish(workspace, vk_sources[0])
    assert checked == [guarded] * 3, ("draft/publish/admit", checked)

    contenders = await asyncio.gather(JobManager.claim_job(receipt.job_id), JobManager.claim_job(receipt.job_id))
    jobs = [job for job in contenders if job is not None]
    assert len(jobs) == 1
    outcome = await _execute_claimed(jobs[0])
    assert outcome["status"] == "done"
    assert checked == [guarded] * 4, ("after claimed worker", checked)
    with workspace.scope():
        visible = await task_run_service.get_receipt(receipt.run_id)
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="t99-preview")
    assert replay.replayed and replay.run_id == receipt.run_id and replay.job_id == receipt.job_id
    with workspace.scope(1), pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
        await task_run_service.get_receipt(receipt.run_id)

    expected = {
        "status": "previewed",
        "effect_preview": {
            "scanned": 2,
            "matched": 1,
            "rate_limit_per_hour": 2,
            "cooldown_seconds": 60,
            "guard_state": "not_reserved",
        },
    }
    public = {"coverage": "complete", "steps": {"review": {"status": "previewed"}}}
    assert visible.result == public and replay.result == public
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        job = await session.get(Job, receipt.job_id)
        assert run.result == {"coverage": "complete", "steps": {"review": expected}}
        assert run.payer_user_id is None and run.checkpoint_encrypted is None
        assert job.job_type == "task.execute" and job.agent_task_id is None
        assert "Synthetic content" not in json.dumps(job.result)
        web = canonical_run_progress(run, job)
        assert web["phases"][0]["processed"] is None
        assert "effect_preview" not in json.dumps(web, default=str)
    with workspace.scope():
        api = await api_tasks.list_runs(task.id, limit=50, before_id=None)
        api_serialized = api_tasks.RunReceiptPage.model_validate(api, from_attributes=True).model_dump(mode="json")
        agent = await work_task_runs(task.id, limit=50, before_id=None)
        assert checked == [guarded] * 4, ("after get/list/replay receipts and Web progress", checked)
        # Each passive read authorizes the plan binding and admitted artifact
        # resource, then the admitted coverage resource, even if both are empty.
        api_results = await api_tasks.run_results(receipt.run_id)
        assert checked == [guarded] * 4 + [passive] * 3, ("after API results", checked)
        agent_results = await work_task_results(receipt.run_id)
        assert checked == [guarded] * 4 + [passive] * 6, ("after agent results", checked)
    assert api_serialized["items"][0]["result"] == agent["items"][0]["result"] == public
    assert api_results == agent_results == {"run_id": receipt.run_id, "items": [], "sources": []}
    for surface in (api_serialized, agent, web, api_results, agent_results):
        payload = json.dumps(surface, default=str)
        for private in ("effect_preview", "matched", "scanned", "cooldown_seconds", "source_id", "Synthetic content"):
            assert private not in payload
    assert await _capture_cache([tenant.id for tenant in workspace.tenants]) == before
    await _assert_no_effects(workspace.tenants[0].id)
    renew.assert_not_called()
    print("T99 preview authority trace: guarded=4 api_passive=3 agent_passive=3 refresh=0")


async def test_cancelled_claim_never_records_preview(workspace, vk_sources, no_remote):
    task, _, receipt = await _publish(workspace, vk_sources[0])
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    with workspace.scope():
        cancelled = await task_run_service.cancel_run(task.id, receipt.run_id)
    assert cancelled.status == "cancelled"
    with pytest.raises(JobClaimLostError):
        await _execute_claimed(job)
    with workspace.scope():
        final = await task_run_service.get_receipt(receipt.run_id)
    assert final.status == "cancelled" and final.result == {"code": "task_cancelled"}
    await _assert_no_effects(workspace.tenants[0].id)


async def test_preview_rechecks_current_membership_after_admission(workspace, vk_sources, no_remote):
    _, _, receipt = await _publish(workspace, vk_sources[0])
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        member = await session.scalar(
            select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
        )
        member.is_active = False
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run.status == "failed"
        assert run.result.get("code") == "task_authorization_lost"
        assert not run.result.get("steps") and run.checkpoint_encrypted is None
    await _assert_no_effects(tenant_id)


async def test_master_off_refuses_new_preview_and_keeps_ordinary_dry_run(workspace, vk_sources, no_remote, monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", False)
    require_isolated_schema()
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic OFF preview"))
        from app.integrations import task_resources

        forbidden = AsyncMock(side_effect=AssertionError("OFF must stop before credential resolution"))
        with monkeypatch.context() as observed:
            observed.setattr(task_resources, "check_canonical_read_access", forbidden)
            with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
                await execution_plan_service.preview(task.id, _raw(vk_sources[0]))
            with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
                await execution_plan_service.publish(task.id, task.version, _raw(vk_sources[0]))
        forbidden.assert_not_called()
        assert await execution_plan_service.get_reference(task.id) is None
    _, _, ordinary = await _publish(workspace, vk_sources[0], preview=False)
    job = await JobManager.claim_job(ordinary.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "done"
    with workspace.scope():
        durable = await task_run_service.get_receipt(ordinary.run_id)
    assert durable.result == {"coverage": "complete", "steps": {"review": {"status": "previewed"}}}
    await _assert_no_effects(workspace.tenants[0].id)


async def test_oversize_cache_refuses_preview_without_reporting_match(workspace, vk_sources, no_remote):
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        session.add(
            CollectedItem(
                tenant_id=tenant_id,
                source_id=vk_sources[0],
                content_hash="a" * 64,
                platform="vk",
                text=("x" * MAX_EFFECT_PREVIEW_TEXT) + "ремонт и проект",
            )
        )
    _, _, receipt = await _publish(workspace, vk_sources[0])
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run.result["code"] == "task_step_unavailable" and not run.result.get("steps")
        assert run.checkpoint_encrypted is None
    await _assert_no_effects(tenant_id)


async def test_preview_rejects_expired_personal_pin_without_resolution_or_vault_change(
    workspace, vk_sources, no_remote, monkeypatch
):
    from app.integrations import task_resources
    from app.services.social import vk_connections

    require_isolated_schema()
    expiry = datetime.now(timezone.utc) - timedelta(hours=2)
    meta = {"refresh_available": True, "scope": "wall"}
    async with async_session_maker() as session, session.begin():
        credential = UserCredential(
            user_id=workspace.user.id,
            platform="vk",
            kind="user_token",
            secret_encrypted="inert-synthetic-sealed",
            refresh_secret_encrypted="inert-synthetic-refresh-sealed",
            expires_at=expiry,
            meta=meta,
        )
        session.add(credential)
        await session.flush()
        credential_id = credential.id

    inspect = AsyncMock(side_effect=AssertionError("unsupported personal preview must not resolve credentials"))
    renew = AsyncMock(side_effect=AssertionError("unsupported personal preview must not refresh"))
    monkeypatch.setattr(task_resources, "check_canonical_read_access", inspect)
    monkeypatch.setattr(vk_connections, "_renew_if_expiring", renew)
    raw = json.loads(_raw(vk_sources[0]))
    raw["bindings"][0]["vk_access"] = {"mode": "user", "credential_id": credential_id}
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Unsupported personal preview"))
        for command in (
            lambda: execution_plan_service.preview(task.id, json.dumps(raw)),
            lambda: execution_plan_service.publish(task.id, task.version, json.dumps(raw)),
        ):
            with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
                await command()
        assert await execution_plan_service.get_reference(task.id) is None

    inspect.assert_not_called()
    renew.assert_not_called()
    async with async_session_maker() as session:
        row = await session.get(UserCredential, credential_id)
        assert row.is_active and row.expires_at == expiry and row.meta == meta
        assert row.secret_encrypted == "inert-synthetic-sealed"
        assert row.refresh_secret_encrypted == "inert-synthetic-refresh-sealed"


@pytest.mark.parametrize("during_writer", [False, True], ids=["disabled", "busy"])
async def test_preview_refuses_a_disabled_or_contended_source(workspace, vk_sources, no_remote, during_writer):
    _, _, receipt = await _publish(workspace, vk_sources[0])
    if during_writer:
        async with async_session_maker() as session, session.begin():
            with workspace.scope():
                disabled = await Source.objects.update_by_id(vk_sources[0], is_active=False, session=session)
                assert not disabled.is_active
            job = await JobManager.claim_job(receipt.job_id)
            assert job is not None
            # Use the ordinary lifecycle transaction, not a manufactured old
            # lock cycle. The source proof must stop instead of waiting.
            outcome = await asyncio.wait_for(_execute_claimed(job), timeout=15)
    else:
        with workspace.scope():
            disabled = await Source.objects.update_by_id(vk_sources[0], is_active=False)
            assert not disabled.is_active
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        outcome = await _execute_claimed(job)
    assert outcome["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run.result["code"] == "resource_unavailable" and not run.result.get("steps")
        assert run.checkpoint_encrypted is None
    await _assert_no_effects(workspace.tenants[0].id)


async def test_card_rechecks_run_source_and_shows_only_preview_totals(workspace, vk_sources, no_remote, monkeypatch):
    from app.services.social import vk_connections
    from app.services.workspace.task_hub import run_history
    from app.web.deps import templates

    renew = AsyncMock(side_effect=AssertionError("Card reads must not refresh credentials"))
    monkeypatch.setattr(vk_connections, "_renew_if_expiring", renew)
    await _seed_cache(workspace, vk_sources)
    task, _, receipt = await _publish(workspace, vk_sources[0])
    job = await JobManager.claim_job(receipt.job_id)
    assert (await _execute_claimed(job))["status"] == "done"

    async def card():
        with workspace.scope():
            rows = await run_history(task.id)
            return templates.get_template("web/_task_run_history.html").render(receipts=rows, task_id=task.id)

    html = await card()
    assert "Подошло 1 из 2" in html and "Лимит в час — 2" in html and "Интервал — 60 с" in html
    assert "Лимит не расходуется" in html
    assert all(
        private not in html for private in ("ремонт", "проект", "Synthetic content", "source_id", "effect_preview")
    )
    with monkeypatch.context() as off:
        off.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", False)
        assert "Подошло" not in await card()
    async with async_session_maker() as s, s.begin():
        source = await s.get(Source, vk_sources[0], with_for_update=True)
        assert "Подошло" not in await card()
        source.is_active = False
    after = await card()
    assert "Подошло" not in after and "Лимит в час" not in after
    renew.assert_not_called()
    await _assert_no_effects(workspace.tenants[0].id)
