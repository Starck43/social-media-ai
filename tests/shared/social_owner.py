"""Temporary platform role for a freshly registered synthetic test account."""

from contextlib import asynccontextmanager

from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import PlatformRole, User


@asynccontextmanager
async def platform_owner(user):
    assert settings.DB_SCHEMA == "test_schema" and user.email.lower().endswith("@example.com")
    async with async_session_maker() as session, session.begin():
        role = await session.scalar(select(PlatformRole.id).where(PlatformRole.codename == "superuser"))
        result = await session.execute(
            update(User).where(User.id == user.id, User.role.has(codename="user")).values(role_id=role)
        )
        assert result.rowcount == 1
    try:
        yield
    finally:
        async with async_session_maker() as session, session.begin():
            await session.execute(update(User).where(User.id == user.id).values(role_id=user.role_id))
