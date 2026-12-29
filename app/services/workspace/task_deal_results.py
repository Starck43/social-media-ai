"""Owner-only, bounded manual comparison of two separately authorized run outputs."""

from sqlalchemy import select, tuple_

from app.models import FileCatalogObject, FileCatalogObservation, WorkspaceConnection
from app.models.managers.file_catalog_manager import _cloud_policy, _key, _visible_paths
from app.services.task_run_admission import task_run_service

MAX_REVIEWS = 5
MAX_SOURCES = 8
MAX_ROWS = 20


def _label(value, fallback, limit=80):
    text = "".join(char for char in value or "" if char.isprintable()).strip()
    return (text[:limit] + "…" if len(text) > limit else text) or fallback


def _preview(source, label, rows):
    return {
        "label": label,
        "unavailable": source["status"] != "done",
        "limited": source.get("truncated", False) or source["count"] > len(rows),
        "rows": rows,
    }


async def _observations(session, connection, source, files):
    """Resolve just the listed versions, never the current name or an unfiltered catalog page."""
    _, root = _cloud_policy(connection, provider=None)
    versions = [
        (entry["object_id"], entry["observation"])
        for entry in files
        if entry["step"] == source["step"] and entry["binding"] == source["binding"]
    ][:MAX_ROWS]
    if not versions:
        return []
    obj, obs = FileCatalogObject, FileCatalogObservation
    rows = await session.execute(
        select(obs.object_id, obs.number, obs.name, obs.kind)
        .join(obj, (obj.id == obs.object_id) & (obj.tenant_id == obs.tenant_id))
        .where(
            obj.tenant_id == connection.tenant_id,
            obj.connection_id == connection.id,
            obj.root_key == _key(root),
            obj.lifecycle_state == "present",
            _visible_paths(obj.path, connection.config),
            tuple_(obs.object_id, obs.number).in_(versions),
        )
    )
    visible = {
        (row.object_id, row.number): {
            "name": _label(row.name, "Без названия", 180),
            "directory": row.kind == "dir",
            "observation": row.number,
        }
        for row in rows
    }
    return [visible[key] for key in versions if key in visible]


async def deal_review(session, identity, task, run):
    if (
        task.tenant_id != identity[0]
        or task.owner_user_id != identity[1]
        or run.tenant_id != task.tenant_id
        or run.task_id != task.id
        or run.principal_id != identity[1]
        or run.status != "done"
    ):
        return None
    payload = await task_run_service.results(run.id, include_provenance=True, session=session)
    crm = payload.get("crm") or {}
    summary = crm.get("summary") or {}
    if summary.get("entity_kind") != "deal" or summary.get("destination") != "preview" or not summary.get("dry_run"):
        return None
    provenance = payload["provenance"]
    portals = [entry for entry in crm["connections"] if entry["entity_kind"] == "deal"]
    folders = [
        entry for entry in provenance["sources"] if entry["kind"] == "disk_folder" and entry["step"] == "list_files"
    ]
    selected = portals[:MAX_SOURCES] + folders[:MAX_SOURCES]
    connections = {
        row.id: row
        for row in await session.scalars(
            select(WorkspaceConnection).where(
                WorkspaceConnection.tenant_id == identity[0],
                WorkspaceConnection.owner_user_id == identity[1],
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.id.in_([entry["connection_id"] for entry in selected]),
            )
        )
    }
    deals, listings = [], []
    for portal in portals[:MAX_SOURCES]:
        connection = connections.get(portal["connection_id"])
        if connection is None or connection.provider_id != "bitrix24":
            continue
        ids = [
            key
            for item in portal["preview_items"][:MAX_ROWS]
            if isinstance((key := item.get("external_id")), str)
            and key.isascii()
            and key.isdecimal()
            and len(key) <= 20
        ]
        deals.append(_preview(portal, _label(connection.label, "Битрикс24"), ids))
    if not deals:
        return None
    for source in folders[:MAX_SOURCES]:
        connection = connections.get(source["connection_id"])
        if connection is None:
            continue
        records = await _observations(session, connection, source, provenance["files"])
        listings.append(_preview(source, _label(connection.label, "Облачный диск"), records))
    # Use only the cardinality of the admitted coverage to flag later permission loss.
    # Neither a revoked identifier nor the number of hidden sources reaches the page.
    steps = run.result["steps"]
    reduced = len(deals) < len(steps["crm_read"].get("sources", [])) or len(listings) < len(
        steps["list_files"].get("sources", [])
    )
    return {
        "run_id": run.id,
        "revision": provenance["revision"],
        "fixture": summary.get("evidence") != "live",
        "partial": run.result.get("coverage") != "complete"
        or not listings
        or reduced
        or any(item["unavailable"] for item in deals + listings),
        "limited": len(portals) > MAX_SOURCES or len(folders) > MAX_SOURCES,
        "portals": deals,
        "folders": listings,
    }
