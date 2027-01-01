"""Bounded HTTPS with shared egress authorization and pinned DNS/SNI.

No proxy, redirect, retry, environment credentials or second DNS lookup.
"""

import asyncio
import os
import re
import ssl
from urllib.parse import urlsplit

import certifi
import h11
import httpx

from app.core.outbound import OutboundRefusal, StaticPolicy, acquire_outbound_target
from app.services.calendar.contracts import CalendarError

HOSTS = ("www.googleapis.com", "caldav.yandex.ru")
MAX_BODY = 8 * 1024 * 1024
YANDEX_CALENDAR_API = "https://cloud-api.yandex.net/v1/calendar"
YANDEX_CALENDAR_CREATE = YANDEX_CALENDAR_API + "/calendars"
# Restrict the initial REST integration to the documented UUID examples.
YANDEX_REST_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
YANDEX_ITERATION = re.compile(r"[a-zA-Z0-9_+/=-]{1,2048}")
YANDEX_RECURRENCE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z?")


def _yandex_read_endpoint(method, url, params, content):
    if method != "GET" or content is not None or not url.startswith(YANDEX_CALENDAR_API + "/"):
        return False
    path = url[len(YANDEX_CALENDAR_API) :]
    if params is None:
        return any(
            path.startswith(prefix) and YANDEX_REST_ID.fullmatch(path[len(prefix) :])
            for prefix in ("/user-calendars/", "/events/")
        )
    if not isinstance(params, dict) or not all(isinstance(v, str) for k, v in params.items() if k != "limit"):
        return False
    if path.startswith("/events/"):
        return (
            YANDEX_REST_ID.fullmatch(path[len("/events/") :])
            and params.keys() == {"recurrence_id"}
            and YANDEX_RECURRENCE.fullmatch(params["recurrence_id"])
        )
    if params.get("limit") != 100 or not YANDEX_ITERATION.fullmatch(params.get("iteration_key", "0")):
        return False
    keys = params.keys() - {"limit", "iteration_key"}
    if path == "/user-calendars":
        return not keys
    return (
        path == "/events"
        and keys == {"calendar_ids", "from", "to", "time_zone"}
        and YANDEX_REST_ID.fullmatch(params["calendar_ids"])
        and params["time_zone"] == "UTC"
        and all(YANDEX_RECURRENCE.fullmatch(params[k]) and params[k].endswith("Z") for k in ("from", "to"))
    )


def _yandex_event_change_endpoint(method, url, headers, params, content):
    prefix = YANDEX_CALENDAR_API + "/events/"
    if params is not None or not url.startswith(prefix):
        return False
    target = url[len(prefix) :]
    if method == "GET" and target.endswith("/participants"):
        target = target.removesuffix("/participants")
    elif method not in {"PATCH", "DELETE"}:
        return False
    if not YANDEX_REST_ID.fullmatch(target):
        return False
    # Load this lane only for an exact new target; reuse the same narrow payload
    # validation as the isolated adapter. Normal reads/create are unchanged.
    from app.integrations.calendar.yandex_event_changes import permits_change_wire

    return permits_change_wire(method, headers, content)


def _yandex_calendar_create_endpoint(method, url, headers, params, content):
    if method != "POST" or url != YANDEX_CALENDAR_CREATE or params is not None:
        return False
    from app.integrations.calendar.yandex_create_calendar import permits_create_wire

    return permits_create_wire(headers, content)


class CalendarTransport:
    async def request(self, method, url, *, headers=None, content=None, params=None):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.port not in (None, 443):
            raise CalendarError("invalid_calendar_url")
        create_event = method == "POST" and url == YANDEX_CALENDAR_API + "/events" and params is None and bool(content)
        if (
            parsed.hostname not in HOSTS
            and not create_event
            and not _yandex_calendar_create_endpoint(method, url, headers, params, content)
            and not _yandex_read_endpoint(method, url, params, content)
            and not _yandex_event_change_endpoint(method, url, headers, params, content)
        ):
            raise CalendarError("invalid_calendar_url")
        if parsed.username or parsed.password or parsed.fragment or "SSLKEYLOGFILE" in os.environ:
            raise CalendarError("invalid_calendar_url")
        if method not in {"GET", "POST", "PATCH", "DELETE", "PUT", "PROPFIND", "REPORT"}:
            raise CalendarError("invalid_calendar_method")
        request = httpx.Request(method, url, headers=headers, content=content, params=params)
        request.headers.update({"Connection": "close", "Accept-Encoding": "identity"})
        body = request.content
        if len(body) > MAX_BODY:
            raise CalendarError("calendar_payload_too_large")
        writer = None
        try:
            async with asyncio.timeout(20):
                target = await asyncio.to_thread(
                    acquire_outbound_target, parsed.hostname, 443, policy=StaticPolicy((parsed.hostname,))
                )
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_verify_locations(certifi.where())
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.set_alpn_protocols(["http/1.1"])
                reader, writer = await asyncio.open_connection(
                    target.addresses[0], 443, ssl=context, server_hostname=target.host, ssl_handshake_timeout=8
                )
                protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=16384)
                wire = protocol.send(
                    h11.Request(method=method.encode(), target=request.url.raw_path, headers=request.headers.raw)
                )
                if body:
                    wire += protocol.send(h11.Data(data=body))
                wire += protocol.send(h11.EndOfMessage())
                writer.write(wire)
                await writer.drain()
                status, response_headers, result = None, [], bytearray()
                while True:
                    event = protocol.next_event()
                    if event is h11.NEED_DATA:
                        chunk = await reader.read(16384)
                        protocol.receive_data(chunk)
                        if not chunk and status is None:
                            raise CalendarError()
                    elif isinstance(event, h11.Response):
                        status, response_headers = event.status_code, list(event.headers)
                        if any(k == b"content-encoding" and v.lower() != b"identity" for k, v in event.headers):
                            raise CalendarError()
                        if 300 <= status < 400:
                            raise CalendarError("calendar_redirect_forbidden")
                    elif isinstance(event, h11.Data):
                        result.extend(event.data)
                        if len(result) > MAX_BODY:
                            raise CalendarError("calendar_response_too_large")
                    elif isinstance(event, h11.EndOfMessage):
                        # This connection carries one request. h11 ends a 204 at the
                        # headers, even when a forbidden body follows in a later read.
                        if (method in {"PATCH", "DELETE"} or url == YANDEX_CALENDAR_CREATE) and (
                            protocol.trailing_data[0] or await reader.read(1)
                        ):
                            raise CalendarError()
                        return httpx.Response(status, headers=response_headers, content=bytes(result), request=request)
                    else:
                        raise CalendarError()
        except (OSError, TimeoutError, OutboundRefusal, h11.ProtocolError, httpx.HTTPError, ValueError):
            raise CalendarError() from None
        finally:
            if writer is not None:
                writer.close()
                try:
                    async with asyncio.timeout(1):
                        await writer.wait_closed()
                except (OSError, TimeoutError):
                    pass
