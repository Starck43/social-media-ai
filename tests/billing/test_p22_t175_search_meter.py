"""Only the holder sees today's social search pool, independent of LLM credits."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models.tenancy.service_plan import SearchDailyUsage, UserServicePlan
from app.web.account_limits import account_limits
from tests.jobs.test_p22_t166_batches_db import install_policy
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)


@pytest.mark.asyncio
@pytest.mark.tenancy
async def test_holder_search_usage_excludes_other_days_and_unsettled_admissions(workspace, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_DISPATCH_SEAM_ENABLED", False)
    owner = workspace.user.id
    today = datetime.now(timezone.utc).date()
    await install_policy(owner)
    try:
        with workspace.scope():
            assert (await account_limits(owner, details=True))["plan"]["search"]["used"] == 0
            async with async_session_maker() as db, db.begin():
                assert await db.get(SearchDailyUsage, (owner, today)) is None
                for day, count in ((today, 77), (today - timedelta(days=1), 109)):
                    db.add(
                        SearchDailyUsage(
                            holder_id=owner,
                            day=day,
                            usage={"total": {"scanned": count}, "settled": {"total": {"scanned": 62}}},
                        )
                    )
            plan = (await account_limits(owner, details=True))["plan"]
            assert plan["search"] == {
                "used": 62,
                "reserved": 15,
                "limit": 110,
                "reset_at": datetime.combine(today + timedelta(days=1), datetime.min.time(), timezone.utc),
            }
            assert "search" not in (await account_limits(owner, details=False))["plan"]
        with workspace.scope(), permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
            assert "plan" not in await account_limits(workspace.other_user.id, details=True)
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(SearchDailyUsage).where(SearchDailyUsage.holder_id == owner))
            await db.execute(delete(UserServicePlan).where(UserServicePlan.user_id == owner))
