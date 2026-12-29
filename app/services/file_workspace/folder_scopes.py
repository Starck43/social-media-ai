"""Settings-only Yandex directory choices; never a task binding or a provider grant."""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic

from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.file_workspace.policy import FileOperation, _components
from app.integrations.file_workspace.yandex_disk import _disk_path
from app.models import WorkspaceConnectionSecret
from app.models.managers.file_catalog_manager import _cloud_policy, _policy_key
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.services.file_workspace.folder_permissions import FolderPolicyConflict, _set_locked_permissions, policy_view
from app.services.file_workspace.yandex_reader import list_owned_folder

_CHOICE_TTL = 300
_MAX_CHOICES = 8192
_MAX_RETURN = 8


@dataclass(frozen=True)
class FolderCaller:
    """Built only by server code. No client-supplied role, scope or access mask.

    A narrowed caller supplies canonical folder paths from server-owned policy;
    an ancestor may be navigated but never selected unless itself allowed.
    Callers need their own unique key (or an instance nonce) to isolate choices.
    """

    key: str
    allowed: frozenset[tuple[str, FileOperation]] | None

    def permits(self, path, operation):
        return self.allowed is None or (path, operation) in self.allowed

    def visible(self, path):
        if self.allowed is None:
            return True
        parts = _components(path)
        return any(_components(folder)[: len(parts)] == parts for folder, _ in self.allowed)


SETTINGS_CALLER = FolderCaller("settings", None)


@dataclass(frozen=True)
class _Choice:
    owner: "_Owner"
    account: str
    revision: str
    path: str
    restriction: bool
    grants: frozenset[FileOperation]
    expires_at: float


@dataclass(frozen=True)
class _Owner:
    tenant_id: int
    actor_id: int
    connection_id: int
    browser: str
    caller: FolderCaller


_choices: dict[str, tuple[_Choice, asyncio.TimerHandle]] = {}


def _discard(token):
    entry = _choices.pop(token, None)
    if entry:
        entry[1].cancel()


def _issue(owner, connection, path, revision, *, restriction=False, grants=frozenset()):
    # Like the existing setup picker, these are short, worker-local hints. An
    # expired/evicted hint never falls back to a path, sibling, root or new grant.
    while len(_choices) >= _MAX_CHOICES:
        _discard(next(iter(_choices)))
    token = secrets.token_urlsafe(32)
    choice = _Choice(owner, connection.account_key, revision, path, restriction, grants, monotonic() + _CHOICE_TTL)
    timer = asyncio.get_running_loop().call_later(_CHOICE_TTL, _discard, token)
    _choices[token] = choice, timer
    return token


def _get(token, owner, connection, *, restriction=False):
    if type(token) is not str or re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
        raise ConnectionDenied()
    entry = _choices.get(token)
    if not entry or entry[0].expires_at <= monotonic():
        _discard(token)
        raise ConnectionDenied()
    choice = entry[0]
    if choice.owner != owner or choice.account != connection.account_key or choice.restriction != restriction:
        raise ConnectionDenied()
    if choice.revision != _policy_key(connection.config):
        raise FolderPolicyConflict("policy_changed")
    return choice


def _reference(owner, connection, path):
    # Stable identity only. No route accepts this value as authorization, a
    # provider path, a reusable selection ticket or a T02 resource binding.
    data = json.dumps(
        [owner.tenant_id, owner.actor_id, owner.connection_id, connection.account_key, path],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode()
    return (
        "yandex-folder:"
        + hmac.new(("settings-folder-ref:" + settings.SECRET_KEY).encode(), data, hashlib.sha256).hexdigest()
    )


@asynccontextmanager
async def _locked(owner, *, manage=False):
    async with async_session_maker() as session, session.begin():
        await _authorize(session, owner.tenant_id, owner.actor_id, write=manage, require_source_view=True)
        connection = await _connection(session, owner.tenant_id, owner.actor_id, owner.connection_id)
        policy, root = _cloud_policy(connection)
        if connection.state != "verified" or not _components(root):
            raise ConnectionDenied()
        secret_present = await session.scalar(
            select(WorkspaceConnectionSecret.connection_id).where(
                WorkspaceConnectionSecret.connection_id == connection.id,
                WorkspaceConnectionSecret.secret_encrypted != "",
            )
        )
        if secret_present is None:
            raise ConnectionDenied()
        yield session, connection, policy, root


def _can_navigate(caller, policy, path):
    return caller.visible(path) and policy.permits(path, FileOperation.LIST)


def _folder_row(owner, connection, policy, path, revision):
    # A caller may traverse an ancestor solely to reach a permitted descendant.
    # Neither navigation nor the folder's mere visibility grants a return right.
    navigation_allowed = _can_navigate(owner.caller, policy, path)
    grants = frozenset(
        operation
        for operation in (FileOperation.LIST, FileOperation.READ)
        if navigation_allowed and policy.permits(path, operation) and owner.caller.permits(path, operation)
    )
    return {
        "label": _components(path)[-1],
        "choice": _issue(owner, connection, path, revision, grants=grants),
        "ref": _reference(owner, connection, path),
        "navigation_allowed": navigation_allowed,
        "list_allowed": FileOperation.LIST in grants,
        "read_allowed": FileOperation.READ in grants,
    }


def _management_view(owner, connection, root):
    view = policy_view(connection)
    root_parts = _components(root)
    restrictions = []
    for path in sorted({rule["path"] for rule in view["rules"]}):
        rule_view = policy_view(connection, path)
        restrictions.append(
            {
                "label": "/".join(_components(path)[len(root_parts) :]) or root_parts[-1],
                "choice": _issue(owner, connection, path, view["revision"], restriction=True),
                "list_allowed": rule_view["list_allowed"],
                "read_allowed": rule_view["read_allowed"],
            }
        )
    return {
        "revision": view["revision"],
        "root_label": root_parts[-1],
        "root_list_allowed": view["list_allowed"],
        "restrictions": restrictions,
        "user_id": owner.actor_id,
        "tenant_id": owner.tenant_id,
    }


async def settings_folder_scope(*, tenant_id, actor_id, connection_id, browser):
    owner = _Owner(tenant_id, actor_id, connection_id, browser, SETTINGS_CALLER)
    async with _locked(owner, manage=True) as (_, connection, _, root):
        return _management_view(owner, connection, root)


async def list_folder_choices(*, tenant_id, actor_id, connection_id, browser, caller, token="", offset=0, client=None):
    owner = _Owner(tenant_id, actor_id, connection_id, browser, caller)
    async with _locked(owner, manage=caller == SETTINGS_CALLER) as (_, connection, policy, root):
        path = _get(token, owner, connection).path if token else root
        if not _can_navigate(caller, policy, path):
            raise ConnectionDenied()
        binding = (connection.account_key, connection.config)
    page = await list_owned_folder(
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        folder=path,
        offset=offset,
        verified_binding=binding,
        client=client,
    )
    async with _locked(owner, manage=caller == SETTINGS_CALLER) as (_, connection, policy, root):
        if (connection.account_key, connection.config) != binding:
            raise FolderPolicyConflict("policy_changed")
        if token:
            _get(token, owner, connection)
        revision = _policy_key(connection.config)
        parent_path = _disk_path(_components(path)[:-1]) if path != root else None
        return {
            "revision": revision,
            "current": _folder_row(owner, connection, policy, path, revision),
            "parent": (
                {
                    "label": _components(parent_path)[-1],
                    "choice": _issue(owner, connection, parent_path, revision),
                }
                if parent_path and _can_navigate(caller, policy, parent_path)
                else None
            ),
            "items": [
                _folder_row(owner, connection, policy, item.path, revision)
                for item in page.items
                if item.kind == "dir" and _can_navigate(caller, policy, item.path)
            ],
            "next_offset": page.next_offset,
        }


async def return_folder_choices(*, tenant_id, actor_id, connection_id, browser, caller, tokens, access):
    if (
        not isinstance(tokens, (tuple, list))
        or not 1 <= len(tokens) <= _MAX_RETURN
        or any(type(token) is not str for token in tokens)
        or len(set(tokens)) != len(tokens)
        or access not in ("list", "read")
    ):
        raise ConnectionDenied()
    operation = FileOperation(access)
    owner = _Owner(tenant_id, actor_id, connection_id, browser, caller)
    async with _locked(owner, manage=caller == SETTINGS_CALLER) as (_, connection, policy, _):
        choices = [_get(token, owner, connection) for token in tokens]
        paths = {choice.path for choice in choices}
        if len(paths) != len(tokens) or not all(
            operation in choice.grants
            and policy.permits(choice.path, operation)
            and policy.permits(choice.path, FileOperation.LIST)
            and caller.permits(choice.path, operation)
            for choice in choices
        ):
            raise ConnectionDenied()
        refs = [_reference(owner, connection, choice.path) for choice in choices]
        # No await between the complete authorization check and consuming the
        # whole batch; a rejected partial batch cannot consume valid siblings.
        for token in tokens:
            _discard(token)
        return refs


async def edit_folder_choice(*, tenant_id, actor_id, connection_id, browser, token, restore):
    owner = _Owner(tenant_id, actor_id, connection_id, browser, SETTINGS_CALLER)
    async with _locked(owner, manage=True) as (session, connection, policy, root):
        choice = _get(token, owner, connection, restriction=restore)
        if not restore and not policy.permits(choice.path, FileOperation.LIST):
            raise ConnectionDenied()
        await _set_locked_permissions(
            session,
            connection,
            actor_id=actor_id,
            path=choice.path,
            access="read_only" if restore else "none",
            expected_revision=choice.revision,
        )
        return _management_view(owner, connection, root)
