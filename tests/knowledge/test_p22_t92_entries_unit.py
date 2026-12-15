"""DB-exempt unit tests for P22-T92 Documents, Files and Knowledge task entry points."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.services.knowledge.documents import DocumentConflict, DocumentUnavailable
from app.services.knowledge.task_entry import (
    EntryCitation,
    EntryInputRef,
    EntryRunRequest,
    _build_task_description,
    _extract_derivative_from_description,
    _parse_bound_tags,
    _tag_for_citation,
    source_availability,
)
from app.web.deps import _visible_nav
from app.web.nav import NAV_ITEMS, allows


class _Perms:
    def __init__(self, rights: set[tuple[str, str]]):
        self._rights = rights
        self.can_open_chat = True

    def can(self, model_name: str, action: str) -> bool:
        return (model_name, action) in self._rights


def test_entry_input_ref_enforces_kind_and_metadata_only_file_format() -> None:
    doc = EntryInputRef(kind="document_version", resource_id=7, revision_id=12, format="markdown")
    assert doc.revision_id == 12

    file_ref = EntryInputRef(kind="file_catalog_object", resource_id=5, connection_id=3, format="metadata_only")
    assert file_ref.connection_id == 3

    with pytest.raises(ValidationError):
        EntryInputRef(kind="document_version", resource_id=7, connection_id=1, format="markdown")
    with pytest.raises(ValidationError):
        EntryInputRef(kind="document_version", resource_id=7, format="metadata_only")
    with pytest.raises(ValidationError):
        EntryInputRef(kind="knowledge_snippet", resource_id=7, revision_id=2, format="markdown")
    with pytest.raises(ValidationError):
        EntryInputRef(kind="file_catalog_object", resource_id=5, format="metadata_only")
    with pytest.raises(ValidationError):
        EntryInputRef(kind="file_catalog_object", resource_id=5, connection_id=3, format="markdown")


def test_entry_run_request_enforces_operation_cardinality_and_format_rules() -> None:
    req = EntryRunRequest(
        operation="convert_to_text",
        inputs=[EntryInputRef(kind="document_version", resource_id=1, revision_id=2, format="markdown")],
    )
    assert req.boundary == "cloud"

    with pytest.raises(ValidationError):
        EntryRunRequest(
            operation="convert_to_text",
            inputs=[EntryInputRef(kind="document_version", resource_id=1, format="text")],
        )
    with pytest.raises(ValidationError):
        EntryRunRequest(
            operation="convert_to_text",
            inputs=[EntryInputRef(kind="file_catalog_object", resource_id=1, connection_id=2, format="metadata_only")],
        )
    with pytest.raises(ValidationError):
        EntryRunRequest(
            operation="compare_drafts",
            inputs=[EntryInputRef(kind="knowledge_snippet", resource_id=1, format="markdown")],
        )
    with pytest.raises(ValidationError):
        EntryRunRequest(
            operation="merge_drafts",
            inputs=[
                EntryInputRef(kind="document_version", resource_id=1, format="markdown"),
                EntryInputRef(kind="knowledge_snippet", resource_id=2, format="text"),
            ],
        )
    with pytest.raises(ValidationError):
        EntryRunRequest(
            operation="merge_drafts",
            inputs=[
                EntryInputRef(kind="knowledge_snippet", resource_id=2, format="markdown"),
                EntryInputRef(kind="knowledge_snippet", resource_id=2, format="markdown"),
            ],
        )


def test_source_availability_honestly_reports_flags_boundaries_and_unavailable_types(monkeypatch) -> None:
    monkeypatch.setattr("app.services.knowledge.task_entry.get_current_user", lambda: SimpleNamespace(id=1))
    monkeypatch.setattr("app.services.knowledge.task_entry.has_permission", lambda *args, **kwargs: True)
    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", False)
    monkeypatch.setattr(settings, "FILE_WORKSPACE_ACTIONS_ENABLED", False)

    off_cloud = {item.source_type: item for item in source_availability("cloud")}
    assert off_cloud["document_version"].status == "available"
    assert off_cloud["knowledge_snippet"].status == "available"
    assert off_cloud["file_catalog"].status == "disabled"
    assert off_cloud["file_workspace_actions"].status == "disabled"
    assert off_cloud["private_file_results"].status == "unavailable"
    assert off_cloud["local_file_connector"].status == "unavailable"

    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", True)
    on_cloud = {item.source_type: item for item in source_availability("cloud")}
    on_local = {item.source_type: item for item in source_availability("local_only")}
    assert on_cloud["file_catalog"].status == "available"
    assert on_cloud["file_catalog"].supported_formats == ["metadata_only"]
    assert on_local["file_catalog"].status == "unavailable"
    assert on_local["private_file_results"].status == "unavailable"
    assert on_local["local_file_connector"].status == "unavailable"

    monkeypatch.setattr("app.services.knowledge.task_entry.has_permission", lambda *args, **kwargs: False)
    denied = {item.source_type: item for item in source_availability("cloud")}
    assert denied["document_version"].status == "denied"
    assert denied["knowledge_snippet"].status == "denied"


def test_visible_nav_suppresses_files_entry_when_default_off_flag_is_disabled(monkeypatch) -> None:
    perms = _Perms(
        {
            ("analysis.result", "view"),
            ("collection.source", "view"),
            ("planner.task", "view"),
        }
    )
    files_item = next(item for item in NAV_ITEMS if item.key == "files")
    assert allows(files_item, perms) is True

    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", False)
    hidden_keys = {item.key for item in _visible_nav(NAV_ITEMS, perms, False)}
    assert "files" not in hidden_keys
    assert "documents" in hidden_keys
    assert "knowledge" in hidden_keys

    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", True)
    shown_keys = {item.key for item in _visible_nav(NAV_ITEMS, perms, False)}
    assert "files" in shown_keys


def test_citation_tag_roundtrip_and_description_extraction() -> None:
    citations = [
        EntryCitation(
            kind="document_version",
            resource_id=10,
            revision_id=22,
            title="Contract A",
            source_ref="doc:10",
            citation_anchor="sec-1",
            revision_hash="sha256:" + "a" * 64,
            data_boundary="cloud",
            acl_scope="collection.source.view",
            format="markdown",
        ),
        EntryCitation(
            kind="knowledge_snippet",
            resource_id=33,
            title="Policy Note",
            source_ref="kb:33",
            citation_anchor="p-2",
            revision_hash="sha256:" + "b" * 64,
            data_boundary="cloud",
            acl_scope="public",
            format="markdown",
        ),
        EntryCitation(
            kind="file_catalog_object",
            resource_id=44,
            connection_id=5,
            title="spec.pdf",
            source_ref="file_catalog:conn:5:obj:44",
            citation_anchor="disk:/docs/spec.pdf",
            revision_hash="sha256:" + "c" * 64,
            data_boundary="cloud",
            acl_scope="personal.connection.owner",
            format="metadata_only",
            lifecycle_state="present",
        ),
    ]
    tags = [_tag_for_citation(c) for c in citations]
    assert tags == ["src:doc:10:rev:22", "src:snippet:33", "src:file:5:44"]
    parsed = _parse_bound_tags(tags)
    assert [(r.kind, r.resource_id, r.revision_id, r.connection_id) for r in parsed] == [
        ("document_version", 10, 22, None),
        ("knowledge_snippet", 33, None, None),
        ("file_catalog_object", 44, None, 5),
    ]
    desc = _build_task_description("Plain derivative body", citations, "Lossy conversion")
    assert _extract_derivative_from_description(desc) == "Plain derivative body"
    assert "file_catalog:conn:5:obj:44" in desc


@pytest.mark.asyncio
async def test_agent_tools_are_registered_and_fail_closed(monkeypatch) -> None:
    import app.agent.toolset  # noqa: F401
    from app.agent.tools import get_tool
    from app.agent.toolset.document_entries import (
        documents_entry_run,
        documents_entry_sources,
        documents_entry_task_result,
    )

    for name in ("documents_entry_sources", "documents_entry_run", "documents_entry_task_result"):
        assert get_tool(name) is not None

    monkeypatch.setattr(
        "app.services.knowledge.task_entry.list_entry_sources",
        AsyncMock(side_effect=PermissionError("denied")),
    )
    assert (await documents_entry_sources())["code"] == "permission_denied"

    monkeypatch.setattr(
        "app.services.knowledge.task_entry.run_entry_operation",
        AsyncMock(side_effect=DocumentUnavailable("revoked")),
    )
    assert (
        await documents_entry_run(
            operation="convert_to_text",
            inputs=[{"kind": "document_version", "resource_id": 1}],
        )
    )["code"] == "resource_unavailable"

    monkeypatch.setattr(
        "app.services.knowledge.task_entry.run_entry_operation",
        AsyncMock(side_effect=DocumentConflict("changed")),
    )
    assert (
        await documents_entry_run(
            operation="convert_to_text",
            inputs=[{"kind": "document_version", "resource_id": 1}],
        )
    )["code"] == "document_conflict"

    monkeypatch.setattr(
        "app.services.knowledge.task_entry.read_entry_task_result",
        AsyncMock(side_effect=DocumentUnavailable("missing")),
    )
    assert (await documents_entry_task_result(task_id=99))["code"] == "entry_task_unavailable"


def test_api_routes_registered_before_dynamic_document_id_and_cli_commands_present() -> None:
    from app.api.v1.conventions import validate_business_routes
    from app.api.v1.endpoints.documents import router
    from cli.commands.documents import app as cli_app

    validate_business_routes(router)
    paths = [route.path for route in router.routes]
    dyn_idx = paths.index("/documents/{document_id}")
    for expected in (
        "/documents/entries/sources",
        "/documents/entries/run",
        "/documents/entries/tasks/{task_id}",
        "/documents/entries/tasks/{task_id}/link",
    ):
        assert expected in paths
        assert paths.index(expected) < dyn_idx

    command_names = {cmd.name for cmd in cli_app.registered_commands}
    assert {"entries-sources", "entries-run", "entries-task-result", "entries-unlink"}.issubset(command_names)
