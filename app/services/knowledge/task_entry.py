"""Authorized Documents, Files and Knowledge task entry points (P22-T92).

Connects authorized document revisions, knowledge snippets and metadata-only
cloud file catalog entries to the same baseline operations on both the page /
contextual agent and canonical tasks, without touching the P22-T91 conversion
engine, widening dormant providers, rebuilding corpora, or syncing file bytes.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import Field, StrictInt, field_validator, model_validator

from app.core.config import settings
from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id
from app.models import DocumentRevision, KnowledgeDocument, KnowledgeSnippet
from app.models.managers.file_catalog_manager import FileCatalogManager
from app.models.managers.knowledge_manager import BOUNDARIES
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.schemas.business import BusinessSchema
from app.services.knowledge.document_contracts import Boundary
from app.services.knowledge.document_convert import convert_document_text
from app.services.knowledge.document_merge import merge_document_text
from app.services.knowledge.documents import (
    DocumentUnavailable,
    compare_document_text,
    compute_content_hash,
)
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, Visibility, task_service
from app.services.planner.tasks import PlannerUnavailable
from app.types import ActionType

EntryResourceKind = Literal["document_version", "knowledge_snippet", "file_catalog_object"]
EntryFormat = Literal["markdown", "text", "metadata_only"]
EntryOperation = Literal["convert_to_text", "merge_drafts", "compare_drafts", "cite_metadata"]
EntryGranularity = Literal["line", "word"]

ENTRY_TAG = "p22-t92:entry"
UNLINKED_TAG = "p22-t92:unlinked"
_DOC_TAG_RE = re.compile(r"^src:doc:([1-9][0-9]*):rev:([1-9][0-9]*)$")
_SNIPPET_TAG_RE = re.compile(r"^src:snippet:([1-9][0-9]*)$")
_FILE_TAG_RE = re.compile(r"^src:file:([1-9][0-9]*):([1-9][0-9]*)$")
_DERIVATIVE_MARKER = "--- P22-T92 DERIVATIVE ---"
_CITATIONS_MARKER = "--- P22-T92 CITATIONS ---"


class EntryInputRef(BusinessSchema):
    """Typed selector for one authorized document version, snippet, or file entry."""

    kind: EntryResourceKind
    resource_id: StrictInt = Field(gt=0, le=2_147_483_647)
    revision_id: StrictInt | None = Field(default=None, gt=0, le=2_147_483_647)
    connection_id: StrictInt | None = Field(default=None, gt=0, le=2_147_483_647)
    format: EntryFormat = "markdown"
    expected_hash: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_selector(self) -> EntryInputRef:
        if self.kind == "document_version":
            if self.connection_id is not None:
                raise ValueError("connection_id_unsupported_for_document")
            if self.format == "metadata_only":
                raise ValueError("unsupported_format_for_document")
        elif self.kind == "knowledge_snippet":
            if self.revision_id is not None or self.connection_id is not None:
                raise ValueError("extra_selector_for_snippet")
            if self.format == "metadata_only":
                raise ValueError("unsupported_format_for_snippet")
        elif self.kind == "file_catalog_object":
            if self.connection_id is None or self.revision_id is not None:
                raise ValueError("file_requires_connection_id")
            if self.format != "metadata_only":
                raise ValueError("file_catalog_is_metadata_only")
        return self


class EntryRunRequest(BusinessSchema):
    """Single contract for page, contextual agent, API, CLI and canonical task entry."""

    operation: EntryOperation
    boundary: Boundary = "cloud"
    inputs: list[EntryInputRef] = Field(min_length=1, max_length=8)
    granularity: EntryGranularity = "line"
    create_task: bool = False
    task_title: str | None = Field(default=None, max_length=200)
    visibility: Visibility = "private"

    @field_validator("task_title")
    @classmethod
    def clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or "\x00" in cleaned:
            raise ValueError("invalid_task_title")
        return cleaned

    @model_validator(mode="after")
    def validate_operation_inputs(self) -> EntryRunRequest:
        if self.operation == "convert_to_text":
            if len(self.inputs) != 1:
                raise ValueError("convert_requires_single_input")
            item = self.inputs[0]
            if item.kind == "file_catalog_object" or item.format != "markdown":
                raise ValueError("convert_requires_markdown_text_source")
        elif self.operation == "compare_drafts":
            if len(self.inputs) != 2:
                raise ValueError("compare_requires_two_inputs")
            if any(item.kind == "file_catalog_object" for item in self.inputs):
                raise ValueError("compare_unsupported_for_metadata_file")
            if len({item.format for item in self.inputs}) != 1:
                raise ValueError("mixed_formats_unsupported")
        elif self.operation == "merge_drafts":
            if not 2 <= len(self.inputs) <= 8:
                raise ValueError("merge_requires_two_to_eight_inputs")
            if any(item.kind == "file_catalog_object" for item in self.inputs):
                raise ValueError("merge_unsupported_for_metadata_file")
            if len({item.format for item in self.inputs}) != 1:
                raise ValueError("mixed_formats_unsupported")
        elif self.operation == "cite_metadata":
            if not 1 <= len(self.inputs) <= 8:
                raise ValueError("cite_requires_inputs")
        seen_keys = {(item.kind, item.resource_id, item.revision_id, item.connection_id) for item in self.inputs}
        if len(seen_keys) != len(self.inputs):
            raise ValueError("duplicate_input_selector")
        return self


class SourceTypeAvailability(BusinessSchema):
    """Honest availability projection for each document/file/knowledge source type."""

    source_type: str
    label: str
    status: Literal["available", "disabled", "unavailable", "denied"]
    supported_formats: list[str]
    supported_operations: list[str]
    reason: str


class EntrySourcesOut(BusinessSchema):
    """Available authorized inputs plus honest source-type status for a boundary."""

    boundary: Boundary
    source_types: list[SourceTypeAvailability]
    documents: list[dict[str, Any]]
    snippets: list[dict[str, Any]]
    files: list[dict[str, Any]]


class EntryCitation(BusinessSchema):
    """Source/citation ownership preserved on every derivative and task result."""

    kind: EntryResourceKind
    resource_id: int
    revision_id: int | None = None
    connection_id: int | None = None
    status: Literal["available", "unavailable"] = "available"
    title: str
    source_ref: str
    citation_anchor: str
    revision_hash: str
    data_boundary: str
    acl_scope: str
    href: str | None = None
    chat_url: str | None = None
    format: EntryFormat
    lifecycle_state: str | None = None


class EntryTaskSummary(BusinessSchema):
    """Canonical task created from a Documents/Files/Knowledge entry point."""

    task_id: int
    title: str
    visibility: Visibility
    href: str
    unlinked: bool = False


class EntryRunOut(BusinessSchema):
    """Result of the baseline operation in page/agent mode or task mode."""

    status: str
    operation: EntryOperation
    boundary: Boundary
    applied: bool = False
    derivative_format: EntryFormat
    derivative_text: str
    derivative_hash: str
    changes: list[dict[str, Any]] = Field(default_factory=list)
    warning: str | None = None
    citations: list[EntryCitation]
    task: EntryTaskSummary | None = None


class EntryTaskResultOut(BusinessSchema):
    """Live-reauthorized view of a canonical task created by a P22-T92 entry point."""

    task_id: int
    title: str
    visibility: Visibility
    href: str
    operation: str
    boundary: Boundary
    linked: bool
    unavailable_count: int
    derivative_suppressed: bool
    derivative_text: str | None = None
    citations: list[EntryCitation]
    underlying_resources_preserved: bool = True


class EntryUnlinkOut(BusinessSchema):
    """Result of unlinking task bindings while preserving underlying resources."""

    task_id: int
    unlinked_count: int
    linked: bool = False
    underlying_resources_preserved: bool = True


def _require_actor() -> tuple[int, int]:
    tenant_id = current_tenant_id()
    user = get_current_user()
    if tenant_id is None or user is None or not getattr(user, "id", None):
        raise PermissionError("actor_required")
    return tenant_id, int(user.id)


def _bound_label(prefix: str, title: str, suffix: str) -> str:
    clean = " ".join(str(title or "").split())
    if not clean or not clean.isprintable():
        clean = "Источник"
    reserved = len(prefix) + len(suffix) + 2
    head = clean[: max(1, 100 - reserved)].strip() or "Источник"
    return f"{prefix} {head} {suffix}"[:100]


def _tag_for_citation(citation: EntryCitation) -> str:
    if citation.kind == "document_version":
        return f"src:doc:{citation.resource_id}:rev:{citation.revision_id}"
    if citation.kind == "knowledge_snippet":
        return f"src:snippet:{citation.resource_id}"
    return f"src:file:{citation.connection_id}:{citation.resource_id}"


def _parse_bound_tags(tags: list[str]) -> list[EntryInputRef]:
    refs: list[EntryInputRef] = []
    for tag in tags or []:
        match = _DOC_TAG_RE.match(tag)
        if match:
            refs.append(
                EntryInputRef(
                    kind="document_version",
                    resource_id=int(match.group(1)),
                    revision_id=int(match.group(2)),
                    format="markdown",
                )
            )
            continue
        match = _SNIPPET_TAG_RE.match(tag)
        if match:
            refs.append(
                EntryInputRef(
                    kind="knowledge_snippet",
                    resource_id=int(match.group(1)),
                    format="markdown",
                )
            )
            continue
        match = _FILE_TAG_RE.match(tag)
        if match:
            refs.append(
                EntryInputRef(
                    kind="file_catalog_object",
                    connection_id=int(match.group(1)),
                    resource_id=int(match.group(2)),
                    format="metadata_only",
                )
            )
    return refs


def source_availability(boundary: Boundary = "cloud") -> list[SourceTypeAvailability]:
    """Return honest availability for every Documents/Files/Knowledge source type."""
    if boundary not in BOUNDARIES:
        raise ValueError("invalid_boundary")
    user = get_current_user()
    can_view_source = bool(user is not None and has_permission(user, "source", ActionType.VIEW))

    if not settings.FILE_CATALOG_UI_ENABLED:
        file_catalog_status: Literal["available", "disabled", "unavailable", "denied"] = "disabled"
        file_catalog_reason = (
            "Каталог подключённых файлов отключён флагом FILE_CATALOG_UI_ENABLED. "
            "Записи файлов не запрашиваются и пункт навигации скрыт."
        )
    elif boundary != "cloud":
        file_catalog_status = "unavailable"
        file_catalog_reason = (
            "Каталог подключённых облачных файлов доступен только в границе cloud "
            "(P12-T12: без локальной синхронизации и без чтения байтов)."
        )
    else:
        file_catalog_status = "available"
        file_catalog_reason = (
            "Доступны только сохранённые метаданные (название, путь, тип) присутствующих файлов "
            "личных подключений; байты и публикация не выполняются."
        )

    if settings.FILE_CATALOG_UI_ENABLED and settings.FILE_WORKSPACE_ACTIONS_ENABLED and boundary == "cloud":
        actions_status: Literal["available", "disabled", "unavailable", "denied"] = "available"
        actions_reason = "Отдельный режим чтения и приватных результатов включён для личных файлов (cloud)."
    else:
        actions_status = "disabled"
        actions_reason = (
            "Действия с содержимым файлов отключены (FILE_WORKSPACE_ACTIONS_ENABLED=false или вне границы cloud)."
        )

    return [
        SourceTypeAvailability(
            source_type="document_version",
            label="Версии документов",
            status="available" if can_view_source else "denied",
            supported_formats=["markdown", "text"],
            supported_operations=["convert_to_text", "merge_drafts", "compare_drafts", "cite_metadata"],
            reason=(
                "Авторизованные версии документов доступны с привязкой к конкретной ревизии и SHA-256."
                if can_view_source
                else "Недостаточно прав collection.source.view для просмотра документов."
            ),
        ),
        SourceTypeAvailability(
            source_type="knowledge_snippet",
            label="Фрагменты базы знаний",
            status="available" if can_view_source else "denied",
            supported_formats=["markdown", "text"],
            supported_operations=["convert_to_text", "merge_drafts", "compare_drafts", "cite_metadata"],
            reason=(
                "Доступные по ACL и границе данных фрагменты с сохранением source_ref и citation_anchor."
                if can_view_source
                else "Недостаточно прав collection.source.view для просмотра базы знаний."
            ),
        ),
        SourceTypeAvailability(
            source_type="file_catalog",
            label="Файлы подключённых папок (метаданные)",
            status=file_catalog_status,
            supported_formats=["metadata_only"],
            supported_operations=["cite_metadata"],
            reason=file_catalog_reason,
        ),
        SourceTypeAvailability(
            source_type="file_workspace_actions",
            label="Чтение файлов и действия с оригиналом",
            status=actions_status,
            supported_formats=["metadata_only"],
            supported_operations=[],
            reason=actions_reason,
        ),
        SourceTypeAvailability(
            source_type="private_file_results",
            label="Приватные артефакты результатов по файлам",
            status="unavailable",
            supported_formats=[],
            supported_operations=[],
            reason="Отдельные приватные результаты по файлам не активированы; публикация байтов недоступна.",
        ),
        SourceTypeAvailability(
            source_type="local_file_connector",
            label="Локальный файловый коннектор / внешние спящие провайдеры",
            status="unavailable",
            supported_formats=[],
            supported_operations=[],
            reason="Не подключено: спящие провайдеры и пересборка корпуса не активируются.",
        ),
    ]


async def _resolve_document_version(ref: EntryInputRef, boundary: Boundary) -> tuple[EntryCitation, str]:
    if not has_permission(get_current_user(), "source", ActionType.VIEW):
        raise PermissionError("missing_source_view")
    doc = await KnowledgeDocument.objects.visible(boundary, id=ref.resource_id).first()
    if doc is None:
        raise DocumentUnavailable("document_unavailable")
    if ref.revision_id is not None:
        revision = await DocumentRevision.objects.visible(boundary, id=ref.revision_id, document_id=doc.id).first()
    else:
        revision = (
            await DocumentRevision.objects.visible(boundary, document_id=doc.id)
            .order_by(DocumentRevision.version.desc(), DocumentRevision.id.desc())
            .first()
        )
    if revision is None:
        raise DocumentUnavailable("revision_unavailable")
    citation = EntryCitation(
        kind="document_version",
        resource_id=doc.id,
        revision_id=revision.id,
        title=doc.title,
        source_ref=doc.source_ref,
        citation_anchor=doc.citation_anchor or f"document:{doc.id}#v{revision.version}",
        revision_hash=revision.content_hash,
        data_boundary=doc.data_boundary,
        acl_scope=doc.acl_scope,
        href=f"/documents/manage/{doc.id}?boundary={doc.data_boundary}",
        chat_url="/chat?"
        + urlencode(
            {
                "context_type": "document",
                "context_id": str(revision.id),
                "boundary": doc.data_boundary,
            }
        ),
        format=ref.format,
    )
    return citation, revision.body_text


async def _resolve_knowledge_snippet(ref: EntryInputRef, boundary: Boundary) -> tuple[EntryCitation, str]:
    if not has_permission(get_current_user(), "source", ActionType.VIEW):
        raise PermissionError("missing_source_view")
    snippet = await KnowledgeSnippet.objects.visible(boundary, id=ref.resource_id).first()
    if snippet is None:
        raise DocumentUnavailable("snippet_unavailable")
    citation = EntryCitation(
        kind="knowledge_snippet",
        resource_id=snippet.id,
        title=snippet.title,
        source_ref=snippet.source_ref,
        citation_anchor=snippet.citation_anchor or f"snippet:{snippet.id}",
        revision_hash=snippet.revision_hash,
        data_boundary=snippet.data_boundary,
        acl_scope=snippet.acl_scope,
        href=f"/knowledge?boundary={snippet.data_boundary}#snippet-{snippet.id}",
        chat_url="/chat?"
        + urlencode(
            {
                "context_type": "knowledge",
                "context_id": str(snippet.id),
                "boundary": snippet.data_boundary,
            }
        ),
        format=ref.format,
    )
    return citation, snippet.excerpt


async def _resolve_file_catalog_object(ref: EntryInputRef, boundary: Boundary) -> tuple[EntryCitation, str]:
    tenant_id, actor_id = _require_actor()
    if not settings.FILE_CATALOG_UI_ENABLED or boundary != "cloud":
        raise DocumentUnavailable("file_catalog_unavailable")
    if ref.connection_id is None:
        raise ValueError("file_requires_connection_id")
    try:
        item = await FileCatalogManager().detail(
            tenant_id=tenant_id,
            actor_id=actor_id,
            connection_id=ref.connection_id,
            object_id=ref.resource_id,
        )
    except ConnectionDenied:
        raise DocumentUnavailable("file_unavailable") from None
    lifecycle = item.get("lifecycle_state", "present")
    if item.get("kind") != "file" or lifecycle != "present":
        raise DocumentUnavailable("file_not_present")
    observed_at = item["observed_at"]
    observed_str = observed_at.isoformat() if hasattr(observed_at, "isoformat") else str(observed_at)
    meta_text = (
        f"Файл: {item['name']} | Путь: {item['path']} | Состояние: {lifecycle} "
        f"| Наблюдение: {observed_str} "
        f"(только метаданные, байты оригинала не читаются)"
    )
    meta_hash = (
        "sha256:"
        + hashlib.sha256(f"{ref.connection_id}:{item['id']}:{item['path']}:{lifecycle}".encode("utf-8")).hexdigest()
    )
    citation = EntryCitation(
        kind="file_catalog_object",
        resource_id=int(item["id"]),
        connection_id=ref.connection_id,
        title=str(item["name"]),
        source_ref=f"file_catalog:conn:{ref.connection_id}:obj:{item['id']}",
        citation_anchor=str(item["path"]),
        revision_hash=meta_hash,
        data_boundary="cloud",
        acl_scope="personal.connection.owner",
        href=f"/knowledge/files/{item['id']}?connection_id={ref.connection_id}",
        chat_url=None,
        format="metadata_only",
        lifecycle_state=lifecycle,
    )
    return citation, meta_text


async def _resolve_input(ref: EntryInputRef, boundary: Boundary) -> tuple[EntryCitation, str]:
    if ref.kind == "document_version":
        return await _resolve_document_version(ref, boundary)
    if ref.kind == "knowledge_snippet":
        return await _resolve_knowledge_snippet(ref, boundary)
    return await _resolve_file_catalog_object(ref, boundary)


async def list_entry_sources(boundary: Boundary = "cloud", query: str = "") -> EntrySourcesOut:
    """List authorized document versions, snippets, and metadata-only files for a boundary."""
    if boundary not in BOUNDARIES:
        raise ValueError("invalid_boundary")
    tenant_id, actor_id = _require_actor()
    availability = source_availability(boundary)

    documents: list[dict[str, Any]] = []
    snippets: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    if has_permission(get_current_user(), "source", ActionType.VIEW):
        doc_rows = (
            await KnowledgeDocument.objects.visible(boundary).order_by(KnowledgeDocument.id.desc()).limit(50).all()
        )
        for doc in doc_rows:
            rev = (
                await DocumentRevision.objects.visible(boundary, document_id=doc.id)
                .order_by(DocumentRevision.version.desc(), DocumentRevision.id.desc())
                .first()
            )
            if rev is None:
                continue
            documents.append(
                {
                    "kind": "document_version",
                    "resource_id": doc.id,
                    "revision_id": rev.id,
                    "version": rev.version,
                    "title": doc.title,
                    "source_ref": doc.source_ref,
                    "citation_anchor": doc.citation_anchor,
                    "revision_hash": rev.content_hash,
                    "data_boundary": doc.data_boundary,
                    "supported_formats": ["markdown", "text"],
                }
            )

        snippet_rows = (
            await KnowledgeSnippet.objects.visible(boundary).order_by(KnowledgeSnippet.id.desc()).limit(50).all()
        )
        q_norm = query.strip().casefold()
        for snip in snippet_rows:
            if q_norm and q_norm not in f"{snip.title} {snip.excerpt} {snip.source_ref}".casefold():
                continue
            snippets.append(
                {
                    "kind": "knowledge_snippet",
                    "resource_id": snip.id,
                    "title": snip.title,
                    "source_ref": snip.source_ref,
                    "citation_anchor": snip.citation_anchor,
                    "revision_hash": snip.revision_hash,
                    "data_boundary": snip.data_boundary,
                    "supported_formats": ["markdown", "text"],
                }
            )

    if settings.FILE_CATALOG_UI_ENABLED and boundary == "cloud":
        catalog = FileCatalogManager()
        try:
            mounts = await catalog.connections(tenant_id=tenant_id, actor_id=actor_id)
        except ConnectionDenied:
            mounts = []
        for mount in mounts[:5]:
            try:
                page = await catalog.list_page(
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    connection_id=mount["id"],
                    query=query[:200],
                    after=0,
                    limit=20,
                    lifecycle="present",
                )
            except (ConnectionDenied, ValueError):
                continue
            for item in page["items"]:
                if item.get("kind") != "file":
                    continue
                files.append(
                    {
                        "kind": "file_catalog_object",
                        "resource_id": item["id"],
                        "connection_id": mount["id"],
                        "title": item["name"],
                        "path": item["path"],
                        "lifecycle_state": item.get("lifecycle_state", "present"),
                        "supported_formats": ["metadata_only"],
                    }
                )

    return EntrySourcesOut(
        boundary=boundary,
        source_types=availability,
        documents=documents,
        snippets=snippets,
        files=files,
    )


def _format_citations_block(citations: list[EntryCitation]) -> str:
    lines = [_CITATIONS_MARKER]
    for c in citations:
        rev_part = f" rev={c.revision_id}" if c.revision_id else ""
        conn_part = f" conn={c.connection_id}" if c.connection_id else ""
        lines.append(
            f"- [{c.kind}:{c.resource_id}{rev_part}{conn_part}] {c.title} | "
            f"source={c.source_ref} | anchor={c.citation_anchor} | "
            f"hash={c.revision_hash} | boundary={c.data_boundary}"
        )
    return "\n".join(lines)


def _build_task_description(derivative_text: str, citations: list[EntryCitation], warning: str | None) -> str:
    citations_block = _format_citations_block(citations)
    warning_line = f"Предупреждение: {warning}\n\n" if warning else ""
    body_budget = max(500, 19_000 - len(citations_block) - len(warning_line) - len(_DERIVATIVE_MARKER) - 10)
    clipped = derivative_text[:body_budget]
    return f"{warning_line}{_DERIVATIVE_MARKER}\n{clipped}\n\n{citations_block}"


def _extract_derivative_from_description(description: str) -> str:
    if _DERIVATIVE_MARKER not in description:
        return description.strip()
    after_marker = description.split(_DERIVATIVE_MARKER, 1)[1]
    if _CITATIONS_MARKER in after_marker:
        after_marker = after_marker.split(_CITATIONS_MARKER, 1)[0]
    return after_marker.strip()


async def run_entry_operation(payload: EntryRunRequest | dict[str, Any]) -> EntryRunOut:
    """Execute the baseline operation on authorized inputs (page/agent or canonical task)."""
    request = payload if isinstance(payload, EntryRunRequest) else EntryRunRequest.model_validate(payload)
    _require_actor()

    resolved: list[tuple[EntryInputRef, EntryCitation, str]] = []
    for ref in request.inputs:
        citation, text = await _resolve_input(ref, request.boundary)
        resolved.append((ref, citation, text))

    citations = [item[1] for item in resolved]
    changes: list[dict[str, Any]] = []
    warning: str | None = None
    derivative_format: EntryFormat = "text"
    status = "cited_draft"

    if request.operation == "convert_to_text":
        ref, citation, text = resolved[0]
        draft_input: dict[str, Any] = {
            "label": _bound_label("Источник", citation.title, f"(#{citation.resource_id})"),
            "format": ref.format,
            "text": text,
        }
        if ref.expected_hash is not None:
            draft_input["expected_hash"] = ref.expected_hash
        converted = convert_document_text(draft_input, "text")
        status = converted["status"]
        derivative_format = "text"
        derivative_text = converted["draft"]["text"]
        derivative_hash = converted["draft"]["content_hash"]
        warning = converted.get("warning")
    elif request.operation == "merge_drafts":
        draft_inputs = []
        for idx, (ref, citation, text) in enumerate(resolved, start=1):
            item_dict: dict[str, Any] = {
                "label": _bound_label(f"{idx}.", citation.title, f"(#{citation.resource_id})"),
                "format": ref.format,
                "text": text,
            }
            if ref.expected_hash is not None:
                item_dict["expected_hash"] = ref.expected_hash
            draft_inputs.append(item_dict)
        merged = merge_document_text(draft_inputs)
        status = merged["status"]
        derivative_format = resolved[0][0].format
        derivative_text = merged["draft"]["text"]
        derivative_hash = merged["draft"]["content_hash"]
        warning = merged.get("warning")
    elif request.operation == "compare_drafts":
        before_ref, before_cit, before_text = resolved[0]
        after_ref, after_cit, after_text = resolved[1]
        before_dict: dict[str, Any] = {
            "label": _bound_label("До:", before_cit.title, f"(#{before_cit.resource_id})"),
            "format": before_ref.format,
            "text": before_text,
        }
        after_dict: dict[str, Any] = {
            "label": _bound_label("После:", after_cit.title, f"(#{after_cit.resource_id})"),
            "format": after_ref.format,
            "text": after_text,
        }
        if before_ref.expected_hash is not None:
            before_dict["expected_hash"] = before_ref.expected_hash
        if after_ref.expected_hash is not None:
            after_dict["expected_hash"] = after_ref.expected_hash
        compared = compare_document_text(before_dict, after_dict, granularity=request.granularity)
        status = "compared_draft"
        derivative_format = "text"
        changes = compared["changes"]
        if changes:
            lines = []
            for change in changes:
                op = change["operation"]
                lines.append(f"[{op}] - {change.get('before', '').strip()} | + {change.get('after', '').strip()}")
            derivative_text = "\n".join(lines)
        else:
            derivative_text = "Различий между выбранными версиями не найдено."
        derivative_hash = compute_content_hash(derivative_text)
        warning = "Сравнение выполнено в режиме черновика без изменения исходных записей."
    else:
        status = "cited_metadata"
        derivative_format = "metadata_only"
        derivative_text = "\n".join(text for _, _, text in resolved)
        derivative_hash = compute_content_hash(derivative_text)
        warning = (
            "Использованы только авторизованные сведения и ссылки; байты файлов и оригиналы "
            "не копируются и не публикуются."
        )

    task_summary: EntryTaskSummary | None = None
    if request.create_task:
        default_title = {
            "convert_to_text": f"Преобразование: {citations[0].title}",
            "merge_drafts": f"Сборка черновика ({len(citations)} ист.): {citations[0].title}",
            "compare_drafts": f"Сравнение: {citations[0].title}",
            "cite_metadata": f"Работа с источником: {citations[0].title}",
        }[request.operation]
        title = (request.task_title or default_title)[:200]
        tags = [
            ENTRY_TAG,
            f"op:{request.operation}",
            f"boundary:{request.boundary}",
            *[_tag_for_citation(c) for c in citations],
        ]
        description = _build_task_description(derivative_text, citations, warning)
        created = await task_service.create(
            CreateTask(
                title=title,
                description=description,
                category="documents_entry",
                tags=tags,
                visibility=request.visibility,
            )
        )
        task_summary = EntryTaskSummary(
            task_id=created.id,
            title=created.title,
            visibility=created.visibility,
            href=f"/tasks/{created.id}",
            unlinked=False,
        )

    return EntryRunOut(
        status=status,
        operation=request.operation,
        boundary=request.boundary,
        applied=False,
        derivative_format=derivative_format,
        derivative_text=derivative_text,
        derivative_hash=derivative_hash,
        changes=changes,
        warning=warning,
        citations=citations,
        task=task_summary,
    )


async def read_entry_task_result(task_id: int, *, boundary: Boundary = "cloud") -> EntryTaskResultOut:
    """Re-verify every bound source under the active actor when reading a task result."""
    if boundary not in BOUNDARIES:
        raise ValueError("invalid_boundary")
    _require_actor()
    try:
        task = await task_service.get(task_id)
    except PlannerUnavailable:
        raise DocumentUnavailable("entry_task_unavailable") from None
    tags = list(task.tags or [])
    if ENTRY_TAG not in tags:
        raise DocumentUnavailable("entry_task_not_found")

    op_tag = next((t.removeprefix("op:") for t in tags if t.startswith("op:")), "unknown")
    bound_refs = _parse_bound_tags(tags)
    linked = bool(bound_refs) and UNLINKED_TAG not in tags

    citations: list[EntryCitation] = []
    unavailable_count = 0
    for ref in bound_refs:
        try:
            citation, _ = await _resolve_input(ref, boundary)
            citations.append(citation)
        except (DocumentUnavailable, PermissionError, ValueError):
            unavailable_count += 1
            citations.append(
                EntryCitation(
                    kind=ref.kind,
                    resource_id=ref.resource_id,
                    revision_id=ref.revision_id,
                    connection_id=ref.connection_id,
                    status="unavailable",
                    title="Источник недоступен",
                    source_ref="unavailable",
                    citation_anchor="",
                    revision_hash="",
                    data_boundary=boundary,
                    acl_scope="denied",
                    href=None,
                    chat_url=None,
                    format=ref.format,
                )
            )

    derivative_suppressed = linked and unavailable_count > 0
    derivative_text = None if derivative_suppressed else _extract_derivative_from_description(task.description)
    return EntryTaskResultOut(
        task_id=task.id,
        title=task.title,
        visibility=task.visibility,
        href=f"/tasks/{task.id}",
        operation=op_tag,
        boundary=boundary,
        linked=linked,
        unavailable_count=unavailable_count,
        derivative_suppressed=derivative_suppressed,
        derivative_text=derivative_text,
        citations=citations,
        underlying_resources_preserved=True,
    )


async def unlink_entry_task(task_id: int) -> EntryUnlinkOut:
    """Detach task source bindings while preserving every underlying file/document/snippet."""
    _require_actor()
    try:
        task = await task_service.get(task_id)
    except PlannerUnavailable:
        raise DocumentUnavailable("entry_task_unavailable") from None
    tags = list(task.tags or [])
    if ENTRY_TAG not in tags:
        raise DocumentUnavailable("entry_task_not_found")

    bound_tags = [t for t in tags if t.startswith("src:")]
    remaining_tags = [t for t in tags if not t.startswith("src:") and t != UNLINKED_TAG]
    remaining_tags.append(UNLINKED_TAG)
    clean_description = (
        "Связь задачи с исходными материалами откреплена. "
        "Исходные документы, фрагменты и файлы в каталоге сохранены без изменений."
    )
    await task_service.update(
        task_id,
        UpdateTask(
            expected_version=task.version,
            scope="occurrence",
            tags=remaining_tags,
            description=clean_description,
        ),
    )
    return EntryUnlinkOut(
        task_id=task_id,
        unlinked_count=len(bound_tags),
        linked=False,
        underlying_resources_preserved=True,
    )


async def resolve_knowledge_origin(
    origin_id: int, *, boundary: Boundary = "cloud", session: Any = None
) -> dict[str, Any]:
    """Authorize a knowledge snippet origin for task_surface.quick_origin."""
    if boundary not in BOUNDARIES or not has_permission(get_current_user(), "source", ActionType.VIEW):
        raise PlannerUnavailable("origin_unavailable")
    snippet = await KnowledgeSnippet.objects.visible(boundary, id=origin_id).first()
    if snippet is None:
        raise PlannerUnavailable("origin_unavailable")
    return {
        "kind": "knowledge",
        "id": snippet.id,
        "href": f"/knowledge?boundary={snippet.data_boundary}#snippet-{snippet.id}",
        "source_ref": snippet.source_ref,
        "citation_anchor": snippet.citation_anchor,
    }


async def resolve_file_origin(
    origin_id: int,
    *,
    connection_id: int | None = None,
    boundary: Boundary = "cloud",
    session: Any = None,
) -> dict[str, Any]:
    """Authorize a metadata-only cloud file catalog origin for task_surface.quick_origin."""
    if not settings.FILE_CATALOG_UI_ENABLED or boundary != "cloud":
        raise PlannerUnavailable("origin_unavailable")
    if type(connection_id) is not int or not 1 <= connection_id <= 2_147_483_647:
        raise ValueError("connection_required")
    try:
        tenant_id, actor_id = _require_actor()
    except PermissionError:
        raise PlannerUnavailable("origin_unavailable") from None
    try:
        item = await FileCatalogManager().detail(
            tenant_id=tenant_id,
            actor_id=actor_id,
            connection_id=connection_id,
            object_id=origin_id,
        )
    except ConnectionDenied:
        raise PlannerUnavailable("origin_unavailable") from None
    if item.get("kind") != "file" or item.get("lifecycle_state", "present") != "present":
        raise PlannerUnavailable("origin_unavailable")
    return {
        "kind": "file",
        "id": int(item["id"]),
        "connection_id": connection_id,
        "href": f"/knowledge/files/{item['id']}?connection_id={connection_id}",
    }
