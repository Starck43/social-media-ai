"""Encrypted owner-scoped artifact store and export/publication policy gates (P22-T95).

Reuses the existing `AttachmentSpool` (0o700/0o600 directories/files, encrypted
at rest via `ExportCipher`, TTL expiry, size limits) and `chat_attachments`
PNG magic-byte/dimension validation. Never exposes filesystem paths or public URLs.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.attachments.spool import AttachmentSpool, SpoolRejected
from app.services.chat_attachments import AttachmentValidationError, _validate_image_bytes
from app.services.media_generation.contracts import (
    ImageDraftArtifact,
    ImageDraftAuthorizationError,
    ImageDraftPolicyRefusedError,
    ImageDraftProviderError,
    is_valid_artifact_id,
)


class ImageDraftArtifactStore:
    """Tenant + owner scoped lifecycle for generated draft image artifacts."""

    def __init__(
        self,
        root_dir: str | Path | None = None,
        *,
        encryption_key: str | None = None,
        ttl_seconds: int = 1800,
        max_file_bytes: int = 5 * 1024 * 1024,
        max_total_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        base = (
            Path(root_dir)
            if root_dir is not None
            else (
                (settings.ATTACHMENT_STORAGE_DIR / "image-drafts")
                if settings.ATTACHMENT_STORAGE_DIR
                else (Path(tempfile.gettempdir()) / "social-media-ai-image-drafts")
            )
        )
        self.root_dir = base
        self.ttl_seconds = int(ttl_seconds)
        self._spool = AttachmentSpool(
            root_dir=base / "spool",
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
            ttl_seconds=ttl_seconds,
            encryption_key=encryption_key,
        )

    @staticmethod
    def _validate_scope(tenant_id: int, owner_user_id: int) -> None:
        if type(tenant_id) is not int or tenant_id <= 0 or type(owner_user_id) is not int or owner_user_id <= 0:
            raise ImageDraftAuthorizationError("artifact_scope_invalid")

    def _meta_path(self, tenant_id: int, owner_user_id: int, artifact_id: str, *, create: bool = False) -> Path:
        self._validate_scope(tenant_id, owner_user_id)
        if not is_valid_artifact_id(artifact_id):
            raise ImageDraftAuthorizationError("artifact_access_denied")
        actor_dir = self.root_dir / "meta" / f"t_{tenant_id}" / f"u_{owner_user_id}"
        if create:
            actor_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.root_dir, 0o700)
                os.chmod(actor_dir, 0o700)
            except OSError:
                pass
        return actor_dir / f"{artifact_id}.json"

    def store_draft(self, artifact: ImageDraftArtifact, raw_bytes: bytes) -> ImageDraftArtifact:
        """Validate PNG bytes, encrypt into AttachmentSpool, and store owner metadata."""
        self._validate_scope(artifact.tenant_id, artifact.owner_user_id)
        if not is_valid_artifact_id(artifact.artifact_id):
            raise ImageDraftProviderError("invalid_artifact_id")
        try:
            width, height = _validate_image_bytes(raw_bytes, artifact.mime_type)
        except AttachmentValidationError:
            raise ImageDraftProviderError("invalid_generated_image_bytes") from None
        if width != artifact.width or height != artifact.height:
            raise ImageDraftProviderError("generated_image_dimension_mismatch")

        try:
            spooled = self._spool.put(
                artifact.tenant_id,
                artifact.artifact_id,
                0,
                raw_bytes,
                mime=artifact.mime_type,
            )
        except SpoolRejected:
            raise ImageDraftProviderError("artifact_spool_rejected") from None

        if spooled.sha256 != artifact.sha256 or spooled.size != artifact.size_bytes:
            self._spool.discard(artifact.tenant_id, artifact.artifact_id)
            raise ImageDraftProviderError("artifact_integrity_mismatch")

        meta_path = self._meta_path(artifact.tenant_id, artifact.owner_user_id, artifact.artifact_id, create=True)
        payload = {
            **artifact.to_safe_dict(),
            "expires_ts": time.time() + self.ttl_seconds,
        }
        meta_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(meta_path, 0o600)
        except OSError:
            pass
        return artifact

    def get_metadata(self, tenant_id: int, actor_user_id: int, artifact_id: str) -> dict[str, Any]:
        """Return safe metadata only for the owning (tenant_id, actor_user_id)."""
        meta_path = self._meta_path(tenant_id, actor_user_id, artifact_id, create=False)
        if not meta_path.exists():
            raise ImageDraftAuthorizationError("artifact_access_denied")
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            raise ImageDraftAuthorizationError("artifact_access_denied") from None
        if (
            payload.get("tenant_id") != tenant_id
            or payload.get("owner_user_id") != actor_user_id
            or float(payload.get("expires_ts", 0)) <= time.time()
        ):
            raise ImageDraftAuthorizationError("artifact_access_denied")
        payload.pop("expires_ts", None)
        return payload

    def read_draft_bytes(self, tenant_id: int, actor_user_id: int, artifact_id: str) -> bytes:
        """Decrypt and return draft bytes only after verifying tenant, owner, and SHA-256."""
        meta = self.get_metadata(tenant_id, actor_user_id, artifact_id)
        try:
            return self._spool.read(tenant_id, artifact_id, 0, expected_sha256=str(meta["sha256"]))
        except (FileNotFoundError, SpoolRejected, ValueError):
            raise ImageDraftAuthorizationError("artifact_access_denied") from None

    def discard(self, tenant_id: int, actor_user_id: int, artifact_id: str) -> None:
        meta_path = self._meta_path(tenant_id, actor_user_id, artifact_id, create=False)
        if not meta_path.exists():
            raise ImageDraftAuthorizationError("artifact_access_denied")
        self._spool.discard(tenant_id, artifact_id)
        try:
            meta_path.unlink()
        except OSError:
            pass

    @staticmethod
    def require_workspace_upload_policy(
        artifact: ImageDraftArtifact,
        *,
        approval_id: str | None = None,
        approval_verified: bool = False,
        file_workspace_writes_enabled: bool | None = None,
    ) -> None:
        """Refuse workspace artifact upload unless existing write gate AND separate approval pass."""
        writes_enabled = (
            bool(settings.FILE_WORKSPACE_ACTIONS_ENABLED)
            if file_workspace_writes_enabled is None
            else bool(file_workspace_writes_enabled)
        )
        if not writes_enabled:
            raise ImageDraftPolicyRefusedError(
                "file_workspace_writes_disabled",
                "Workspace file upload is disabled while file workspace write gates are off.",
            )
        if not approval_verified or not isinstance(approval_id, str) or not approval_id.strip():
            raise ImageDraftPolicyRefusedError(
                "workspace_upload_approval_required",
                "Uploading a generated draft to workspace files requires a separate verified approval.",
            )

    @staticmethod
    def require_publication_policy(
        artifact: ImageDraftArtifact,
        *,
        approval_id: str | None = None,
        approval_verified: bool = False,
    ) -> None:
        """Refuse publication unless a separate verified publication approval exists."""
        if not approval_verified or not isinstance(approval_id, str) or not approval_id.strip():
            raise ImageDraftPolicyRefusedError(
                "publication_approval_required",
                "Publishing a generated draft requires a separate verified approval.",
            )
