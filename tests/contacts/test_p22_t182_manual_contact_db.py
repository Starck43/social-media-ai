"""Exact PostgreSQL checks for manual contact atomicity and tenant-private conflict handling."""

import asyncio

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import Contact, ContactIdentity
from app.services.contacts.manual_create import ManualContactConflict, create_manual_contact
from app.services.contacts.workspace import contact_detail
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def pii_keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())


async def _write(world, *, actor=0, index=0, requested_workspace=None, **fields):
    workspace = world.tenants[index].id
    with tenant_scope(workspace), permission_scope(world.users[actor], member_grants=workspace_grants("owner")):
        return await create_manual_contact(workspace_id=requested_workspace or workspace, **fields)


async def _contacts(workspace):
    async with async_session_maker() as session:
        return list(await session.scalars(select(Contact.id).where(Contact.tenant_id == workspace)))


async def test_two_owners_same_normalized_identifier_only_one_full_write(personal_world):
    world = personal_world
    results = await asyncio.gather(
        _write(world, actor=0, name="First", email="Same@Example.invalid", phone="+79991111111"),
        _write(world, actor=1, name="Second", email="same@example.invalid", phone="+79992222222"),
        return_exceptions=True,
    )
    assert sum(isinstance(x, ManualContactConflict) for x in results) == 1
    contact_id = next(x for x in results if type(x) is int)
    workspace = world.tenants[0].id
    assert await _contacts(workspace) == [contact_id]
    async with async_session_maker() as session:
        identifiers = list(
            await session.scalars(select(ContactIdentity).where(ContactIdentity.tenant_id == workspace))
        )
        assert {i.kind for i in identifiers} == {"email", "phone"}
        assert all(i.contact_id == contact_id and i.connection_id is None and not i.verified for i in identifiers)
        raw = await session.scalar(
            text(f"SELECT value_encrypted FROM {settings.DB_SCHEMA}.contact_identities WHERE id = :id"),
            {"id": identifiers[0].id},
        )
        assert raw != identifiers[0].value_encrypted
    with tenant_scope(workspace), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        assert (await contact_detail(contact_id))["consents"] == []


async def test_collision_in_second_field_rolls_back_entire_form(personal_world):
    world = personal_world
    workspace = world.tenants[0].id
    original = await _write(world, name="Existing", phone="+79993333333")
    with pytest.raises(ManualContactConflict):
        await _write(world, name="No rows", email="free@example.invalid", phone="8 (999) 333-33-33")
    assert await _contacts(workspace) == [original]
    with tenant_scope(workspace), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        assert await Contact.objects.lookup("email", "free@example.invalid") == []
    # Same unbound identifier is permitted in an independently authorized workspace.
    other = await _write(world, index=1, actor=2, name="Other space", phone="+79993333333")
    assert await _contacts(world.tenants[1].id) == [other]


async def test_fresh_role_and_workspace_binding_are_required(personal_world):
    world = personal_world
    with pytest.raises(PermissionError):
        await _write(world, actor=0, index=1, name="Manager cannot create")
    with pytest.raises(PermissionError):
        await _write(world, requested_workspace=world.tenants[1].id, name="Stale workspace")
    assert await _contacts(world.tenants[0].id) == []
    assert await _contacts(world.tenants[1].id) == []
