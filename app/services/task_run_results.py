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


async def visible_artifacts(session, run, identity):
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
            resolved = await _resolve(session, identity, binding.capability, binding.selection())
            if not isinstance(resolved, ResolutionIssue):
                allowed.add(binding.resource_id)
        for item in snapshot.get("resources", []):
            selection = admitted_selection(item["selection"])
            if selection.kind.value != "social_source":
                continue
            resolved = await _resolve(session, identity, item["capability_id"], selection)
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
