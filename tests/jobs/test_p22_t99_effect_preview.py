"""Source/offline proof of the bounded draft-only effect preview contract."""

import copy
import json

import pytest

from app.core.config import Settings, settings
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_run_worker import validate_runtime_plan

__source_only__ = True


def raw_plan():
    return {
        "dry_run": True,
        "bindings": [
            {
                "name": "cached",
                "capability": "vk.posts.read",
                "resource_id": 13,
                "vk_access": {"mode": "api"},
            }
        ],
        "steps": [{"name": "review", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
        "effect_preview": {
            "keywords": ["ремонт", "проект"],
            "mode": "all",
            "rate_limit_per_hour": 2,
            "cooldown_seconds": 60,
        },
    }


def test_preview_is_explicit_and_default_off(monkeypatch):
    plan = parse_execution_plan(json.dumps(raw_plan()))
    assert Settings.model_fields["NATIVE_EFFECT_PREVIEW_ENABLED"].default is False
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", False)
    with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
        validate_runtime_plan(plan)
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    validate_runtime_plan(plan)
    assert plan.effect_preview.keywords == ("ремонт", "проект")


@pytest.mark.parametrize(
    "overrides",
    [
        {"dry_run": False},
        {"pay_with_own_account": True},
        {"trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"}},
        {"legacy_effects": {"action_type": "COMMENT"}},
        {"bindings": []},
    ],
)
def test_preview_has_no_paid_schedule_or_legacy_fallback(overrides):
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps({**raw_plan(), **overrides}))


@pytest.mark.parametrize(
    "change",
    [
        {"operation": "social.collect"},
        {"max_items": 51},
        {"max_items": None},
        {"parameters": {}},
        {"on_failure": "continue_partial"},
    ],
)
def test_preview_cannot_invoke_collect_or_unbounded_or_alternate_reads(change):
    raw = raw_plan()
    raw["steps"][0].update(change)
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))


@pytest.mark.parametrize("keywords", [[], [""], [" urgent "], ["same", "SAME"], ["row\nline"], ["x" * 81]])
def test_preview_keywords_are_bounded_nonempty_literals(keywords):
    raw = raw_plan()
    raw["effect_preview"]["keywords"] = keywords
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))


def test_ordinary_plan_dump_and_legacy_refusal_unchanged(monkeypatch):
    raw = copy.deepcopy(raw_plan())
    raw.pop("effect_preview")
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    plan = parse_execution_plan(json.dumps(raw))
    assert "effect_preview" not in plan.model_dump_json()
    validate_runtime_plan(plan)
    raw["legacy_effects"] = {"action_type": "COMMENT"}
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(raw))


@pytest.mark.asyncio
async def test_literal_preview_reports_counts_and_never_reserves_rate_capacity(caplog):
    from app.services.task_run_effect_preview import MAX_EFFECT_PREVIEW_TEXT, preview_keywords, safe_effect_preview

    raw = raw_plan()
    raw["effect_preview"]["keywords"] = ["РЕМОНТ", ".*"]
    config = parse_execution_plan(json.dumps(raw)).effect_preview
    caplog.set_level("INFO", logger="app.services.ai.trigger_evaluator")
    receipt = await preview_keywords(config, ["ремонт .*", "ремонт других изделий", ".*", None])
    assert not [entry for entry in caplog.records if entry.name == "app.services.ai.trigger_evaluator"]
    assert receipt == {
        "scanned": 4,
        "matched": 1,
        "rate_limit_per_hour": 2,
        "cooldown_seconds": 60,
        "guard_state": "not_reserved",
    }
    assert safe_effect_preview({**receipt, "raw_content": "synthetic content"}) == receipt
    assert safe_effect_preview({**receipt, "matched": 5}) is None
    assert safe_effect_preview({**receipt, "rate_limit_per_hour": True}) is None
    assert safe_effect_preview({**receipt, "guard_state": "reserved"}) is None

    with pytest.raises(ValueError, match="invalid_effect_preview"):
        await preview_keywords(config, ["x" * (MAX_EFFECT_PREVIEW_TEXT + 1)])


def test_nested_preview_evidence_stays_out_of_public_receipt_progress_and_bell(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from cryptography.fernet import Fernet

    from app.core.pii import encrypt_pii
    from app.services.task_run_admission import _permitted_result
    from app.services.task_run_outcomes import notification_summary, run_outcome
    from app.web.task_progress import canonical_run_progress

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    result = {
        "coverage": "complete",
        "steps": {
            "review": {
                "status": "previewed",
                "effect_preview": {
                    "matched": 7,
                    "scanned": 31,
                    "guard_state": "not_reserved",
                    "source_id": 4163,
                    "content": "synthetic-only marker",
                },
            }
        },
    }
    run = SimpleNamespace(
        id=9,
        status="done",
        result=result,
        effective_at=datetime.now(timezone.utc),
        trigger_id=None,
        admitted_inputs_encrypted=encrypt_pii(json.dumps({"plan": raw_plan()})),
    )
    assert _permitted_result(result) == {"coverage": "complete", "steps": {"review": {"status": "previewed"}}}
    assert canonical_run_progress(run)["phases"][0]["processed"] is None
    for public in (canonical_run_progress(run), run_outcome(run, own_run=False), notification_summary("Test", run)):
        exposed = json.dumps(public, default=str)
        for private in ("effect_preview", "matched", "scanned", "4163", "synthetic-only", "not_reserved"):
            assert private not in exposed


@pytest.mark.parametrize(
    "selection",
    [
        {"vk_access": {"mode": "user", "credential_id": 73}},
        {"vk_access": None},
        {"capability": "telegram.posts.read", "vk_access": None},
    ],
)
def test_preview_requires_explicit_vk_service_pin_only(selection):
    raw = raw_plan()
    raw["bindings"][0].update(selection)
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(raw))


@pytest.mark.asyncio
async def test_preview_resource_guard_never_renews_and_resets_without_affecting_ordinary_plans(monkeypatch):
    from unittest.mock import AsyncMock

    from app.services.social import vk_connections
    from app.services.social.vk_access import VKSelection
    from app.services.task_run_effect_preview import effect_preview_resources

    refresh = AsyncMock(side_effect=AssertionError("preview no-renew scope must not invoke OAuth"))
    monkeypatch.setattr(vk_connections, "_renew_if_expiring", refresh)
    raw = raw_plan()
    preview = parse_execution_plan(json.dumps(raw))
    raw.pop("effect_preview")
    ordinary = parse_execution_plan(json.dumps(raw))

    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", False)
    with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"), effect_preview_resources(preview):
        pytest.fail("disabled preview must not enter resource resolution")
    with effect_preview_resources(ordinary):
        assert not vk_connections._read_only.get()

    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    with effect_preview_resources(preview):
        assert vk_connections._read_only.get()
        assert (
            await vk_connections._renew_expired_selection(
                VKSelection("user", 73), tenant_id=1, actor_id=2, include_credential=False, canonical_read=True
            )
            is None
        )
    refresh.assert_not_called()
    assert not vk_connections._read_only.get()
