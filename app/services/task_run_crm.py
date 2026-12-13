"""Bounded read-only CRM execution and contact-core dry-run/import step (P22-T75 R1).

Key invariants:
- Fail-closed deployment gate: ``resolve_gate()`` reads deployment environment flags only
  (``CRM_READ_RELEASED`` / ``CRM_READ_FIXTURE_ONLY``), never provider data.
- ``live=True`` on ``CrmReader`` is claimed solely by ``_build_crm_reader()`` here; when
  ``gate.fixture_only`` is true, ``CrmPage.evidence`` still stays ``"fixture"``.
- Per-connection grouping: equal external IDs on two connections never merge (R-16).
- Dry-run first run: when ``parameters.dry_run`` (or ``context.plan.dry_run``) is true,
  zero rows are written to ``contacts`` / ``contact_identities``; preview reports
  ``would_create`` / ``would_update`` / ``duplicates`` without plaintext PII.
- PII rules (P13-T02): contact names, birthdays, emails and phones are written only to
  Fernet ``EncryptedText`` columns and blind indexes; run artifacts/outputs never store
  plaintext PII beyond non-PII external IDs, action labels, field names and counts.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select

from app.core.pii import PIIError, decrypt_pii
from app.integrations.bitrix24.client import Bitrix24Error, bitrix24_service
from app.integrations.bitrix24.crm_read import (
    READ_OPERATIONS,
    CrmReader,
    CrmReadError,
    RequestBudget,
    resolve_gate,
)
from app.integrations.catalog import task_capabilities
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resources import ResolutionIssue, resolve_task_resource
from app.models.contacts.core import Contact, ContactIdentity
from app.services.contacts.identity import identity_index, identity_values
from app.services.crm.sync import extract_multifield_values, parse_crm_date_field
from app.services.task_parameters import CrmReadParameters, parse_step_parameters
from app.services.task_run_operations import StepOutput
from app.types import ActionType

_MAX_PREVIEW_ITEMS = 50
_ENTITY_DEFAULT_OP = {
    "contact": "contacts.list",
    "deal": "deals.list",
    "external_task": "external_tasks.list",
}


def _build_crm_reader(*, budget: RequestBudget | None = None) -> CrmReader:
    """Real CRM adapter factory: the sole call site permitted to set ``live=True``."""
    return CrmReader(
        bitrix24_service,
        gate=resolve_gate(),
        budget=budget if budget is not None else RequestBudget(),
        live=True,
    )


def _operation_for_capability(capability_id: str, entity_kind: str) -> str:
    prefix = "bitrix24."
    op = capability_id[len(prefix) :] if capability_id.startswith(prefix) else ""
    spec = READ_OPERATIONS.get(op)
    if spec is None or spec.kind != entity_kind:
        raise CrmReadError("invalid_step_parameters")
    return op


def _bounded_crm_error(error: BaseException) -> str:
    if isinstance(error, CrmReadError):
        return error.code
    if isinstance(error, Bitrix24Error):
        if error.code in {"reauthorization_required", "invalid_credentials", "token_refresh_failed"}:
            return "reauthorization_required"
        if error.code == "rate_limited":
            return "request_budget_exhausted"
        return "provider_unavailable"
    return "provider_unavailable"


def _normalized_item_map(item: Mapping[str, Any]) -> dict[str, Any]:
    return {str(k).upper(): v for k, v in item.items()}


def _extract_contact_fields(
    item: Mapping[str, Any],
    field_mapping: Mapping[str, str],
) -> tuple[str | None, str, list[str], list[str], str | None, bool, tuple[str, ...]]:
    """Extract contact fields respecting optional ``field_mapping`` (canonical_field -> provider_field)."""
    upper = _normalized_item_map(item)
    raw_id = upper.get("ID")
    ext_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None

    if field_mapping:
        mapped_names: list[str] = []
        canonical: dict[str, Any] = {}
        for dst_raw, src_raw in field_mapping.items():
            dst_name = str(dst_raw).strip().lower()
            src_upper = str(src_raw).strip().upper()
            if src_upper in upper and upper[src_upper] not in (None, "", []):
                canonical[dst_name] = upper[src_upper]
                mapped_names.append(dst_name)
        name_parts = [
            str(canonical.get(part) or "").strip()
            for part in ("name", "first_name", "second_name", "last_name", "display_name")
            if str(canonical.get(part) or "").strip()
        ]
        display_name = " ".join(name_parts) or (f"Bitrix24 Contact #{ext_id}" if ext_id else "Bitrix24 Contact")
        raw_emails = canonical.get("email")
        raw_phones = canonical.get("phone")
        emails = (
            extract_multifield_values(raw_emails)
            if isinstance(raw_emails, list)
            else ([str(raw_emails).strip()] if isinstance(raw_emails, str) and raw_emails.strip() else [])
        )
        phones = (
            extract_multifield_values(raw_phones)
            if isinstance(raw_phones, list)
            else ([str(raw_phones).strip()] if isinstance(raw_phones, str) and raw_phones.strip() else [])
        )
        bday, bday_year = parse_crm_date_field(canonical.get("birthdate") or canonical.get("birthday"))
        return ext_id, display_name[:255], emails, phones, bday, bday_year, tuple(sorted(set(mapped_names)))

    name_parts = [
        str(upper.get(part) or "").strip()
        for part in ("NAME", "SECOND_NAME", "LAST_NAME")
        if str(upper.get(part) or "").strip()
    ]
    display_name = " ".join(name_parts) or (f"Bitrix24 Contact #{ext_id}" if ext_id else "Bitrix24 Contact")
    emails = extract_multifield_values(upper.get("EMAIL"))
    phones = extract_multifield_values(upper.get("PHONE"))
    bday, bday_year = parse_crm_date_field(upper.get("BIRTHDATE"))
    present: list[str] = []
    if name_parts:
        present.append("display_name")
    if emails:
        present.append("email")
    if phones:
        present.append("phone")
    if bday:
        present.append("birthdate")
    return ext_id, display_name[:255], emails, phones, bday, bday_year, tuple(present)


async def _find_existing_contact(
    session,
    *,
    tenant_id: int,
    connection_id: int,
    kind: str,
    bidx: str,
) -> ContactIdentity | None:
    return await session.scalar(
        select(ContactIdentity).where(
            ContactIdentity.tenant_id == tenant_id,
            ContactIdentity.connection_id == connection_id,
            ContactIdentity.kind == kind,
            ContactIdentity.blind_index == bidx,
        )
    )


async def _preview_or_import_contacts(
    session,
    *,
    tenant_id: int,
    connection_id: int,
    items: list[dict[str, Any]],
    dedup_key: str,
    field_mapping: Mapping[str, str],
    dry_run: bool,
) -> dict[str, Any]:
    """Preview (zero writes) or apply contact-core import strictly scoped to ``(tenant_id, connection_id)``."""
    would_create = 0
    would_update = 0
    created = 0
    updated = 0
    duplicates = 0
    skipped = 0
    preview_items: list[dict[str, Any]] = []

    seen_native: set[str] = set()
    seen_dedup: set[str] = set()

    for raw in items:
        ext_id, display_name, emails, phones, bday, bday_year, mapped_fields = _extract_contact_fields(
            raw, field_mapping
        )
        if not ext_id:
            skipped += 1
            continue

        try:
            native_vals = identity_values("bitrix24_contact", ext_id)
        except (PIIError, ValueError):
            skipped += 1
            continue
        native_bidx = native_vals["blind_index"]

        dedup_indexes: list[tuple[str, str]] = []
        if dedup_key == "email":
            for raw_email in emails:
                try:
                    dedup_indexes.append(("email", identity_index("email", raw_email)))
                except (PIIError, ValueError):
                    continue
        elif dedup_key == "phone":
            for raw_phone in phones:
                try:
                    dedup_indexes.append(("phone", identity_index("phone", raw_phone)))
                except (PIIError, ValueError):
                    continue
        else:
            dedup_indexes.append(("bitrix24_contact", native_bidx))

        # Intra-batch duplicate check within this connection.
        if native_bidx in seen_native or any(bidx in seen_dedup for _, bidx in dedup_indexes):
            duplicates += 1
            if len(preview_items) < _MAX_PREVIEW_ITEMS:
                preview_items.append(
                    {
                        "external_id": ext_id,
                        "action": "duplicate_in_batch",
                        "dedup_key": dedup_key,
                        "mapped_fields": list(mapped_fields),
                    }
                )
            continue

        seen_native.add(native_bidx)
        for _, bidx in dedup_indexes:
            seen_dedup.add(bidx)

        matched_ident = await _find_existing_contact(
            session,
            tenant_id=tenant_id,
            connection_id=connection_id,
            kind="bitrix24_contact",
            bidx=native_bidx,
        )
        dedup_match = "external_id" if matched_ident is not None else None
        if matched_ident is None and dedup_key in {"email", "phone"}:
            for kind, bidx in dedup_indexes:
                found = await _find_existing_contact(
                    session,
                    tenant_id=tenant_id,
                    connection_id=connection_id,
                    kind=kind,
                    bidx=bidx,
                )
                if found is not None:
                    matched_ident = found
                    dedup_match = dedup_key
                    break

        if dry_run:
            if matched_ident is not None:
                would_update += 1
                if dedup_match != "external_id":
                    duplicates += 1
                action = "would_update"
            else:
                would_create += 1
                action = "would_create"
            if len(preview_items) < _MAX_PREVIEW_ITEMS:
                preview_items.append(
                    {
                        "external_id": ext_id,
                        "action": action,
                        "dedup_key": dedup_key,
                        "dedup_match": dedup_match,
                        "mapped_fields": list(mapped_fields),
                    }
                )
            continue

        # Live import (dry_run=False): write encrypted PII columns + scoped ContactIdentity rows.
        if matched_ident is not None:
            contact_row = await session.get(Contact, matched_ident.contact_id)
            if contact_row is not None and contact_row.tenant_id == tenant_id:
                if display_name:
                    contact_row.display_name_encrypted = display_name
                if bday is not None:
                    contact_row.birthday_encrypted = bday
                    contact_row.birthday_has_year = bday_year
                updated += 1
                if dedup_match != "external_id":
                    duplicates += 1
                action = "updated"
            else:
                contact_row = None
        else:
            contact_row = None

        if contact_row is None:
            contact_row = Contact(
                tenant_id=tenant_id,
                display_name_encrypted=display_name,
                birthday_encrypted=bday,
                birthday_has_year=bday_year,
                preferred_channel="bitrix24",
            )
            session.add(contact_row)
            await session.flush()
            created += 1
            action = "created"

        existing_native = await _find_existing_contact(
            session,
            tenant_id=tenant_id,
            connection_id=connection_id,
            kind="bitrix24_contact",
            bidx=native_bidx,
        )
        if existing_native is None:
            session.add(
                ContactIdentity(
                    tenant_id=tenant_id,
                    contact_id=contact_row.id,
                    kind="bitrix24_contact",
                    connection_id=connection_id,
                    value_encrypted=native_vals["value_encrypted"],
                    blind_index=native_bidx,
                    verified=True,
                    source_native_id_encrypted=ext_id,
                )
            )
            await session.flush()

        for kind, raw_list in (("email", emails), ("phone", phones)):
            for raw_val in raw_list:
                try:
                    vals = identity_values(kind, raw_val)
                except (PIIError, ValueError):
                    continue
                exists = await _find_existing_contact(
                    session,
                    tenant_id=tenant_id,
                    connection_id=connection_id,
                    kind=kind,
                    bidx=vals["blind_index"],
                )
                if exists is None:
                    session.add(
                        ContactIdentity(
                            tenant_id=tenant_id,
                            contact_id=contact_row.id,
                            kind=kind,
                            connection_id=connection_id,
                            value_encrypted=vals["value_encrypted"],
                            blind_index=vals["blind_index"],
                            verified=True,
                        )
                    )
                    await session.flush()

        if len(preview_items) < _MAX_PREVIEW_ITEMS:
            preview_items.append(
                {
                    "external_id": ext_id,
                    "action": action,
                    "dedup_key": dedup_key,
                    "dedup_match": dedup_match,
                    "mapped_fields": list(mapped_fields),
                }
            )

    return {
        "dry_run": dry_run,
        "would_create": would_create,
        "would_update": would_update,
        "created": created,
        "updated": updated,
        "written": created + updated,
        "duplicates": duplicates,
        "skipped": skipped,
        "preview_items": preview_items,
    }


async def _walk_crm_connection(
    session,
    *,
    context,
    resource,
    params: CrmReadParameters,
    reader: CrmReader,
    effective_dry_run: bool,
) -> dict[str, Any]:
    capability = task_capabilities.CAPABILITIES.get(resource.capability_id)
    connection_id = resource.selection.resource_id
    if capability is None or capability.kind != ResourceKind.CRM:
        return {
            "connection_id": connection_id,
            "provider": capability.provider if capability is not None else None,
            "entity_kind": params.entity_kind,
            "destination": params.destination,
            "status": "unavailable",
            "error": "unsupported_capability",
            "count": 0,
            "pages": 0,
            "truncated": False,
            "watermark": None,
            "evidence": "fixture",
            "dry_run": effective_dry_run,
            "written": 0,
            "would_create": 0,
            "would_update": 0,
            "created": 0,
            "updated": 0,
            "duplicates": 0,
            "skipped": 0,
            "preview_items": [],
        }

    try:
        op = _operation_for_capability(resource.capability_id, params.entity_kind)
    except CrmReadError as exc:
        return {
            "connection_id": connection_id,
            "provider": capability.provider,
            "entity_kind": params.entity_kind,
            "destination": params.destination,
            "status": "unavailable",
            "error": exc.code,
            "count": 0,
            "pages": 0,
            "truncated": False,
            "watermark": None,
            "evidence": "fixture",
            "dry_run": effective_dry_run,
            "written": 0,
            "would_create": 0,
            "would_update": 0,
            "created": 0,
            "updated": 0,
            "duplicates": 0,
            "skipped": 0,
            "preview_items": [],
        }

    collected: list[dict[str, Any]] = []
    cursor: str | None = None
    carry: str | None = None
    watermark: str | None = None
    evidence = "fixture"
    pages = 0
    truncated = False

    try:
        while len(collected) < params.max_items:
            page = await reader.read(
                op,
                tenant_id=context.tenant_id,
                actor_id=context.principal_id,
                connection_id=connection_id,
                since=params.watermark if pages == 0 else None,
                cursor=cursor,
                flt=params.filter,
                carry=carry,
                session=session,
            )
            pages += 1
            evidence = page.evidence
            remaining = params.max_items - len(collected)
            if len(page.items) > remaining:
                collected.extend(page.items[:remaining])
                truncated = True
                watermark = None
                break
            collected.extend(page.items)
            carry = page.seen
            if page.next_cursor is None:
                watermark = page.watermark
                break
            if len(collected) >= params.max_items:
                truncated = True
                watermark = None
                break
            cursor = page.next_cursor
    except (CrmReadError, Bitrix24Error) as exc:
        return {
            "connection_id": connection_id,
            "provider": capability.provider,
            "entity_kind": params.entity_kind,
            "destination": params.destination,
            "status": "unavailable",
            "error": _bounded_crm_error(exc),
            "count": len(collected),
            "pages": pages,
            "truncated": truncated or pages > 0,
            "watermark": None,
            "evidence": evidence,
            "dry_run": effective_dry_run,
            "written": 0,
            "would_create": 0,
            "would_update": 0,
            "created": 0,
            "updated": 0,
            "duplicates": 0,
            "skipped": 0,
            "preview_items": [],
        }

    if params.entity_kind == "contact" and params.destination == "contact_core":
        outcome = await _preview_or_import_contacts(
            session,
            tenant_id=context.tenant_id,
            connection_id=connection_id,
            items=collected,
            dedup_key=params.dedup_key,
            field_mapping=params.field_mapping,
            dry_run=effective_dry_run,
        )
    else:
        preview_items = [
            {
                "external_id": str(_normalized_item_map(item).get("ID") or ""),
                "action": "preview",
                "entity_kind": params.entity_kind,
            }
            for item in collected[:_MAX_PREVIEW_ITEMS]
        ]
        outcome = {
            "dry_run": effective_dry_run,
            "would_create": 0,
            "would_update": 0,
            "created": 0,
            "updated": 0,
            "written": 0,
            "duplicates": 0,
            "skipped": 0,
            "preview_items": preview_items,
        }

    return {
        "connection_id": connection_id,
        "provider": capability.provider,
        "entity_kind": params.entity_kind,
        "destination": params.destination,
        "status": "done",
        "count": len(collected),
        "pages": pages,
        "truncated": truncated,
        "watermark": watermark,
        "evidence": evidence,
        **outcome,
    }


async def read_crm(session, context, step, _inputs, resources) -> StepOutput:
    """Execute one bounded ``crm.read`` step across all admitted CRM connection bindings."""
    from app.services.task_run_worker import TaskStepUnavailable

    params = parse_step_parameters("crm.read", step.parameters)
    if not resources:
        raise TaskStepUnavailable("select_resource")

    effective_dry_run = bool(params.dry_run or getattr(context.plan, "dry_run", False))
    reader = _build_crm_reader(budget=RequestBudget())

    grouped_results: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    for resource in resources:
        entry = await _walk_crm_connection(
            session,
            context=context,
            resource=resource,
            params=params,
            reader=reader,
            effective_dry_run=effective_dry_run,
        )
        grouped_results.append(entry)
        coverage.append({k: v for k, v in entry.items() if k != "preview_items"})
        if entry["status"] == "unavailable" and step.on_failure != "continue_partial":
            raise TaskStepUnavailable(entry["error"], coverage=tuple(coverage))

    if all(entry["status"] == "unavailable" for entry in grouped_results):
        raise TaskStepUnavailable(grouped_results[0]["error"], coverage=tuple(coverage))

    evidence_set = {entry["evidence"] for entry in grouped_results if entry["status"] == "done"}
    overall_evidence = "live" if evidence_set == {"live"} else "fixture"
    total_count = sum(entry["count"] for entry in grouped_results)
    summary_ref = {
        "kind": "crm_summary",
        "entity_kind": params.entity_kind,
        "destination": params.destination,
        "dedup_key": params.dedup_key,
        "dry_run": effective_dry_run,
        "evidence": overall_evidence,
        "total_read": total_count,
        "would_create": sum(entry["would_create"] for entry in grouped_results),
        "would_update": sum(entry["would_update"] for entry in grouped_results),
        "created": sum(entry["created"] for entry in grouped_results),
        "updated": sum(entry["updated"] for entry in grouped_results),
        "written": sum(entry["written"] for entry in grouped_results),
        "duplicates": sum(entry["duplicates"] for entry in grouped_results),
        "skipped": sum(entry["skipped"] for entry in grouped_results),
        "connection_ids": [entry["connection_id"] for entry in grouped_results],
    }
    conn_refs = tuple({"kind": "crm_connection_result", **entry} for entry in grouped_results)
    return StepOutput(
        output=grouped_results,
        count=total_count,
        references=(summary_ref, *conn_refs),
        coverage=tuple(coverage),
    )


async def visible_crm_results(session, run, identity) -> dict[str, Any]:
    """Return CRM run summary and per-connection results filtered by live connection rights."""
    from app.services.task_execution_plans import _permits, admitted_selection

    if run.tenant_id != identity[0] or not _permits(identity, "source", ActionType.VIEW):
        return {"summary": None, "connections": []}

    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    allowed_connections: set[int] = set()
    for item in snapshot.get("resources", []):
        selection = admitted_selection(item["selection"])
        if selection.kind != ResourceKind.CRM:
            continue
        resolved = await resolve_task_resource(
            session,
            tenant_id=identity[0],
            actor_id=identity[1],
            capability_id=item["capability_id"],
            direction=Direction.READ,
            selection=selection,
        )
        if not isinstance(resolved, ResolutionIssue):
            allowed_connections.add(selection.resource_id)

    summary = None
    connections: list[dict[str, Any]] = []
    for refs in (run.result or {}).get("artifacts", {}).values():
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            kind = ref.get("kind")
            if kind == "crm_summary" and summary is None:
                summary = dict(ref)
            elif kind == "crm_connection_result" and ref.get("connection_id") in allowed_connections:
                connections.append(dict(ref))

    if not connections:
        summary = None
    elif summary is not None:
        summary["total_read"] = sum(int(c.get("count", 0)) for c in connections)
        summary["would_create"] = sum(int(c.get("would_create", 0)) for c in connections)
        summary["would_update"] = sum(int(c.get("would_update", 0)) for c in connections)
        summary["created"] = sum(int(c.get("created", 0)) for c in connections)
        summary["updated"] = sum(int(c.get("updated", 0)) for c in connections)
        summary["written"] = sum(int(c.get("written", 0)) for c in connections)
        summary["duplicates"] = sum(int(c.get("duplicates", 0)) for c in connections)
        summary["skipped"] = sum(int(c.get("skipped", 0)) for c in connections)
        summary["connection_ids"] = [c["connection_id"] for c in connections]
    return {"summary": summary, "connections": connections}
