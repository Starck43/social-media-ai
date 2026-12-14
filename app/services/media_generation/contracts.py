"""Typed contracts and redacted error taxonomy for image draft generation (P22-T95).

Image generation is explicitly modeled as a separate typed media operation
(`media.generate_image_draft`, category `media_generation`), never as document
conversion. All denials carry stable redacted codes and never leak prompts,
credentials, tokens, or filesystem paths.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

OPERATION_NAME = "media.generate_image_draft"
OPERATION_CATEGORY = "media_generation"
DOCUMENT_CONVERSION_OPERATIONS: frozenset[str] = frozenset(
    {"document.convert", "document.export", "document.render", "document.transform"}
)

REQUIRED_MODEL_OPERATION_CAPABILITY = "image_generation"
REQUIRED_GRANT_CAPABILITY = "image"

ALLOWED_ASPECT_RATIOS: tuple[str, ...] = ("1:1", "16:9", "9:16", "4:3", "3:4")
ASPECT_RATIO_DIMENSIONS: dict[str, tuple[int, int]] = {
    "1:1": (512, 512),
    "16:9": (640, 360),
    "9:16": (360, 640),
    "4:3": (640, 480),
    "3:4": (480, 640),
}
ALLOWED_OUTPUT_FORMATS: tuple[str, ...] = ("png",)
ALLOWED_SOURCE_SURFACES: tuple[str, ...] = ("page", "task", "agent_tool")
ALLOWED_INPUT_KINDS: tuple[str, ...] = ("staged_attachment", "knowledge_snippet", "knowledge_document")
FORBIDDEN_PAYER_SOURCES: frozenset[str] = frozenset({"schedule_alias", "legacy_schedule", "implicit_schedule"})

MIN_PROMPT_CHARS = 3
MAX_PROMPT_CHARS = 2000
MAX_SELECTED_INPUTS = 3
MAX_SCENARIO_GUIDANCE_CHARS = 800

_ARTIFACT_ID_RE = re.compile(r"^[a-z0-9_-]{8,64}$")
_SAFE_REF_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ImageDraftError(RuntimeError):
    """Base redacted fail-closed error for image draft generation."""

    http_status: int = 400

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.safe_message = message or code
        super().__init__(f"image_draft_error:{code}")


class ImageDraftValidationError(ImageDraftError):
    http_status = 422


class ImageDraftDisabledError(ImageDraftError):
    http_status = 503


class ImageDraftProviderError(ImageDraftError):
    http_status = 503


class ImageDraftQuotaDeniedError(ImageDraftError):
    http_status = 402


class ImageDraftAuthorizationError(ImageDraftError):
    http_status = 403


class ImageDraftAttachmentDeniedError(ImageDraftError):
    http_status = 403


class ImageDraftPolicyRefusedError(ImageDraftError):
    http_status = 403


class SelectedInputRef(BaseModel):
    """One explicitly selected optional input to re-authorize server-side."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["staged_attachment", "knowledge_snippet", "knowledge_document"]
    ref_id: str | int

    @field_validator("ref_id")
    @classmethod
    def _validate_ref_id(cls, value: str | int) -> str | int:
        if isinstance(value, bool):
            raise ValueError("invalid_ref_id")
        if isinstance(value, int):
            if value <= 0:
                raise ValueError("invalid_ref_id")
            return value
        text = value.strip()
        if not _SAFE_REF_ID_RE.fullmatch(text):
            raise ValueError("invalid_ref_id")
        return text


class RunAttribution(BaseModel):
    """T85/T97 attribution pin: binds run, consent and payer without schedule aliases."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_surface: Literal["page", "task", "agent_tool"] = "page"
    task_id: int | None = Field(default=None, gt=0)
    task_run_id: int | None = Field(default=None, gt=0)
    task_revision: int | None = Field(default=None, gt=0)
    payer_user_id: int | None = Field(default=None, gt=0)
    consent_version: int | None = Field(default=None, gt=0)
    payer_source: str = Field(default="explicit_actor", max_length=40)

    @model_validator(mode="after")
    def _validate_attribution(self) -> "RunAttribution":
        source = (self.payer_source or "").strip().lower()
        if source in FORBIDDEN_PAYER_SOURCES:
            raise ImageDraftPolicyRefusedError(
                "schedule_alias_attribution_forbidden",
                "Schedule alias cannot be used for image draft cost attribution.",
            )
        if self.source_surface == "task" or self.task_id is not None or self.task_run_id is not None:
            if self.task_id is None or self.task_run_id is None or self.task_revision is None:
                raise ImageDraftPolicyRefusedError(
                    "task_run_pin_required",
                    "Typed task generation must pin task_id, task_run_id, and task_revision.",
                )
            if self.payer_user_id is None or self.consent_version is None:
                raise ImageDraftPolicyRefusedError(
                    "payer_consent_pin_required",
                    "Typed task generation must pin an explicit payer_user_id and consent_version.",
                )
        return self


class ImageDraftRequest(BaseModel):
    """Typed request for `media.generate_image_draft`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["media.generate_image_draft"] = OPERATION_NAME
    prompt: str = Field(min_length=MIN_PROMPT_CHARS, max_length=MAX_PROMPT_CHARS)
    aspect_ratio: Literal["1:1", "16:9", "9:16", "4:3", "3:4"] = "1:1"
    output_format: Literal["png"] = "png"
    model_id: int | None = Field(default=None, gt=0)
    scenario_id: int | None = Field(default=None, gt=0)
    selected_inputs: tuple[SelectedInputRef, ...] = Field(default=(), max_length=MAX_SELECTED_INPUTS)
    attribution: RunAttribution = Field(default_factory=RunAttribution)
    publish_requested: bool = False
    workspace_upload_requested: bool = False

    @field_validator("prompt")
    @classmethod
    def _normalize_prompt(cls, value: str) -> str:
        cleaned = " ".join(value.strip().split())
        if len(cleaned) < MIN_PROMPT_CHARS:
            raise ValueError("prompt_too_short")
        return cleaned


DraftLifecycleStatus = Literal["queued", "running", "completed", "failed", "denied"]


@dataclass(frozen=True)
class ProgressEvent:
    status: DraftLifecycleStatus
    code: str
    at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass(frozen=True)
class ImageDraftProgress:
    status: DraftLifecycleStatus
    events: tuple[ProgressEvent, ...]
    failure_code: str | None = None


@dataclass(frozen=True)
class AuthorizedSelectedInput:
    kind: str
    ref_id: str
    title: str
    boundary: str
    content_digest: str
    excerpt: str


@dataclass(frozen=True)
class ShapedImageBrief:
    prompt_text: str
    scenario_id: int | None = None
    scenario_name: str | None = None
    guidance_excerpt: str | None = None
    input_refs: tuple[dict[str, str], ...] = ()
    brief_sha256: str = ""


@dataclass(frozen=True)
class ImageDraftArtifact:
    artifact_id: str
    tenant_id: int
    owner_user_id: int
    operation: str
    operation_category: str
    mime_type: str
    width: int
    height: int
    size_bytes: int
    sha256: str
    provider_mode: str
    model_id: int
    model_identifier: str
    catalog_id: str
    created_at: str
    expires_at: str
    status: Literal["draft"] = "draft"
    published: bool = False
    uploaded_to_workspace: bool = False
    charged_usd: Decimal = Decimal("0")
    source_surface: str = "page"
    task_id: int | None = None
    task_run_id: int | None = None
    task_revision: int | None = None
    payer_user_id: int | None = None
    consent_version: int | None = None
    scenario_id: int | None = None
    selected_input_refs: tuple[dict[str, str], ...] = ()

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "tenant_id": self.tenant_id,
            "owner_user_id": self.owner_user_id,
            "operation": self.operation,
            "operation_category": self.operation_category,
            "mime_type": self.mime_type,
            "width": self.width,
            "height": self.height,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "provider_mode": self.provider_mode,
            "model_id": self.model_id,
            "model_identifier": self.model_identifier,
            "catalog_id": self.catalog_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "published": self.published,
            "uploaded_to_workspace": self.uploaded_to_workspace,
            "charged_usd": str(self.charged_usd),
            "source_surface": self.source_surface,
            "task_id": self.task_id,
            "task_run_id": self.task_run_id,
            "task_revision": self.task_revision,
            "payer_user_id": self.payer_user_id,
            "consent_version": self.consent_version,
            "scenario_id": self.scenario_id,
            "selected_input_refs": list(self.selected_input_refs),
        }


@dataclass(frozen=True)
class ImageDraftResult:
    artifact: ImageDraftArtifact
    progress: ImageDraftProgress
    brief: ShapedImageBrief
    provider_mode: str
    charged_usd: Decimal


def is_valid_artifact_id(value: str) -> bool:
    return isinstance(value, str) and bool(_ARTIFACT_ID_RE.fullmatch(value))
