"""Filter durable run artifact references against the viewer's current source rights."""

import json

from sqlalchemy import select

from app.core.pii import decrypt_pii
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resources import ResolutionIssue, resolve_task_resource
from app.models import AIAnalytics, CollectedItem, DigestRun
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.task_execution_plans import _permits, admitted_selection
from app.types import ActionType


async def _resolve(session, identity, capability, selection):
    """Resolve stored-result source access without triggering external VK token refresh."""
    return await resolve_task_resource(
        session,
        tenant_id=identity[0],
        actor_id=identity[1],
        capability_id=capability,
        direction=Direction.READ,
        selection=selection,
        canonical_vk=True,
        allow_expired_vk=True,
    )


def may_read_web_artifact(run, identity, kind):
    """Task authorization precedes this check on both read paths. Recheck grants now."""
    return (
        kind in {"web_search", "web_coverage", "web_analysis"}
        and run.tenant_id == identity[0]
        and _permits(identity, "source", ActionType.VIEW)
        and (kind != "web_analysis" or _permits(identity, "aianalytics", ActionType.VIEW))
    )


def may_read_work_artifact(run, identity, kind):
    """First-party planner/calendar run snapshots require active task tenant scope."""
    return kind == "work_calendar_snapshot" and run.tenant_id == identity[0]


async def visible_artifacts(session, run, identity, *, shared=False):
    if run.tenant_id != identity[0]:
        return []
    can_view_sources = _permits(identity, "source", ActionType.VIEW)
    allowed = set()
    if can_view_sources:
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        plan = parse_execution_plan(json.dumps(snapshot["plan"]))
        for binding in plan.bindings:
            if binding.selection().kind != ResourceKind.SOCIAL_SOURCE:
                continue
            resolved = None if shared else await _resolve(session, identity, binding.capability, binding.selection())
            if not isinstance(resolved, ResolutionIssue):
                allowed.add(binding.resource_id)
        for item in snapshot.get("resources", []):
            selection = admitted_selection(item["selection"])
            if selection.kind.value != "social_source":
                continue
            resolved = None if shared else await _resolve(session, identity, item["capability_id"], selection)
            if not isinstance(resolved, ResolutionIssue):
                allowed.add(selection.resource_id)
    result = []
    for references in (run.result or {}).get("artifacts", {}).values():
        for ref in references:
            if ref["kind"] == "work_calendar_snapshot":
                if not may_read_work_artifact(run, identity, ref["kind"]):
                    continue
                result.append(dict(ref))
                continue
            if not can_view_sources:
                continue
            if ref["kind"] in {"web_search", "web_coverage", "web_analysis"}:
                if not may_read_web_artifact(run, identity, ref["kind"]):
                    continue
                result.append(dict(ref))
                continue
            if ref["kind"] in {
                "message_group",
                "triage_summary",
                "triage_thread",
                "crm_summary",
                "crm_connection_result",
            } or not set(ref.get("source_ids") or ()).issubset(allowed):
                continue
            kind = ref["kind"]
            if kind == "digest":
                if not _permits(identity, "digestrun", ActionType.VIEW):
                    continue
                row = await session.scalar(
                    select(DigestRun).where(DigestRun.tenant_id == identity[0], DigestRun.id == ref["id"])
                )
                if row is not None:
                    result.append({"kind": kind, "id": row.id, "summary": row.content})
            elif kind in {"analysis", "collected"}:
                model = AIAnalytics if kind == "analysis" else CollectedItem
                if kind == "analysis" and not _permits(identity, "aianalytics", ActionType.VIEW):
                    continue
                row = await session.scalar(
                    select(model).where(
                        model.tenant_id == identity[0],
                        model.id == ref["id"],
                        model.source_id.in_(ref["source_ids"]),
                    )
                )
                if row is not None:
                    result.append({"kind": kind, "id": row.id, "source_id": row.source_id})
    return result


async def visible_coverage(session, run, identity):
    from app.services.task_run_correspondence import permitted_accounts

    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    allowed = set()
    if _permits(identity, "unifiedmessage", ActionType.VIEW):
        allowed = await permitted_accounts(session, snapshot, identity[0], identity[1])
    source_ids = set()
    if _permits(identity, "source", ActionType.VIEW):
        for item in snapshot.get("resources", []):
            selection = admitted_selection(item["selection"])
            if selection.kind != ResourceKind.SOCIAL_SOURCE:
                continue
            resolved = await _resolve(session, identity, item["capability_id"], selection)
            if not isinstance(resolved, ResolutionIssue):
                source_ids.add(selection.resource_id)
    return [
        source
        for item in (run.result or {}).get("steps", {}).values()
        for source in item.get("sources", [])
        if (
            source.get("connection_id") in allowed
            or source.get("source_id") in source_ids
            or source.get("provider") == "planner"
        )
    ]


async def visible_effect_decision(session, run, identity):
    """Web task history only. Never copy filter terms or raw receipts to shared progress."""
    from app.core.config import settings
    from app.core.pii import PIIError
    from app.integrations.task_resources import ScopedResource
    from app.services.social.vk_connections import without_vk_renewal
    from app.services.task_execution_plans import _resolve as resolve_current
    from app.services.task_run_effect_claim import DRILL_SCHEMA
    from app.services.task_run_effect_preview import lock_effect_preview_source, safe_effect_preview

    rehearsal = settings.NATIVE_EFFECT_REHEARSAL_ENABLED and settings.DB_SCHEMA == DRILL_SCHEMA
    if (
        not (settings.NATIVE_EFFECT_PREVIEW_ENABLED or rehearsal)
        or run.status not in {"done", "failed"}
        or run.tenant_id != identity[0]
        or run.principal_id != identity[1]
        or run.manual_actor_id != identity[1]
        or not _permits(identity, "source", ActionType.VIEW)
    ):
        return None
    try:
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        raw = snapshot["plan"]
        if not raw.get("effect_preview") and not raw.get("effect_rehearsal"):
            return None
        plan = parse_execution_plan(json.dumps(raw))
        config = plan.effect_preview or plan.effect_rehearsal
        if config is None:
            return None
        (binding,) = plan.bindings
        (resource,) = snapshot["resources"]
        selection = binding.selection()
        if (
            resource["tenant_id"] != identity[0]
            or resource["actor_id"] != identity[1]
            or resource["capability_id"] != binding.capability
            or admitted_selection(resource["selection"]) != selection
        ):
            return None
        result = run.result or {}
        step = result.get("steps", {}).get(plan.steps[0].name, {})
        if plan.effect_preview:
            if not settings.NATIVE_EFFECT_PREVIEW_ENABLED or run.status != "done" or step.get("status") != "previewed":
                return None
            preview = safe_effect_preview(step.get("effect_preview"))
            if (
                not preview
                or preview["scanned"] > plan.steps[0].max_items
                or preview["rate_limit_per_hour"] != config.rate_limit_per_hour
                or preview["cooldown_seconds"] != config.cooldown_seconds
            ):
                return None
            decision = f"Пробный запуск. Подошло {preview['matched']} из {preview['scanned']}. Лимит не расходуется."
        elif rehearsal and not plan.dry_run:
            if run.status == "failed":
                decision = {
                    "effect_rehearsal_rate": "Достигнут часовой лимит.",
                    "effect_rehearsal_cooldown": "Интервал между действиями ещё не прошёл.",
                    "task_step_outcome_requires_review": "Результат требует проверки. Повтор заблокирован.",
                }.get(result.get("code"))
                if not decision:
                    return None
            elif step == {"status": "done", "condition": "unmatched"}:
                decision = "Условие не выполнено. Действие пропущено."
            elif step == {"status": "done"}:
                decision = "Условие выполнено. Действие смоделировано без отправки."
            else:
                return None
        else:
            return None
        async with session.begin_nested():
            await lock_effect_preview_source(session, run.tenant_id, binding.resource_id)
            with without_vk_renewal():
                resolved = await resolve_current(session, identity, binding.capability, selection)
            if not isinstance(resolved, ScopedResource):
                return None
    except (PIIError, PermissionError, ValueError, AttributeError, KeyError, TypeError):
        return None
    limits = []
    if config.rate_limit_per_hour is not None:
        limits.append(f"Лимит в час — {config.rate_limit_per_hour}")
    if config.cooldown_seconds is not None:
        limits.append(f"Интервал — {config.cooldown_seconds} с")
    return " ".join([decision, " · ".join(limits)]).strip()
