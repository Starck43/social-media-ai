"""The historical mapper may provide FK targets, never an implicit schedule writer."""

import importlib.util
import subprocess
import sys

import pytest
from sqlalchemy.orm import configure_mappers


def test_historical_manager_module_has_no_runtime_entry_point():
    from app.models import managers

    assert "AgentTaskManager" not in managers.__all__
    assert not hasattr(managers, "AgentTaskManager")
    assert importlib.util.find_spec("app.models.managers.agent_task_manager") is None
    assert "app.models.managers.agent_task_manager" not in sys.modules


def test_canonical_startup_resolves_all_fks_without_loading_a_schedule_mapper():
    # Other tests deliberately load historical fixtures during collection.
    probe = """
import sys
from sqlalchemy.orm import configure_mappers
from app import models
from app.models import scheduling
from app.services import task_run_admission, task_run_triggers, task_run_worker
from app.services.planner import canonical_tasks
from app.tasks import maintenance

configure_mappers()
assert 'app.models.scheduling.agent_task' not in sys.modules
assert all(m.class_.__name__ != 'AgentTask' for m in models.Base.registry.mappers)
for module in (models, scheduling):
    for key in ('AgentTask', 'agent_task_sources'):
        assert key not in module.__all__ and not hasattr(module, key)
for table in models.Base.metadata.tables.values():
    for fk in table.foreign_keys:
        assert fk.column.table.metadata is models.Base.metadata
assert not models.Job.agent_task_id.foreign_keys
assert not {'agent_tasks', 'agent_task_sources'}.intersection(t.name for t in models.Base.metadata.tables.values())
assert 'scripts.migrations.agent_task' not in sys.modules
assert 'scripts.migrations.schedule_schema' not in sys.modules
assert scheduling.Job is models.Job and canonical_tasks.task_service is not None
"""
    result = subprocess.run([sys.executable, "-B", "-c", probe], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_mapper_keeps_issued_identity_without_an_implicit_manager():
    from app.models import Base, Job
    from scripts.migrations.schedule_schema import agent_task_sources, issued_schedules
    from tests.shared.legacy_schedules import AgentTask

    configure_mappers()
    assert issued_schedules is AgentTask.__table__
    assert AgentTask.__table__ is Base.metadata.tables[AgentTask.__table__.fullname]
    assert not Job.agent_task_id.foreign_keys
    assert AgentTask.sources.property.secondary is agent_task_sources
    assert AgentTask.sources.property.viewonly
    assert AgentTask.__allow_direct_write__ is False
    assert "objects" not in vars(AgentTask)
    assert AgentTask.objects is None and AgentTask().objects is None


@pytest.mark.parametrize("module", ["legacy_admission", "legacy_source_links", "legacy_task_creation"])
def test_historical_fixtures_do_not_register_schedule_operations(module):
    from importlib import import_module

    from tests.shared.legacy_schedules import AgentTask

    import_module("tests.shared." + module)
    assert "objects" not in vars(AgentTask)
    assert "app.models.managers.agent_task_manager" not in sys.modules


def test_commands_never_acquire_an_orm_or_historical_write_surface():
    from app.models.managers.base_manager import BaseManager
    from scripts.migrations.schedule_commands import ScheduleCommands

    assert not issubclass(ScheduleCommands, BaseManager)
    assert not hasattr(ScheduleCommands, "_lock_and_validate_update")
    assert not hasattr(ScheduleCommands, "_validate_task_plan_binding")
    assert not hasattr(ScheduleCommands, "_validate_scenario_binding")
    for method in ("model", "get_queryset", "create", "update_by_id", "delete", "add_sources", "set_sources"):
        assert not hasattr(ScheduleCommands, method)


def test_historical_setup_never_exposes_a_runtime_mirror_creator():
    from app.services.planner.legacy_migration import LegacyCompatibilityWriter
    from scripts.migrations.schedule_transfer import compatibility_writer

    for module in ("legacy_delivery", "legacy_task_creation", "legacy_task_launch"):
        importlib.import_module("tests.shared." + module)
    assert not hasattr(LegacyCompatibilityWriter, "agent")
    assert not hasattr(compatibility_writer, "agent")


def test_runtime_writer_cannot_backfill_or_issue_schedule_links():
    from app.services.planner import legacy_migration

    for name in (
        "refresh_agent",
        "require_agent_writer",
        "_sync_agent_mirror",
        "_write_agent",
        "_alias_unresolved",
        "link",
        "link_execution",
        "delete_agent",
    ):
        assert not hasattr(legacy_migration.compatibility_writer, name)
    for name in ("LegacyBackfillService", "legacy_backfill_service", "_canonical_values_from_agent"):
        assert not hasattr(legacy_migration, name)
