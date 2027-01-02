"""Owner-only restrictive policy edits, serialized with readers and scan admission."""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

from app.core.database import async_session_maker
from app.integrations.file_workspace.policy import FileOperation, _components
from app.models import ActionAuditEvent, WorkspaceConnectionSecret
from app.models.managers.file_catalog_manager import _cloud_policy, _policy_key
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.services.file_workspace.folder_picker import PendingFolder
from app.utils.crypto import decrypt_secret, encrypt_secret


class FolderPolicyInputError(ValueError):
    pass


class FolderPolicyConflict(ValueError):
    pass


def _path(value):
    try:
        return "disk:/" + "/".join(_components(value))
    except (ValueError, TypeError):
        raise FolderPolicyInputError("invalid_folder") from None


def policy_view(connection, path=None):
    policy, root = _cloud_policy(connection)
    path = _path(root if path is None else path)
    target, selected = _components(path), _components(root)
    if target[: len(selected)] != selected:
        raise FolderPolicyInputError("outside_selected_root")
    rules = connection.config["file_policy"]["restrictions"]
    denied_by = {"list": [], "read": []}
    for rule in rules:
        folder = _components(rule["path"])
        if target[: len(folder)] == folder:
            for operation in rule["deny"]:
                denied_by[operation].append(_path(rule["path"]))
    root_access = "read_write" if connection.config["file_policy"].get("write_consent") else "read"
    return {
        "root_access": root_access if policy.permits(root, FileOperation.READ) else "list",
        "connection_id": connection.id,
        "label": connection.label,
        "root": _path(root),
        "path": path,
        "revision": _policy_key(connection.config),
        "rules": [{"path": _path(r["path"]), "deny": r["deny"]} for r in rules],
        "list_allowed": policy.permits(path, FileOperation.LIST),
        "read_allowed": policy.permits(path, FileOperation.READ),
        "denied_by": denied_by,
    }


async def get_folder_permissions(*, tenant_id, actor_id, connection_id, path=None):
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        connection = await _connection(session, tenant_id, actor_id, connection_id)
        return policy_view(connection, path)


async def set_folder_permissions(*, tenant_id, actor_id, connection_id, path, access, expected_revision):
    """Change one local restriction; read_only removes only that folder's denial.

    Parent denials remain authoritative. The selected root is immutable here.
    No provider ACL, sharing, credentials or write capability is changed. Audit
    and config commit together; failures roll back both. Existing catalog/receipt
    fingerprints invalidate queued work and cached content after any change.
    """
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        connection = await _connection(session, tenant_id, actor_id, connection_id)
        return await _set_locked_permissions(
            session, connection, actor_id=actor_id, path=path, access=access, expected_revision=expected_revision
        )


async def set_root_access(*, tenant_id, actor_id, connection_id, access, expected_revision, binding=None):
    """Never lift a listing denial. Crossing the write boundary requires new consent."""
    if access not in ("list", "read", "read_write"):
        raise FolderPolicyInputError("invalid_access")
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        connection = await _connection(session, tenant_id, actor_id, connection_id)
        view = policy_view(connection)
        if connection.state != "verified" or not view["list_allowed"]:
            raise ConnectionDenied()
        if view["revision"] != expected_revision:
            raise FolderPolicyConflict("policy_changed")
        if (access == "read_write") != (view["root_access"] == "read_write"):
            if not binding or not _components(view["root"]):
                raise ConnectionDenied()
            secret = await session.get(WorkspaceConnectionSecret, connection.id)
            if not secret or not secret.secret_encrypted:
                raise ConnectionDenied()
            return PendingFolder(
                binding,
                "yandex_disk",
                "",
                datetime.now(timezone.utc) + timedelta(minutes=10),
                choices=((view["root"], access),),
                connection_id=connection.id,
                revision=expected_revision,
                generation=hashlib.sha256(secret.secret_encrypted.encode()).hexdigest(),
                from_write_picker=connection.config["file_policy"].get("picker_readonly_grant") is True,
            )
        if view["root_access"] == access:
            return view
        return await _set_locked_permissions(
            session,
            connection,
            actor_id=actor_id,
            path=view["root"],
            access="read_only",
            expected_revision=expected_revision,
            names_only=access == "list",
        )


async def replace_root_grant(*, tenant_id, actor_id, pending, grant, verify):
    """Serialize the bounded account and folder checks with revocation and rotation."""
    from app.models.managers.yandex_disk_grant import access_token, write_granted

    ((path, access),) = pending.choices
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        connection = await _connection(session, tenant_id, actor_id, pending.connection_id)
        view = policy_view(connection)
        if connection.state != "verified" or not view["list_allowed"] or view["root"] != path:
            raise ConnectionDenied()
        secret = await session.get(WorkspaceConnectionSecret, connection.id)
        if (
            view["revision"] != pending.revision
            or not secret
            or not secret.secret_encrypted
            or hashlib.sha256(secret.secret_encrypted.encode()).hexdigest() != pending.generation
        ):
            raise FolderPolicyConflict("policy_changed")
        try:
            previous = decrypt_secret(secret.secret_encrypted)
        except (ValueError, RuntimeError, TypeError, AttributeError):
            raise ConnectionDenied() from None
        write = access == "read_write"
        from_write_picker = connection.config["file_policy"].get("picker_readonly_grant") is True
        if (
            write_granted(grant) != write
            or pending.from_write_picker != from_write_picker
            or (from_write_picker and not write)
            or write_granted(previous) != (from_write_picker or not write)
        ):
            raise ConnectionDenied()
        await verify(access_token(previous), access_token(grant), path)
        access_token(grant)  # Reject expiry during verification.
        secret.secret_encrypted = encrypt_secret(grant)
        await _set_locked_permissions(
            session,
            connection,
            actor_id=actor_id,
            path=path,
            access="read_only",
            expected_revision=pending.revision,
            names_only=access == "list",
            write_consent=write,
        )


async def _set_locked_permissions(
    session, connection, *, actor_id, path, access, expected_revision, names_only=False, write_consent=None
):
    """Internal mutation for an already authorized and exclusively locked connection."""
    if access not in {"none", "read_only"}:
        raise FolderPolicyInputError("invalid_access")
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise FolderPolicyInputError("invalid_revision")
    view = policy_view(connection, path)
    if view["revision"] != expected_revision:
        raise FolderPolicyConflict("policy_changed")
    rules = [rule for rule in view["rules"] if rule["path"] != view["path"]]
    if access == "none":
        rules.append({"path": view["path"], "deny": ["list", "read"]})
    elif names_only:
        rules.append({"path": view["path"], "deny": ["read"]})
    if len(rules) > 100:
        raise FolderPolicyInputError("too_many_restrictions")
    config = {"file_policy": {"version": 1, "root": view["root"], "restrictions": rules}}
    old_policy = connection.config["file_policy"]
    if write_consent is None:
        if old_policy.get("picker_readonly_grant") is True:
            config["file_policy"]["picker_readonly_grant"] = True
        write_consent = old_policy.get("write_consent")
    if write_consent:
        config["file_policy"]["write_consent"] = True
    previous = {k: v for k, v in old_policy.items() if k != "epoch"}
    if config["file_policy"] != previous:
        config["file_policy"]["epoch"] = secrets.token_hex(16)
        connection.config = config
        await ActionAuditEvent.objects.record_success(
            session=session,
            actor_kind="user",
            actor_id=actor_id,
            action="files.policy_update",
            resource_kind="workspace_connection",
            resource_id=connection.id,
        )
        await session.flush()
    return policy_view(connection, view["path"])
