#!/usr/bin/env python3
"""Reviewed source of the plpgsql guard objects carried only by migration history.

`Base.metadata.create_all` creates tables, columns and constraints, but no
trigger function or trigger: the immutable-receipt, personal-billing and
task-binding guards live exclusively in migrations 0093-0109. A schema built
from the metadata therefore accepts rows the migrated schema refuses — the
personal billing acceptance suite failed seven cases against such a schema
until it was repaired by hand. This module keeps the final, post-migration
state of those objects so the test-schema build path can reproduce them.

Rules this module follows:

* One entry per behaviour-stable object. Later migrations that only replace a
  function body (0102, 0103, 0107) are already folded into the single entry,
  not stacked on top of the earlier text.
* Function bodies carry no schema literal: ``{s}`` is substituted with the
  target schema, so a trigger never executes a function of another schema.
* Trigger definitions follow the migrations' shape; ``CREATE TRIGGER`` has no
  ``IF NOT EXISTS``, so applying drops the trigger first (see
  :func:`apply_schema_guards`).
* The entries are deliberately not imported from the migration modules: those
  import Alembic and application settings at module scope, and their bodies
  build f-strings for one schema at import time.

`tests/tooling/test_p11_t24_schema_guards.py` re-reads the migrations with AST
and fails when a guard object exists in only one of the two sources.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

# Every ``{s}`` is the target schema, quoted once at render time. It appears
# only in table references: NEW/OLD rows and keywords are never qualified.
GUARD_FUNCTIONS: dict[str, str] = {
    "fence_vk_search_epoch": """BEGIN
    -- The ID fences a row incarnation; it is not a provider attestation.
    IF NEW.platform = 'vk' AND NEW.kind = 'user_token' AND NEW.is_active
        AND jsonb_typeof(NEW.meta::jsonb) = 'object'
        AND NOT (NEW.meta::jsonb ?| ARRAY['refresh_attempt', 'refresh_failed_at']) THEN
        NEW.vk_search_epoch := pg_catalog.gen_random_uuid();
    ELSE
        NEW.vk_search_epoch := NULL;
    END IF;
    RETURN NEW;
END;""",
    "guard_vk_search_consent": """BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.withdrawn_at IS NOT NULL OR NEW.withdrawn_at IS NULL
            OR (to_jsonb(NEW) - 'withdrawn_at') IS DISTINCT FROM (to_jsonb(OLD) - 'withdrawn_at') THEN
            RAISE EXCEPTION 'VK search decision only supports one-way withdrawal' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.withdrawn_at IS NOT NULL THEN
        RAISE EXCEPTION 'New VK search decision must not be withdrawn' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM {s}.task_bindings b
        JOIN {s}.sources src ON src.tenant_id = b.tenant_id AND src.id = b.source_id
        JOIN {s}.platforms p ON p.id = src.platform_id
        WHERE b.tenant_id = NEW.tenant_id AND b.task_id = NEW.task_id AND b.revision = NEW.revision
          AND b.name = NEW.binding_name AND b.kind = 'social_source' AND src.id = NEW.source_id
          AND src.lane_private AND src.source_type = 'SEARCH' AND p.platform_type = 'vk' AND p.is_active IS TRUE
        FOR SHARE OF b, src, p;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'VK search decision binding does not match' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM {s}.user_credentials c
        WHERE c.id = NEW.credential_id AND c.user_id = NEW.principal_id
          AND c.is_active AND c.platform = 'vk' AND c.kind = 'user_token'
          AND c.vk_search_epoch = NEW.credential_epoch
        FOR SHARE OF c;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'VK search decision credential epoch does not match' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;""",
    "seal_vk_custody": """BEGIN
    -- Extra hard stop for the dormant revision. The test environment is
    -- not authority: require the owner-only sealed decision as well.
    IF TG_TABLE_SCHEMA <> 't12_drill' OR pg_catalog.inet_server_addr() IS NOT NULL
        OR pg_catalog.current_setting('listen_addresses') <> '' THEN
        RAISE EXCEPTION 'custody inactive' USING ERRCODE = '23514';
    END IF;
    IF TG_OP NOT IN ('INSERT', 'UPDATE') OR current_user IS DISTINCT FROM
        pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_catalog.pg_class WHERE oid = TG_RELID)) THEN
        RAISE EXCEPTION 'sealed custody record' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.challenge IS NOT NULL OR NEW.consumed_at IS NOT NULL OR NEW.consumed_xid IS NOT NULL THEN
            RAISE EXCEPTION 'invalid initial custody' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.consumed_at IS NOT NULL OR NEW.challenge IS NULL
        OR (to_jsonb(NEW) - 'challenge') IS DISTINCT FROM (to_jsonb(OLD) - 'challenge')
        OR pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(NEW.challenge, 'UTF8')), 'hex') <> OLD.seal THEN
        RAISE EXCEPTION 'unreviewed custody movement' USING ERRCODE = '23514';
    END IF;
    IF NEW.reverse AND NOT EXISTS (
        SELECT FROM {s}.vk_custody_receipts r WHERE r.decision_id = NEW.decision_id AND NOT r.reverse
        AND r.consumed_at IS NOT NULL AND r.source_id = NEW.source_id AND r.evidence = NEW.evidence
        AND r.first_due = NEW.first_due AND r.consent_version = NEW.consent_version
        AND r.original_schedule = NEW.original_schedule
        AND r.task_id = NEW.task_id AND r.tenant_id = NEW.tenant_id
    ) THEN
        RAISE EXCEPTION 'missing first tenure' USING ERRCODE = '23514';
    END IF;
    NEW.challenge := NULL;
    NEW.consumed_at := pg_catalog.clock_timestamp();
    NEW.consumed_xid := pg_catalog.pg_current_xact_id()::text;
    RETURN NEW;
END;""",
    "apply_vk_custody": """BEGIN
    PERFORM 1 FROM {s}.vk_search_consents c
        JOIN {s}.user_credentials u ON u.id = c.credential_id AND u.user_id = c.principal_id
        JOIN {s}.task_triggers t ON t.tenant_id = c.tenant_id AND t.task_id = c.task_id AND t.revision = c.revision
        JOIN {s}.agent_tasks a ON a.tenant_id = c.tenant_id AND a.id = NEW.original_schedule
        JOIN {s}.legacy_task_ids l ON l.tenant_id = c.tenant_id AND l.task_id = c.task_id
            AND l.legacy_namespace = 'agent' AND l.legacy_id = a.id AND l.resolution = 'mapped'
        WHERE c.decision_id = NEW.decision_id AND c.evidence_sha256 = NEW.evidence
        AND c.tenant_id = NEW.tenant_id AND c.task_id = NEW.task_id AND c.source_id = NEW.source_id
        AND c.principal_id = NEW.operator_id AND c.reviewer_id = NEW.reviewer_id
        AND c.withdrawn_at IS NULL AND c.xmin::text = NEW.consent_version
        AND u.is_active AND u.vk_search_epoch = c.credential_epoch
        AND c.decided_at <= NEW.consumed_at AND NEW.consumed_at < c.expires_at AND NEW.consumed_at < NEW.cursor_at
        AND NOT t.enabled AND t.next_due_at IS NULL AND NOT a.is_active AND a.next_run_at IS NULL
        FOR SHARE OF c, u, t, a, l NOWAIT;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inactive custody proof' USING ERRCODE = '23514';
    END IF;
    UPDATE {s}.sources SET owner_task_id = CASE WHEN NEW.reverse THEN NEW.original_schedule END,
        owner_card_id = CASE WHEN NOT NEW.reverse THEN NEW.task_id END
        WHERE tenant_id = NEW.tenant_id AND id = NEW.source_id AND lane_private AND NOT is_active
          AND source_type = 'SEARCH' AND owner_user_id IS NULL
          AND ((NOT NEW.reverse AND owner_task_id = NEW.original_schedule AND owner_card_id IS NULL)
            OR (NEW.reverse AND owner_card_id = NEW.task_id AND owner_task_id IS NULL));
    IF NOT FOUND THEN
        RAISE EXCEPTION 'custody pair drift' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;""",
    "preserve_source_lane": """BEGIN
    IF TG_OP = 'UPDATE' AND OLD.lane_private THEN
        IF (NEW.owner_task_id IS NOT NULL AND NEW.owner_task_id IS DISTINCT FROM OLD.owner_task_id)
            OR (NEW.owner_card_id IS NOT NULL AND NEW.owner_card_id IS DISTINCT FROM OLD.owner_card_id) THEN
            -- A normal reassignment is still forbidden, even to the former holder.
            -- Only the nested, exact-pair change consumed in this transaction can pass.
            IF pg_catalog.pg_trigger_depth() <> 2 OR OLD.is_active OR NEW.is_active
                OR OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.id IS DISTINCT FROM NEW.id THEN
                RAISE EXCEPTION 'source lane cannot be reassigned' USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM {s}.vk_custody_receipts r
            WHERE r.tenant_id = OLD.tenant_id AND r.source_id = OLD.id
              AND r.consumed_xid = pg_catalog.pg_current_xact_id()::text
              AND current_user = pg_catalog.pg_get_userbyid(
                  (SELECT relowner FROM pg_catalog.pg_class WHERE oid = r.tableoid))
              AND ((NOT r.reverse AND OLD.owner_task_id = r.original_schedule AND OLD.owner_card_id IS NULL
                   AND NEW.owner_card_id = r.task_id AND NEW.owner_task_id IS NULL)
                OR (r.reverse AND OLD.owner_card_id = r.task_id AND OLD.owner_task_id IS NULL
                   AND NEW.owner_task_id = r.original_schedule AND NEW.owner_card_id IS NULL));
            IF NOT FOUND THEN
                RAISE EXCEPTION 'source lane cannot be reassigned' USING ERRCODE = '23514';
            END IF;
        END IF;
        NEW.lane_private := TRUE;
    END IF;
    IF NEW.owner_card_id IS NOT NULL OR NEW.owner_task_id IS NOT NULL THEN
        NEW.lane_private := TRUE;
    END IF;
    IF NEW.lane_private AND NEW.owner_task_id IS NULL THEN
        NEW.is_active := FALSE;
    END IF;
    RETURN NEW;
END;""",
    "fence_maintenance_schedule": """BEGIN
            IF TG_TABLE_NAME = 'agent_tasks' THEN
                IF EXISTS (SELECT FROM {s}.maintenance_schedules WHERE legacy_id = OLD.id)
                    AND EXISTS (SELECT FROM {s}.tenants WHERE id = OLD.tenant_id) THEN
                    RAISE EXCEPTION 'maintenance owns this schedule' USING ERRCODE = '23514';
                END IF;
                IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            ELSIF NEW.agent_task_id IS NOT NULL AND NEW.status IN ('pending', 'running') THEN
                IF EXISTS (SELECT FROM {s}.maintenance_schedules WHERE legacy_id = NEW.agent_task_id) THEN
                    RAISE EXCEPTION 'maintenance owns this schedule' USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;""",
    # 0154 - metadata bootstrap must retain the accepted immutable tariff history.
    "service_plan_policy_immutable": (
        " BEGIN RAISE EXCEPTION 'Service plan policy versions are immutable; insert a new version'; END "
    ),
    # P21-T11 - monotonic personal credential/configuration freshness.
    "guard_llm_credential_version": (
        " BEGIN IF TG_OP = 'INSERT' THEN IF NEW.credential_version <> 1 THEN "
        "RAISE EXCEPTION 'Credential version must start at one'; END IF; RETURN NEW; END IF; "
        "IF NEW.credential_version IS DISTINCT FROM OLD.credential_version THEN "
        "IF pg_trigger_depth() = 2 AND NEW.credential_version = OLD.credential_version + 1 THEN "
        "RETURN NEW; END IF; RAISE EXCEPTION 'Credential version is database managed'; END IF; "
        "IF ROW(NEW.encrypted_api_key, NEW.base_url, NEW.auth_header, NEW.api_format, NEW.is_active, NEW.owner_user_id) "
        "IS DISTINCT FROM "
        "ROW(OLD.encrypted_api_key, OLD.base_url, OLD.auth_header, OLD.api_format, OLD.is_active, OLD.owner_user_id) "
        "THEN NEW.credential_version := OLD.credential_version + 1; END IF; RETURN NEW; END; "
    ),
    "invalidate_llm_endpoint_version": (
        " BEGIN IF ROW(NEW.custom_endpoint_path, NEW.model_id, NEW.is_active) "
        "IS DISTINCT FROM ROW(OLD.custom_endpoint_path, OLD.model_id, OLD.is_active) THEN "
        "UPDATE {s}.llm_providers SET credential_version = credential_version + 1 "
        "WHERE id = NEW.provider_id AND owner_user_id = NEW.owner_user_id; END IF; RETURN NEW; END; "
    ),
    # 0122 - reproduce the existing immutable document contract on fresh schemas.
    # 0142 extends it: the change description joins the immutable set, and an
    # authorship change is refused except the FK-driven erasure of a deleted user.
    "guard_document_revision_content": (
        " BEGIN IF ROW(NEW.id, NEW.tenant_id, NEW.document_id, NEW.version, NEW.body_text, "
        "NEW.content_hash, NEW.author, NEW.created_at, NEW.unsupported_terms_note, NEW.change_description) "
        "IS DISTINCT FROM ROW(OLD.id, OLD.tenant_id, OLD.document_id, OLD.version, OLD.body_text, "
        "OLD.content_hash, OLD.author, OLD.created_at, OLD.unsupported_terms_note, OLD.change_description) "
        "OR (NEW.author_user_id IS DISTINCT FROM OLD.author_user_id AND NOT ("
        "NEW.author_user_id IS NULL AND OLD.author_user_id IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM {s}.users WHERE id = OLD.author_user_id))) "
        "THEN RAISE EXCEPTION 'Document revision content is immutable; append a revision' "
        "USING ERRCODE = '23514'; END IF; RETURN NEW; END; "
    ),
    # 0124 - immutable metadata observations, with connection-lifecycle deletion.
    "guard_file_observation": (
        " BEGIN RAISE EXCEPTION 'File metadata observations are immutable' USING ERRCODE = '23514'; END; "
    ),
    # 0130 - the database-side PII marker covers ORM, bulk, SQL and byte-identical rewrites.
    "bump_contact_pii_marker": (
        " BEGIN IF TG_OP = 'INSERT' THEN NEW.pii_updated_at := 1; "
        "ELSE NEW.pii_updated_at := OLD.pii_updated_at + 1; END IF; RETURN NEW; END; "
    ),
    # 0142 - a deleted contact must not leave documents pointing at a dead row.
    "detach_document_contact": (
        " BEGIN UPDATE {s}.knowledge_documents SET contact_id = NULL "
        "WHERE tenant_id = OLD.tenant_id AND contact_id = OLD.id; RETURN OLD; END; "
    ),
    "detach_document_case_evidence": (
        " BEGIN UPDATE {s}.knowledge_documents SET case_evidence_id = NULL "
        "WHERE tenant_id = OLD.tenant_id AND case_evidence_id = OLD.id; RETURN OLD; END; "
    ),
    # 0142 - every revision insert advances the pointer, never rewinds it, and
    # serializes concurrent inserts on the owning document row.
    "set_document_current_revision": (
        " DECLARE prior_id integer; prior_version integer; BEGIN "
        "SELECT d.current_revision_id INTO prior_id FROM {s}.knowledge_documents d "
        "WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.document_id FOR UPDATE; "
        "IF prior_id IS NOT NULL THEN SELECT r.version INTO prior_version FROM {s}.document_revisions r "
        "WHERE r.tenant_id = NEW.tenant_id AND r.document_id = NEW.document_id AND r.id = prior_id; END IF; "
        "IF prior_id IS NULL OR NEW.version > prior_version THEN "
        "UPDATE {s}.knowledge_documents SET current_revision_id = NEW.id "
        "WHERE tenant_id = NEW.tenant_id AND id = NEW.document_id; END IF; RETURN NEW; END; "
    ),
    # 0093 - dispatch receipts are immutable evidence.
    "reject_llm_receipt_mutation": " BEGIN RAISE EXCEPTION 'Dispatch receipts are immutable' USING ERRCODE = '55000'; END; ",
    # 0119 - workspace offboarding journal is permanently immutable.
    "guard_workspace_offboarding_mutation": (
        " BEGIN RAISE EXCEPTION 'Workspace offboarding evidence is immutable' USING ERRCODE = '55000'; END; "
    ),
    # 0094 - outcome evidence is immutable, and every row must bind to a receipt.
    "reject_llm_outcome_mutation": " BEGIN RAISE EXCEPTION 'Outcome evidence is immutable' USING ERRCODE = '55000'; END; ",
    "check_llm_outcome_receipt": (
        " DECLARE receipt RECORD; BEGIN "
        "SELECT tenant_id, pricing_policy_version, prepared_at, input_cost_per_1k, output_cost_per_1k, "
        "cache_read_cost_per_1m, cache_write_5m_cost_per_1m, cache_write_1h_cost_per_1m, pricing_token_unit "
        "INTO receipt FROM {s}.llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; "
        "IF NOT FOUND OR receipt.tenant_id IS DISTINCT FROM NEW.tenant_id "
        "OR receipt.pricing_policy_version IS DISTINCT FROM NEW.pricing_policy_version "
        "OR NEW.observed_at < receipt.prepared_at THEN "
        "RAISE EXCEPTION 'Outcome receipt binding differs' USING ERRCODE = '23503'; END IF; "
        "IF NEW.price_source = 'receipt_tariff' AND NEW.cost_certainty = 'free' AND ("
        "(receipt.pricing_policy_version = 'provider-price-v1' AND "
        "(receipt.input_cost_per_1k IS DISTINCT FROM 0 OR receipt.output_cost_per_1k IS DISTINCT FROM 0)) OR "
        "(receipt.pricing_policy_version = 'cache-tariff-v2' AND ("
        "receipt.input_cost_per_1k IS DISTINCT FROM 0 OR receipt.output_cost_per_1k IS DISTINCT FROM 0 OR "
        "receipt.cache_read_cost_per_1m IS DISTINCT FROM 0 OR receipt.cache_write_5m_cost_per_1m IS DISTINCT FROM 0 OR "
        "receipt.cache_write_1h_cost_per_1m IS DISTINCT FROM 0))) THEN "
        "RAISE EXCEPTION 'Outcome free tariff differs' USING ERRCODE = '23514'; END IF; "
        "IF NEW.provider_price_state = 'resolved' AND "
        "(NEW.provider_cost_raw::numeric IS DISTINCT FROM NEW.cost_usd "
        "OR (NEW.cost_certainty = 'free') IS DISTINCT FROM (NEW.cost_usd = 0)) THEN "
        "RAISE EXCEPTION 'Outcome provider amount differs' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    # 0095 - budget reservations are immutable and bind to their receipt tariff.
    "reject_llm_budget_reservation_mutation": (
        " BEGIN RAISE EXCEPTION 'Budget reservation is immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_llm_token_allowance_reservations_mutation": (
        " BEGIN RAISE EXCEPTION 'Token allowance reservation evidence is immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_llm_dispatch_reservation_events_mutation": (
        " BEGIN RAISE EXCEPTION 'Dispatch reservation events are immutable' USING ERRCODE = '55000'; END; "
    ),
    "check_llm_budget_reservation_receipt": (
        " DECLARE receipt RECORD; BEGIN "
        "SELECT tenant_id, utc_day, tariff_state INTO receipt "
        "FROM {s}.llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; "
        "IF NOT FOUND OR receipt.tenant_id IS DISTINCT FROM NEW.tenant_id "
        "OR receipt.utc_day IS DISTINCT FROM NEW.utc_day THEN "
        "RAISE EXCEPTION 'Reservation receipt binding differs' USING ERRCODE = '23503'; END IF; "
        "IF (receipt.tariff_state = 'undefined' AND NEW.ceiling_state <> 'undefined') OR "
        "(receipt.tariff_state = 'free' AND (NEW.ceiling_state <> 'bounded' OR NEW.ceiling_usd IS DISTINCT FROM 0 "
        "OR NEW.bound_version IS NOT NULL)) OR "
        "(receipt.tariff_state = 'known' AND (NEW.ceiling_state = 'undefined' OR "
        "(NEW.ceiling_state = 'bounded' AND (NEW.ceiling_usd IS NULL OR NEW.ceiling_usd <= 0)))) THEN "
        "RAISE EXCEPTION 'Reservation tariff basis differs' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    # 0097 - personal billing foundation.
    "reject_personal_llm_dispatches_mutation": (
        " BEGIN RAISE EXCEPTION 'Personal dispatch attribution is immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_task_billing_payers_mutation": (
        " BEGIN RAISE EXCEPTION 'Task payer consents are immutable' USING ERRCODE = '55000'; END; "
    ),
    "check_task_billing_payer_consent": (
        " DECLARE task_tenant integer; account_ready boolean; owner_active boolean; latest_version integer; BEGIN "
        "SELECT tenant_id INTO task_tenant FROM {s}.agent_tasks WHERE id = NEW.agent_task_id; "
        "IF task_tenant IS DISTINCT FROM NEW.tenant_id THEN "
        "RAISE EXCEPTION 'Task payer consent scope differs' USING ERRCODE = '23503'; END IF; "
        "SELECT a.is_active AND a.configured_at IS NOT NULL, u.is_active INTO account_ready, owner_active "
        "FROM {s}.personal_billing_accounts a JOIN {s}.users u ON u.id = a.user_id "
        "WHERE a.user_id = NEW.payer_user_id; "
        "IF account_ready IS DISTINCT FROM TRUE OR owner_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Task payer has no configured personal account' USING ERRCODE = '23514'; END IF; "
        "SELECT max(consent_version) INTO latest_version FROM {s}.task_billing_payers "
        "WHERE agent_task_id = NEW.agent_task_id; "
        "IF NEW.consent_version IS DISTINCT FROM coalesce(latest_version, 0) + 1 THEN "
        "RAISE EXCEPTION 'Task payer consent version is not next' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    # 0097 with the 0103 operator-initiator clause, which is the current body.
    "check_personal_llm_dispatch_account": (
        " DECLARE valid boolean; task_tenant integer; task_payer integer; initiator_active boolean; "
        "member_active boolean; admin_active boolean; operator_active boolean; "
        "receipt_tenant integer; receipt_model integer; receipt_provider integer; BEGIN "
        "SELECT tenant_id, llm_model_row_id, llm_provider_row_id INTO receipt_tenant, receipt_model, receipt_provider "
        "FROM {s}.llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; "
        "IF receipt_tenant IS DISTINCT FROM NEW.tenant_id OR receipt_model IS DISTINCT FROM NEW.llm_model_row_id "
        "OR receipt_provider IS DISTINCT FROM NEW.llm_provider_row_id THEN "
        "RAISE EXCEPTION 'Personal dispatch must match its legacy receipt identity' USING ERRCODE = '23514'; END IF; "
        "SELECT a.is_active AND a.configured_at IS NOT NULL AND a.user_id = NEW.payer_user_id AND u.is_active "
        "INTO valid FROM {s}.personal_billing_accounts a "
        "JOIN {s}.users u ON u.id = a.user_id WHERE a.id = NEW.account_id; "
        "IF valid IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Dispatch payer account differs or is inactive' USING ERRCODE = '23514'; END IF; "
        "IF NEW.initiated_by_user_id IS NOT NULL THEN "
        "SELECT is_active INTO initiator_active FROM {s}.users WHERE id = NEW.initiated_by_user_id; "
        "IF initiator_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Dispatch initiator is inactive' USING ERRCODE = '23514'; END IF; END IF; "
        "IF NEW.agent_task_id IS NULL AND NEW.initiated_by_user_id IS DISTINCT FROM NEW.payer_user_id THEN "
        "RAISE EXCEPTION 'Non-task dispatch initiator must be the payer' USING ERRCODE = '23514'; END IF; "
        "IF NEW.agent_task_id IS NULL AND NEW.purpose = 'admin_probe' THEN "
        "SELECT EXISTS (SELECT 1 FROM {s}.users u JOIN {s}.roles r ON r.id = u.role_id "
        "WHERE u.id = NEW.payer_user_id AND u.is_active AND r.codename = 'admin') INTO admin_active; "
        "IF admin_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Admin probe payer must be active platform admin' USING ERRCODE = '23514'; END IF; "
        "END IF; "
        "IF NEW.agent_task_id IS NULL AND NEW.purpose <> 'admin_probe' THEN "
        "SELECT EXISTS (SELECT 1 FROM {s}.tenant_users m WHERE m.tenant_id = NEW.tenant_id "
        "AND m.user_id = NEW.payer_user_id AND m.is_active) INTO member_active; "
        "IF member_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Non-task payer workspace membership is inactive' USING ERRCODE = '23514'; END IF; END IF; "
        "IF NEW.agent_task_id IS NOT NULL THEN "
        "SELECT tenant_id INTO task_tenant FROM {s}.agent_tasks WHERE id = NEW.agent_task_id; "
        "IF task_tenant IS DISTINCT FROM NEW.tenant_id THEN "
        "RAISE EXCEPTION 'Dispatch task workspace differs' USING ERRCODE = '23503'; END IF; "
        "SELECT payer_user_id INTO task_payer FROM {s}.task_billing_payers "
        "WHERE agent_task_id = NEW.agent_task_id AND tenant_id = NEW.tenant_id "
        "ORDER BY consent_version DESC LIMIT 1; "
        "IF task_payer IS DISTINCT FROM NEW.payer_user_id THEN "
        "RAISE EXCEPTION 'Dispatch task payer lacks current consent' USING ERRCODE = '23514'; END IF; "
        "SELECT EXISTS (SELECT 1 FROM {s}.tenant_users m WHERE m.tenant_id = NEW.tenant_id "
        "AND m.user_id = NEW.payer_user_id AND m.is_active) INTO member_active; "
        "IF member_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Task payer workspace membership is inactive' USING ERRCODE = '23514'; END IF; "
        "IF NEW.initiated_by_user_id IS NOT NULL THEN "
        "SELECT EXISTS (SELECT 1 FROM {s}.tenant_users m WHERE m.tenant_id = NEW.tenant_id "
        "AND m.user_id = NEW.initiated_by_user_id AND m.is_active) INTO member_active; "
        "SELECT EXISTS (SELECT 1 FROM {s}.users u JOIN {s}.roles r ON r.id = u.role_id "
        "WHERE u.id = NEW.initiated_by_user_id AND u.is_active AND r.codename IN ('operator', 'admin')) "
        "INTO operator_active; "
        "IF member_active IS DISTINCT FROM TRUE AND operator_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Task initiator workspace membership is inactive' USING ERRCODE = '23514'; END IF; "
        "END IF; END IF; "
        "RETURN NEW; END; "
    ),
    # 0099 - personal billing ledger.
    "reject_personal_llm_bound_policies_mutation": (
        " BEGIN RAISE EXCEPTION 'Bound policies are immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_personal_llm_reservations_mutation": (
        " BEGIN RAISE EXCEPTION 'Personal reservations are immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_personal_llm_ledger_entries_mutation": (
        " BEGIN RAISE EXCEPTION 'Personal ledger entries are immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_personal_llm_billing_incidents_mutation": (
        " BEGIN RAISE EXCEPTION 'Billing incidents are immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_personal_billing_cutovers_mutation": (
        " BEGIN RAISE EXCEPTION 'Billing cutovers are immutable' USING ERRCODE = '55000'; END; "
    ),
    "check_personal_llm_bound_policy": (
        " DECLARE model_provider integer; model_snapshot varchar(200); provider_snapshot varchar(200); "
        "reviewer_active boolean; BEGIN "
        "SELECT m.provider_id, m.model_id, p.name INTO model_provider, model_snapshot, provider_snapshot "
        "FROM {s}.llm_models m JOIN {s}.llm_providers p ON p.id = m.provider_id WHERE m.id = NEW.model_row_id; "
        "IF model_provider IS DISTINCT FROM NEW.provider_row_id OR model_snapshot IS DISTINCT FROM NEW.model_id "
        "OR provider_snapshot IS DISTINCT FROM NEW.provider_name THEN "
        "RAISE EXCEPTION 'Bound policy provider/model mismatch' USING ERRCODE = '23514'; END IF; "
        "SELECT u.is_active AND r.codename = 'admin' INTO reviewer_active "
        "FROM {s}.users u JOIN {s}.roles r ON r.id = u.role_id WHERE u.id = NEW.reviewed_by_user_id; "
        "IF reviewer_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Bound policy reviewer must be active platform admin' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    # 0099 body replaced by 0102: unambiguously named locals.
    "check_personal_llm_reservation": (
        " DECLARE a_limit numeric; prepared timestamptz; dispatch_account integer; cutover timestamptz; "
        "provider_id integer; dispatch_model_row_id integer; dispatch_provider_name varchar(200); "
        "dispatch_model_id varchar(200); policy_found boolean; BEGIN "
        "SELECT a.daily_limit_usd, d.prepared_at, d.account_id, c.effective_at, d.llm_provider_row_id, "
        "d.llm_model_row_id, d.provider_name, d.model_id "
        "INTO a_limit, prepared, dispatch_account, cutover, provider_id, dispatch_model_row_id, "
        "dispatch_provider_name, dispatch_model_id "
        "FROM {s}.personal_llm_dispatches d "
        "JOIN {s}.personal_billing_accounts a ON a.id = d.account_id "
        "LEFT JOIN {s}.personal_billing_cutovers c ON c.account_id = d.account_id "
        "WHERE d.dispatch_id = NEW.dispatch_id; "
        "IF dispatch_account IS DISTINCT FROM NEW.account_id OR prepared IS NULL "
        "OR NEW.utc_day IS DISTINCT FROM (prepared AT TIME ZONE 'UTC')::date OR cutover IS NULL "
        "OR prepared < cutover THEN "
        "RAISE EXCEPTION 'Personal reservation has no active reviewed cutover/dispatch binding' "
        "USING ERRCODE = '23514'; END IF; "
        "IF a_limit IS NULL OR (a_limit = 0 AND NEW.cap_usd IS NOT NULL) "
        "OR (a_limit > 0 AND NEW.cap_usd IS DISTINCT FROM a_limit) THEN "
        "RAISE EXCEPTION 'Reservation cap differs from configured account policy' USING ERRCODE = '23514'; END IF; "
        "IF NEW.ceiling_state = 'bounded' AND NEW.ceiling_usd > 0 THEN "
        "SELECT EXISTS (SELECT 1 FROM {s}.personal_llm_bound_policies p "
        "WHERE p.provider_row_id = provider_id AND p.model_row_id = dispatch_model_row_id "
        "AND p.provider_name = dispatch_provider_name AND p.model_id = dispatch_model_id "
        "AND p.version = NEW.bound_version) INTO policy_found; "
        "IF policy_found IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Reservation bound is not a reviewed policy' USING ERRCODE = '23514'; END IF; "
        "END IF; RETURN NEW; END; "
    ),
    "check_personal_llm_reservation_state_event": (
        " DECLARE event_dispatch varchar(32); event_tenant integer; dispatch_tenant integer; BEGIN "
        "IF NEW.latest_event_id IS NULL THEN RETURN NEW; END IF; "
        "SELECT dispatch_id, tenant_id INTO event_dispatch, event_tenant "
        "FROM {s}.llm_outcome_events WHERE event_id = NEW.latest_event_id; "
        "SELECT tenant_id INTO dispatch_tenant FROM {s}.personal_llm_dispatches "
        "WHERE dispatch_id = NEW.dispatch_id; "
        "IF event_dispatch IS DISTINCT FROM NEW.dispatch_id OR event_tenant IS DISTINCT FROM dispatch_tenant THEN "
        "RAISE EXCEPTION 'Reservation state event differs from its dispatch workspace' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW; END; "
    ),
    "check_personal_llm_ledger_entry": (
        " DECLARE valid boolean; event_dispatch varchar(32); event_tenant integer; dispatch_tenant integer; BEGIN "
        "SELECT (r.account_id = NEW.account_id AND r.utc_day = NEW.utc_day) INTO valid "
        "FROM {s}.personal_llm_reservations r WHERE r.dispatch_id = NEW.dispatch_id; "
        "IF valid IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Ledger entry differs from its reservation' USING ERRCODE = '23514'; END IF; "
        "IF NEW.event_id IS NOT NULL THEN "
        "SELECT dispatch_id, tenant_id INTO event_dispatch, event_tenant "
        "FROM {s}.llm_outcome_events WHERE event_id = NEW.event_id; "
        "SELECT tenant_id INTO dispatch_tenant FROM {s}.personal_llm_dispatches "
        "WHERE dispatch_id = NEW.dispatch_id; "
        "IF event_dispatch IS DISTINCT FROM NEW.dispatch_id OR event_tenant IS NULL "
        "OR dispatch_tenant IS DISTINCT FROM event_tenant THEN "
        "RAISE EXCEPTION 'Ledger outcome does not match its dispatch workspace' USING ERRCODE = '23514'; END IF; "
        "END IF; RETURN NEW; END; "
    ),
    "check_personal_llm_billing_incident": (
        " DECLARE event_dispatch varchar(32); event_tenant integer; dispatch_tenant integer; "
        "reservation_account integer; reservation_day date; BEGIN "
        "SELECT dispatch_id, tenant_id INTO event_dispatch, event_tenant "
        "FROM {s}.llm_outcome_events WHERE event_id = NEW.event_id; "
        "SELECT account_id, utc_day INTO reservation_account, reservation_day "
        "FROM {s}.personal_llm_reservations WHERE dispatch_id = NEW.dispatch_id; "
        "SELECT tenant_id INTO dispatch_tenant FROM {s}.personal_llm_dispatches "
        "WHERE dispatch_id = NEW.dispatch_id; "
        "IF event_dispatch IS DISTINCT FROM NEW.dispatch_id "
        "OR reservation_account IS DISTINCT FROM NEW.account_id "
        "OR reservation_day IS DISTINCT FROM NEW.utc_day "
        "OR event_tenant IS DISTINCT FROM dispatch_tenant THEN "
        "RAISE EXCEPTION 'Billing incident differs from its stored event/reservation' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW; END; "
    ),
    "check_personal_billing_cutover": (
        " DECLARE ready boolean; reviewer boolean; BEGIN "
        "SELECT is_active AND configured_at IS NOT NULL INTO ready "
        "FROM {s}.personal_billing_accounts WHERE id = NEW.account_id; "
        "SELECT u.is_active AND r.codename = 'admin' INTO reviewer "
        "FROM {s}.users u JOIN {s}.roles r ON r.id = u.role_id WHERE u.id = NEW.reviewed_by_user_id; "
        "IF ready IS DISTINCT FROM TRUE OR reviewer IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Cutover requires configured account and active platform reviewer' "
        "USING ERRCODE = '23514'; END IF; RETURN NEW; END; "
    ),
    # 0100 - reviewed legacy billing attribution.
    "reject_personal_legacy_attribution_consents_mutation": (
        " BEGIN RAISE EXCEPTION 'Legacy billing attribution evidence is immutable' USING ERRCODE = '55000'; END; "
    ),
    "reject_personal_legacy_attributions_mutation": (
        " BEGIN RAISE EXCEPTION 'Legacy billing attribution evidence is immutable' USING ERRCODE = '55000'; END; "
    ),
    "check_personal_legacy_attribution_consent": (
        " DECLARE account_owner integer; source_tenant integer; owner_active boolean; member_active boolean; BEGIN "
        "SELECT user_id INTO account_owner FROM {s}.personal_billing_accounts WHERE id = NEW.account_id; "
        "IF account_owner IS DISTINCT FROM NEW.consented_by_user_id THEN "
        "RAISE EXCEPTION 'Legacy attribution consent must come from the account owner' "
        "USING ERRCODE = '23514'; END IF; "
        "SELECT is_active INTO owner_active FROM {s}.users WHERE id = NEW.consented_by_user_id; "
        "IF owner_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Consent owner is inactive' USING ERRCODE = '23514'; END IF; "
        "IF NEW.dispatch_id IS NOT NULL THEN "
        "SELECT tenant_id INTO source_tenant FROM {s}.llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; "
        "ELSE SELECT tenant_id INTO source_tenant FROM {s}.llm_attempts WHERE attempt_key = NEW.attempt_key; END IF; "
        "IF source_tenant IS DISTINCT FROM NEW.tenant_id THEN "
        "RAISE EXCEPTION 'Legacy identity workspace differs' USING ERRCODE = '23514'; END IF; "
        "SELECT EXISTS (SELECT 1 FROM {s}.tenant_users m WHERE m.tenant_id = NEW.tenant_id "
        "AND m.user_id = NEW.consented_by_user_id AND m.is_active) INTO member_active; "
        "IF member_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Consent owner has no active workspace membership' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    "check_personal_legacy_attribution_review": (
        " DECLARE consent record; reviewer_active boolean; BEGIN "
        "SELECT * INTO consent FROM {s}.personal_legacy_attribution_consents WHERE id = NEW.consent_id; "
        "IF consent.id IS NULL OR consent.source_key IS DISTINCT FROM NEW.source_key "
        "OR consent.dispatch_id IS DISTINCT FROM NEW.dispatch_id "
        "OR consent.attempt_key IS DISTINCT FROM NEW.attempt_key "
        "OR consent.tenant_id IS DISTINCT FROM NEW.tenant_id "
        "OR consent.account_id IS DISTINCT FROM NEW.account_id "
        "OR consent.consented_by_user_id IS DISTINCT FROM NEW.consented_by_user_id THEN "
        "RAISE EXCEPTION 'Reviewed legacy mapping differs from owner consent' USING ERRCODE = '23514'; END IF; "
        "SELECT u.is_active AND r.codename = 'admin' INTO reviewer_active "
        "FROM {s}.users u JOIN {s}.roles r ON r.id = u.role_id WHERE u.id = NEW.reviewed_by_user_id; "
        "IF reviewer_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Legacy mapping reviewer must be active platform admin' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    # 0109 - personal catalog ownership and workspace task binding.
    "guard_personal_catalog_owner": (
        "\n        BEGIN\n"
        "          IF NEW.owner_user_id<>OLD.owner_user_id THEN\n"
        "            RAISE EXCEPTION 'Personal catalog ownership is immutable' USING ERRCODE='23514';\n"
        "          END IF;\n"
        "          IF TG_TABLE_NAME='llm_models' THEN\n"
        "            IF NEW.provider_id<>OLD.provider_id THEN\n"
        "              RAISE EXCEPTION 'Model provider is immutable' USING ERRCODE='23514';\n"
        "            END IF;\n"
        "          END IF;\n"
        "          RETURN NEW;\n"
        "        END "
    ),
    "guard_task_binding": (
        "\n        DECLARE task_tenant integer; source_tenant integer; source_owner integer;\n"
        "        BEGIN\n"
        "          IF TG_TABLE_NAME='agent_task_sources' THEN\n"
        "            SELECT tenant_id INTO task_tenant FROM {s}.agent_tasks "
        "WHERE id=NEW.agent_task_id FOR KEY SHARE;\n"
        "            SELECT tenant_id, owner_task_id INTO source_tenant, source_owner FROM {s}.sources "
        "WHERE id=NEW.source_id FOR SHARE;\n"
        "            IF task_tenant IS NULL OR source_tenant IS NULL OR task_tenant<>source_tenant\n"
        "               OR (source_owner IS NOT NULL AND source_owner<>NEW.agent_task_id) THEN\n"
        "              RAISE EXCEPTION 'Invalid workspace task source binding' USING ERRCODE='23514';\n"
        "            END IF;\n"
        "          ELSIF TG_TABLE_NAME='agent_tasks' THEN\n"
        "            IF TG_OP='UPDATE' AND NEW.tenant_id<>OLD.tenant_id THEN\n"
        "              RAISE EXCEPTION 'Workspace ownership is immutable' USING ERRCODE='23514';\n"
        "            END IF;\n"
        "            IF NEW.agent_scenario_id IS NOT NULL THEN\n"
        "              PERFORM 1 FROM {s}.agent_scenarios "
        "WHERE id=NEW.agent_scenario_id AND tenant_id=NEW.tenant_id FOR KEY SHARE;\n"
        "              IF NOT FOUND THEN RAISE EXCEPTION 'Invalid workspace scenario binding' "
        "USING ERRCODE='23514'; END IF;\n"
        "            END IF;\n"
        "          ELSE\n"
        "            IF TG_TABLE_NAME='sources' THEN\n"
        "              IF NEW.owner_task_id IS NOT NULL THEN\n"
        "                PERFORM 1 FROM {s}.agent_tasks "
        "WHERE id=NEW.owner_task_id AND tenant_id=NEW.tenant_id FOR KEY SHARE;\n"
        "                IF NOT FOUND THEN RAISE EXCEPTION 'Invalid source owning task' "
        "USING ERRCODE='23514'; END IF;\n"
        "                IF EXISTS (SELECT 1 FROM {s}.agent_task_sources "
        "WHERE source_id=NEW.id AND agent_task_id<>NEW.owner_task_id) THEN\n"
        "                  RAISE EXCEPTION 'Task-owned source has foreign links' USING ERRCODE='23514';\n"
        "                END IF;\n"
        "              END IF;\n"
        "            END IF;\n"
        "            IF TG_OP='UPDATE' THEN\n"
        "              IF NEW.tenant_id<>OLD.tenant_id THEN\n"
        "                RAISE EXCEPTION 'Workspace ownership is immutable' USING ERRCODE='23514';\n"
        "              END IF;\n"
        "            END IF;\n"
        "          END IF;\n"
        "          RETURN NEW;\n"
        "        END "
    ),
    # 0118 - action-audit evidence is immutable outside the retention pass.
    "guard_action_audit_mutation": (
        " BEGIN IF TG_OP = 'DELETE' AND current_setting('app.action_audit_retention', true) = 'on' "
        "THEN RETURN OLD; END IF; "
        "RAISE EXCEPTION 'Action audit evidence is immutable outside retention cleanup' "
        "USING ERRCODE = '55000'; END; "
    ),
    # P21-T13 - catalog custody owns providers/models; the retained owner columns
    # mirror it, so a platform row stays owner-free and a personal row matches.
    "guard_llm_catalog_custody": (
        "DECLARE catalog_kind varchar(16); catalog_owner integer; parent_catalog integer; parent_owner integer; "
        "BEGIN IF TG_OP = 'UPDATE' AND NEW.catalog_id IS DISTINCT FROM OLD.catalog_id THEN "
        "RAISE EXCEPTION 'Catalog custody is immutable' USING ERRCODE = '23514'; END IF; "
        "IF TG_OP = 'INSERT' AND NEW.catalog_id IS NULL THEN "
        "IF NEW.owner_user_id IS NULL THEN RAISE EXCEPTION 'Explicit platform catalog required' "
        "USING ERRCODE = '23514'; END IF; "
        "IF TG_TABLE_NAME = 'llm_providers' THEN "
        "PERFORM id FROM {s}.users WHERE id = NEW.owner_user_id AND is_active IS TRUE FOR UPDATE; "
        "IF NOT FOUND THEN RAISE EXCEPTION 'Active personal owner required' USING ERRCODE = '23514'; END IF; "
        "INSERT INTO {s}.llm_catalogs (kind, owner_user_id) VALUES ('personal', NEW.owner_user_id) "
        "ON CONFLICT (owner_user_id) WHERE kind = 'personal' DO NOTHING; "
        "SELECT id INTO NEW.catalog_id FROM {s}.llm_catalogs "
        "WHERE kind = 'personal' AND owner_user_id = NEW.owner_user_id; "
        "ELSE SELECT catalog_id, owner_user_id INTO parent_catalog, parent_owner FROM {s}.llm_providers "
        "WHERE id = NEW.provider_id; IF NOT FOUND THEN RAISE EXCEPTION 'Provider does not exist' "
        "USING ERRCODE = '23503'; END IF; "
        "IF parent_owner IS DISTINCT FROM NEW.owner_user_id THEN RAISE EXCEPTION 'Personal provider owner mismatch' "
        "USING ERRCODE = '23514'; END IF; NEW.catalog_id := parent_catalog; END IF; END IF; "
        "SELECT kind, owner_user_id INTO catalog_kind, catalog_owner "
        "FROM {s}.llm_catalogs WHERE id = NEW.catalog_id; "
        "IF catalog_kind IS NULL THEN RAISE EXCEPTION 'Catalog % does not exist', NEW.catalog_id "
        "USING ERRCODE = '23503'; END IF; "
        "IF catalog_kind = 'platform' THEN "
        "IF NEW.owner_user_id IS NOT NULL THEN "
        "RAISE EXCEPTION 'Platform catalog rows must not retain an owner' USING ERRCODE = '23514'; END IF; "
        "ELSIF catalog_kind = 'personal' THEN "
        "IF NEW.owner_user_id IS DISTINCT FROM catalog_owner THEN "
        "RAISE EXCEPTION 'Retained owner must equal the personal catalog owner' USING ERRCODE = '23514'; END IF; "
        "ELSE RAISE EXCEPTION 'Unknown catalog kind' USING ERRCODE = '23514'; END IF; "
        "IF TG_TABLE_NAME = 'llm_models' THEN "
        "SELECT catalog_id INTO parent_catalog FROM {s}.llm_providers WHERE id = NEW.provider_id; "
        "IF parent_catalog IS DISTINCT FROM NEW.catalog_id THEN "
        "RAISE EXCEPTION 'Model catalog must equal its provider catalog' USING ERRCODE = '23514'; END IF; "
        "END IF; RETURN NEW; END; "
    ),
    "guard_llm_catalog_identity": (
        "BEGIN IF TG_OP = 'UPDATE' AND (NEW.kind IS DISTINCT FROM OLD.kind OR "
        "NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id) THEN RAISE EXCEPTION "
        "'Catalog identity is immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END; "
    ),
    "guard_llm_managed_retirement": (
        "BEGIN IF TG_OP = 'DELETE' THEN IF EXISTS (SELECT 1 FROM {s}.llm_catalogs "
        "WHERE id = OLD.catalog_id AND kind = 'platform') THEN RAISE EXCEPTION "
        "'Managed rows must be deactivated, not deleted' USING ERRCODE = '23514'; END IF; "
        "RETURN OLD; END IF; RETURN NEW; END; "
    ),
    # P21-T13 - platform rows hold deployment secret aliases only, personal rows
    # hold encrypted BYOK only; neither side can borrow the other's source.
    "guard_llm_provider_credential_custody": (
        " DECLARE catalog_kind varchar(16); BEGIN "
        "SELECT kind INTO catalog_kind FROM {s}.llm_catalogs WHERE id = NEW.catalog_id; "
        "IF catalog_kind = 'platform' THEN "
        "IF NEW.encrypted_api_key IS NOT NULL THEN "
        "RAISE EXCEPTION 'Platform providers must not store personal key material' "
        "USING ERRCODE = '23514'; END IF; "
        "ELSIF catalog_kind = 'personal' THEN "
        "IF NEW.managed_credential_ref IS NOT NULL THEN "
        "RAISE EXCEPTION 'Personal providers must not reference managed credentials' "
        "USING ERRCODE = '23514'; END IF; "
        "ELSE RAISE EXCEPTION 'Unknown catalog kind' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
    # P21-T13 - the JSONB capability set is validated and mirrors legacy model_type.
    "guard_llm_model_capability": (
        "BEGIN IF (TG_OP = 'INSERT' AND NEW.capabilities IS NULL) OR "
        "(TG_OP = 'UPDATE' AND NEW.model_type IS DISTINCT FROM OLD.model_type "
        "AND NEW.capabilities IS NOT DISTINCT FROM OLD.capabilities) THEN "
        "IF NOT EXISTS (SELECT 1 FROM unnest(string_to_array(NEW.model_type, ',')) AS t "
        "WHERE btrim(t) <> '' AND btrim(t) NOT IN ('text','image','video','embedding','audio')) THEN "
        "SELECT jsonb_agg(DISTINCT btrim(t) ORDER BY btrim(t)) INTO NEW.capabilities "
        "FROM unnest(string_to_array(NEW.model_type, ',')) AS t WHERE btrim(t) <> ''; "
        "ELSIF NEW.owner_user_id IS NOT NULL THEN NEW.capabilities := NULL; ELSE "
        "RAISE EXCEPTION 'Unknown platform model capability' USING ERRCODE = '23514'; END IF; END IF; "
        "IF NEW.capabilities IS NOT NULL THEN "
        "IF jsonb_typeof(NEW.capabilities) <> 'array' THEN "
        "RAISE EXCEPTION 'Capabilities must be a JSON array' USING ERRCODE = '23514'; END IF; "
        "IF EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.capabilities) AS e(value) "
        "WHERE e.value NOT IN ('text','image','video','embedding','audio')) THEN "
        "RAISE EXCEPTION 'Unknown model capability' USING ERRCODE = '23514'; END IF; "
        "IF (SELECT count(*) FROM jsonb_array_elements_text(NEW.capabilities)) "
        "<> (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(NEW.capabilities) AS e(value)) THEN "
        "RAISE EXCEPTION 'Duplicate model capability' USING ERRCODE = '23514'; END IF; "
        "IF (SELECT array_agg(value ORDER BY value) FROM jsonb_array_elements_text(NEW.capabilities) "
        "AS e(value)) IS DISTINCT FROM (SELECT array_agg(DISTINCT t ORDER BY t) FROM "
        "unnest(string_to_array(NEW.model_type, ',')) AS t WHERE btrim(t) <> '') THEN "
        "RAISE EXCEPTION 'Legacy model_type must name exactly the capability set' "
        "USING ERRCODE = '23514'; END IF; "
        "END IF; RETURN NEW; END; "
    ),
    # P21-T13 - a plan grant names a model of an active platform catalog whose
    # provider is active and which supports the granted capability.
    "guard_plan_model_grant_platform": (
        " DECLARE catalog_kind varchar(16); catalog_active boolean; model_active boolean; "
        "provider_active boolean; supported boolean; BEGIN "
        "SELECT c.kind, c.is_active, m.is_active, p.is_active "
        "INTO catalog_kind, catalog_active, model_active, provider_active "
        "FROM {s}.llm_models m "
        "JOIN {s}.llm_providers p ON p.id = m.provider_id AND p.catalog_id = m.catalog_id "
        "JOIN {s}.llm_catalogs c ON c.id = m.catalog_id WHERE m.id = NEW.llm_model_id; "
        "IF catalog_kind IS DISTINCT FROM 'platform' THEN RAISE EXCEPTION 'Platform model required' "
        "USING ERRCODE = '23514'; END IF; "
        "IF TG_OP = 'UPDATE' AND NEW.plan = OLD.plan AND NEW.capability = OLD.capability "
        "AND NEW.llm_model_id = OLD.llm_model_id AND NEW.is_default IS FALSE "
        "AND (NEW.is_active IS FALSE OR NEW.is_active IS NOT DISTINCT FROM OLD.is_active) THEN "
        "RETURN NEW; END IF; "
        "IF catalog_active IS DISTINCT FROM TRUE "
        "OR model_active IS DISTINCT FROM TRUE OR provider_active IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Plan grants accept models of an active platform catalog only' "
        "USING ERRCODE = '23514'; END IF; "
        "SELECT coalesce(jsonb_typeof(m.capabilities) = 'array' AND m.capabilities ? NEW.capability, false) "
        "INTO supported FROM {s}.llm_models m WHERE m.id = NEW.llm_model_id; "
        "IF supported IS DISTINCT FROM TRUE THEN "
        "RAISE EXCEPTION 'Granted capability is not supported by the model' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; "
    ),
}

# Migration 0128's revocation path is installed only once all private ledger
# tables exist. The void helper is a dependency of the two trigger functions.
GUARD_FUNCTION_RETURNS = {"invalidate_file_insights": "void"}
GUARD_FUNCTION_ARGUMENTS = {"invalidate_file_insights": "t integer, o integer, c integer"}
GUARD_FUNCTIONS.update(
    {
        "invalidate_file_insights": (
            " DECLARE r record; BEGIN FOR r IN SELECT connection_id FROM {s}.file_insight_mounts "
            "WHERE (t IS NULL OR tenant_id=t) AND (o IS NULL OR owner_id=o) AND (c IS NULL OR connection_id=c) "
            "ORDER BY connection_id FOR UPDATE LOOP UPDATE {s}.file_insight_mounts "
            "SET processing_allowed=false, retention_allowed=false, "
            "owner_epoch=replace(gen_random_uuid()::text,'-',''), "
            "connection_epoch=replace(gen_random_uuid()::text,'-',''), "
            "consent_revision=replace(gen_random_uuid()::text,'-','') WHERE connection_id=r.connection_id; "
            "DELETE FROM {s}.file_insight_attempts WHERE connection_id=r.connection_id; "
            "END LOOP; END; "
        ),
        "file_insight_revoke_hook": (
            " BEGIN IF TG_TABLE_NAME='workspace_connections' THEN PERFORM {s}.invalidate_file_insights(OLD.tenant_id,NULL,OLD.id); "
            "ELSIF TG_TABLE_NAME='workspace_connection_secrets' THEN IF TG_OP='INSERT' THEN "
            "PERFORM {s}.invalidate_file_insights(NULL,NULL,NEW.connection_id); ELSE "
            "PERFORM {s}.invalidate_file_insights(NULL,NULL,OLD.connection_id); END IF; "
            "ELSIF TG_TABLE_NAME='tenant_users' THEN PERFORM {s}.invalidate_file_insights(OLD.tenant_id,OLD.user_id,NULL); "
            "ELSIF TG_TABLE_NAME='users' THEN PERFORM {s}.invalidate_file_insights(NULL,OLD.id,NULL); "
            "ELSIF TG_TABLE_NAME='tenants' THEN PERFORM {s}.invalidate_file_insights(OLD.id,NULL,NULL); "
            "ELSIF TG_TABLE_NAME='workspace_roles' THEN PERFORM {s}.invalidate_file_insights(m.tenant_id,m.user_id,NULL) "
            "FROM {s}.tenant_users m WHERE m.role_id=OLD.id; "
            "ELSIF TG_TABLE_NAME='workspace_role_permission' THEN IF TG_OP='INSERT' THEN "
            "PERFORM {s}.invalidate_file_insights(m.tenant_id,m.user_id,NULL) FROM {s}.tenant_users m WHERE m.role_id=NEW.role_id; "
            "ELSE PERFORM {s}.invalidate_file_insights(m.tenant_id,m.user_id,NULL) FROM {s}.tenant_users m WHERE m.role_id=OLD.role_id; "
            "END IF; END IF; RETURN NULL; END; "
        ),
        "file_insight_object_hook": (
            " BEGIN UPDATE {s}.file_insight_object_states SET epoch=replace(gen_random_uuid()::text,'-','') "
            "WHERE object_id=OLD.id; DELETE FROM {s}.file_insight_attempts WHERE object_id=OLD.id; RETURN NULL; END; "
        ),
    }
)


@dataclass(frozen=True)
class GuardTrigger:
    """One ``CREATE TRIGGER`` as the migrations leave it.

    ``events`` and ``columns`` keep migration order because PostgreSQL records
    ``UPDATE OF a, b`` as given; ``pg_get_triggerdef`` renders ``DELETE OR UPDATE``
    for the same trigger.
    """

    table: str
    name: str
    function: str
    events: tuple[str, ...]
    columns: tuple[str, ...] = ()
    for_each_row: bool = True
    required_tables: tuple[str, ...] = ()
    timing: str = "BEFORE"

    def definition(self, schema: str) -> str:
        """Schema-qualified ``CREATE TRIGGER`` executing a function in ``schema``."""
        of = f" OF {', '.join(f'\"{column}\"' for column in self.columns)}" if self.columns else ""
        events = " OR ".join(self.events)
        level = "FOR EACH ROW" if self.for_each_row else "FOR EACH STATEMENT"
        qualified = f'"{schema}"'
        return (
            f'CREATE TRIGGER "{self.name}" {self.timing} {events}{of} ON {qualified}."{self.table}" '
            f'{level} EXECUTE FUNCTION {qualified}."{self.function}"()'
        )


# Immutable-evidence and consent tables that migrations 0097-0100 guard in bulk.
_IMMUTABLE_TABLES: tuple[tuple[str, str, str], ...] = (
    # (table, mutation exception kind, extra validator, or "")
    ("personal_llm_dispatches", "Personal dispatch attribution is immutable", "check_personal_llm_dispatch_account"),
    ("task_billing_payers", "Task payer consents are immutable", "check_task_billing_payer_consent"),
    ("personal_llm_bound_policies", "Bound policies are immutable", "check_personal_llm_bound_policy"),
    ("personal_llm_reservations", "Personal reservations are immutable", "check_personal_llm_reservation"),
    ("personal_llm_ledger_entries", "Personal ledger entries are immutable", "check_personal_llm_ledger_entry"),
    ("personal_llm_billing_incidents", "Billing incidents are immutable", "check_personal_llm_billing_incident"),
    ("personal_billing_cutovers", "Billing cutovers are immutable", "check_personal_billing_cutover"),
    (
        "llm_token_allowance_reservations",
        "Token allowance reservation evidence is immutable",
        "",
    ),
    ("llm_dispatch_reservation_events", "Dispatch reservation events are immutable", ""),
    (
        "personal_legacy_attribution_consents",
        "Legacy billing attribution evidence is immutable",
        "check_personal_legacy_attribution_consent",
    ),
    (
        "personal_legacy_attributions",
        "Legacy billing attribution evidence is immutable",
        "check_personal_legacy_attribution_review",
    ),
)


def _immutable_guards() -> list[GuardTrigger]:
    """The ``<stem>_immutable``/``<stem>_no_truncate``/``<stem>_validate`` triple."""
    triggers: list[GuardTrigger] = []
    for table, _kind, validator in _IMMUTABLE_TABLES:
        reject = f"reject_{table}_mutation"
        triggers.append(
            GuardTrigger(table=table, name=f"{table}_immutable", function=reject, events=("UPDATE", "DELETE"))
        )
        triggers.append(
            GuardTrigger(
                table=table,
                name=f"{table}_no_truncate",
                function=reject,
                events=("TRUNCATE",),
                for_each_row=False,
            )
        )
        if validator:
            triggers.append(GuardTrigger(table=table, name=f"{table}_validate", function=validator, events=("INSERT",)))
    return triggers


GUARD_TRIGGERS: tuple[GuardTrigger, ...] = (
    GuardTrigger(
        "agent_tasks",
        "maintenance_legacy_fence",
        "fence_maintenance_schedule",
        ("UPDATE", "DELETE"),
        required_tables=("maintenance_schedules",),
    ),
    GuardTrigger(
        "jobs",
        "maintenance_admission_fence",
        "fence_maintenance_schedule",
        ("INSERT", "UPDATE"),
        columns=("agent_task_id", "status"),
        required_tables=("maintenance_schedules",),
    ),
    GuardTrigger(
        "service_plan_policies", "service_plan_policy_immutable", "service_plan_policy_immutable", ("UPDATE", "DELETE")
    ),
    GuardTrigger(
        "service_plan_policies",
        "service_plan_policy_no_truncate",
        "service_plan_policy_immutable",
        ("TRUNCATE",),
        for_each_row=False,
    ),
    GuardTrigger(
        "service_plan_backfill_resolutions",
        "service_plan_backfill_immutable",
        "service_plan_policy_immutable",
        ("UPDATE", "DELETE"),
    ),
    GuardTrigger(
        "service_plan_backfill_resolutions",
        "service_plan_backfill_no_truncate",
        "service_plan_policy_immutable",
        ("TRUNCATE",),
        for_each_row=False,
    ),
    GuardTrigger("llm_providers", "guard_llm_credential_version", "guard_llm_credential_version", ("INSERT", "UPDATE")),
    GuardTrigger(
        "llm_models", "invalidate_llm_endpoint_version", "invalidate_llm_endpoint_version", ("UPDATE",), timing="AFTER"
    ),
    # 0142 - document history maintenance on a metadata-built schema.
    GuardTrigger(
        "document_revisions", "document_revision_current", "set_document_current_revision", ("INSERT",), timing="AFTER"
    ),
    GuardTrigger("contacts", "document_detach_contact", "detach_document_contact", ("DELETE",)),
    GuardTrigger("knowledge_snippets", "document_detach_case_evidence", "detach_document_case_evidence", ("DELETE",)),
    # 0130 and the modules that follow it attach the same PII marker to their tables.
    *(
        GuardTrigger(table, "contact_pii_marker", "bump_contact_pii_marker", ("INSERT", "UPDATE"))
        for table in (
            "document_approvals",
            "contacts",
            "contact_identities",
            "contact_consents",
            "contact_merge_journal",
            "crm_entities",
            "greeting_history",
            "message_threads",
            "outbox_messages",
            # 0149 creates this one with explicit DDL; a metadata-built schema
            # must replay it, or reply evidence text would escape the PII marker.
            "outbox_reply_evidence",
            "outbox_targets",
            "planner_tasks",
            # 0158 attaches the same marker to the unified tasks table.
            "tasks",
            "thread_triage_decisions",
            "unified_messages",
        )
    ),
    GuardTrigger(
        "workspace_connections",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("UPDATE",),
        (
            "tenant_id",
            "owner_user_id",
            "config",
            "account_key",
            "is_active",
            "state",
            "provider_id",
            "platform",
            "auth_method",
            "schema_version",
        ),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "workspace_connection_secrets",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("INSERT", "UPDATE", "DELETE"),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "tenant_users",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("DELETE", "UPDATE"),
        ("is_active", "role_id", "user_id", "tenant_id", "channel"),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "users",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("UPDATE",),
        ("is_active", "role_id"),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "tenants",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("UPDATE",),
        ("is_active",),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "workspace_roles",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("UPDATE", "DELETE"),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "workspace_role_permission",
        "file_insight_revoke",
        "file_insight_revoke_hook",
        ("INSERT", "UPDATE", "DELETE"),
        required_tables=("file_insight_mounts", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        "file_catalog_objects",
        "file_insight_object_changed",
        "file_insight_object_hook",
        ("UPDATE",),
        ("path", "name", "kind", "root_key", "path_key", "observation_number"),
        required_tables=("file_insight_object_states", "file_insight_attempts"),
        timing="AFTER",
    ),
    GuardTrigger(
        table="document_revisions",
        name="document_revision_content_immutable",
        function="guard_document_revision_content",
        events=("UPDATE",),
    ),
    GuardTrigger(
        table="file_catalog_observations",
        name="file_observation_immutable",
        function="guard_file_observation",
        events=("UPDATE",),
    ),
    # 0093
    GuardTrigger(
        table="llm_dispatch_receipts",
        name="llm_dispatch_receipts_immutable",
        function="reject_llm_receipt_mutation",
        events=("UPDATE", "DELETE"),
    ),
    GuardTrigger(
        table="llm_dispatch_receipts",
        name="llm_dispatch_receipts_no_truncate",
        function="reject_llm_receipt_mutation",
        events=("TRUNCATE",),
        for_each_row=False,
    ),
    # 0094
    GuardTrigger(
        table="llm_outcome_events",
        name="llm_outcome_events_immutable",
        function="reject_llm_outcome_mutation",
        events=("UPDATE", "DELETE"),
    ),
    GuardTrigger(
        table="llm_outcome_events",
        name="llm_outcome_events_no_truncate",
        function="reject_llm_outcome_mutation",
        events=("TRUNCATE",),
        for_each_row=False,
    ),
    GuardTrigger(
        table="llm_outcome_events",
        name="llm_outcome_events_receipt_binding",
        function="check_llm_outcome_receipt",
        events=("INSERT",),
    ),
    # 0095
    GuardTrigger(
        table="llm_budget_reservations",
        name="llm_budget_reservations_immutable",
        function="reject_llm_budget_reservation_mutation",
        events=("UPDATE", "DELETE"),
    ),
    GuardTrigger(
        table="llm_budget_reservations",
        name="llm_budget_reservations_no_truncate",
        function="reject_llm_budget_reservation_mutation",
        events=("TRUNCATE",),
        for_each_row=False,
    ),
    GuardTrigger(
        table="llm_budget_reservations",
        name="llm_budget_reservations_receipt_binding",
        function="check_llm_budget_reservation_receipt",
        events=("INSERT",),
    ),
    # 0099
    GuardTrigger(
        table="personal_llm_reservation_states",
        name="personal_llm_reservation_states_event_validate",
        function="check_personal_llm_reservation_state_event",
        events=("INSERT", "UPDATE"),
    ),
    # 0097-0100 bulk guards
    *_immutable_guards(),
    # 0109
    GuardTrigger(
        table="llm_providers",
        name="guard_personal_catalog_owner",
        function="guard_personal_catalog_owner",
        events=("UPDATE",),
    ),
    GuardTrigger(
        table="llm_models",
        name="guard_personal_catalog_owner",
        function="guard_personal_catalog_owner",
        events=("UPDATE",),
    ),
    GuardTrigger(
        table="agent_task_sources",
        name="guard_task_source_binding",
        function="guard_task_binding",
        events=("INSERT", "UPDATE"),
    ),
    GuardTrigger(
        table="agent_tasks",
        name="guard_task_scenario_binding",
        function="guard_task_binding",
        events=("INSERT", "UPDATE"),
    ),
    GuardTrigger(
        table="sources",
        name="guard_workspace_ownership",
        function="guard_task_binding",
        events=("INSERT", "UPDATE"),
        columns=("tenant_id", "owner_task_id"),
    ),
    GuardTrigger(
        "sources",
        "preserve_source_lane",
        "preserve_source_lane",
        ("INSERT", "UPDATE"),
        columns=("owner_task_id", "owner_card_id", "lane_private", "is_active"),
    ),
    GuardTrigger(
        table="agent_scenarios",
        name="guard_workspace_ownership",
        function="guard_task_binding",
        events=("UPDATE",),
        columns=("tenant_id",),
    ),
    # 0118
    GuardTrigger(
        table="action_audit_events",
        name="action_audit_events_immutable",
        function="guard_action_audit_mutation",
        events=("UPDATE", "DELETE"),
    ),
    GuardTrigger(
        table="action_audit_events",
        name="action_audit_events_no_truncate",
        function="guard_action_audit_mutation",
        events=("TRUNCATE",),
        for_each_row=False,
    ),
    # P21-T13 - catalog custody and credential-source exclusivity.
    GuardTrigger(
        table="llm_catalogs",
        name="guard_llm_catalog_identity",
        function="guard_llm_catalog_identity",
        events=("INSERT", "UPDATE"),
    ),
    *(
        GuardTrigger(
            table=table,
            name="guard_llm_managed_retirement",
            function="guard_llm_managed_retirement",
            events=("DELETE",),
            required_tables=("llm_catalogs",),
        )
        for table in ("llm_providers", "llm_models")
    ),
    *(
        GuardTrigger(
            table=table,
            name="guard_llm_catalog_custody",
            function="guard_llm_catalog_custody",
            events=("INSERT", "UPDATE"),
            required_tables=("llm_catalogs",),
        )
        for table in ("llm_providers", "llm_models")
    ),
    GuardTrigger(
        table="llm_providers",
        name="guard_llm_provider_credential_custody",
        function="guard_llm_provider_credential_custody",
        events=("INSERT", "UPDATE"),
        required_tables=("llm_catalogs",),
    ),
    GuardTrigger(
        table="llm_models",
        name="guard_llm_model_capability",
        function="guard_llm_model_capability",
        events=("INSERT", "UPDATE"),
        required_tables=("llm_catalogs",),
    ),
    # 0119
    GuardTrigger(
        table="workspace_offboarding_events",
        name="workspace_offboarding_events_immutable",
        function="guard_workspace_offboarding_mutation",
        events=("UPDATE", "DELETE"),
    ),
    GuardTrigger(
        table="workspace_offboarding_events",
        name="workspace_offboarding_events_no_truncate",
        function="guard_workspace_offboarding_mutation",
        events=("TRUNCATE",),
        for_each_row=False,
    ),
    GuardTrigger(
        table="plan_model_grants",
        name="guard_plan_model_grant_platform",
        function="guard_plan_model_grant_platform",
        events=("INSERT", "UPDATE"),
        required_tables=("llm_catalogs",),
    ),
    GuardTrigger(
        "user_credentials",
        "fence_vk_search_epoch",
        "fence_vk_search_epoch",
        ("INSERT", "UPDATE"),
        required_tables=("vk_search_consents",),
    ),
    GuardTrigger("vk_custody_receipts", "seal_vk_custody", "seal_vk_custody", ("INSERT", "UPDATE", "DELETE")),
    GuardTrigger("vk_custody_receipts", "keep_vk_custody", "seal_vk_custody", ("TRUNCATE",), for_each_row=False),
    GuardTrigger("vk_custody_receipts", "apply_vk_custody", "apply_vk_custody", ("UPDATE",), timing="AFTER"),
    GuardTrigger("vk_search_consents", "guard_vk_search_consent", "guard_vk_search_consent", ("INSERT", "UPDATE")),
)

# Names the migrations also drop and recreate (0102 replaces the reservation
# validator trigger). Kept explicit so a drift test can tell an intentional
# replacement from a stray DROP.
GUARD_TRIGGER_REPLACEMENTS: frozenset[str] = frozenset({"personal_llm_reservations_validate"})

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _schema(schema: str) -> str:
    """Quote a plain schema identifier; refuse anything a copy-paste could smuggle."""
    if not _IDENTIFIER.match(schema):
        raise ValueError(f"Refusing unsafe schema name for guard DDL: {schema!r}")
    return f'"{schema}"'


def function_ddl(name: str, schema: str) -> str:
    """``CREATE OR REPLACE FUNCTION`` for one guard, executable in ``schema``."""
    body = GUARD_FUNCTIONS[name].replace("{s}", _schema(schema))
    return (
        f'CREATE OR REPLACE FUNCTION {_schema(schema)}."{name}"('
        f'{GUARD_FUNCTION_ARGUMENTS.get(name, "")}) '
        f"RETURNS {GUARD_FUNCTION_RETURNS.get(name, 'trigger')} LANGUAGE plpgsql AS $guard$\n{body}\n$guard$"
    )


def ddl(schema: str) -> list[str]:
    """Every guard statement for ``schema``, functions first.

    The create path runs this after ``create_all``; ``DROP TRIGGER IF EXISTS``
    makes it re-runnable, because ``CREATE TRIGGER`` has no ``IF NOT EXISTS``.
    """
    _schema(schema)
    statements = [function_ddl(name, schema) for name in GUARD_FUNCTIONS]
    for trigger in GUARD_TRIGGERS:
        if trigger.function not in GUARD_FUNCTIONS:
            raise ValueError(f"Trigger {trigger.name} executes an unknown guard function {trigger.function!r}")
        statements.append(f'DROP TRIGGER IF EXISTS "{trigger.name}" ON {_schema(schema)}."{trigger.table}"')
        statements.append(trigger.definition(schema))
    return statements


def apply_schema_guards(conn, schema: str, text: Callable[[str], object]) -> None:
    """Apply guards to present tables in ``schema`` on SQLAlchemy ``conn``.

    Metadata can contain later-revision tables before their migration has run;
    skip those table triggers until the relation exists. For present tables,
    idempotent ``CREATE OR REPLACE FUNCTION`` and drop/recreate trigger DDL
    leave the catalog objects in a stable state. The caller owns the transaction;
    a failure on a present table must abort it, never be swallowed.

    ``text`` is the caller's SQL wrapper (``sqlalchemy.text``): this module stays
    free of driver imports so the offline CI lane can load it.
    """
    _schema(schema)
    # The supplied SQLAlchemy connection already owns its dialect. Asking that
    # dialect for table names keeps this file-loaded leaf stdlib-only.
    present_tables = set(conn.dialect.get_table_names(conn, schema=schema))
    applicable = [
        trigger
        for trigger in GUARD_TRIGGERS
        if trigger.table in present_tables and set(trigger.required_tables) <= present_tables
    ]
    functions = {trigger.function for trigger in applicable}
    if functions & {"file_insight_revoke_hook", "file_insight_object_hook"}:
        functions.add("invalidate_file_insights")
    for name in GUARD_FUNCTIONS:
        if name in functions:
            conn.execute(text(function_ddl(name, schema)))
    for trigger in applicable:
        if trigger.function not in GUARD_FUNCTIONS:
            raise ValueError(f"Trigger {trigger.name} executes an unknown guard function {trigger.function!r}")
        conn.execute(text(f'DROP TRIGGER IF EXISTS "{trigger.name}" ON {_schema(schema)}."{trigger.table}"'))
        conn.execute(text(trigger.definition(schema)))


def names() -> Sequence[str]:
    """Both object kinds, sorted, for diagnostics."""
    return sorted([*GUARD_FUNCTIONS, *(trigger.name for trigger in GUARD_TRIGGERS)])
