"""Setup and encrypted storage for a personal read-only Yandex Disk connection."""

from __future__ import annotations

import secrets
import unicodedata
from datetime import datetime, timezone

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.policy import ReadOnlyFolderPolicy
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
    return await _create_folder_connection(
        tenant_id=tenant_id,
        actor_id=actor_id,
        label=label,
        root=root,
        secret=disk_grant if disk_grant is not None else token,
        provider="yandex_disk",
        method="oauth_token",
        verified=folder_verified,
    )


async def create_mailru_connection(*, tenant_id: int, actor_id: int, root: str, secret: str) -> dict:
    ReadOnlyFolderPolicy(root)
    return await _create_folder_connection(
        tenant_id=tenant_id,
        actor_id=actor_id,
        label="Облако Mail.ru",
        root=root,
        secret=secret,
        provider="mailru_cloud",
        method="webdav_password",
        verified=True,
    )


async def _create_folder_connection(
    *,
    tenant_id: int,
    actor_id: int,
    label: str,
    root: str,
    secret: str,
    provider: str,
    method: str,
    verified: bool,
) -> dict:
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=verified)
        connection = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform=provider,
            provider_id=provider,
            auth_method=method,
            schema_version=CATALOG_VERSION,
            label=label,
            account_key="file-conn:" + secrets.token_hex(16),
            config={"file_policy": {"version": 1, "root": root, "restrictions": []}},
            is_active=True,
            state="verified" if verified else "unverified",
            checked_at=datetime.now(timezone.utc) if verified else None,
        )
        session.add(connection)
        await session.flush()
        session.add(WorkspaceConnectionSecret(connection_id=connection.id, secret_encrypted=encrypt_secret(secret)))
        await session.flush()
        return {"id": connection.id, "label": connection.label, "root": root, "state": connection.state}
