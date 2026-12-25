"""Only active user schedules occupy slots. No tick, transport, or paid operation."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.agent.toolset.system import system_status
from app.agent.toolset.work_tasks import work_task_schedule
from app.core.database import async_session_maker
from app.core.tenant_context import TenantContextError, tenant_scope
from app.models import Tenant
from app.models.planner import TaskTrigger
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_triggers import task_trigger_service
from app.services.tenancy.limits import check_task_limit, enabled_schedule_count, plan_overage
from app.tasks.bootstrap import ensure_default_tasks
from app.tasks.schedule_commands import ScheduleCommands
from app.web.settings import _plan_usage
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.jobs.test_p22_t12_system_schedules import NOW, _seed
from tests.shared.legacy_delivery import configure_subscription
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import contract_schedules, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _scheduled(source):
    task = await task_service.create(CreateTask(title="Synthetic schedule"))
    ref = await execution_plan_service.publish(task.id, task.version, _vk_collect(source))
    return dict(task_id=task.id, revision=ref.revision, expected_version=ref.task_version, enabled=True)


async def _starter(tenant):
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Tenant).where(Tenant.id == tenant).values(plan="starter"))
        return await db.get(Tenant, tenant)


async def test_activation_serializes_and_pause_returns_capacity(drill, workspace, vk_sources):
    tenant, other = (x.id for x in workspace.tenants)
    with workspace.scope():
        workspace_row = await _starter(tenant)
        await ensure_default_tasks(tenant)
        args = [await _scheduled(vk_sources[0]) for _ in range(4)]
        assert await enabled_schedule_count(tenant) == 0
        with pytest.raises(TenantContextError):
            await enabled_schedule_count(other)
        for values in args[:2]:
            await task_trigger_service.configure(**values)
        contenders = await asyncio.gather(
            *(task_trigger_service.configure(**values) for values in args[2:]), return_exceptions=True
        )
        (winner,) = [result for result in contenders if not isinstance(result, Exception)]
        (rejected,) = [result for result in contenders if isinstance(result, ExecutionPlanError)]
        assert str(rejected) == "workspace_task_limit"
        loser = args[2 + contenders.index(rejected)]
        assert (await work_task_schedule(**loser))["code"] == "workspace_task_limit"
        assert await enabled_schedule_count(tenant) == 3
        assert await check_task_limit(workspace_row)
        assert (await _plan_usage(workspace_row, SimpleNamespace(can=lambda *_: True)))["max_tasks"] == "3/3"
        assert not any("по расписанию" in msg for msg in await plan_overage(tenant, "starter"))
        unchanged = await task_trigger_service.configure(
            task_id=winner.task_id, revision=winner.revision, enabled=True, expected_version=winner.task_version
        )
        assert unchanged == winner
        paused = await task_service.pause(winner.task_id, winner.task_version, "Test release")
        assert await enabled_schedule_count(tenant) == 2
        assert await check_task_limit(workspace_row) is None
        await task_trigger_service.configure(**loser)
        with pytest.raises(ExecutionPlanError, match="workspace_task_limit"):
            await task_service.resume(winner.task_id, paused.version)
        async with async_session_maker() as db:
            assert not await db.scalar(select(TaskTrigger.enabled).where(TaskTrigger.task_id == winner.task_id))
    with workspace.scope(1):
        assert await enabled_schedule_count(other) == 0


async def test_only_enabled_user_rows_and_no_exemption_by_name(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        await _seed(tenant)
        await _seed(tenant, "hourly-collect", is_active=False)
        await _seed(tenant, "daily-analyze", cron_expr="@once")
        assert await enabled_schedule_count(tenant) == 0
        assert (await system_status())["schedules_active"] == 0
        await _seed(tenant, "hourly-learn", payload={"custom": True})
        assert await enabled_schedule_count(tenant) == 1
        async with async_session_maker() as db, db.begin():
            for i in range(3):
                db.add(AgentTask(tenant_id=tenant, name=f"Custom {i}", job_type="collect", cron_expr="0 9 * * *"))
        assert await enabled_schedule_count(tenant) == 4
        assert any("4 задачи по расписанию" in msg for msg in await plan_overage(tenant, "starter"))
        assert not any("по расписанию" in msg for msg in await plan_overage(tenant, "pro"))


async def test_subscription_and_trigger_share_capacity(drill, workspace, vk_sources, monkeypatch):
    # Only the historical fixture exercises the delivery protocol behind the T101 hold.
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    tenant = workspace.tenants[0].id
    with workspace.scope():
        await _starter(tenant)
        plans = [await _scheduled(vk_sources[0]) for _ in range(3)]

        async def digest(period):
            async with async_session_maker() as db, db.begin():
                return await configure_subscription(db, plans[0]["task_id"], period, timezone_name="UTC")

        await digest("day")
        for values in plans[:2]:
            await task_trigger_service.configure(**values)
        await digest("week")
        assert await enabled_schedule_count(tenant) == 3
        assert (await system_status())["schedules_active"] == 3
        await digest("no")
        await task_trigger_service.configure(**plans[2])
        with pytest.raises(ExecutionPlanError, match="workspace_task_limit"):
            await digest("day")
        assert await enabled_schedule_count(tenant) == 3


async def test_enabled_count_survives_physical_drop(drill, workspace, vk_sources):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        await task_trigger_service.configure(**await _scheduled(vk_sources[0]))
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            assert await enabled_schedule_count(tenant, session=db) == 1
            await point.rollback()
        assert await enabled_schedule_count(tenant) == 1


async def test_account_policy_overrides_workspace_and_missing_policy_denies(drill, workspace, monkeypatch):
    from app.core.config import settings
    from app.models.tenancy.service_plan import ServicePlanPolicy, UserServicePlan
    from app.services.tenancy.limits import require_schedule_capacity
    from app.services.tenancy.service_plan_policy import ServicePlanPolicyError

    tenant = workspace.tenants[0].id
    with workspace.scope(), monkeypatch.context() as patch:
        patch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
        async with async_session_maker() as db:
            with pytest.raises(ServicePlanPolicyError):
                await require_schedule_capacity(db, tenant)
            db.add(
                ServicePlanPolicy(
                    plan_code="starter",
                    policy_version=101,
                    module_grants=["*"],
                    daily_quotas={},
                    resource_limits=Tenant.PLAN_LIMITS["starter"] | {"max_tasks": 0},
                )
            )
            await db.flush()
            db.add(UserServicePlan(user_id=workspace.user.id, plan_code="starter", policy_version=101))
            await db.flush()
            with pytest.raises(ExecutionPlanError, match="workspace_task_limit"):
                await require_schedule_capacity(db, tenant)
            await db.rollback()


async def test_both_morning_brief_writers_refuse_new_slot_at_capacity(drill, workspace, monkeypatch):
    # Only the historical fixture exercises the delivery protocol behind the T101 hold.
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    from app.core.config import settings
    from app.services.social.native_morning_brief import save_settings
    from tests.shared.legacy_delivery import configure_schedule

    tenant = workspace.tenants[0].id
    with workspace.scope():
        await _starter(tenant)
        async with async_session_maker() as db, db.begin():
            for i in range(3):
                db.add(AgentTask(tenant_id=tenant, name=f"Recurring {i}", job_type="collect", cron_expr="0 9 * * *"))
        args = dict(user_id=workspace.user.id, local_time="09:00", timezone_name="Europe/Kirov", days=2)
        monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
        with pytest.raises(ExecutionPlanError, match="workspace_task_limit"):
            await configure_schedule(tenant, **args)
        with pytest.raises(ExecutionPlanError, match="workspace_task_limit"):
            await save_settings(**args, expected_revision=0, enabled=True, inbox_consent=True)
        assert await enabled_schedule_count(tenant) == 3


async def test_schedule_manager_cannot_issue_an_old_keyed_receipt(drill, workspace):
    from app.models import Job
    from tests.shared.legacy_admission import LegacyAdmission

    tenant = workspace.tenants[0].id
    with workspace.scope():
        assert not hasattr(ScheduleCommands, "_admit_task_run")
        key = "synthetic-receipt-101"
        task = await _seed(tenant, cron_expr="@once", is_active=False, launch_key=key)
        with pytest.raises(TypeError, match="launch_request_key"):
            await LegacyAdmission()._admit_task_run(task, now=NOW, launch_request_key=key)
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, task)).launch_job_id is None
            assert await db.scalar(select(Job.id).where(Job.agent_task_id == task)) is None


async def test_historical_receipt_replays_before_capacity_and_survives_job_pruning(drill, workspace):
    from app.models import Job
    from tests.shared.legacy_task_contracts import TaskLaunchError
    from tests.shared.legacy_task_launch import admit_keyed_task_run

    tenant = workspace.tenants[0].id
    with workspace.scope():
        key = "retained-key-101"
        task = await _seed(tenant, cron_expr="@once", is_active=False, launch_key=key)
        first, second = await asyncio.gather(
            *(admit_keyed_task_run(task, now=NOW, launch_request_key=key) for _ in range(2))
        )
        assert {first["status"], second["status"]} == {"enqueued", "replayed"}
        assert first["job"].id == second["job"].id
        original = first["job"].id
        async with async_session_maker() as db, db.begin():
            for _ in range(2):
                db.add(
                    Job(
                        tenant_id=tenant,
                        initiated_by_user_id=workspace.user.id,
                        job_type="planner.events.daily",
                        payload={},
                        status="pending",
                        run_at=NOW,
                    )
                )
        other = await _seed(tenant, "calendar-sync", cron_expr="@once", is_active=False, launch_key="other-key-101")
        with pytest.raises(TaskLaunchError) as error:
            await admit_keyed_task_run(other, now=NOW, launch_request_key="other-key-101")
        assert error.value.code == "actor_task_limit"
        assert (await admit_keyed_task_run(task, now=NOW, launch_request_key=key))["job_id"] == original
        async with async_session_maker() as db, db.begin():
            assert (await db.get(AgentTask, other)).launch_job_id is None
            await db.delete(await db.get(Job, original))
        replay = await admit_keyed_task_run(task, now=NOW, launch_request_key=key)
        assert replay["status"] == "replayed" and replay["job_id"] == original and replay["job"] is None


async def test_once_only_admission_does_not_spend_a_schedule_slot(drill, workspace, vk_sources, monkeypatch):
    from app.core.config import settings
    from tests.shared.legacy_task_launch import launch_social_task

    tenant = workspace.tenants[0].id
    plan = dict(
        goal="Synthetic",
        platforms=["vk"],
        source_scope="selected",
        source_ids=[vk_sources[0]],
        collection={"content_types": ["posts"], "limit": 5},
        trigger={"type": "once"},
    )
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    with workspace.scope():
        await _starter(tenant)
        for _ in range(3):
            await task_trigger_service.configure(**await _scheduled(vk_sources[0]))
        launch = await launch_social_task(plan, request_id="synthetic-slot-101", job_type="collect")
        again = await launch_social_task(plan, request_id="synthetic-slot-101", job_type="collect")
        assert launch["status"] == "queued" and again["status"] == "replayed"
        assert launch["job_id"] == again["job_id"]
        assert await enabled_schedule_count(tenant) == 3


async def test_agent_status_tracks_the_selected_workspace_across_restoration(drill, workspace, vk_sources):
    with workspace.scope():
        trigger = await task_trigger_service.configure(**await _scheduled(vk_sources[0]))
        before = await system_status()
        assert before["schedules_active"] == 1
        assert before["jobs"] == {"pending": 0, "running": 0, "failed": 0}
        assert before["llm_cost_today_usd"] == 0
        async with without_schedules(seal=True):
            assert await system_status() == before
        assert await system_status() == before
        await task_service.pause(trigger.task_id, trigger.task_version, "Status check")
        assert (await system_status())["schedules_active"] == 0


async def test_agent_status_has_no_global_schedule_fallback(drill, workspace, vk_sources):
    with workspace.scope():
        await task_trigger_service.configure(**await _scheduled(vk_sources[0]))
    with workspace.scope(1):
        assert (await system_status())["schedules_active"] == 0
    for bypass in (True, False):
        with tenant_scope(bypass=bypass), pytest.raises(TenantContextError):
            await system_status()


async def test_today_uses_one_visible_trigger_across_restoration(drill, workspace, vk_sources):
    from app.services.workspace.today import TodayProjection, TodayRepository
    from app.services.workspace.today_task_state import read_task_states, update_task_state

    with workspace.scope():
        trigger = await task_trigger_service.configure(**await _scheduled(vk_sources[0]))

    perms = SimpleNamespace(can=lambda model, action: model in {"plannertask", "agenttask"}, can_open_chat=True)
    repo = TodayRepository()
    repo.today_calendar_events = None  # No provider I/O.

    async def plan(index=0):
        with workspace.scope(index):
            today = TodayProjection(
                workspace_id=workspace.tenants[index].id,
                user_id=workspace.user.id,
                perms=perms,
                now=trigger.next_due_at,
                tz="UTC",
                repository=repo,
                actor_states=await read_task_states(workspace.user.id, workspace.tenants[index].id),
            )
            section = await today.build_today_plan_section()
            assert not section.reason
            return section

    before = await plan()
    (item,) = before.items
    assert item["item_key"] == f"plan:task:{workspace.tenants[0].id}:{trigger.task_id}"
    assert item["title"] == "Synthetic schedule"
    assert item["time_label"] == trigger.next_due_at.strftime("%H:%M")
    assert item["chat_url"] == f"/web/chat?conversation=task:{trigger.task_id}"
    assert len(before.meta["agenda"]["today"]) == 1
    async with without_schedules(seal=True):
        assert (await plan()).items == before.items
        assert not (await plan(1)).items
    assert (await plan()).items == before.items
    with workspace.scope():
        await task_service.pause(trigger.task_id, trigger.task_version, "Today check")
    # T141 separates a schedule pause from the user's personal snooze.
    tenant = workspace.tenants[0].id
    paused = await plan()
    assert not paused.items and not any(paused.meta["agenda"].values())
    with workspace.scope():
        assert await enabled_schedule_count(tenant) == 0
        await update_task_state(workspace.user.id, tenant, trigger.task_id, "snooze", minutes=2 * 24 * 60)
    paused = await plan()
    assert not paused.items
    assert [row["id"] for row in paused.meta["agenda"]["snoozed"]] == [trigger.task_id]
    assert paused.meta["agenda"]["snoozed"][0]["actor_state"] == "snoozed"
    assert not any((await plan(1)).meta["agenda"].values())
    async with without_schedules(seal=True):
        assert (await plan()).meta["agenda"] == paused.meta["agenda"]
    with workspace.scope():
        await update_task_state(workspace.user.id, tenant, trigger.task_id, "restore")
        assert await enabled_schedule_count(tenant) == 0
        async with async_session_maker() as db:
            assert not await db.scalar(select(TaskTrigger.enabled).where(TaskTrigger.task_id == trigger.task_id))
    restored = await plan()
    assert not restored.items and not any(restored.meta["agenda"].values())


@pytest.mark.parametrize("operation", ["count", "admission"])
@pytest.mark.parametrize("scope", ["overflow", "numeric_alias", "bypass", "foreign"])
async def test_quota_rejects_invalid_scope_before_sql(drill, workspace, operation, scope):
    from app.services.tenancy.limits import require_schedule_capacity
    from tests.shared.maintenance_storage import observed_sql

    tenant, other = (t.id for t in workspace.tenants)
    async with async_session_maker() as db:
        await db.execute(update(Tenant).where(Tenant.id == tenant).values(plan="business"))
        selected = {"overflow": 2**31, "numeric_alias": float(tenant), "bypass": tenant, "foreign": other}[scope]
        requested = 2**31 if scope == "overflow" else tenant
        with tenant_scope(selected, bypass=scope == "bypass"), observed_sql() as queries:
            with pytest.raises(TenantContextError):
                if operation == "count":
                    await enabled_schedule_count(requested, session=db)
                else:
                    await require_schedule_capacity(db, requested)
            assert queries == []


async def test_owned_source_disqualifies_default_before_first_link(drill, workspace, vk_sources):
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane

    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule = await _seed(tenant, "hourly-collect")
        async with async_session_maker() as db:
            assert await enabled_schedule_count(tenant, session=db) == 0
            point = await db.begin_nested()
            await _lane(db, workspace, vk_sources[0], owner_task_id=schedule)
            assert await enabled_schedule_count(tenant, session=db) == 1
            await point.rollback()
            assert await enabled_schedule_count(tenant, session=db) == 0


async def test_quota_snapshot_does_not_resolve_a_writer(drill, workspace):
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    tenant = workspace.tenants[0].id
    with workspace.scope():
        await _seed(tenant, "hourly-collect")
        async with async_session_maker() as db:
            with observed_schedule_imports(managers=True) as imports, observed_sql() as sql:
                assert await enabled_schedule_count(tenant, session=db) == 0
            (snapshot,) = [query for query in sql if "FROM t12_drill.task_triggers" in query]
            assert all(
                "FROM t12_drill." + table in snapshot
                for table in ("agent_tasks", "digest_subscriptions", "morning_brief_settings")
            )
            assert not [name for name in imports if name.endswith("agent_task_manager")]
