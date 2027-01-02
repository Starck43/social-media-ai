"""Owner-bound metadata access and explicit verification of a selected Yandex folder.

Only the stored connection supplies the root, policy and credential.
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone

import httpx

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.policy import FileOperation, FolderRestriction, ReadOnlyFolderPolicy, _components
from app.integrations.file_workspace.yandex_disk import DiskPage, MetadataError, _disk_path, list_folder
from app.integrations.file_workspace.yandex_http import YandexMetadataClient
from app.models import WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.models.managers.yandex_disk_grant import LockedGrant, authorized_read
from app.utils.crypto import decrypt_secret

_MAX_RESTRICTIONS = 100
# One absolute budget for authorization, the bounded read and the lock wait. The
# transport has no timer of its own, so this value is the whole exchange deadline.
_TOTAL_TIMEOUT = 15.0


def _stored_policy(config: object) -> ReadOnlyFolderPolicy:
    """Strictly compile a trusted stored policy; malformed data denies access."""
    try:
        if not isinstance(config, dict):
            raise ValueError
        data = config.get("file_policy")
        if not isinstance(data, dict) or set(data) - {"write_consent", "picker_readonly_grant"} not in (
            {"version", "root", "restrictions"},
            {"version", "root", "restrictions", "epoch"},
        ):
            raise ValueError
        if data.get("write_consent", True) is not True:
            raise ValueError
        if "picker_readonly_grant" in data and (data["picker_readonly_grant"] is not True or "write_consent" in data):
            raise ValueError
        if type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["restrictions"], list):
            raise ValueError
        if len(data["restrictions"]) > _MAX_RESTRICTIONS:
            raise ValueError
        epoch = data.get("epoch", "")
        if "epoch" in data and (type(epoch) is not str or re.fullmatch(r"[0-9a-f]{32}", epoch) is None):
            raise ValueError
        restrictions = []
        for item in data["restrictions"]:
            if not isinstance(item, dict) or set(item) != {"path", "deny"} or not isinstance(item["deny"], list):
                raise ValueError
            denied = item["deny"]
            if len(denied) > 2 or any(type(value) is not str or value not in {"list", "read"} for value in denied):
                raise ValueError
            if len(set(denied)) != len(denied):
                raise ValueError
            restrictions.append(FolderRestriction(item["path"], frozenset(FileOperation(value) for value in denied)))
        return ReadOnlyFolderPolicy(data["root"], tuple(restrictions), epoch=epoch)
    except (ValueError, TypeError, KeyError):
        raise ConnectionDenied() from None


async def list_owned_folder(
    *,
    tenant_id: int,
    actor_id: int,
    connection_id: int,
    folder: str | None = None,
    client: httpx.AsyncClient | YandexMetadataClient | None = None,
    offset: int = 0,
    limit: int = 100,
    provider: str = "yandex_disk",
    before_read=None,
) -> DiskPage:
    """List an authorized page, renewing an expiring personal grant when needed.

    Only trusted application or test code can inject a client. Never take one
    from a request. By default the transport is pinned to the fixed endpoint.
    """
    return await _read_owned_folder(
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        folder=folder,
        client=client,
        offset=offset,
        limit=limit,
        provider=provider,
        verify_root=False,
        before_read=before_read,
    )


async def verify_yandex_root(*, tenant_id: int, actor_id: int, connection_id: int) -> None:
    """Check a manually saved OAuth token against its selected folder, without returning any listing."""
    await _read_owned_folder(
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        folder=None,
        client=None,
        offset=0,
        limit=1,
        provider="yandex_disk",
        verify_root=True,
    )


async def _read_owned_folder(
    *,
    tenant_id: int,
    actor_id: int,
    connection_id: int,
    folder: str | None,
    client: httpx.AsyncClient | YandexMetadataClient | None,
    offset: int,
    limit: int,
    provider: str,
    verify_root: bool,
    before_read=None,
) -> DiskPage:
    """Keep membership and connection locks across the bounded read and any verification write."""
    from app.integrations.file_workspace.mailru_webdav import list_mailru_folder

    methods = {"yandex_disk": "oauth_token", "mailru_cloud": "webdav_password"}
    if provider not in methods:
        raise ConnectionDenied()
    if client is None:
        client = YandexMetadataClient()

    @asynccontextmanager
    async def locked(group=None):
        async with async_session_maker() as session, session.begin():
            await _authorize(session, tenant_id, actor_id, write=verify_root, require_source_view=True)
            if group is not None:
                await group.lock(session, tenant_id, actor_id, connection_id)
            connection = await _connection(session, tenant_id, actor_id, connection_id)
            if (
                not connection.is_active
                or connection.state not in {"unverified", "verified"}
                or connection.provider_id != provider
                or connection.platform != provider
                or connection.auth_method != methods[provider]
                or (provider == "mailru_cloud" and connection.state != "verified")
                or connection.schema_version != CATALOG_VERSION
            ):
                raise ConnectionDenied()
            policy = _stored_policy(connection.config)
            # The root comes from the freshly loaded authorized connection, never
            # a posted tenant, URL or a previously cached policy.
            root = connection.config["file_policy"]["root"]
            if verify_root:
                if provider != "yandex_disk" or connection.state != "unverified" or folder is not None:
                    raise ConnectionDenied()
                # Match the OAuth picker: never enable the whole disk as a task source.
                if not _components(root) or len(root) > 1024:
                    raise MetadataError("select_subfolder")
            selected = root if folder is None else folder
            if not policy.permits(selected, FileOperation.LIST):
                raise ConnectionDenied()
            if before_read is not None:
                await before_read(session, connection)
            secret = await session.get(WorkspaceConnectionSecret, connection.id)
            if not secret or not secret.secret_encrypted:
                raise ConnectionDenied()
            try:
                token = decrypt_secret(secret.secret_encrypted)
            except (ValueError, RuntimeError, TypeError, AttributeError):
                raise ConnectionDenied() from None
            yield LockedGrant(
                connection,
                secret,
                token,
                (connection.account_key, connection.state, json.dumps(connection.config, sort_keys=True)),
                (connection, policy, selected, root),
            )

    async with authorized_read(locked) as (token, context):
        connection, policy, selected, root = context
        try:
            async with asyncio.timeout(_TOTAL_TIMEOUT):
                if provider == "mailru_cloud":
                    try:
                        account, password = json.loads(token)
                        if not isinstance(account, str) or not isinstance(password, str):
                            raise ValueError
                    except (ValueError, TypeError):
                        raise ConnectionDenied() from None
                    page = await list_mailru_folder(
                        account=account,
                        password=password,
                        folder=selected,
                        policy=policy,
                        offset=offset,
                        limit=limit,
                    )
                else:
                    page = await list_folder(
                        client, token=token, folder=selected, policy=policy, offset=offset, limit=limit
                    )
                if verify_root:
                    connection.state = "verified"
                    connection.checked_at = datetime.now(timezone.utc)
                return replace(
                    page, current_path=_disk_path(_components(selected)), root_path=_disk_path(_components(root))
                )
        except TimeoutError:
            raise MetadataError("provider_unavailable") from None
