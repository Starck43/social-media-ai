"""Evidence-only document chain projection across authorized agent runs (P23-T10).

Derives business transaction rows strictly from authorized agent run evidence
obtained through ``task_run_service.results(..., include_provenance=True)``.
Never reads provider networks, never initiates a run, never creates rows from
connected accounts/folders alone, and never conflates task process dependencies
with document relationships.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

SourceKind = Literal["mail", "crm", "disk"]
DocumentRole = Literal["invoice", "deal", "act", "contract", "other"]
VersionBasis = Literal["explicit_version", "content_hash", "catalog_observation", "deal_stage", "unknown"]

EXPECTED_CHAIN_ROLES: tuple[tuple[DocumentRole, str], ...] = (
    ("invoice", "Счёт (почта)"),
    ("deal", "Сделка (CRM)"),
    ("act", "Акт (облачный диск)"),
)

SOURCE_LABELS: Mapping[str, str] = {
    "mail": "Почта",
    "crm": "CRM",
    "disk": "Облачный диск",
}

PROVIDER_LABELS: Mapping[str, str] = {
    "mailru_mail": "Почта Mail.ru",
    "yandex_mail": "Яндекс Почта",
    "bitrix24": "Bitrix24",
    "yandex_disk": "Яндекс Диск",
    "mailru_cloud": "Облако Mail.ru",
}

ROLE_LABELS: Mapping[str, str] = {
    "invoice": "Счёт",
    "deal": "Сделка",
    "act": "Акт",
    "contract": "Договор",
    "other": "Документ",
}

_STOP_TOKENS = frozenset(
    {
        "ПО",
        "ОТ",
        "НА",
        "ДЛЯ",
        "ИЛИ",
        "ИЗ",
        "ЗА",
        "С",
        "К",
        "В",
        "FOR",
        "FROM",
        "BY",
        "TO",
        "OF",
        "THE",
        "AND",
        "OR",
        "ON",
        "IN",
        "PDF",
        "DOC",
        "DOCX",
        "XLS",
        "XLSX",
        "TXT",
        "MD",
        "SIGNED",
        "FINAL",
        "DRAFT",
        "COPY",
        "SCAN",
        "СДЕЛКА",
        "СДЕЛКЕ",
        "СДЕЛКИ",
        "DEAL",
        "СЧЕТ",
        "СЧЁТ",
        "INVOICE",
        "АКТ",
        "ACT",
        "ДОГОВОР",
        "CONTRACT",
    }
)

_VERSION_TOKEN_RE = re.compile(
    r"(?:^|[\s._(\-/\[])(?:v|ver|version|rev|ред|вер|версия)[._\-\s]*(\d+(?:\.\d+){0,2})(?=$|[\s._)\-/\]])",
    re.IGNORECASE,
)

_TX_KEY_RE = re.compile(
    r"(?:^|[\s._(\-/\[])(?:tx|trx|txn|dealchain|chain)[-:_]?([A-ZА-ЯЁ0-9][A-ZА-ЯЁ0-9-]{1,31})(?=$|[\s._)\-/\]])",
    re.IGNORECASE,
)

_DEAL_MULTI_RE = re.compile(
    r"(?:сделк[аеиуой]*|deal|bitrix[_-]?deal|b24[_-]?deal)[\s._:\-#№]*(?:no\.?|n\b)?[\s._:\-#№]*"
    r"([A-Z0-9][A-Z0-9-]{0,24})(?:\s*(?:/|,|\bили\b|\bor\b)\s*(?:№|#)?\s*([A-Z0-9][A-Z0-9-]{0,24}))?",
    re.IGNORECASE,
)

_INVOICE_ID_RE = re.compile(
    r"(?:сч[её]т(?:у|а|ом)?(?:\s+на\s+оплату)?|инвойс(?:у|а)?|invoice)"
    r"[\s._:\-#№]*(?:no\.?|n\b)?[\s._:\-#№]*([A-ZА-ЯЁ0-9][A-ZА-ЯЁ0-9/-]{1,31})",
    re.IGNORECASE,
)

_INV_CODE_RE = re.compile(
    r"(?:^|[\s._(\-/\[])(INV[-/]?[0-9][A-Z0-9/-]{1,28})(?=$|[\s._)\-/\]])",
    re.IGNORECASE,
)

_ACT_ID_RE = re.compile(
    r"(?:акт(?:у|а|ом)?(?:\s+выполненных\s+работ)?|упд|act)"
    r"[\s._:\-#№]*(?:no\.?|n\b)?[\s._:\-#№]*([A-ZА-ЯЁ0-9][A-ZА-ЯЁ0-9/-]{1,31})",
    re.IGNORECASE,
)

_ACT_CODE_RE = re.compile(
    r"(?:^|[\s._(\-/\[])(ACT[-/]?[0-9][A-Z0-9/-]{1,28})(?=$|[\s._)\-/\]])",
    re.IGNORECASE,
)

_CONTRACT_ID_RE = re.compile(
    r"(?:договор[ауе]?|контракт[ауе]?|contract)"
    r"[\s._:\-#№]*(?:no\.?|n\b)?[\s._:\-#№]*([A-ZА-ЯЁ0-9][A-ZА-ЯЁ0-9/-]{1,31})",
    re.IGNORECASE,
)

_BARE_NUM_RE = re.compile(
    r"(?:№|#)\s*([0-9]{2,12})(?=$|[\s.,;:)_/\-\]])",
    re.IGNORECASE,
)

_FOREIGN_PREFIX_RE = re.compile(
    r"^(?:СДЕЛК|DEAL|B24|BITRIX|СЧ[ЕЁ]Т|ИНВОЙС|INVOICE|INV[-/0-9]|АКТ|УПД|ACT[-/0-9]|ДОГОВОР|КОНТРАКТ|CONTRACT|TX[-/0-9])",
    re.IGNORECASE,
)

_ROLE_PATTERNS: tuple[tuple[DocumentRole, re.Pattern[str]], ...] = (
    ("invoice", re.compile(r"(?:^|[\s._(\-/\[])(?:сч[её]т|инвойс|invoice|inv[-_0-9])", re.IGNORECASE)),
    ("act", re.compile(r"(?:^|[\s._(\-/\[])(?:акт|упд|act[-_\s№#0-9]|closing)", re.IGNORECASE)),
    ("contract", re.compile(r"(?:^|[\s._(\-/\[])(?:договор|контракт|спецификац|contract|agreement)", re.IGNORECASE)),
)

_PURE_VERSION_RE = re.compile(r"^(?:v|ver|rev|ред|вер)\d+(?:\.\d+)*$", re.IGNORECASE)


def _strip_extension(name: str) -> str:
    return re.sub(r"\.(?:pdf|docx?|xlsx?|csv|txt|md|png|jpe?g|xml|json)$", "", name.strip(), flags=re.IGNORECASE)


def _clean_identifier(raw: str) -> str | None:
    token = raw.strip(" \t\r\n.,;:()[]{}<>\"'_-")
    if not token:
        return None
    # Strip trailing version marker accidentally glued with underscore/hyphen
    token = re.sub(r"[_-](?:v|ver|rev|ред|вер)\d+(?:\.\d+)*$", "", token, flags=re.IGNORECASE)
    token = token.strip("_-")
    if not token or len(token) > 40:
        return None
    upper = token.upper()
    if upper in _STOP_TOKENS or _PURE_VERSION_RE.match(token):
        return None
    if not any(ch.isdigit() for ch in token):
        return None
    return upper


def _normalize_deal_id(raw: str) -> str | None:
    cleaned = _clean_identifier(raw)
    if cleaned is None:
        return None
    cleaned = re.sub(r"^(?:DEAL|B24|BITRIX)[-_:]?", "", cleaned, flags=re.IGNORECASE)
    if not cleaned or not any(ch.isdigit() for ch in cleaned):
        return None
    return cleaned


def extract_known_version(text: str, *, content_hash: str | None = None) -> tuple[str | None, VersionBasis]:
    """Extract an explicit version marker or content hash without guessing."""
    cleaned = _strip_extension(text or "")
    match = _VERSION_TOKEN_RE.search(cleaned)
    if match:
        return f"v{match.group(1)}", "explicit_version"
    if isinstance(content_hash, str) and content_hash.strip():
        digest = content_hash.strip()
        short = digest if len(digest) <= 18 else f"{digest[:15]}…"
        return short, "content_hash"
    return None, "unknown"


def detect_document_role(text: str, *, default: DocumentRole = "other") -> DocumentRole:
    """Detect business document role using the earliest explicit role token in authorized text."""
    cleaned = _strip_extension(text or "")
    best_role: DocumentRole | None = None
    best_pos: int | None = None
    for role, pattern in _ROLE_PATTERNS:
        match = pattern.search(cleaned)
        if match is not None and (best_pos is None or match.start() < best_pos):
            best_pos = match.start()
            best_role = role
    return best_role if best_role is not None else default


def extract_identifiers(text: str) -> dict[str, tuple[str, ...]]:
    """Extract structured business identifiers and bare numeric refs from authorized text."""
    cleaned = _strip_extension(text or "")
    tx_keys: list[str] = []
    deal_ids: list[str] = []
    invoice_ids: list[str] = []
    act_ids: list[str] = []
    contract_ids: list[str] = []
    bare_refs: list[str] = []

    for match in _TX_KEY_RE.finditer(cleaned):
        val = _clean_identifier(match.group(1))
        if val and val not in tx_keys:
            tx_keys.append(val)

    for match in _DEAL_MULTI_RE.finditer(cleaned):
        for group_idx in (1, 2):
            raw = match.group(group_idx)
            if not raw:
                continue
            val = _normalize_deal_id(raw)
            if val and val not in deal_ids:
                deal_ids.append(val)

    for match in _INV_CODE_RE.finditer(cleaned):
        val = _clean_identifier(match.group(1))
        if val and val not in invoice_ids:
            invoice_ids.append(val)

    for match in _INVOICE_ID_RE.finditer(cleaned):
        val = _clean_identifier(match.group(1))
        if val and not (_FOREIGN_PREFIX_RE.match(val) and not val.startswith("INV")) and val not in invoice_ids:
            invoice_ids.append(val)

    for match in _ACT_CODE_RE.finditer(cleaned):
        val = _clean_identifier(match.group(1))
        if val and val not in act_ids:
            act_ids.append(val)

    for match in _ACT_ID_RE.finditer(cleaned):
        val = _clean_identifier(match.group(1))
        if val and not (_FOREIGN_PREFIX_RE.match(val) and not val.startswith("ACT")) and val not in act_ids:
            act_ids.append(val)

    for match in _CONTRACT_ID_RE.finditer(cleaned):
        val = _clean_identifier(match.group(1))
        if val and not _FOREIGN_PREFIX_RE.match(val) and val not in contract_ids:
            contract_ids.append(val)

    # Identify bare numeric refs (e.g. "Акт № 014" or "#4821") that were NOT
    # explicitly typed as deal/tx/structured INV-/ACT- code.
    explicit_values = set(tx_keys) | set(deal_ids) | set(contract_ids)
    structured_inv = {v for v in invoice_ids if not v.isdigit()}
    structured_act = {v for v in act_ids if not v.isdigit()}
    explicit_values |= structured_inv | structured_act

    for match in _BARE_NUM_RE.finditer(cleaned):
        num = match.group(1).strip()
        if num and num not in explicit_values and num not in bare_refs:
            bare_refs.append(num)

    # Short pure-digit invoice/act numbers (e.g. "Акт № 014" with no deal/INV code)
    # are ambiguous when multiple chains end with that number; keep them in bare_refs
    # if no full structured code accompanied them.
    for pure in [v for v in (*invoice_ids, *act_ids) if v.isdigit()]:
        if pure not in bare_refs and pure not in deal_ids:
            bare_refs.append(pure)

    return {
        "tx_keys": tuple(tx_keys),
        "deal_ids": tuple(deal_ids),
        "invoice_ids": tuple(invoice_ids),
        "act_ids": tuple(act_ids),
        "contract_ids": tuple(contract_ids),
        "bare_refs": tuple(bare_refs),
    }


@dataclass(frozen=True)
class AuthorizedEvidence:
    """One authorized, verified evidence item extracted from a TaskRun result."""

    source_kind: SourceKind
    provider: str
    connection_id: int
    document_role: DocumentRole
    title: str
    source_ref: str
    native_key: str
    revision_key: str
    known_version: str | None
    version_basis: VersionBasis
    task_id: int
    task_revision: int
    run_id: int
    step: str
    binding: str | None = None
    task_title: str | None = None
    run_effective_at: str | None = None
    observation_number: int | None = None
    stage_id: str | None = None
    currency_id: str | None = None
    href: str | None = None
    data_boundary: str = "cloud"
    tx_keys: tuple[str, ...] = ()
    deal_ids: tuple[str, ...] = ()
    invoice_ids: tuple[str, ...] = ()
    act_ids: tuple[str, ...] = ()
    contract_ids: tuple[str, ...] = ()
    bare_refs: tuple[str, ...] = ()
    explicit_ambiguous: bool = False
    ambiguity_note: str | None = None

    @property
    def dedup_key(self) -> tuple[str, int, str, str]:
        return (self.source_kind, self.connection_id, self.native_key, self.revision_key)

    @property
    def has_transaction_signal(self) -> bool:
        return bool(
            self.tx_keys
            or self.deal_ids
            or self.invoice_ids
            or self.act_ids
            or self.contract_ids
            or (self.document_role in {"invoice", "act", "contract"} and self.bare_refs)
        )


def build_mail_evidence(
    *,
    connection_id: int,
    provider: str,
    uidvalidity: int | None,
    uid: int | None,
    message_id: int | None,
    subject: str | None,
    content_hash: str | None,
    task_id: int,
    task_revision: int,
    run_id: int,
    step: str,
    binding: str | None = None,
    task_title: str | None = None,
    run_effective_at: str | None = None,
    href: str | None = None,
    data_boundary: str = "cloud",
) -> AuthorizedEvidence | None:
    """Build verified mail evidence. Rejects opaque UIDs without document metadata."""
    clean_subject = (subject or "").strip()
    if not clean_subject:
        return None
    role = detect_document_role(clean_subject)
    ids = extract_identifiers(clean_subject)
    if role == "other" and not (ids["tx_keys"] or ids["deal_ids"] or ids["invoice_ids"] or ids["act_ids"]):
        return None
    if not (
        ids["tx_keys"]
        or ids["deal_ids"]
        or ids["invoice_ids"]
        or ids["act_ids"]
        or ids["contract_ids"]
        or (role in {"invoice", "act", "contract"} and ids["bare_refs"])
    ):
        return None
    known_version, version_basis = extract_known_version(clean_subject, content_hash=content_hash)
    if uidvalidity is not None and uid is not None:
        native_key = f"uid:{uidvalidity}:{uid}"
        source_ref = f"mail:{connection_id}:{uidvalidity}:{uid}"
    elif message_id is not None:
        native_key = f"msg:{message_id}"
        source_ref = f"mail:{connection_id}:msg:{message_id}"
    else:
        return None
    rev_key = f"{known_version or ''}|{content_hash or ''}|{clean_subject.casefold()}"
    return AuthorizedEvidence(
        source_kind="mail",
        provider=provider or "email",
        connection_id=connection_id,
        document_role=role if role != "other" else "invoice",
        title=clean_subject[:200],
        source_ref=source_ref,
        native_key=native_key,
        revision_key=rev_key,
        known_version=known_version,
        version_basis=version_basis,
        task_id=task_id,
        task_revision=task_revision,
        run_id=run_id,
        step=step,
        binding=binding,
        task_title=task_title,
        run_effective_at=run_effective_at,
        href=href,
        data_boundary=data_boundary,
        tx_keys=ids["tx_keys"],
        deal_ids=ids["deal_ids"],
        invoice_ids=ids["invoice_ids"],
        act_ids=ids["act_ids"],
        contract_ids=ids["contract_ids"],
        bare_refs=ids["bare_refs"],
    )


def build_disk_evidence(
    *,
    connection_id: int,
    provider: str,
    object_id: int,
    observation: int,
    name: str | None,
    kind: str = "file",
    lifecycle_state: str = "present",
    task_id: int,
    task_revision: int,
    run_id: int,
    step: str,
    binding: str | None = None,
    task_title: str | None = None,
    run_effective_at: str | None = None,
    data_boundary: str = "cloud",
) -> AuthorizedEvidence | None:
    """Build verified cloud disk file evidence. Rejects missing/deleted/opaque observations."""
    if kind != "file" or lifecycle_state != "present":
        return None
    clean_name = (name or "").strip()
    if not clean_name:
        return None
    role = detect_document_role(clean_name)
    ids = extract_identifiers(clean_name)
    if role == "other" and not (ids["tx_keys"] or ids["deal_ids"] or ids["invoice_ids"] or ids["act_ids"]):
        return None
    if not (
        ids["tx_keys"]
        or ids["deal_ids"]
        or ids["invoice_ids"]
        or ids["act_ids"]
        or ids["contract_ids"]
        or (role in {"invoice", "act", "contract"} and ids["bare_refs"])
    ):
        return None
    known_version, version_basis = extract_known_version(clean_name)
    if known_version is None:
        version_basis = "catalog_observation"
    native_key = f"obj:{object_id}"
    rev_key = f"obs:{observation}|{known_version or ''}|{clean_name.casefold()}"
    return AuthorizedEvidence(
        source_kind="disk",
        provider=provider or "yandex_disk",
        connection_id=connection_id,
        document_role=role if role != "other" else "act",
        title=clean_name[:200],
        source_ref=f"disk:{connection_id}:obj:{object_id}",
        native_key=native_key,
        revision_key=rev_key,
        known_version=known_version,
        version_basis=version_basis,
        task_id=task_id,
        task_revision=task_revision,
        run_id=run_id,
        step=step,
        binding=binding,
        task_title=task_title,
        run_effective_at=run_effective_at,
        observation_number=observation,
        href=None,
        data_boundary=data_boundary,
        tx_keys=ids["tx_keys"],
        deal_ids=ids["deal_ids"],
        invoice_ids=ids["invoice_ids"],
        act_ids=ids["act_ids"],
        contract_ids=ids["contract_ids"],
        bare_refs=ids["bare_refs"],
    )


def build_crm_deal_evidence(
    *,
    connection_id: int,
    provider: str,
    preview_item: Mapping[str, Any],
    task_id: int,
    task_revision: int,
    run_id: int,
    step: str = "crm.read",
    binding: str | None = None,
    task_title: str | None = None,
    run_effective_at: str | None = None,
    data_boundary: str = "cloud",
) -> AuthorizedEvidence | None:
    """Build verified CRM deal evidence from one authorized ``preview_items`` entry.

    A bare CRM count or missing ``external_id`` never produces evidence.
    """
    if not isinstance(preview_item, Mapping):
        return None
    raw_ext = str(preview_item.get("external_id") or "").strip()
    deal_id = _normalize_deal_id(raw_ext)
    if not deal_id:
        return None
    stage_id = str(preview_item.get("stage_id") or "").strip() or None
    currency_id = str(preview_item.get("currency_id") or "").strip() or None
    action = str(preview_item.get("action") or "").strip() or "deal"
    explicit_ver = str(preview_item.get("version") or "").strip() or None
    known_version = explicit_ver or stage_id
    version_basis: VersionBasis = "explicit_version" if explicit_ver else ("deal_stage" if stage_id else "unknown")
    provider_clean = (provider or "bitrix24").strip() or "bitrix24"
    provider_name = PROVIDER_LABELS.get(provider_clean, provider_clean)
    title_parts = [f"Сделка {provider_name} #{deal_id}"]
    if stage_id:
        title_parts.append(stage_id)
    if currency_id:
        title_parts.append(currency_id)
    title = " · ".join(title_parts)

    extra_tx = tuple(
        v
        for raw in (preview_item.get("transaction_key"), preview_item.get("tx_key"))
        if isinstance(raw, str) and (v := _clean_identifier(raw))
    )
    extra_inv = tuple(
        v
        for raw in (preview_item.get("invoice_number"), preview_item.get("invoice_id"))
        if isinstance(raw, str) and (v := _clean_identifier(raw))
    )
    rev_key = f"{explicit_ver or ''}|{stage_id or ''}|{action}|{bool(preview_item.get('is_closed', False))}"
    return AuthorizedEvidence(
        source_kind="crm",
        provider=provider_clean,
        connection_id=connection_id,
        document_role="deal",
        title=title[:200],
        source_ref=f"crm:{provider_clean}:{connection_id}:deal:{deal_id}",
        native_key=f"deal:{deal_id}",
        revision_key=rev_key,
        known_version=known_version,
        version_basis=version_basis,
        task_id=task_id,
        task_revision=task_revision,
        run_id=run_id,
        step=step,
        binding=binding,
        task_title=task_title,
        run_effective_at=run_effective_at,
        stage_id=stage_id,
        currency_id=currency_id,
        href=None,
        data_boundary=data_boundary,
        tx_keys=extra_tx,
        deal_ids=(deal_id,),
        invoice_ids=extra_inv,
    )


def extract_crm_evidence_from_result(
    result: Mapping[str, Any],
    *,
    task_id: int,
    task_revision: int,
    run_id: int,
    task_title: str | None = None,
    run_effective_at: str | None = None,
) -> list[AuthorizedEvidence]:
    """Extract authorized CRM deal evidence from ``task_run_service.results(...)``.

    Verifies CRM results separately from T06 mail/file provenance. Ignores
    ``crm_summary`` totals and connections with counts but no verified deal items.
    """
    connections: list[Mapping[str, Any]] = []
    seen_conn_ids: set[tuple[int, str]] = set()
    crm_block = result.get("crm")
    if isinstance(crm_block, Mapping) and isinstance(crm_block.get("connections"), list):
        for conn in crm_block["connections"]:
            if isinstance(conn, Mapping):
                connections.append(conn)
    for item in result.get("items") or ():
        if isinstance(item, Mapping) and item.get("kind") == "crm_connection_result":
            connections.append(item)

    extracted: list[AuthorizedEvidence] = []
    for conn in connections:
        if conn.get("status") != "done" or conn.get("entity_kind") != "deal":
            continue
        conn_id = conn.get("connection_id")
        if type(conn_id) is not int or conn_id <= 0:
            continue
        provider = str(conn.get("provider") or "bitrix24")
        marker = (conn_id, provider)
        if marker in seen_conn_ids:
            continue
        seen_conn_ids.add(marker)
        preview_items = conn.get("preview_items")
        if not isinstance(preview_items, list) or not preview_items:
            # A CRM count alone without verified deal records never proves a transaction.
            continue
        for entry in preview_items:
            ev = build_crm_deal_evidence(
                connection_id=conn_id,
                provider=provider,
                preview_item=entry,
                task_id=task_id,
                task_revision=task_revision,
                run_id=run_id,
                task_title=task_title,
                run_effective_at=run_effective_at,
            )
            if ev is not None:
                extracted.append(ev)
    return extracted


@dataclass
class _DedupRecord:
    item: AuthorizedEvidence
    run_refs: list[dict[str, Any]] = field(default_factory=list)


def _run_ref(item: AuthorizedEvidence) -> dict[str, Any]:
    return {
        "task_id": item.task_id,
        "task_title": item.task_title,
        "task_revision": item.task_revision,
        "run_id": item.run_id,
        "step": item.step,
        "binding": item.binding,
        "effective_at": item.run_effective_at,
        "task_url": f"/web/tasks/{item.task_id}",
    }


def _deduplicate_evidence(items: Sequence[AuthorizedEvidence]) -> list[_DedupRecord]:
    """Collapse exact repeats across runs while keeping distinct revisions intact."""
    ordered = sorted(
        items,
        key=lambda ev: (
            ev.run_effective_at or "",
            ev.run_id,
            ev.task_id,
            ev.source_kind,
            ev.connection_id,
            ev.native_key,
            ev.revision_key,
        ),
    )
    by_key: dict[tuple[str, int, str, str], _DedupRecord] = {}
    records: list[_DedupRecord] = []
    for ev in ordered:
        if not ev.has_transaction_signal:
            continue
        existing = by_key.get(ev.dedup_key)
        ref = _run_ref(ev)
        if existing is None:
            rec = _DedupRecord(item=ev, run_refs=[ref])
            by_key[ev.dedup_key] = rec
            records.append(rec)
        else:
            if not any(r["run_id"] == ref["run_id"] and r["step"] == ref["step"] for r in existing.run_refs):
                existing.run_refs.append(ref)
    return records


def _strong_keys(ev: AuthorizedEvidence, *, colliding_deals: set[str]) -> tuple[list[str], list[str]]:
    """Return (unambiguous_keys, conflict_reasons) for an evidence item."""
    conflicts: list[str] = []
    if ev.explicit_ambiguous:
        conflicts.append(ev.ambiguity_note or "explicit_ambiguity")
    if len(ev.deal_ids) > 1:
        conflicts.append(f"multiple_deals:{','.join(ev.deal_ids)}")
    if len(ev.tx_keys) > 1:
        conflicts.append(f"multiple_tx_keys:{','.join(ev.tx_keys)}")
    if len(ev.invoice_ids) > 1:
        conflicts.append(f"multiple_invoices:{','.join(ev.invoice_ids)}")
    if conflicts:
        return [], conflicts

    keys: list[str] = []
    for tx in ev.tx_keys:
        keys.append(f"tx:{tx}")
    for deal in ev.deal_ids:
        if deal in colliding_deals:
            if ev.source_kind == "crm":
                # Two CRM connections share the same external_id: keep isolated per connection (R-16).
                keys.append(f"crm_deal:{ev.connection_id}:{deal}")
            else:
                # Non-CRM evidence referencing a deal ID present on multiple CRM connections is ambiguous
                # unless it also carries a unique tx/invoice key.
                conflicts.append(f"ambiguous_deal_across_connections:{deal}")
        else:
            keys.append(f"deal:{deal}")
    for inv in ev.invoice_ids:
        if not inv.isdigit():
            keys.append(f"invoice:{inv}")
    for act in ev.act_ids:
        if not act.isdigit():
            keys.append(f"act:{act}")
    for contract in ev.contract_ids:
        if not contract.isdigit():
            keys.append(f"contract:{contract}")

    if conflicts and not any(k.startswith(("tx:", "invoice:")) for k in keys):
        return [], conflicts
    return keys, []


def _serialize_item(rec: _DedupRecord) -> dict[str, Any]:
    ev = rec.item
    version_display = ev.known_version
    if version_display is None and ev.observation_number is not None:
        version_display = f"Неизвестна (наблюдение #{ev.observation_number})"
    elif version_display is None:
        version_display = "Неизвестна"
    return {
        "source_kind": ev.source_kind,
        "source_label": SOURCE_LABELS.get(ev.source_kind, ev.source_kind),
        "provider": ev.provider,
        "provider_label": PROVIDER_LABELS.get(ev.provider, ev.provider),
        "connection_id": ev.connection_id,
        "document_role": ev.document_role,
        "role_label": ROLE_LABELS.get(ev.document_role, ev.document_role),
        "title": ev.title,
        "source_ref": ev.source_ref,
        "known_version": ev.known_version,
        "version_basis": ev.version_basis,
        "version_display": version_display,
        "observation_number": ev.observation_number,
        "stage_id": ev.stage_id,
        "currency_id": ev.currency_id,
        "task_id": ev.task_id,
        "task_title": ev.task_title,
        "task_revision": ev.task_revision,
        "run_id": ev.run_id,
        "step": ev.step,
        "binding": ev.binding,
        "task_url": f"/web/tasks/{ev.task_id}",
        "href": ev.href,
        "effective_at": ev.run_effective_at,
        "repeat_count": len(rec.run_refs),
        "runs": list(rec.run_refs),
    }


def _chain_label(keys: set[str], records: Sequence[_DedupRecord]) -> tuple[str, str]:
    deals = sorted(k.split(":", 1)[1] for k in keys if k.startswith("deal:"))
    crm_deals = sorted(k.split(":", 2)[2] for k in keys if k.startswith("crm_deal:"))
    invoices = sorted(k.split(":", 1)[1] for k in keys if k.startswith("invoice:"))
    txs = sorted(k.split(":", 1)[1] for k in keys if k.startswith("tx:"))
    acts = sorted(k.split(":", 1)[1] for k in keys if k.startswith("act:"))

    if deals and invoices:
        return f"deal:{deals[0]}", f"Сделка #{deals[0]} · Счёт {invoices[0]}"
    if deals:
        return f"deal:{deals[0]}", f"Сделка #{deals[0]}"
    if crm_deals:
        conn_id = sorted(k.split(":", 2)[1] for k in keys if k.startswith("crm_deal:"))[0]
        return f"crm_deal:{conn_id}:{crm_deals[0]}", f"Сделка #{crm_deals[0]} (подкл. #{conn_id})"
    if invoices:
        return f"invoice:{invoices[0]}", f"Счёт {invoices[0]}"
    if txs:
        return f"tx:{txs[0]}", f"Транзакция {txs[0]}"
    if acts:
        return f"act:{acts[0]}", f"Акт {acts[0]}"
    first = records[0].item
    return f"item:{first.source_ref}", first.title


def _candidate_tokens(keys: set[str], records: Sequence[_DedupRecord]) -> set[str]:
    tokens: set[str] = set()
    for key in keys:
        tail = key.rsplit(":", 1)[-1]
        tokens.add(tail)
        for segment in re.split(r"[-_/]", tail):
            if segment.isdigit() and len(segment) >= 2:
                tokens.add(segment)
    for rec in records:
        for val in (*rec.item.deal_ids, *rec.item.invoice_ids, *rec.item.act_ids, *rec.item.bare_refs):
            tokens.add(val)
            for segment in re.split(r"[-_/]", val):
                if segment.isdigit() and len(segment) >= 2:
                    tokens.add(segment)
    return tokens


def project_document_chains(evidence_items: Sequence[AuthorizedEvidence]) -> list[dict[str, Any]]:
    """Reconcile authorized evidence items into business transaction chains.

    Rules enforced:
    - Deduplicates exact repeats across repeated runs.
    - Retains distinct revisions (e.g. v1, v2) without overwriting.
    - Reconciles mail invoice, CRM deal, and cloud act across unrelated runs.
    - Flags ambiguous/conflicting matches explicitly; never silently merges.
    - Reports missing expected documents as explicit gaps without inventing rows.
    - Keeps document relationships strictly separate from process dependencies.
    """
    records = _deduplicate_evidence(evidence_items)
    if not records:
        return []

    # Detect CRM deal external_ids appearing on more than one connection (R-16).
    crm_deal_connections: dict[str, set[int]] = {}
    for rec in records:
        if rec.item.source_kind == "crm":
            for deal_id in rec.item.deal_ids:
                crm_deal_connections.setdefault(deal_id, set()).add(rec.item.connection_id)
    colliding_deals = {deal_id for deal_id, conns in crm_deal_connections.items() if len(conns) > 1}

    strong_records: list[tuple[int, list[str]]] = []
    ambiguous_records: list[tuple[int, list[str]]] = []
    bare_only_records: list[int] = []

    for idx, rec in enumerate(records):
        keys, conflicts = _strong_keys(rec.item, colliding_deals=colliding_deals)
        if conflicts:
            ambiguous_records.append((idx, conflicts))
        elif keys:
            strong_records.append((idx, keys))
        else:
            bare_only_records.append(idx)

    # Union-Find over strong-key records so mail + CRM + disk reconcile across runs.
    parent: dict[int, int] = {idx: idx for idx, _ in strong_records}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    key_owner: dict[str, int] = {}
    for idx, keys in strong_records:
        for key in keys:
            if key in key_owner:
                union(idx, key_owner[key])
            else:
                key_owner[key] = idx

    clusters: dict[int, list[int]] = {}
    cluster_keys: dict[int, set[str]] = {}
    for idx, keys in strong_records:
        root = find(idx)
        clusters.setdefault(root, []).append(idx)
        cluster_keys.setdefault(root, set()).update(keys)

    # Build candidate index for matching bare/ambiguous identifiers.
    cluster_meta: dict[int, tuple[str, str, set[str]]] = {}
    for root, member_idxs in clusters.items():
        recs = [records[i] for i in member_idxs]
        ckey, clabel = _chain_label(cluster_keys[root], recs)
        tokens = _candidate_tokens(cluster_keys[root], recs)
        cluster_meta[root] = (ckey, clabel, tokens)

    # Resolve bare-only records: NEVER silently merge an ambiguous identifier.
    standalone_clusters: list[dict[str, Any]] = []
    for idx in bare_only_records:
        rec = records[idx]
        refs = set(rec.item.bare_refs) | {v for v in (*rec.item.invoice_ids, *rec.item.act_ids) if v.isdigit()}
        matched_roots = [root for root, (_ckey, _clabel, tokens) in cluster_meta.items() if refs & tokens]
        if matched_roots:
            # Bare numeric reference matches existing chain(s) -> flag as ambiguous instead of silent merge.
            candidates = [
                {"chain_key": cluster_meta[root][0], "label": cluster_meta[root][1]} for root in sorted(matched_roots)
            ]
            reason = "multiple_candidate_chains" if len(matched_roots) > 1 else "ambiguous_identifier"
            standalone_clusters.append(
                {
                    "records": [rec],
                    "keys": set(),
                    "ambiguous": True,
                    "ambiguity_reasons": [reason],
                    "candidate_chains": candidates,
                }
            )
        else:
            standalone_clusters.append(
                {
                    "records": [rec],
                    "keys": set(),
                    "ambiguous": False,
                    "ambiguity_reasons": [],
                    "candidate_chains": [],
                }
            )

    # Explicitly ambiguous records (conflicting deal IDs, cross-connection deal collision, etc.).
    for idx, conflicts in ambiguous_records:
        rec = records[idx]
        refs = set(rec.item.deal_ids) | set(rec.item.invoice_ids) | set(rec.item.bare_refs)
        matched_roots = [root for root, (_ckey, _clabel, tokens) in cluster_meta.items() if refs & tokens]
        candidates = [
            {"chain_key": cluster_meta[root][0], "label": cluster_meta[root][1]} for root in sorted(matched_roots)
        ]
        standalone_clusters.append(
            {
                "records": [rec],
                "keys": set(),
                "ambiguous": True,
                "ambiguity_reasons": conflicts,
                "candidate_chains": candidates,
            }
        )

    all_groups: list[dict[str, Any]] = []
    for root, member_idxs in clusters.items():
        all_groups.append(
            {
                "records": [records[i] for i in member_idxs],
                "keys": cluster_keys[root],
                "ambiguous": False,
                "ambiguity_reasons": [],
                "candidate_chains": [],
            }
        )
    all_groups.extend(standalone_clusters)

    chains: list[dict[str, Any]] = []
    for group in all_groups:
        recs: list[_DedupRecord] = group["records"]
        chain_key, label = _chain_label(group["keys"], recs)
        slots: dict[str, list[dict[str, Any]]] = {"invoice": [], "deal": [], "act": [], "other": []}
        all_serialized: list[dict[str, Any]] = []
        run_summary_seen: set[tuple[int, int]] = set()
        run_summary: list[dict[str, Any]] = []

        for rec in recs:
            ser = _serialize_item(rec)
            all_serialized.append(ser)
            slot_name = ser["document_role"] if ser["document_role"] in ("invoice", "deal", "act") else "other"
            slots[slot_name].append(ser)
            for ref in ser["runs"]:
                pair = (ref["task_id"], ref["run_id"])
                if pair not in run_summary_seen:
                    run_summary_seen.add(pair)
                    run_summary.append(ref)

        missing_documents = [
            {
                "role": role,
                "label": role_label,
                "reason": "not_observed_in_results",
            }
            for role, role_label in EXPECTED_CHAIN_ROLES
            if not slots[role]
        ]

        is_ambiguous = bool(group["ambiguous"])
        if is_ambiguous:
            status = "ambiguous"
            status_label = "Требует проверки · неоднозначное совпадение"
            status_tone = "warning"
        elif not missing_documents:
            status = "complete"
            status_label = "Полная цепочка"
            status_tone = "success"
        else:
            status = "incomplete"
            status_label = f"Неполная цепочка · пробелы: {len(missing_documents)}"
            status_tone = "muted"

        latest_run_id = max(r["run_id"] for r in run_summary)
        latest_at = max((r.get("effective_at") or "" for r in run_summary), default="")
        chains.append(
            {
                "chain_key": chain_key,
                "label": label,
                "status": status,
                "status_label": status_label,
                "status_tone": status_tone,
                "relationship_kind": "document_evidence",
                "process_dependencies_used": False,
                "ambiguous": is_ambiguous,
                "ambiguity_reasons": list(group["ambiguity_reasons"]),
                "candidate_chains": list(group["candidate_chains"]),
                "slots": slots,
                "items": all_serialized,
                "missing_documents": missing_documents,
                "runs": sorted(run_summary, key=lambda r: (r["run_id"], r["task_id"]), reverse=True),
                "source_count": len({(item["source_kind"], item["connection_id"]) for item in all_serialized}),
                "revision_total": len(all_serialized),
                "latest_run_id": latest_run_id,
                "latest_effective_at": latest_at or None,
            }
        )

    chains.sort(
        key=lambda c: (
            c["latest_effective_at"] or "",
            c["latest_run_id"],
            c["chain_key"],
        ),
        reverse=True,
    )
    return chains


def paginate_chains(
    chains: Sequence[dict[str, Any]],
    *,
    page: int = 1,
    page_size: int = 10,
    history_limit: int | None = None,
) -> dict[str, Any]:
    """Server-side pagination over projected document chains with safe bounds clamping."""
    safe_size = page_size if type(page_size) is int and 1 <= page_size <= 50 else 10
    safe_page = page if type(page) is int and page >= 1 else 1
    total_items = len(chains)
    if total_items == 0:
        return {
            "items": [],
            "history_truncated": history_limit is not None,
            "history_limit": history_limit,
            "page": 1,
            "page_size": safe_size,
            "total_items": 0,
            "total_pages": 0,
            "has_prev": False,
            "has_next": False,
            "prev_page": None,
            "next_page": None,
            "start_index": 0,
            "end_index": 0,
            "ambiguous_count": 0,
            "incomplete_count": 0,
            "complete_count": 0,
        }
    total_pages = (total_items + safe_size - 1) // safe_size
    effective_page = min(safe_page, total_pages)
    start = (effective_page - 1) * safe_size
    end = min(start + safe_size, total_items)
    return {
        "items": list(chains[start:end]),
        "history_truncated": history_limit is not None,
        "history_limit": history_limit,
        "page": effective_page,
        "page_size": safe_size,
        "total_items": total_items,
        "total_pages": total_pages,
        "has_prev": effective_page > 1,
        "has_next": effective_page < total_pages,
        "prev_page": effective_page - 1 if effective_page > 1 else None,
        "next_page": effective_page + 1 if effective_page < total_pages else None,
        "start_index": start + 1,
        "end_index": end,
        "ambiguous_count": sum(1 for c in chains if c["ambiguous"]),
        "incomplete_count": sum(1 for c in chains if c["status"] == "incomplete"),
        "complete_count": sum(1 for c in chains if c["status"] == "complete"),
    }


def _iso_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


async def _collect_run_evidence(
    session,
    *,
    tenant_id: int,
    actor_id: int,
    task_id: int,
    task_title: str,
    run_id: int,
    run_revision: int,
    run_effective_at: datetime | None,
    result: Mapping[str, Any],
    allowed_boundaries: Iterable[str],
) -> list[AuthorizedEvidence]:
    """Resolve authorized metadata for one ``task_run_service.results(..., include_provenance=True)`` payload."""
    from sqlalchemy import select

    from app.integrations.email.imap_sync import get_imap_folders
    from app.models import FileCatalogObject, FileCatalogObservation, UnifiedMessage, WorkspaceConnection
    from app.models.managers.file_catalog_manager import _visible_paths

    if result.get("expired"):
        return []

    boundaries = set(allowed_boundaries)
    effective_iso = _iso_dt(run_effective_at)
    collected: list[AuthorizedEvidence] = []

    provenance = result.get("provenance") if isinstance(result.get("provenance"), Mapping) else {}
    prov_sources = provenance.get("sources") if isinstance(provenance.get("sources"), list) else []

    # Index authorized provenance sources by (step, binding) -> {connection_id, kind}
    source_by_origin: dict[tuple[str, str], Mapping[str, Any]] = {}
    mail_connection_ids: set[int] = set()
    disk_connection_ids: set[int] = set()
    for src in prov_sources:
        if not isinstance(src, Mapping):
            continue
        step = src.get("step")
        binding = src.get("binding")
        cid = src.get("connection_id")
        kind = src.get("kind")
        if isinstance(step, str) and isinstance(binding, str) and type(cid) is int and cid > 0:
            source_by_origin[(step, binding)] = src
            if kind == "mail_folder":
                mail_connection_ids.add(cid)
            elif kind == "disk_folder":
                disk_connection_ids.add(cid)

    # Also include authorized mail connections from visible_coverage for message_group artifacts.
    for cov in result.get("sources") or ():
        if isinstance(cov, Mapping):
            cid = cov.get("connection_id")
            if type(cid) is int and cid > 0:
                mail_connection_ids.add(cid)

    # Refresh cached policy and require live verification even for previously authorized provenance.
    all_cids = mail_connection_ids | disk_connection_ids
    connections: dict[int, Any] = {}
    if all_cids:
        conn_rows = (
            await session.scalars(
                select(WorkspaceConnection)
                .where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.id.in_(all_cids),
                    WorkspaceConnection.is_active.is_(True),
                    WorkspaceConnection.state == "verified",
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        connections = {row.id: row for row in conn_rows}

    # 1. Mail evidence from authorized visible_message_groups + provenance.groups.
    visible_msg_urls: dict[int, str | None] = {}
    for item in result.get("items") or ():
        if isinstance(item, Mapping) and item.get("kind") == "message_group":
            for msg in item.get("messages") or ():
                if isinstance(msg, Mapping) and type(msg.get("id")) is int:
                    visible_msg_urls[msg["id"]] = msg.get("url") if isinstance(msg.get("url"), str) else None

    handled_mail_uids: set[tuple[int, int, int]] = set()
    if visible_msg_urls and "cloud" in boundaries:
        msg_rows = (
            await session.scalars(
                select(UnifiedMessage).where(
                    UnifiedMessage.tenant_id == tenant_id,
                    UnifiedMessage.id.in_(visible_msg_urls.keys()),
                    UnifiedMessage.is_hidden.is_(False),
                    UnifiedMessage.unavailable_at.is_(None),
                )
            )
        ).all()
        for msg in msg_rows:
            conn = connections.get(msg.connection_id)
            if conn is None or conn.owner_user_id != actor_id or conn.state != "verified":
                continue
            uidvalidity: int | None = None
            uid: int | None = None
            parts = (msg.original_id or "").rsplit(":", 2)
            if len(parts) == 3 and parts[1].isdecimal() and parts[2].isdecimal():
                folder_name = parts[0]
                if msg.channel == "email" and folder_name not in get_imap_folders(conn):
                    continue
                uidvalidity, uid = int(parts[1]), int(parts[2])
                handled_mail_uids.add((msg.connection_id, uidvalidity, uid))
            ev = build_mail_evidence(
                connection_id=msg.connection_id,
                provider=conn.provider_id,
                uidvalidity=uidvalidity,
                uid=uid,
                message_id=msg.id,
                subject=msg.subject_encrypted,
                content_hash=msg.content_hash,
                task_id=task_id,
                task_revision=run_revision,
                run_id=run_id,
                step="messages.store_groups",
                task_title=task_title,
                run_effective_at=effective_iso,
                href=visible_msg_urls.get(msg.id),
                data_boundary="cloud",
            )
            if ev is not None:
                collected.append(ev)

    # Also resolve T06 provenance.groups records when authorized UnifiedMessage rows exist.
    # Opaque (uidvalidity, uid) without authorized message metadata produces zero evidence.
    prov_groups = provenance.get("groups") if isinstance(provenance.get("groups"), list) else []
    pending_uid_lookups: list[tuple[int, int, int, str, str]] = []
    for grp in prov_groups:
        if not isinstance(grp, Mapping):
            continue
        for rec in grp.get("records") or ():
            if not isinstance(rec, Mapping):
                continue
            validity = rec.get("uidvalidity")
            uid_val = rec.get("uid")
            if type(validity) is not int or type(uid_val) is not int:
                continue
            for origin in rec.get("origins") or ():
                if not isinstance(origin, Mapping):
                    continue
                src = source_by_origin.get((origin.get("step", ""), origin.get("binding", "")))
                if src is None or src.get("kind") != "mail_folder":
                    continue
                cid = src["connection_id"]
                if (cid, validity, uid_val) in handled_mail_uids:
                    continue
                if cid in connections and connections[cid].owner_user_id == actor_id:
                    pending_uid_lookups.append((cid, validity, uid_val, str(origin["step"]), str(origin["binding"])))

    if pending_uid_lookups and "cloud" in boundaries:
        lookup_cids = {cid for cid, _, _, _, _ in pending_uid_lookups}
        candidate_msgs = (
            await session.scalars(
                select(UnifiedMessage).where(
                    UnifiedMessage.tenant_id == tenant_id,
                    UnifiedMessage.connection_id.in_(lookup_cids),
                    UnifiedMessage.channel == "email",
                    UnifiedMessage.is_hidden.is_(False),
                    UnifiedMessage.unavailable_at.is_(None),
                )
            )
        ).all()
        msg_by_uid: dict[tuple[int, int, int], Any] = {}
        for msg in candidate_msgs:
            parts = (msg.original_id or "").rsplit(":", 2)
            if len(parts) == 3 and parts[1].isdecimal() and parts[2].isdecimal():
                msg_by_uid[(msg.connection_id, int(parts[1]), int(parts[2]))] = msg
        for cid, validity, uid_val, step_name, binding_name in pending_uid_lookups:
            msg = msg_by_uid.get((cid, validity, uid_val))
            if msg is None:
                continue
            conn = connections.get(cid)
            if conn is None or conn.state != "verified":
                continue
            parts = (msg.original_id or "").rsplit(":", 2)
            if len(parts) == 3 and parts[0] not in get_imap_folders(conn):
                continue
            href = f"/communications?thread_id={msg.thread_id}" if msg.thread_id is not None else None
            ev = build_mail_evidence(
                connection_id=cid,
                provider=conn.provider_id,
                uidvalidity=validity,
                uid=uid_val,
                message_id=msg.id,
                subject=msg.subject_encrypted,
                content_hash=msg.content_hash,
                task_id=task_id,
                task_revision=run_revision,
                run_id=run_id,
                step=step_name,
                binding=binding_name,
                task_title=task_title,
                run_effective_at=effective_iso,
                href=href,
                data_boundary="cloud",
            )
            if ev is not None:
                collected.append(ev)

    # 2. Cloud disk evidence from T06 provenance.files with fail-closed catalog policy recheck.
    prov_files = provenance.get("files") if isinstance(provenance.get("files"), list) else []
    if prov_files and "cloud" in boundaries:
        file_refs_by_conn: dict[int, list[tuple[int, int, str, str]]] = {}
        for entry in prov_files:
            if not isinstance(entry, Mapping):
                continue
            obj_id = entry.get("object_id")
            obs_num = entry.get("observation")
            step_name = entry.get("step")
            binding_name = entry.get("binding")
            if (
                type(obj_id) is not int
                or type(obs_num) is not int
                or not isinstance(step_name, str)
                or not isinstance(binding_name, str)
            ):
                continue
            src = source_by_origin.get((step_name, binding_name))
            if src is None or src.get("kind") != "disk_folder":
                continue
            cid = src["connection_id"]
            conn = connections.get(cid)
            if conn is None or conn.owner_user_id != actor_id or not isinstance(conn.config, dict):
                continue
            if "file_policy" not in conn.config:
                continue
            file_refs_by_conn.setdefault(cid, []).append((obj_id, obs_num, step_name, binding_name))

        for cid, refs in file_refs_by_conn.items():
            conn = connections[cid]
            obj_ids = {obj_id for obj_id, _, _, _ in refs}
            try:
                visible_cond = _visible_paths(FileCatalogObject.path, conn.config)
            except (KeyError, TypeError, ValueError):
                continue
            obj_rows = (
                await session.scalars(
                    select(FileCatalogObject).where(
                        FileCatalogObject.tenant_id == tenant_id,
                        FileCatalogObject.connection_id == cid,
                        FileCatalogObject.id.in_(obj_ids),
                        FileCatalogObject.lifecycle_state == "present",
                        visible_cond,
                    )
                )
            ).all()
            objects_by_id = {row.id: row for row in obj_rows}
            if not objects_by_id:
                continue
            obs_rows = (
                await session.scalars(
                    select(FileCatalogObservation).where(
                        FileCatalogObservation.tenant_id == tenant_id,
                        FileCatalogObservation.object_id.in_(objects_by_id.keys()),
                    )
                )
            ).all()
            obs_by_pair = {(row.object_id, row.number): row for row in obs_rows}
            for obj_id, obs_num, step_name, binding_name in refs:
                obj = objects_by_id.get(obj_id)
                if obj is None:
                    continue
                obs = obs_by_pair.get((obj_id, obs_num))
                name = obs.name if obs is not None else obj.name
                kind = obs.kind if obs is not None else obj.kind
                ev = build_disk_evidence(
                    connection_id=cid,
                    provider=conn.provider_id,
                    object_id=obj_id,
                    observation=obs_num,
                    name=name,
                    kind=kind,
                    lifecycle_state=obj.lifecycle_state,
                    task_id=task_id,
                    task_revision=run_revision,
                    run_id=run_id,
                    step=step_name,
                    binding=binding_name,
                    task_title=task_title,
                    run_effective_at=effective_iso,
                    data_boundary="cloud",
                )
                if ev is not None:
                    collected.append(ev)

    # 3. CRM deal evidence verified separately from authorized result artifacts.
    if "cloud" in boundaries:
        collected.extend(
            extract_crm_evidence_from_result(
                result,
                task_id=task_id,
                task_revision=run_revision,
                run_id=run_id,
                task_title=task_title,
                run_effective_at=effective_iso,
            )
        )

    return collected


async def load_document_chains(
    *,
    boundary: str = "cloud",
    page: int = 1,
    page_size: int = 10,
    max_runs: int = 200,
    session=None,
) -> dict[str, Any]:
    """Load paginated document chains for the current authorized tenant/actor.

    Consumes T06 strictly via ``task_run_service.results(run.id, include_provenance=True)``.
    Never queries provider endpoints, never initiates runs, and fails closed when
    permissions or source grants are missing or revoked.
    """
    if session is None:
        from app.core.database import async_session_maker

        async with async_session_maker() as owned_session:
            return await load_document_chains(
                boundary=boundary,
                page=page,
                page_size=page_size,
                max_runs=max_runs,
                session=owned_session,
            )

    from sqlalchemy import select
    from sqlalchemy.orm import load_only

    from app.core.permissions import get_current_user, has_permission
    from app.models.managers.knowledge_manager import BOUNDARIES
    from app.models.planner import Task, TaskRun
    from app.services.planner.canonical_tasks import task_service
    from app.services.planner.tasks import PlannerUnavailable
    from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
    from app.types import ActionType

    if boundary not in BOUNDARIES:
        raise ValueError("invalid_boundary")

    identity = await task_service._actor(session, ActionType.VIEW)
    tenant_id, actor_id, role = identity
    if not task_service.action_allowed(identity, ActionType.VIEW) or not has_permission(
        get_current_user(), "source", ActionType.VIEW
    ):
        raise PermissionError("document_chains_denied")

    task_rows = (
        await session.execute(
            select(Task.id, Task.title_encrypted).where(
                Task.tenant_id == tenant_id,
                task_service.visibility(actor_id, role),
            )
        )
    ).all()
    if not task_rows:
        return paginate_chains([], page=page, page_size=page_size)

    task_titles = {row.id: row.title_encrypted for row in task_rows}
    bounded_limit = max(1, min(int(max_runs), 500))
    # Probe one more eligible row using metadata only. Never resolve the extra result.
    runs = (
        await session.scalars(
            select(TaskRun)
            .options(load_only(TaskRun.id, TaskRun.task_id, TaskRun.revision, TaskRun.effective_at))
            .where(
                TaskRun.tenant_id == tenant_id,
                TaskRun.task_id.in_(task_titles.keys()),
                TaskRun.admitted_inputs_encrypted != "",
                TaskRun.status.in_(("done", "failed")),
            )
            .order_by(TaskRun.id.desc())
            .limit(bounded_limit + 1)
            .execution_options(populate_existing=True)
        )
    ).all()
    if not runs:
        return paginate_chains([], page=page, page_size=page_size)

    evidence: list[AuthorizedEvidence] = []
    allowed_boundaries = BOUNDARIES[boundary]
    for run in runs[:bounded_limit]:
        try:
            result = await task_run_service.results(run.id, include_provenance=True, session=session)
        except (TaskRunAdmissionError, PlannerUnavailable, PermissionError):
            continue
        evidence.extend(
            await _collect_run_evidence(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                task_id=run.task_id,
                task_title=task_titles.get(run.task_id) or f"Задача #{run.task_id}",
                run_id=run.id,
                run_revision=run.revision,
                run_effective_at=run.effective_at,
                result=result,
                allowed_boundaries=allowed_boundaries,
            )
        )

    chains = project_document_chains(evidence)
    return paginate_chains(
        chains,
        page=page,
        page_size=page_size,
        history_limit=bounded_limit if len(runs) > bounded_limit else None,
    )


async def document_chains_page(
    *,
    boundary: str = "cloud",
    page: int = 1,
    page_size: int = 10,
) -> dict[str, Any]:
    """Fail-closed helper for the `/documents` web view."""
    try:
        return await load_document_chains(boundary=boundary, page=page, page_size=page_size)
    except (PermissionError, ValueError):
        return paginate_chains([], page=page, page_size=page_size)
