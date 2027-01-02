"""Encrypted Yandex Disk grants and single-use, owner-authorized rotation."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import time

from sqlalchemy import select

from app.core.config import settings
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.file_workspace.yandex_http import refresh_yandex_token
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.utils.crypto import encrypt_secret

# A manual token must contain only printable non-space ASCII.
_PREFIX = "yandex-disk-v1\n"
READ_SCOPE = "cloud_api:disk.read"
WRITE_SCOPE = "cloud_api:disk.write"
_RENEW_AFTER = 90 * 86400
_PENDING_SECONDS = 60
_GROUP_KEY = re.compile(r"(file-conn:[0-9a-f]{32})(?::(?:[0-9]|[0-9a-f]{16}))?")


def grant_group_key(account_key: str) -> str | None:
    match = _GROUP_KEY.fullmatch(account_key)
    return match[1] if match else None


def picker_oauth_grant(secret: str) -> bool:
    """A parsed envelope proves OAuth origin; a bare token may be manual."""
    return secret.startswith(_PREFIX) and bool(_decode(secret))


def disk_client(write: bool) -> tuple[str, str]:
    """Select one complete pair. Different scopes require different Yandex apps."""
    if not write:
        return settings.YANDEX_DISK_CLIENT_ID, settings.YANDEX_DISK_CLIENT_SECRET.get_secret_value()
    client_id = settings.YANDEX_DISK_WRITE_CLIENT_ID.strip()
    secret = settings.YANDEX_DISK_WRITE_CLIENT_SECRET.get_secret_value()
    other_clients = (
        settings.YANDEX_DISK_CLIENT_ID,
        settings.YANDEX_AUTH_CLIENT_ID,
        settings.YANDEX_MAIL_CLIENT_ID,
        settings.YANDEX_CALENDAR_CLIENT_ID,
    )
    if (
        not client_id
        or not secret.strip()
        or any(client_id.casefold() == other.strip().casefold() for other in other_clients)
    ):
        return "", ""
    return client_id, secret


def _token(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(not 33 <= ord(c) <= 126 for c in value):
        raise MetadataError("invalid_credentials")
    return value


def make_grant(payload: dict, client_id: str, *, write: bool = False) -> str:
    """Return plaintext for encryption. Omitted scope means the exact requested grant."""
    if write and (not client_id or client_id != disk_client(True)[0]):
        raise MetadataError("unexpected_client")
    if not isinstance(payload, dict):
        raise MetadataError("invalid_credentials")
    expected = {READ_SCOPE, WRITE_SCOPE} if write else {READ_SCOPE}
    scope = payload.get("scope", " ".join(expected))
    if not isinstance(scope, str) or set(scope.split()) != expected:
        raise MetadataError("unexpected_scope")
    access = _token(payload.get("access_token"))
    refresh = _token(payload["refresh_token"]) if "refresh_token" in payload else None
    if "expires_in" not in payload and refresh is None and not write:
        return access
    ttl = payload.get("expires_in")
    if type(ttl) is not int or not 1 <= ttl <= 2**31 - 1:
        raise MetadataError("invalid_credentials")
    now = time()
    return _PREFIX + json.dumps(
        dict(
            **({"write": True} if write else {}),
            access=access,
            refresh=refresh,
            client_id=_token(client_id),
            expires=now + ttl,
            renew=now + min(_RENEW_AFTER, ttl * 0.75),
        )
    )


def _decode(secret: str) -> dict:
    try:
        data = json.loads(secret[len(_PREFIX) :])
        if isinstance(data, dict):
            if set(data) == {"pending"} and type(data["pending"]) in (int, float):
                return data
            if (
                set(data) - {"write"} == {"access", "refresh", "client_id", "expires", "renew"}
                and data.get("write", True) is True
                and type(data["renew"]) in (int, float)
                and type(data["expires"]) in (int, float)
                and 0 < data["renew"] < data["expires"] < float("inf")
            ):
                _token(data["access"])
                _token(data["client_id"])
                if data["refresh"] is not None:
                    _token(data["refresh"])
                return data
    except (ValueError, RecursionError):
        pass
    raise MetadataError("invalid_credentials")


def write_granted(secret: str) -> bool:
    return secret.startswith(_PREFIX) and _decode(secret).get("write") is True


def access_token(secret: str) -> str:
    """Expose only a live access token to the picker, never the whole envelope."""
    if not secret.startswith(_PREFIX):
        return _token(secret)
    data = _decode(secret)
    if "pending" in data or time() >= data["expires"]:
        raise MetadataError("reauthorization_required")
    return data["access"]


@dataclass(slots=True, repr=False)
class _GrantGroup:
    """A single picker batch. Always acquire all connection locks before the target."""

    prefix: str
    members: tuple = ()

    async def lock(self, session, tenant_id, actor_id, connection_id):
        query = (
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == tenant_id,
                WorkspaceConnection.owner_user_id == actor_id,
                WorkspaceConnection.provider_id == "yandex_disk",
                WorkspaceConnection.platform == "yandex_disk",
                WorkspaceConnection.auth_method == "oauth_token",
                WorkspaceConnection.schema_version == CATALOG_VERSION,
                (
                    (WorkspaceConnection.account_key == self.prefix)
                    | WorkspaceConnection.account_key.startswith(f"{self.prefix}:", autoescape=True)
                ),
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.state == "verified",
            )
            .order_by(WorkspaceConnection.id)
            .with_for_update()
        )
        # The first snapshot may predate a folder added while waiting for
        # its donor lock. Include that mount before rotating the shared token.
        await session.scalars(query)
        rows = (await session.scalars(query)).all()
        ids = [row.id for row in rows]
        if connection_id not in ids:
            raise ConnectionDenied()
        # A separate statement sees the generation committed by a competing
        # renewal while this transaction was waiting for the connection locks.
        secrets = await session.scalars(
            select(WorkspaceConnectionSecret)
            .where(WorkspaceConnectionSecret.connection_id.in_(ids))
            .order_by(WorkspaceConnectionSecret.connection_id)
            .with_for_update()
        )
        by_id = {secret.connection_id: secret for secret in secrets}
        if connection_id not in by_id:
            raise ConnectionDenied()
        self.members = tuple((row, by_id[row.id]) for row in rows if row.id in by_id)


@dataclass(frozen=True, slots=True, repr=False)
class LockedGrant:
    """Valid only inside the caller's transaction, after every read guard passed."""

    connection: object
    secret: object
    plaintext: str
    binding: tuple
    read_context: object

    def check(self, binding, ciphertext):
        if self.binding != binding or self.secret.secret_encrypted != ciphertext:
            raise ConnectionDenied()

    def replace(self, group, ciphertext):
        members = group.members if group else ((self.connection, self.secret),)
        previous = self.secret.secret_encrypted
        for row, secret in members:
            # Never restore a disconnected row or overwrite a replacement grant.
            if secret.secret_encrypted == previous:
                secret.secret_encrypted = ciphertext
                if not ciphertext:
                    row.state = "reauth"


@asynccontextmanager
async def authorized_read(locked, *, renew=True):
    """Re-enter the exact read authorization after every transaction boundary.

    Never hold the connection lock over a refresh. A crash leaves a tombstone
    without a replayable token. Commit the new grant before the resource read,
    so a later listing failure cannot roll back a successful token rotation.
    """
    pending = None
    group = None
    while True:
        async with locked(group) as current:
            if group is not None and current.binding != binding:
                raise ConnectionDenied()
            if not current.plaintext.startswith(_PREFIX) or current.connection.provider_id != "yandex_disk":
                # Includes legacy tokens and the separate Mail.ru credential format.
                yield current.plaintext, current.read_context
                return
            data = _decode(current.plaintext)
            now = time()
            # Ordinary reads only lock the requested mount. Release that lock
            # before taking the whole batch in id order, then recheck every guard.
            if group is None and ("pending" in data or now >= data["renew"]):
                prefix = grant_group_key(current.connection.account_key)
                if prefix is not None:
                    binding = current.binding
                    group = _GrantGroup(prefix)
                    continue
            client_id, client_secret = disk_client(data.get("write", False))
            policy = current.connection.config["file_policy"]
            if "pending" in data:
                if 0 <= now - data["pending"] < _PENDING_SECONDS:
                    raise MetadataError("provider_unavailable")
                current.replace(group, "")
            elif data.get("write", False) != (
                policy.get("write_consent") is True or policy.get("picker_readonly_grant") is True
            ):
                raise ConnectionDenied()
            elif data["client_id"] != client_id:
                raise MetadataError("reauthorization_required")
            elif renew and data["refresh"] and now >= data["renew"]:
                if not client_secret:
                    raise MetadataError("provider_unavailable")
                binding = current.binding
                pending = encrypt_secret(_PREFIX + json.dumps({"pending": now}))
                current.replace(group, pending)
            elif now >= data["expires"]:
                if data["refresh"]:
                    # A post-download check must not rotate the pinned credential.
                    # Reject this result but leave the next fresh read able to renew.
                    raise MetadataError("reauthorization_required")
                current.replace(group, "")
            else:
                yield data["access"], current.read_context
                return
        break

    if pending is None:
        raise MetadataError("reauthorization_required")

    failure = "reauthorization_required"
    rotated = None
    try:
        payload = await refresh_yandex_token(
            refresh_token=data["refresh"], client_id=data["client_id"], client_secret=client_secret
        )
        if isinstance(payload, dict) and "expires_in" in payload:
            rotated = encrypt_secret(make_grant(payload, data["client_id"], write=data.get("write", False)))
    except MetadataError as error:
        if str(error) == "provider_unavailable":
            failure = "provider_unavailable"

    async with locked(group) as current:
        current.check(binding, pending)
        current.replace(group, rotated or "")
    if rotated is None:
        raise MetadataError(failure)

    async with locked() as current:
        current.check(binding, rotated)
        yield access_token(current.plaintext), current.read_context
