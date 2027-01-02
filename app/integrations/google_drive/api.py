"""Google Drive v3 metadata, bounded text reads and create-only uploads."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from contextlib import asynccontextmanager
from hashlib import sha256

import httpx

from app.integrations.file_workspace.plain_text import (
    MAX_INPUT_BYTES,
    PlainTextExtractionError,
    create_text_payload,
    extract_plain_text,
)

SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"
_FOLDER = "application/vnd.google-apps.folder"
_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_FIELDS = "id,name,mimeType,parents,trashed,driveId"
_TEXT_FIELDS = _FIELDS + ",size,version,sha256Checksum"
_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
_PAGE_SIZE = 50
_MAX_RESPONSE = 128 * 1024
_MAX_DEPTH = 32
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)


class DriveError(RuntimeError):
    """A stable error code without provider payloads or request secrets."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def folder_id(value: object) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None or value == "root":
        raise DriveError("drive_invalid_folder")
    return value


def valid_page_token(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 2048 and all(33 <= ord(char) <= 126 for char in value)


def bearer(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", value, re.ASCII) is None:
        raise DriveError("oauth_exchange_failed")
    return value


def _folder(payload: object) -> dict[str, str]:
    if (
        not isinstance(payload, dict)
        or payload.get("mimeType") != _FOLDER
        or payload.get("trashed") is not False
        or payload.get("driveId")
    ):
        raise DriveError("drive_invalid_folder")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise DriveError("drive_invalid_folder")
    return {"id": folder_id(payload.get("id")), "name": name[:512]}


def validate_create(name: str, text: str) -> None:
    try:
        extract_plain_text(create_text_payload(name, text), name=name)
    except ValueError:
        raise DriveError("drive_invalid_text") from None


def _text_file(item: dict, parent: str) -> dict:
    if (
        item.get("parents") != [parent]
        or item.get("mimeType") != "text/plain"
        or item.get("trashed") is not False
        or item.get("driveId")
        or not isinstance(item.get("size"), str)
        or not re.fullmatch("[0-9]{1,16}", item["size"])
        or int(item["size"]) > MAX_INPUT_BYTES
    ):
        raise DriveError("drive_invalid_file")
    try:
        extract_plain_text(b"", name=item.get("name"))
    except PlainTextExtractionError:
        raise DriveError("drive_invalid_file") from None
    if not isinstance(item.get("id"), str) or item["id"] == "root" or not _ID.fullmatch(item["id"]):
        raise DriveError("drive_invalid_file")
    return {"id": item["id"], "name": item["name"], "size": int(item["size"])}


class DriveMetadata:
    def __init__(self, access_token: str):
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {bearer(access_token)}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            timeout=httpx.Timeout(8.0, connect=4.0),
            follow_redirects=False,
            trust_env=False,
        )

    @asynccontextmanager
    async def _session(self):
        try:
            async with asyncio.timeout(20), self._client:
                yield
        except (httpx.HTTPError, TimeoutError):
            raise DriveError("drive_unavailable") from None

    async def _bytes(self, url, params, limit, *, upload=None) -> bytes:
        options = {}
        if upload is not None:
            options = {"content": upload[0], "headers": {"Content-Type": upload[1]}}
        async with self._client.stream("POST" if upload else "GET", url, params=params, **options) as response:
            if response.status_code == 401:
                raise DriveError("oauth_reauth_required")
            if response.status_code in (400, 404):
                raise DriveError("drive_invalid_folder")
            if response.status_code == 403:
                raise DriveError("drive_access_denied")
            if response.status_code == 409 and upload:
                raise DriveError("drive_name_conflict")
            if response.status_code != 200:
                raise DriveError("drive_unavailable")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise DriveError("drive_invalid_response")
            body = bytearray()
            async for chunk in response.aiter_bytes(8192):
                if len(body) + len(chunk) > limit:
                    raise DriveError("drive_invalid_response")
                body.extend(chunk)
            return bytes(body)

    async def _json(self, file_id: str, params: dict, *, upload=None) -> dict:
        url = f"{_FILES_URL}/{file_id}" if file_id else _FILES_URL
        body = await self._bytes(_UPLOAD_URL if upload else url, params, _MAX_RESPONSE, upload=upload)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise DriveError("drive_invalid_response") from None
        if not isinstance(payload, dict):
            raise DriveError("drive_invalid_response")
        return payload

    async def root(self) -> str:
        async with self._session():
            return _folder(await self._json("root", {"fields": _FIELDS}))["id"]

    async def _in_my_drive(self, root_id: str, candidate_id: str) -> list[dict[str, str]]:
        root_id = folder_id(root_id)
        current = folder_id(candidate_id)
        if current == root_id:
            raise DriveError("drive_invalid_folder")
        path = []
        visited: set[str] = set()
        for _ in range(_MAX_DEPTH):
            if current in visited:
                break
            visited.add(current)
            payload = await self._json(current, {"fields": _FIELDS})
            item = _folder(payload)
            if item["id"] != current:
                break
            path.append(item)
            parents = payload.get("parents")
            if not isinstance(parents, list) or len(parents) != 1:
                break
            current = folder_id(parents[0])
            if current == root_id:
                return list(reversed(path))
        raise DriveError("drive_invalid_folder")

    async def selected_folder(self, root_id: str, candidate_id: str) -> dict:
        async with self._session():
            path = await self._in_my_drive(root_id, candidate_id)
            return {**path[-1], "path": path}

    async def _children(self, root_id, parent_id, query, page_token="", *, fields=_FIELDS):
        root_id = folder_id(root_id)
        parent_id = folder_id(parent_id)
        if not valid_page_token(page_token):
            raise DriveError("drive_invalid_page")
        if parent_id != root_id:
            await self._in_my_drive(root_id, parent_id)
        params = {
            "q": f"'{parent_id}' in parents and {query} and trashed = false",
            "corpora": "user",
            "spaces": "drive",
            "fields": f"nextPageToken,incompleteSearch,files({fields})",
            "pageSize": _PAGE_SIZE,
            "orderBy": "name_natural",
        }
        if page_token:
            params["pageToken"] = page_token
        payload = await self._json("", params)
        next_page = payload.get("nextPageToken", "")
        files = payload.get("files", [])
        if (
            payload.get("incompleteSearch")
            or not valid_page_token(next_page)
            or not isinstance(files, list)
            or len(files) > _PAGE_SIZE
            or any(not isinstance(item, dict) or item.get("parents") != [parent_id] for item in files)
        ):
            raise DriveError("drive_invalid_response")
        return files, next_page

    async def browse(self, root_id: str, parent_id: str, page_token: str) -> dict:
        async with self._session():
            items, token = await self._children(root_id, parent_id or root_id, f"mimeType = '{_FOLDER}'", page_token)
            folders = [_folder(item) for item in items]
            if any(item["id"] == root_id for item in folders):
                raise DriveError("drive_invalid_response")
            return {"root_id": root_id, "folders": folders, "next_page_token": token}

    async def files(self, root_id: str, folder_id: str, page_token: str = "") -> dict:
        async with self._session():
            return await self._files_page(root_id, folder_id, page_token)

    async def _files_page(self, root_id, folder_id, page_token):
        if folder_id == root_id:
            raise DriveError("drive_invalid_folder")
        items, token = await self._children(
            root_id, folder_id, "mimeType = 'text/plain'", page_token, fields=_FIELDS + ",size"
        )
        files = []
        for item in items:
            try:
                files.append(_text_file(item, folder_id))
            except DriveError:
                continue
        return {"files": files, "next_page_token": token}

    async def task_listing(self, root_id, parent_id, maximum, *, budget):
        """No page tokens in checkpoints. Complete one bounded folder or restart that folder."""
        files, identifiers, visited = [], set(), set()
        token = ""
        async with self._session():
            while token not in visited and len(visited) < 20:
                visited.add(token)
                page = await self._files_page(root_id, parent_id, token)
                for item in page["files"]:
                    if item["id"] in identifiers:
                        raise DriveError("drive_invalid_response")
                    budget -= len(json.dumps(item, ensure_ascii=False).encode()) + 1
                    if budget < 0 or len(files) >= maximum:
                        return files, len(visited), True
                    files.append(item)
                    identifiers.add(item["id"])
                token = page["next_page_token"]
                if not token or len(files) >= maximum:
                    return files, len(visited), bool(token)
            if token in visited:
                raise DriveError("drive_invalid_page")
            return files, len(visited), True

    async def read_text(self, root_id: str, parent_id: str, file_id: str, *, expected=None) -> dict:
        file_id = folder_id(file_id)
        async with self._session():
            await self._in_my_drive(root_id, parent_id)
            before = await self._json(file_id, {"fields": _TEXT_FIELDS})
            item = _text_file(before, parent_id)
            if item["id"] != file_id or not before.get("version") or (expected is not None and item != expected):
                raise DriveError("drive_invalid_file")
            data = await self._bytes(f"{_FILES_URL}/{file_id}", {"alt": "media"}, item["size"])
            after = await self._json(file_id, {"fields": _TEXT_FIELDS})
            if (
                before != after
                or len(data) != item["size"]
                or (before.get("sha256Checksum") and before["sha256Checksum"] != sha256(data).hexdigest())
            ):
                raise DriveError("drive_invalid_file")
            await self._in_my_drive(root_id, parent_id)
            try:
                parsed = extract_plain_text(data, name=item["name"])
            except PlainTextExtractionError:
                raise DriveError("drive_invalid_file") from None
            return {"name": item["name"], "text": parsed.text}

    async def _check_name(self, root_id, parent_id, name):
        if parent_id == root_id:
            raise DriveError("drive_invalid_folder")
        escaped = name.replace("'", r"\'")
        items, token = await self._children(root_id, parent_id, f"name = '{escaped}'")
        if items or token:
            raise DriveError("drive_name_conflict")

    async def prepare_create(self, root_id, parent_id, name, text):
        validate_create(name, text)
        async with self._session():
            await self._check_name(root_id, parent_id, name)
            result = await self._json("generateIds", {"count": 1, "space": "drive", "type": "files"})
            ids = result.get("ids")
            if not isinstance(ids, list) or len(ids) != 1:
                raise DriveError("drive_invalid_response")
            return folder_id(ids[0])

    async def create_text(self, root_id, parent_id, name, text, generated_id, *, before_upload=None):
        validate_create(name, text)
        data = text.encode()
        metadata = {
            "id": folder_id(generated_id),
            "name": name,
            "parents": [folder_id(parent_id)],
            "mimeType": "text/plain",
        }
        boundary = secrets.token_hex(24)
        body = (
            (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                f"{json.dumps(metadata)}\r\n--{boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n"
            ).encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        sent = False
        try:
            async with self._session():
                await self._check_name(root_id, parent_id, name)
                if before_upload is not None:
                    before_upload()
                sent = True
                result = await self._json(
                    "",
                    {"uploadType": "multipart", "fields": _TEXT_FIELDS},
                    upload=(body, f"multipart/related; boundary={boundary}"),
                )
                item = _text_file(result, parent_id)
                if item != {"id": generated_id, "name": name, "size": len(data)} or (
                    result.get("sha256Checksum") and result["sha256Checksum"] != sha256(data).hexdigest()
                ):
                    raise DriveError("drive_invalid_response")
                return {"id": generated_id, "name": name}
        except DriveError as exc:
            if sent and exc.code not in {"oauth_reauth_required", "drive_access_denied", "drive_name_conflict"}:
                raise DriveError("drive_create_unknown") from None
            raise
