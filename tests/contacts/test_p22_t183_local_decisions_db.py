"""Local-only PostgreSQL verification of lock, scope and durable decision semantics."""

import asyncio

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import Contact, ContactMergeJournal
from app.services.contacts.decisions import (
    ContactDecisionUnavailable,
    decide_local_merge,
    list_local_merge_decisions,
    propose_local_merge,
)
from app.services.contacts.manual_create import create_manual_contact
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def pii_keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())


async def _call(world, function, *args, actor=0, space=0, **kwargs):
    with (
        tenant_scope(world.tenants[space].id),
        permission_scope(world.users[actor], member_grants=workspace_grants("owner")),
    ):
        async with async_session_maker.begin() as session:
            return await function(session, *args, **kwargs)


async def _pair(world):
    tenant = world.tenants[0].id
    with tenant_scope(tenant), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        first = await create_manual_contact(workspace_id=tenant, name="Source", email="source@example.invalid")
        second = await create_manual_contact(workspace_id=tenant, name="Survivor", email="survivor@example.invalid")
    return first, second


async def test_merge_decision_is_private_and_approval_is_exactly_once(personal_world):
    world = personal_world
    source, target = await _pair(world)
    review, repeated = await asyncio.gather(
        _call(world, propose_local_merge, source, target),
        _call(world, propose_local_merge, source, target),
    )
    assert review == repeated
    assert [row["id"] for row in await _call(world, list_local_merge_decisions)] == [review]
    assert await _call(world, list_local_merge_decisions, actor=1) == []
    with pytest.raises(ContactDecisionUnavailable):
        await _call(world, decide_local_merge, review, approve=True, actor=1)
    assert await asyncio.gather(
        _call(world, decide_local_merge, review, approve=True),
        _call(world, decide_local_merge, review, approve=True),
    ) == ["approved", "approved"]
    assert await _call(world, list_local_merge_decisions) == []
    async with async_session_maker() as session:
        assert await session.scalar(select(Contact.merged_into_id).where(Contact.id == source)) == target
        assert (
            await session.scalar(
                select(func.count(ContactMergeJournal.id)).where(ContactMergeJournal.source_contact_id == source)
            )
            == 1
        )


async def test_edit_between_proposal_and_approval_prevents_write(personal_world):
    world = personal_world
    source, target = await _pair(world)
    review = await _call(world, propose_local_merge, source, target)
    with tenant_scope(world.tenants[0].id), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        await Contact.objects.update_by_id(source, standing="important")
    assert await _call(world, decide_local_merge, review, approve=True) == "stale"
    async with async_session_maker() as session:
        assert await session.scalar(select(Contact.merged_into_id).where(Contact.id == source)) is None
