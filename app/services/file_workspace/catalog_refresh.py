"""Internal, bounded bridge from the existing owner-authorized reader to catalog.

No default transport, browser metadata input, recursive scan or runtime job is
registered. The caller owns the application-controlled client and scan scheduling.
Production UI refresh must wait for the P8-T34 transport/route integration review.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.integrations.file_workspace.yandex_disk import DiskItem
from app.models.managers.file_catalog_manager import (
    CLOUD_DISK_PROVIDERS,
    CatalogInputError,
    CatalogScanChanged,
    FileCatalogManager,
)
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.yandex_reader import list_owned_folder


async def refresh_catalog_page(
    *,
    tenant_id: int,
    actor_id: int,
    connection_id: int,
    folder: str,
    client: Any,
    offset: int = 0,
    limit: int = 100,
    provider: str = "yandex_disk",
    include_admitted: bool = False,
    previous: DiskItem | None = None,
    before_read=None,
    on_admitted=None,
) -> dict:
    """Read/admit exactly one page, rechecking policy before and after the read.

    The required client is supplied by trusted application code, never by a web
    form. No provider-wide traversal and no deletion inference from an empty or
    truncated page. A changed/revoked policy after the read denies persistence.
    Cursor values are continuation hints, not snapshot or sync-completion proof.
    """
    if client is None or type(offset) is not int or not 0 <= offset <= 1_000_000:
        raise CatalogInputError("invalid_page")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise CatalogInputError("invalid_page")
    if provider not in CLOUD_DISK_PROVIDERS:
        raise ConnectionDenied()
    catalog = FileCatalogManager()
    ticket = await catalog.begin_page(
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        folder=folder,
        provider=provider,
    )
    page = await list_owned_folder(
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        folder=ticket.folder,
        client=client,
        offset=offset,
        limit=limit,
        provider=provider,
        before_read=before_read,
    )
    if previous is not None:
        # The same provider response must contain the verified boundary and
        # the unread rows. Never re-admit or count the overlapping item.
        if not page.items or page.items[0] != previous:
            raise CatalogScanChanged()
        page = replace(page, items=page.items[1:])
    result = await catalog.admit_page(
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        ticket=ticket,
        page=page,
        provider=provider,
        include_admitted=include_admitted,
        on_admitted=on_admitted,
    )
    return {**result, "next_offset": page.next_offset, "truncated": page.truncated}
