"""Active platform operator for task command checks in a synthetic workspace."""

import pytest
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.models import PlatformRole, User


@pytest.fixture
async def operator(workspace):
    async with async_session_maker() as db, db.begin():
        role = await db.scalar(select(PlatformRole.id).filter_by(codename="admin"))
        await db.execute(update(User).where(User.id == workspace.other_user.id).values(role_id=role))
    actor = await User.objects.prefetch_related("role").get(id=workspace.other_user.id, is_active=True)
    assert actor.is_platform_admin
    return actor
