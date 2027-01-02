"""Bounded read-only ``disk.list_folder`` runtime operation for canonical tasks.

Walks pages through ``catalog_refresh.refresh_catalog_page`` so every page
rechecks ownership, active connection state, folder policy and catalog quota.
Path-based readers use the catalog factory registry. Drive uses its existing
personal OAuth client and stable file IDs, never a path-based catalog mount.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from app.integrations.catalog import task_capabilities
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.file_workspace.yandex_http import YandexMetadataClient
from app.integrations.google_drive.connection import DriveError, google_drive_connection, task_grant
from app.models.managers.file_catalog_manager import (
    CatalogCapacityError,
    CatalogInputError,
    CatalogScanChanged,
    _policy_key,
)
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.catalog_refresh import refresh_catalog_page
from app.services.file_workspace.yandex_reader import list_owned_folder
from app.services.task_parameters import parse_step_parameters
from app.services.task_run_operations import StepOutput

_MAX_PAGE_SIZE = 100


@dataclass(frozen=True)
class DiskProviderClient:
    """Application-controlled transport handle bound to one cloud-disk provider."""

    provider: str
    client: Any


class _MailruWebdavTransport:
    """Reviewed marker for Mail.ru Cloud's pinned WebDAV TLS transport."""


_MAILRU_WEBDAV_TRANSPORT = _MailruWebdavTransport()


def _build_yandex_disk_client() -> DiskProviderClient:
    return DiskProviderClient("yandex_disk", YandexMetadataClient())


def _build_mailru_cloud_client() -> DiskProviderClient:
    return DiskProviderClient("mailru_cloud", _MAILRU_WEBDAV_TRANSPORT)


DISK_PROVIDER_FACTORIES: Mapping[str, Callable[[], DiskProviderClient]] = MappingProxyType(
    {
        "yandex_disk": _build_yandex_disk_client,
        "mailru_cloud": _build_mailru_cloud_client,
    }
)

_METADATA_ERROR_MAP: Mapping[str, str] = MappingProxyType(
    {
        "reauthorization_required": "reauthorization_required",
        "invalid_credentials": "reauthorization_required",
        "folder_unavailable": "folder_unavailable",
        "access_denied": "policy_revoked",
    }
)


def _bounded_disk_error(error: BaseException) -> str:
    if isinstance(error, CatalogCapacityError):
        return "catalog_quota"
    if isinstance(error, ConnectionDenied):
        return "policy_revoked"
    if isinstance(error, MetadataError):
        return _METADATA_ERROR_MAP.get(str(error), "provider_unavailable")
    if isinstance(error, CatalogInputError):
        return "provider_unavailable"
    return "provider_unavailable"


def _step_max_items(step) -> int:
    if step.parameters is not None:
        return parse_step_parameters(step.operation, step.parameters).max_items
    if type(step.max_items) is int and 1 <= step.max_items <= 1000:
        return step.max_items
    from app.services.task_run_worker import TaskStepUnavailable

    raise TaskStepUnavailable("invalid_step_parameters")


def _page_entry(entry, page, observations, offset, limit, maximum):
    """Advance only by the full page size reported by the bounded reader.

    A provider can hide restricted children. The admitted count is therefore
    never a cursor. An absent or inconsistent hint cannot authorize another read.
    """
    next_offset = page["next_offset"]
    complete = not page["truncated"] and next_offset is None
    advance = (
        not page["truncated"] and type(next_offset) is int and next_offset == offset + limit and next_offset < maximum
    )
    return {
        **entry,
        "status": "pending" if advance else "done",
        "admitted": entry["admitted"] + page["admitted"],
        "created": entry["created"] + page["created"],
        "metadata_changed": entry["metadata_changed"] + page["metadata_changed"],
        "pages": entry["pages"] + 1,
        "truncated": not complete,
        "objects": [*entry["objects"], *observations],
    }


def _prefix_page(page, size):
    # Hidden entries occupy provider offset slots but have no local identity.
    # Their relative order cannot be verified on recovery.
    if len(page.items) != size or page.truncated:
        return None
    ordered = [(item.path, item.kind) for item in page.items]
    digest = hashlib.sha256(json.dumps(ordered, separators=(",", ":")).encode()).hexdigest()
    return [size, digest]


async def _verify_prefix(prefix, offset, request):
    """Validate every committed page of this interrupted folder without catalog writes."""
    from app.services.task_run_worker import TaskRunStopped

    if not prefix or not all(prefix):
        raise TaskRunStopped("task_step_outcome_requires_review")
    start = 0
    for expected in prefix:
        if (
            not isinstance(expected, list)
            or len(expected) != 2
            or expected[0] not in (_MAX_PAGE_SIZE - 1, _MAX_PAGE_SIZE)
        ):
            raise TaskRunStopped("task_step_outcome_requires_review")
        size = expected[0]
        if start + size > offset:
            raise TaskRunStopped("task_step_outcome_requires_review")
        try:
            page = await list_owned_folder(**request, offset=start, limit=size)
        except MetadataError as error:
            if _bounded_disk_error(error) in {"policy_revoked", "reauthorization_required"}:
                raise
            raise TaskRunStopped("task_step_outcome_requires_review") from None
        start += size
        if page.next_offset != start or _prefix_page(page, size) != expected:
            raise TaskRunStopped("task_step_outcome_requires_review")
    if start != offset:
        raise TaskRunStopped("task_step_outcome_requires_review")
    return page.items[-1]


async def _walk_drive(context, resource, entry, binding, maximum):
    """Keep names in encrypted run evidence only. Drive IDs are not catalog paths."""
    from app.core.database import async_session_maker

    if not context.disk_authorize or (resource.tenant_id, resource.actor_id) != (
        context.tenant_id,
        context.principal_id,
    ):
        raise ConnectionDenied()
    selection = resource.selection
    async with async_session_maker() as session, session.begin():
        try:
            await context.disk_authorize(session, binding, resource)
            row, pin, folders = await task_grant(
                session, context.tenant_id, context.principal_id, selection.resource_id
            )
            if selection.workspace_account != pin or selection.path not in folders:
                raise ConnectionDenied()
            async with google_drive_connection.locked_api(session, row, folder_id=selection.path, required="list") as (
                _,
                api,
                root,
            ):
                observations, pages, truncated = await api.task_listing(
                    root, selection.path, maximum, budget=384 * 1024 // len(context.plan.bindings)
                )
            await context.disk_authorize(session, binding, resource)
            return {
                **entry,
                "status": "done",
                "admitted": len(observations),
                "pages": pages,
                "truncated": truncated,
                "policy": _policy_key(row.config),
                "drive_files": observations,
            }
        except DriveError as exc:
            if exc.code in {"oauth_reauth_required", "oauth_scope_mismatch", "oauth_account_mismatch"}:
                code = "reauthorization_required"
            elif exc.code in {"drive_invalid_folder", "drive_access_denied", "connection_denied"}:
                code = "policy_revoked"
            else:
                code = "provider_unavailable"
            return {**entry, "status": "unavailable", "error": code}


async def _walk_folder(context, resource, step, binding, folders, entry, offset, maximum):
    from app.services.task_run_worker import TaskRunStopped

    if entry["provider"] == "google_drive":
        if offset or entry.get("policy"):
            raise TaskRunStopped("task_step_outcome_requires_review")
        return await _walk_drive(context, resource, entry, binding, maximum)

    factory = DISK_PROVIDER_FACTORIES.get(entry["provider"])
    if factory is None:
        return {**entry, "status": "unavailable", "error": "provider_unavailable"}

    client = factory()

    async def authorize(session, connection):
        if entry.get("policy") and entry["policy"] != _policy_key(connection.config):
            raise ConnectionDenied()
        await context.disk_authorize(session, binding, resource)

    request = dict(
        tenant_id=context.tenant_id,
        actor_id=context.principal_id,
        connection_id=resource.selection.resource_id,
        folder=resource.selection.path,
        client=client.client,
        provider=client.provider,
        before_read=authorize if context.disk_authorize else None,
    )
    prefix = (context.disk_progress or {}).get("prefix", []) if offset else []
    recovering = bool(offset)
    # Recheck the boundary in the response containing unread rows. A
    # successful prefix check alone cannot rule out a subsequent deletion.
    overlap = int(recovering)
    previous = None
    while offset < maximum:
        limit = min(_MAX_PAGE_SIZE - overlap, maximum - offset)
        admitted = None
        boundary = None

        async def checkpoint(session, connection, counts, page, observations):
            nonlocal admitted, boundary
            await authorize(session, connection)
            result = {**counts, "next_offset": page.next_offset, "truncated": page.truncated}
            admitted = _page_entry(entry, result, observations, offset, limit, maximum)
            admitted["policy"] = _policy_key(connection.config)
            if admitted["status"] == "pending":
                prefix.append(_prefix_page(page, limit))
                if page.items:
                    boundary = page.items[-1]
            progress = {
                "step": step.name,
                "prefix": prefix if admitted["status"] == "pending" else [],
                "folders": [*folders, admitted],
                "offset": page.next_offset if admitted["status"] == "pending" else 0,
            }
            await context.disk_checkpoint(session, progress)

        try:
            if recovering:
                previous = await _verify_prefix(prefix, offset, request)
                recovering = False
            page = await refresh_catalog_page(
                **request,
                offset=offset - overlap,
                limit=limit + overlap,
                previous=previous,
                include_admitted=True,
                on_admitted=checkpoint if context.disk_checkpoint else None,
            )
        except CatalogScanChanged:
            raise TaskRunStopped("task_step_outcome_requires_review") from None
        except (CatalogCapacityError, ConnectionDenied, CatalogInputError, MetadataError) as error:
            code = _bounded_disk_error(error)
            if overlap and code in {"folder_unavailable", "provider_unavailable"}:
                raise TaskRunStopped("task_step_outcome_requires_review") from None
            return {**entry, "status": "unavailable", "error": code}
        if context.disk_checkpoint is None:
            admitted = _page_entry(entry, page, (), offset, limit, maximum)
        if admitted is None:
            raise TaskRunStopped("task_step_outcome_requires_review")
        entry = admitted
        if entry["status"] != "pending":
            return entry
        if overlap:
            if not prefix[-1] or boundary is None:
                raise TaskRunStopped("task_step_outcome_requires_review")
            previous = boundary
        offset = page["next_offset"]


async def list_disk_folder(_session, context, step, _inputs, resources) -> StepOutput:
    """Resume this step's verified page prefix under the current claim."""
    from app.services.task_run_worker import TaskRunStopped, TaskStepUnavailable

    maximum = _step_max_items(step)
    if not resources:
        raise TaskStepUnavailable("select_resource")

    # The worker resolves in plan order, which need not be the step's order.
    bindings = [binding.name for binding in context.plan.bindings if binding.name in step.bindings]
    progress = context.disk_progress or {}
    saved = progress.get("folders", [])
    offset = progress.get("offset", 0)
    if (
        len(saved) > len(resources)
        or [item["binding"] for item in saved] != bindings[: len(saved)]
        or type(offset) is not int
        or not 0 <= offset < maximum
        or bool(offset) != bool(saved and saved[-1]["status"] == "pending")
        or (offset and len(progress.get("prefix", [])) != saved[-1]["pages"])
    ):
        raise TaskRunStopped("task_step_outcome_requires_review")
    folders = []
    coverage = []
    for index, (binding, resource) in enumerate(zip(bindings, resources, strict=True)):
        capability = task_capabilities.CAPABILITIES.get(resource.capability_id)
        if capability is None or capability.kind != ResourceKind.DISK_FOLDER or not resource.selection.path:
            raise TaskRunStopped("resource_unavailable")
        entry = (
            saved[index]
            if index < len(saved)
            else {
                "binding": binding,
                "connection_id": resource.selection.resource_id,
                "provider": capability.provider,
                "folder": resource.selection.path,
                "status": "pending",
                "admitted": 0,
                "created": 0,
                "metadata_changed": 0,
                "pages": 0,
                "truncated": False,
                "objects": [],
            }
        )
        if (entry["provider"], entry["connection_id"], entry["folder"]) != (
            capability.provider,
            resource.selection.resource_id,
            resource.selection.path,
        ):
            raise TaskRunStopped("task_step_outcome_requires_review")
        if entry["status"] == "pending":
            entry = await _walk_folder(context, resource, step, binding, folders, entry, offset, maximum)
            offset = 0
        folders.append(entry)
        private = {"binding", "objects", "policy", "drive_files"}
        if entry["provider"] == "google_drive":
            private.add("folder")
        coverage.append({k: v for k, v in entry.items() if k not in private})
        if entry["status"] == "unavailable":
            denied = entry["error"] in {"policy_revoked", "reauthorization_required"}
            if denied or step.on_failure != "continue_partial":
                # Preserve the historic first failure code if every attempted
                # folder failed. The authorization flag still forces a hard stop.
                code = (
                    coverage[0]["error"]
                    if all(item["status"] == "unavailable" for item in coverage)
                    else entry["error"]
                )
                raise TaskStepUnavailable(code, coverage=tuple(coverage), authorization=denied)

    if all(entry["status"] == "unavailable" for entry in coverage):
        raise TaskStepUnavailable(coverage[0]["error"], coverage=tuple(coverage))

    total_admitted = sum(entry["admitted"] for entry in coverage)
    return StepOutput(
        output=coverage,
        count=total_admitted,
        coverage=tuple(coverage),
        evidence=folders,
        truncated=any(entry["truncated"] for entry in coverage),
    )
