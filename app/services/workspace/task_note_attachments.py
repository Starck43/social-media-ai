"""Encrypted tenant-scoped file storage for task note attachments.

Files are stored outside static roots with 0o700 directories and 0o600 files,
encrypted with a domain-separated Fernet key, and verified by SHA-256 on read.
Caller must independently enforce tenant, task, and note audience permissions.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.services.attachments.cipher import ExportArtifactUnavailable, ExportCipher

MAX_NOTE_ATTACHMENTS_TOTAL_BYTES = 5 * 1024 * 1024  # 5 MB total per note
MAX_NOTE_ATTACHMENTS_COUNT = 10

_REJECTED_EXTENSIONS = frozenset(
    {
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".msi",
        ".apk",
        ".dmg",
        ".sh",
        ".bash",
        ".bat",
        ".cmd",
        ".com",
        ".scr",
        ".pif",
        ".reg",
        ".ps1",
        ".vbs",
        ".jar",
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".php",
        ".html",
        ".htm",
        ".xhtml",
        ".svg",
        ".svgz",
    }
)
_SAFE_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,62}/[a-z0-9][a-z0-9.+-]{0,62}\Z")


class NoteAttachmentError(ValueError):
    """Rejected or unreadable task note attachment."""

    def __init__(self, code: str, user_message: str):
        super().__init__(code)
        self.code = code
        self.user_message = user_message


@dataclass(frozen=True)
class PreparedNoteFile:
    filename: str
    content_type: str
    data: bytes
    size_bytes: int
    sha256: str


def _root_dir() -> Path:
    from app.core.config import settings

    if settings.ATTACHMENT_STORAGE_DIR is not None:
        return settings.ATTACHMENT_STORAGE_DIR / "task_notes"
    return (Path("data") / "task_note_attachments").resolve()


def _cipher() -> ExportCipher:
    from app.core.config import settings

    try:
        return ExportCipher(settings.CREDENTIALS_KEY, max_bytes=MAX_NOTE_ATTACHMENTS_TOTAL_BYTES)
    except ExportArtifactUnavailable:
        raise NoteAttachmentError("storage_unavailable", "Хранилище вложений недоступно.") from None


def sanitize_filename(raw_name: str | None) -> str:
    name = (raw_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f").strip()
    name = name.lstrip(".")
    if not name:
        name = "file"
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 16:
            name = f"{stem[: 180 - len(ext) - 1]}.{ext}"
        else:
            name = name[:180]
    return name


def _safe_content_type(filename: str, declared: str | None) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    candidate = guessed or (declared or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
    if not _SAFE_MIME_RE.match(candidate) or candidate in ("text/html", "application/xhtml+xml", "image/svg+xml"):
        return "application/octet-stream"
    return candidate


def prepare_note_files(
    raw_files: list[tuple[str | None, str | None, bytes]],
    *,
    existing_count: int = 0,
    existing_total_bytes: int = 0,
) -> list[PreparedNoteFile]:
    if not raw_files:
        return []
    if existing_count + len(raw_files) > MAX_NOTE_ATTACHMENTS_COUNT:
        raise NoteAttachmentError(
            "too_many_files",
            f"Можно прикрепить не более {MAX_NOTE_ATTACHMENTS_COUNT} файлов к одной заметке.",
        )
    prepared: list[PreparedNoteFile] = []
    running_total = existing_total_bytes
    for raw_name, raw_mime, data in raw_files:
        filename = sanitize_filename(raw_name)
        ext = Path(filename).suffix.lower()
        if ext in _REJECTED_EXTENSIONS:
            raise NoteAttachmentError(
                "file_type_rejected",
                f"Файлы типа {ext} нельзя прикреплять к заметкам.",
            )
        if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
            raise NoteAttachmentError("file_empty", f"Файл «{filename}» пустой.")
        payload = bytes(data)
        running_total += len(payload)
        if running_total > MAX_NOTE_ATTACHMENTS_TOTAL_BYTES:
            raise NoteAttachmentError(
                "files_too_large",
                "Суммарный размер файлов не должен превышать 5 МБ.",
            )
        prepared.append(
            PreparedNoteFile(
                filename=filename,
                content_type=_safe_content_type(filename, raw_mime),
                data=payload,
                size_bytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
            )
        )
    return prepared


def _blob_path(tenant_id: int, note_id: UUID, attachment_id: UUID) -> Path:
    if type(tenant_id) is not int or tenant_id <= 0:
        raise NoteAttachmentError("invalid_scope", "Недоступное вложение.")
    return _root_dir() / str(tenant_id) / str(note_id) / f"{attachment_id}.enc"


def save_blob(tenant_id: int, note_id: UUID, attachment_id: UUID, data: bytes) -> None:
    target = _blob_path(tenant_id, note_id, attachment_id)
    encrypted = _cipher().seal(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    for directory in (_root_dir(), _root_dir() / str(tenant_id), target.parent):
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted.token.encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_blob(tenant_id: int, note_id: UUID, attachment_id: UUID, *, expected_sha256: str, expected_size: int) -> bytes:
    target = _blob_path(tenant_id, note_id, attachment_id)
    try:
        token = target.read_bytes().decode("ascii")
        return _cipher().open(
            token,
            expected_hash=f"sha256:{expected_sha256}",
            expected_size=expected_size,
        )
    except (OSError, UnicodeDecodeError, ExportArtifactUnavailable):
        raise NoteAttachmentError("attachment_unavailable", "Файл вложения недоступен.") from None


def delete_blob(tenant_id: int, note_id: UUID, attachment_id: UUID) -> None:
    try:
        target = _blob_path(tenant_id, note_id, attachment_id)
        target.unlink(missing_ok=True)
        try:
            target.parent.rmdir()
        except OSError:
            pass
    except Exception:
        pass


def delete_note_blobs(tenant_id: int, note_id: UUID) -> None:
    try:
        note_dir = _root_dir() / str(tenant_id) / str(note_id)
        if note_dir.is_dir():
            shutil.rmtree(note_dir, ignore_errors=True)
    except Exception:
        pass
