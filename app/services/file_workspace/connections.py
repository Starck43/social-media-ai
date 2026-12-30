"""Setup and encrypted storage for a personal read-only Yandex Disk connection."""

from __future__ import annotations

import secrets
import unicodedata
from datetime import datetime, timezone

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.policy import ReadOnlyFolderPolicy, _components, _within
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import _authorize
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
        if not isinstance(item, tuple) or len(item) != 2 or item[1] not in ("list", "read"):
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
) -> list[dict]:
    """Persist a single consumed picker grant after the caller verified every root."""
    from app.models.managers.yandex_disk_grant import access_token

    selected = validate_yandex_folders(folders)
    token = validate_yandex_token(oauth_token)
    if disk_grant is not None and (not isinstance(disk_grant, str) or access_token(disk_grant) != token):
        raise FolderConnectionInputError("invalid_token")
    return await _create_folder_connections(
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
        from app.models.managers.yandex_disk_grant import access_token

        if not folder_verified or access_token(disk_grant) != token:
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
) -> list[dict]:
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=verified)
        key = "file-conn:" + secrets.token_hex(16)
        rows = []
        for index, (root, access) in enumerate(folders):
            restrictions = [{"path": root, "deny": ["read"]}] if access == "list" else []
            connection = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=actor_id,
                platform=provider,
                provider_id=provider,
                auth_method=method,
                schema_version=CATALOG_VERSION,
                label=label,
                account_key=key if len(folders) == 1 else f"{key}:{index}",
                config={"file_policy": {"version": 1, "root": root, "restrictions": restrictions}},
                is_active=True,
                state="verified" if verified else "unverified",
                checked_at=datetime.now(timezone.utc) if verified else None,
            )
            session.add(connection)
            rows.append(connection)
        await session.flush()
        # Each root has its own revocable secret row. Equal ciphertext identifies
        # the exact grant generation when rotating this batch atomically.
        ciphertext = encrypt_secret(secret)
        for row in rows:
            session.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=ciphertext))
        await session.flush()
        return [
            {"id": row.id, "label": row.label, "root": root, "state": row.state}
            for row, (root, _) in zip(rows, folders)
        ]
