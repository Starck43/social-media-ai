"""Setup and encrypted storage for a personal Yandex Disk connection."""

from __future__ import annotations

import secrets
import unicodedata
from datetime import datetime, timezone

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.policy import ReadOnlyFolderPolicy, _components, _within
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize
from app.services.connections.visibility import provider_allowed
from app.utils.crypto import encrypt_secret


class FolderConnectionInputError(ValueError):
    """Sanitized setup validation error; never includes a supplied value."""


def validate_yandex_folder(label: str, root: str) -> tuple[str, str]:
    if not isinstance(label, str):
        raise FolderConnectionInputError("invalid_label")
    label = label.strip()
    if len(label) > 100 or any(unicodedata.category(char).startswith("C") for char in label):
        raise FolderConnectionInputError("invalid_label")
    try:
        ReadOnlyFolderPolicy(root)
    except ValueError:
        raise FolderConnectionInputError("invalid_root") from None
    return label or "Яндекс.Диск", root


def validate_yandex_token(oauth_token: str) -> str:
    if not isinstance(oauth_token, str) or not 1 <= len(oauth_token) <= 2048:
        raise FolderConnectionInputError("invalid_token")
    if any(not 33 <= ord(char) <= 126 for char in oauth_token):
        raise FolderConnectionInputError("invalid_token")
    return oauth_token


def validate_yandex_folders(folders: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Canonicalize once before provider verification. Never accept overlapping mounts."""
    if not isinstance(folders, list) or not 1 <= len(folders) <= 10:
        raise FolderConnectionInputError("invalid_folders")
    selected = []
    paths = []
    for item in folders:
        if not isinstance(item, tuple) or len(item) != 2 or item[1] not in ("list", "read", "read_write"):
            raise FolderConnectionInputError("invalid_folders")
        path, access = item
        try:
            parts = _components(path)
        except ValueError:
            raise FolderConnectionInputError("invalid_root") from None
        root = "/" + "/".join(parts)
        if not parts or len(root) > 1024 or len(("disk:" + root).encode("utf-8")) > 2048:
            raise FolderConnectionInputError("invalid_root")
        if any(_within(parts, other) or _within(other, parts) for other in paths):
            raise FolderConnectionInputError("overlapping_folders")
        paths.append(parts)
        selected.append((root, access))
    return selected


async def create_yandex_connections(
    *,
    tenant_id: int,
    actor_id: int,
    folders: list[tuple[str, str]],
    oauth_token: str,
    disk_grant: str | None,
    write_grant: str | None = None,
) -> list[dict]:
    """Persist the consumed picker grants after the caller verified every root."""
    from app.models.managers.yandex_disk_grant import access_token, write_granted

    selected = validate_yandex_folders(folders)
    token = validate_yandex_token(oauth_token)
    if disk_grant is not None and (
        not isinstance(disk_grant, str) or write_granted(disk_grant) or access_token(disk_grant) != token
    ):
        raise FolderConnectionInputError("invalid_token")
    if any(access == "read_write" for _, access in selected):
        if not write_grant or not write_granted(write_grant) or not access_token(write_grant):
            raise FolderConnectionInputError("missing_write_consent")
    return await _create_folder_connections(
        write_grant=write_grant,
        tenant_id=tenant_id,
        actor_id=actor_id,
        label="Яндекс.Диск",
        folders=selected,
        secret=disk_grant if disk_grant is not None else token,
        provider="yandex_disk",
        method="oauth_token",
        verified=True,
    )


async def create_yandex_connection(
    *,
    tenant_id: int,
    actor_id: int,
    label: str,
    root: str,
    oauth_token: str,
    folder_verified: bool = False,
    disk_grant: str | None = None,
) -> dict:
    """Create a personal connection and selected read-only root.

    The caller owns user consent and CSRF. Authorization is rechecked from the
    database before writing. Only a caller that checked folder access may set
    folder_verified. The random internal account key allows distinct mounts.
    """
    label, root = validate_yandex_folder(label, root)
    token = validate_yandex_token(oauth_token)
    if disk_grant is not None:
        from app.models.managers.yandex_disk_grant import access_token, write_granted

        if not folder_verified or write_granted(disk_grant) or access_token(disk_grant) != token:
            raise FolderConnectionInputError("invalid_token")
    rows = await _create_folder_connections(
        tenant_id=tenant_id,
        actor_id=actor_id,
        label=label,
        folders=[(root, "read")],
        secret=disk_grant if disk_grant is not None else token,
        provider="yandex_disk",
        method="oauth_token",
        verified=folder_verified,
    )
    return rows[0]


async def create_mailru_connection(*, tenant_id: int, actor_id: int, root: str, secret: str) -> dict:
    ReadOnlyFolderPolicy(root)
    rows = await _create_folder_connections(
        tenant_id=tenant_id,
        actor_id=actor_id,
        label="Облако Mail.ru",
        folders=[(root, "read")],
        secret=secret,
        provider="mailru_cloud",
        method="webdav_password",
        verified=True,
    )
    return rows[0]


async def _create_folder_connections(
    *,
    tenant_id: int,
    actor_id: int,
    label: str,
    folders: list[tuple[str, str]],
    secret: str,
    provider: str,
    method: str,
    verified: bool,
    write_grant: str | None = None,
) -> list[dict]:
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=verified)
        if not await provider_allowed(session, actor_id, provider):
            raise ConnectionDenied()
        key = "file-conn:" + secrets.token_hex(16)
        mounts = []
        encrypted = {}
        for index, (root, access) in enumerate(folders):
            write = access == "read_write"
            if write not in encrypted:
                encrypted[write] = encrypt_secret(write_grant if write else secret)
            account_key = key if len(folders) == 1 else f"{key}:{index}"
            mounts.append((root, access, account_key, encrypted[write]))
        return await _insert_folder_connections(
            session,
            tenant_id=tenant_id,
            actor_id=actor_id,
            label=label,
            mounts=mounts,
            provider=provider,
            method=method,
            verified=verified,
        )


async def _insert_folder_connections(
    session, *, tenant_id, actor_id, label, mounts, provider, method, verified, picker_readonly_grant=False
):
    """Persist already verified mounts inside the caller's authorized transaction."""
    rows = []
    for root, access, account_key, ciphertext in mounts:
        restrictions = [{"path": root, "deny": ["read"]}] if access == "list" else []
        policy = {"version": 1, "root": root, "restrictions": restrictions}
        if access == "read_write":
            policy["write_consent"] = True
        elif picker_readonly_grant:
            policy["picker_readonly_grant"] = True
        connection = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform=provider,
            provider_id=provider,
            auth_method=method,
            schema_version=CATALOG_VERSION,
            label=label,
            account_key=account_key,
            config={"file_policy": policy},
            is_active=True,
            state="verified" if verified else "unverified",
            checked_at=datetime.now(timezone.utc) if verified else None,
        )
        session.add(connection)
        rows.append((connection, ciphertext))
    await session.flush()
    # Each mount has its own revocable row. Shared ciphertext lets the existing
    # rotation update only the mounts that still use that exact grant.
    for row, ciphertext in rows:
        session.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=ciphertext))
    await session.flush()
    return [
        {"id": row.id, "label": row.label, "root": row.config["file_policy"]["root"], "state": row.state}
        for row, _ in rows
    ]
