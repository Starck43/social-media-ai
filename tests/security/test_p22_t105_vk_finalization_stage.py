"""Offline surface checks; role and transaction assertions require PostgreSQL."""

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from app.models import Base
from app.models.identity.vk_finalization_stage import SCHEMA, finalized_facts, stage_metadata, witnesses
from app.services.social import vk_finalization_stage as service
from migrations.versions import p22t105_fact_stage as edge


def test_rehearsal_storage_is_not_registered_in_application_metadata():
    assert edge.down_revision == "p22t105_vk_generation"
    assert all(table.schema != SCHEMA for table in Base.metadata.tables.values())
    assert set(stage_metadata.tables.values()) == {witnesses, finalized_facts}
    assert finalized_facts.c.attempt_id.primary_key
    assert finalized_facts.c.generation.unique
    assert finalized_facts.c.membership_basis.computed.persisted
    assert str(finalized_facts.c.membership_basis.computed.sqltext) == "'point_in_time_only'"
    assert "SESSION_USER" in str(witnesses.c.attested_by.server_default.arg)
    assert "SESSION_USER" in str(finalized_facts.c.finalized_by.server_default.arg)
    assert not any("secret" in c.name or "token" in c.name for table in (witnesses, finalized_facts) for c in table.c)


def test_fixture_migration_does_not_provision_roles_or_grants():
    source = Path(edge.__file__).read_text()
    assert "CREATE ROLE" not in source
    assert "GRANT " not in source
    assert "REVOKE ALL ON" in source
    assert "DROP SCHEMA t105_finalization_stage" in source and "CASCADE" not in source


def test_normal_schema_and_transactionless_calls_refuse_before_connect(monkeypatch):
    class NeverConnect:
        def __init__(self, in_transaction):
            self.active = in_transaction

        def in_transaction(self):
            return self.active

        async def connection(self):
            pytest.fail("unqualified fixture call opened a database connection")

    async def rejected(session):
        with pytest.raises(service.FinalizationHeld, match="fixture transaction required"):
            await service.stage_fixture_finalization(session, attempt_id=uuid4(), synthetic_ciphertext="synthetic")

    monkeypatch.setattr(service.settings, "DB_SCHEMA", "normal_schema")
    asyncio.run(rejected(NeverConnect(True)))
    monkeypatch.setattr(service.settings, "DB_SCHEMA", "t12_drill")
    asyncio.run(rejected(NeverConnect(False)))


@pytest.mark.parametrize(
    ("scopes", "expected"),
    [
        (["fixture.scope"], True),
        ([], False),
        (["fixture.scope", "fixture.scope"], False),
        (["other.scope", "fixture.scope"], False),
        ([" fixture.scope"], False),
        ("fixture.scope", False),
    ],
)
def test_required_scope_shape_is_explicit_and_canonical(scopes, expected):
    assert service._normalized(scopes) is expected
