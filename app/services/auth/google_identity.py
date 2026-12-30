"""Verify a Google Identity Services credential against a browser-local one-shot state."""

import asyncio
import json
import re
import time
from functools import partial

import httpx
import jwt

from app.integrations.file_workspace.yandex_http import _encode_request, _request_once
from app.integrations.file_workspace.yandex_network import _connect_pinned, _resolve
from app.integrations.file_workspace.yandex_tls import _open_tls_to_ip
from app.services.auth.social_login import (
    SOCIAL_AUTH_SPECS,
    WIDGET_TTL_SECONDS,
    SocialAuthError,
    _auth_client_credentials,
    _auth_redirect_uri,
    _identity_from_profile,
    social_auth_state_store,
)

_HOST = "www.googleapis.com"
_KID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_ISSUERS = ("accounts.google.com", "https://accounts.google.com")


async def _open():
    return await _connect_pinned(partial(_open_tls_to_ip, _server_hostname=_HOST), resolver=partial(_resolve, _HOST))


async def _fetch_keys():
    request = httpx.Request(
        "GET",
        f"https://{_HOST}/oauth2/v3/certs",
        headers={"Accept-Encoding": "identity", "Connection": "close"},
    )
    async with asyncio.timeout(5):
        response = await _request_once(*_encode_request(request), _open, 64 * 1024)
    if response.status_code != 200:
        raise ValueError
    entries = json.loads(response._body)["keys"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError
    keys = {}
    for item in entries:
        if item.get("alg") != "RS256" or item.get("kty") != "RSA" or item.get("use") != "sig":
            continue
        kid = item["kid"]
        if not _KID.fullmatch(kid) or kid in keys or "d" in item:
            raise ValueError
        key = jwt.PyJWK.from_dict(item, algorithm="RS256").key
        if not 2048 <= key.key_size <= 4096:
            raise ValueError
        keys[kid] = key
    if not keys:
        raise ValueError
    return keys


class _GoogleKeys:
    """Bound unknown-key retries and never use stale keys after the local TTL."""

    def __init__(self):
        self.keys = {}
        self.lock = asyncio.Lock()
        self.expires = self.retry = 0.0

    async def get(self, kid):
        async with self.lock:
            now = time.monotonic()
            if now >= self.expires or kid not in self.keys:
                if now < self.retry:
                    raise ValueError
                self.retry = now + 30
                self.keys = await _fetch_keys()
                self.expires = now + 300
            return self.keys[kid]


_keys = _GoogleKeys()


async def exchange_google_widget(*, browser_session_id, state, credential, store=social_auth_state_store):
    pending = store.consume(state, provider_id="google", browser_session_id=browser_session_id)
    cid, secret = _auth_client_credentials("google")
    redirect_uri = _auth_redirect_uri(SOCIAL_AUTH_SPECS["google"].callback_path)
    if not (
        cid
        and secret
        and redirect_uri
        and pending.widget
        and pending.widget_nonce
        and pending.client_id == cid
        and pending.redirect_uri == redirect_uri
    ):
        raise SocialAuthError("invalid_state")

    try:
        if not isinstance(credential, str) or not 1 <= len(credential) <= 16384 or not credential.isascii():
            raise ValueError
        header = jwt.get_unverified_header(credential)
        if (
            header.get("alg") != "RS256"
            or not _KID.fullmatch(header["kid"])
            or {"crit", "jku", "jwk", "x5u"} & header.keys()
        ):
            raise ValueError
        key = await _keys.get(header["kid"])
        claims = jwt.decode(
            credential,
            key,
            algorithms=["RS256"],
            issuer=_ISSUERS,
            audience=cid,
            options={
                "strict_aud": True,
                "require": ["iss", "aud", "sub", "exp", "iat", "nonce", "email", "email_verified"],
            },
        )
        if (
            claims.get("azp", cid) != cid
            or claims["nonce"] != pending.widget_nonce
            or claims["email_verified"] is not True
            or type(claims["exp"]) is not int
            or type(claims["iat"]) is not int
            or claims["iat"] < pending.expires_at.timestamp() - WIDGET_TTL_SECONDS - 60
            or claims["exp"] <= claims["iat"]
        ):
            raise ValueError
        return _identity_from_profile(claims, pending, (credential, secret, pending.widget_nonce, state)), pending
    except Exception:
        # Network, parsing and signature failures must not expose credential material.
        raise SocialAuthError("invalid_credential") from None
