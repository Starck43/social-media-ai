#!/usr/bin/env python3
"""Operator-only competing creation probe with a dedicated Yandex Disk test grant."""

import getpass
import hashlib
import http.client
import json
import os
import re
import signal
import sys
import uuid
import warnings
from urllib.parse import urlencode, urlsplit

API_HOST = "cloud-api.yandex.net"
UPLOAD_AUTHORITY = re.compile(r"(uploader[a-z0-9]+\.(?:dst|disk)\.yandex\.net)(?::443)?")
API_PATH = "/v1/disk/resources"
FOLDER = "/AI Assistant"
CONSENT = "USE DEDICATED TEST GRANT TO WRITE /AI Assistant"
FIRST = b"P23-T19 original synthetic probe\n"
COMPETITOR = b"P23-T19 competing synthetic probe\n"
MAX_BODY = 64 * 1024


class ProbeError(Exception):
    """A failure with a fixed operator-safe explanation."""


def request(host, method, target, *, token=None, body=None, metadata=False):
    headers = {"Accept": "application/json"} if metadata else {}
    if token is not None:
        headers["Authorization"] = f"OAuth {token}"
    if body is not None:
        headers["Content-Type"] = "application/octet-stream"
    connection = http.client.HTTPSConnection(host, port=443, timeout=10)
    try:
        connection.request(method, target, body=body, headers=headers)
        with connection.getresponse() as response:
            if response.status != 200 or not metadata:
                return response.status, None
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ProbeError("Provider response exceeded the size limit.")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ProbeError("Provider response did not contain an object.")
            return response.status, data
    finally:
        connection.close()


def api(token, method, endpoint="", *, metadata=False, **params):
    return request(API_HOST, method, f"{API_PATH}{endpoint}?{urlencode(params)}", token=token, metadata=metadata)


def folder_contents(token, *, allow_create=False):
    status, data = api(token, "GET", path=FOLDER, limit=2, metadata=True)
    if status == 404 and allow_create:
        status, _ = api(token, "PUT", path=FOLDER)
        if status != 201:
            raise ProbeError("Folder creation did not return HTTP 201. Inspect the test folder manually.")
        status, data = api(token, "GET", path=FOLDER, limit=2, metadata=True)
    if status != 200 or data.get("type") != "dir" or data.get("path") != f"disk:{FOLDER}":
        raise ProbeError("Could not verify the exact test folder.")
    embedded = data.get("_embedded")
    if not isinstance(embedded, dict):
        raise ProbeError("Folder listing is missing.")
    items, total = embedded.get("items"), embedded.get("total")
    if (
        not isinstance(items, list)
        or type(total) is not int
        or len(items) != total
        or any(not isinstance(item, dict) for item in items)
    ):
        raise ProbeError("Could not verify the complete test folder listing.")
    return [item.get("path") for item in items]


def upload_target(token, path):
    status, data = api(token, "GET", "/upload", path=path, overwrite="false", metadata=True)
    if status != 200 or data.get("method") != "PUT" or data.get("templated") is not False:
        raise ProbeError("Provider did not issue a concrete PUT upload URL.")
    href = data.get("href")
    if not isinstance(href, str) or not re.fullmatch(r"[!-~]{1,8192}", href):
        raise ProbeError("Provider issued an invalid upload URL.")
    url = urlsplit(href)
    authority = UPLOAD_AUTHORITY.fullmatch(url.netloc)
    if (
        url.scheme != "https"
        or not authority
        or not re.fullmatch(r"/upload-target/[A-Za-z0-9._~-]+", url.path)
        or url.path.rsplit("/", 1)[-1] in (".", "..")
        or "#" in href
        or "\\" in href
    ):
        raise ProbeError("Provider issued an upload URL outside the approved destination.")
    return authority[1], url.path + (f"?{url.query}" if url.query else "")


def competitor_identity(token, path):
    status, data = api(token, "GET", path=path, metadata=True)
    if (
        status != 200
        or data.get("type") != "file"
        or data.get("path") != f"disk:{path}"
        or data.get("sha256") != hashlib.sha256(COMPETITOR).hexdigest()
        or data.get("size") != len(COMPETITOR)
    ):
        raise ProbeError("Metadata did not verify the competing file and its contents.")
    resource_id, revision = data.get("resource_id"), data.get("revision")
    if not isinstance(resource_id, str) or not resource_id or type(revision) is not int:
        raise ProbeError("Provider metadata did not include the competing file identity and revision.")
    return resource_id, revision


def probe(token):
    if folder_contents(token, allow_create=True):
        raise ProbeError("The test folder must be empty.")
    path = f"{FOLDER}/p23-t19-{uuid.uuid4().hex}.txt"
    original_target = upload_target(token, path)
    competing_target = upload_target(token, path)
    if original_target == competing_target or folder_contents(token):
        raise ProbeError("Could not verify distinct upload URLs and an empty test folder.")
    competing_status, _ = request(competing_target[0], "PUT", competing_target[1], body=COMPETITOR)
    if competing_status != 201:
        raise ProbeError("Competing upload did not return HTTP 201. Inspect the test folder manually.")
    before = competitor_identity(token, path)
    if folder_contents(token) != [f"disk:{path}"]:
        raise ProbeError("Folder listing did not verify the competing file as the sole entry.")

    original_status, _ = request(original_target[0], "PUT", original_target[1], body=FIRST)
    if original_status == 201:
        raise ProbeError("Unsafe HTTP 201. Provider accepted the original upload despite the competing file.")
    if original_status == 202:
        raise ProbeError("Pending HTTP 202. Inspect the test folder manually after the transfer settles.")
    if original_status != 409:
        raise ProbeError("Original upload did not return HTTP 409. Inspect the test folder manually.")
    after = competitor_identity(token, path)
    if after != before or folder_contents(token) != [f"disk:{path}"]:
        raise ProbeError("Could not verify unchanged competitor identity and absence of alternate files.")


def deadline(_signal, _frame):
    raise ProbeError("Probe deadline exceeded. Inspect the test folder manually.")


def main():
    if len(sys.argv) != 1 or not sys.stdin.isatty() or not sys.stderr.isatty():
        print("Run interactively with no arguments.", file=sys.stderr)
        return 2
    if "SSLKEYLOGFILE" in os.environ:
        print("Unset SSLKEYLOGFILE before running this probe.", file=sys.stderr)
        return 2
    print(
        f"This probe can create {FOLDER} at the Disk root and leave a synthetic test file. "
        "Use a dedicated test OAuth grant. Disk write scope can apply to the whole Disk.",
        file=sys.stderr,
    )
    try:
        with open("/dev/tty", "r", encoding="utf-8"):
            if input(f"Type {CONSENT!r} to authorize this run: ") != CONSENT:
                print("Consent was not given.", file=sys.stderr)
                return 2
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Dedicated Yandex Disk test OAuth token: ")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", token):
            raise ProbeError("Invalid OAuth token input.")
        previous_handler = signal.signal(signal.SIGALRM, deadline)
        try:
            signal.setitimer(signal.ITIMER_REAL, 60)
            probe(token)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
    except ProbeError as exc:
        print(f"Inconclusive. {exc}", file=sys.stderr)
        return 1
    except (OSError, http.client.HTTPException, ValueError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("Inconclusive. Probe stopped. Inspect the test folder before taking further action.", file=sys.stderr)
        return 1
    print("Verified HTTP 409, unchanged competing file, and no alternate file.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
