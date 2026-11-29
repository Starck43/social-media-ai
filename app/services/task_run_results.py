"""Filter durable run artifact references against the viewer's current source rights."""

import json

from sqlalchemy import select

from app.core.pii import decrypt_pii
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.task_resources import ResolutionIssue
from app.models import AIAnalytics, CollectedItem, DigestRun
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.task_execution_plans import _permits, _resolve, admitted_selection
from app.types import ActionType


async def visible_artifacts(session, run, identity):
    if not _permits(identity, "source", ActionType.VIEW):
        return []
    plan = parse_execution_plan(json.dumps(json.loads(decrypt_pii(run.admitted_inputs_encrypted))["plan"]))
    allowed = set()
    for binding in plan.bindings:
        if binding.selection().kind != ResourceKind.SOCIAL_SOURCE:
            continue
        resolved = await _resolve(session, identity, binding.capability, binding.selection())
        if not isinstance(resolved, ResolutionIssue):
            allowed.add(binding.resource_id)
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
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
            if not set(ref["source_ids"]).issubset(allowed):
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
    from app.integrations.task_resources import WorkspaceAccountPin
    from app.models import WorkspaceConnection

    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    allowed = set()
    if _permits(identity, "unifiedmessage", ActionType.VIEW):
        saved = {
            item["id"]: item["pin"]
            for values in snapshot.get("correspondence_accounts", {}).values()
            for item in values
        }
        rows = list(
            await session.scalars(
                select(WorkspaceConnection).where(
                    WorkspaceConnection.tenant_id == identity[0],
                    WorkspaceConnection.owner_user_id == identity[1],
                    WorkspaceConnection.is_active.is_(True),
                    WorkspaceConnection.id.in_(saved),
                )
            )
        )
        allowed = {row.id for row in rows if WorkspaceAccountPin.from_connection(row).digest == saved[row.id]}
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
        if source.get("connection_id") in allowed or source.get("source_id") in source_ids
    ]
