"""Browse and add Yandex folders using a verified owner's existing OAuth grant."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from contextlib import asynccontextmanager
from dataclasses import replace

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import is_bypass
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.policy import (
    FileOperation,
    FolderRestriction,
    ReadOnlyFolderPolicy,
    _components,
    _within,
)
from app.integrations.file_workspace.yandex_disk import DiskPage, MetadataError, _disk_path, list_folder
from app.integrations.file_workspace.yandex_http import YandexMetadataClient
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.models.managers.yandex_disk_grant import LockedGrant, authorized_read, grant_group_key, picker_oauth_grant
from app.services.connections.visibility import provider_allowed
from app.utils.crypto import decrypt_secret

from .connections import FolderConnectionInputError, _insert_folder_connections, validate_yandex_folders
from .folder_permissions import FolderPolicyConflict, policy_view
from .yandex_reader import _stored_policy

_PROVIDER = "yandex_disk"
_METHOD = "oauth_token"


def _mounts(tenant_id, actor_id):
    return select(WorkspaceConnection).where(
        WorkspaceConnection.tenant_id == tenant_id,
        WorkspaceConnection.owner_user_id == actor_id,
        WorkspaceConnection.provider_id == _PROVIDER,
        WorkspaceConnection.platform == _PROVIDER,
        WorkspaceConnection.auth_method == _METHOD,
        WorkspaceConnection.schema_version == CATALOG_VERSION,
        WorkspaceConnection.is_active.is_(True),
    )


def _revision(row, view):
    # Token rotation keeps folder authority. A policy edit or replacement
    # updates the view revision, and a different row cannot reuse this action.
    return hashlib.sha256(f"{row.id}:{row.account_key}:{view['revision']}".encode()).hexdigest()


def _plaintext(secret):
    if not secret or not secret.secret_encrypted:
        raise ConnectionDenied()
    try:
        plaintext = decrypt_secret(secret.secret_encrypted)
        if picker_oauth_grant(plaintext):
            return plaintext
    except (MetadataError, ValueError, RuntimeError, TypeError, AttributeError):
        pass
    raise ConnectionDenied()


async def _authorize_picker(session, tenant_id, actor_id):
    if is_bypass():
        raise ConnectionDenied()
    await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
    if not await provider_allowed(session, actor_id, _PROVIDER):
        raise ConnectionDenied()


async def yandex_picker_sources(*, tenant_id: int, actor_id: int) -> list[dict]:
    """Pick one visible donor per verified local grant group, without provider I/O."""
    async with async_session_maker() as session, session.begin():
        await _authorize_picker(session, tenant_id, actor_id)
        rows = (
            await session.execute(
                _mounts(tenant_id, actor_id)
                .add_columns(WorkspaceConnectionSecret)
                .outerjoin(WorkspaceConnectionSecret, WorkspaceConnectionSecret.connection_id == WorkspaceConnection.id)
                .order_by(WorkspaceConnection.id)
            )
        ).all()
        roots = {}
        sources = {}
        mounts = {}
        seen_grants = set()
        for row, secret in rows:
            key = grant_group_key(row.account_key)
            if key is None:
                continue
            try:
                policy = _stored_policy(row.config)
                stored_root = row.config["file_policy"]["root"]
            except (ConnectionDenied, ValueError):
                continue
            root = "/" + "/".join(_components(stored_root))
            roots.setdefault(key, []).append(root)
            list_allowed = policy.permits(stored_root, FileOperation.LIST)
            access = "none"
            if list_allowed:
                access = "list"
                if policy.permits(stored_root, FileOperation.READ):
                    access = "read_write" if row.config["file_policy"].get("write_consent") else "read"
            mounts.setdefault(key, []).append({"path": root, "id": row.id, "access": access, "state": row.state})
            if row.state != "verified" or not list_allowed:
                continue
            try:
                view = policy_view(row)
                _plaintext(secret)
            except ConnectionDenied:
                continue
            # One selection can hold distinct grants for read and write. Never
            # fail over across groups or retry the same replicated credential.
            generation = (key, secret.secret_encrypted)
            if generation in seen_grants:
                continue
            seen_grants.add(generation)
            action = {"id": row.id, "revision": _revision(row, view)}
            if key in sources:
                sources[key]["alternatives"].append(action)
            else:
                sources[key] = {**action, "root": root, "alternatives": []}
        return [{**source, "roots": roots[key], "mounts": mounts[key]} for key, source in sources.items()]


def _group_policy(rows, key):
    roots = []
    restrictions = []
    for row in rows:
        if grant_group_key(row.account_key) != key:
            continue
        policy = _stored_policy(row.config)
        file_policy = row.config["file_policy"]
        root = file_policy["root"]
        roots.append(_components(root))
        if not policy.permits(root, FileOperation.LIST):
            restrictions.append(FolderRestriction(root, frozenset({FileOperation.LIST})))
            continue
        restrictions.extend(
            FolderRestriction(rule["path"], frozenset({FileOperation.LIST}))
            for rule in file_policy["restrictions"]
            if "list" in rule["deny"]
        )
    return ReadOnlyFolderPolicy("/", tuple(restrictions)), roots


def _locked_picker(tenant_id, actor_id, connection_id, revision):
    @asynccontextmanager
    async def locked(group=None):
        async with async_session_maker() as session, session.begin():
            await _authorize_picker(session, tenant_id, actor_id)
            # Match bulk disconnect's id order. Save must recheck siblings and
            # write the new mounts while disconnect and renewal are excluded.
            query = (
                _mounts(tenant_id, actor_id)
                .order_by(WorkspaceConnection.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            await session.scalars(query)
            # If the first statement waited, its snapshot can omit mounts
            # just added by the previous holder of the donor lock.
            rows = (await session.scalars(query)).all()
            if connection_id not in {row.id for row in rows}:
                raise ConnectionDenied()
            if group is not None:
                await group.lock(session, tenant_id, actor_id, connection_id)
            row = await _connection(session, tenant_id, actor_id, connection_id)
            key = grant_group_key(row.account_key)
            view = policy_view(row)
            if key is None or row.state != "verified" or not view["list_allowed"]:
                raise ConnectionDenied()
            secret = await session.get(WorkspaceConnectionSecret, row.id)
            plaintext = _plaintext(secret)
            if _revision(row, view) != revision:
                raise FolderPolicyConflict("policy_changed")
            policy, roots = _group_policy(rows, key)
            yield LockedGrant(
                row, secret, plaintext, (row.id, key, revision), (session, row, secret, key, policy, roots)
            )

    return locked


async def browse_yandex_picker(
    *, tenant_id: int, actor_id: int, connection_id: int, revision: str, folder: str = "/", offset: int = 0
) -> DiskPage:
    """Return folder names only under the donor OAuth account."""
    try:
        path = _disk_path(_components(folder))
    except ValueError:
        raise FolderConnectionInputError("invalid_root") from None
    try:
        async with (
            asyncio.timeout(15),
            authorized_read(_locked_picker(tenant_id, actor_id, connection_id, revision)) as (
                token,
                (_, _, _, _, policy, _),
            ),
        ):
            page = await list_folder(YandexMetadataClient(), token=token, folder=path, policy=policy, offset=offset)
            return replace(
                page,
                items=tuple(item for item in page.items if item.kind == "dir"),
                current_path=path,
                root_path="disk:/",
            )
    except TimeoutError:
        raise MetadataError("provider_unavailable") from None


async def save_yandex_picker(
    *, tenant_id: int, actor_id: int, connection_id: int, revision: str, folders: list[tuple[str, str]]
) -> list[dict]:
    """Verify and save new list/read mounts in the source's renewable grant group."""
    selected = validate_yandex_folders(folders)
    if any(access == "read_write" for _, access in selected):
        raise FolderConnectionInputError("missing_write_consent")
    try:
        async with (
            asyncio.timeout(35),
            authorized_read(_locked_picker(tenant_id, actor_id, connection_id, revision)) as (
                token,
                (session, row, secret, key, policy, roots),
            ),
        ):
            for root, _ in selected:
                parts = _components(root)
                if any(_within(parts, existing) or _within(existing, parts) for existing in roots):
                    raise FolderConnectionInputError("overlapping_folders")
            slots = asyncio.Semaphore(3)

            async def verify(root):
                async with slots:
                    await list_folder(YandexMetadataClient(), token=token, folder=root, policy=policy, limit=1)

            # Each provider request must complete before the transaction ends.
            results = await asyncio.gather(*(verify(root) for root, _ in selected), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            mounts = [
                (root, access, f"{key}:{secrets.token_hex(8)}", secret.secret_encrypted) for root, access in selected
            ]
            return await _insert_folder_connections(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                label="Яндекс.Диск",
                mounts=mounts,
                provider=_PROVIDER,
                method=_METHOD,
                verified=True,
                picker_readonly_grant=bool(
                    row.config["file_policy"].get("picker_readonly_grant")
                    or row.config["file_policy"].get("write_consent")
                ),
            )
    except TimeoutError:
        raise MetadataError("provider_unavailable") from None
