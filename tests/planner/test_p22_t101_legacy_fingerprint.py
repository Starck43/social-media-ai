"""Read v1 receipts whose bindings were fixed before the reader left the migration service."""

import json
from datetime import date, datetime
from enum import Enum
from hashlib import sha256

import pytest

from app.core.permissions import permission_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import User
from app.models.planner import LegacyTaskId, Task
from app.services import task_results
from app.services.planner import legacy_migration

__source_only__ = True


def test_stored_fingerprint_preserves_v1_json_bytes():
    class Kind(Enum):
        COLLECT = "collect"

    value = {
        "title": "Ёж🦔",
        "items": [Kind.COLLECT, date(2026, 1, 2), None, True, 3],
        "at": datetime.fromisoformat("2026-01-01T15:34:56.123456+03:00"),
    }
    encoded = (
        rb'{"at":"2026-01-01T12:34:56.123456+00:00","items":["collect","2026-01-02",null,true,3],'
        rb'"title":"\u0401\u0436\ud83e\udd94"}'
    )
    assert legacy_migration.fingerprint(value) == sha256(encoded).hexdigest()


def test_writer_reexports_the_readers_fingerprint():
    from app.services.planner import legacy_fingerprint

    assert legacy_migration._json_default is legacy_fingerprint._json_default
    assert legacy_migration.fingerprint is legacy_fingerprint.fingerprint
    assert legacy_fingerprint.fingerprint.__module__ == legacy_fingerprint.__name__


@pytest.mark.parametrize("attached", [False, True], ids=["selected-plan", "private-attachment"])
def test_original_v1_binding_survives_extraction(attached):
    # The receipt digests are independent of the writer used by the database rehearsal.
    details = {
        "source_table": "agent_tasks",
        "attached": attached,
        "is_active": False,
        "next_run_at": None,
        "agent_scenario_id": None,
        "cron_expr": "@once",
        "job_type": "collect",
        "source_ids": [] if attached else [51],
        "payload_keys": [] if attached else ["task_plan"],
        "retained_result": {"last_status": "ok", "launch_job_id": None},
        "retained_dates": {"created_at": "2026-01-01T12:00:00+00:00", "last_run_at": None},
    }
    name = "Сводка за день"
    if attached:
        binding = "e5fb5e1e5db0153bca4eb7781832fc5d0e0084a44b10430df0157549a2460f9d"
        details["retained_name"] = encrypt_pii(f"schedule-attachment:v1:{binding}:{name}")
        payload = None
    else:
        binding = "a814ab0d789126eebe62095eb9c9952cd37d9e5bb9d77d3671ae80a76d874478"
        payload = {
            "task_plan": {
                "version": 1,
                "goal": "Find recent public updates",
                "platforms": ["vk"],
                "source_scope": "selected",
                "source_ids": [51],
                "collection": {"limit": 20, "queries": ["public update"]},
                "window": {"type": "rolling", "days": 14},
                "trigger": {"type": "once"},
            }
        }
        details["retained_plan"] = encrypt_pii(f"schedule-plan:v1:{binding}:" + json.dumps([name, payload]))
    alias = LegacyTaskId(
        tenant_id=11,
        legacy_namespace="agent",
        legacy_id=17,
        task_id=23,
        source_fingerprint="a" * 64,
        access_fingerprint="b" * 64,
        source_updated_at=datetime.fromisoformat("2026-01-01T15:34:56.123456+03:00"),
        details=details,
    )
    parent = Task(
        tenant_id=11,
        id=23,
        owner_user_id=31,
        assignee_id=None if attached else 31,
        version=4,
        visibility="private" if attached else "shared",
        recurrence_source="planner" if attached else "legacy_agent",
    )
    with tenant_scope(11), permission_scope(User(id=31, is_active=True), is_owner=True):
        receipt = task_results._retained_schedule(alias, parent, (11, 31, "owner"), storage_sealed=True)
        assert receipt.name == name and receipt.payload == payload
        assert receipt.selected_ids == (() if attached else (51,))
        alias.access_fingerprint = "c" * 64
        assert task_results._retained_schedule(alias, parent, (11, 31, "owner"), storage_sealed=True) is None
