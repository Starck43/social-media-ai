"""Prepared scheduling-layout checks; Owner executes in the reviewed environment.

No SQL/provider/sender calls in bodies; shared conftest uses existing test_schema.
This does not implement or certify queue leases, claims, transactions or outbox.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
import json
import pickle
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODELS = {"AgentTask": "agent_task", "Job": "job"}
# Association snapshot from dev1f66f348. Whole-class fingerprints were dropped
# on 2026-10-26 (P10-T16): they restate only "the file text is unchanged" and
# went stale on every model-body edit, while identity/layout coverage lives in
# test_model_bootstrap.py and the structural checks below.
CONTRACT_FINGERPRINTS = {
    "agent_task_sources": "cae70099aaa00c5f9ccd7a7a40195a8f00909deaa1cf488094f0c4b9116d0d5b",
}


def _canonical_ast(node):
    if isinstance(node, ast.AST):
        return [type(node).__name__, [[field, _canonical_ast(value)] for field, value in ast.iter_fields(node)]]
    if isinstance(node, list):
        return [_canonical_ast(value) for value in node]
    return node


def _fingerprint(node):
    for value in ast.walk(node):
        if isinstance(value, ast.ImportFrom) and value.level:
            value.module = importlib.util.resolve_name(
                "." * value.level + (value.module or ""), "app.models.scheduling"
            )
            value.level = 0
    payload = json.dumps(_canonical_ast(node), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("name", MODELS)
def test_domain_paths_single_mapper_manager_and_tenant_scope_preserved(name):
    module = MODELS[name]
    public = importlib.import_module("app.models")
    domain = importlib.import_module("app.models.scheduling")
    leaf = importlib.import_module(f"app.models.scheduling.{module}")
    cls = getattr(leaf, name)
    for namespace in (public, domain):
        if name == "AgentTask":
            assert name not in namespace.__all__ and not hasattr(namespace, name)
        else:
            assert name in namespace.__all__ and getattr(namespace, name) is cls
    assert cls.__module__ == f"app.models.scheduling.{module}"
    assert cls.__table__ is public.Base.metadata.tables[cls.__table__.fullname]
    # `_app_label` is derived by the registry from the class module, so pinning
    # it would only restate the `__module__` assertion above.
    assert cls.__tenant_scoped__
    assert "tenant_id" in cls.__table__.c
    assert sum(mapper.class_.__name__ == name for mapper in public.Base.registry.mappers) == 1
    if name == "AgentTask":
        assert "objects" not in vars(cls) and cls.objects is None
    else:
        manager_module = importlib.import_module(f"app.models.managers.{module}_manager")
        assert isinstance(cls.objects, getattr(manager_module, f"{name}Manager")) and cls.objects.model is cls


@pytest.mark.parametrize("name", MODELS)
def test_canonical_class_serialization_resolves(name):
    cls = getattr(importlib.import_module(f"app.models.scheduling.{MODELS[name]}"), name)
    assert pickle.loads(pickle.dumps(cls)) is cls


def test_task_source_association_has_single_identity_and_one_way_navigation():
    from sqlalchemy.orm import configure_mappers

    from app.models import AgentScenario, Base, Source, Tenant
    from app.models.scheduling.agent_task import agent_task_sources as leaf
    from app.models.scheduling.schema import agent_task_sources as canonical
    from tests.shared.legacy_schedules import AgentTask

    configure_mappers()
    assert canonical is leaf is Base.metadata.tables[leaf.fullname]
    assert sum(table.name == "agent_task_sources" for table in Base.metadata.tables.values()) == 1
    assert tuple(column.name for column in leaf.primary_key.columns) == ("agent_task_id", "source_id")
    assert AgentTask.__mapper__.relationships["sources"].secondary is leaf
    assert AgentTask.__mapper__.relationships["sources"].mapper.class_ is Source
    assert "agent_tasks" not in Source.__mapper__.relationships
    assert next(iter(leaf.c.source_id.foreign_keys)).ondelete == "CASCADE"
    assert AgentTask.__mapper__.relationships["agent_scenario"].mapper.class_ is AgentScenario
    assert AgentTask.__mapper__.relationships["tenant"].mapper.class_ is Tenant
    tree = ast.parse((ROOT / "app/models/scheduling/schema.py").read_text(encoding="utf-8"))
    association = next(
        value
        for value in tree.body
        if isinstance(value, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "agent_task_sources" for target in value.targets)
    )
    assert _fingerprint(association) == CONTRACT_FINGERPRINTS["agent_task_sources"]


def test_action_relationships_and_guard_defaults_preserved():
    from app.models import AgentScenario, AIAnalytics, BotAction, Source
    from tests.shared.legacy_schedules import AgentTask

    for field, target in [
        ("scenario", AgentScenario),
        ("source", Source),
        ("analytics", AIAnalytics),
    ]:
        assert BotAction.__mapper__.relationships[field].mapper.class_ is target
    assert "task" not in BotAction.__mapper__.relationships
    origin = next(iter(BotAction.__table__.c.agent_task_id.foreign_keys))
    assert origin.column is AgentTask.__table__.c.id and origin.ondelete == "SET NULL"
    assert BotAction.__table__.c.dry_run.default.arg is True
    assert str(BotAction.__table__.c.dry_run.server_default.arg) == "true"
    assert BotAction.__table__.c.confirmed_by.nullable and BotAction.__table__.c.confirmed_at.nullable


def test_existing_status_and_cost_types_and_checkpoint_unknown_state_preserved():
    from sqlalchemy import Float, String
    from sqlalchemy.dialects import postgresql

    from app.models import BotAction, DigestRun, Job
    from app.types import BotActionStatus

    for model in (Job, DigestRun):
        assert isinstance(model.__table__.c.status.type, String)
        assert isinstance(model.__table__.c.llm_cost.type, Float) and model.__table__.c.llm_cost.nullable
    bot_status = BotAction.__table__.c.status
    assert bot_status.type.enum_class is None
    assert bot_status.type.impl.enums == [member.name for member in BotActionStatus]
    assert bot_status.type.process_bind_param(BotActionStatus.PENDING, None) == BotActionStatus.PENDING.name
    assert bot_status.type.process_result_value(BotActionStatus.PENDING.name, None) is BotActionStatus.PENDING
    checkpoint = DigestRun.__table__.c.delivery_state
    assert checkpoint.nullable
    assert checkpoint.default is None and checkpoint.server_default is None
    assert checkpoint.type.compile(dialect=postgresql.dialect()) == "JSONB"


def test_named_uniqueness_and_nullable_task_foreign_keys_preserved():
    from sqlalchemy import UniqueConstraint

    from app.models import DigestRun, Job
    from tests.shared.legacy_schedules import AgentTask

    for model, name, expected in [
        (AgentTask, "uq_agent_task_tenant_name", ("tenant_id", "name")),
        (DigestRun, "uq_digest_agent_task_period", ("agent_task_id", "period_start", "period_end")),
    ]:
        constraint = next(
            value for value in model.__table__.constraints if isinstance(value, UniqueConstraint) and value.name == name
        )
        assert tuple(column.name for column in constraint.columns) == expected
    for model in (Job, DigestRun):
        column = model.__table__.c.agent_task_id
        assert column.nullable
        fk = next(iter(column.foreign_keys))
        assert fk.column.table.name == "agent_tasks" and fk.ondelete == "SET NULL"


@pytest.mark.parametrize(
    "module,symbol",
    [
        ("app.models.scheduling.agent_task", "AgentActionType"),
        ("app.models.scheduling.agent_task", "BotTriggerType"),
        ("app.models.actions.agent_action", "BotActionStatus"),
        ("app.models.actions.agent_action", "AgentActionType"),
        ("app.models.notifications.digest_run", "DigestRun"),
        ("app.models.scheduling.job", "TenantScopedMixin"),
    ],
)
def test_canonical_leaf_exports_symbols(module, symbol):
    assert hasattr(importlib.import_module(module), symbol)


def test_unknown_export_raises_attribute_error():
    with pytest.raises(AttributeError):
        getattr(importlib.import_module("app.models.scheduling"), "UnknownSchedulingModel")


def test_planner_bootstrap_resolves_foreign_keys_without_the_schedule_manager():
    code = """
import sys
from sqlalchemy.orm import configure_mappers
from app.models import Base, Job
from app.models import managers
from app.services.planner import canonical_tasks, legacy_migration

configure_mappers()
schedule = next(t for t in Base.metadata.tables.values() if t.name == 'agent_tasks')
assert next(iter(Job.agent_task_id.foreign_keys)).column is schedule.c.id
assert canonical_tasks.task_service and legacy_migration.compatibility_writer
assert 'AgentTask' not in vars(legacy_migration)
assert 'AgentTaskManager' not in managers.__all__
assert 'app.models.managers.agent_task_manager' not in sys.modules

assert 'app.models.scheduling.agent_task' not in sys.modules
from app.models.scheduling.agent_task import AgentTask
configure_mappers()
assert 'app.models.managers.agent_task_manager' not in sys.modules
assert AgentTask.__table__ is schedule
assert 'objects' not in vars(AgentTask)
assert AgentTask.objects is AgentTask().objects is None
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "first",
    [
        "app.models.scheduling",
        "app.models.scheduling.agent_task",
        "app.models.scheduling.job",
        "app.models.notifications.digest_run",
        "app.models.actions.agent_action",
        "app.tasks.schedule_commands",
        "app.models.managers.job_manager",
    ],
)
def test_fresh_process_model_manager_and_association_identity(first):
    code = """
import importlib
import json
import sys
importlib.import_module(sys.argv[1])
public = importlib.import_module('app.models')
domain = importlib.import_module('app.models.scheduling')
assert ('app.models.scheduling.agent_task' in sys.modules) == (sys.argv[1] == 'app.models.scheduling.agent_task')
for name, module in json.loads(sys.argv[2]).items():
    cls = getattr(importlib.import_module(f'app.models.scheduling.{module}'), name)
    if name == 'AgentTask':
        assert not hasattr(public, name) and not hasattr(domain, name)
        assert 'objects' not in vars(cls) and cls.objects is None
    else:
        assert cls is getattr(public, name) is getattr(domain, name)
        assert cls.objects.model is cls
    assert sum(mapper.class_.__name__ == name for mapper in public.Base.registry.mappers) == 1
assert not hasattr(domain, 'agent_task_sources')
assert domain.schema.agent_task_sources is importlib.import_module('app.models.scheduling.agent_task').agent_task_sources
"""
    result = subprocess.run(
        [sys.executable, "-c", code, first, json.dumps(MODELS)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
