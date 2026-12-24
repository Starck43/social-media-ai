"""Dispatcher privacy with real PostgreSQL claims, payer and DB-only notifications."""

import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.permissions import get_current_user, has_permission, permission_scope
from app.core.personal_catalog_context import current_catalog_owner_id
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import AgentTask, Job, Notification, Role, User
from app.services.notifications import service
from app.types import PlatformRoleType
from tests.shared.fixtures.scheduled_payer import claim_scheduled_job, scheduled_payer
from tests.shared.legacy_task_creation import create_legacy_schedule

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy
SECRET = "PRIVATE-CUSTOMER-AND-FAKE-TOKEN"


@pytest.fixture(autouse=True)
async def _billing_and_notifications(workspace, monkeypatch):
    # The dispatcher must never request messenger delivery for these notifications.
    if service.MESSENGER_AVAILABLE:
        monkeypatch.setattr(
            service.messenger_service, "send_notification", AsyncMock(side_effect=AssertionError("No live sends"))
        )
    async with scheduled_payer(workspace, monkeypatch):
        yield


@pytest.fixture
async def arrange_user(workspace):
    """Use the disposable account and verify it has no platform authority."""
    viewer_role = await Role.objects.filter(codename=PlatformRoleType.USER.value).first()
    assert viewer_role is not None, "USER role should exist due to seeding"
    loaded = await User.objects.prefetch_related("role.permissions").get(id=workspace.user.id)
    assert loaded is not None and loaded.is_active
    assert not loaded.is_platform_admin
    assert loaded.role_id == viewer_role.id
    return loaded


@pytest.mark.parametrize("retry", [False, True], ids=["terminal", "retry"])
async def test_exception_logs_and_notification_safe_without_changing_audit(workspace, retry, caplog, arrange_user):
    with tenant_scope(workspace.tenants[0].id):
        # Trusted arrangement only: the handler/dispatcher gets no owner scope.
        with permission_scope(arrange_user, is_owner=True):
            task = await create_legacy_schedule(
                name=f"log-privacy-{uuid4().hex}", cron_expr="0 0 * * *", job_type="learn", payload={}, is_active=False
            )
        assert get_current_user() is None
        assert not has_permission(arrange_user, "agenttask", "create")
        job = await claim_scheduled_job(workspace, task)

    async def fail_without_owner_authority(payload):
        assert get_current_user() is None
        assert not has_permission(None, "agenttask", "create")
        assert current_catalog_owner_id() == workspace.user.id
        raise RuntimeError(SECRET)

    handler = AsyncMock(side_effect=fail_without_owner_authority)
    with caplog.at_level(logging.INFO, logger=dispatcher.logger.name):
        await dispatcher.execute_job(job, handler, allow_retry=retry)
    handler.assert_awaited_once()
    assert get_current_user() is None
    owned_logs = [record for record in caplog.records if record.name == dispatcher.logger.name]
    assert owned_logs
    for record in owned_logs:
        assert SECRET not in record.getMessage() and SECRET not in repr(record.args)
        assert record.exc_info is None and record.exc_text is None
    with tenant_scope(workspace.tenants[0].id):
        stored = await Job.objects.get(id=job.id)
        updated_task = await AgentTask.objects.get(id=task.id)
        notification = await Notification.objects.filter(related_entity_type="task", related_entity_id=task.id).first()
        # This package intentionally does NOT sanitize existing DB audit columns.
        assert stored.error == SECRET
        if retry:
            assert stored.status == "pending" and stored.run_at > job.run_at
            assert notification is None
        else:
            assert stored.status == "failed" and stored.finished_at is not None
            assert updated_task.last_status == "failed" and updated_task.last_error == SECRET
            assert notification is not None and notification.tenant_id == workspace.tenants[0].id
            assert SECRET not in notification.title + notification.message
            assert dispatcher._FAILURE_MESSAGE in notification.message
    if service.MESSENGER_AVAILABLE:
        service.messenger_service.send_notification.assert_not_awaited()
