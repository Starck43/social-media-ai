"""Read Google Drive folder metadata through the fixed Drive v3 endpoint."""

from __future__ import annotations

import asyncio
import json
import re

import httpx

SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"
_FOLDER = "application/vnd.google-apps.folder"
_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_FIELDS = "id,name,mimeType,parents,trashed,driveId"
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

    async def _get(self, file_id: str, params: dict) -> dict:
        url = f"{_FILES_URL}/{file_id}" if file_id else _FILES_URL
        try:
            async with self._client.stream("GET", url, params=params) as response:
                if response.status_code == 401:
                    raise DriveError("oauth_reauth_required")
                if response.status_code in (400, 404):
                    raise DriveError("drive_invalid_folder")
                if response.status_code == 403:
                    raise DriveError("drive_access_denied")
                if response.status_code != 200:
                    raise DriveError("drive_unavailable")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise DriveError("drive_invalid_response")
                body = bytearray()
                async for chunk in response.aiter_bytes(8192):
                    if len(body) + len(chunk) > _MAX_RESPONSE:
                        raise DriveError("drive_invalid_response")
                    body.extend(chunk)
            payload = json.loads(body)
        except httpx.HTTPError:
            raise DriveError("drive_unavailable") from None
        except (ValueError, RecursionError):
            raise DriveError("drive_invalid_response") from None
        if not isinstance(payload, dict):
            raise DriveError("drive_invalid_response")
        return payload

    async def root(self) -> str:
        try:
            async with asyncio.timeout(10), self._client:
                return _folder(await self._get("root", {"fields": _FIELDS}))["id"]
        except TimeoutError:
            raise DriveError("drive_unavailable") from None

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
            payload = await self._get(current, {"fields": _FIELDS})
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
        try:
            async with asyncio.timeout(15), self._client:
                path = await self._in_my_drive(root_id, candidate_id)
                return {**path[-1], "path": path}
        except TimeoutError:
            raise DriveError("drive_unavailable") from None

    async def browse(self, root_id: str, parent_id: str, page_token: str) -> dict:
        root_id = folder_id(root_id)
        parent_id = folder_id(parent_id) if parent_id else root_id
        if not valid_page_token(page_token):
            raise DriveError("drive_invalid_page")
        try:
            async with asyncio.timeout(15), self._client:
                if parent_id != root_id:
                    await self._in_my_drive(root_id, parent_id)
                params = {
                    "q": f"'{parent_id}' in parents and mimeType = '{_FOLDER}' and trashed = false",
                    "corpora": "user",
                    "spaces": "drive",
                    "fields": f"nextPageToken,incompleteSearch,files({_FIELDS})",
                    "pageSize": _PAGE_SIZE,
                    "orderBy": "name_natural",
                }
                if page_token:
                    params["pageToken"] = page_token
                payload = await self._get("", params)
        except TimeoutError:
            raise DriveError("drive_unavailable") from None
        next_page = payload.get("nextPageToken", "")
        files = payload.get("files", [])
        if (
            payload.get("incompleteSearch")
            or not valid_page_token(next_page)
            or not isinstance(files, list)
            or len(files) > _PAGE_SIZE
        ):
            raise DriveError("drive_invalid_response")
        folders = []
        for item in files:
            if not isinstance(item, dict) or item.get("parents") != [parent_id]:
                raise DriveError("drive_invalid_response")
            folder = _folder(item)
            if folder["id"] == root_id:
                raise DriveError("drive_invalid_response")
            folders.append(folder)
        return {"root_id": root_id, "folders": folders, "next_page_token": next_page}
