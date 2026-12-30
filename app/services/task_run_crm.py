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
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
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
from app.services.crm.greetings import (
    ALLOWLISTED_CONTEXT_KEYS,
    DEFAULT_WORKSPACE_TIMEZONE,
    REMINDER_DAYS,
    build_allowlisted_greeting_context,
    default_template_greeting_generator,
    next_occurrence_date,
    resolve_workspace_today,
)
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
        if error.status_code == 401 or error.code in {
            "reauthorization_required",
            "invalid_credentials",
            "token_refresh_failed",
        }:
            return "reauthorization_required"
        if error.status_code == 403 or error.code in {"connection_denied", "connection_not_found", "access_denied"}:
            return "policy_revoked"
        if error.status_code == 429 or error.code == "rate_limited":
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

        # Provider sync cannot rewrite a contact deliberately created for the workspace.
        if matched_ident is not None:
            protected = await session.scalar(
                select(Contact.workspace_shared).where(
                    Contact.tenant_id == tenant_id, Contact.id == matched_ident.contact_id
                )
            )
            if protected:
                skipped += 1
                continue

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
                workspace_shared=False,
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


_READONLY_CRM_MODES = frozenset({"duplicates", "birthdays", "deals_digest"})
_DEAL_DIGEST_ALLOWED_SOURCES: Mapping[str, frozenset[str]] = {
    "stage_id": frozenset({"STAGE_ID", "STAGE_SEMANTIC_ID", "CATEGORY_ID"}),
    "currency_id": frozenset({"CURRENCY_ID"}),
    "date_modify": frozenset({"DATE_MODIFY", "DATE_CREATE"}),
    "closed": frozenset({"CLOSED"}),
}
_STAGE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_CURRENCY_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")


def _scenario_scope(context, step) -> Mapping[str, Any]:
    """Read the pinned scenario ``scope`` from run methodology (``methodology.scenarios[id]``)."""
    scenario_id = getattr(step, "scenario_id", None)
    methodology = getattr(context, "methodology", None)
    if scenario_id is None or not isinstance(methodology, Mapping):
        return {}
    scenarios = methodology.get("scenarios")
    container = scenarios if isinstance(scenarios, Mapping) else methodology
    entry = container.get(str(scenario_id))
    if entry is None:
        entry = container.get(scenario_id)
    scope = entry.get("scope") if isinstance(entry, Mapping) else None
    return scope if isinstance(scope, Mapping) else {}


def _is_readonly_crm_scope(scope: Mapping[str, Any]) -> bool:
    raw_mode = str(scope.get("crm_mode") or "").strip().lower()
    if raw_mode in _READONLY_CRM_MODES:
        return True
    crm_cfg = scope.get("crm")
    return isinstance(crm_cfg, Mapping) and str(crm_cfg.get("destination") or "").strip().lower() == "preview"


def _resolve_crm_mode(params: CrmReadParameters, scope: Mapping[str, Any]) -> str:
    """Resolve the CRM run mode, prioritizing read-only R2 scenario modes over contact_core writes."""
    raw_mode = str(scope.get("crm_mode") or "").strip().lower()
    if raw_mode in {"duplicates", "birthdays"} and params.entity_kind == "contact":
        return raw_mode
    if raw_mode == "deals_digest" and params.entity_kind == "deal":
        return raw_mode
    if params.entity_kind == "contact" and params.destination == "contact_core" and not _is_readonly_crm_scope(scope):
        return "contact_core"
    if params.entity_kind == "deal":
        return "deals_digest"
    if params.entity_kind == "contact" and params.dedup_key in {"email", "phone"}:
        return "duplicates"
    return "preview"


def _preview_duplicate_contacts(
    items: list[dict[str, Any]],
    *,
    dedup_key: str,
    field_mapping: Mapping[str, str],
) -> dict[str, Any]:
    """Find intra-connection duplicate contact candidates via blind indexes with zero plaintext PII."""
    duplicates = 0
    skipped = 0
    preview_items: list[dict[str, Any]] = []
    first_seen_by_key: dict[str, str] = {}
    duplicate_group_keys: set[str] = set()

    for raw in items:
        ext_id, _display_name, emails, phones, _bday, _bday_year, mapped_fields = _extract_contact_fields(
            raw, field_mapping
        )
        if not ext_id:
            skipped += 1
            continue
        keys: list[str] = []
        if dedup_key == "email":
            for val in emails:
                try:
                    keys.append(identity_index("email", val))
                except (PIIError, ValueError):
                    continue
        elif dedup_key == "phone":
            for val in phones:
                try:
                    keys.append(identity_index("phone", val))
                except (PIIError, ValueError):
                    continue
        else:
            try:
                keys.append(identity_values("bitrix24_contact", ext_id)["blind_index"])
            except (PIIError, ValueError):
                skipped += 1
                continue

        matched_anchor: str | None = None
        matched_key: str | None = None
        for bidx in keys:
            if bidx in first_seen_by_key:
                matched_anchor = first_seen_by_key[bidx]
                matched_key = bidx
                break
        if matched_anchor is not None and matched_key is not None:
            duplicates += 1
            duplicate_group_keys.add(matched_key)
            if len(preview_items) < _MAX_PREVIEW_ITEMS:
                preview_items.append(
                    {
                        "external_id": ext_id,
                        "duplicate_of_external_id": matched_anchor,
                        "action": "duplicate_candidate",
                        "dedup_key": dedup_key,
                        "mapped_fields": list(mapped_fields),
                    }
                )
        for bidx in keys:
            first_seen_by_key.setdefault(bidx, ext_id)

    return {
        "crm_mode": "duplicates",
        "dry_run": True,
        "would_create": 0,
        "would_update": 0,
        "created": 0,
        "updated": 0,
        "written": 0,
        "duplicates": duplicates,
        "duplicate_groups": len(duplicate_group_keys),
        "upcoming_birthdays": 0,
        "reminder_matches": 0,
        "greeting_drafts": 0,
        "stale_deals": 0,
        "skipped": skipped,
        "preview_items": preview_items,
    }


def _preview_upcoming_birthdays(
    items: list[dict[str, Any]],
    *,
    field_mapping: Mapping[str, str],
    greetings_cfg: Mapping[str, Any],
    reference_date: Any = None,
) -> dict[str, Any]:
    """Identify upcoming birthdays using P14-T04 schedule rules (7/3/1 days) with zero plaintext PII."""
    raw_reminders = greetings_cfg.get("reminder_days")
    if isinstance(raw_reminders, list) and all(isinstance(d, int) and 0 <= d <= 31 for d in raw_reminders):
        reminder_days = tuple(raw_reminders)
    else:
        reminder_days = REMINDER_DAYS
    raw_lookahead = greetings_cfg.get("lookahead_days")
    lookahead_days = (
        max(0, min(int(raw_lookahead), 31))
        if isinstance(raw_lookahead, int) and not isinstance(raw_lookahead, bool)
        else max(reminder_days, default=7)
    )
    tz_name = str(greetings_cfg.get("timezone") or DEFAULT_WORKSPACE_TIMEZONE)
    normalized_ref = (
        reference_date.replace(tzinfo=timezone.utc)
        if isinstance(reference_date, datetime) and reference_date.tzinfo is None
        else reference_date
    )
    today = resolve_workspace_today(normalized_ref, tz_name=tz_name)
    approval_capability = str(greetings_cfg.get("approval_capability") or "crm.greeting_send.v1")
    tone = str(greetings_cfg.get("tone") or "warm_professional").strip()[:40] or "warm_professional"
    raw_allowed_keys = greetings_cfg.get("allowlisted_context_keys")
    if isinstance(raw_allowed_keys, list) and all(isinstance(k, str) for k in raw_allowed_keys):
        allowed_ctx_keys = ALLOWLISTED_CONTEXT_KEYS.intersection(raw_allowed_keys) or ALLOWLISTED_CONTEXT_KEYS
    else:
        allowed_ctx_keys = ALLOWLISTED_CONTEXT_KEYS

    upcoming_birthdays = 0
    reminder_matches = 0
    greeting_drafts = 0
    skipped = 0
    preview_items: list[dict[str, Any]] = []

    for raw in items:
        ext_id, _display_name, _emails, _phones, bday, bday_year, mapped_fields = _extract_contact_fields(
            raw, field_mapping
        )
        if not ext_id:
            skipped += 1
            continue
        if not bday:
            continue
        next_date, days_until, _years_turning = next_occurrence_date(bday, today=today)
        if next_date is None or days_until is None or days_until > lookahead_days:
            continue
        upcoming_birthdays += 1
        reminder_day = days_until if (days_until in reminder_days or days_until == 0) else None
        if reminder_day is not None:
            reminder_matches += 1
        # Reuse P14-T04 allowlisted context & GreetingDraftOutput with a neutral placeholder
        # so real contact names/birthdays never enter run artifacts in plaintext.
        greeting_ctx = build_allowlisted_greeting_context(
            display_name="Уважаемый партнёр",
            event_type="birthday",
            tone=tone,
        )
        filtered_ctx = {k: v for k, v in greeting_ctx.items() if k in allowed_ctx_keys}
        draft_output = default_template_greeting_generator(filtered_ctx)
        greeting_drafts += 1
        if len(preview_items) < _MAX_PREVIEW_ITEMS:
            preview_items.append(
                {
                    "external_id": ext_id,
                    "action": "upcoming_birthday",
                    "event_type": "birthday",
                    "days_until": days_until,
                    "reminder_day": reminder_day,
                    "has_year": bday_year,
                    "draft_subject": draft_output.subject,
                    "draft_text": draft_output.draft_text,
                    "draft_tone": draft_output.tone,
                    "draft_context_keys": sorted(filtered_ctx.keys()),
                    "draft_placeholder_pii_redacted": True,
                    "approval_capability": approval_capability,
                    "send_enabled": False,
                    "mapped_fields": list(mapped_fields),
                }
            )

    return {
        "crm_mode": "birthdays",
        "dry_run": True,
        "would_create": 0,
        "would_update": 0,
        "created": 0,
        "updated": 0,
        "written": 0,
        "duplicates": 0,
        "duplicate_groups": 0,
        "upcoming_birthdays": upcoming_birthdays,
        "reminder_matches": reminder_matches,
        "greeting_drafts": greeting_drafts,
        "stale_deals": 0,
        "skipped": skipped,
        "approval_capability": approval_capability,
        "send_enabled": False,
        "preview_items": preview_items,
    }


def _parse_deal_timestamp(raw_value: Any) -> datetime | None:
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    text = raw_value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _preview_deals_digest(
    items: list[dict[str, Any]],
    *,
    field_mapping: Mapping[str, str],
    digest_cfg: Mapping[str, Any],
    reference_date: Any = None,
) -> dict[str, Any]:
    """Summarize deals per connection by stage and staleness without leaking raw deal title text."""
    raw_stale = digest_cfg.get("stale_days", 7)
    stale_days = (
        max(1, min(int(raw_stale), 365)) if isinstance(raw_stale, int) and not isinstance(raw_stale, bool) else 7
    )
    if isinstance(reference_date, datetime):
        ref_dt = reference_date if reference_date.tzinfo is not None else reference_date.replace(tzinfo=timezone.utc)
    else:
        ref_dt = datetime.now(timezone.utc)
    stale_cutoff = ref_dt - timedelta(days=stale_days)

    src_map = {str(dst).strip().lower(): str(src).strip().upper() for dst, src in field_mapping.items()}

    def _safe_deal_source(canonical: str, default: str) -> str:
        candidate = src_map.get(canonical)
        if candidate and candidate in _DEAL_DIGEST_ALLOWED_SOURCES[canonical]:
            return candidate
        return default

    stage_key = _safe_deal_source("stage_id", "STAGE_ID")
    currency_key = _safe_deal_source("currency_id", "CURRENCY_ID")
    modify_key = _safe_deal_source("date_modify", "DATE_MODIFY")
    closed_key = _safe_deal_source("closed", "CLOSED")
    mapped_field_names = sorted(k for k in src_map if k in _DEAL_DIGEST_ALLOWED_SOURCES) or [
        "stage_id",
        "currency_id",
        "date_modify",
    ]

    stage_counts: dict[str, int] = {}
    stale_deals = 0
    skipped = 0
    preview_items: list[dict[str, Any]] = []

    for raw in items:
        upper = _normalized_item_map(raw)
        raw_id = upper.get("ID")
        ext_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None
        if not ext_id:
            skipped += 1
            continue
        raw_stage = str(upper.get(stage_key) or "").strip()[:64]
        stage_id = raw_stage if (raw_stage and _STAGE_CODE_RE.match(raw_stage)) else "UNKNOWN"
        raw_currency = str(upper.get(currency_key) or "").strip()[:16]
        currency_id = raw_currency if (raw_currency and _CURRENCY_CODE_RE.match(raw_currency)) else None
        raw_closed = upper.get(closed_key)
        stage_tail = stage_id.split(":")[-1].strip().upper()
        is_closed = str(raw_closed).strip().upper() in {"Y", "1", "TRUE", "YES"} or stage_tail in {
            "WON",
            "LOSE",
            "APOLOGY",
        }
        modified_at = _parse_deal_timestamp(upper.get(modify_key))
        is_stale = (not is_closed) and (modified_at is not None and modified_at <= stale_cutoff)
        stage_counts[stage_id] = stage_counts.get(stage_id, 0) + 1
        if is_stale:
            stale_deals += 1
        action = "closed_deal" if is_closed else ("stale_deal" if is_stale else "active_deal")
        if len(preview_items) < _MAX_PREVIEW_ITEMS:
            preview_items.append(
                {
                    "external_id": ext_id,
                    "action": action,
                    "stage_id": stage_id,
                    "currency_id": currency_id,
                    "stale": is_stale,
                    "is_closed": is_closed,
                    "mapped_fields": mapped_field_names,
                }
            )

    return {
        "crm_mode": "deals_digest",
        "dry_run": True,
        "would_create": 0,
        "would_update": 0,
        "created": 0,
        "updated": 0,
        "written": 0,
        "duplicates": 0,
        "duplicate_groups": 0,
        "upcoming_birthdays": 0,
        "reminder_matches": 0,
        "greeting_drafts": 0,
        "stale_deals": stale_deals,
        "stage_counts": stage_counts,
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
    crm_mode: str = "preview",
    scope: Mapping[str, Any] | None = None,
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
            "crm_mode": crm_mode,
            "duplicates": 0,
            "duplicate_groups": 0,
            "upcoming_birthdays": 0,
            "reminder_matches": 0,
            "greeting_drafts": 0,
            "stale_deals": 0,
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
            "crm_mode": crm_mode,
            "duplicates": 0,
            "duplicate_groups": 0,
            "upcoming_birthdays": 0,
            "reminder_matches": 0,
            "greeting_drafts": 0,
            "stale_deals": 0,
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

    # Overlapping pages can repeat an ID. Keep identity local to one portal
    # and count even duplicate rows against the caller's scan bound.
    seen_ids: set[str] = set()
    remaining = params.max_items
    try:
        while remaining:
            page = await reader.read(
                op,
                tenant_id=context.tenant_id,
                actor_id=context.principal_id,
                connection_id=connection_id,
                since=params.watermark,
                cursor=cursor,
                flt=params.filter,
                carry=carry,
                session=session,
            )
            pages += 1
            evidence = page.evidence
            rows = page.items[:remaining]
            remaining -= len(rows)
            for item in rows:
                external_id = str(_normalized_item_map(item).get("ID") or "").strip()
                if external_id:
                    if external_id in seen_ids:
                        continue
                    seen_ids.add(external_id)
                collected.append(item)
            if len(rows) < len(page.items):
                truncated = True
                break
            carry = page.seen
            if page.next_cursor is None:
                watermark = page.watermark
                break
            if not remaining or not rows or int(page.next_cursor) <= int(cursor or 0):
                truncated = True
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
            "crm_mode": crm_mode,
            "duplicates": 0,
            "duplicate_groups": 0,
            "upcoming_birthdays": 0,
            "reminder_matches": 0,
            "greeting_drafts": 0,
            "stale_deals": 0,
            "skipped": 0,
            "preview_items": [],
        }

    scope_map = scope if isinstance(scope, Mapping) else {}
    reference_date = getattr(context, "effective_at", None)
    if crm_mode == "contact_core" and params.entity_kind == "contact" and params.destination == "contact_core":
        outcome = await _preview_or_import_contacts(
            session,
            tenant_id=context.tenant_id,
            connection_id=connection_id,
            items=collected,
            dedup_key=params.dedup_key,
            field_mapping=params.field_mapping,
            dry_run=effective_dry_run,
        )
        outcome.setdefault("crm_mode", "contact_core")
        outcome.setdefault("duplicate_groups", 0)
        outcome.setdefault("upcoming_birthdays", 0)
        outcome.setdefault("reminder_matches", 0)
        outcome.setdefault("greeting_drafts", 0)
        outcome.setdefault("stale_deals", 0)
    elif crm_mode == "duplicates":
        outcome = _preview_duplicate_contacts(
            collected,
            dedup_key=params.dedup_key,
            field_mapping=params.field_mapping,
        )
    elif crm_mode == "birthdays":
        greetings_cfg = scope_map.get("greetings") if isinstance(scope_map.get("greetings"), Mapping) else {}
        outcome = _preview_upcoming_birthdays(
            collected,
            field_mapping=params.field_mapping,
            greetings_cfg=greetings_cfg,
            reference_date=reference_date,
        )
    elif crm_mode == "deals_digest":
        digest_cfg = scope_map.get("digest") if isinstance(scope_map.get("digest"), Mapping) else {}
        outcome = _preview_deals_digest(
            collected,
            field_mapping=params.field_mapping,
            digest_cfg=digest_cfg,
            reference_date=reference_date,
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
            "crm_mode": crm_mode,
            "dry_run": effective_dry_run,
            "would_create": 0,
            "would_update": 0,
            "created": 0,
            "updated": 0,
            "written": 0,
            "duplicates": 0,
            "duplicate_groups": 0,
            "upcoming_birthdays": 0,
            "reminder_matches": 0,
            "greeting_drafts": 0,
            "stale_deals": 0,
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

    scope = _scenario_scope(context, step)
    crm_mode = _resolve_crm_mode(params, scope)
    effective_dry_run = bool(
        params.dry_run
        or getattr(context.plan, "dry_run", False)
        or params.destination == "preview"
        or crm_mode in _READONLY_CRM_MODES
        or _is_readonly_crm_scope(scope)
    )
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
            crm_mode=crm_mode,
            scope=scope,
        )
        grouped_results.append(entry)
        coverage.append({k: v for k, v in entry.items() if k != "preview_items"})
        if entry["status"] == "unavailable":
            denied = entry["error"] in {"reauthorization_required", "policy_revoked", "crm_read_not_released"}
            if denied or step.on_failure != "continue_partial":
                raise TaskStepUnavailable(entry["error"], coverage=tuple(coverage), authorization=denied)

    if all(entry["status"] == "unavailable" for entry in grouped_results):
        raise TaskStepUnavailable(grouped_results[0]["error"], coverage=tuple(coverage))

    evidence_set = {entry["evidence"] for entry in grouped_results if entry["status"] == "done"}
    overall_evidence = "live" if evidence_set == {"live"} else "fixture"
    total_count = sum(entry["count"] for entry in grouped_results)
    summary_ref = {
        "kind": "crm_summary",
        "crm_mode": crm_mode,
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
        "duplicate_groups": sum(entry.get("duplicate_groups", 0) for entry in grouped_results),
        "upcoming_birthdays": sum(entry.get("upcoming_birthdays", 0) for entry in grouped_results),
        "reminder_matches": sum(entry.get("reminder_matches", 0) for entry in grouped_results),
        "greeting_drafts": sum(entry.get("greeting_drafts", 0) for entry in grouped_results),
        "stale_deals": sum(entry.get("stale_deals", 0) for entry in grouped_results),
        "skipped": sum(entry["skipped"] for entry in grouped_results),
        "connection_ids": [entry["connection_id"] for entry in grouped_results],
    }
    conn_refs = tuple({"kind": "crm_connection_result", **entry} for entry in grouped_results)
    return StepOutput(
        output=grouped_results,
        count=total_count,
        references=(summary_ref, *conn_refs),
        coverage=tuple(coverage),
        truncated=any(entry["truncated"] for entry in grouped_results),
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
        summary["duplicate_groups"] = sum(int(c.get("duplicate_groups", 0)) for c in connections)
        summary["upcoming_birthdays"] = sum(int(c.get("upcoming_birthdays", 0)) for c in connections)
        summary["reminder_matches"] = sum(int(c.get("reminder_matches", 0)) for c in connections)
        summary["greeting_drafts"] = sum(int(c.get("greeting_drafts", 0)) for c in connections)
        summary["stale_deals"] = sum(int(c.get("stale_deals", 0)) for c in connections)
        summary["skipped"] = sum(int(c.get("skipped", 0)) for c in connections)
        summary["connection_ids"] = [c["connection_id"] for c in connections]
    return {"summary": summary, "connections": connections}
