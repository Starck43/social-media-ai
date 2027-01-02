"""Start and complete a personal Yandex Disk connection after explicit OAuth consent."""

from __future__ import annotations

import asyncio
import hmac
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.file_workspace.yandex_http import (
    DISK_READ_DEVICE_NAME,
    DISK_WRITE_DEVICE_NAME,
    exchange_yandex_code,
    yandex_account_id,
)
from app.integrations.file_workspace.yandex_tls import OAUTH_HOST
from app.integrations.oauth.state import OAuthStateError, oauth_state_store
from app.models.managers.yandex_disk_grant import READ_SCOPE, WRITE_SCOPE, disk_client
from app.services.connections.visibility import provider_allowed

from .folder_picker import PendingFolder, get, issue

CALLBACK_PATH = "/settings/yandex-connections/oauth/callback"
_PROVIDER = "yandex_disk"


class YandexOAuthError(Exception):
    """Sanitized result for a setup failure."""


def _redirect_uri() -> str | None:
    base = settings.PUBLIC_BASE_URL.rstrip("/")
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        return None
    if (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path
        or "?" in base
        or "#" in base
        or any(char.isspace() or ord(char) < 32 or char == "\\" for char in base)
        or port == 0
    ):
        return None
    # For local development, Yandex redirect registration can use loopback HTTP.
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}):
        return None
    return base + CALLBACK_PATH


def oauth_configured() -> bool:
    return bool(
        settings.YANDEX_DISK_CLIENT_ID and settings.YANDEX_DISK_CLIENT_SECRET.get_secret_value() and _redirect_uri()
    )


def write_configured() -> bool:
    return oauth_configured() and bool(disk_client(True)[0])


def _device(tenant_id: int, actor_id: int, write: bool) -> str:
    """Reuse one opaque device per deployment and owner, separate from ordinary login grants."""
    mode = "write" if write else "read"
    context = f"yandex-disk-{mode}-v1:{_redirect_uri()}:{tenant_id}:{actor_id}"
    return hmac.digest(settings.SECRET_KEY.encode(), context.encode(), "sha256")[:16].hex()


async def _authorize_setup(tenant_id: int, actor_id: int, *, provider: str = _PROVIDER) -> None:
    from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize

    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        if not await provider_allowed(session, actor_id, provider):
            raise ConnectionDenied()


def _needs_write(change: PendingFolder | None) -> bool:
    return bool(change and any(access == "read_write" for _, access in change.choices))


async def start_yandex_oauth(
    *, tenant_id: int, actor_id: int, session_id: str, change: PendingFolder | None = None
) -> str:
    redirect_uri = _redirect_uri()
    if not oauth_configured() or redirect_uri is None:
        raise YandexOAuthError("not_configured")
    await _authorize_setup(tenant_id, actor_id)
    write = _needs_write(change)
    if change and not write_configured():
        raise YandexOAuthError("write_not_configured")
    client_id, _ = disk_client(write)
    pending = oauth_state_store.issue(
        tenant_id=tenant_id,
        actor_user_id=actor_id,
        provider_id=_PROVIDER,
        connection_id=None,
        redirect_uri=redirect_uri,
        browser_session_id=session_id,
        setup=(client_id, issue(change) if change else "/"),
    )
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": f"{READ_SCOPE} {WRITE_SCOPE}" if write else READ_SCOPE,
            "device_id": _device(tenant_id, actor_id, write),
            "device_name": DISK_WRITE_DEVICE_NAME if write else DISK_READ_DEVICE_NAME,
            "force_confirm": "yes",
            "state": pending.state_token,
            "code_challenge": pending.code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"https://{OAUTH_HOST}/authorize?{query}"


async def complete_yandex_oauth(
    *, tenant_id: int, actor_id: int, session_id: str, state: str, code: str, cancelled: bool
) -> str | None:
    from app.models.managers.yandex_disk_grant import access_token, make_grant

    try:
        pending = oauth_state_store.consume(
            state, tenant_id=tenant_id, actor_user_id=actor_id, provider_id=_PROVIDER, browser_session_id=session_id
        )
    except OAuthStateError:
        raise YandexOAuthError("invalid_state") from None
    change = None
    if pending.setup and pending.setup[1] != "/":
        change = get(pending.setup[1], f"yandex-browse:{session_id}:{actor_id}:{tenant_id}", consume=True)
    write = _needs_write(change)
    client_id, client_secret = disk_client(write)
    if cancelled:
        raise YandexOAuthError("cancelled")
    if (
        not oauth_configured()
        or pending.redirect_uri != _redirect_uri()
        or not pending.code_verifier
        or not pending.setup
        or (pending.setup[0] and pending.setup[0] != client_id)
        or (change and not write_configured())
    ):
        raise YandexOAuthError("invalid_state")
    if not 1 <= len(code) <= 2048 or any(not 33 <= ord(char) <= 126 for char in code):
        raise YandexOAuthError("invalid_code")
    await _authorize_setup(tenant_id, actor_id)

    response = await exchange_yandex_code(
        code=code,
        verifier=pending.code_verifier,
        **({"write": True} if write else {}),
        device_id=_device(tenant_id, actor_id, write),
        client_id=client_id,
        client_secret=client_secret,
    )
    # Yandex omits scope when the full requested set was granted.
    expected = {READ_SCOPE, WRITE_SCOPE} if write else {READ_SCOPE}
    scope = response.get("scope", " ".join(expected))
    if not isinstance(scope, str):
        raise YandexOAuthError("invalid_scope")
    rights = set(scope.split())
    if READ_SCOPE not in rights:
        raise YandexOAuthError("missing_read")
    if write and rights != expected:
        raise YandexOAuthError("write_scope")
    if rights != expected:
        raise YandexOAuthError("extra_write" if WRITE_SCOPE in rights else "extra_scope")
    grant = make_grant(response, client_id, write=write)
    if change:
        try:
            async with asyncio.timeout(35):
                await _apply_change(change, grant, tenant_id, actor_id)
        except TimeoutError:
            raise YandexOAuthError("verification_failed") from None
        return None
    # The one-time OAuth state has already been consumed. Give the user a
    # separate hour to choose a folder, bounded by the actual access lifetime.
    lifetime = response.get("expires_in", 3600)
    if type(lifetime) is not int or lifetime <= 0:
        raise YandexOAuthError("invalid_lifetime")
    return issue(
        PendingFolder(
            f"yandex-browse:{session_id}:{actor_id}:{tenant_id}",
            _PROVIDER,
            access_token(grant),
            datetime.now(timezone.utc) + timedelta(seconds=min(lifetime, 3600)),
            disk_grant=grant,
        )
    )


async def _apply_change(change, grant, tenant_id, actor_id):
    from app.integrations.file_workspace.policy import ReadOnlyFolderPolicy
    from app.integrations.file_workspace.yandex_disk import list_folder
    from app.integrations.file_workspace.yandex_http import YandexMetadataClient
    from app.models.managers.yandex_disk_grant import access_token

    from .connections import create_yandex_connections
    from .folder_permissions import replace_root_grant

    async def same_account(old, new):
        # Yandex's id is account-wide. psuid changes with the application.
        write = _needs_write(change)
        previous_client, _ = disk_client(change.from_write_picker or not write)
        next_client, _ = disk_client(write)
        if await yandex_account_id(old, previous_client) != await yandex_account_id(new, next_client):
            raise YandexOAuthError("account_changed")

    async def check(token, root):
        await list_folder(
            YandexMetadataClient(), token=token, folder=root, policy=ReadOnlyFolderPolicy(root), offset=0, limit=1
        )

    if change.connection_id is not None:

        async def verify(old, new, path):
            await same_account(old, new)
            await check(new, path)

        await replace_root_grant(tenant_id=tenant_id, actor_id=actor_id, pending=change, grant=grant, verify=verify)
        return

    token = access_token(grant)
    await same_account(change.credential, token)
    slots = asyncio.Semaphore(3)

    async def verify_choice(path, access):
        async with slots:
            await check(token if access == "read_write" else change.credential, path)

    results = await asyncio.gather(*(verify_choice(*choice) for choice in change.choices), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    if change.expires_at <= datetime.now(timezone.utc):
        raise YandexOAuthError("invalid_state")
    await create_yandex_connections(
        tenant_id=tenant_id,
        actor_id=actor_id,
        folders=list(change.choices),
        oauth_token=change.credential,
        disk_grant=change.disk_grant,
        write_grant=grant,
    )
