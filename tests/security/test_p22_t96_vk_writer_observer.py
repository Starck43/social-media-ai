"""Exercise the VK writer boundary, not database locking or private authorization."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import pytest

from app.models.managers import user_credential_manager
from app.services.social import vk_authority_epoch as epoch
from app.services.social import vk_oauth
from app.utils import crypto

__source_only__ = True

_BASE = {"user_id": 91, "scope": "wall", "refresh_available": True}
_URL = "https://vk.invalid/renew"


class _Vault:
    """One existing row. Stage writes separately; record no payloads in the trace."""

    def __init__(self, reject):
        self.row = SimpleNamespace(
            id=31,
            meta={**_BASE, "history_epoch": "history-only"},
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            refresh_secret_encrypted="sealed",
            secret_encrypted="sealed",
        )
        self.reject = reject
        self.staged = None
        self.claim = None
        self.trace = []

    @asynccontextmanager
    async def locked_vk_token(self, *, user_id):
        assert user_id == 1 and self.staged is None
        self.staged = deepcopy(self.row)
        self.write = "read"
        try:
            yield self, self.staged
            if self.write == self.reject:
                self.trace.append("rejected")
                raise RuntimeError("synthetic commit rejected")
            self.row = self.staged
            self.trace.append(self.write)
            if self.write == "pending":
                self.claim = epoch.RefreshClaim(self.row.id, **self.row.meta["refresh_attempt"])
        finally:
            self.staged = None

    async def update_by_id(self, row_id, *, session, **values):
        assert session is self and self.staged is not None and row_id == self.row.id
        assert self.write == "read"
        # Pin the complete write envelope: a new field or attestation must trigger review.
        meta = values["meta"]
        if "refresh_attempt" in meta:
            assert set(values) == {"meta"}
            assert set(meta) == {*_BASE, "history_epoch", "refresh_attempt"}
            assert all(meta[k] == value for k, value in _BASE.items())
            self.write = "pending"
        else:
            assert set(values) == {"meta", "expires_at", "secret_encrypted", "refresh_secret_encrypted"}
            assert meta in (_BASE, {**_BASE, "history_epoch": "history-only"})
            assert type(values["expires_at"]) is datetime
            assert values["secret_encrypted"] == values["refresh_secret_encrypted"] == "sealed"
            self.write = "rotation" if "history_epoch" in meta else "login"
        vars(self.staged).update(values)
        return self.staged


async def _login():
    result = await vk_oauth._store_vault_token(
        user_id=1,
        access_token="synthetic-login",
        refresh_token="synthetic-new",
        expires_in=3600,
        meta={"user_id": 91, "scope": "wall"},
    )
    assert result is None


@pytest.mark.parametrize(
    ("case", "trace"),
    [
        ("rotation", ["pending", "http", "rotation"]),
        ("relogin", ["pending", "http", "rotation", "login"]),
        ("late", ["pending", "http", "login", "read"]),
        ("cancel", ["pending", "http"]),
        ("reject", ["pending", "http", "rejected"]),
    ],
)
async def test_vk_writer_does_not_attest_private_continuity(monkeypatch, case, trace):
    vault = _Vault("rotation" if case == "reject" else None)

    async def resolve(platform, *, kinds):
        assert platform == "vk" and kinds == ("service_token",)
        return None

    async def config(platform):
        assert platform == "vk"
        return {"oauth_token_url": _URL}

    async def respond(request):
        assert request.method == "POST" and str(request.url) == _URL
        assert vault.staged is None and vault.trace == ["pending"]
        fields = parse_qs(request.content.decode())
        assert set(fields) == {"grant_type", "refresh_token", "client_id", "state"}
        assert fields["grant_type"] == ["refresh_token"] and fields["client_id"] == ["63"]
        vault.trace.append("http")
        if case == "cancel":
            raise asyncio.CancelledError
        if case == "late":
            await _login()  # replace the same row while the earlier request is outstanding
        return httpx.Response(
            200, json={"access_token": "synthetic", "refresh_token": "synthetic-new", "expires_in": 3600}
        )

    def client(*, timeout, follow_redirects):
        assert timeout == 1 and follow_redirects is False
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

    settings = SimpleNamespace(VK_APP_ID="63", VK_REQUEST_TIMEOUT=1, VK_OAUTH_ALLOWED_HOSTS="vk.invalid")
    monkeypatch.setattr(vk_oauth, "settings", settings)
    monkeypatch.setattr(vk_oauth, "httpx", SimpleNamespace(AsyncClient=client))
    monkeypatch.setattr(vk_oauth, "resolve_token", resolve)
    monkeypatch.setattr(vk_oauth, "load_platform_config", config)
    monkeypatch.setattr(user_credential_manager, "user_credentials", vault)

    def seal(value):
        assert value in {"synthetic", "synthetic-login", "synthetic-new"}
        return "sealed"

    def unseal(value):
        assert value == "sealed"
        return "synthetic-old"

    monkeypatch.setattr(crypto, "encrypt_secret", seal)
    monkeypatch.setattr(crypto, "decrypt_secret", unseal)

    attempt = vk_oauth._renew_user_token(1, margin=timedelta(minutes=5))
    if case == "reject":
        with pytest.raises(RuntimeError, match="synthetic commit rejected"):
            await attempt
    elif case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await attempt
    elif case == "late":
        assert await attempt is None
    else:
        assert type(await attempt) is str
        if case == "relogin":
            await _login()

    assert vault.trace == trace
    assert vault.row.id == 31
    if case in {"cancel", "reject"}:
        assert epoch.RefreshClaim(31, **vault.row.meta["refresh_attempt"]) == vault.claim
    elif case == "rotation":
        assert vault.row.meta == {**_BASE, "history_epoch": "history-only"}
    else:
        assert vault.row.meta == _BASE

    # A well-formed pending claim against a complete synthetic pin is still insufficient.
    # No finalization is present in any checked write envelope or writer return.
    pin = epoch.Authority(
        tenant_id=74,
        principal_id=1,
        credential_id=31,
        owner_user_id=1,
        subject_id=91,
        app_id="63",
        mode="user",
        session_epoch=UUID(int=11),
        grant_epoch=UUID(int=16),
        active=True,
        scopes=frozenset({"wall"}),
        method_profile_sha256="b" * 64,
    )
    assert epoch._complete(pin) and epoch._pending(vault.claim, pin.credential_id)
    assert epoch.compare_refresh(pin, vault.claim, None) is epoch.Continuity.HOLD
