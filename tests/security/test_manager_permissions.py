"""Manager write protection: Phase 5 pins enforcement on three managers.

`ScheduleCommands`, `AgentScenarioManager` and `SourceManager` gate their
user-facing writes with `@require_permission` from `app/core/permissions.py`
(the same predicate the API/console/web use: `User.has_perm_for()`).
A worker holding a matching claim can settle its job without user grants.
Source bookkeeping remains available to the collector.

Reads stay open (tenant scoping already isolates data); bypass and
anonymous denial are verified per manager.
"""

import secrets

import pytest

from app.core.permissions import PermissionDeniedError, permission_scope
from app.core.tenant_context import tenant_scope
from app.models import Role, User
from app.models.managers.agent_scenario_manager import AgentScenarioManager
from app.models.managers.source_manager import SourceManager
from app.types import PlatformRoleType, WorkspaceRoleType
from scripts.migrations.schedule_commands import ScheduleCommands
from scripts.migrations.schedule_links import add_schedule_sources
from tests.shared.legacy_enqueue import enqueue_legacy_job
from tests.shared.legacy_schedules import schedule_rows
from tests.shared.legacy_source_links import LegacySourceLinks
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.legacy_task_deletion import delete_legacy_schedule

TASK_WRITE_METHODS = ("reject_create", "stop", "reject_delete", "reject_bulk_update", "reject_bulk_delete")
SCENARIO_WRITE_METHODS = ("create", "create_scenario", "update_by_id", "update_scenario_activity", "delete_by_id")
SOURCE_WRITE_METHODS = ("create", "create_source", "update_by_id", "delete_by_id")


pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy  # no implicit operator authority in rights tests


async def _role(codename: str) -> Role:
    return await Role.objects.get(codename=PlatformRoleType[codename].value)


async def _user(role: Role) -> User:
    username = f"mgr{secrets.token_hex(4)}"
    return await User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="secret-password-1",
        role_id=role.id,
    )


async def _loaded(user: User) -> User:
    return await User.objects.prefetch_related("role.permissions").get(id=user.id)


async def _viewer() -> User:
    """A workspace member with the VIEWER preset: `source.view` only.

    Workspace rights are the *membership* role's, not the platform badge's
    (`PlatformRoleType` has no VIEWER/MANAGER), so these cases state the preset
    through `permission_scope(member_grants=...)` instead of a platform role.
    """
    return await _loaded(await _user(await _role("USER")))


def _preset(codename: str):
    from app.core.access_catalog import workspace_grants

    return workspace_grants(WorkspaceRoleType(codename).value)


def _member(user: User, codename: str):
    """`permission_scope` with the workspace preset the member's role implies."""
    return permission_scope(user, member_grants=_preset(codename))


async def _workspace() -> int:
    from app.core.config import settings
    from app.models import Tenant

    tenant = await Tenant.objects.get(slug=settings.DEFAULT_TENANT_SLUG)
    assert tenant is not None
    return tenant.id


# --- ScheduleCommands --------------------------------------------------


async def test_task_writes_deny_viewer_allow_admin_and_pass_bypass():

    viewer = await _viewer()
    admin = await _loaded(await _user(await _role("SUPERUSER")))

    with tenant_scope(await _workspace()), _member(viewer, "viewer"):
        with pytest.raises(PermissionDeniedError):
            await ScheduleCommands().reject_create(name="nope", cron_expr="@once", job_type="digest")
        with pytest.raises(PermissionDeniedError):
            await LegacySourceLinks().set_sources(1, [])
        with pytest.raises(PermissionDeniedError):
            await add_schedule_sources(1, [])

    with tenant_scope(await _workspace()), _member(admin, "owner"):
        task = await create_legacy_schedule(name=f"ok-{secrets.token_hex(3)}", cron_expr="@once", job_type="digest")
        assert task.id
        assert await ScheduleCommands().stop(task.id, is_active=False) is not None
        assert await LegacySourceLinks().set_sources(task.id, []) == 0
        assert await add_schedule_sources(task.id, []) == 0
        assert await delete_legacy_schedule(task.id) is True

    # Explicit operator bypass remains; an anonymous tenant write is refused.
    with tenant_scope(bypass=True):
        task = await create_legacy_schedule(name=f"sys-{secrets.token_hex(3)}", cron_expr="@once", job_type="digest")
        assert await delete_legacy_schedule(task.id) is True
    with tenant_scope(await _workspace()), permission_scope(None):
        with pytest.raises(PermissionDeniedError):
            await ScheduleCommands().reject_create(
                name=f"job-{secrets.token_hex(3)}", cron_expr="@once", job_type="digest"
            )
        with pytest.raises(PermissionDeniedError):
            await ScheduleCommands().reject_delete(1)


async def test_worker_can_record_an_outcome_without_user_write_grants(workspace):
    from app.jobs.claim_outcomes import JobClaim, OutcomeAck
    from app.models import Job

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await create_legacy_schedule(name="receipt", cron_expr="@once", job_type="digest")
        pending = await enqueue_legacy_job("digest", agent_task_id=task.id)
        acquired = await Job.objects.claim_job(pending.id)
    with tenant_scope(tenant), _member(workspace.other_user, "viewer"):
        receipt = await Job.objects.mark_failed(
            pending.id, "synthetic", allow_retry=False, claim=JobClaim.capture(acquired)
        )
        assert receipt.acknowledgement == OutcomeAck.FAILED
        recorded = await schedule_rows.get(id=task.id)
        assert (recorded.last_status, recorded.last_error) == ("failed", "synthetic")
        assert recorded.last_run_at is not None


def test_schedule_commands_have_no_polling_operations():
    for name in ("get_due", "get_active", "get_sources_map", "mark_triggered"):
        assert not hasattr(ScheduleCommands, name)


def test_schedule_commands_have_no_admission_operations():
    from tests.shared.legacy_schedules import AgentTask

    for name in ("_admit_task_run", "_admit_locked_task", "_occurrence_payload"):
        assert not hasattr(ScheduleCommands, name)
        assert AgentTask.objects is None


@pytest.mark.parametrize("name", ["set_sources", "_mutate_task_sources"])
def test_schedule_commands_have_no_source_replacement(name):
    from tests.shared.legacy_schedules import AgentTask

    assert not hasattr(ScheduleCommands, name)
    assert AgentTask.objects is None


# --- AgentScenarioManager ----------------------------------------------


async def test_scenario_writes_deny_viewer_allow_admin_and_pass_bypass():
    from app.models import AgentScenario

    viewer = await _viewer()
    admin = await _loaded(await _user(await _role("SUPERUSER")))

    with tenant_scope(await _workspace()), _member(viewer, "viewer"):
        with pytest.raises(PermissionDeniedError):
            await AgentScenario.objects.create(name="nope")
        with pytest.raises(PermissionDeniedError):
            await AgentScenarioManager().create_scenario(name="nope2")
        with pytest.raises(PermissionDeniedError):
            await AgentScenario.objects.update_by_id(1, is_active=False)
        with pytest.raises(PermissionDeniedError):
            await AgentScenarioManager().update_scenario_activity(1, False)
        with pytest.raises(PermissionDeniedError):
            await AgentScenario.objects.delete_by_id(1)

    with tenant_scope(await _workspace()), _member(admin, "owner"):
        row = await AgentScenario.objects.create(name=f"ok-{secrets.token_hex(3)}")
        assert row.id
        assert await AgentScenarioManager().update_scenario_activity(row.id, False) is not None
        assert await AgentScenario.objects.delete_by_id(row.id) is True

    with tenant_scope(bypass=True):
        row = await AgentScenario.objects.create(name=f"sys-{secrets.token_hex(3)}")
        assert await AgentScenario.objects.delete_by_id(row.id) is True
    with tenant_scope(await _workspace()), permission_scope(None):
        with pytest.raises(PermissionDeniedError):
            await AgentScenario.objects.create(name=f"job-{secrets.token_hex(3)}")
        with pytest.raises(PermissionDeniedError):
            await AgentScenario.objects.delete_by_id(1)


async def test_scenario_reads_stay_open():
    from app.models import AgentScenario

    viewer = await _viewer()
    with tenant_scope(await _workspace()), _member(viewer, "viewer"):
        assert isinstance(await AgentScenario.objects.get_active_scenarios(), list)


# --- SourceManager -----------------------------------------------------


async def _platform_id() -> int:
    from app.models import Platform

    platform = await Platform.objects.get(platform_type="telegram")
    assert platform is not None
    return platform.id


async def test_source_writes_deny_viewer_allow_manager_and_pass_bypass():
    from app.models import Source
    from app.types import SourceType

    viewer = await _viewer()
    manager = await _loaded(await _user(await _role("USER")))
    platform_id = await _platform_id()

    with tenant_scope(await _workspace()), _member(viewer, "viewer"):
        with pytest.raises(PermissionDeniedError):
            await Source.objects.create(
                platform_id=platform_id,
                source_type=SourceType.CHANNEL,
                external_id=f"nope-{secrets.token_hex(3)}",
                name="nope",
            )
        with pytest.raises(PermissionDeniedError):
            await SourceManager().create_source(
                platform_id=platform_id, source_type=SourceType.CHANNEL, external_id=f"nope2-{secrets.token_hex(3)}"
            )
        with pytest.raises(PermissionDeniedError):
            await Source.objects.update_by_id(1, is_active=False)
        with pytest.raises(PermissionDeniedError):
            await Source.objects.delete_by_id(1)

    with tenant_scope(await _workspace()), _member(manager, "manager"):
        row = await SourceManager().create_source(
            platform_id=platform_id,
            source_type=SourceType.CHANNEL,
            external_id=f"ext-{secrets.token_hex(4)}",
        )
        assert row.id
        assert await Source.objects.update_by_id(row.id, is_active=False) is not None
        assert await Source.objects.delete_by_id(row.id) is True

    with tenant_scope(bypass=True):
        row = await Source.objects.create(
            platform_id=platform_id,
            source_type=SourceType.CHANNEL,
            external_id=f"sys-{secrets.token_hex(4)}",
            name="sys",
        )
        assert await Source.objects.delete_by_id(row.id) is True


async def test_source_bookkeeping_stays_unchecked():
    """Collector/ingest watermark writes run without a user context."""
    from app.models import Source
    from app.types import SourceType

    viewer = await _viewer()
    tid = await _workspace()
    platform_id = await _platform_id()
    with tenant_scope(bypass=True):
        row = await Source.objects.create(
            platform_id=platform_id,
            source_type=SourceType.CHANNEL,
            external_id=f"wm-{secrets.token_hex(4)}",
            name="wm",
        )
    with tenant_scope(tid), _member(viewer, "viewer"):
        updated = await Source.objects.update_last_checked(row.id)
        assert updated is not None and updated.last_checked is not None
    with tenant_scope(bypass=True):
        assert await Source.objects.delete_by_id(row.id) is True


async def test_source_reads_stay_open():
    from app.models import Source

    viewer = await _viewer()
    with tenant_scope(await _workspace()), _member(viewer, "viewer"):
        assert isinstance(await Source.objects.get_active_sources(), list)
        assert isinstance(await Source.objects.get_stats(), dict)


# --- method inventory --------------------------------------------------


def _is_gated(fn) -> bool:
    """True when `fn` is wrapped by `@require_permission` (unwraps functools chain)."""
    seen = fn
    while seen is not None:
        if getattr(seen, "__permission_gate__", False):
            return True
        seen = getattr(seen, "__wrapped__", None)
    return False


def test_gated_method_inventory():
    """Every method in the inventory exists and carries the decorator."""
    assert _is_gated(add_schedule_sources)
    for manager_cls, methods in (
        (ScheduleCommands, TASK_WRITE_METHODS),
        (LegacySourceLinks, ("set_sources",)),
        (AgentScenarioManager, SCENARIO_WRITE_METHODS),
        (SourceManager, SOURCE_WRITE_METHODS),
    ):
        for name in methods:
            fn = getattr(manager_cls, name)
            assert callable(fn), f"{manager_cls.__name__}.{name} is missing"
            assert _is_gated(fn), f"{manager_cls.__name__}.{name} is not gated"


async def test_anonymous_source_writes_are_denied_before_lookup():
    with tenant_scope(await _workspace()), permission_scope(None, is_owner=True):
        with pytest.raises(PermissionDeniedError):
            await SourceManager().create_source(platform_id=1, external_id="anonymous", source_type="channel")
        with pytest.raises(PermissionDeniedError):
            await SourceManager().update_by_id(1, is_active=False)
        with pytest.raises(PermissionDeniedError):
            await SourceManager().delete_by_id(1)
