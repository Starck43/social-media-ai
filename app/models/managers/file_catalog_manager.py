"""Private bounded catalog authority; no provider or browser input adapter.

All entry points recheck the actor, owner, active connection, selected root and
saved restrictions. Connection locks serialize admissions with revoke/policy edits.
No operator bypass, generic CRUD, implicit sharing or local-only persistence.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.catalog_traversal import active_folder, advance_traversal
from app.integrations.file_workspace.original_open import OriginalOpenContext, context_live
from app.integrations.file_workspace.policy import FileOperation, _components
from app.integrations.file_workspace.yandex_disk import DiskItem, DiskPage
from app.models import (
    FileCatalogObject,
    FileCatalogObservation,
    FileCatalogScan,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
)
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.services.file_workspace.yandex_reader import _stored_policy

MAX_PAGE = 100
MAX_OBJECTS = 10_000
MAX_OBSERVATIONS = 32
TICKET_TTL = timedelta(seconds=60)


class CatalogInputError(ValueError):
    """Sanitized internal input error; never echo paths or provider payloads."""


class CatalogCapacityError(ValueError):
    """Explicit bounded storage stop; never evict observations silently."""


class CatalogScanChanged(Exception):
    """A folder scan claim expired or was replaced before admission."""


def _path(value):
    path = "disk:/" + "/".join(_components(value))
    if len(path.encode("utf-8")) > 2048:
        raise ValueError
    return path


def _key(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _search_key(value):
    """NFKC casefold independent of the PostgreSQL cluster locale.

    Keep the 0125 backfill algorithm in sync. Original names stay unchanged.
    """
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", value).casefold())


def _policy_key(config):
    return _key(json.dumps(config, sort_keys=True, ensure_ascii=True, separators=(",", ":")))


def _bounded_int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise CatalogInputError("invalid_page")
    return value


@dataclass(frozen=True)
class CatalogScanClaim:
    """Trusted internal scan lease, never accepted as browser input."""

    scan_token: str
    lease_token: str
    offset: int
    page_size: int


@dataclass(frozen=True)
class CatalogPageTicket:
    """Internal admission context, never a bearer permission or browser input.

    Issued before a provider read; a changed policy or expired ticket denies
    admission. Ordering prevents a late earlier read from overwriting newer data.
    Caller must supply the actual page obtained for this exact request.
    """

    tenant_id: int
    actor_id: int
    connection_id: int
    folder: str
    policy_key: str
    issued_at: datetime


def _visible_paths(column, config):
    root = _path(config["file_policy"]["root"])

    def within(folder):
        # Escape LIKE metacharacters: filenames/root segments are not SQL patterns.
        return or_(column == folder, column.startswith(folder.rstrip("/") + "/", autoescape=True))

    conditions = [within(root)]
    for item in config["file_policy"]["restrictions"]:
        if "list" in item["deny"]:
            conditions.append(~within(_path(item["path"])))
    return and_(*conditions)


CLOUD_DISK_PROVIDERS = {
    "yandex_disk": ("oauth_token", frozenset({"unverified", "verified"})),
    "mailru_cloud": ("webdav_password", frozenset({"verified"})),
}


def _cloud_policy(connection, *, provider: str | None = "yandex_disk"):
    spec = CLOUD_DISK_PROVIDERS.get(connection.provider_id)
    if (
        not connection.is_active
        or spec is None
        or (provider is not None and connection.provider_id != provider)
        or connection.platform != connection.provider_id
        or connection.auth_method != spec[0]
        or connection.state not in spec[1]
        or connection.schema_version != CATALOG_VERSION
        # Future local/company policy cannot silently enter this cloud catalog.
        or not isinstance(connection.config, dict)
        or set(connection.config) != {"file_policy"}
    ):
        raise ConnectionDenied()
    policy = _stored_policy(connection.config)
    try:
        root = _path(connection.config["file_policy"]["root"])
        for rule in connection.config["file_policy"]["restrictions"]:
            _path(rule["path"])
    except ValueError:
        raise ConnectionDenied() from None
    return policy, root


@asynccontextmanager
async def _owned(tenant_id, actor_id, connection_id, *, provider: str | None = "yandex_disk", grant_group=None):
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, require_source_view=True)
        if grant_group is not None:
            await grant_group.lock(session, tenant_id, actor_id, connection_id)
        connection = await _connection(session, tenant_id, actor_id, connection_id)
        policy, root = _cloud_policy(connection, provider=provider)
        secret_present = await session.scalar(
            select(WorkspaceConnectionSecret.connection_id).where(
                WorkspaceConnectionSecret.connection_id == connection.id,
                WorkspaceConnectionSecret.secret_encrypted != "",
            )
        )
        if secret_present is None:
            raise ConnectionDenied()
        yield session, connection, policy, _key(root)


_LIFECYCLE_FRESHNESS = {
    "present": "metadata_observed",
    "missing": "missing_in_last_scan",
    "stale": "stale_parent_missing",
}


def _object_dict(row):
    lifecycle_state = getattr(row, "lifecycle_state", "present")
    return {
        "id": row.id,
        "name": row.name,
        "path": row.path,
        "kind": row.kind,
        "observed_at": row.observed_at,
        "observation_number": row.observation_number,
        "identity_kind": "path",
        "freshness": _LIFECYCLE_FRESHNESS.get(lifecycle_state, "metadata_observed"),
        "lifecycle_state": lifecycle_state,
        "reconciled_at": getattr(row, "reconciled_at", None),
        "missing_since": getattr(row, "missing_since", None),
        "content_version_known": False,
        "content_available": False,
        "original_open_available": False,
    }


class FileCatalogManager:
    async def connections(self, *, tenant_id, actor_id):
        """At most 100 currently available personal cloud mounts, no secret/config.

        This selector does not verify a live provider or certify synchronization.
        Every later list/detail/admission independently rechecks current authority.
        """
        async with async_session_maker() as session, session.begin():
            await _authorize(session, tenant_id, actor_id, require_source_view=True)
            rows = (
                await session.scalars(
                    select(WorkspaceConnection)
                    .join(WorkspaceConnectionSecret, WorkspaceConnectionSecret.connection_id == WorkspaceConnection.id)
                    .where(
                        WorkspaceConnection.tenant_id == tenant_id,
                        WorkspaceConnection.owner_user_id == actor_id,
                        WorkspaceConnection.provider_id == "yandex_disk",
                        WorkspaceConnection.platform == "yandex_disk",
                        WorkspaceConnection.auth_method == "oauth_token",
                        WorkspaceConnection.schema_version == CATALOG_VERSION,
                        WorkspaceConnection.is_active.is_(True),
                        WorkspaceConnection.state.in_(("unverified", "verified")),
                        WorkspaceConnectionSecret.secret_encrypted != "",
                    )
                    .order_by(WorkspaceConnection.id)
                    .limit(100)
                    .with_for_update(of=WorkspaceConnection)
                )
            ).all()
            result = []
            for row in rows:
                try:
                    policy, root = _cloud_policy(row)
                    if not policy.permits(root, FileOperation.LIST):
                        continue
                except ConnectionDenied:
                    continue
                result.append({"id": row.id, "label": row.label, "root": root})
            return result

    async def begin_page(self, *, tenant_id, actor_id, connection_id, folder, provider: str = "yandex_disk"):
        """Authorize an internal read's context; this does not contact a provider."""
        async with _owned(tenant_id, actor_id, connection_id, provider=provider) as (_, connection, policy, __):
            try:
                folder = _path(folder)
            except ValueError:
                raise ConnectionDenied() from None
            if not policy.permits(folder, FileOperation.LIST):
                raise ConnectionDenied()
            return CatalogPageTicket(
                tenant_id, actor_id, connection_id, folder, _policy_key(connection.config), datetime.now(timezone.utc)
            )

    async def admit_page(
        self,
        *,
        tenant_id,
        actor_id,
        connection_id,
        ticket,
        page,
        _scan_claim=None,
        provider: str = "yandex_disk",
        include_admitted: bool = False,
        on_admitted=None,
    ):
        """Atomically admit one trusted metadata page; reconcile absence only on exhausted scan.

        DiskPage carries no stable ID/version/size. An unchanged replay updates
        no observation count and downloads no bytes. This is an internal adapter
        boundary, not a route accepting user-supplied metadata or page tickets.
        """
        if type(ticket) is not CatalogPageTicket or (ticket.tenant_id, ticket.actor_id, ticket.connection_id) != (
            tenant_id,
            actor_id,
            connection_id,
        ):
            raise ConnectionDenied()
        now = datetime.now(timezone.utc)
        if (
            not isinstance(ticket.issued_at, datetime)
            or ticket.issued_at.tzinfo is None
            or not now - TICKET_TTL <= ticket.issued_at <= now
        ):
            raise ConnectionDenied()
        if type(page) is not DiskPage or type(page.items) is not tuple or len(page.items) > MAX_PAGE:
            raise CatalogInputError("invalid_page")
        if type(page.truncated) is not bool or (
            page.next_offset is not None
            and (type(page.next_offset) is not int or not 0 <= page.next_offset <= 1_000_000)
        ):
            raise CatalogInputError("invalid_page")
        try:
            folder = _components(ticket.folder)
            prepared = {}
            for item in page.items:
                if type(item) is not DiskItem or item.kind not in {"file", "dir"}:
                    raise ValueError
                path = _path(item.path)
                parts = _components(path)
                if len(parts) != len(folder) + 1 or parts[:-1] != folder or item.name != parts[-1]:
                    raise ValueError
                if len(item.name) > 500 or path in prepared:
                    raise ValueError
                prepared[path] = item
        except (ValueError, TypeError, AttributeError):
            raise CatalogInputError("invalid_page") from None
        async with _owned(tenant_id, actor_id, connection_id, provider=provider) as (
            session,
            connection,
            policy,
            root_key,
        ):
            if _policy_key(connection.config) != ticket.policy_key or not policy.permits(
                ticket.folder, FileOperation.LIST
            ):
                raise ConnectionDenied()
            scan = None
            if _scan_claim is not None:
                if type(_scan_claim) is not CatalogScanClaim:
                    raise CatalogScanChanged()
                scan = await session.scalar(
                    select(FileCatalogScan).where(
                        FileCatalogScan.tenant_id == tenant_id, FileCatalogScan.connection_id == connection_id
                    )
                )
                try:
                    scan_folder = active_folder(scan.folder, scan.traversal) if scan is not None else None
                except (ValueError, TypeError):
                    raise CatalogScanChanged() from None
                if (
                    scan is None
                    or scan.actor_id != actor_id
                    or scan.policy_key != ticket.policy_key
                    or scan_folder != ticket.folder
                    or scan.state not in {"partial", "error"}
                    or scan.scan_token != _scan_claim.scan_token
                    or scan.lease_token != _scan_claim.lease_token
                    or scan.lease_until is None
                    or scan.lease_until <= datetime.now(timezone.utc)
                    or scan.next_offset != _scan_claim.offset
                    or scan.page_size != _scan_claim.page_size
                ):
                    raise CatalogScanChanged()
                if (
                    len(page.items) > scan.page_size
                    or (page.truncated and page.next_offset is not None)
                    or (page.next_offset is not None and page.next_offset != scan.next_offset + scan.page_size)
                ):
                    raise CatalogInputError("invalid_page")
            # Filter before loading/storing data; a hidden child's existence is not returned.
            prepared = {p: i for p, i in prepared.items() if policy.permits(p, FileOperation.LIST)}
            keys = [_key(path) for path in prepared]
            rows = (
                await session.scalars(
                    select(FileCatalogObject).where(
                        FileCatalogObject.tenant_id == tenant_id,
                        FileCatalogObject.connection_id == connection_id,
                        FileCatalogObject.root_key == root_key,
                        FileCatalogObject.path_key.in_(keys),
                    )
                )
            ).all()
            existing = {row.path: row for row in rows}
            count = await session.scalar(
                select(func.count())
                .select_from(FileCatalogObject)
                .where(
                    FileCatalogObject.tenant_id == tenant_id,
                    FileCatalogObject.connection_id == connection_id,
                )
            )
            if count + sum(path not in existing for path in prepared) > MAX_OBJECTS:
                raise CatalogCapacityError("catalog_quota")
            created = changed = 0
            observations = []
            scan_token = scan.scan_token if scan is not None else None
            for path, item in prepared.items():
                row = existing.get(path)
                if row is not None and (
                    row.observed_at > ticket.issued_at
                    or (
                        row.observed_at == ticket.issued_at
                        and (scan_token is None or row.last_scan_token == scan_token)
                    )
                ):
                    if on_admitted is not None:
                        # The newer row cannot attest to what this page observed.
                        raise CatalogInputError("stale_page")
                    continue
                different = row is None or (row.name, row.kind) != (item.name, item.kind)
                if row is None:
                    row = FileCatalogObject(
                        tenant_id=tenant_id,
                        connection_id=connection_id,
                        root_key=root_key,
                        path_key=_key(path),
                        path=path,
                        name=item.name,
                        name_search=_search_key(item.name),
                        kind=item.kind,
                        observation_number=1,
                        observed_at=ticket.issued_at,
                        lifecycle_state="present",
                        reconciled_at=ticket.issued_at if scan_token is not None else None,
                        missing_since=None,
                        last_scan_token=scan_token,
                    )
                    session.add(row)
                    await session.flush()
                    created += 1
                else:
                    if different:
                        if row.observation_number >= MAX_OBSERVATIONS:
                            raise CatalogCapacityError("observation_quota")
                        row.observation_number += 1
                        changed += 1
                    row.name, row.name_search, row.kind, row.observed_at = (
                        item.name,
                        _search_key(item.name),
                        item.kind,
                        ticket.issued_at,
                    )
                    row.lifecycle_state = "present"
                    row.missing_since = None
                    if scan_token is not None:
                        row.last_scan_token = scan_token
                        row.reconciled_at = ticket.issued_at
                if on_admitted is not None:
                    observations.append((row.id, row.observation_number))
                if different:
                    session.add(
                        FileCatalogObservation(
                            tenant_id=tenant_id,
                            object_id=row.id,
                            number=row.observation_number,
                            name=item.name,
                            kind=item.kind,
                            observed_at=ticket.issued_at,
                        )
                    )
            result = {"created": created, "metadata_changed": changed}
            if include_admitted:
                result["admitted"] = len(prepared)
            if scan is not None:
                if scan.traversal is not None:
                    scan.traversal, scan.next_offset, scan.state = advance_traversal(
                        scan.folder,
                        scan.traversal,
                        [path for path, item in prepared.items() if item.kind == "dir"],
                        page.next_offset,
                        page.truncated,
                    )
                elif page.truncated:
                    scan.state = "limited"
                elif page.next_offset is None:
                    scan.state = "exhausted"
                else:
                    scan.next_offset, scan.state = page.next_offset, "partial"
                if scan.state == "exhausted":
                    await self._reconcile_exhausted_scan(
                        session,
                        tenant_id=tenant_id,
                        connection_id=connection_id,
                        root_key=root_key,
                        connection_config=connection.config,
                        scan=scan,
                        reconciled_at=ticket.issued_at,
                    )
                scan.error_code = scan.lease_token = scan.lease_until = None
                result["scan"] = {
                    "state": scan.state,
                    "error_code": None,
                    "next_offset": scan.next_offset if scan.state == "partial" else None,
                }
            if on_admitted is not None:
                # A task must never commit the catalog observations without its
                # claim-fenced continuation, or advance past an uncommitted page.
                await on_admitted(session, connection, result, page, observations)
            return result

    async def _reconcile_exhausted_scan(
        self,
        session,
        *,
        tenant_id: int,
        connection_id: int,
        root_key: str,
        connection_config: dict,
        scan: FileCatalogScan,
        reconciled_at: datetime,
    ) -> None:
        """Mark unobserved visible entries in a completely scanned scope as missing/stale.

        Called only inside the locked connection transaction when a scan ends in
        ``exhausted`` state. Partial, errored, limited, or policy-denied paths are
        never marked absent.
        """
        prefix = scan.folder.rstrip("/") + "/"
        rows = (
            await session.scalars(
                select(FileCatalogObject)
                .where(
                    FileCatalogObject.tenant_id == tenant_id,
                    FileCatalogObject.connection_id == connection_id,
                    FileCatalogObject.root_key == root_key,
                    FileCatalogObject.path.startswith(prefix, autoescape=True),
                    _visible_paths(FileCatalogObject.path, connection_config),
                )
                .with_for_update()
            )
        ).all()
        recursive = scan.traversal is not None
        present_dirs = set()
        if not recursive:
            for row in rows:
                rel = row.path[len(prefix) :]
                if "/" not in rel and row.kind == "dir" and row.last_scan_token == scan.scan_token:
                    present_dirs.add(row.path)
        for row in rows:
            if row.last_scan_token == scan.scan_token:
                row.reconciled_at = reconciled_at
                continue
            if row.observed_at > reconciled_at:
                continue
            rel = row.path[len(prefix) :]
            if not rel:
                continue
            if recursive or "/" not in rel:
                target_state = "missing"
            else:
                top_dir = prefix + rel.split("/", 1)[0]
                if top_dir in present_dirs:
                    continue
                if row.lifecycle_state == "missing":
                    row.reconciled_at = reconciled_at
                    continue
                target_state = "stale"
            if row.lifecycle_state != target_state:
                row.lifecycle_state = target_state
                if row.missing_since is None:
                    row.missing_since = reconciled_at
            row.reconciled_at = reconciled_at

    async def list_page(self, *, tenant_id, actor_id, connection_id, query="", after=0, limit=50, lifecycle=None):
        _bounded_int(after, 0, 2_147_483_647)
        _bounded_int(limit, 1, MAX_PAGE)
        if not isinstance(query, str) or len(query) > 200 or any(ord(c) < 32 for c in query):
            raise CatalogInputError("invalid_query")
        if lifecycle is not None and lifecycle not in ("present", "missing", "stale"):
            raise CatalogInputError("invalid_query")
        async with _owned(tenant_id, actor_id, connection_id, provider=None) as (session, connection, _, root_key):
            stmt = select(FileCatalogObject).where(
                FileCatalogObject.tenant_id == tenant_id,
                FileCatalogObject.connection_id == connection_id,
                FileCatalogObject.root_key == root_key,
                FileCatalogObject.id > after,
                _visible_paths(FileCatalogObject.path, connection.config),
            )
            if lifecycle is not None:
                stmt = stmt.where(FileCatalogObject.lifecycle_state == lifecycle)
            if query.strip():
                stmt = stmt.where(FileCatalogObject.name_search.contains(_search_key(query.strip()), autoescape=True))
            rows = (await session.scalars(stmt.order_by(FileCatalogObject.id).limit(limit))).all()
            return {
                "items": [_object_dict(row) for row in rows],
                # A hint, not a leaked total/count; an extra empty page is safe.
                "next_after": rows[-1].id if len(rows) == limit else None,
            }

    async def detail(self, *, tenant_id, actor_id, connection_id, object_id):
        if type(object_id) is not int or not 1 <= object_id <= 2_147_483_647:
            raise ConnectionDenied()
        async with _owned(tenant_id, actor_id, connection_id, provider=None) as (session, connection, _, root_key):
            row = await session.scalar(
                select(FileCatalogObject).where(
                    FileCatalogObject.tenant_id == tenant_id,
                    FileCatalogObject.connection_id == connection_id,
                    FileCatalogObject.root_key == root_key,
                    FileCatalogObject.id == object_id,
                    _visible_paths(FileCatalogObject.path, connection.config),
                )
            )
            if row is None:
                raise ConnectionDenied()
            history = (
                await session.scalars(
                    select(FileCatalogObservation)
                    .where(
                        FileCatalogObservation.tenant_id == tenant_id,
                        FileCatalogObservation.object_id == row.id,
                    )
                    .order_by(FileCatalogObservation.number.desc())
                    .limit(MAX_OBSERVATIONS)
                )
            ).all()
            result = _object_dict(row)
            result["observations"] = [
                {"number": item.number, "name": item.name, "kind": item.kind, "observed_at": item.observed_at}
                for item in history
            ]
            return result

    async def _original_context(self, *, tenant_id, actor_id, connection_id, object_id, previous=None):
        """Authorize an internal current-file resolver, not historical content.

        Keep provider work outside this transaction; repeat every guard at handoff.
        The context is never a substitute for current authority or a public token.
        """
        if type(object_id) is not int or not 1 <= object_id <= 2_147_483_647:
            raise ConnectionDenied()
        async with _owned(tenant_id, actor_id, connection_id) as (session, connection, policy, root_key):
            row = await session.scalar(
                select(FileCatalogObject).where(
                    FileCatalogObject.tenant_id == tenant_id,
                    FileCatalogObject.connection_id == connection_id,
                    FileCatalogObject.root_key == root_key,
                    FileCatalogObject.id == object_id,
                    FileCatalogObject.kind == "file",
                    FileCatalogObject.lifecycle_state == "present",
                    _visible_paths(FileCatalogObject.path, connection.config),
                )
            )
            if row is None or not policy.permits(row.path, FileOperation.READ):
                raise ConnectionDenied()
            current = OriginalOpenContext(
                tenant_id=tenant_id,
                actor_id=actor_id,
                connection_id=connection_id,
                object_id=object_id,
                path=row.path,
                root_key=root_key,
                policy_key=_policy_key(connection.config),
                credential_key=_key(
                    json.dumps(
                        [
                            connection.account_key,
                            await session.scalar(
                                select(WorkspaceConnectionSecret.secret_encrypted).where(
                                    WorkspaceConnectionSecret.connection_id == connection.id
                                )
                            ),
                        ],
                        ensure_ascii=True,
                    )
                ),
                observation_number=row.observation_number,
                issued_at=datetime.now(timezone.utc) if previous is None else previous.issued_at,
            )
            if previous is not None and (not context_live(previous) or previous != current):
                raise ConnectionDenied()
            return current

    async def prepare_original(self, *, tenant_id, actor_id, connection_id, object_id):
        """Prepare only from an opaque catalog ID; no URL/path accepted."""
        return await self._original_context(
            tenant_id=tenant_id, actor_id=actor_id, connection_id=connection_id, object_id=object_id
        )

    async def check_original(self, *, tenant_id, actor_id, connection_id, object_id, context):
        """Reject expired, foreign, revoked or changed internal contexts."""
        if not context_live(context):
            raise ConnectionDenied()
        await self._original_context(
            tenant_id=tenant_id, actor_id=actor_id, connection_id=connection_id, object_id=object_id, previous=context
        )
