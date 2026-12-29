"""Knowledge & Documents Workspace Services (P12-T03)."""

from __future__ import annotations

from .document_chains import (
    AuthorizedEvidence,
    build_crm_deal_evidence,
    build_disk_evidence,
    build_mail_evidence,
    document_chains_page,
    extract_crm_evidence_from_result,
    load_document_chains,
    paginate_chains,
    project_document_chains,
)
from .documents import (
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_DRAFT_INVALIDATED,
    STATUS_LABELS,
    STATUS_REJECTED,
    approve_document,
    compute_content_hash,
    create_versioned_document,
    reject_document,
    update_document_body,
)
from .retrieval import (
    BOUNDARY_LEVELS,
    assemble_llm_citations_context,
    build_citation_anchor,
    build_knowledge_snippet,
    filter_snippets_by_acl,
    search_knowledge_snippets,
)

__all__ = [
    "BOUNDARY_LEVELS",
    "STATUS_APPROVED",
    "STATUS_DRAFT",
    "STATUS_DRAFT_INVALIDATED",
    "STATUS_LABELS",
    "STATUS_REJECTED",
    "assemble_llm_citations_context",
    "build_citation_anchor",
    "build_knowledge_snippet",
    "filter_snippets_by_acl",
    "search_knowledge_snippets",
    "compute_content_hash",
    "create_versioned_document",
    "update_document_body",
    "approve_document",
    "reject_document",
    "AuthorizedEvidence",
    "build_crm_deal_evidence",
    "build_disk_evidence",
    "build_mail_evidence",
    "document_chains_page",
    "extract_crm_evidence_from_result",
    "load_document_chains",
    "paginate_chains",
    "project_document_chains",
]
