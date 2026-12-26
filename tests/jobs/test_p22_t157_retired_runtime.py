"""Source-only guards for T157; the real PostgreSQL matrix is separate."""

from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim
from app.models.managers.job_manager import JobManager
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import SourceGrantSelection
from app.services.social.telegram_runtime_access import _capture_execution
from app.services.task_pipeline import _authorized_task
from app.tasks.schedule_storage import ScheduleRetired


def test_runtime_no_longer_exposes_maintenance_and_pipeline_schedule_aliases():
    assert not hasattr(JobManager, "maintenance_aliases")
    assert not hasattr(JobManager, "pipeline_schedule_state")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["collect", "analyze", "digest"])
async def test_retired_pipeline_preserves_workspace_and_retired_errors(stage):
    stale = SimpleNamespace(id=17, tenant_id=41)
    with tenant_scope(42), pytest.raises(PermissionError, match="pipeline_workspace_mismatch"):
        await _authorized_task(stale, {}, stage=stage)
    with tenant_scope(41), pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
        await _authorized_task(stale, {}, stage=stage)


class ClaimReadOnlySession:
    """Database test double: permits only the expected metadata reads."""

    def __init__(self, selection, claim):
        self.calls = []
        self.selection = selection
        self.claim = claim

    async def execute(self, statement):
        sql = str(statement)
        assert "agent_tasks" not in sql and "task_billing_payers" not in sql
        if sql.startswith("SELECT") and ".jobs " in sql:
            assert "agent_task_id" in sql and "tenant_id" in sql and "attempts" in sql
            self.calls.append("job")
            payload = {
                "source_ids": [self.selection.source_id],
                "_telegram_source_grants": {
                    str(self.selection.source_id): {**asdict(self.selection), "authorization_id": 15}
                },
            }
            return SimpleNamespace(
                one_or_none=lambda: SimpleNamespace(
                    payload=payload, task_run_id=None, initiated_by_user_id=self.claim.initiated_by_user_id
                )
            )
        if sql.startswith("SELECT") and ".tenants " in sql:
            self.calls.append("tenant")
            return SimpleNamespace(scalar_one_or_none=lambda: self.claim.tenant_id)
        if sql.startswith("SELECT") and ".workspace_roles " in sql:
            self.calls.append("rights")
            return SimpleNamespace(scalar_one_or_none=lambda: "owner")
        raise AssertionError(f"Unexpected query: {sql}")


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_task_id", [None, 17])
async def test_historical_telegram_claim_cannot_inherit_taskless_collection_authority(agent_task_id):
    selection = SourceGrantSelection(1, 41, 2, "synthetic", 3, 4, 5)
    claim = JobClaim(6, 41, "collect", agent_task_id, 1, datetime.now(timezone.utc), initiated_by_user_id=3)
    db = ClaimReadOnlySession(selection, claim)
    with tenant_scope(41):
        if agent_task_id is not None:
            with pytest.raises(AuthorizationUnavailable):
                await _capture_execution(db, selection, claim)
            assert db.calls == ["job", "tenant", "tenant", "job"]
        else:
            pin = await _capture_execution(db, selection, claim)
            assert pin.claim is claim and pin.actor_id == 3 and pin.authorization_id == 15
            assert db.calls == ["job", "tenant", "tenant", "job", "rights"]
