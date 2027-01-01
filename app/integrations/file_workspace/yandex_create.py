"""One Yandex Disk upload ticket and at most one PUT. Never follow redirects."""

import asyncio
import json
import re
from functools import partial
from hashlib import sha256
from urllib.parse import unquote, urlsplit

import h11
import httpx

from app.integrations.file_workspace.plain_text import MAX_CREATE_BYTES
from app.integrations.file_workspace.policy import _components
from app.integrations.file_workspace.yandex_disk import _METADATA_URL, MetadataError
from app.integrations.file_workspace.yandex_http import _encode_request, _exchange, _request_once, _unique_fields
from app.integrations.file_workspace.yandex_network import NetworkUnavailable, _connect_pinned, _resolve
from app.integrations.file_workspace.yandex_tls import _open_tls_to_ip, open_yandex_tls

_FIELDS = "path,type,resource_id,revision,sha256,size"
_UPLOAD_HOST = re.compile(r"(uploader[a-z0-9]+\.(?:dst|disk)\.yandex\.net)(?::443)?")


def _upload_host(href, token):
    # Same authority and opaque path contract exercised by the isolated P23-T19 probe.
    if not isinstance(href, str) or not re.fullmatch(r"[!-~]{1,8192}", href) or "#" in href or "\\" in href:
        raise ValueError
    if token in href or token in unquote(href):
        raise ValueError
    url = urlsplit(href)
    match = _UPLOAD_HOST.fullmatch(url.netloc)
    if (
        url.scheme != "https"
        or not match
        or not re.fullmatch(r"/upload-target/[A-Za-z0-9._~-]+", url.path)
        or url.path.rsplit("/", 1)[1] in {".", ".."}
    ):
        raise ValueError
    return match[1]


async def _open(host):
    if host == "cloud-api.yandex.net":
        return await open_yandex_tls()
    return await _connect_pinned(partial(_open_tls_to_ip, _server_hostname=host), resolver=partial(_resolve, host))


class YandexCreateClient:
    """Private application adapter. Only the fixed API endpoint receives OAuth."""

    def __init__(self, *, _opener=_open):
        self._opener = _opener

    async def _api(self, token, path, *, ticket=False):
        try:
            if not re.fullmatch(r"[!-~]{1,2048}", token) or not path.startswith("disk:/") or not _components(path):
                raise ValueError
            request = httpx.Request(
                "GET",
                _METADATA_URL + ("/upload" if ticket else ""),
                params={"path": path, **({"overwrite": "false"} if ticket else {"fields": _FIELDS})},
                headers={"Authorization": f"OAuth {token}", "Accept-Encoding": "identity", "Connection": "close"},
            )
            async with asyncio.timeout(10):
                response = await _request_once(
                    *_encode_request(request), partial(self._opener, "cloud-api.yandex.net"), 16384
                )
            if ticket and response.status_code == 409:
                return None
            if response.status_code == 200:
                data = json.loads(response._body, object_pairs_hook=_unique_fields)
                if isinstance(data, dict):
                    return data
        except (
            ValueError,
            TypeError,
            TimeoutError,
            RecursionError,
            h11.ProtocolError,
            httpx.HTTPError,
            httpx.InvalidURL,
        ):
            pass
        raise MetadataError("disk_create_unavailable")

    async def _metadata(self, token, path, kind):
        data = await self._api(token, path)
        if (
            data.get("path") != path
            or data.get("type") != kind
            or not isinstance(data.get("resource_id"), str)
            or not data["resource_id"]
            or type(data.get("revision")) is not int
            or data["revision"] < 0
        ):
            raise MetadataError("disk_create_unavailable")
        return data

    async def folder(self, token, root):
        data = await self._metadata(token, root, "dir")
        return data["resource_id"], data["revision"]

    async def matches(self, token, path, payload):
        data = await self._metadata(token, path, "file")
        return (
            type(data.get("size")) is int
            and data["size"] == len(payload)
            and data.get("sha256") == sha256(payload).hexdigest()
        )

    async def create(self, token, path, payload, *, before_put):
        if type(payload) is not bytes or not 1 <= len(payload) <= MAX_CREATE_BYTES:
            raise MetadataError("disk_create_invalid")
        ticket = await self._api(token, path, ticket=True)
        if ticket is None:
            return "conflict"
        try:
            if ticket.get("method") != "PUT" or ticket.get("templated") is not False:
                raise ValueError
            href = ticket.get("href")
            host = _upload_host(href, token)
            request = httpx.Request(
                "PUT",
                href,
                content=payload,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Connection": "close",
                    "Accept-Encoding": "identity",
                },
            )
            if request.url.host != host:
                raise ValueError
            protocol, wire = _encode_request(request)
        except (ValueError, h11.ProtocolError, httpx.HTTPError, httpx.InvalidURL):
            raise MetadataError("disk_create_unavailable") from None
        writer = None
        try:
            async with asyncio.timeout(10):
                reader, writer = await self._opener(host)
                # DNS and TLS can outlive consent. _exchange writes synchronously
                # before its first await, leaving no suspension after this guard.
                await before_put()
                response = await _exchange(protocol, reader, writer, wire, 16384, success_status=201)
        except PermissionError:
            raise
        except (OSError, ValueError, NetworkUnavailable, MetadataError, h11.ProtocolError, httpx.HTTPError):
            return "unknown"
        finally:
            if writer is not None:
                writer.close()
                try:
                    async with asyncio.timeout(1):
                        await writer.wait_closed()
                except OSError:
                    pass
        return {201: "created", 409: "conflict", 202: "pending"}.get(response.status_code, "unknown")
