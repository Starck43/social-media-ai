"""Bounded read-only ``disk.list_folder`` runtime operation for canonical tasks.

Walks pages through ``catalog_refresh.refresh_catalog_page`` so every page
rechecks ownership, active connection state, folder policy and catalog quota.
Provider selection goes through one explicit factory registry keyed on the
admitted capability's provider rather than a branching provider chain.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from app.integrations.catalog import task_capabilities
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.file_workspace.yandex_http import YandexMetadataClient
from app.models.managers.file_catalog_manager import CatalogCapacityError, CatalogInputError
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.catalog_refresh import refresh_catalog_page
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


async def _walk_folder(context, resource, max_items: int) -> dict[str, Any]:
    capability = task_capabilities.CAPABILITIES.get(resource.capability_id)
    folder = resource.selection.path
    if capability is None or capability.kind != ResourceKind.DISK_FOLDER or not folder:
        return {
            "connection_id": resource.selection.resource_id,
            "provider": capability.provider if capability is not None else None,
            "folder": folder,
            "status": "unavailable",
            "error": "folder_unavailable",
            "admitted": 0,
            "created": 0,
            "metadata_changed": 0,
            "pages": 0,
            "truncated": False,
        }
    factory = DISK_PROVIDER_FACTORIES.get(capability.provider)
    if factory is None:
        return {
            "connection_id": resource.selection.resource_id,
            "provider": capability.provider,
            "folder": folder,
            "status": "unavailable",
            "error": "provider_unavailable",
            "admitted": 0,
            "created": 0,
            "metadata_changed": 0,
            "pages": 0,
            "truncated": False,
        }

    provider_client = factory()
    offset = 0
    remaining = max_items
    admitted = 0
    created = 0
    metadata_changed = 0
    pages = 0
    truncated = False

    try:
        while remaining > 0:
            page_limit = min(_MAX_PAGE_SIZE, remaining)
            page = await refresh_catalog_page(
                tenant_id=context.tenant_id,
                actor_id=context.principal_id,
                connection_id=resource.selection.resource_id,
                folder=folder,
                client=provider_client.client,
                offset=offset,
                limit=page_limit,
                provider=provider_client.provider,
                include_admitted=True,
            )
            pages += 1
            page_created = int(page["created"])
            page_changed = int(page["metadata_changed"])
            page_admitted = int(page["admitted"]) if "admitted" in page else page_created + page_changed
            created += page_created
            metadata_changed += page_changed
            admitted += page_admitted
            next_offset = page["next_offset"]
            page_truncated = bool(page["truncated"])

            if next_offset is None:
                truncated = page_truncated
                break
            if type(next_offset) is not int or next_offset <= offset:
                truncated = True
                break
            consumed = max(page_admitted, next_offset - offset)
            remaining -= min(remaining, consumed)
            if remaining <= 0:
                truncated = True
                break
            offset = next_offset
    except (CatalogCapacityError, ConnectionDenied, CatalogInputError, MetadataError) as error:
        return {
            "connection_id": resource.selection.resource_id,
            "provider": capability.provider,
            "folder": folder,
            "status": "unavailable",
            "error": _bounded_disk_error(error),
            "admitted": admitted,
            "created": created,
            "metadata_changed": metadata_changed,
            "pages": pages,
            "truncated": truncated or pages > 0,
        }

    return {
        "connection_id": resource.selection.resource_id,
        "provider": capability.provider,
        "folder": folder,
        "status": "done",
        "admitted": admitted,
        "created": created,
        "metadata_changed": metadata_changed,
        "pages": pages,
        "truncated": truncated,
    }


async def list_disk_folder(_session, context, step, _inputs, resources) -> StepOutput:
    """Refresh catalog metadata for every admitted disk folder binding on the step."""
    from app.services.task_run_worker import TaskStepUnavailable

    max_items = _step_max_items(step)
    if not resources:
        raise TaskStepUnavailable("select_resource")

    coverage = []
    for resource in resources:
        entry = await _walk_folder(context, resource, max_items)
        coverage.append(entry)
        if entry["status"] == "unavailable" and step.on_failure != "continue_partial":
            raise TaskStepUnavailable(entry["error"], coverage=tuple(coverage))

    if all(entry["status"] == "unavailable" for entry in coverage):
        raise TaskStepUnavailable(coverage[0]["error"], coverage=tuple(coverage))

    total_admitted = sum(entry["admitted"] for entry in coverage)
    return StepOutput(output=coverage, count=total_admitted, coverage=tuple(coverage))
