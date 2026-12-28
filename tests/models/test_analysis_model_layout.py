"""Analysis and LLM layout contracts. Test bodies issue no SQL or provider requests."""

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
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
# name -> (leaf module, table, manager, app label, tenant scoped, owning package)
# LLM models belong to `app.models.llm`; analysis owns only scenarios and analytics.
MODELS = {
    "AgentScenario": ("agent_scenario", "agent_scenarios", "AgentScenarioManager", "analysis", True, "analysis"),
    "AIAnalytics": ("ai_analytics", "ai_analytics", "AIAnalyticsManager", "analysis", True, "analysis"),
    "LLMModel": ("llm_model", "llm_models", "LLMModelManager", "llm", False, "llm"),
    "LLMProvider": ("llm_provider", "llm_providers", "LLMProviderManager", "llm", False, "llm"),
}
# Whole-class snapshots with normalized relative imports. Reviewed revisions:
# d7a9381b5 (SocialSource), 86c9cc2e3 (one-way scenario navigation),
# 53c161922 (model reasoning efforts), 1beb72cbb (catalog custody and masking).
CLASS_FINGERPRINTS = {
    "AIAnalytics": "8ef163924312096a469981b785ad551a348b204108cebd9d6508f895e58ca8eb",
    "AgentScenario": "f0142038d08f8b3fe0db1b406a08c7598b0cdf32efb59fff720e12854a799a09",
    "LLMModel": "ab1e6c02a0fec782a540be5619ebeda1740fc73b3cebfd8af82769217a5edc87",
    "LLMProvider": "6e2eef3a63d01fbc5677892522025863539e9b0a0f9da90d00cf28580295ae0e",
}


def _canonical_ast(node):
    # Explicit empty/None fields avoid Python 3.12/3.13 ast.dump differences.
    if isinstance(node, ast.AST):
        return [type(node).__name__, [[field, _canonical_ast(value)] for field, value in ast.iter_fields(node)]]
    if isinstance(node, list):
        return [_canonical_ast(value) for value in node]
    return node


@pytest.mark.parametrize("name", MODELS)
def test_public_domain_leaf_identity_and_manager_binding(name):
    module, table, manager, label, scoped, package = MODELS[name]
    public = importlib.import_module("app.models")
    domain = importlib.import_module(f"app.models.{package}")
    leaf = importlib.import_module(f"app.models.{package}.{module}")
    manager_module = importlib.import_module(f"app.models.managers.{module}_manager")
    cls = getattr(public, name)
    assert cls is getattr(domain, name) is getattr(leaf, name)
    assert name in public.__all__ and name in domain.__all__
    assert domain.__dict__[name] is cls
    assert cls.__module__ == f"app.models.{package}.{module}"
    assert cls._app_label == label and cls.__tablename__ == table
    assert cls.__table__ is public.Base.metadata.tables[cls.__table__.fullname]
    assert sum(mapper.class_.__name__ == name for mapper in public.Base.registry.mappers) == 1
    assert isinstance(cls.objects, getattr(manager_module, manager))
    assert cls.objects.model is cls
    assert bool(getattr(cls, "__tenant_scoped__", False)) is scoped
    assert ("tenant_id" in cls.__table__.c) is scoped


@pytest.mark.parametrize("name", MODELS)
def test_entire_class_contract_unchanged_except_relative_import_depth(name):
    module = MODELS[name][0]
    package = MODELS[name][5]
    tree = ast.parse((ROOT / f"app/models/{package}/{module}.py").read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name)
    for node in ast.walk(cls):
        if isinstance(node, ast.ImportFrom) and node.level:
            node.module = importlib.util.resolve_name("." * node.level + (node.module or ""), f"app.models.{package}")
            node.level = 0
    payload = json.dumps(_canonical_ast(cls), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(payload).hexdigest() == CLASS_FINGERPRINTS[name]


@pytest.mark.parametrize(
    "package,module,symbol",
    [
        ("analysis", "agent_scenario", "LLMStrategyType"),
        ("analysis", "agent_scenario", "TenantScopedMixin"),
        ("analysis", "ai_analytics", "Decimal"),
        ("analysis", "ai_analytics", "PeriodType"),
        ("llm", "llm_provider", "Base"),
        ("llm", "llm_model", "TimestampMixin"),
        ("llm", "llm_model", "_model_type_to_capabilities"),
    ],
)
def test_canonical_leaf_exports_shared_symbols(package, module, symbol):
    leaf = importlib.import_module(f"app.models.{package}.{module}")
    assert hasattr(leaf, symbol)


@pytest.mark.parametrize("name", MODELS)
def test_canonical_serialized_class_reference_resolves(name):
    module, _, _, _, _, package = MODELS[name]
    cls = getattr(importlib.import_module(f"app.models.{package}.{module}"), name)
    assert pickle.loads(pickle.dumps(cls)) is cls


def test_relationships_across_domain_boundaries():
    from sqlalchemy.orm import configure_mappers

    from app.models import AgentScenario, AIAnalytics, LLMModel, LLMProvider, Source
    from tests.shared.legacy_schedules import AgentTask

    configure_mappers()
    assert LLMProvider.__mapper__.relationships["models"].mapper.class_ is LLMModel
    assert LLMModel.__mapper__.relationships["provider"].mapper.class_ is LLMProvider
    provider = LLMModel.__mapper__.relationships["provider"]
    assert {(local.name, remote.name) for local, remote in provider.local_remote_pairs} == {
        ("provider_id", "id"),
        ("catalog_id", "catalog_id"),
    }
    for media in ("text", "image", "video"):
        assert AgentScenario.__mapper__.relationships[f"{media}_llm_model"].mapper.class_ is LLMModel
        assert LLMModel.__mapper__.relationships[f"{media}_scenarios"].mapper.class_ is AgentScenario
    assert "agent_tasks" not in AgentScenario.__mapper__.relationships
    assert AgentTask.__allow_direct_write__ is False and AgentTask.objects is None
    assert AgentTask.__mapper__.relationships["agent_scenario"].mapper.class_ is AgentScenario
    scenario = next(iter(AgentTask.__table__.c.agent_scenario_id.foreign_keys))
    assert scenario.column is AgentScenario.__table__.c.id and scenario.ondelete == "SET NULL"
    assert AIAnalytics.__mapper__.relationships["source"].mapper.class_ is Source
    assert Source.__mapper__.relationships["analytics"].mapper.class_ is AIAnalytics
    assert AIAnalytics.__mapper__.relationships["parent"].mapper.class_ is AIAnalytics
    assert AIAnalytics.__mapper__.relationships["children"].mapper.class_ is AIAnalytics


def test_scenario_defaults_and_optional_model_reasoning():
    from app.models import AgentScenario, LLMModel

    for name, default in (("task_type", "social"), ("thinking_effort", "medium")):
        column = AgentScenario.__table__.c[name]
        assert not column.nullable
        assert column.default.arg == column.server_default.arg == default
    assert LLMModel.__table__.c.reasoning_efforts.nullable


def test_cost_types_and_period_enum_are_not_unified_by_layout_change():
    from sqlalchemy import Float, Numeric

    from app.models.analysis import AIAnalytics
    from app.models.llm import LLMModel
    from app.types import PeriodType

    cost = AIAnalytics.__table__.c.estimated_cost
    assert isinstance(cost.type, Numeric)
    assert (cost.type.precision, cost.type.scale) == (14, 6)
    assert cost.nullable and "USD cents" in cost.comment
    period = AIAnalytics.__table__.c.period_type
    assert period.type.enum_class is None
    assert period.type.impl.enums == [member.name for member in PeriodType]
    assert period.type.process_bind_param(PeriodType.DAY, None) == PeriodType.DAY.name
    assert period.type.process_result_value(PeriodType.DAY.name, None) is PeriodType.DAY
    for field in ("input_cost_per_1k", "output_cost_per_1k", "last_request_cost"):
        assert isinstance(LLMModel.__table__.c[field].type, Float)
    assert LLMModel.__table__.c.last_request_cost.nullable


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", []),
        ("text", ["text"]),
        ("text, image,video", ["text", "image", "video"]),
    ],
)
def test_capabilities_and_legacy_helper_preserved(value, expected):
    from app.models.llm import LLMModel
    from app.models.llm.llm_model import _model_type_to_capabilities

    assert _model_type_to_capabilities(value) == expected
    assert LLMModel.capabilities.fget(SimpleNamespace(model_type=value)) == expected


def test_model_tariff_conversion_and_scenario_legacy_prompt_alias_preserved():
    from app.models.analysis import AgentScenario
    from app.models.llm import LLMModel

    assert LLMModel.get_cost_per_million(SimpleNamespace(input_cost_per_1k=0.001, output_cost_per_1k=0.002)) == (
        1.0,
        2.0,
    )
    scenario = SimpleNamespace(base_prompt="original")
    assert AgentScenario.ai_prompt.fget(scenario) == "original"
    AgentScenario.ai_prompt.fset(scenario, "updated")
    assert scenario.base_prompt == "updated"


@pytest.mark.parametrize("stored", [None, "", "synthetic-ciphertext"])
def test_provider_crypto_import_still_targets_app_utils(monkeypatch, stored):
    from app.core.personal_catalog_context import catalog_execution_scope
    from app.models.llm import LLMProvider
    from app.utils import crypto

    calls = []

    def fake_decrypt(value):
        calls.append(value)
        return "synthetic-plaintext"

    monkeypatch.setattr(crypto, "decrypt_secret", fake_decrypt)
    with catalog_execution_scope(2):
        result = LLMProvider.get_api_key(SimpleNamespace(encrypted_api_key=stored, owner_user_id=2))
    assert result == ("synthetic-plaintext" if stored else "")
    assert calls == ([stored] if stored else [])


@pytest.mark.parametrize("stored", [None, "", "synthetic-ciphertext"])
def test_provider_api_key_denied_for_another_catalog_owner(monkeypatch, stored):
    from app.core.personal_catalog_context import catalog_execution_scope
    from app.models.llm import LLMProvider
    from app.utils import crypto

    calls = []
    monkeypatch.setattr(crypto, "decrypt_secret", lambda value: calls.append(value) or "synthetic-plaintext")
    with catalog_execution_scope(2):
        with pytest.raises(PermissionError):
            LLMProvider.get_api_key(SimpleNamespace(encrypted_api_key=stored, owner_user_id=3))
    assert calls == []


@pytest.mark.parametrize(
    "ciphertext,managed_ref,expected",
    [
        (None, None, ""),
        ("", None, ""),
        ("short", None, "***"),
        ("synthetic-long-token", None, "***"),
        (None, "synthetic-managed-ref", "***"),
    ],
)
def test_provider_mask_never_decrypts_or_exposes_fragments(monkeypatch, ciphertext, managed_ref, expected):
    from app.core.personal_catalog_context import catalog_execution_scope, without_catalog_access
    from app.models.llm import LLMProvider
    from app.utils import crypto

    provider = LLMProvider(
        owner_user_id=None if managed_ref else 2,
        encrypted_api_key=ciphertext,
        managed_credential_ref=managed_ref,
    )
    monkeypatch.setattr(crypto, "decrypt_secret", lambda value: pytest.fail("Masking must not decrypt"))
    with without_catalog_access():
        assert provider.decrypted_key_masked() == expected
    with catalog_execution_scope(2):
        assert provider.decrypted_key_masked() == expected
        if managed_ref:
            with pytest.raises(PermissionError):
                provider.get_api_key()


def test_unknown_domain_export_raises_attribute_error():
    domain = importlib.import_module("app.models.analysis")
    with pytest.raises(AttributeError):
        getattr(domain, "UnknownAnalysisModel")


@pytest.mark.parametrize(
    "first",
    [
        "app.models.analysis",
        "app.models.analysis.agent_scenario",
        "app.models.analysis.ai_analytics",
        "app.models.llm.llm_model",
        "app.models.llm.llm_provider",
        "app.models.managers.agent_scenario_manager",
        "app.models.managers.ai_analytics_manager",
        "app.models.managers.llm_model_manager",
        "app.models.managers.llm_provider_manager",
    ],
)
def test_fresh_process_import_entry_points_complete_without_partial_binding(first):
    # Child inherits conftest's redirected environment and performs no SQL.
    code = """
import importlib
import json
import sys
importlib.import_module(sys.argv[1])
public = importlib.import_module('app.models')
domain = importlib.import_module('app.models.analysis')
for name, module in json.loads(sys.argv[2]).items():
    cls = getattr(public, name)
    leaf = importlib.import_module(f'app.models.{module}')
    package = importlib.import_module('app.models.' + module.rpartition('.')[0])
    assert cls is getattr(package, name) is getattr(leaf, name)
    assert cls.objects.model is cls
    assert sum(mapper.class_.__name__ == name for mapper in public.Base.registry.mappers) == 1
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            first,
            json.dumps({name: f"{data[5]}.{data[0]}" for name, data in MODELS.items()}),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
