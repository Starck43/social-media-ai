"""Fixed-endpoint HTTP/1.1 transport for Yandex Disk metadata and OAuth.

No redirects, proxies, compression, retries, generic URL fetching, or request
logging. Authentication and folder policy remain the caller's responsibility.
This client is compatible with the metadata reader's narrow ``stream`` call.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import h11
import httpx

from app.integrations.file_workspace.policy import _components
from app.integrations.file_workspace.yandex_disk import (
    _FIELDS,
    _MAX_OFFSET,
    _MAX_PAGE_SIZE,
    _MAX_RESPONSE_BYTES,
    _METADATA_URL,
    MetadataError,
)
from app.integrations.file_workspace.yandex_network import NetworkUnavailable
from app.integrations.file_workspace.yandex_tls import (
    ID_HOST,
    OAUTH_HOST,
    open_yandex_id_tls,
    open_yandex_oauth_tls,
    open_yandex_tls,
)

_MAX_HEADER_BYTES = 16 * 1024
_MAX_REQUEST_BYTES = 16 * 1024
_READ_SIZE = 8192
_CLOSE_TIMEOUT = 1.0


@dataclass(frozen=True)
class _Response:
    status_code: int
    _body: bytes = field(repr=False)

    async def aiter_bytes(self):
        if self._body:
            yield self._body


def _request_bytes(method, url, params, headers, follow_redirects) -> tuple[h11.Connection, bytes]:
    """Build just the reader's fixed GET; reject unsupported inputs before I/O."""
    try:
        if method != "GET" or url != _METADATA_URL or follow_redirects is not False:
            raise ValueError
        if not isinstance(params, dict) or set(params) != {"path", "limit", "offset", "sort", "fields"}:
            raise ValueError
        if not isinstance(params["path"], str) or not params["path"].startswith("disk:/"):
            raise ValueError
        _components(params["path"])
        if type(params["limit"]) is not int or not 1 <= params["limit"] <= _MAX_PAGE_SIZE:
            raise ValueError
        if type(params["offset"]) is not int or not 0 <= params["offset"] <= _MAX_OFFSET:
            raise ValueError
        if params["sort"] != "name" or params["fields"] != _FIELDS:
            raise ValueError
        if not isinstance(headers, dict) or set(headers) != {"Authorization", "Accept"}:
            raise ValueError
        auth = headers["Authorization"]
        if not isinstance(auth, str) or not auth.startswith("OAuth ") or headers["Accept"] != "application/json":
            raise ValueError
        token = auth[6:]
        if not 1 <= len(token) <= 2048 or any(not 33 <= ord(char) <= 126 for char in token):
            raise ValueError
        request = httpx.Request(
            "GET",
            _METADATA_URL,
            params=params,
            headers={**headers, "Accept-Encoding": "identity", "Connection": "close"},
        )
        return _encode_request(request)
    except (ValueError, TypeError, KeyError, UnicodeError, httpx.InvalidURL, httpx.HTTPError, h11.ProtocolError):
        raise httpx.HTTPError("provider_unavailable") from None


def _encode_request(request: httpx.Request) -> tuple[h11.Connection, bytes]:
    protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=_MAX_HEADER_BYTES)
    result = protocol.send(
        h11.Request(method=request.method.encode("ascii"), target=request.url.raw_path, headers=request.headers.raw)
    )
    if request.content:
        result += protocol.send(h11.Data(data=request.content))
    result += protocol.send(h11.EndOfMessage())
    if len(result) > _MAX_REQUEST_BYTES:
        raise ValueError("request_too_large")
    return protocol, result


async def _exchange(
    protocol,
    reader,
    writer,
    request: bytes,
    max_response_bytes: int,
    *,
    success_status: int = 200,
    oauth_error: bool = False,
) -> _Response:
    writer.write(request)
    await writer.drain()
    status = None
    header_bytes = 0
    body_bytes = 0
    body = bytearray()
    keep_body = True
    while True:
        event = protocol.next_event()
        if event is h11.NEED_DATA:
            chunk = await reader.read(_READ_SIZE)
            if not isinstance(chunk, (bytes, bytearray)):
                raise httpx.HTTPError("provider_unavailable")
            if status is None:
                header_bytes += len(chunk)
                if header_bytes > _MAX_HEADER_BYTES:
                    raise httpx.HTTPError("provider_unavailable")
            protocol.receive_data(chunk)
            if not chunk and status is not None and protocol.our_state is h11.MUST_CLOSE:
                # Unframed body: the peer closed, which is its terminator. Account
                # for our side so h11 releases the buffered event instead of
                # waiting for data that will never come (RFC 9112 §3.3.2).
                protocol.send(h11.ConnectionClosed())
        elif isinstance(event, h11.Response):
            status = event.status_code
            encodings = [value.strip().lower() for name, value in event.headers if name.lower() == b"content-encoding"]
            if any(value != b"identity" for value in encodings) or len(encodings) > 1:
                raise httpx.HTTPError("provider_unavailable")
            # Only the OAuth refresh caller needs the bounded invalid_grant error.
            keep_body = status == success_status or (oauth_error and status == 400)
            for name, value in event.headers:
                if name.lower() == b"content-length" and int(value) > max_response_bytes:
                    raise MetadataError("response_too_large")
        elif isinstance(event, h11.Data):
            body_bytes += len(event.data)
            if body_bytes > max_response_bytes:
                raise MetadataError("response_too_large")
            if keep_body:
                body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            if status is None:
                raise httpx.HTTPError("provider_unavailable")
            return _Response(status, bytes(body) if keep_body else b"")
        else:
            # No informational responses, protocol upgrades or ambiguous states.
            raise httpx.HTTPError("provider_unavailable")


class YandexMetadataClient:
    """Single-use bounded exchange, with a private opener seam for mock tests."""

    def __init__(self, *, _opener: Callable = open_yandex_tls):
        self._opener = _opener

    @asynccontextmanager
    async def stream(self, method, url, *, params, headers, timeout, follow_redirects):
        # The caller's absolute deadline governs the whole exchange (TLS, request,
        # bounded body). A second timer here would only create two conflicting
        # budgets, so the reader's timeout is what counts. The connection is
        # always closed, which is also what terminates a `chunked` or unframed
        # body (RFC 9112 §4.4/§3.3.2).
        del timeout
        protocol, request = _request_bytes(method, url, params, headers, follow_redirects)
        yield await _request_once(protocol, request, self._opener, _MAX_RESPONSE_BYTES)


async def _request_once(
    protocol,
    request: bytes,
    opener: Callable,
    max_response_bytes: int,
    *,
    success_status: int = 200,
    oauth_error: bool = False,
) -> _Response:
    writer = None
    try:
        reader, writer = await opener()
        return await _exchange(
            protocol,
            reader,
            writer,
            request,
            max_response_bytes,
            success_status=success_status,
            oauth_error=oauth_error,
        )
    except (TimeoutError, OSError, ValueError, h11.ProtocolError, NetworkUnavailable):
        raise httpx.HTTPError("provider_unavailable") from None
    finally:
        if writer is not None:
            try:
                writer.close()
                async with asyncio.timeout(_CLOSE_TIMEOUT):
                    await writer.wait_closed()
            except (TimeoutError, OSError):
                pass


DISK_READ_DEVICE_NAME = "AI Assistant - Yandex Disk (read only)"


DISK_WRITE_DEVICE_NAME = "AI Assistant - Yandex Disk (read and write)"


async def yandex_account_id(token: str, client_id: str) -> str:
    """Use the Disk token itself. No profile, email or login scopes are needed."""
    try:
        if not re.fullmatch(r"[!-~]{1,2048}", token):
            raise ValueError
        request = httpx.Request(
            "GET",
            f"https://{ID_HOST}/info?format=json",
            headers={
                "Authorization": f"OAuth {token}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        protocol, wire = _encode_request(request)
        async with asyncio.timeout(15):
            response = await _request_once(protocol, wire, open_yandex_id_tls, 16 * 1024)
        info = json.loads(response._body, object_pairs_hook=_unique_fields)
        if isinstance(info, dict) and info.get("client_id") == client_id:
            account = info.get("id")
            if isinstance(account, str) and re.fullmatch(r"[0-9]{1,32}", account):
                return account
    except (httpx.HTTPError, MetadataError, ValueError, UnicodeError, TimeoutError, h11.ProtocolError, RecursionError):
        pass
    raise MetadataError("account_unavailable")


async def exchange_yandex_code(
    *, code: str, verifier: str, client_id: str, client_secret: str, device_id: str | None = None, write: bool = False
) -> dict:
    """Exchange a grant at the fixed Yandex ID endpoint with a bounded response."""
    data = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier}
    if device_id is not None:
        data.update(device_id=device_id, device_name=DISK_WRITE_DEVICE_NAME if write else DISK_READ_DEVICE_NAME)
    return await _exchange_grant(data, client_id, client_secret)


async def refresh_yandex_token(*, refresh_token: str, client_id: str, client_secret: str) -> dict:
    """Single request. Only an explicit invalid grant confirms loss of authorization."""
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    return await _exchange_grant(data, client_id, client_secret)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


async def _exchange_grant(data, client_id, client_secret):
    refreshing = data["grant_type"] == "refresh_token"
    error = "provider_unavailable" if refreshing else "oauth_exchange_failed"
    try:
        request = httpx.Request(
            "POST",
            f"https://{OAUTH_HOST}/token",
            data=data,
            headers={"Accept": "application/json", "Accept-Encoding": "identity", "Connection": "close"},
        )
        request = next(httpx.BasicAuth(client_id, client_secret).auth_flow(request))
        protocol, wire = _encode_request(request)
        async with asyncio.timeout(15):
            response = await _request_once(protocol, wire, open_yandex_oauth_tls, 16 * 1024, oauth_error=refreshing)
        payload = json.loads(response._body, object_pairs_hook=_unique_fields)
        if not isinstance(payload, dict):
            raise ValueError
        if response.status_code == 200 and "error" not in payload:
            return payload
        if refreshing and response.status_code == 400 and payload.get("error") == "invalid_grant":
            error = "reauthorization_required"
    except (httpx.HTTPError, MetadataError, ValueError, UnicodeError, TimeoutError, h11.ProtocolError, RecursionError):
        pass
    raise MetadataError(error)
