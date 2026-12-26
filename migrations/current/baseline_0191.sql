--
-- PostgreSQL database dump
--

-- Dumped from database version 16.2
-- Dumped by pg_dump version 16.2

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: public; Type: SCHEMA; Schema: -; Owner: -
--

-- public namespace is pre-existing in a fresh PostgreSQL database; no application objects may exist.


--
-- Name: SCHEMA public; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON SCHEMA public IS 'standard public schema';


--
-- Name: action_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.action_type AS ENUM (
    'VIEW',
    'CREATE',
    'UPDATE',
    'DELETE',
    'ANALYZE',
    'MODERATE',
    'EXPORT',
    'CONFIGURE'
);


--
-- Name: analysis_period_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.analysis_period_type AS ENUM (
    'DAY',
    'WEEK',
    'MONTH',
    'CUSTOM'
);


--
-- Name: bot_action_status; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.bot_action_status AS ENUM (
    'PENDING',
    'APPROVED',
    'REJECTED',
    'EXECUTED',
    'FAILED',
    'CLAIMED',
    'UNKNOWN',
    'CANCELLED'
);


--
-- Name: bot_action_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.bot_action_type AS ENUM (
    'COMMENT',
    'REPLY',
    'DIRECT_MESSAGE',
    'POST',
    'REACTION',
    'MODERATION',
    'NOTIFICATION'
);


--
-- Name: bot_trigger_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.bot_trigger_type AS ENUM (
    'KEYWORD_MATCH',
    'SENTIMENT_THRESHOLD',
    'ACTIVITY_SPIKE',
    'USER_MENTION',
    'TIME_BASED',
    'MANUAL'
);


--
-- Name: llm_strategy_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.llm_strategy_type AS ENUM (
    'cost_efficient',
    'quality',
    'multimodal'
);


--
-- Name: notification_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.notification_type AS ENUM (
    'REPORT_READY',
    'MOOD_CHANGE',
    'TREND_ALERT',
    'TOPIC_RESUMED',
    'API_ERROR',
    'CONNECTION_ERROR',
    'SOURCE_INACTIVE',
    'RATE_LIMIT_WARNING',
    'BOT_COMMENT',
    'BOT_SKIPPED',
    'SYSTEM_BACKUP',
    'SYSTEM_UPDATE',
    'SUBSCRIBED_ACTIVITY',
    'KEYWORD_MENTION',
    'SOURCE_AUTH_REQUIRED'
);


--
-- Name: platform_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.platform_type AS ENUM (
    'vk',
    'telegram',
    'max'
);


--
-- Name: source_type; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.source_type AS ENUM (
    'USER',
    'GROUP',
    'CHANNEL',
    'CHAT',
    'PAGE',
    'PUBLIC',
    'EVENT',
    'MARKET',
    'ALBUM',
    'SUPERGROUP',
    'BOT',
    'BROADCAST',
    'SEARCH'
);


--
-- Name: block_maintenance_shadow(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.block_maintenance_shadow() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    PERFORM 1 FROM public.tenants WHERE id = NEW.tenant_id FOR KEY SHARE;
    IF EXISTS (SELECT FROM public.maintenance_schedules WHERE tenant_id = NEW.tenant_id
               AND name = NEW.name AND legacy_id IS NULL) THEN
        RAISE EXCEPTION 'maintenance owns this name' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: bump_contact_pii_marker(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.bump_contact_pii_marker() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN NEW.pii_updated_at := 1;
            ELSE NEW.pii_updated_at := OLD.pii_updated_at + 1; END IF;
            RETURN NEW;
        END; $$;


--
-- Name: check_llm_budget_reservation_receipt(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_llm_budget_reservation_receipt() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE receipt RECORD; BEGIN SELECT tenant_id, utc_day, tariff_state INTO receipt FROM "public".llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; IF NOT FOUND OR receipt.tenant_id IS DISTINCT FROM NEW.tenant_id OR receipt.utc_day IS DISTINCT FROM NEW.utc_day THEN RAISE EXCEPTION 'Reservation receipt binding differs' USING ERRCODE = '23503'; END IF; IF (receipt.tariff_state = 'undefined' AND NEW.ceiling_state <> 'undefined') OR (receipt.tariff_state = 'free' AND (NEW.ceiling_state <> 'bounded' OR NEW.ceiling_usd IS DISTINCT FROM 0 OR NEW.bound_version IS NOT NULL)) OR (receipt.tariff_state = 'known' AND (NEW.ceiling_state = 'undefined' OR (NEW.ceiling_state = 'bounded' AND (NEW.ceiling_usd IS NULL OR NEW.ceiling_usd <= 0)))) THEN RAISE EXCEPTION 'Reservation tariff basis differs' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_llm_outcome_receipt(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_llm_outcome_receipt() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE receipt RECORD; BEGIN SELECT tenant_id, pricing_policy_version, prepared_at, input_cost_per_1k, output_cost_per_1k, cache_read_cost_per_1m, cache_write_5m_cost_per_1m, cache_write_1h_cost_per_1m, pricing_token_unit INTO receipt FROM "public".llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; IF NOT FOUND OR receipt.tenant_id IS DISTINCT FROM NEW.tenant_id OR receipt.pricing_policy_version IS DISTINCT FROM NEW.pricing_policy_version OR NEW.observed_at < receipt.prepared_at THEN RAISE EXCEPTION 'Outcome receipt binding differs' USING ERRCODE = '23503'; END IF; IF NEW.price_source = 'receipt_tariff' AND NEW.cost_certainty = 'free' AND ((receipt.pricing_policy_version = 'provider-price-v1' AND (receipt.input_cost_per_1k IS DISTINCT FROM 0 OR receipt.output_cost_per_1k IS DISTINCT FROM 0)) OR (receipt.pricing_policy_version = 'cache-tariff-v2' AND (receipt.input_cost_per_1k IS DISTINCT FROM 0 OR receipt.output_cost_per_1k IS DISTINCT FROM 0 OR receipt.cache_read_cost_per_1m IS DISTINCT FROM 0 OR receipt.cache_write_5m_cost_per_1m IS DISTINCT FROM 0 OR receipt.cache_write_1h_cost_per_1m IS DISTINCT FROM 0))) THEN RAISE EXCEPTION 'Outcome free tariff differs' USING ERRCODE = '23514'; END IF; IF NEW.provider_price_state = 'resolved' AND (NEW.provider_cost_raw::numeric IS DISTINCT FROM NEW.cost_usd OR (NEW.cost_certainty = 'free') IS DISTINCT FROM (NEW.cost_usd = 0)) THEN RAISE EXCEPTION 'Outcome provider amount differs' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_maintenance_consent(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_maintenance_consent() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE previous record; BEGIN
    PERFORM 1 FROM public.maintenance_schedules WHERE tenant_id = NEW.tenant_id
        AND id = NEW.schedule_id AND name IN ('hourly-learn', 'weekly-reflect') FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'invalid maintenance consent scope' USING ERRCODE = '23514';
    END IF;
    SELECT id, payer_user_id, revoked INTO previous FROM public.maintenance_consents
        WHERE tenant_id = NEW.tenant_id AND schedule_id = NEW.schedule_id ORDER BY id DESC LIMIT 1;
    IF NEW.id <= 0 OR NEW.id <= previous.id OR
        (NEW.revoked AND (previous.payer_user_id IS DISTINCT FROM NEW.payer_user_id OR previous.revoked)) THEN
        RAISE EXCEPTION 'invalid maintenance consent order' USING ERRCODE = '23514';
    END IF;
    IF NOT NEW.revoked AND NOT EXISTS (
        SELECT FROM public.personal_billing_accounts a JOIN public.users u ON u.id = a.user_id
        JOIN public.tenant_users m ON m.user_id = a.user_id
        WHERE a.user_id = NEW.payer_user_id AND a.is_active AND a.configured_at IS NOT NULL
          AND u.is_active AND m.tenant_id = NEW.tenant_id AND m.is_active AND m.channel = 'web'
    ) THEN
        RAISE EXCEPTION 'maintenance payer unavailable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: check_personal_billing_cutover(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_billing_cutover() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE ready boolean; reviewer boolean; BEGIN SELECT is_active AND configured_at IS NOT NULL INTO ready FROM "public".personal_billing_accounts WHERE id = NEW.account_id; SELECT u.is_active AND r.codename = 'admin' INTO reviewer FROM "public".users u JOIN "public".roles r ON r.id = u.role_id WHERE u.id = NEW.reviewed_by_user_id; IF ready IS DISTINCT FROM TRUE OR reviewer IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Cutover requires configured account and active platform reviewer' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_legacy_attribution_consent(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_legacy_attribution_consent() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE account_owner integer; source_tenant integer; owner_active boolean; member_active boolean; BEGIN SELECT user_id INTO account_owner FROM "public".personal_billing_accounts WHERE id = NEW.account_id; IF account_owner IS DISTINCT FROM NEW.consented_by_user_id THEN RAISE EXCEPTION 'Legacy attribution consent must come from the account owner' USING ERRCODE = '23514'; END IF; SELECT is_active INTO owner_active FROM "public".users WHERE id = NEW.consented_by_user_id; IF owner_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Consent owner is inactive' USING ERRCODE = '23514'; END IF; IF NEW.dispatch_id IS NOT NULL THEN SELECT tenant_id INTO source_tenant FROM "public".llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; ELSE SELECT tenant_id INTO source_tenant FROM "public".llm_attempts WHERE attempt_key = NEW.attempt_key; END IF; IF source_tenant IS DISTINCT FROM NEW.tenant_id THEN RAISE EXCEPTION 'Legacy identity workspace differs' USING ERRCODE = '23514'; END IF; SELECT EXISTS (SELECT 1 FROM "public".tenant_users m WHERE m.tenant_id = NEW.tenant_id AND m.user_id = NEW.consented_by_user_id AND m.is_active) INTO member_active; IF member_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Consent owner has no active workspace membership' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_legacy_attribution_review(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_legacy_attribution_review() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE consent record; reviewer_active boolean; BEGIN SELECT * INTO consent FROM "public".personal_legacy_attribution_consents WHERE id = NEW.consent_id; IF consent.id IS NULL OR consent.source_key IS DISTINCT FROM NEW.source_key OR consent.dispatch_id IS DISTINCT FROM NEW.dispatch_id OR consent.attempt_key IS DISTINCT FROM NEW.attempt_key OR consent.tenant_id IS DISTINCT FROM NEW.tenant_id OR consent.account_id IS DISTINCT FROM NEW.account_id OR consent.consented_by_user_id IS DISTINCT FROM NEW.consented_by_user_id THEN RAISE EXCEPTION 'Reviewed legacy mapping differs from owner consent' USING ERRCODE = '23514'; END IF; SELECT u.is_active AND r.codename = 'admin' INTO reviewer_active FROM "public".users u JOIN "public".roles r ON r.id = u.role_id WHERE u.id = NEW.reviewed_by_user_id; IF reviewer_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Legacy mapping reviewer must be active platform admin' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_llm_billing_incident(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_llm_billing_incident() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE event_dispatch varchar(32); event_tenant integer; dispatch_tenant integer; reservation_account integer; reservation_day date; BEGIN SELECT dispatch_id, tenant_id INTO event_dispatch, event_tenant FROM "public".llm_outcome_events WHERE event_id = NEW.event_id; SELECT account_id, utc_day INTO reservation_account, reservation_day FROM "public".personal_llm_reservations WHERE dispatch_id = NEW.dispatch_id; SELECT tenant_id INTO dispatch_tenant FROM "public".personal_llm_dispatches WHERE dispatch_id = NEW.dispatch_id; IF event_dispatch IS DISTINCT FROM NEW.dispatch_id OR reservation_account IS DISTINCT FROM NEW.account_id OR reservation_day IS DISTINCT FROM NEW.utc_day OR event_tenant IS DISTINCT FROM dispatch_tenant THEN RAISE EXCEPTION 'Billing incident differs from its stored event/reservation' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_llm_bound_policy(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_llm_bound_policy() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE model_provider integer; model_snapshot varchar(200); provider_snapshot varchar(200); reviewer_active boolean; BEGIN SELECT m.provider_id, m.model_id, p.name INTO model_provider, model_snapshot, provider_snapshot FROM "public".llm_models m JOIN "public".llm_providers p ON p.id = m.provider_id WHERE m.id = NEW.model_row_id; IF model_provider IS DISTINCT FROM NEW.provider_row_id OR model_snapshot IS DISTINCT FROM NEW.model_id OR provider_snapshot IS DISTINCT FROM NEW.provider_name THEN RAISE EXCEPTION 'Bound policy provider/model mismatch' USING ERRCODE = '23514'; END IF; SELECT u.is_active AND r.codename = 'admin' INTO reviewer_active FROM "public".users u JOIN "public".roles r ON r.id = u.role_id WHERE u.id = NEW.reviewed_by_user_id; IF reviewer_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Bound policy reviewer must be active platform admin' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_llm_dispatch_account(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_llm_dispatch_account() RETURNS trigger
    LANGUAGE plpgsql
    AS $$  DECLARE valid boolean; task_tenant integer; task_payer integer; initiator_active boolean; member_active boolean; admin_active boolean; operator_active boolean; receipt_tenant integer; receipt_model integer; receipt_provider integer; BEGIN SELECT tenant_id, llm_model_row_id, llm_provider_row_id INTO receipt_tenant, receipt_model, receipt_provider FROM public.llm_dispatch_receipts WHERE dispatch_id = NEW.dispatch_id; IF receipt_tenant IS DISTINCT FROM NEW.tenant_id OR receipt_model IS DISTINCT FROM NEW.llm_model_row_id OR receipt_provider IS DISTINCT FROM NEW.llm_provider_row_id THEN RAISE EXCEPTION 'Personal dispatch must match its legacy receipt identity' USING ERRCODE = '23514'; END IF; SELECT a.is_active AND a.configured_at IS NOT NULL AND a.user_id = NEW.payer_user_id AND u.is_active INTO valid FROM public.personal_billing_accounts a JOIN public.users u ON u.id = a.user_id WHERE a.id = NEW.account_id; IF valid IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Dispatch payer account differs or is inactive' USING ERRCODE = '23514'; END IF; IF NEW.initiated_by_user_id IS NOT NULL THEN SELECT is_active INTO initiator_active FROM public.users WHERE id = NEW.initiated_by_user_id; IF initiator_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Dispatch initiator is inactive' USING ERRCODE = '23514'; END IF; END IF; IF NEW.agent_task_id IS NULL AND NEW.initiated_by_user_id IS DISTINCT FROM NEW.payer_user_id THEN RAISE EXCEPTION 'Non-task dispatch initiator must be the payer' USING ERRCODE = '23514'; END IF; IF NEW.agent_task_id IS NULL AND NEW.purpose = 'admin_probe' THEN SELECT EXISTS (SELECT 1 FROM public.users u JOIN public.roles r ON r.id = u.role_id WHERE u.id = NEW.payer_user_id AND u.is_active AND r.codename = 'admin') INTO admin_active; IF admin_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Admin probe payer must be active platform admin' USING ERRCODE = '23514'; END IF; END IF; IF NEW.agent_task_id IS NULL AND NEW.purpose <> 'admin_probe' THEN SELECT EXISTS (SELECT 1 FROM public.tenant_users m WHERE m.tenant_id = NEW.tenant_id AND m.user_id = NEW.payer_user_id AND m.is_active) INTO member_active; IF member_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Non-task payer workspace membership is inactive' USING ERRCODE = '23514'; END IF; END IF; IF NEW.agent_task_id IS NOT NULL THEN RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_llm_ledger_entry(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_llm_ledger_entry() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE valid boolean; event_dispatch varchar(32); event_tenant integer; dispatch_tenant integer; BEGIN SELECT (r.account_id = NEW.account_id AND r.utc_day = NEW.utc_day) INTO valid FROM "public".personal_llm_reservations r WHERE r.dispatch_id = NEW.dispatch_id; IF valid IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Ledger entry differs from its reservation' USING ERRCODE = '23514'; END IF; IF NEW.event_id IS NOT NULL THEN SELECT dispatch_id, tenant_id INTO event_dispatch, event_tenant FROM "public".llm_outcome_events WHERE event_id = NEW.event_id; SELECT tenant_id INTO dispatch_tenant FROM "public".personal_llm_dispatches WHERE dispatch_id = NEW.dispatch_id; IF event_dispatch IS DISTINCT FROM NEW.dispatch_id OR event_tenant IS NULL OR dispatch_tenant IS DISTINCT FROM event_tenant THEN RAISE EXCEPTION 'Ledger outcome does not match its dispatch workspace' USING ERRCODE = '23514'; END IF; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_llm_reservation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_llm_reservation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE a_limit numeric; prepared timestamptz; dispatch_account integer; cutover timestamptz; provider_id integer; dispatch_model_row_id integer; dispatch_provider_name varchar(200); dispatch_model_id varchar(200); policy_found boolean; BEGIN SELECT a.daily_limit_usd, d.prepared_at, d.account_id, c.effective_at, d.llm_provider_row_id, d.llm_model_row_id, d.provider_name, d.model_id INTO a_limit, prepared, dispatch_account, cutover, provider_id, dispatch_model_row_id, dispatch_provider_name, dispatch_model_id FROM "public".personal_llm_dispatches d JOIN "public".personal_billing_accounts a ON a.id = d.account_id LEFT JOIN "public".personal_billing_cutovers c ON c.account_id = d.account_id WHERE d.dispatch_id = NEW.dispatch_id; IF dispatch_account IS DISTINCT FROM NEW.account_id OR prepared IS NULL OR NEW.utc_day IS DISTINCT FROM (prepared AT TIME ZONE 'UTC')::date OR cutover IS NULL OR prepared < cutover THEN RAISE EXCEPTION 'Personal reservation has no active reviewed cutover/dispatch binding' USING ERRCODE = '23514'; END IF; IF a_limit IS NULL OR (a_limit = 0 AND NEW.cap_usd IS NOT NULL) OR (a_limit > 0 AND NEW.cap_usd IS DISTINCT FROM a_limit) THEN RAISE EXCEPTION 'Reservation cap differs from configured account policy' USING ERRCODE = '23514'; END IF; IF NEW.ceiling_state = 'bounded' AND NEW.ceiling_usd > 0 THEN SELECT EXISTS (SELECT 1 FROM "public".personal_llm_bound_policies p WHERE p.provider_row_id = provider_id AND p.model_row_id = dispatch_model_row_id AND p.provider_name = dispatch_provider_name AND p.model_id = dispatch_model_id AND p.version = NEW.bound_version) INTO policy_found; IF policy_found IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Reservation bound is not a reviewed policy' USING ERRCODE = '23514'; END IF; END IF; RETURN NEW; END; $$;


--
-- Name: check_personal_llm_reservation_state_event(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_personal_llm_reservation_state_event() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE event_dispatch varchar(32); event_tenant integer; dispatch_tenant integer; BEGIN IF NEW.latest_event_id IS NULL THEN RETURN NEW; END IF; SELECT dispatch_id, tenant_id INTO event_dispatch, event_tenant FROM "public".llm_outcome_events WHERE event_id = NEW.latest_event_id; SELECT tenant_id INTO dispatch_tenant FROM "public".personal_llm_dispatches WHERE dispatch_id = NEW.dispatch_id; IF event_dispatch IS DISTINCT FROM NEW.dispatch_id OR event_tenant IS DISTINCT FROM dispatch_tenant THEN RAISE EXCEPTION 'Reservation state event differs from its dispatch workspace' USING ERRCODE = '23514'; END IF; RETURN NEW; END; $$;


--
-- Name: check_task_billing_payer_consent(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.check_task_billing_payer_consent() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514'; END; $$;


--
-- Name: detach_document_case_evidence(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.detach_document_case_evidence() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            UPDATE public.knowledge_documents SET case_evidence_id = NULL
            WHERE tenant_id = OLD.tenant_id AND case_evidence_id = OLD.id;
            RETURN OLD;
        END; $$;


--
-- Name: detach_document_contact(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.detach_document_contact() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            UPDATE public.knowledge_documents SET contact_id = NULL
            WHERE tenant_id = OLD.tenant_id AND contact_id = OLD.id;
            RETURN OLD;
        END; $$;


--
-- Name: fence_maintenance_schedule(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fence_maintenance_schedule() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN IF NEW.agent_task_id IS NOT NULL THEN RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514'; END IF; RETURN NEW; END; $$;


--
-- Name: file_insight_object_hook(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.file_insight_object_hook() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      UPDATE "public".file_insight_object_states SET epoch=replace(gen_random_uuid()::text,'-','') WHERE object_id=OLD.id;
      DELETE FROM "public".file_insight_attempts WHERE object_id=OLD.id;
      RETURN NULL;
    END; $$;


--
-- Name: file_insight_revoke_hook(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.file_insight_revoke_hook() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      IF TG_TABLE_NAME='workspace_connections' THEN
        PERFORM "public".invalidate_file_insights(OLD.tenant_id,NULL,OLD.id);
      ELSIF TG_TABLE_NAME='workspace_connection_secrets' THEN
        IF TG_OP='INSERT' THEN
          PERFORM "public".invalidate_file_insights(NULL,NULL,NEW.connection_id);
        ELSE
          PERFORM "public".invalidate_file_insights(NULL,NULL,OLD.connection_id);
        END IF;
      ELSIF TG_TABLE_NAME='tenant_users' THEN
        PERFORM "public".invalidate_file_insights(OLD.tenant_id,OLD.user_id,NULL);
      ELSIF TG_TABLE_NAME='users' THEN
        PERFORM "public".invalidate_file_insights(NULL,OLD.id,NULL);
      ELSIF TG_TABLE_NAME='tenants' THEN
        PERFORM "public".invalidate_file_insights(OLD.id,NULL,NULL);
      ELSIF TG_TABLE_NAME='workspace_roles' THEN
        PERFORM "public".invalidate_file_insights(m.tenant_id,m.user_id,NULL)
          FROM "public".tenant_users m WHERE m.role_id=OLD.id;
      ELSIF TG_TABLE_NAME='workspace_role_permission' THEN
        IF TG_OP='INSERT' THEN
          PERFORM "public".invalidate_file_insights(m.tenant_id,m.user_id,NULL)
            FROM "public".tenant_users m WHERE m.role_id=NEW.role_id;
        ELSE
          PERFORM "public".invalidate_file_insights(m.tenant_id,m.user_id,NULL)
            FROM "public".tenant_users m WHERE m.role_id=OLD.role_id;
        END IF;
      END IF;
      RETURN NULL;
    END; $$;


--
-- Name: guard_action_audit_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_action_audit_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN IF TG_OP = 'DELETE' AND current_setting('app.action_audit_retention', true) = 'on' THEN RETURN OLD; END IF; RAISE EXCEPTION 'Action audit evidence is immutable outside retention cleanup' USING ERRCODE = '55000'; END; $$;


--
-- Name: guard_document_revision_content(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_document_revision_content() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF ROW(NEW.id, NEW.tenant_id, NEW.document_id, NEW.version, NEW.body_text, NEW.content_hash, NEW.author, NEW.created_at, NEW.unsupported_terms_note, NEW.change_description) IS DISTINCT FROM ROW(OLD.id, OLD.tenant_id, OLD.document_id, OLD.version, OLD.body_text, OLD.content_hash, OLD.author, OLD.created_at, OLD.unsupported_terms_note, OLD.change_description) OR (
            NEW.author_user_id IS DISTINCT FROM OLD.author_user_id AND NOT (
                NEW.author_user_id IS NULL AND OLD.author_user_id IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM public.users WHERE id = OLD.author_user_id)
            )
        ) THEN
                RAISE EXCEPTION 'Document revision content is immutable; append a revision'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END; $$;


--
-- Name: guard_file_observation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_file_observation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN
            RAISE EXCEPTION 'File metadata observations are immutable'
                USING ERRCODE = '23514';
        END; $$;


--
-- Name: guard_llm_catalog_custody(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_llm_catalog_custody() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE catalog_kind varchar(16); catalog_owner integer; parent_catalog integer; parent_owner integer; BEGIN IF TG_OP = 'UPDATE' AND NEW.catalog_id IS DISTINCT FROM OLD.catalog_id THEN RAISE EXCEPTION 'Catalog custody is immutable' USING ERRCODE = '23514'; END IF; IF TG_OP = 'INSERT' AND NEW.catalog_id IS NULL THEN IF NEW.owner_user_id IS NULL THEN RAISE EXCEPTION 'Explicit platform catalog required' USING ERRCODE = '23514'; END IF; IF TG_TABLE_NAME = 'llm_providers' THEN PERFORM id FROM "public".users WHERE id = NEW.owner_user_id AND is_active IS TRUE FOR UPDATE; IF NOT FOUND THEN RAISE EXCEPTION 'Active personal owner required' USING ERRCODE = '23514'; END IF; INSERT INTO "public".llm_catalogs (kind, owner_user_id) VALUES ('personal', NEW.owner_user_id) ON CONFLICT (owner_user_id) WHERE kind = 'personal' DO NOTHING; SELECT id INTO NEW.catalog_id FROM "public".llm_catalogs WHERE kind = 'personal' AND owner_user_id = NEW.owner_user_id; ELSE SELECT catalog_id, owner_user_id INTO parent_catalog, parent_owner FROM "public".llm_providers WHERE id = NEW.provider_id; IF NOT FOUND THEN RAISE EXCEPTION 'Provider does not exist' USING ERRCODE = '23503'; END IF; IF parent_owner IS DISTINCT FROM NEW.owner_user_id THEN RAISE EXCEPTION 'Personal provider owner mismatch' USING ERRCODE = '23514'; END IF; NEW.catalog_id := parent_catalog; END IF; END IF; SELECT kind, owner_user_id INTO catalog_kind, catalog_owner FROM "public".llm_catalogs WHERE id = NEW.catalog_id; IF catalog_kind IS NULL THEN RAISE EXCEPTION 'Catalog % does not exist', NEW.catalog_id USING ERRCODE = '23503'; END IF; IF catalog_kind = 'platform' THEN IF NEW.owner_user_id IS NOT NULL THEN RAISE EXCEPTION 'Platform catalog rows must not retain an owner' USING ERRCODE = '23514'; END IF; ELSIF catalog_kind = 'personal' THEN IF NEW.owner_user_id IS DISTINCT FROM catalog_owner THEN RAISE EXCEPTION 'Retained owner must equal the personal catalog owner' USING ERRCODE = '23514'; END IF; ELSE RAISE EXCEPTION 'Unknown catalog kind' USING ERRCODE = '23514'; END IF; IF TG_TABLE_NAME = 'llm_models' THEN SELECT catalog_id INTO parent_catalog FROM "public".llm_providers WHERE id = NEW.provider_id; IF parent_catalog IS DISTINCT FROM NEW.catalog_id THEN RAISE EXCEPTION 'Model catalog must equal its provider catalog' USING ERRCODE = '23514'; END IF; END IF; RETURN NEW; END;  $$;


--
-- Name: guard_llm_catalog_identity(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_llm_catalog_identity() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN IF TG_OP = 'UPDATE' AND (NEW.kind IS DISTINCT FROM OLD.kind OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id) THEN RAISE EXCEPTION 'Catalog identity is immutable' USING ERRCODE = '23514'; END IF; RETURN NEW; END;  $$;


--
-- Name: guard_llm_credential_version(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_llm_credential_version() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.credential_version <> 1 THEN
                    RAISE EXCEPTION 'Credential version must start at one';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.credential_version IS DISTINCT FROM OLD.credential_version THEN
                IF pg_trigger_depth() = 2 AND NEW.credential_version = OLD.credential_version + 1 THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Credential version is database managed';
            END IF;
            IF ROW(NEW.encrypted_api_key, NEW.base_url, NEW.auth_header, NEW.api_format, NEW.is_active, NEW.owner_user_id)
                IS DISTINCT FROM
                ROW(OLD.encrypted_api_key, OLD.base_url, OLD.auth_header, OLD.api_format, OLD.is_active, OLD.owner_user_id)
            THEN
                NEW.credential_version := OLD.credential_version + 1;
            END IF;
            RETURN NEW;
        END $$;


--
-- Name: guard_llm_managed_retirement(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_llm_managed_retirement() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN IF TG_OP = 'DELETE' THEN IF EXISTS (SELECT 1 FROM "public".llm_catalogs WHERE id = OLD.catalog_id AND kind = 'platform') THEN RAISE EXCEPTION 'Managed rows must be deactivated, not deleted' USING ERRCODE = '23514'; END IF; RETURN OLD; END IF; RETURN NEW; END;  $$;


--
-- Name: guard_llm_model_capability(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_llm_model_capability() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN IF (TG_OP = 'INSERT' AND NEW.capabilities IS NULL) OR (TG_OP = 'UPDATE' AND NEW.model_type IS DISTINCT FROM OLD.model_type AND NEW.capabilities IS NOT DISTINCT FROM OLD.capabilities) THEN IF NOT EXISTS (SELECT 1 FROM unnest(string_to_array(NEW.model_type, ',')) AS t WHERE btrim(t) <> '' AND btrim(t) NOT IN ('text','image','video','embedding','audio')) THEN SELECT jsonb_agg(DISTINCT btrim(t) ORDER BY btrim(t)) INTO NEW.capabilities FROM unnest(string_to_array(NEW.model_type, ',')) AS t WHERE btrim(t) <> ''; ELSIF NEW.owner_user_id IS NOT NULL THEN NEW.capabilities := NULL; ELSE RAISE EXCEPTION 'Unknown platform model capability' USING ERRCODE = '23514'; END IF; END IF; IF NEW.capabilities IS NOT NULL THEN IF jsonb_typeof(NEW.capabilities) <> 'array' THEN RAISE EXCEPTION 'Capabilities must be a JSON array' USING ERRCODE = '23514'; END IF; IF EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.capabilities) AS e(value) WHERE e.value NOT IN ('text','image','video','embedding','audio')) THEN RAISE EXCEPTION 'Unknown model capability' USING ERRCODE = '23514'; END IF; IF (SELECT count(*) FROM jsonb_array_elements_text(NEW.capabilities)) <> (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(NEW.capabilities) AS e(value)) THEN RAISE EXCEPTION 'Duplicate model capability' USING ERRCODE = '23514'; END IF; IF (SELECT array_agg(value ORDER BY value) FROM jsonb_array_elements_text(NEW.capabilities) AS e(value)) IS DISTINCT FROM (SELECT array_agg(DISTINCT t ORDER BY t) FROM unnest(string_to_array(NEW.model_type, ',')) AS t WHERE btrim(t) <> '') THEN RAISE EXCEPTION 'Legacy model_type must name exactly the capability set' USING ERRCODE = '23514'; END IF; END IF; RETURN NEW; END;  $$;


--
-- Name: guard_llm_provider_credential_custody(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_llm_provider_credential_custody() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE catalog_kind varchar(16); BEGIN SELECT kind INTO catalog_kind FROM "public".llm_catalogs WHERE id = NEW.catalog_id; IF catalog_kind = 'platform' THEN IF NEW.encrypted_api_key IS NOT NULL THEN RAISE EXCEPTION 'Platform providers must not store personal key material' USING ERRCODE = '23514'; END IF; ELSIF catalog_kind = 'personal' THEN IF NEW.managed_credential_ref IS NOT NULL THEN RAISE EXCEPTION 'Personal providers must not reference managed credentials' USING ERRCODE = '23514'; END IF; ELSE RAISE EXCEPTION 'Unknown catalog kind' USING ERRCODE = '23514'; END IF; RETURN NEW; END;  $$;


--
-- Name: guard_personal_catalog_owner(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_personal_catalog_owner() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
          IF NEW.owner_user_id<>OLD.owner_user_id THEN
            RAISE EXCEPTION 'Personal catalog ownership is immutable' USING ERRCODE='23514';
          END IF;
          IF TG_TABLE_NAME='llm_models' THEN
            IF NEW.provider_id<>OLD.provider_id THEN
              RAISE EXCEPTION 'Model provider is immutable' USING ERRCODE='23514';
            END IF;
          END IF;
          RETURN NEW;
        END $$;


--
-- Name: guard_plan_model_grant_platform(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_plan_model_grant_platform() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ DECLARE catalog_kind varchar(16); catalog_active boolean; model_active boolean; provider_active boolean; supported boolean; BEGIN SELECT c.kind, c.is_active, m.is_active, p.is_active INTO catalog_kind, catalog_active, model_active, provider_active FROM "public".llm_models m JOIN "public".llm_providers p ON p.id = m.provider_id AND p.catalog_id = m.catalog_id JOIN "public".llm_catalogs c ON c.id = m.catalog_id WHERE m.id = NEW.llm_model_id; IF catalog_kind IS DISTINCT FROM 'platform' THEN RAISE EXCEPTION 'Platform model required' USING ERRCODE = '23514'; END IF; IF TG_OP = 'UPDATE' AND NEW.plan = OLD.plan AND NEW.capability = OLD.capability AND NEW.llm_model_id = OLD.llm_model_id AND NEW.is_default IS FALSE AND (NEW.is_active IS FALSE OR NEW.is_active IS NOT DISTINCT FROM OLD.is_active) THEN RETURN NEW; END IF; IF catalog_active IS DISTINCT FROM TRUE OR model_active IS DISTINCT FROM TRUE OR provider_active IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Plan grants accept models of an active platform catalog only' USING ERRCODE = '23514'; END IF; SELECT coalesce(jsonb_typeof(m.capabilities) = 'array' AND m.capabilities ? NEW.capability, false) INTO supported FROM "public".llm_models m WHERE m.id = NEW.llm_model_id; IF supported IS DISTINCT FROM TRUE THEN RAISE EXCEPTION 'Granted capability is not supported by the model' USING ERRCODE = '23514'; END IF; RETURN NEW; END;  $$;


--
-- Name: guard_task_binding(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_task_binding() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ 
            BEGIN
                IF TG_OP='UPDATE' AND NEW.tenant_id<>OLD.tenant_id THEN
                    RAISE EXCEPTION 'Workspace ownership is immutable' USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END; $$;


--
-- Name: guard_workspace_offboarding_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_workspace_offboarding_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Workspace offboarding evidence is immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: invalidate_file_insights(integer, integer, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.invalidate_file_insights(t integer, o integer, c integer) RETURNS void
    LANGUAGE plpgsql
    AS $$
    DECLARE r record;
    BEGIN
      FOR r IN SELECT connection_id FROM "public".file_insight_mounts
        WHERE (t IS NULL OR tenant_id=t) AND (o IS NULL OR owner_id=o)
          AND (c IS NULL OR connection_id=c) ORDER BY connection_id FOR UPDATE
      LOOP
        UPDATE "public".file_insight_mounts SET processing_allowed=false, retention_allowed=false,
          owner_epoch=replace(gen_random_uuid()::text,'-',''),
          connection_epoch=replace(gen_random_uuid()::text,'-',''),
          consent_revision=replace(gen_random_uuid()::text,'-','') WHERE connection_id=r.connection_id;
        DELETE FROM "public".file_insight_attempts WHERE connection_id=r.connection_id;
      END LOOP;
    END; $$;


--
-- Name: invalidate_llm_endpoint_version(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.invalidate_llm_endpoint_version() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF ROW(NEW.custom_endpoint_path, NEW.model_id, NEW.is_active)
                IS DISTINCT FROM ROW(OLD.custom_endpoint_path, OLD.model_id, OLD.is_active)
            THEN
                UPDATE public.llm_providers SET credential_version = credential_version + 1
                    WHERE id = NEW.provider_id AND owner_user_id = NEW.owner_user_id;
            END IF;
            RETURN NEW;
        END $$;


--
-- Name: preserve_source_lane(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.preserve_source_lane() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.lane_private THEN
                IF (NEW.owner_task_id IS NOT NULL AND NEW.owner_task_id IS DISTINCT FROM OLD.owner_task_id)
                    OR (NEW.owner_card_id IS NOT NULL AND NEW.owner_card_id IS DISTINCT FROM OLD.owner_card_id) THEN
                    RAISE EXCEPTION 'source lane cannot be reassigned' USING ERRCODE = '23514';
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
        END;
        $$;


--
-- Name: protect_brief_writer_history(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.protect_brief_writer_history() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
        DECLARE
          expected_generation integer;
        BEGIN
          IF TG_OP = 'DELETE' THEN
            IF EXISTS (SELECT 1 FROM public.tenants WHERE id = OLD.tenant_id) THEN
              RAISE EXCEPTION 'Brief writer tombstone must remain for its workspace';
            END IF;
            RETURN OLD;
          END IF;
          expected_generation := OLD.generation;
          IF NEW.writer IS DISTINCT FROM OLD.writer THEN
            expected_generation := expected_generation + 1;
          END IF;
          IF ROW(NEW.tenant_id, NEW.user_id, NEW.alias_id, NEW.settings_id, NEW.settings_revision,
                 NEW.definition_hash, NEW.original_due_at, NEW.legacy_predecessor_job_id)
              IS DISTINCT FROM
             ROW(OLD.tenant_id, OLD.user_id, OLD.alias_id, OLD.settings_id, OLD.settings_revision,
                 OLD.definition_hash, OLD.original_due_at, OLD.legacy_predecessor_job_id)
             OR NEW.generation <> expected_generation
             OR (OLD.writer = 'hold' AND NEW.writer <> 'hold') THEN
            RAISE EXCEPTION 'Brief writer identity or generation changed incorrectly';
          END IF;
          RETURN NEW;
        END;
        $$;


--
-- Name: protect_brief_writer_history_truncate(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.protect_brief_writer_history_truncate() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
        BEGIN
          RAISE EXCEPTION 'Brief writer custody tombstones must not be truncated';
        END;
        $$;


--
-- Name: reject_llm_budget_reservation_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_llm_budget_reservation_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Budget reservation is immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_llm_dispatch_reservation_events_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_llm_dispatch_reservation_events_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$BEGIN RAISE EXCEPTION 'Dispatch reservation events are immutable' USING ERRCODE = '55000'; END;$$;


--
-- Name: reject_llm_outcome_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_llm_outcome_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Outcome evidence is immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_llm_receipt_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_llm_receipt_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Dispatch receipts are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_llm_token_allowance_reservations_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_llm_token_allowance_reservations_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$BEGIN RAISE EXCEPTION 'Token allowance reservation evidence is immutable' USING ERRCODE = '55000'; END;$$;


--
-- Name: reject_maintenance_consents_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_maintenance_consents_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'Maintenance consents are immutable' USING ERRCODE = '55000';
END;
$$;


--
-- Name: reject_personal_billing_cutovers_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_billing_cutovers_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Billing cutovers are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_legacy_attribution_consents_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_legacy_attribution_consents_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Legacy billing attribution evidence is immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_legacy_attributions_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_legacy_attributions_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Legacy billing attribution evidence is immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_llm_billing_incidents_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_llm_billing_incidents_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Billing incidents are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_llm_bound_policies_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_llm_bound_policies_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Bound policies are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_llm_dispatches_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_llm_dispatches_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Personal dispatch attribution is immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_llm_ledger_entries_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_llm_ledger_entries_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Personal ledger entries are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_personal_llm_reservations_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_personal_llm_reservations_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Personal reservations are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: reject_task_billing_payers_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_task_billing_payers_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'Task payer consents are immutable' USING ERRCODE = '55000'; END; $$;


--
-- Name: service_plan_policy_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.service_plan_policy_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN
            RAISE EXCEPTION 'Service plan policy versions are immutable; insert a new version';
        END $$;


--
-- Name: set_document_current_revision(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.set_document_current_revision() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        DECLARE prior_id integer; prior_version integer;
        BEGIN
            SELECT d.current_revision_id INTO prior_id FROM public.knowledge_documents d
            WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.document_id FOR UPDATE;
            IF prior_id IS NOT NULL THEN
                SELECT r.version INTO prior_version FROM public.document_revisions r
                WHERE r.tenant_id = NEW.tenant_id AND r.document_id = NEW.document_id AND r.id = prior_id;
            END IF;
            IF prior_id IS NULL OR NEW.version > prior_version THEN
                UPDATE public.knowledge_documents SET current_revision_id = NEW.id
                WHERE tenant_id = NEW.tenant_id AND id = NEW.document_id;
            END IF;
            RETURN NEW;
        END; $$;


--
-- Name: t101_check_receipt(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.t101_check_receipt() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF EXISTS (SELECT FROM public.llm_dispatch_receipts
                       WHERE dispatch_id = NEW.dispatch_id AND tenant_id = NEW.tenant_id
                         AND agent_task_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Retired schedule receipt' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;


--
-- Name: t101_refuse_legacy(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.t101_refuse_legacy() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514';
        END $$;


SET default_table_access_method = heap;

--
-- Name: action_audit_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.action_audit_events (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    event_id character varying(32) NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    actor_kind character varying(16) NOT NULL,
    actor_id character varying(64) NOT NULL,
    action character varying(80) NOT NULL,
    resource_kind character varying(40),
    resource_id character varying(128),
    outcome character varying(16) NOT NULL,
    reason_code character varying(64),
    request_id character varying(128),
    job_id integer,
    receipt_ref character varying(160),
    CONSTRAINT ck_action_audit_events_action CHECK (((action)::text = ANY ((ARRAY['calendar.event_create'::character varying, 'calendar.event_delete'::character varying, 'calendar.event_update'::character varying, 'commands.approve'::character varying, 'commands.create'::character varying, 'commands.execute'::character varying, 'comms.campaign_approve'::character varying, 'comms.campaign_create'::character varying, 'comms.campaign_send'::character varying, 'crm.contact_create'::character varying, 'crm.contact_delete'::character varying, 'crm.contact_update'::character varying, 'documents.approve'::character varying, 'documents.create'::character varying, 'documents.export'::character varying, 'files.connector.fetch'::character varying, 'files.connector.index_delete'::character varying, 'files.connector.register'::character varying, 'files.connector.revoke'::character varying, 'files.connector.search'::character varying, 'files.policy_update'::character varying, 'onec.audit_export'::character varying, 'onec.command_approve'::character varying, 'onec.command_execute'::character varying, 'planner.task_complete'::character varying, 'planner.task_create'::character varying, 'planner.task_update'::character varying, 'scheduling.maintenance_admit'::character varying, 'scheduling.task_admit'::character varying])::text[]))),
    CONSTRAINT ck_action_audit_events_actor_id CHECK (((((actor_kind)::text = 'user'::text) AND ((actor_id)::text ~ '^[1-9][0-9]{0,9}$'::text)) OR (((actor_kind)::text = 'service'::text) AND ((actor_id)::text = 'task_runner'::text)) OR (((actor_kind)::text = 'scheduler'::text) AND ((actor_id)::text = 'scheduler'::text)))),
    CONSTRAINT ck_action_audit_events_actor_kind CHECK (((actor_kind)::text = ANY (ARRAY[('user'::character varying)::text, ('service'::character varying)::text, ('scheduler'::character varying)::text]))),
    CONSTRAINT ck_action_audit_events_event_id CHECK (((event_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_action_audit_events_job_id CHECK (((job_id IS NULL) OR ((job_id > 0) AND (job_id <= 2147483647)))),
    CONSTRAINT ck_action_audit_events_outcome CHECK (((outcome)::text = ANY (ARRAY[('succeeded'::character varying)::text, ('unknown'::character varying)::text]))),
    CONSTRAINT ck_action_audit_events_reason_code CHECK (((((action)::text = 'scheduling.task_admit'::text) AND ((((outcome)::text = 'succeeded'::text) AND (reason_code IS NULL)) OR (((outcome)::text = 'unknown'::text) AND ((reason_code)::text = 'launch_unconfirmed'::text)))) OR (((action)::text <> 'scheduling.task_admit'::text) AND ((((outcome)::text = 'succeeded'::text) AND (reason_code IS NULL)) OR (((outcome)::text = 'unknown'::text) AND (reason_code IS NOT NULL) AND ((((action)::text = 'calendar.event_create'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'calendar.event_delete'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'calendar.event_update'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'commands.approve'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'commands.create'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'commands.execute'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'comms.campaign_approve'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'comms.campaign_create'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'comms.campaign_send'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'crm.contact_create'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'crm.contact_delete'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'crm.contact_update'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'documents.approve'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'documents.create'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'documents.export'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'files.connector.fetch'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'files.connector.index_delete'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'files.connector.register'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'files.connector.revoke'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'files.connector.search'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'files.policy_update'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'onec.audit_export'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'onec.command_approve'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'onec.command_execute'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'planner.task_complete'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'planner.task_create'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'planner.task_update'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'scheduling.maintenance_admit'::text) AND ((reason_code)::text = 'operation_unconfirmed'::text)) OR (((action)::text = 'scheduling.task_admit'::text) AND ((reason_code)::text = 'launch_unconfirmed'::text)))))))),
    CONSTRAINT ck_action_audit_events_receipt_ref CHECK ((receipt_ref IS NULL)),
    CONSTRAINT ck_action_audit_events_request_id CHECK ((request_id IS NULL)),
    CONSTRAINT ck_action_audit_events_resource_id CHECK (((resource_id IS NULL) OR ((resource_id)::text ~ '^[1-9][0-9]{0,9}$'::text))),
    CONSTRAINT ck_action_audit_events_resource_kind CHECK (((((action)::text = 'scheduling.task_admit'::text) AND (resource_kind IS NULL)) OR ((resource_kind IS NOT NULL) AND ((((action)::text = 'calendar.event_create'::text) AND ((resource_kind)::text = 'event'::text)) OR (((action)::text = 'calendar.event_delete'::text) AND ((resource_kind)::text = 'event'::text)) OR (((action)::text = 'calendar.event_update'::text) AND ((resource_kind)::text = 'event'::text)) OR (((action)::text = 'commands.approve'::text) AND ((resource_kind)::text = 'command'::text)) OR (((action)::text = 'commands.create'::text) AND ((resource_kind)::text = 'command'::text)) OR (((action)::text = 'commands.execute'::text) AND ((resource_kind)::text = 'command'::text)) OR (((action)::text = 'comms.campaign_approve'::text) AND ((resource_kind)::text = 'campaign'::text)) OR (((action)::text = 'comms.campaign_create'::text) AND ((resource_kind)::text = 'campaign'::text)) OR (((action)::text = 'comms.campaign_send'::text) AND ((resource_kind)::text = 'campaign'::text)) OR (((action)::text = 'crm.contact_create'::text) AND ((resource_kind)::text = 'contact'::text)) OR (((action)::text = 'crm.contact_delete'::text) AND ((resource_kind)::text = 'contact'::text)) OR (((action)::text = 'crm.contact_update'::text) AND ((resource_kind)::text = 'contact'::text)) OR (((action)::text = 'documents.approve'::text) AND ((resource_kind)::text = 'document'::text)) OR (((action)::text = 'documents.create'::text) AND ((resource_kind)::text = 'document'::text)) OR (((action)::text = 'documents.export'::text) AND ((resource_kind)::text = 'document'::text)) OR (((action)::text = 'files.connector.fetch'::text) AND ((resource_kind)::text = 'local_connector'::text)) OR (((action)::text = 'files.connector.index_delete'::text) AND ((resource_kind)::text = 'local_connector'::text)) OR (((action)::text = 'files.connector.register'::text) AND ((resource_kind)::text = 'local_connector'::text)) OR (((action)::text = 'files.connector.revoke'::text) AND ((resource_kind)::text = 'local_connector'::text)) OR (((action)::text = 'files.connector.search'::text) AND ((resource_kind)::text = 'local_connector'::text)) OR (((action)::text = 'files.policy_update'::text) AND ((resource_kind)::text = 'workspace_connection'::text)) OR (((action)::text = 'onec.audit_export'::text) AND ((resource_kind)::text = 'workspace'::text)) OR (((action)::text = 'onec.command_approve'::text) AND ((resource_kind)::text = 'command'::text)) OR (((action)::text = 'onec.command_execute'::text) AND ((resource_kind)::text = 'command'::text)) OR (((action)::text = 'planner.task_complete'::text) AND ((resource_kind)::text = 'task'::text)) OR (((action)::text = 'planner.task_create'::text) AND ((resource_kind)::text = 'task'::text)) OR (((action)::text = 'planner.task_update'::text) AND ((resource_kind)::text = 'task'::text)) OR (((action)::text = 'scheduling.maintenance_admit'::text) AND ((resource_kind)::text = 'maintenance_schedule'::text)) OR (((action)::text = 'scheduling.task_admit'::text) AND ((resource_kind)::text = 'agent_task'::text))))))
);


--
-- Name: action_audit_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.action_audit_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: action_audit_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.action_audit_events_id_seq OWNED BY public.action_audit_events.id;


--
-- Name: agent_feedback; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_feedback (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    session_id integer NOT NULL,
    message_id integer,
    vote character varying(10) NOT NULL,
    note text,
    voter_channel character varying(20),
    voter_external_id character varying(100),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: COLUMN agent_feedback.vote; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_feedback.vote IS 'good | bad';


--
-- Name: COLUMN agent_feedback.note; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_feedback.note IS 'Free-text complaint attached to /bad';


--
-- Name: COLUMN agent_feedback.voter_external_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_feedback.voter_external_id IS 'Channel user id of the voter';


--
-- Name: agent_feedback_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.agent_feedback_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: agent_feedback_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.agent_feedback_id_seq OWNED BY public.agent_feedback.id;


--
-- Name: agent_memory; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_memory (
    id integer NOT NULL,
    scope character varying(20) DEFAULT 'global'::character varying NOT NULL,
    key character varying(100) NOT NULL,
    value text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL,
    source character varying(20) DEFAULT 'manual'::character varying NOT NULL,
    confidence double precision DEFAULT 1.0 NOT NULL,
    evidence_message_id integer,
    user_id integer
);


--
-- Name: COLUMN agent_memory.source; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_memory.source IS 'manual (memory_set) | learn (extracted from chat) | reflect (post-dedup)';


--
-- Name: COLUMN agent_memory.evidence_message_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_memory.evidence_message_id IS 'Chat message this fact was learned from (FK is SET NULL: messages can be cleared)';


--
-- Name: agent_memory_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.agent_memory_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: agent_memory_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.agent_memory_id_seq OWNED BY public.agent_memory.id;


--
-- Name: agent_messages; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_messages (
    id integer NOT NULL,
    session_id integer NOT NULL,
    role character varying(20) NOT NULL,
    content text,
    tool_calls json,
    tool_name character varying(64),
    tokens integer,
    cost double precision,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL
);


--
-- Name: agent_messages_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.agent_messages_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: agent_messages_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.agent_messages_id_seq OWNED BY public.agent_messages.id;


--
-- Name: agent_scenarios; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_scenarios (
    id integer NOT NULL,
    name character varying(255) NOT NULL,
    is_active boolean,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    content_types json,
    scope json,
    description text,
    analysis_types json,
    llm_strategy public.llm_strategy_type,
    text_llm_model_id integer,
    image_llm_model_id integer,
    video_llm_model_id integer,
    tenant_id integer NOT NULL,
    is_default boolean DEFAULT false NOT NULL,
    max_tokens integer,
    output_schema json,
    base_prompt text,
    media_overrides json,
    summary_prompt text,
    task_type character varying(32) DEFAULT 'social'::character varying NOT NULL,
    thinking_effort character varying(16) DEFAULT 'medium'::character varying NOT NULL,
    CONSTRAINT ck_agent_scenarios_task_type CHECK (((task_type)::text = ANY ((ARRAY['social'::character varying, 'mail'::character varying, 'documents'::character varying, 'general'::character varying, 'crm'::character varying])::text[]))),
    CONSTRAINT ck_agent_scenarios_thinking_effort CHECK (((thinking_effort)::text = ANY ((ARRAY['low'::character varying, 'medium'::character varying, 'high'::character varying])::text[])))
);


--
-- Name: COLUMN agent_scenarios.text_llm_model_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_scenarios.text_llm_model_id IS 'Specific LLM model for text analysis';


--
-- Name: COLUMN agent_scenarios.image_llm_model_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_scenarios.image_llm_model_id IS 'Specific LLM model for image analysis';


--
-- Name: COLUMN agent_scenarios.video_llm_model_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_scenarios.video_llm_model_id IS 'Specific LLM model for video analysis';


--
-- Name: COLUMN agent_scenarios.is_default; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_scenarios.is_default IS 'Default scenario for the tenant when a source has none assigned';


--
-- Name: COLUMN agent_scenarios.max_tokens; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_scenarios.max_tokens IS 'Max tokens for LLM responses in this scenario';


--
-- Name: COLUMN agent_scenarios.output_schema; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.agent_scenarios.output_schema IS 'JSON Schema for structured LLM output (lazily generated from analysis_types)';


--
-- Name: agent_sessions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_sessions (
    id integer NOT NULL,
    channel character varying(20) NOT NULL,
    chat_id character varying(100) NOT NULL,
    kind character varying(20) DEFAULT 'private'::character varying NOT NULL,
    is_owner boolean DEFAULT false NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    state json,
    last_message_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL
);


--
-- Name: agent_sessions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.agent_sessions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: agent_sessions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.agent_sessions_id_seq OWNED BY public.agent_sessions.id;


--
-- Name: ai_analytics; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ai_analytics (
    id integer NOT NULL,
    source_id integer NOT NULL,
    analysis_date date DEFAULT CURRENT_DATE,
    period_type public.analysis_period_type NOT NULL,
    summary_data json DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    topic_chain_id character varying(100),
    parent_analysis_id integer,
    llm_model character varying(100),
    prompt_text text,
    response_payload json,
    request_tokens integer,
    response_tokens integer,
    estimated_cost numeric(14,6),
    provider_type character varying(100),
    media_types json,
    main_topics json,
    tenant_id integer NOT NULL,
    content_hash character varying(64),
    chain_label character varying(255),
    normalized_label character varying(255),
    analysis_fingerprint character varying(64) DEFAULT 'legacy'::character varying NOT NULL,
    producer_job_id integer
);


--
-- Name: COLUMN ai_analytics.estimated_cost; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.ai_analytics.estimated_cost IS 'Estimated cost in USD cents at 1e-8 USD precision (NULL = unknown or free)';


--
-- Name: COLUMN ai_analytics.main_topics; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.ai_analytics.main_topics IS 'Main topics extracted from AI analysis for theme matching';


--
-- Name: COLUMN ai_analytics.content_hash; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.ai_analytics.content_hash IS 'SHA256 hex digest of the analyzed content payload for deduplication';


--
-- Name: COLUMN ai_analytics.chain_label; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.ai_analytics.chain_label IS 'Human-readable name of the topic chain (latest analysis_title or top topic)';


--
-- Name: COLUMN ai_analytics.normalized_label; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.ai_analytics.normalized_label IS 'Normalized topic label for chain deduplication (lowercase, ё→е, stemmed)';


--
-- Name: ai_analytics_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.ai_analytics_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: ai_analytics_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.ai_analytics_id_seq OWNED BY public.ai_analytics.id;


--
-- Name: alembic_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.alembic_version (
    version_num character varying(32) NOT NULL
);


--
-- Name: analyzed_content_receipts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.analyzed_content_receipts (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    source_id integer NOT NULL,
    content_hash character varying(64) NOT NULL,
    analysis_fingerprint character varying(64) NOT NULL,
    scenario_id integer,
    analytics_id integer,
    analyzed_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: analyzed_content_receipts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.analyzed_content_receipts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: analyzed_content_receipts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.analyzed_content_receipts_id_seq OWNED BY public.analyzed_content_receipts.id;


--
-- Name: bot_actions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bot_actions (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    agent_scenario_id integer,
    source_id integer,
    analytics_id integer,
    action_type public.bot_action_type,
    status public.bot_action_status DEFAULT 'PENDING'::public.bot_action_status NOT NULL,
    payload json DEFAULT '{}'::jsonb NOT NULL,
    result json,
    error text,
    dry_run boolean DEFAULT true NOT NULL,
    confirmed_by integer,
    confirmed_at timestamp with time zone,
    attempts integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    agent_task_id integer,
    capability character varying(100) DEFAULT 'social.legacy'::character varying NOT NULL,
    origin character varying(20) DEFAULT 'task'::character varying NOT NULL,
    target_ref character varying(300),
    idempotency_key character varying(200),
    payload_hash character varying(64),
    approved_payload_hash character varying(64),
    approved_user_id integer,
    approval_expires_at timestamp with time zone,
    claimed_at timestamp with time zone,
    claim_expires_at timestamp with time zone,
    claim_token_hash character varying(64),
    executed_at timestamp with time zone,
    origin_snapshot json,
    history json DEFAULT '[]'::json NOT NULL,
    CONSTRAINT t101_no_action CHECK ((agent_task_id IS NULL))
);


--
-- Name: bot_actions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bot_actions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bot_actions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bot_actions_id_seq OWNED BY public.bot_actions.id;


--
-- Name: bot_scenarios_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bot_scenarios_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bot_scenarios_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bot_scenarios_id_seq OWNED BY public.agent_scenarios.id;


--
-- Name: business_command_targets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.business_command_targets (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    command_id integer NOT NULL,
    target_ref character varying(200) NOT NULL,
    target_idempotency_key character varying(160) NOT NULL,
    state character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    provider_receipt character varying(160),
    error_code character varying(64),
    executed_at timestamp with time zone,
    CONSTRAINT ck_business_command_targets_state CHECK (((state)::text = ANY ((ARRAY['pending'::character varying, 'claimed'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'unknown'::character varying, 'cancelled'::character varying])::text[])))
);


--
-- Name: business_command_targets_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.business_command_targets_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: business_command_targets_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.business_command_targets_id_seq OWNED BY public.business_command_targets.id;


--
-- Name: business_commands; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.business_commands (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    capability character varying(80) NOT NULL,
    capability_version integer DEFAULT 1 NOT NULL,
    approval_policy character varying(30) DEFAULT 'per_item'::character varying NOT NULL,
    actor_user_id integer NOT NULL,
    connection_id integer,
    idempotency_key character varying(128) NOT NULL,
    target_refs json DEFAULT '[]'::json NOT NULL,
    payload json DEFAULT '{}'::json NOT NULL,
    payload_hash character varying(71) NOT NULL,
    preview_snapshot json DEFAULT '{}'::json NOT NULL,
    state character varying(20) DEFAULT 'draft'::character varying NOT NULL,
    approved_user_id integer,
    approved_payload_hash character varying(71),
    approved_at timestamp with time zone,
    approval_expires_at timestamp with time zone,
    claimed_at timestamp with time zone,
    executed_at timestamp with time zone,
    outcome_summary json,
    error_code character varying(64),
    reconcile_hint text,
    CONSTRAINT ck_business_commands_approved_hash CHECK (((approved_payload_hash IS NULL) OR ((approved_payload_hash)::text ~ '^sha256:[0-9a-f]{64}$'::text))),
    CONSTRAINT ck_business_commands_payload_hash CHECK (((payload_hash)::text ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_business_commands_policy CHECK (((approval_policy)::text = ANY ((ARRAY['per_item'::character varying, 'per_batch'::character varying, 'connection_consent'::character varying])::text[]))),
    CONSTRAINT ck_business_commands_state CHECK (((state)::text = ANY ((ARRAY['draft'::character varying, 'previewed'::character varying, 'approved'::character varying, 'claimed'::character varying, 'succeeded'::character varying, 'failed'::character varying, 'unknown'::character varying, 'cancelled'::character varying, 'expired'::character varying])::text[])))
);


--
-- Name: business_commands_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.business_commands_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: business_commands_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.business_commands_id_seq OWNED BY public.business_commands.id;


--
-- Name: calendar_choices; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.calendar_choices (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    connection_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: calendar_choices_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.calendar_choices_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: calendar_choices_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.calendar_choices_id_seq OWNED BY public.calendar_choices.id;


--
-- Name: calendar_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.calendar_events (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer,
    origin character varying(10) NOT NULL,
    state character varying(10) DEFAULT 'synced'::character varying NOT NULL,
    etag character varying(1000),
    task_version integer,
    version integer DEFAULT 1 NOT NULL,
    proposal_encrypted text,
    conflict_encrypted text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    source_object_id integer NOT NULL,
    CONSTRAINT ck_calendar_event_origin CHECK (((origin)::text = ANY ((ARRAY['local'::character varying, 'external'::character varying])::text[]))),
    CONSTRAINT ck_calendar_event_state CHECK (((state)::text = ANY ((ARRAY['synced'::character varying, 'pending'::character varying, 'conflict'::character varying, 'deleted'::character varying, 'unknown'::character varying])::text[])))
);


--
-- Name: calendar_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.calendar_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: calendar_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.calendar_events_id_seq OWNED BY public.calendar_events.id;


--
-- Name: case_comparison_revisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.case_comparison_revisions (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    case_evidence_id integer NOT NULL,
    created_by integer,
    sku character varying(120) NOT NULL,
    snapshot_hash character varying(71) NOT NULL,
    snapshot jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_case_comparison_hash CHECK (((snapshot_hash)::text ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_case_comparison_snapshot_object CHECK ((jsonb_typeof(snapshot) = 'object'::text))
);


--
-- Name: case_comparison_revisions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.case_comparison_revisions ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.case_comparison_revisions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: collected_items; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.collected_items (
    id integer NOT NULL,
    run_id integer,
    source_id integer NOT NULL,
    external_id character varying(255),
    content_hash character varying(64) NOT NULL,
    platform character varying(50),
    published_at timestamp with time zone,
    media_type character varying(20),
    text text,
    metrics json,
    author json,
    permalink character varying(500),
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    analyze_attempts integer DEFAULT 0 NOT NULL,
    give_up_after_attempts integer DEFAULT 3 NOT NULL,
    attachments json,
    content_type character varying(20) DEFAULT 'post'::character varying NOT NULL,
    parent_external_id character varying(255),
    lane_id character varying(100),
    selection_status character varying(20),
    selection_reason character varying(64)
);


--
-- Name: collected_items_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.collected_items_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: collected_items_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.collected_items_id_seq OWNED BY public.collected_items.id;


--
-- Name: collection_candidates; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.collection_candidates (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    platform character varying(50) NOT NULL,
    kind character varying(20) NOT NULL,
    external_id character varying(255) NOT NULL,
    name character varying(255),
    url character varying(500),
    city character varying(255),
    city_source character varying(50),
    city_confidence double precision,
    metrics json,
    evidence json,
    status character varying(20) DEFAULT 'new'::character varying NOT NULL,
    source_id integer,
    discovered_by character varying(100),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: collection_candidates_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.collection_candidates_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: collection_candidates_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.collection_candidates_id_seq OWNED BY public.collection_candidates.id;


--
-- Name: collection_lane_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.collection_lane_runs (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    job_id integer,
    task_id integer,
    lane_id character varying(100) NOT NULL,
    lane_type character varying(30) NOT NULL,
    query text,
    fetched integer DEFAULT 0 NOT NULL,
    selected integer DEFAULT 0 NOT NULL,
    needs_review integer DEFAULT 0 NOT NULL,
    rejected integer DEFAULT 0 NOT NULL,
    limit_count integer,
    limit_reached boolean DEFAULT false NOT NULL,
    next_cursor character varying(500),
    total_available integer,
    error_code character varying(50),
    unsupported_reason character varying(255),
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: collection_lane_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.collection_lane_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: collection_lane_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.collection_lane_runs_id_seq OWNED BY public.collection_lane_runs.id;


--
-- Name: collection_seen; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.collection_seen (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    source_id integer NOT NULL,
    content_type character varying(20) NOT NULL,
    external_id character varying(255) NOT NULL,
    content_hash character varying(64) NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    status character varying(20) DEFAULT 'new'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: collection_seen_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.collection_seen_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: collection_seen_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.collection_seen_id_seq OWNED BY public.collection_seen.id;


--
-- Name: contact_channel_stats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.contact_channel_stats (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    contact_id integer NOT NULL,
    channel character varying(20) NOT NULL,
    inbound_count integer DEFAULT 0 NOT NULL,
    outbound_count integer DEFAULT 0 NOT NULL,
    last_inbound_at timestamp with time zone,
    last_outbound_at timestamp with time zone,
    last_message_at timestamp with time zone,
    latency_total_ms bigint DEFAULT '0'::bigint NOT NULL,
    latency_sample_count bigint DEFAULT '0'::bigint NOT NULL,
    latency_pending_outbound_at timestamp with time zone,
    CONSTRAINT ck_contact_channel_stats_channel CHECK (((channel)::text = ANY ((ARRAY['email'::character varying, 'telegram'::character varying, 'max'::character varying, 'phone'::character varying, 'bitrix24'::character varying, 'vk'::character varying])::text[]))),
    CONSTRAINT ck_contact_channel_stats_inbound_nonneg CHECK ((inbound_count >= 0)),
    CONSTRAINT ck_contact_channel_stats_latency_count_nonneg CHECK ((latency_sample_count >= 0)),
    CONSTRAINT ck_contact_channel_stats_latency_total_nonneg CHECK ((latency_total_ms >= 0)),
    CONSTRAINT ck_contact_channel_stats_outbound_nonneg CHECK ((outbound_count >= 0))
);


--
-- Name: contact_channel_stats_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.contact_channel_stats_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: contact_channel_stats_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.contact_channel_stats_id_seq OWNED BY public.contact_channel_stats.id;


--
-- Name: contact_consents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.contact_consents (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    contact_id integer NOT NULL,
    channel character varying(20) NOT NULL,
    purpose character varying(20) NOT NULL,
    basis_encrypted character varying NOT NULL,
    source_evidence_encrypted character varying NOT NULL,
    granted_at timestamp with time zone,
    withdrawn_at timestamp with time zone,
    CONSTRAINT ck_contact_consent_channel CHECK (((channel)::text = ANY ((ARRAY['email'::character varying, 'phone'::character varying, 'telegram'::character varying, 'max'::character varying, 'bitrix24'::character varying])::text[]))),
    CONSTRAINT ck_contact_consent_order CHECK (((withdrawn_at IS NULL) OR (granted_at IS NULL) OR (withdrawn_at >= granted_at))),
    CONSTRAINT ck_contact_consent_purpose CHECK (((purpose)::text = ANY ((ARRAY['transactional'::character varying, 'greeting'::character varying, 'marketing'::character varying])::text[]))),
    CONSTRAINT ck_contact_consent_recorded CHECK (((granted_at IS NOT NULL) OR (withdrawn_at IS NOT NULL)))
);


--
-- Name: contact_consents_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.contact_consents_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: contact_consents_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.contact_consents_id_seq OWNED BY public.contact_consents.id;


--
-- Name: contact_identities; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.contact_identities (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    contact_id integer NOT NULL,
    kind character varying(30) NOT NULL,
    connection_id integer,
    value_encrypted character varying NOT NULL,
    blind_index character varying(128) NOT NULL,
    verified boolean DEFAULT false NOT NULL,
    source_native_id_encrypted character varying,
    CONSTRAINT ck_contact_identity_kind CHECK (((kind)::text = ANY ((ARRAY['email'::character varying, 'phone'::character varying, 'telegram_id'::character varying, 'telegram_username'::character varying, 'max_id'::character varying, 'bitrix24_contact'::character varying, 'bitrix24_company'::character varying, 'bitrix24_lead'::character varying])::text[])))
);


--
-- Name: contact_identities_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.contact_identities_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: contact_identities_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.contact_identities_id_seq OWNED BY public.contact_identities.id;


--
-- Name: contact_merge_journal; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.contact_merge_journal (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    source_contact_id integer NOT NULL,
    target_contact_id integer NOT NULL,
    reason_encrypted character varying,
    CONSTRAINT ck_contact_merge_distinct CHECK ((source_contact_id <> target_contact_id))
);


--
-- Name: contact_merge_journal_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.contact_merge_journal_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: contact_merge_journal_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.contact_merge_journal_id_seq OWNED BY public.contact_merge_journal.id;


--
-- Name: contacts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.contacts (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    display_name_encrypted character varying NOT NULL,
    notes_encrypted character varying,
    birthday_encrypted character varying,
    birthday_has_year boolean DEFAULT false NOT NULL,
    anniversary_encrypted character varying,
    anniversary_has_year boolean DEFAULT false NOT NULL,
    preferred_channel character varying(20),
    last_active_channel character varying(20),
    last_active_at timestamp with time zone,
    merged_into_id integer,
    standing character varying(16) DEFAULT 'normal'::character varying NOT NULL,
    CONSTRAINT ck_contact_last_channel CHECK (((last_active_channel)::text = ANY ((ARRAY['email'::character varying, 'phone'::character varying, 'telegram'::character varying, 'max'::character varying, 'bitrix24'::character varying])::text[]))),
    CONSTRAINT ck_contact_not_self_merged CHECK (((merged_into_id IS NULL) OR (merged_into_id <> id))),
    CONSTRAINT ck_contact_preferred_channel CHECK (((preferred_channel)::text = ANY ((ARRAY['email'::character varying, 'phone'::character varying, 'telegram'::character varying, 'max'::character varying, 'bitrix24'::character varying])::text[]))),
    CONSTRAINT ck_contact_standing CHECK (((standing)::text = ANY ((ARRAY['normal'::character varying, 'low'::character varying, 'important'::character varying])::text[])))
);


--
-- Name: contacts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.contacts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: contacts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.contacts_id_seq OWNED BY public.contacts.id;


--
-- Name: crm_entities; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.crm_entities (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    connection_id integer NOT NULL,
    provider character varying(30) DEFAULT 'bitrix24'::character varying NOT NULL,
    entity_kind character varying(20) NOT NULL,
    external_id character varying(64) NOT NULL,
    contact_id integer,
    company_external_id character varying(64),
    stage_code character varying(80),
    status_code character varying(80),
    currency_code character varying(12),
    opportunity_amount numeric(18,2),
    assigned_by_external_id character varying(64),
    is_closed boolean DEFAULT false NOT NULL,
    is_deleted_remote boolean DEFAULT false NOT NULL,
    deleted_at timestamp with time zone,
    source_modified_at timestamp with time zone,
    last_synced_at timestamp with time zone NOT NULL,
    title_encrypted character varying NOT NULL,
    personal_fields_encrypted character varying,
    custom_fields_encrypted character varying,
    CONSTRAINT ck_crm_entities_kind CHECK (((entity_kind)::text = ANY ((ARRAY['contact'::character varying, 'company'::character varying, 'lead'::character varying, 'deal'::character varying])::text[]))),
    CONSTRAINT ck_crm_entities_provider CHECK (((provider)::text = 'bitrix24'::text))
);


--
-- Name: crm_entities_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.crm_entities_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: crm_entities_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.crm_entities_id_seq OWNED BY public.crm_entities.id;


--
-- Name: digest_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.digest_runs (
    id integer NOT NULL,
    agent_task_id integer,
    period character varying(10) NOT NULL,
    period_start date NOT NULL,
    period_end date NOT NULL,
    channel character varying(20) NOT NULL,
    chat_id character varying(100),
    status character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    message_id character varying(100),
    content text,
    error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL,
    llm_cost double precision,
    delivery_state jsonb,
    CONSTRAINT t101_no_run CHECK ((agent_task_id IS NULL))
);


--
-- Name: digest_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.digest_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: digest_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.digest_runs_id_seq OWNED BY public.digest_runs.id;


--
-- Name: digest_subscription_batches; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.digest_subscription_batches (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    subscription_id integer NOT NULL,
    period_start date NOT NULL,
    period_end date NOT NULL,
    analysis_ids json NOT NULL,
    run_id integer,
    generation character varying(32),
    status character varying(20) NOT NULL,
    error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: digest_subscription_batches_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.digest_subscription_batches_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: digest_subscription_batches_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.digest_subscription_batches_id_seq OWNED BY public.digest_subscription_batches.id;


--
-- Name: digest_subscription_occurrences; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.digest_subscription_occurrences (
    job_id integer NOT NULL,
    tenant_id integer NOT NULL,
    subscription_id integer NOT NULL,
    task_id integer NOT NULL,
    creator_id integer NOT NULL,
    schedule_id integer NOT NULL,
    epoch character varying(32) NOT NULL,
    period character varying(10) NOT NULL,
    timezone_name character varying(100) NOT NULL,
    due_at timestamp with time zone NOT NULL,
    batch_id integer
);


--
-- Name: digest_subscriptions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.digest_subscriptions (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    schedule_id integer NOT NULL,
    creator_id integer,
    period character varying(10) NOT NULL,
    is_active boolean NOT NULL,
    last_sent_at timestamp with time zone,
    last_analysis_id integer,
    last_error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    native_epoch character varying(32),
    native_due_at timestamp with time zone,
    native_timezone character varying(100),
    native_last_job_id integer,
    protected_handoff json,
    CONSTRAINT ck_digest_subscription_native_cursor CHECK ((((native_epoch IS NULL) AND (native_due_at IS NULL) AND (native_timezone IS NULL) AND (native_last_job_id IS NULL)) OR ((native_epoch IS NOT NULL) AND (native_due_at IS NOT NULL) AND (native_timezone IS NOT NULL)))),
    CONSTRAINT ck_digest_subscription_period CHECK (((period)::text = ANY ((ARRAY['day'::character varying, 'week'::character varying, 'month'::character varying])::text[]))),
    CONSTRAINT t101_no_subscription CHECK ((schedule_id IS NULL))
);


--
-- Name: digest_subscriptions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.digest_subscriptions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: digest_subscriptions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.digest_subscriptions_id_seq OWNED BY public.digest_subscriptions.id;


--
-- Name: document_approvals; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.document_approvals (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    document_id integer NOT NULL,
    revision_id integer NOT NULL,
    revision_hash character varying(71) NOT NULL,
    requester_user_id integer,
    approver_user_id integer,
    status character varying(24) NOT NULL,
    comment_encrypted text,
    request_idempotency_key character varying(128) NOT NULL,
    request_hash character varying(71) NOT NULL,
    decision_hash character varying(71),
    requested_at timestamp with time zone NOT NULL,
    responded_at timestamp with time zone,
    expires_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    CONSTRAINT ck_approval_decision CHECK (((((status)::text = ANY ((ARRAY['approved'::character varying, 'rejected'::character varying, 'revision_requested'::character varying])::text[])) AND (responded_at IS NOT NULL) AND (decision_hash IS NOT NULL)) OR (((status)::text = ANY ((ARRAY['pending'::character varying, 'expired'::character varying])::text[])) AND (responded_at IS NULL) AND (decision_hash IS NULL)))),
    CONSTRAINT ck_approval_decision_hash CHECK (((decision_hash IS NULL) OR ((decision_hash)::text ~ '^sha256:[0-9a-f]{64}$'::text))),
    CONSTRAINT ck_approval_expiry CHECK ((expires_at > requested_at)),
    CONSTRAINT ck_approval_request_hash CHECK (((request_hash)::text ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_approval_revision_hash CHECK (((revision_hash)::text ~ '^sha256:[0-9a-f]{64}$'::text)),
    CONSTRAINT ck_approval_status CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'approved'::character varying, 'rejected'::character varying, 'revision_requested'::character varying, 'expired'::character varying])::text[])))
);


--
-- Name: document_approvals_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.document_approvals ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.document_approvals_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: document_revisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.document_revisions (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    document_id integer NOT NULL,
    version integer NOT NULL,
    content_hash character varying(80) NOT NULL,
    body_text text NOT NULL,
    status character varying(30) NOT NULL,
    author character varying(150) NOT NULL,
    approved_by character varying(150),
    unsupported_terms_note text NOT NULL,
    author_user_id integer,
    change_description text,
    decision_actor_user_id integer,
    CONSTRAINT ck_document_revision_content_hash CHECK (((content_hash)::text = ('sha256:'::text || encode(sha256(convert_to(body_text, 'UTF8'::name)), 'hex'::text)))),
    CONSTRAINT ck_document_revision_status CHECK (((status)::text = ANY ((ARRAY['draft'::character varying, 'in_review'::character varying, 'approved'::character varying, 'rejected'::character varying, 'revision_requested'::character varying, 'draft_invalidated'::character varying])::text[])))
);


--
-- Name: document_revisions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.document_revisions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: document_revisions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.document_revisions_id_seq OWNED BY public.document_revisions.id;


--
-- Name: document_templates; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.document_templates (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    name character varying(500) NOT NULL,
    document_type character varying(30) NOT NULL,
    content text NOT NULL,
    variables_schema jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT ck_document_template_type CHECK (((document_type)::text = ANY ((ARRAY['letter'::character varying, 'claim_response'::character varying, 'contract'::character varying, 'memo'::character varying])::text[])))
);


--
-- Name: document_templates_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.document_templates_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: document_templates_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.document_templates_id_seq OWNED BY public.document_templates.id;


--
-- Name: entitlement_usage; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entitlement_usage (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    capability character varying(160) NOT NULL,
    job_id integer NOT NULL,
    task_id integer,
    initiated_by_user_id integer,
    plan character varying(20) NOT NULL,
    catalog_version integer NOT NULL,
    admitted_at timestamp with time zone DEFAULT now() NOT NULL,
    plan_holder_user_id integer,
    plan_policy_version integer,
    CONSTRAINT ck_entitlement_usage_holder_policy CHECK ((((plan_holder_user_id IS NULL) AND (plan_policy_version IS NULL)) OR ((plan_holder_user_id IS NOT NULL) AND (plan_holder_user_id > 0) AND (plan_policy_version IS NOT NULL) AND (plan_policy_version > 0))))
);


--
-- Name: entitlement_usage_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.entitlement_usage_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: entitlement_usage_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.entitlement_usage_id_seq OWNED BY public.entitlement_usage.id;


--
-- Name: file_catalog_objects; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_catalog_objects (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    connection_id integer NOT NULL,
    root_key character varying(64) NOT NULL,
    path_key character varying(64) NOT NULL,
    path character varying(2048) NOT NULL,
    name character varying(500) NOT NULL,
    kind character varying(10) NOT NULL,
    observation_number integer NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    name_search text NOT NULL,
    lifecycle_state character varying(16) DEFAULT 'present'::character varying NOT NULL,
    reconciled_at timestamp with time zone,
    missing_since timestamp with time zone,
    last_scan_token character varying(32),
    CONSTRAINT ck_file_catalog_kind CHECK (((kind)::text = ANY ((ARRAY['file'::character varying, 'dir'::character varying])::text[]))),
    CONSTRAINT ck_file_catalog_lifecycle_missing_since CHECK (((((lifecycle_state)::text = 'present'::text) AND (missing_since IS NULL)) OR (((lifecycle_state)::text = ANY ((ARRAY['missing'::character varying, 'stale'::character varying])::text[])) AND (missing_since IS NOT NULL)))),
    CONSTRAINT ck_file_catalog_lifecycle_state CHECK (((lifecycle_state)::text = ANY ((ARRAY['present'::character varying, 'missing'::character varying, 'stale'::character varying])::text[]))),
    CONSTRAINT ck_file_catalog_number CHECK ((observation_number > 0)),
    CONSTRAINT ck_file_catalog_path_key CHECK (((path_key)::text = encode(sha256(convert_to((path)::text, 'UTF8'::name)), 'hex'::text))),
    CONSTRAINT ck_file_catalog_path_size CHECK ((octet_length((path)::text) <= 2048))
);


--
-- Name: file_catalog_objects_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.file_catalog_objects_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: file_catalog_objects_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.file_catalog_objects_id_seq OWNED BY public.file_catalog_objects.id;


--
-- Name: file_catalog_observations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_catalog_observations (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    object_id integer NOT NULL,
    number integer NOT NULL,
    name character varying(500) NOT NULL,
    kind character varying(10) NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_file_observation_kind CHECK (((kind)::text = ANY ((ARRAY['file'::character varying, 'dir'::character varying])::text[]))),
    CONSTRAINT ck_file_observation_number CHECK ((number > 0))
);


--
-- Name: file_catalog_observations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.file_catalog_observations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: file_catalog_observations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.file_catalog_observations_id_seq OWNED BY public.file_catalog_observations.id;


--
-- Name: file_catalog_scans; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_catalog_scans (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    connection_id integer NOT NULL,
    actor_id integer NOT NULL,
    scan_token character varying(32) NOT NULL,
    folder character varying(2048) NOT NULL,
    policy_key character varying(64) NOT NULL,
    next_offset integer NOT NULL,
    page_size integer NOT NULL,
    state character varying(16) NOT NULL,
    error_code character varying(32),
    lease_token character varying(32),
    lease_until timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    traversal jsonb,
    CONSTRAINT ck_file_scan_folder_size CHECK ((octet_length((folder)::text) <= 2048)),
    CONSTRAINT ck_file_scan_lease CHECK ((((lease_token IS NULL) AND (lease_until IS NULL)) OR ((lease_token IS NOT NULL) AND (lease_until IS NOT NULL)))),
    CONSTRAINT ck_file_scan_offset CHECK (((next_offset >= 0) AND (next_offset <= 1000000))),
    CONSTRAINT ck_file_scan_page_size CHECK (((page_size >= 1) AND (page_size <= 100))),
    CONSTRAINT ck_file_scan_state CHECK (((state)::text = ANY ((ARRAY['partial'::character varying, 'error'::character varying, 'exhausted'::character varying, 'limited'::character varying])::text[]))),
    CONSTRAINT ck_file_scan_traversal CHECK (((traversal IS NULL) OR ((jsonb_typeof(traversal) = 'object'::text) AND (octet_length((traversal)::text) <= 2200000))))
);


--
-- Name: file_catalog_scans_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.file_catalog_scans_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: file_catalog_scans_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.file_catalog_scans_id_seq OWNED BY public.file_catalog_scans.id;


--
-- Name: file_insight_attempts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_insight_attempts (
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    id character varying(32) NOT NULL,
    connection_id integer NOT NULL,
    object_id integer NOT NULL,
    owner_id integer NOT NULL,
    captured_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    binding_data jsonb NOT NULL,
    provenance jsonb,
    generation_id character varying(32),
    consumed boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_file_insight_attempt_binding CHECK (((jsonb_typeof(binding_data) = 'object'::text) AND (octet_length((binding_data)::text) <= 4096))),
    CONSTRAINT ck_file_insight_attempt_expiry CHECK ((expires_at = (captured_at + '24:00:00'::interval))),
    CONSTRAINT ck_file_insight_attempt_provenance CHECK (((provenance IS NULL) OR ((jsonb_typeof(provenance) = 'object'::text) AND (octet_length((provenance)::text) <= 4096))))
);


--
-- Name: file_insight_mounts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_insight_mounts (
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    connection_id integer NOT NULL,
    owner_id integer NOT NULL,
    processing_allowed boolean DEFAULT false NOT NULL,
    retention_allowed boolean DEFAULT false NOT NULL,
    owner_epoch character varying(32) NOT NULL,
    connection_epoch character varying(32) NOT NULL,
    consent_revision character varying(32) NOT NULL,
    policy_revision character varying(64) NOT NULL,
    clock_highwater timestamp with time zone NOT NULL,
    CONSTRAINT ck_file_insight_consent CHECK (((NOT retention_allowed) OR processing_allowed))
);


--
-- Name: file_insight_object_states; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_insight_object_states (
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    object_id integer NOT NULL,
    connection_id integer NOT NULL,
    epoch character varying(32) NOT NULL
);


--
-- Name: file_private_insights; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_private_insights (
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    id character varying(32) NOT NULL,
    attempt_id character varying(32) NOT NULL,
    connection_id integer NOT NULL,
    object_id integer NOT NULL,
    owner_id integer NOT NULL,
    payload_encrypted text NOT NULL,
    payload_sha256 character varying(64) NOT NULL,
    charged_size integer NOT NULL,
    captured_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_file_private_insight_charge CHECK (((charged_size >= 1) AND (charged_size <= 65536))),
    CONSTRAINT ck_file_private_insight_cipher CHECK ((octet_length(payload_encrypted) <= 90000)),
    CONSTRAINT ck_file_private_insight_expiry CHECK ((expires_at = (captured_at + '24:00:00'::interval)))
);


--
-- Name: greeting_history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.greeting_history (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    contact_id integer NOT NULL,
    event_type character varying(20) NOT NULL,
    event_date date NOT NULL,
    year integer NOT NULL,
    channel character varying(20),
    status character varying(20) DEFAULT 'draft'::character varying NOT NULL,
    ai_generated boolean DEFAULT true NOT NULL,
    command_id integer,
    sent_at timestamp with time zone,
    subject_encrypted character varying,
    draft_text_encrypted character varying NOT NULL,
    CONSTRAINT ck_greeting_history_channel CHECK (((channel IS NULL) OR ((channel)::text = ANY ((ARRAY['email'::character varying, 'phone'::character varying, 'telegram'::character varying, 'max'::character varying, 'bitrix24'::character varying])::text[])))),
    CONSTRAINT ck_greeting_history_event_type CHECK (((event_type)::text = ANY ((ARRAY['birthday'::character varying, 'anniversary'::character varying])::text[]))),
    CONSTRAINT ck_greeting_history_status CHECK (((status)::text = ANY ((ARRAY['draft'::character varying, 'approved'::character varying, 'sent'::character varying, 'failed'::character varying, 'skipped'::character varying, 'unknown'::character varying])::text[]))),
    CONSTRAINT ck_greeting_history_year CHECK (((year >= 1970) AND (year <= 2100)))
);


--
-- Name: greeting_history_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.greeting_history_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: greeting_history_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.greeting_history_id_seq OWNED BY public.greeting_history.id;


--
-- Name: jobs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.jobs (
    id integer NOT NULL,
    agent_task_id integer,
    job_type character varying(64) NOT NULL,
    payload json DEFAULT '{}'::json NOT NULL,
    status character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    run_at timestamp with time zone NOT NULL,
    locked_at timestamp with time zone,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer DEFAULT 3 NOT NULL,
    result json,
    error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL,
    llm_cost double precision,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    initiated_by_user_id integer,
    task_run_id integer,
    CONSTRAINT t101_jobs_without_schedules CHECK ((agent_task_id IS NULL))
);


--
-- Name: jobs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.jobs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: jobs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.jobs_id_seq OWNED BY public.jobs.id;


--
-- Name: knowledge_documents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.knowledge_documents (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    title character varying(500) NOT NULL,
    source_ref text NOT NULL,
    citation_anchor text NOT NULL,
    data_boundary character varying(20) NOT NULL,
    acl_scope character varying(120) NOT NULL,
    counterparty character varying(500) NOT NULL,
    document_type character varying(30),
    tags jsonb DEFAULT '[]'::jsonb NOT NULL,
    contact_id integer,
    case_evidence_id integer,
    owner_user_id integer,
    current_revision_id integer,
    CONSTRAINT ck_document_boundary CHECK (((data_boundary)::text = ANY ((ARRAY['local_only'::character varying, 'company'::character varying, 'cloud'::character varying])::text[]))),
    CONSTRAINT ck_document_type CHECK (((document_type IS NULL) OR ((document_type)::text = ANY ((ARRAY['letter'::character varying, 'claim_response'::character varying, 'contract'::character varying, 'memo'::character varying])::text[]))))
);


--
-- Name: knowledge_documents_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.knowledge_documents_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: knowledge_documents_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.knowledge_documents_id_seq OWNED BY public.knowledge_documents.id;


--
-- Name: knowledge_snippets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.knowledge_snippets (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    title character varying(500) NOT NULL,
    source_ref text NOT NULL,
    citation_anchor text NOT NULL,
    data_boundary character varying(20) NOT NULL,
    acl_scope character varying(120) NOT NULL,
    context_type character varying(30) NOT NULL,
    revision_hash character varying(80) NOT NULL,
    excerpt text NOT NULL,
    extraction_limit_note text NOT NULL,
    CONSTRAINT ck_knowledge_boundary CHECK (((data_boundary)::text = ANY ((ARRAY['local_only'::character varying, 'company'::character varying, 'cloud'::character varying])::text[]))),
    CONSTRAINT ck_knowledge_context CHECK (((context_type)::text = ANY ((ARRAY['knowledge'::character varying, 'communication'::character varying, 'followup'::character varying, 'case'::character varying])::text[])))
);


--
-- Name: knowledge_snippets_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.knowledge_snippets_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: knowledge_snippets_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.knowledge_snippets_id_seq OWNED BY public.knowledge_snippets.id;


--
-- Name: legacy_task_ids; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.legacy_task_ids (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    legacy_namespace character varying(64) NOT NULL,
    legacy_id bigint NOT NULL,
    task_id integer,
    source_fingerprint character varying(64),
    access_fingerprint character varying(64),
    source_updated_at timestamp with time zone,
    resolution character varying(24) DEFAULT 'mapped'::character varying NOT NULL,
    resolution_reason character varying(120),
    details json,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_legacy_task_id_positive CHECK ((legacy_id > 0)),
    CONSTRAINT ck_legacy_task_namespace CHECK (((length((legacy_namespace)::text) >= 1) AND (length((legacy_namespace)::text) <= 64))),
    CONSTRAINT ck_legacy_task_resolution CHECK ((((resolution)::text = ANY ((ARRAY['mapped'::character varying, 'unresolved'::character varying, 'restricted'::character varying])::text[])) AND ((((resolution)::text = 'mapped'::text) AND (task_id IS NOT NULL)) OR (((resolution)::text = ANY ((ARRAY['unresolved'::character varying, 'restricted'::character varying])::text[])) AND (task_id IS NULL)))))
);


--
-- Name: legacy_task_ids_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.legacy_task_ids_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: legacy_task_ids_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.legacy_task_ids_id_seq OWNED BY public.legacy_task_ids.id;


--
-- Name: llm_attempts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_attempts (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    attempt_key character varying(64) NOT NULL,
    purpose character varying(32) NOT NULL,
    stage character varying(32) NOT NULL,
    source_id integer,
    analysis_date date,
    job_id integer,
    agent_task_id integer,
    llm_model_row_id integer,
    model_id character varying(200),
    provider_name character varying(200),
    input_cost_per_1k numeric(18,8),
    output_cost_per_1k numeric(18,8),
    prompt_tokens integer,
    completion_tokens integer,
    cost_usd numeric(18,9),
    cost_certainty character varying(32) NOT NULL,
    outcome character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    cache_read_cost_per_1m numeric(18,8),
    cache_write_5m_cost_per_1m numeric(18,8),
    cache_write_1h_cost_per_1m numeric(18,8),
    pricing_token_unit integer,
    pricing_policy_version character varying(32),
    cache_usage jsonb,
    CONSTRAINT ck_llm_attempts_cache_rates CHECK ((((cache_read_cost_per_1m IS NULL) OR (cache_read_cost_per_1m >= (0)::numeric)) AND ((cache_write_5m_cost_per_1m IS NULL) OR (cache_write_5m_cost_per_1m >= (0)::numeric)) AND ((cache_write_1h_cost_per_1m IS NULL) OR (cache_write_1h_cost_per_1m >= (0)::numeric)))),
    CONSTRAINT ck_llm_attempts_pricing_token_unit CHECK (COALESCE(((((pricing_policy_version IS NULL) OR ((pricing_policy_version)::text = 'provider-price-v1'::text)) AND ((pricing_token_unit IS NULL) OR (pricing_token_unit = 1000)) AND (cache_usage IS NULL) AND (cache_read_cost_per_1m IS NULL) AND (cache_write_5m_cost_per_1m IS NULL) AND (cache_write_1h_cost_per_1m IS NULL)) OR (((pricing_policy_version)::text = 'cache-tariff-v2'::text) AND ((pricing_token_unit = ANY (ARRAY[1000, 1000000])) OR ((pricing_token_unit IS NULL) AND (input_cost_per_1k IS NULL) AND (output_cost_per_1k IS NULL) AND (cache_read_cost_per_1m IS NULL) AND (cache_write_5m_cost_per_1m IS NULL) AND (cache_write_1h_cost_per_1m IS NULL))))), false))
);


--
-- Name: llm_attempts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_attempts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_attempts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_attempts_id_seq OWNED BY public.llm_attempts.id;


--
-- Name: llm_budget_days; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_budget_days (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    utc_day date NOT NULL,
    settled_usd numeric(18,9) NOT NULL,
    reserved_usd numeric(18,9) NOT NULL,
    undefined_count integer NOT NULL,
    unbounded_count integer NOT NULL,
    frozen boolean DEFAULT true NOT NULL,
    baseline_version character varying(64) NOT NULL,
    CONSTRAINT ck_llm_budget_days_amounts CHECK (((settled_usd >= (0)::numeric) AND (settled_usd <= 999999999.999999999) AND (reserved_usd >= (0)::numeric) AND (reserved_usd <= 999999999.999999999))),
    CONSTRAINT ck_llm_budget_days_counts CHECK (((undefined_count >= 0) AND (unbounded_count >= 0)))
);


--
-- Name: llm_budget_days_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_budget_days_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_budget_days_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_budget_days_id_seq OWNED BY public.llm_budget_days.id;


--
-- Name: llm_budget_reservations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_budget_reservations (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    utc_day date NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    ceiling_state character varying(16) NOT NULL,
    ceiling_usd numeric(18,9),
    bound_version character varying(64),
    undefined_policy_version character varying(32) NOT NULL,
    cap_usd numeric(18,9),
    CONSTRAINT ck_llm_budget_reservations_amounts CHECK ((((ceiling_usd IS NULL) OR ((ceiling_usd >= (0)::numeric) AND (ceiling_usd <= 999999999.999999999))) AND ((cap_usd IS NULL) OR ((cap_usd > (0)::numeric) AND (cap_usd <= 999999999.999999999))))),
    CONSTRAINT ck_llm_budget_reservations_bound CHECK (((((ceiling_state)::text = 'bounded'::text) AND (ceiling_usd IS NOT NULL) AND ((ceiling_usd = (0)::numeric) OR (bound_version IS NOT NULL))) OR (((ceiling_state)::text = 'unbounded'::text) AND (ceiling_usd IS NULL) AND (bound_version IS NULL) AND (cap_usd IS NULL)) OR (((ceiling_state)::text = 'undefined'::text) AND (ceiling_usd IS NOT NULL) AND (ceiling_usd = (0)::numeric) AND (bound_version IS NULL)))),
    CONSTRAINT ck_llm_budget_reservations_identity CHECK (((dispatch_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_llm_budget_reservations_policy CHECK (((undefined_policy_version)::text = 'owner-undefined-allow-v1'::text)),
    CONSTRAINT ck_llm_budget_reservations_state CHECK (((ceiling_state)::text = ANY (ARRAY[('bounded'::character varying)::text, ('unbounded'::character varying)::text, ('undefined'::character varying)::text])))
);


--
-- Name: llm_budget_reservations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_budget_reservations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_budget_reservations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_budget_reservations_id_seq OWNED BY public.llm_budget_reservations.id;


--
-- Name: llm_catalogs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_catalogs (
    id integer NOT NULL,
    kind character varying(16) NOT NULL,
    owner_user_id integer,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_llm_catalogs_kind_owner CHECK (((((kind)::text = 'platform'::text) AND (owner_user_id IS NULL)) OR (((kind)::text = 'personal'::text) AND (owner_user_id IS NOT NULL))))
);


--
-- Name: llm_catalogs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_catalogs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_catalogs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_catalogs_id_seq OWNED BY public.llm_catalogs.id;


--
-- Name: llm_dispatch_leases; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_dispatch_leases (
    id integer NOT NULL,
    lease_id character varying(32) NOT NULL,
    scope character varying(16) NOT NULL,
    scope_key character varying(200) NOT NULL,
    model_family character varying(64),
    expires_at timestamp with time zone NOT NULL,
    released_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_llm_dispatch_leases_family CHECK (((model_family IS NULL) OR (length((model_family)::text) > 0))),
    CONSTRAINT ck_llm_dispatch_leases_identity CHECK (((lease_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_llm_dispatch_leases_scope CHECK (((scope)::text = ANY ((ARRAY['upstream'::character varying, 'holder'::character varying, 'actor'::character varying, 'workspace'::character varying])::text[]))),
    CONSTRAINT ck_llm_dispatch_leases_scope_key CHECK ((length((scope_key)::text) > 0))
);


--
-- Name: llm_dispatch_leases_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_dispatch_leases_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_dispatch_leases_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_dispatch_leases_id_seq OWNED BY public.llm_dispatch_leases.id;


--
-- Name: llm_dispatch_receipts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_dispatch_receipts (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    purpose character varying(32) NOT NULL,
    stage character varying(32) NOT NULL,
    prepared_at timestamp with time zone NOT NULL,
    utc_day date NOT NULL,
    llm_model_row_id integer NOT NULL,
    llm_provider_row_id integer NOT NULL,
    model_id character varying(200) NOT NULL,
    provider_name character varying(200) NOT NULL,
    input_cost_per_1k numeric(18,8),
    output_cost_per_1k numeric(18,8),
    tariff_state character varying(16) NOT NULL,
    pricing_policy_version character varying(32) NOT NULL,
    source_id integer,
    job_id integer,
    agent_task_id integer,
    agent_session_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    cache_read_cost_per_1m numeric(18,8),
    cache_write_5m_cost_per_1m numeric(18,8),
    cache_write_1h_cost_per_1m numeric(18,8),
    pricing_token_unit integer,
    CONSTRAINT ck_llm_dispatch_receipts_identity CHECK (((dispatch_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_llm_dispatch_receipts_rates CHECK ((((input_cost_per_1k IS NULL) OR ((input_cost_per_1k >= (0)::numeric) AND (input_cost_per_1k <= 9999999999.99999999))) AND ((output_cost_per_1k IS NULL) OR ((output_cost_per_1k >= (0)::numeric) AND (output_cost_per_1k <= 9999999999.99999999))) AND ((cache_read_cost_per_1m IS NULL) OR ((cache_read_cost_per_1m >= (0)::numeric) AND (cache_read_cost_per_1m <= 9999999999.99999999))) AND ((cache_write_5m_cost_per_1m IS NULL) OR ((cache_write_5m_cost_per_1m >= (0)::numeric) AND (cache_write_5m_cost_per_1m <= 9999999999.99999999))) AND ((cache_write_1h_cost_per_1m IS NULL) OR ((cache_write_1h_cost_per_1m >= (0)::numeric) AND (cache_write_1h_cost_per_1m <= 9999999999.99999999))))),
    CONSTRAINT ck_llm_dispatch_receipts_tariff_snapshot CHECK (COALESCE(((((pricing_policy_version)::text = 'provider-price-v1'::text) AND ((((tariff_state)::text = 'undefined'::text) AND ((input_cost_per_1k IS NULL) OR (output_cost_per_1k IS NULL))) OR (((tariff_state)::text = 'free'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND (input_cost_per_1k = (0)::numeric) AND (output_cost_per_1k = (0)::numeric)) OR (((tariff_state)::text = 'known'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND ((input_cost_per_1k + output_cost_per_1k) > (0)::numeric))) AND (cache_read_cost_per_1m IS NULL) AND (cache_write_5m_cost_per_1m IS NULL) AND (cache_write_1h_cost_per_1m IS NULL) AND ((pricing_token_unit IS NULL) OR (pricing_token_unit = 1000))) OR (((pricing_policy_version)::text = 'cache-tariff-v2'::text) AND (pricing_token_unit = ANY (ARRAY[1000, 1000000])) AND ((((tariff_state)::text = 'undefined'::text) AND ((input_cost_per_1k IS NULL) OR (output_cost_per_1k IS NULL))) OR (((tariff_state)::text = 'free'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND (cache_read_cost_per_1m IS NOT NULL) AND (cache_write_5m_cost_per_1m IS NOT NULL) AND (cache_write_1h_cost_per_1m IS NOT NULL) AND (input_cost_per_1k = (0)::numeric) AND (output_cost_per_1k = (0)::numeric) AND (cache_read_cost_per_1m = (0)::numeric) AND (cache_write_5m_cost_per_1m = (0)::numeric) AND (cache_write_1h_cost_per_1m = (0)::numeric)) OR (((tariff_state)::text = 'known'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND ((cache_read_cost_per_1m IS DISTINCT FROM (0)::numeric) OR (cache_write_5m_cost_per_1m IS DISTINCT FROM (0)::numeric) OR (cache_write_1h_cost_per_1m IS DISTINCT FROM (0)::numeric) OR (input_cost_per_1k > (0)::numeric) OR (output_cost_per_1k > (0)::numeric)))))), false)),
    CONSTRAINT ck_llm_dispatch_receipts_tariff_state CHECK (((tariff_state)::text = ANY (ARRAY[('known'::character varying)::text, ('free'::character varying)::text, ('undefined'::character varying)::text]))),
    CONSTRAINT ck_llm_dispatch_receipts_utc_day CHECK ((utc_day = ((prepared_at AT TIME ZONE 'UTC'::text))::date))
);


--
-- Name: llm_dispatch_receipts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_dispatch_receipts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_dispatch_receipts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_dispatch_receipts_id_seq OWNED BY public.llm_dispatch_receipts.id;


--
-- Name: llm_dispatch_reservation_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_dispatch_reservation_events (
    id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    event_key character varying(64) NOT NULL,
    event_kind character varying(20) NOT NULL,
    actual_tokens bigint,
    actual_usd numeric(18,9),
    evidence_fingerprint character varying(64),
    observed_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_llm_dispatch_reservation_event_fingerprint CHECK (((evidence_fingerprint IS NULL) OR ((evidence_fingerprint)::text ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT ck_llm_dispatch_reservation_event_kind CHECK (((event_kind)::text = ANY ((ARRAY['admitted'::character varying, 'dispatched'::character varying, 'not_dispatched'::character varying, 'settled'::character varying, 'unresolved'::character varying, 'reconciled'::character varying])::text[]))),
    CONSTRAINT ck_llm_dispatch_reservation_event_tokens CHECK (((actual_tokens IS NULL) OR (actual_tokens >= 0))),
    CONSTRAINT ck_llm_dispatch_reservation_event_usd CHECK (((actual_usd IS NULL) OR ((actual_usd >= (0)::numeric) AND (actual_usd <= 999999999.999999999))))
);


--
-- Name: llm_dispatch_reservation_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_dispatch_reservation_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_dispatch_reservation_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_dispatch_reservation_events_id_seq OWNED BY public.llm_dispatch_reservation_events.id;


--
-- Name: llm_dispatch_reservation_states; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_dispatch_reservation_states (
    id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    status character varying(20) DEFAULT 'reserved'::character varying NOT NULL,
    lease_until timestamp with time zone,
    actual_tokens bigint,
    actual_usd numeric(18,9),
    latest_event_key character varying(64),
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_llm_dispatch_reservation_state_status CHECK (((status)::text = ANY ((ARRAY['reserved'::character varying, 'dispatched'::character varying, 'not_dispatched'::character varying, 'settled'::character varying, 'unresolved'::character varying])::text[]))),
    CONSTRAINT ck_llm_dispatch_reservation_state_tokens CHECK (((actual_tokens IS NULL) OR (actual_tokens >= 0))),
    CONSTRAINT ck_llm_dispatch_reservation_state_usd CHECK (((actual_usd IS NULL) OR ((actual_usd >= (0)::numeric) AND (actual_usd <= 999999999.999999999))))
);


--
-- Name: llm_dispatch_reservation_states_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_dispatch_reservation_states_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_dispatch_reservation_states_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_dispatch_reservation_states_id_seq OWNED BY public.llm_dispatch_reservation_states.id;


--
-- Name: llm_models; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_models (
    id integer NOT NULL,
    provider_id integer NOT NULL,
    name character varying(100) NOT NULL,
    description text,
    input_cost_per_1k double precision NOT NULL,
    output_cost_per_1k double precision NOT NULL,
    is_active boolean,
    is_default boolean,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    model_id character varying(100) NOT NULL,
    model_type character varying(20) NOT NULL,
    max_tokens integer NOT NULL,
    default_temperature double precision NOT NULL,
    last_request_cost double precision,
    last_request_cost_at timestamp without time zone,
    last_used_at timestamp without time zone,
    last_success_at timestamp without time zone,
    last_error_at timestamp without time zone,
    use_count integer DEFAULT 0 NOT NULL,
    fail_count integer DEFAULT 0 NOT NULL,
    custom_endpoint_path character varying(200),
    pricing_token_unit integer DEFAULT 1000000 NOT NULL,
    cache_read_cost_per_1m numeric(18,8),
    cache_write_5m_cost_per_1m numeric(18,8),
    cache_write_1h_cost_per_1m numeric(18,8),
    owner_user_id integer,
    catalog_id integer NOT NULL,
    capabilities jsonb,
    input_capabilities jsonb,
    operation_capabilities jsonb,
    input_price numeric(18,8),
    output_price numeric(18,8),
    pricing_state character varying(16),
    context_window_tokens integer,
    max_output_tokens integer,
    reasoning_efforts character varying(96),
    CONSTRAINT ck_llm_models_cache_rates CHECK ((((cache_read_cost_per_1m IS NULL) OR (cache_read_cost_per_1m >= (0)::numeric)) AND ((cache_write_5m_cost_per_1m IS NULL) OR (cache_write_5m_cost_per_1m >= (0)::numeric)) AND ((cache_write_1h_cost_per_1m IS NULL) OR (cache_write_1h_cost_per_1m >= (0)::numeric)))),
    CONSTRAINT ck_llm_models_capability_shape CHECK (((capabilities IS NULL) OR (jsonb_typeof(capabilities) = 'array'::text))),
    CONSTRAINT ck_llm_models_context_window CHECK (((context_window_tokens IS NULL) OR (context_window_tokens > 0))),
    CONSTRAINT ck_llm_models_free_price_zero CHECK ((((pricing_state)::text IS DISTINCT FROM 'free'::text) OR ((input_price IS NOT NULL) AND (output_price IS NOT NULL) AND ((input_price = (0)::numeric) AND (output_price = (0)::numeric))))),
    CONSTRAINT ck_llm_models_input_capability_shape CHECK (((input_capabilities IS NULL) OR (jsonb_typeof(input_capabilities) = 'array'::text))),
    CONSTRAINT ck_llm_models_max_output_tokens CHECK (((max_output_tokens IS NULL) OR (max_output_tokens > 0))),
    CONSTRAINT ck_llm_models_operation_capability_shape CHECK (((operation_capabilities IS NULL) OR (jsonb_typeof(operation_capabilities) = 'array'::text))),
    CONSTRAINT ck_llm_models_priced_positive CHECK ((((pricing_state)::text IS DISTINCT FROM 'priced'::text) OR ((input_price IS NOT NULL) AND (output_price IS NOT NULL) AND ((input_price > (0)::numeric) OR (output_price > (0)::numeric))))),
    CONSTRAINT ck_llm_models_prices CHECK ((((input_price IS NULL) OR (input_price >= (0)::numeric)) AND ((output_price IS NULL) OR (output_price >= (0)::numeric)))),
    CONSTRAINT ck_llm_models_pricing_state CHECK (((pricing_state IS NULL) OR ((pricing_state)::text = ANY ((ARRAY['free'::character varying, 'priced'::character varying, 'undefined'::character varying])::text[])))),
    CONSTRAINT ck_llm_models_pricing_token_unit CHECK ((pricing_token_unit = ANY (ARRAY[1000, 1000000])))
);


--
-- Name: COLUMN llm_models.last_request_cost; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.llm_models.last_request_cost IS 'Estimated cost of the last test request (USD)';


--
-- Name: COLUMN llm_models.last_request_cost_at; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.llm_models.last_request_cost_at IS 'Timestamp of the last computed estimated cost';


--
-- Name: COLUMN llm_models.custom_endpoint_path; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.llm_models.custom_endpoint_path IS 'Custom endpoint path for api_format=custom, e.g. /v1/systemone';


--
-- Name: llm_models_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_models_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_models_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_models_id_seq OWNED BY public.llm_models.id;


--
-- Name: llm_outcome_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_outcome_events (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    event_id character varying(32) NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    event_kind character varying(32) NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    dispatch_state character varying(32) NOT NULL,
    outcome character varying(32) NOT NULL,
    prompt_tokens integer,
    completion_tokens integer,
    provider_price_state character varying(16) NOT NULL,
    provider_cost_raw character varying(128),
    cost_usd numeric(18,9),
    cost_certainty character varying(32) NOT NULL,
    price_source character varying(32) NOT NULL,
    pricing_policy_version character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    cache_usage jsonb,
    CONSTRAINT ck_llm_outcome_events_amount CHECK (((cost_usd IS NULL) OR ((cost_usd >= (0)::numeric) AND (cost_usd <= 999999999.999999999)))),
    CONSTRAINT ck_llm_outcome_events_certainty CHECK (((((cost_certainty)::text = ANY (ARRAY[('undefined'::character varying)::text, ('not_dispatched'::character varying)::text])) AND (cost_usd IS NULL)) OR (((cost_certainty)::text = 'free'::text) AND (cost_usd IS NOT NULL) AND (cost_usd = (0)::numeric)) OR (((cost_certainty)::text = 'priced'::text) AND (cost_usd IS NOT NULL)))),
    CONSTRAINT ck_llm_outcome_events_identity CHECK ((((event_id)::text ~ '^[0-9a-f]{32}$'::text) AND ((dispatch_id)::text ~ '^[0-9a-f]{32}$'::text))),
    CONSTRAINT ck_llm_outcome_events_kind CHECK (((event_kind)::text = ANY (ARRAY[('observation'::character varying)::text, ('reconciliation'::character varying)::text]))),
    CONSTRAINT ck_llm_outcome_events_no_dispatch CHECK (((((dispatch_state)::text = 'not_dispatched'::text) AND ((cost_certainty)::text = 'not_dispatched'::text) AND ((price_source)::text = 'not_dispatched'::text) AND ((provider_price_state)::text = 'absent'::text) AND (prompt_tokens IS NULL) AND (completion_tokens IS NULL)) OR (((dispatch_state)::text <> 'not_dispatched'::text) AND ((cost_certainty)::text <> 'not_dispatched'::text) AND ((price_source)::text <> 'not_dispatched'::text)))),
    CONSTRAINT ck_llm_outcome_events_no_price CHECK ((((price_source)::text <> 'none'::text) OR ((cost_usd IS NULL) AND ((cost_certainty)::text = 'undefined'::text)))),
    CONSTRAINT ck_llm_outcome_events_outcome CHECK (((((dispatch_state)::text = 'not_dispatched'::text) AND ((outcome)::text = 'not_dispatched'::text)) OR (((dispatch_state)::text = 'possible'::text) AND ((outcome)::text = ANY (ARRAY[('failed_transport'::character varying)::text, ('timeout'::character varying)::text, ('cancelled'::character varying)::text, ('unknown'::character varying)::text]))) OR (((dispatch_state)::text = 'response_received'::text) AND ((outcome)::text = ANY (ARRAY[('succeeded'::character varying)::text, ('failed_output'::character varying)::text, ('failed_transport'::character varying)::text, ('timeout'::character varying)::text, ('cancelled'::character varying)::text, ('unknown'::character varying)::text]))))),
    CONSTRAINT ck_llm_outcome_events_raw_decimal CHECK (((provider_cost_raw IS NULL) OR ((provider_cost_raw)::text ~ '^[0-9]+([.][0-9]+)?([Ee][+-]?[0-9]+)?$'::text))),
    CONSTRAINT ck_llm_outcome_events_report CHECK (((((provider_price_state)::text = 'absent'::text) AND (provider_cost_raw IS NULL) AND ((price_source)::text = ANY (ARRAY[('receipt_tariff'::character varying)::text, ('none'::character varying)::text, ('not_dispatched'::character varying)::text]))) OR (((provider_price_state)::text = 'resolved'::text) AND (provider_cost_raw IS NOT NULL) AND ((price_source)::text = 'provider'::text) AND ((cost_certainty)::text = ANY (ARRAY[('priced'::character varying)::text, ('free'::character varying)::text]))) OR (((provider_price_state)::text = 'unresolved'::text) AND ((price_source)::text = 'provider'::text) AND ((cost_certainty)::text = 'undefined'::text)))),
    CONSTRAINT ck_llm_outcome_events_states CHECK ((((provider_price_state)::text = ANY (ARRAY[('absent'::character varying)::text, ('resolved'::character varying)::text, ('unresolved'::character varying)::text])) AND ((cost_certainty)::text = ANY (ARRAY[('priced'::character varying)::text, ('free'::character varying)::text, ('undefined'::character varying)::text, ('not_dispatched'::character varying)::text])) AND ((price_source)::text = ANY (ARRAY[('provider'::character varying)::text, ('receipt_tariff'::character varying)::text, ('none'::character varying)::text, ('not_dispatched'::character varying)::text])))),
    CONSTRAINT ck_llm_outcome_events_usage CHECK ((((prompt_tokens IS NULL) OR (prompt_tokens >= 0)) AND ((completion_tokens IS NULL) OR (completion_tokens >= 0))))
);


--
-- Name: llm_outcome_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_outcome_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_outcome_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_outcome_events_id_seq OWNED BY public.llm_outcome_events.id;


--
-- Name: llm_providers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_providers (
    id integer NOT NULL,
    name character varying(255) NOT NULL,
    description text,
    base_url character varying(500) NOT NULL,
    is_active boolean,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    api_format character varying(20) NOT NULL,
    auth_header character varying(200),
    encrypted_api_key text,
    owner_user_id integer,
    uid character varying(100) NOT NULL,
    credential_version bigint DEFAULT '1'::bigint NOT NULL,
    catalog_id integer NOT NULL,
    managed_credential_ref character varying(100),
    CONSTRAINT ck_llm_provider_credential_version CHECK ((credential_version >= 1)),
    CONSTRAINT ck_llm_provider_managed_ref_ctrl CHECK (((managed_credential_ref IS NULL) OR ((managed_credential_ref)::text ~ '^[a-z][a-z0-9_-]{0,99}$'::text)))
);


--
-- Name: llm_providers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_providers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_providers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_providers_id_seq OWNED BY public.llm_providers.id;


--
-- Name: llm_rate_buckets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_rate_buckets (
    id integer NOT NULL,
    scope character varying(16) NOT NULL,
    scope_key character varying(200) NOT NULL,
    unit character varying(16) NOT NULL,
    model_family character varying(64),
    capacity_units bigint NOT NULL,
    refill_units_per_second numeric(18,6) NOT NULL,
    available_units numeric(18,6) NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    blocked_until timestamp with time zone,
    CONSTRAINT ck_llm_rate_buckets_available CHECK ((available_units >= (0)::numeric)),
    CONSTRAINT ck_llm_rate_buckets_available_bounded CHECK ((available_units <= (capacity_units)::numeric)),
    CONSTRAINT ck_llm_rate_buckets_capacity CHECK ((capacity_units > 0)),
    CONSTRAINT ck_llm_rate_buckets_family CHECK (((model_family IS NULL) OR (length((model_family)::text) > 0))),
    CONSTRAINT ck_llm_rate_buckets_refill CHECK ((refill_units_per_second > (0)::numeric)),
    CONSTRAINT ck_llm_rate_buckets_scope CHECK (((scope)::text = ANY ((ARRAY['upstream'::character varying, 'holder'::character varying, 'actor'::character varying, 'workspace'::character varying])::text[]))),
    CONSTRAINT ck_llm_rate_buckets_scope_key CHECK ((length((scope_key)::text) > 0)),
    CONSTRAINT ck_llm_rate_buckets_unit CHECK (((unit)::text = ANY ((ARRAY['request'::character varying, 'token'::character varying])::text[])))
);


--
-- Name: llm_rate_buckets_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_rate_buckets_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_rate_buckets_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_rate_buckets_id_seq OWNED BY public.llm_rate_buckets.id;


--
-- Name: llm_token_allowance_cycles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_token_allowance_cycles (
    id integer NOT NULL,
    plan_holder_user_id integer NOT NULL,
    allowance_pool character varying(48) NOT NULL,
    cycle_started_at timestamp with time zone NOT NULL,
    cycle_ends_at timestamp with time zone NOT NULL,
    policy_version integer NOT NULL,
    token_limit bigint,
    reserved_tokens bigint DEFAULT '0'::bigint NOT NULL,
    consumed_tokens bigint DEFAULT '0'::bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_llm_token_allowance_cycle_amounts CHECK (((reserved_tokens >= 0) AND (consumed_tokens >= 0))),
    CONSTRAINT ck_llm_token_allowance_cycle_holder CHECK ((plan_holder_user_id > 0)),
    CONSTRAINT ck_llm_token_allowance_cycle_limit CHECK (((token_limit IS NULL) OR (token_limit >= 0))),
    CONSTRAINT ck_llm_token_allowance_cycle_policy CHECK ((policy_version > 0)),
    CONSTRAINT ck_llm_token_allowance_cycle_pool CHECK ((length((allowance_pool)::text) > 0)),
    CONSTRAINT ck_llm_token_allowance_cycle_sum CHECK ((reserved_tokens <= ('9223372036854775807'::bigint - consumed_tokens))),
    CONSTRAINT ck_llm_token_allowance_cycle_window CHECK ((cycle_ends_at > cycle_started_at))
);


--
-- Name: llm_token_allowance_cycles_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_token_allowance_cycles_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_token_allowance_cycles_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_token_allowance_cycles_id_seq OWNED BY public.llm_token_allowance_cycles.id;


--
-- Name: llm_token_allowance_reservations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.llm_token_allowance_reservations (
    id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    tenant_id integer NOT NULL,
    actor_user_id integer NOT NULL,
    plan_holder_user_id integer NOT NULL,
    allowance_pool character varying(48) NOT NULL,
    cycle_id integer NOT NULL,
    model_row_id integer NOT NULL,
    provider_row_id integer NOT NULL,
    model_id character varying(200) NOT NULL,
    catalog_id character varying(80) NOT NULL,
    funding_class character varying(16) NOT NULL,
    payer_ref character varying(200) NOT NULL,
    credential_version bigint NOT NULL,
    consent_version integer,
    policy_version integer NOT NULL,
    reserved_tokens bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_llm_token_allowance_reservation_amount CHECK ((reserved_tokens >= 0)),
    CONSTRAINT ck_llm_token_allowance_reservation_consent CHECK (((consent_version IS NULL) OR (consent_version > 0))),
    CONSTRAINT ck_llm_token_allowance_reservation_funding CHECK (((funding_class)::text = ANY ((ARRAY['platform'::character varying, 'personal'::character varying])::text[]))),
    CONSTRAINT ck_llm_token_allowance_reservation_pool CHECK ((length((allowance_pool)::text) > 0)),
    CONSTRAINT ck_llm_token_allowance_reservation_versions CHECK (((policy_version > 0) AND (credential_version >= 0)))
);


--
-- Name: llm_token_allowance_reservations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.llm_token_allowance_reservations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: llm_token_allowance_reservations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.llm_token_allowance_reservations_id_seq OWNED BY public.llm_token_allowance_reservations.id;


--
-- Name: local_connector_pairings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.local_connector_pairings (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    pairing_id character varying(32) NOT NULL,
    owner_user_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    code_hash character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    fingerprint character varying(64),
    public_key text,
    device_name_encrypted character varying NOT NULL,
    platform character varying(20) NOT NULL,
    version character varying(40) NOT NULL,
    device_id integer,
    CONSTRAINT ck_local_connector_pairing_attempts CHECK (((attempts >= 0) AND (attempts <= 5)))
);


--
-- Name: local_connector_pairings_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.local_connector_pairings_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: local_connector_pairings_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.local_connector_pairings_id_seq OWNED BY public.local_connector_pairings.id;


--
-- Name: local_connector_requests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.local_connector_requests (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    device_id integer NOT NULL,
    request_id character varying(32) NOT NULL,
    digest character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    state character varying(16) NOT NULL,
    CONSTRAINT ck_local_connector_request_state CHECK (((state)::text = ANY ((ARRAY['dispatched'::character varying, 'completed'::character varying, 'unknown'::character varying])::text[])))
);


--
-- Name: local_connector_requests_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.local_connector_requests_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: local_connector_requests_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.local_connector_requests_id_seq OWNED BY public.local_connector_requests.id;


--
-- Name: local_connectors; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.local_connectors (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    device_name_encrypted character varying NOT NULL,
    fingerprint character varying(64) NOT NULL,
    public_key text NOT NULL,
    platform character varying(20) NOT NULL,
    version character varying(40) NOT NULL,
    certificate_pem text NOT NULL,
    cert_serial character varying(64) NOT NULL,
    epoch integer DEFAULT 1 NOT NULL,
    consent_epoch integer DEFAULT 1 NOT NULL,
    policy_epoch integer DEFAULT 1 NOT NULL,
    cloud_roots json DEFAULT '[]'::json NOT NULL,
    last_seen timestamp with time zone,
    revoked_at timestamp with time zone,
    CONSTRAINT ck_local_connector_epochs CHECK (((epoch > 0) AND (consent_epoch > 0) AND (policy_epoch > 0)))
);


--
-- Name: local_connectors_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.local_connectors_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: local_connectors_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.local_connectors_id_seq OWNED BY public.local_connectors.id;


--
-- Name: login_attempts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.login_attempts (
    id integer NOT NULL,
    scope character varying(16) NOT NULL,
    identifier character varying(255) NOT NULL,
    failed_count integer DEFAULT 0 NOT NULL,
    last_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    locked_until timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: login_attempts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.login_attempts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: login_attempts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.login_attempts_id_seq OWNED BY public.login_attempts.id;


--
-- Name: maintenance_consents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.maintenance_consents (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    schedule_id integer NOT NULL,
    payer_user_id integer NOT NULL,
    revoked boolean NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: maintenance_consents_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.maintenance_consents ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.maintenance_consents_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: maintenance_schedules; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.maintenance_schedules (
    legacy_id integer,
    tenant_id integer NOT NULL,
    name character varying(100) NOT NULL,
    definition_hash character varying(64) NOT NULL,
    enabled boolean NOT NULL,
    next_run_at timestamp with time zone NOT NULL,
    last_run_at timestamp with time zone,
    last_job_id integer,
    id integer NOT NULL,
    legacy_receipt boolean DEFAULT false NOT NULL,
    legacy_consent_id integer,
    last_consent_id integer,
    last_checked_at timestamp with time zone,
    last_skip_reason character varying(32)
);


--
-- Name: maintenance_schedules_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.maintenance_schedules ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.maintenance_schedules_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: message_threads; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.message_threads (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    connection_id integer,
    contact_id integer,
    channel character varying(20) NOT NULL,
    thread_key character varying(255) NOT NULL,
    subject_encrypted character varying,
    participants_encrypted character varying,
    last_message_at timestamp with time zone,
    message_count integer DEFAULT 0 NOT NULL,
    unread_count integer DEFAULT 0 NOT NULL,
    is_archived boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_message_threads_channel CHECK (((channel)::text = ANY ((ARRAY['email'::character varying, 'telegram'::character varying, 'max'::character varying, 'phone'::character varying, 'bitrix24'::character varying, 'vk'::character varying])::text[]))),
    CONSTRAINT ck_message_threads_message_count CHECK ((message_count >= 0)),
    CONSTRAINT ck_message_threads_unread_count CHECK ((unread_count >= 0))
);


--
-- Name: message_threads_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.message_threads_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: message_threads_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.message_threads_id_seq OWNED BY public.message_threads.id;


--
-- Name: model_types; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.model_types (
    id integer NOT NULL,
    model_name character varying(100) NOT NULL,
    table_name character varying(100) NOT NULL,
    description text,
    is_managed boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    resource_key character varying(100) NOT NULL
);


--
-- Name: model_types_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.model_types_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: model_types_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.model_types_id_seq OWNED BY public.model_types.id;


--
-- Name: morning_brief_occurrences; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.morning_brief_occurrences (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    settings_id integer NOT NULL,
    user_id integer NOT NULL,
    settings_revision integer NOT NULL,
    due_at timestamp with time zone NOT NULL,
    local_date date NOT NULL,
    intent_token character varying(2048) NOT NULL,
    job_id integer NOT NULL,
    notification_id integer
);


--
-- Name: morning_brief_occurrences_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.morning_brief_occurrences_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: morning_brief_occurrences_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.morning_brief_occurrences_id_seq OWNED BY public.morning_brief_occurrences.id;


--
-- Name: morning_brief_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.morning_brief_settings (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    user_id integer NOT NULL,
    revision integer NOT NULL,
    local_time character varying(5) NOT NULL,
    timezone_name character varying(100) NOT NULL,
    days integer NOT NULL,
    enabled boolean NOT NULL,
    inbox_consent boolean NOT NULL,
    next_due_at timestamp with time zone,
    CONSTRAINT ck_brief_settings_consent CHECK (((enabled AND inbox_consent AND (next_due_at IS NOT NULL)) OR ((NOT enabled) AND (NOT inbox_consent) AND (next_due_at IS NULL)))),
    CONSTRAINT ck_brief_settings_shape CHECK (((revision > 0) AND ((days >= 1) AND (days <= 31))))
);


--
-- Name: morning_brief_settings_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.morning_brief_settings_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: morning_brief_settings_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.morning_brief_settings_id_seq OWNED BY public.morning_brief_settings.id;


--
-- Name: morning_brief_writers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.morning_brief_writers (
    tenant_id integer NOT NULL,
    user_id integer NOT NULL,
    alias_id integer NOT NULL,
    settings_id integer NOT NULL,
    settings_revision integer NOT NULL,
    definition_hash character varying(64) NOT NULL,
    original_due_at timestamp with time zone NOT NULL,
    legacy_predecessor_job_id integer,
    writer character varying(8) NOT NULL,
    generation integer NOT NULL,
    next_due_at timestamp with time zone,
    claim_job_id integer,
    claim_generation integer,
    CONSTRAINT ck_brief_writer_cursor CHECK (((((writer)::text = 'hold'::text) AND (next_due_at IS NULL) AND (claim_job_id IS NULL) AND (claim_generation IS NULL)) OR (((writer)::text <> 'hold'::text) AND (next_due_at IS NOT NULL) AND (((claim_job_id IS NULL) AND (claim_generation IS NULL)) OR ((claim_job_id IS NOT NULL) AND (claim_job_id > 0) AND (claim_generation IS NOT NULL) AND (claim_generation = generation)))))),
    CONSTRAINT ck_brief_writer_owner CHECK ((((writer)::text = ANY ((ARRAY['legacy'::character varying, 'native'::character varying, 'hold'::character varying])::text[])) AND (generation > 0)))
);


--
-- Name: notification_deliveries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notification_deliveries (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    notification_id integer NOT NULL,
    user_id integer NOT NULL,
    channel character varying(20) NOT NULL,
    state character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    next_attempt_at timestamp with time zone NOT NULL,
    started_at timestamp with time zone,
    sent_at timestamp with time zone,
    error_code character varying(60),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_notification_delivery_channel CHECK (((channel)::text = ANY ((ARRAY['telegram'::character varying, 'vk'::character varying, 'email'::character varying, 'max'::character varying])::text[]))),
    CONSTRAINT ck_notification_delivery_state CHECK (((state)::text = ANY ((ARRAY['pending'::character varying, 'sending'::character varying, 'sent'::character varying, 'blocked'::character varying, 'unknown'::character varying])::text[])))
);


--
-- Name: notification_deliveries_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.notification_deliveries_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: notification_deliveries_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.notification_deliveries_id_seq OWNED BY public.notification_deliveries.id;


--
-- Name: notification_preferences; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notification_preferences (
    user_id integer NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    connections boolean DEFAULT true NOT NULL,
    tasks boolean DEFAULT true NOT NULL,
    popup boolean DEFAULT false NOT NULL,
    quiet boolean DEFAULT false NOT NULL,
    start character varying(5) DEFAULT '22:00'::character varying NOT NULL,
    "end" character varying(5) DEFAULT '08:00'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    categories jsonb,
    CONSTRAINT ck_notification_preferences_end CHECK ((("end")::text ~ '^(?:[01][0-9]|2[0-3]):[0-5][0-9]$'::text)),
    CONSTRAINT ck_notification_preferences_quiet_interval CHECK (((NOT quiet) OR ((start)::text <> ("end")::text))),
    CONSTRAINT ck_notification_preferences_start CHECK (((start)::text ~ '^(?:[01][0-9]|2[0-3]):[0-5][0-9]$'::text)),
    CONSTRAINT ck_notification_preferences_version CHECK ((version = ANY (ARRAY[1, 2])))
);


--
-- Name: notification_receipts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notification_receipts (
    id integer NOT NULL,
    notification_id integer NOT NULL,
    user_id integer NOT NULL,
    read_at timestamp with time zone,
    dismissed_at timestamp with time zone,
    snoozed_until timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: notification_receipts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.notification_receipts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: notification_receipts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.notification_receipts_id_seq OWNED BY public.notification_receipts.id;


--
-- Name: notifications; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notifications (
    id integer NOT NULL,
    title character varying(200) NOT NULL,
    message text NOT NULL,
    notification_type public.notification_type NOT NULL,
    is_read boolean,
    related_entity_type character varying(50),
    related_entity_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL,
    severity character varying(20) DEFAULT 'info'::character varying NOT NULL,
    dedup_key character varying(200),
    expires_at timestamp with time zone,
    CONSTRAINT ck_notifications_severity CHECK (((severity)::text = ANY (ARRAY[('info'::character varying)::text, ('warning'::character varying)::text, ('action_required'::character varying)::text])))
);


--
-- Name: notifications_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.notifications_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: notifications_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.notifications_id_seq OWNED BY public.notifications.id;


--
-- Name: onec_query_history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.onec_query_history (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    user_id integer NOT NULL,
    connection_id integer NOT NULL,
    entity_set character varying(128) NOT NULL,
    plan_json json NOT NULL,
    plan_fingerprint character varying(64) NOT NULL,
    question_encrypted text,
    row_count integer DEFAULT 0 NOT NULL,
    duration_ms integer DEFAULT 0 NOT NULL,
    status character varying(20) NOT NULL,
    exported_format character varying(10),
    exported_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_onec_query_history_duration CHECK ((duration_ms >= 0)),
    CONSTRAINT ck_onec_query_history_export_format CHECK (((exported_format IS NULL) OR ((exported_format)::text = ANY ((ARRAY['xlsx'::character varying, 'pdf'::character varying])::text[])))),
    CONSTRAINT ck_onec_query_history_row_count CHECK ((row_count >= 0)),
    CONSTRAINT ck_onec_query_history_status CHECK (((status)::text = ANY ((ARRAY['executed'::character varying, 'exported'::character varying])::text[])))
);


--
-- Name: onec_query_history_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.onec_query_history_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: onec_query_history_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.onec_query_history_id_seq OWNED BY public.onec_query_history.id;


--
-- Name: outbox_attachment_refs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outbox_attachment_refs (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    outbox_message_id integer NOT NULL,
    "position" integer NOT NULL,
    sha256 character varying(64) NOT NULL,
    size_bytes integer NOT NULL,
    mime character varying(128) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    CONSTRAINT ck_outbox_attachment_hash CHECK ((char_length((sha256)::text) = 64)),
    CONSTRAINT ck_outbox_attachment_position CHECK (("position" >= 0)),
    CONSTRAINT ck_outbox_attachment_size CHECK ((size_bytes > 0))
);


--
-- Name: outbox_attachment_refs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.outbox_attachment_refs ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.outbox_attachment_refs_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: outbox_messages; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outbox_messages (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    author_id integer NOT NULL,
    contact_id integer NOT NULL,
    idempotency_key character varying(128) NOT NULL,
    request_hash character varying(71) NOT NULL,
    subject_encrypted character varying,
    content_encrypted character varying NOT NULL,
    content_hash character varying(71) NOT NULL,
    state character varying(24) NOT NULL,
    purpose character varying(20) NOT NULL,
    timezone character varying(100) NOT NULL,
    scheduled_at timestamp with time zone,
    approved_by integer,
    approved_hash character varying(71),
    approval_expires_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    reply_evidence_required boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_outbox_message_approval CHECK ((((state)::text <> ALL ((ARRAY['approved'::character varying, 'claimed'::character varying, 'sent'::character varying, 'uncertain_delivery'::character varying])::text[])) OR ((approved_by IS NOT NULL) AND (approved_hash IS NOT NULL) AND (approval_expires_at IS NOT NULL) AND (scheduled_at IS NOT NULL)))),
    CONSTRAINT ck_outbox_message_state CHECK (((state)::text = ANY ((ARRAY['draft'::character varying, 'validated'::character varying, 'approved'::character varying, 'claimed'::character varying, 'sent'::character varying, 'uncertain_delivery'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[]))),
    CONSTRAINT ck_outbox_purpose CHECK (((purpose)::text = ANY ((ARRAY['transactional'::character varying, 'greeting'::character varying, 'marketing'::character varying])::text[])))
);


--
-- Name: outbox_messages_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.outbox_messages_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: outbox_messages_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.outbox_messages_id_seq OWNED BY public.outbox_messages.id;


--
-- Name: outbox_reply_evidence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outbox_reply_evidence (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    outbox_message_id integer NOT NULL,
    thread_id integer NOT NULL,
    inbound_message_id integer NOT NULL,
    headers_encrypted text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL
);


--
-- Name: outbox_reply_evidence_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.outbox_reply_evidence ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.outbox_reply_evidence_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: outbox_targets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outbox_targets (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    message_id integer NOT NULL,
    channel character varying(20) NOT NULL,
    connection_id integer NOT NULL,
    identity_id integer NOT NULL,
    recipient_encrypted character varying NOT NULL,
    credential_hash character varying(71) NOT NULL,
    content_hash character varying(71) NOT NULL,
    command_id integer,
    idempotency_key character varying(64) NOT NULL,
    state character varying(24) NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    dispatch_after timestamp with time zone,
    claim_token character varying(36),
    claimed_at timestamp with time zone,
    delivery_started_at timestamp with time zone,
    provider_message_id character varying(255),
    error_code character varying(64),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    CONSTRAINT ck_outbox_approved_due CHECK ((((state)::text <> 'approved'::text) OR (dispatch_after IS NOT NULL))),
    CONSTRAINT ck_outbox_attempt_state CHECK ((((state)::text <> ALL ((ARRAY['claimed'::character varying, 'sent'::character varying, 'uncertain_delivery'::character varying])::text[])) OR (attempts = 1))),
    CONSTRAINT ck_outbox_claim_fence CHECK ((((attempts = 0) AND (claim_token IS NULL) AND (claimed_at IS NULL)) OR ((attempts = 1) AND (claim_token IS NOT NULL) AND (claimed_at IS NOT NULL)))),
    CONSTRAINT ck_outbox_delivery_started CHECK (((delivery_started_at IS NULL) OR (attempts = 1))),
    CONSTRAINT ck_outbox_single_attempt CHECK ((attempts = ANY (ARRAY[0, 1]))),
    CONSTRAINT ck_outbox_target_channel CHECK (((channel)::text = ANY ((ARRAY['email'::character varying, 'telegram'::character varying, 'max'::character varying])::text[]))),
    CONSTRAINT ck_outbox_target_state CHECK (((state)::text = ANY ((ARRAY['draft'::character varying, 'validated'::character varying, 'approved'::character varying, 'claimed'::character varying, 'sent'::character varying, 'uncertain_delivery'::character varying, 'failed'::character varying, 'cancelled'::character varying])::text[])))
);


--
-- Name: outbox_targets_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.outbox_targets_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: outbox_targets_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.outbox_targets_id_seq OWNED BY public.outbox_targets.id;


--
-- Name: permissions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.permissions (
    id integer NOT NULL,
    name character varying(200) NOT NULL,
    action_type public.action_type NOT NULL,
    model_type_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: permissions_new_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.permissions_new_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: permissions_new_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.permissions_new_id_seq OWNED BY public.permissions.id;


--
-- Name: personal_billing_accounts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_billing_accounts (
    id integer NOT NULL,
    user_id integer NOT NULL,
    daily_limit_usd numeric(18,9),
    is_active boolean DEFAULT true NOT NULL,
    configured_at timestamp with time zone,
    policy_version character varying(64),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_billing_accounts_configuration CHECK ((((configured_at IS NULL) AND (daily_limit_usd IS NULL) AND (policy_version IS NULL)) OR ((configured_at IS NOT NULL) AND (daily_limit_usd IS NOT NULL) AND ((policy_version)::text = 'personal-daily-cap-v1'::text)))),
    CONSTRAINT ck_personal_billing_accounts_daily_limit CHECK (((daily_limit_usd IS NULL) OR ((daily_limit_usd >= (0)::numeric) AND (daily_limit_usd <= 999999999.999999999))))
);


--
-- Name: personal_billing_accounts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_billing_accounts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_billing_accounts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_billing_accounts_id_seq OWNED BY public.personal_billing_accounts.id;


--
-- Name: personal_billing_cutovers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_billing_cutovers (
    id integer NOT NULL,
    account_id integer NOT NULL,
    effective_at timestamp with time zone NOT NULL,
    reviewed_by_user_id integer NOT NULL,
    review_version character varying(32) DEFAULT 'clean-midnight-v1'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_billing_cutovers_utc_midnight CHECK ((effective_at = (date_trunc('day'::text, (effective_at AT TIME ZONE 'UTC'::text)) AT TIME ZONE 'UTC'::text)))
);


--
-- Name: personal_billing_cutovers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_billing_cutovers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_billing_cutovers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_billing_cutovers_id_seq OWNED BY public.personal_billing_cutovers.id;


--
-- Name: personal_connector_authorizations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_connector_authorizations (
    id integer NOT NULL,
    owner_user_id integer NOT NULL,
    provider_id character varying(50) NOT NULL,
    auth_method character varying(30) NOT NULL,
    subject_key character varying(320) NOT NULL,
    state character varying(20) DEFAULT 'active'::character varying NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    secret_encrypted text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    execution_generation bigint DEFAULT '0'::bigint NOT NULL,
    CONSTRAINT ck_personal_connector_execution_generation CHECK ((execution_generation >= 0)),
    CONSTRAINT ck_personal_connector_revision CHECK ((revision > 0)),
    CONSTRAINT ck_personal_connector_state CHECK (((state)::text = ANY ((ARRAY['active'::character varying, 'reauth'::character varying, 'revoked'::character varying])::text[])))
);


--
-- Name: personal_connector_authorizations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_connector_authorizations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_connector_authorizations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_connector_authorizations_id_seq OWNED BY public.personal_connector_authorizations.id;


--
-- Name: personal_legacy_attribution_consents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_legacy_attribution_consents (
    id integer NOT NULL,
    source_key character varying(64) NOT NULL,
    dispatch_id character varying(32),
    attempt_key character varying(64),
    tenant_id integer NOT NULL,
    account_id integer NOT NULL,
    consented_by_user_id integer NOT NULL,
    consented_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_legacy_consent_one_identity CHECK (((dispatch_id IS NOT NULL) <> (attempt_key IS NOT NULL))),
    CONSTRAINT ck_personal_legacy_consent_source_key CHECK ((((dispatch_id IS NOT NULL) AND ((source_key)::text = ('r:'::text || (dispatch_id)::text))) OR ((attempt_key IS NOT NULL) AND ((source_key)::text = ('a:'::text || (attempt_key)::text)))))
);


--
-- Name: personal_legacy_attribution_consents_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_legacy_attribution_consents_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_legacy_attribution_consents_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_legacy_attribution_consents_id_seq OWNED BY public.personal_legacy_attribution_consents.id;


--
-- Name: personal_legacy_attributions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_legacy_attributions (
    id integer NOT NULL,
    source_key character varying(64) NOT NULL,
    dispatch_id character varying(32),
    attempt_key character varying(64),
    tenant_id integer NOT NULL,
    account_id integer NOT NULL,
    consent_id integer NOT NULL,
    consented_by_user_id integer NOT NULL,
    reviewed_by_user_id integer NOT NULL,
    reviewed_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_legacy_attribution_one_identity CHECK (((dispatch_id IS NOT NULL) <> (attempt_key IS NOT NULL))),
    CONSTRAINT ck_personal_legacy_attribution_source_key CHECK ((((dispatch_id IS NOT NULL) AND ((source_key)::text = ('r:'::text || (dispatch_id)::text))) OR ((attempt_key IS NOT NULL) AND ((source_key)::text = ('a:'::text || (attempt_key)::text)))))
);


--
-- Name: personal_legacy_attributions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_legacy_attributions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_legacy_attributions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_legacy_attributions_id_seq OWNED BY public.personal_legacy_attributions.id;


--
-- Name: personal_llm_billing_incidents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_billing_incidents (
    id integer NOT NULL,
    event_id character varying(32) NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    account_id integer NOT NULL,
    utc_day date NOT NULL,
    incident_kind character varying(32) NOT NULL,
    reserved_usd numeric(18,9) NOT NULL,
    actual_usd numeric(18,9),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_llm_billing_incident_amounts CHECK ((((actual_usd IS NULL) OR ((actual_usd >= (0)::numeric) AND (actual_usd <= 999999999.999999999))) AND ((reserved_usd >= (0)::numeric) AND (reserved_usd <= 999999999.999999999)))),
    CONSTRAINT ck_personal_llm_billing_incident_kind CHECK (((incident_kind)::text = ANY (ARRAY[('bound_breach'::character varying)::text, ('cap_overrun'::character varying)::text, ('bound_and_cap_overrun'::character varying)::text, ('terminal_conflict'::character varying)::text])))
);


--
-- Name: personal_llm_billing_incidents_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_billing_incidents_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_billing_incidents_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_billing_incidents_id_seq OWNED BY public.personal_llm_billing_incidents.id;


--
-- Name: personal_llm_bound_policies; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_bound_policies (
    id integer NOT NULL,
    provider_row_id integer NOT NULL,
    model_row_id integer NOT NULL,
    provider_name character varying(200) NOT NULL,
    model_id character varying(200) NOT NULL,
    version character varying(64) NOT NULL,
    max_input_tokens integer NOT NULL,
    max_output_tokens integer NOT NULL,
    request_mode character varying(20) NOT NULL,
    reviewed_by_user_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_llm_bound_policy_mode CHECK (((request_mode)::text = ANY (ARRAY[('text_only'::character varying)::text, ('text_and_tools'::character varying)::text]))),
    CONSTRAINT ck_personal_llm_bound_policy_tokens CHECK (((max_input_tokens > 0) AND (max_output_tokens > 0)))
);


--
-- Name: personal_llm_bound_policies_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_bound_policies_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_bound_policies_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_bound_policies_id_seq OWNED BY public.personal_llm_bound_policies.id;


--
-- Name: personal_llm_budget_days; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_budget_days (
    id integer NOT NULL,
    account_id integer NOT NULL,
    utc_day date NOT NULL,
    settled_usd numeric(18,9) DEFAULT '0'::numeric NOT NULL,
    reserved_usd numeric(18,9) DEFAULT '0'::numeric NOT NULL,
    undefined_count integer DEFAULT 0 NOT NULL,
    unbounded_count integer DEFAULT 0 NOT NULL,
    unresolved_count integer DEFAULT 0 NOT NULL,
    frozen boolean DEFAULT false NOT NULL,
    baseline_version character varying(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_llm_budget_day_amounts CHECK (((settled_usd >= (0)::numeric) AND (settled_usd <= 999999999.999999999) AND ((reserved_usd >= (0)::numeric) AND (reserved_usd <= 999999999.999999999)))),
    CONSTRAINT ck_personal_llm_budget_day_counts CHECK (((undefined_count >= 0) AND (unbounded_count >= 0) AND (unresolved_count >= 0)))
);


--
-- Name: personal_llm_budget_days_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_budget_days_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_budget_days_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_budget_days_id_seq OWNED BY public.personal_llm_budget_days.id;


--
-- Name: personal_llm_dispatches; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_dispatches (
    id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    account_id integer NOT NULL,
    payer_user_id integer NOT NULL,
    initiated_by_user_id integer,
    tenant_id integer NOT NULL,
    purpose character varying(32) NOT NULL,
    stage character varying(32) NOT NULL,
    prepared_at timestamp with time zone NOT NULL,
    utc_day date NOT NULL,
    llm_model_row_id integer NOT NULL,
    llm_provider_row_id integer NOT NULL,
    model_id character varying(200) NOT NULL,
    provider_name character varying(200) NOT NULL,
    input_cost_per_1k numeric(18,8),
    output_cost_per_1k numeric(18,8),
    tariff_state character varying(16) NOT NULL,
    pricing_policy_version character varying(32) NOT NULL,
    source_id integer,
    job_id integer,
    agent_task_id integer,
    agent_session_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    cache_read_cost_per_1m numeric(18,8),
    cache_write_5m_cost_per_1m numeric(18,8),
    cache_write_1h_cost_per_1m numeric(18,8),
    pricing_token_unit integer,
    credential_version bigint,
    CONSTRAINT ck_personal_dispatch_credential_version CHECK (((credential_version IS NULL) OR (credential_version >= 1))),
    CONSTRAINT ck_personal_llm_dispatch_identity CHECK (((dispatch_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_personal_llm_dispatch_rates CHECK ((((input_cost_per_1k IS NULL) OR ((input_cost_per_1k >= (0)::numeric) AND (input_cost_per_1k <= 9999999999.99999999))) AND ((output_cost_per_1k IS NULL) OR ((output_cost_per_1k >= (0)::numeric) AND (output_cost_per_1k <= 9999999999.99999999))) AND ((cache_read_cost_per_1m IS NULL) OR ((cache_read_cost_per_1m >= (0)::numeric) AND (cache_read_cost_per_1m <= 9999999999.99999999))) AND ((cache_write_5m_cost_per_1m IS NULL) OR ((cache_write_5m_cost_per_1m >= (0)::numeric) AND (cache_write_5m_cost_per_1m <= 9999999999.99999999))) AND ((cache_write_1h_cost_per_1m IS NULL) OR ((cache_write_1h_cost_per_1m >= (0)::numeric) AND (cache_write_1h_cost_per_1m <= 9999999999.99999999))))),
    CONSTRAINT ck_personal_llm_dispatch_snapshot CHECK (COALESCE(((((pricing_policy_version)::text = 'provider-price-v1'::text) AND ((pricing_token_unit IS NULL) OR (pricing_token_unit = 1000)) AND (cache_read_cost_per_1m IS NULL) AND (cache_write_5m_cost_per_1m IS NULL) AND (cache_write_1h_cost_per_1m IS NULL) AND ((((tariff_state)::text = 'undefined'::text) AND ((input_cost_per_1k IS NULL) OR (output_cost_per_1k IS NULL))) OR (((tariff_state)::text = 'free'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND (input_cost_per_1k = (0)::numeric) AND (output_cost_per_1k = (0)::numeric)) OR (((tariff_state)::text = 'known'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND ((input_cost_per_1k + output_cost_per_1k) > (0)::numeric)))) OR (((pricing_policy_version)::text = 'cache-tariff-v2'::text) AND (pricing_token_unit = ANY (ARRAY[1000, 1000000])) AND ((((tariff_state)::text = 'undefined'::text) AND ((input_cost_per_1k IS NULL) OR (output_cost_per_1k IS NULL))) OR (((tariff_state)::text = 'free'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND (cache_read_cost_per_1m IS NOT NULL) AND (cache_write_5m_cost_per_1m IS NOT NULL) AND (cache_write_1h_cost_per_1m IS NOT NULL) AND (input_cost_per_1k = (0)::numeric) AND (output_cost_per_1k = (0)::numeric) AND (cache_read_cost_per_1m = (0)::numeric) AND (cache_write_5m_cost_per_1m = (0)::numeric) AND (cache_write_1h_cost_per_1m = (0)::numeric)) OR (((tariff_state)::text = 'known'::text) AND (input_cost_per_1k IS NOT NULL) AND (output_cost_per_1k IS NOT NULL) AND ((cache_read_cost_per_1m IS DISTINCT FROM (0)::numeric) OR (cache_write_5m_cost_per_1m IS DISTINCT FROM (0)::numeric) OR (cache_write_1h_cost_per_1m IS DISTINCT FROM (0)::numeric) OR (input_cost_per_1k > (0)::numeric) OR (output_cost_per_1k > (0)::numeric)))))), false)),
    CONSTRAINT ck_personal_llm_dispatch_tariff CHECK (((tariff_state)::text = ANY (ARRAY[('known'::character varying)::text, ('free'::character varying)::text, ('undefined'::character varying)::text]))),
    CONSTRAINT ck_personal_llm_dispatch_utc_day CHECK ((utc_day = ((prepared_at AT TIME ZONE 'UTC'::text))::date))
);


--
-- Name: personal_llm_dispatches_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_dispatches_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_dispatches_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_dispatches_id_seq OWNED BY public.personal_llm_dispatches.id;


--
-- Name: personal_llm_ledger_entries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_ledger_entries (
    id integer NOT NULL,
    entry_key character varying(32) NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    account_id integer NOT NULL,
    utc_day date NOT NULL,
    event_id character varying(32),
    entry_kind character varying(16) NOT NULL,
    reserved_delta_usd numeric(18,9) NOT NULL,
    settled_delta_usd numeric(18,9) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_llm_ledger_entry_deltas CHECK (((reserved_delta_usd >= '-999999999.999999999'::numeric) AND (reserved_delta_usd <= 999999999.999999999) AND ((settled_delta_usd >= '-999999999.999999999'::numeric) AND (settled_delta_usd <= 999999999.999999999)))),
    CONSTRAINT ck_personal_llm_ledger_entry_key CHECK (((entry_key)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_personal_llm_ledger_entry_kind CHECK (((entry_kind)::text = ANY (ARRAY[('reserve'::character varying)::text, ('observation'::character varying)::text, ('settlement'::character varying)::text, ('release'::character varying)::text])))
);


--
-- Name: personal_llm_ledger_entries_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_ledger_entries_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_ledger_entries_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_ledger_entries_id_seq OWNED BY public.personal_llm_ledger_entries.id;


--
-- Name: personal_llm_reservation_states; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_reservation_states (
    id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    account_id integer NOT NULL,
    utc_day date NOT NULL,
    status character varying(16) NOT NULL,
    reserved_usd numeric(18,9) NOT NULL,
    settled_usd numeric(18,9) NOT NULL,
    latest_observed_at timestamp with time zone,
    latest_event_id character varying(32),
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_llm_reservation_states_amounts CHECK (((settled_usd >= (0)::numeric) AND (settled_usd <= 999999999.999999999) AND ((reserved_usd >= (0)::numeric) AND (reserved_usd <= 999999999.999999999)))),
    CONSTRAINT ck_personal_llm_reservation_states_status CHECK (((status)::text = ANY (ARRAY[('reserved'::character varying)::text, ('settled'::character varying)::text, ('released'::character varying)::text])))
);


--
-- Name: personal_llm_reservation_states_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_reservation_states_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_reservation_states_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_reservation_states_id_seq OWNED BY public.personal_llm_reservation_states.id;


--
-- Name: personal_llm_reservations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.personal_llm_reservations (
    id integer NOT NULL,
    dispatch_id character varying(32) NOT NULL,
    account_id integer NOT NULL,
    utc_day date NOT NULL,
    ceiling_state character varying(16) NOT NULL,
    ceiling_usd numeric(18,9),
    bound_version character varying(64),
    undefined_policy_version character varying(32) NOT NULL,
    cap_usd numeric(18,9),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_personal_llm_reservations_amounts CHECK ((((ceiling_usd IS NULL) OR ((ceiling_usd >= (0)::numeric) AND (ceiling_usd <= 999999999.999999999))) AND ((cap_usd IS NULL) OR ((cap_usd >= 0.000000001) AND (cap_usd <= 999999999.999999999))))),
    CONSTRAINT ck_personal_llm_reservations_bound CHECK (((((ceiling_state)::text = 'bounded'::text) AND (ceiling_usd IS NOT NULL) AND ((ceiling_usd = (0)::numeric) OR (bound_version IS NOT NULL))) OR (((ceiling_state)::text = 'unbounded'::text) AND (ceiling_usd IS NULL) AND (bound_version IS NULL) AND (cap_usd IS NULL)) OR (((ceiling_state)::text = 'undefined'::text) AND (ceiling_usd = (0)::numeric) AND (bound_version IS NULL)))),
    CONSTRAINT ck_personal_llm_reservations_state CHECK (((ceiling_state)::text = ANY (ARRAY[('bounded'::character varying)::text, ('unbounded'::character varying)::text, ('undefined'::character varying)::text]))),
    CONSTRAINT ck_personal_llm_reservations_undefined_policy CHECK (((undefined_policy_version)::text = 'owner-undefined-allow-v1'::text))
);


--
-- Name: personal_llm_reservations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.personal_llm_reservations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: personal_llm_reservations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.personal_llm_reservations_id_seq OWNED BY public.personal_llm_reservations.id;


--
-- Name: plan_model_grants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.plan_model_grants (
    id integer NOT NULL,
    plan character varying(20) NOT NULL,
    capability character varying(64) NOT NULL,
    llm_model_id integer NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    priority integer DEFAULT 100 NOT NULL,
    is_default boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_plan_model_grant_capability CHECK (((capability)::text = ANY ((ARRAY['text'::character varying, 'image'::character varying, 'video'::character varying, 'embedding'::character varying, 'audio'::character varying])::text[]))),
    CONSTRAINT ck_plan_model_grant_plan CHECK (((plan)::text = ANY ((ARRAY['starter'::character varying, 'pro'::character varying, 'business'::character varying])::text[]))),
    CONSTRAINT ck_plan_model_grant_priority CHECK ((priority >= 0))
);


--
-- Name: plan_model_grants_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.plan_model_grants_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: plan_model_grants_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.plan_model_grants_id_seq OWNED BY public.plan_model_grants.id;


--
-- Name: planner_event_claims; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.planner_event_claims (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    contact_id integer NOT NULL,
    run_id integer NOT NULL,
    originated_contact_id integer,
    event_type character varying(20) NOT NULL,
    year integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_planner_event_claim_type CHECK (((event_type)::text = ANY ((ARRAY['birthday'::character varying, 'anniversary'::character varying])::text[]))),
    CONSTRAINT ck_planner_event_claim_year CHECK (((year >= 1970) AND (year <= 2100)))
);


--
-- Name: planner_event_claims_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.planner_event_claims_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: planner_event_claims_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.planner_event_claims_id_seq OWNED BY public.planner_event_claims.id;


--
-- Name: planner_event_groups; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.planner_event_groups (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    run_id integer NOT NULL,
    origin_contact_id integer NOT NULL,
    event_type character varying(20) NOT NULL,
    year integer NOT NULL,
    origin_run_id integer,
    root_task_id integer,
    greeting_task_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_planner_event_group_type CHECK (((event_type)::text = ANY ((ARRAY['birthday'::character varying, 'anniversary'::character varying])::text[]))),
    CONSTRAINT ck_planner_event_group_year CHECK (((year >= 1970) AND (year <= 2100)))
);


--
-- Name: planner_event_groups_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.planner_event_groups_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: planner_event_groups_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.planner_event_groups_id_seq OWNED BY public.planner_event_groups.id;


--
-- Name: planner_event_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.planner_event_runs (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    contact_id integer,
    event_type character varying(20) NOT NULL,
    year integer NOT NULL,
    root_task_id integer,
    greeting_task_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_planner_event_type CHECK (((event_type)::text = ANY ((ARRAY['birthday'::character varying, 'anniversary'::character varying])::text[]))),
    CONSTRAINT ck_planner_event_year CHECK (((year >= 1970) AND (year <= 2100)))
);


--
-- Name: planner_event_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.planner_event_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: planner_event_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.planner_event_runs_id_seq OWNED BY public.planner_event_runs.id;


--
-- Name: planner_event_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.planner_event_settings (
    tenant_id integer NOT NULL,
    owner_user_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: planner_reminders; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.planner_reminders (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    recipient_user_id integer NOT NULL,
    channel character varying(20) DEFAULT 'inbox'::character varying NOT NULL,
    preset character varying(20) NOT NULL,
    remind_at timestamp with time zone NOT NULL,
    snoozed_until timestamp with time zone,
    next_attempt_at timestamp with time zone NOT NULL,
    state character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    sent_at timestamp with time zone,
    version integer DEFAULT 1 NOT NULL,
    generation integer DEFAULT 1 NOT NULL,
    notification_id integer,
    last_error character varying(60),
    late boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_planner_reminder_channel CHECK (((channel)::text = ANY ((ARRAY['inbox'::character varying, 'telegram'::character varying, 'vk'::character varying, 'email'::character varying, 'max'::character varying])::text[]))),
    CONSTRAINT ck_planner_reminder_delivery_time CHECK ((((state)::text = 'delivered'::text) = (sent_at IS NOT NULL))),
    CONSTRAINT ck_planner_reminder_generation CHECK (((version > 0) AND (generation > 0))),
    CONSTRAINT ck_planner_reminder_preset CHECK (((preset)::text = ANY ((ARRAY['day'::character varying, 'week'::character varying, 'month'::character varying, 'custom'::character varying])::text[]))),
    CONSTRAINT ck_planner_reminder_state CHECK (((state)::text = ANY ((ARRAY['pending'::character varying, 'deferred'::character varying, 'delivered'::character varying, 'cancelled'::character varying])::text[])))
);


--
-- Name: planner_reminders_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.planner_reminders_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: planner_reminders_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.planner_reminders_id_seq OWNED BY public.planner_reminders.id;


--
-- Name: planner_tasks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.planner_tasks (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    assignee_id integer,
    title_encrypted character varying NOT NULL,
    description_encrypted character varying,
    series_template_encrypted character varying NOT NULL,
    due_at timestamp with time zone,
    due_date date,
    timezone character varying(100) NOT NULL,
    priority character varying(10) NOT NULL,
    status character varying(20) NOT NULL,
    category character varying(100) NOT NULL,
    tags json NOT NULL,
    contact_id integer,
    parent_id integer,
    series_id integer,
    previous_occurrence_id integer,
    occurrence_key character varying(64) NOT NULL,
    occurrence_index integer NOT NULL,
    recurrence text,
    recurrence_source character varying(100) DEFAULT 'planner'::character varying NOT NULL,
    version integer NOT NULL,
    completed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    CONSTRAINT ck_planner_completion CHECK ((((status)::text = 'done'::text) = (completed_at IS NOT NULL))),
    CONSTRAINT ck_planner_deadline CHECK (((due_at IS NULL) OR (due_date IS NULL))),
    CONSTRAINT ck_planner_parent CHECK (((parent_id IS NULL) OR (parent_id <> id))),
    CONSTRAINT ck_planner_priority CHECK (((priority)::text = ANY ((ARRAY['low'::character varying, 'medium'::character varying, 'high'::character varying, 'critical'::character varying])::text[]))),
    CONSTRAINT ck_planner_recurrence_due CHECK (((recurrence IS NULL) OR (due_at IS NOT NULL) OR (due_date IS NOT NULL))),
    CONSTRAINT ck_planner_status CHECK (((status)::text = ANY ((ARRAY['todo'::character varying, 'in_progress'::character varying, 'done'::character varying, 'cancelled'::character varying])::text[]))),
    CONSTRAINT ck_planner_versions CHECK (((version > 0) AND (occurrence_index >= 0)))
);


--
-- Name: planner_tasks_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.planner_tasks_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: planner_tasks_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.planner_tasks_id_seq OWNED BY public.planner_tasks.id;


--
-- Name: platforms; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.platforms (
    id integer NOT NULL,
    name character varying(50) NOT NULL,
    platform_type public.platform_type NOT NULL,
    is_active boolean DEFAULT true,
    base_url character varying(255) NOT NULL
);


--
-- Name: platforms_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.platforms_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: platforms_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.platforms_id_seq OWNED BY public.platforms.id;


--
-- Name: provider_rate_budgets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.provider_rate_budgets (
    tenant_id integer NOT NULL,
    provider character varying(30) NOT NULL,
    account_key character varying(64) NOT NULL,
    connection_id integer NOT NULL,
    tokens double precision NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    blocked_until timestamp with time zone,
    CONSTRAINT ck_provider_rate_account_digest CHECK ((length((account_key)::text) = 64)),
    CONSTRAINT ck_provider_rate_tokens_nonnegative CHECK ((tokens >= (0)::double precision))
);


--
-- Name: role_permission; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.role_permission (
    role_id integer NOT NULL,
    permission_id integer NOT NULL
);


--
-- Name: roles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.roles (
    id integer NOT NULL,
    codename character varying(32) NOT NULL,
    description text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_platform_role_codename CHECK (((codename)::text = ANY (ARRAY[('user'::character varying)::text, ('operator'::character varying)::text, ('admin'::character varying)::text, ('superuser'::character varying)::text])))
);


--
-- Name: roles_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.roles_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: roles_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.roles_id_seq OWNED BY public.roles.id;


--
-- Name: scenario_templates; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.scenario_templates (
    id integer NOT NULL,
    slug character varying(64) NOT NULL,
    name character varying(255) NOT NULL,
    description text,
    task_type character varying(32) DEFAULT 'social'::character varying NOT NULL,
    thinking_effort character varying(16) DEFAULT 'medium'::character varying NOT NULL,
    include_media boolean DEFAULT true NOT NULL,
    content_types json,
    analysis_types json,
    prompt_variables json,
    scope json,
    base_prompt text,
    is_active boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 100 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_scenario_templates_task_type CHECK (((task_type)::text = ANY ((ARRAY['social'::character varying, 'mail'::character varying, 'documents'::character varying, 'general'::character varying, 'crm'::character varying])::text[]))),
    CONSTRAINT ck_scenario_templates_thinking_effort CHECK (((thinking_effort)::text = ANY ((ARRAY['low'::character varying, 'medium'::character varying, 'high'::character varying])::text[])))
);


--
-- Name: scenario_templates_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.scenario_templates_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: scenario_templates_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.scenario_templates_id_seq OWNED BY public.scenario_templates.id;


--
-- Name: service_plan_backfill_resolutions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.service_plan_backfill_resolutions (
    tenant_id integer NOT NULL,
    holder_user_id integer NOT NULL,
    owner_user_ids json NOT NULL,
    legacy_plan character varying(20) NOT NULL,
    legacy_plan_expires_at timestamp with time zone,
    plan_code character varying(20) NOT NULL,
    policy_version integer NOT NULL,
    plan_is_active boolean NOT NULL,
    plan_expires_at timestamp with time zone,
    plan_decision_ref character varying(250),
    operator_user_id integer NOT NULL,
    decision_ref character varying(250) NOT NULL,
    resolved_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_service_plan_backfill_decision CHECK ((length(TRIM(BOTH FROM decision_ref)) > 0)),
    CONSTRAINT ck_service_plan_backfill_operator CHECK ((operator_user_id > 0)),
    CONSTRAINT ck_service_plan_backfill_owners CHECK ((json_typeof(owner_user_ids) = 'array'::text))
);


--
-- Name: service_plan_backfill_resolutions_tenant_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.service_plan_backfill_resolutions_tenant_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: service_plan_backfill_resolutions_tenant_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.service_plan_backfill_resolutions_tenant_id_seq OWNED BY public.service_plan_backfill_resolutions.tenant_id;


--
-- Name: service_plan_policies; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.service_plan_policies (
    plan_code character varying(20) NOT NULL,
    policy_version integer NOT NULL,
    module_grants json NOT NULL,
    daily_quotas json NOT NULL,
    resource_limits json NOT NULL,
    owned_workspace_limit_configured boolean DEFAULT false NOT NULL,
    max_owned_workspaces bigint,
    token_policy_configured boolean DEFAULT false NOT NULL,
    token_unit character varying(80),
    token_period character varying(80),
    token_limit bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_service_plan_policy_code CHECK (((plan_code)::text = ANY ((ARRAY['starter'::character varying, 'pro'::character varying, 'business'::character varying])::text[]))),
    CONSTRAINT ck_service_plan_policy_grants CHECK ((json_typeof(module_grants) = 'array'::text)),
    CONSTRAINT ck_service_plan_policy_quotas CHECK ((json_typeof(daily_quotas) = 'object'::text)),
    CONSTRAINT ck_service_plan_policy_resources CHECK ((json_typeof(resource_limits) = 'object'::text)),
    CONSTRAINT ck_service_plan_policy_tokens CHECK ((((NOT token_policy_configured) AND (token_unit IS NULL) AND (token_period IS NULL) AND (token_limit IS NULL)) OR (token_policy_configured AND (token_unit IS NOT NULL) AND (length(TRIM(BOTH FROM token_unit)) > 0) AND (token_period IS NOT NULL) AND (length(TRIM(BOTH FROM token_period)) > 0) AND ((token_limit IS NULL) OR (token_limit >= 0))))),
    CONSTRAINT ck_service_plan_policy_version CHECK ((policy_version > 0)),
    CONSTRAINT ck_service_plan_policy_workspaces CHECK (((owned_workspace_limit_configured OR (max_owned_workspaces IS NULL)) AND ((max_owned_workspaces IS NULL) OR (max_owned_workspaces >= 0))))
);


--
-- Name: social_sources; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.social_sources (
    id integer NOT NULL,
    platform_id integer NOT NULL,
    source_type public.source_type NOT NULL,
    external_id character varying(100) NOT NULL,
    name character varying(255) NOT NULL,
    params json NOT NULL,
    is_active boolean NOT NULL,
    last_checked timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id integer NOT NULL,
    last_item_id character varying(100),
    owner_task_id integer,
    owner_user_id integer,
    lane_private boolean DEFAULT false NOT NULL,
    owner_card_id integer,
    CONSTRAINT ck_source_lane_lifetime CHECK ((((owner_task_id IS NULL) OR (owner_card_id IS NULL)) AND
CASE
    WHEN lane_private THEN ((owner_task_id IS NOT NULL) OR (NOT is_active))
    ELSE ((owner_task_id IS NULL) AND (owner_card_id IS NULL))
END)),
    CONSTRAINT t101_no_owner CHECK ((owner_task_id IS NULL))
);


--
-- Name: COLUMN social_sources.last_item_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.social_sources.last_item_id IS 'Watermark of the newest ingested item for push-based sources (Telegram Bot API)';


--
-- Name: COLUMN social_sources.owner_user_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.social_sources.owner_user_id IS 'Member whose personal L2 credential this source collects with; NULL = service-only';


--
-- Name: source_objects; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_objects (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    connection_id integer NOT NULL,
    external_id character varying(1500) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: source_objects_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.source_objects_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: source_objects_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.source_objects_id_seq OWNED BY public.source_objects.id;


--
-- Name: sources_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sources_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sources_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sources_id_seq OWNED BY public.social_sources.id;


--
-- Name: task_backfill_records; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_backfill_records (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    run_id integer NOT NULL,
    legacy_namespace character varying(64) NOT NULL,
    legacy_id bigint NOT NULL,
    task_id integer,
    outcome character varying(16) NOT NULL,
    source_fingerprint character varying(64),
    access_fingerprint character varying(64),
    reason character varying(160),
    details json,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_backfill_outcome CHECK (((outcome)::text = ANY ((ARRAY['mapped'::character varying, 'replayed'::character varying, 'restricted'::character varying, 'unresolved'::character varying, 'skipped'::character varying])::text[])))
);


--
-- Name: task_backfill_records_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_backfill_records_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_backfill_records_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_backfill_records_id_seq OWNED BY public.task_backfill_records.id;


--
-- Name: task_backfill_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_backfill_runs (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    watermark timestamp with time zone NOT NULL,
    planner_cursor integer DEFAULT 0 NOT NULL,
    agent_cursor integer DEFAULT 0 NOT NULL,
    replay_planner_cursor integer DEFAULT 0 NOT NULL,
    replay_agent_cursor integer DEFAULT 0 NOT NULL,
    replay_until timestamp with time zone,
    status character varying(16) DEFAULT 'running'::character varying NOT NULL,
    counts json DEFAULT '{}'::json NOT NULL,
    error text,
    completed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_backfill_status CHECK (((status)::text = ANY ((ARRAY['running'::character varying, 'paused'::character varying, 'completed'::character varying, 'failed'::character varying])::text[])))
);


--
-- Name: task_backfill_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_backfill_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_backfill_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_backfill_runs_id_seq OWNED BY public.task_backfill_runs.id;


--
-- Name: task_billing_payers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_billing_payers (
    id integer NOT NULL,
    agent_task_id integer NOT NULL,
    tenant_id integer NOT NULL,
    payer_user_id integer NOT NULL,
    consented_by_user_id integer NOT NULL,
    consented_at timestamp with time zone DEFAULT now() NOT NULL,
    consent_version integer NOT NULL,
    CONSTRAINT ck_task_billing_payers_identity CHECK (((agent_task_id > 0) AND (consent_version > 0))),
    CONSTRAINT ck_task_billing_payers_self_consent CHECK ((consented_by_user_id = payer_user_id))
);


--
-- Name: task_billing_payers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_billing_payers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_billing_payers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_billing_payers_id_seq OWNED BY public.task_billing_payers.id;


--
-- Name: task_bindings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_bindings (
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    revision integer NOT NULL,
    name character varying(64) NOT NULL,
    kind character varying(24) NOT NULL,
    source_id integer,
    connection_id integer,
    CONSTRAINT ck_task_binding_target_kind CHECK (((((kind)::text = 'social_source'::text) AND (connection_id IS NULL)) OR (((kind)::text = ANY ((ARRAY['mail_folder'::character varying, 'disk_folder'::character varying, 'crm'::character varying])::text[])) AND (source_id IS NULL))))
);


--
-- Name: task_chat_bindings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_chat_bindings (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    user_id integer NOT NULL,
    task_id integer NOT NULL,
    session_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: task_chat_bindings_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_chat_bindings_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_chat_bindings_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_chat_bindings_id_seq OWNED BY public.task_chat_bindings.id;


--
-- Name: task_decision_links; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_decision_links (
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    source character varying(16) NOT NULL,
    source_id integer NOT NULL,
    CONSTRAINT ck_task_decision_link_source CHECK (((source)::text = ANY ((ARRAY['command'::character varying, 'document'::character varying])::text[])))
);


--
-- Name: task_decisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_decisions (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    task_version integer NOT NULL,
    reviewer_id integer,
    expires_at timestamp with time zone NOT NULL,
    reason text NOT NULL,
    outcome character varying(16),
    outcome_reason text,
    decided_at timestamp with time zone,
    CONSTRAINT ck_task_decision_outcome CHECK ((((outcome IS NULL) AND (decided_at IS NULL)) OR ((outcome IS NOT NULL) AND ((outcome)::text = ANY ((ARRAY['accepted'::character varying, 'rejected'::character varying])::text[])) AND (decided_at IS NOT NULL))))
);


--
-- Name: task_decisions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_decisions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_decisions_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_decisions_id_seq OWNED BY public.task_decisions.id;


--
-- Name: task_effect_receipts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_effect_receipts (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    run_id integer NOT NULL,
    revision integer NOT NULL,
    principal_id integer NOT NULL,
    job_id integer NOT NULL,
    claim_attempt integer NOT NULL,
    claim_started_at timestamp with time zone NOT NULL,
    step_name character varying(64) NOT NULL,
    effect_key character varying(64) NOT NULL,
    intent_digest character varying(64) NOT NULL,
    state character varying(12) NOT NULL,
    reserved_at timestamp with time zone NOT NULL,
    started_at timestamp with time zone,
    settled_at timestamp with time zone,
    CONSTRAINT ck_task_effect_receipt_state CHECK (((((state)::text = 'reserved'::text) AND (started_at IS NULL) AND (settled_at IS NULL)) OR (((state)::text = 'started'::text) AND (started_at IS NOT NULL) AND (settled_at IS NULL)) OR (((state)::text = 'settled'::text) AND (started_at IS NOT NULL) AND (settled_at IS NOT NULL))))
);


--
-- Name: task_effect_receipts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_effect_receipts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_effect_receipts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_effect_receipts_id_seq OWNED BY public.task_effect_receipts.id;


--
-- Name: task_links; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_links (
    tenant_id integer NOT NULL,
    from_task_id integer NOT NULL,
    relation character varying(24) NOT NULL,
    to_task_id integer NOT NULL,
    legacy_namespace character varying(64),
    legacy_id bigint,
    details json,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_link_distinct_tasks CHECK ((from_task_id <> to_task_id)),
    CONSTRAINT ck_task_link_relation CHECK (((relation)::text = ANY ((ARRAY['execution_for'::character varying, 'related'::character varying])::text[])))
);


--
-- Name: task_notes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_notes (
    id uuid NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    author_id integer NOT NULL,
    team boolean NOT NULL,
    body_encrypted character varying NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL
);


--
-- Name: task_participants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_participants (
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    user_id integer NOT NULL,
    role character varying(16) NOT NULL,
    CONSTRAINT ck_task_participant_role CHECK (((role)::text = ANY ((ARRAY['collaborator'::character varying, 'watcher'::character varying])::text[])))
);


--
-- Name: task_plan_revisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_plan_revisions (
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    revision integer NOT NULL,
    scheduled_principal_id integer,
    definition_encrypted character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_plan_revision_positive CHECK ((revision > 0))
);


--
-- Name: task_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_runs (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    revision integer NOT NULL,
    trigger_id integer,
    occurrence_at timestamp with time zone,
    manual_actor_id integer,
    request_key character varying(64),
    fingerprint character varying(64) NOT NULL,
    principal_id integer,
    payer_user_id integer,
    job_id integer,
    status character varying(16) NOT NULL,
    effective_at timestamp with time zone NOT NULL,
    admitted_inputs_encrypted text NOT NULL,
    checkpoint_encrypted text,
    result json,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_run_origin CHECK ((((trigger_id IS NULL) AND (occurrence_at IS NULL) AND (manual_actor_id IS NOT NULL) AND (request_key IS NOT NULL)) OR ((trigger_id IS NOT NULL) AND (occurrence_at IS NOT NULL) AND (manual_actor_id IS NULL) AND (request_key IS NULL)))),
    CONSTRAINT ck_task_run_status CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'running'::character varying, 'done'::character varying, 'failed'::character varying, 'cancelled'::character varying, 'unknown'::character varying, 'skipped'::character varying])::text[])))
);


--
-- Name: task_runs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_runs_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_runs_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_runs_id_seq OWNED BY public.task_runs.id;


--
-- Name: task_source_links; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_source_links (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    source_object_id integer NOT NULL,
    relation character varying(48) NOT NULL,
    details json,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_source_link_relation CHECK (((length((relation)::text) >= 1) AND (length((relation)::text) <= 48)))
);


--
-- Name: task_source_links_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_source_links_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_source_links_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_source_links_id_seq OWNED BY public.task_source_links.id;


--
-- Name: task_triggers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_triggers (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    task_id integer NOT NULL,
    revision integer NOT NULL,
    principal_id integer,
    cron_expression character varying(100) NOT NULL,
    timezone_name character varying(100) NOT NULL,
    enabled boolean NOT NULL,
    next_due_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_trigger_cursor CHECK ((enabled = (next_due_at IS NOT NULL)))
);


--
-- Name: task_triggers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.task_triggers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: task_triggers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.task_triggers_id_seq OWNED BY public.task_triggers.id;


--
-- Name: tasks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tasks (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    assignee_id integer,
    title_encrypted character varying NOT NULL,
    description_encrypted character varying,
    series_template_encrypted character varying NOT NULL,
    due_at timestamp with time zone,
    due_date date,
    timezone character varying(100) NOT NULL,
    visibility character varying(16) NOT NULL,
    priority character varying(10) NOT NULL,
    status character varying(20) NOT NULL,
    category character varying(100) NOT NULL,
    tags json NOT NULL,
    contact_id integer,
    parent_id integer,
    series_id integer,
    previous_occurrence_id integer,
    occurrence_key character varying(64) NOT NULL,
    occurrence_index integer NOT NULL,
    recurrence text,
    recurrence_source character varying(100) DEFAULT 'planner'::character varying NOT NULL,
    version integer NOT NULL,
    completed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    deleted_at timestamp with time zone,
    paused_at timestamp with time zone,
    paused_by_user_id integer,
    pause_comment_encrypted character varying,
    CONSTRAINT ck_task_completion CHECK ((((status)::text = 'done'::text) = (completed_at IS NOT NULL))),
    CONSTRAINT ck_task_deadline CHECK (((due_at IS NULL) OR (due_date IS NULL))),
    CONSTRAINT ck_task_parent CHECK (((parent_id IS NULL) OR (parent_id <> id))),
    CONSTRAINT ck_task_priority CHECK (((priority)::text = ANY ((ARRAY['low'::character varying, 'medium'::character varying, 'high'::character varying, 'critical'::character varying])::text[]))),
    CONSTRAINT ck_task_recurrence_due CHECK (((recurrence IS NULL) OR (due_at IS NOT NULL) OR (due_date IS NOT NULL))),
    CONSTRAINT ck_task_status CHECK (((status)::text = ANY ((ARRAY['todo'::character varying, 'in_progress'::character varying, 'done'::character varying, 'cancelled'::character varying])::text[]))),
    CONSTRAINT ck_task_versions CHECK (((version > 0) AND (occurrence_index >= 0))),
    CONSTRAINT ck_task_visibility CHECK (((visibility)::text = ANY ((ARRAY['private'::character varying, 'shared'::character varying, 'workspace'::character varying])::text[])))
);


--
-- Name: tasks_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.tasks_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: tasks_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.tasks_id_seq OWNED BY public.tasks.id;


--
-- Name: telegram_login_attempts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.telegram_login_attempts (
    id character varying(36) NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    request_key character varying(36) NOT NULL,
    state character varying(20) NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    code_attempts integer DEFAULT 0 NOT NULL,
    password_attempts integer DEFAULT 0 NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    secret_encrypted text NOT NULL,
    failure_code character varying(40),
    authorization_id integer,
    grant_id integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    recovery_authorization_id integer,
    recovery_revision integer,
    CONSTRAINT ck_telegram_login_counters CHECK (((revision > 0) AND (code_attempts >= 0) AND (password_attempts >= 0))),
    CONSTRAINT ck_telegram_login_recovery_pin CHECK ((((recovery_authorization_id IS NULL) AND (recovery_revision IS NULL)) OR ((recovery_authorization_id IS NOT NULL) AND (recovery_revision IS NOT NULL) AND (recovery_revision > 0)))),
    CONSTRAINT ck_telegram_login_state CHECK (((state)::text = ANY ((ARRAY['processing'::character varying, 'code'::character varying, 'password'::character varying, 'completed'::character varying, 'failed'::character varying, 'expired'::character varying, 'cancelled'::character varying])::text[])))
);


--
-- Name: telegram_login_request_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.telegram_login_request_keys (
    owner_user_id integer NOT NULL,
    request_key character varying(36) NOT NULL
);


--
-- Name: tenant_channels; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_channels (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    channel character varying(20) NOT NULL,
    chat_id character varying(100) NOT NULL,
    kind character varying(20) DEFAULT 'private'::character varying NOT NULL,
    is_digest_target boolean DEFAULT false NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: tenant_channels_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.tenant_channels_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: tenant_channels_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.tenant_channels_id_seq OWNED BY public.tenant_channels.id;


--
-- Name: tenant_invites; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_invites (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    code_hash character varying(64) NOT NULL,
    expires_at timestamp with time zone,
    max_uses integer DEFAULT 1 NOT NULL,
    used_count integer DEFAULT 0 NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    role_id integer
);


--
-- Name: COLUMN tenant_invites.role_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.tenant_invites.role_id IS 'Platform role to assign on invite redemption';


--
-- Name: tenant_invites_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.tenant_invites_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: tenant_invites_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.tenant_invites_id_seq OWNED BY public.tenant_invites.id;


--
-- Name: tenant_users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_users (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    channel character varying(20) NOT NULL,
    external_user_id character varying(100) NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    user_id integer,
    role_id integer,
    ai_chat_enabled boolean DEFAULT false NOT NULL
);


--
-- Name: COLUMN tenant_users.role_id; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.tenant_users.role_id IS 'Platform role for this workspace membership (NULL = legacy/unresolved)';


--
-- Name: tenant_users_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.tenant_users_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: tenant_users_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.tenant_users_id_seq OWNED BY public.tenant_users.id;


--
-- Name: tenants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenants (
    id integer NOT NULL,
    name character varying(100) NOT NULL,
    slug character varying(50) NOT NULL,
    plan character varying(20) DEFAULT 'pro'::character varying NOT NULL,
    timezone character varying(50) DEFAULT 'Europe/Moscow'::character varying NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    daily_cost_limit double precision DEFAULT '5'::double precision NOT NULL,
    max_sources integer DEFAULT 20 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    agent_style json,
    agent_model character varying(100),
    agent_max_tokens integer DEFAULT 1024,
    agent_temperature double precision DEFAULT '0.3'::double precision,
    agent_system_prompt text,
    agent_model_id integer,
    plan_expires_at timestamp with time zone,
    plan_holder_user_id integer NOT NULL,
    analysis_retention_days integer,
    raw_retention_days integer,
    agent_reasoning_effort character varying(16),
    CONSTRAINT ck_tenants_analysis_retention_days CHECK (((analysis_retention_days IS NULL) OR ((analysis_retention_days >= 1) AND (analysis_retention_days <= 3650)))),
    CONSTRAINT ck_tenants_plan CHECK (((plan)::text = ANY (ARRAY[('starter'::character varying)::text, ('pro'::character varying)::text, ('business'::character varying)::text]))),
    CONSTRAINT ck_tenants_raw_retention_days CHECK (((raw_retention_days IS NULL) OR ((raw_retention_days >= 1) AND (raw_retention_days <= 3650))))
);


--
-- Name: COLUMN tenants.agent_style; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.tenants.agent_style IS 'Owner''s reply style contract: {tone, length, language, quiet_hours}; rendered into the system prompt';


--
-- Name: tenants_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.tenants_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: tenants_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.tenants_id_seq OWNED BY public.tenants.id;


--
-- Name: thread_triage_decisions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.thread_triage_decisions (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    thread_id integer NOT NULL,
    decided_by_user_id integer NOT NULL,
    category character varying(24) NOT NULL,
    reason_encrypted text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    CONSTRAINT ck_thread_triage_decisions_category CHECK (((category)::text = ANY ((ARRAY['needs_reply'::character varying, 'fyi'::character varying, 'can_wait'::character varying, 'uncertain'::character varying])::text[])))
);


--
-- Name: thread_triage_decisions_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.thread_triage_decisions ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.thread_triage_decisions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: today_result_reads; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.today_result_reads (
    tenant_id integer NOT NULL,
    user_id integer NOT NULL,
    run_id integer NOT NULL,
    seen_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: today_task_dispositions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.today_task_dispositions (
    tenant_id integer NOT NULL,
    user_id integer NOT NULL,
    task_id integer NOT NULL,
    snoozed_until timestamp with time zone,
    dismissed boolean DEFAULT false NOT NULL,
    seen_at timestamp with time zone
);


--
-- Name: trusted_outbound_host_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.trusted_outbound_host_events (
    id integer NOT NULL,
    event_id character varying(32) NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    action character varying(32) NOT NULL,
    actor_id integer NOT NULL,
    host_entry_id integer NOT NULL,
    host character varying(253) NOT NULL,
    snapshot jsonb NOT NULL,
    CONSTRAINT ck_trusted_outbound_host_events_action CHECK (((action)::text = ANY ((ARRAY['admin.trusted_host_add'::character varying, 'admin.trusted_host_remove'::character varying])::text[]))),
    CONSTRAINT ck_trusted_outbound_host_events_actor CHECK ((actor_id > 0)),
    CONSTRAINT ck_trusted_outbound_host_events_entry CHECK ((host_entry_id > 0)),
    CONSTRAINT ck_trusted_outbound_host_events_event_id CHECK (((event_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_trusted_outbound_host_events_snapshot CHECK ((jsonb_typeof(snapshot) = 'object'::text))
);


--
-- Name: trusted_outbound_host_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.trusted_outbound_host_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: trusted_outbound_host_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.trusted_outbound_host_events_id_seq OWNED BY public.trusted_outbound_host_events.id;


--
-- Name: trusted_outbound_hosts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.trusted_outbound_hosts (
    id integer NOT NULL,
    host character varying(253) NOT NULL,
    kind character varying(16) NOT NULL,
    authorized_addresses jsonb DEFAULT '[]'::jsonb NOT NULL,
    note character varying(200) DEFAULT ''::character varying NOT NULL,
    created_by_actor_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_trusted_outbound_hosts_addresses CHECK (((jsonb_typeof(authorized_addresses) = 'array'::text) AND ((((kind)::text = 'public'::text) AND (jsonb_array_length(authorized_addresses) = 0)) OR (((kind)::text = 'private'::text) AND ((jsonb_array_length(authorized_addresses) >= 1) AND (jsonb_array_length(authorized_addresses) <= 16)))))),
    CONSTRAINT ck_trusted_outbound_hosts_creator CHECK ((created_by_actor_id > 0)),
    CONSTRAINT ck_trusted_outbound_hosts_host CHECK (((host)::text ~ '^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$'::text)),
    CONSTRAINT ck_trusted_outbound_hosts_kind CHECK (((kind)::text = ANY ((ARRAY['public'::character varying, 'private'::character varying])::text[]))),
    CONSTRAINT ck_trusted_outbound_hosts_note CHECK ((length((note)::text) <= 200))
);


--
-- Name: trusted_outbound_hosts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.trusted_outbound_hosts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: trusted_outbound_hosts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.trusted_outbound_hosts_id_seq OWNED BY public.trusted_outbound_hosts.id;


--
-- Name: unified_messages; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.unified_messages (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    pii_updated_at bigint DEFAULT '1'::bigint NOT NULL,
    connection_id integer NOT NULL,
    contact_id integer,
    thread_id integer,
    channel character varying(20) NOT NULL,
    original_id character varying(255) NOT NULL,
    external_message_id_hash character varying(64),
    in_reply_to_hash character varying(64),
    direction character varying(20) NOT NULL,
    sent_at timestamp with time zone NOT NULL,
    received_at timestamp with time zone NOT NULL,
    subject_encrypted character varying,
    sender_encrypted character varying,
    recipient_encrypted character varying,
    original_url character varying(1024),
    content_hash character varying(71),
    is_read boolean DEFAULT false NOT NULL,
    is_archived boolean DEFAULT false NOT NULL,
    is_hidden boolean DEFAULT false NOT NULL,
    unavailable_at timestamp with time zone,
    CONSTRAINT ck_unified_messages_channel CHECK (((channel)::text = ANY ((ARRAY['email'::character varying, 'telegram'::character varying, 'max'::character varying, 'phone'::character varying, 'bitrix24'::character varying, 'vk'::character varying])::text[]))),
    CONSTRAINT ck_unified_messages_direction CHECK (((direction)::text = ANY ((ARRAY['inbound'::character varying, 'outbound'::character varying])::text[])))
);


--
-- Name: unified_messages_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.unified_messages_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: unified_messages_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.unified_messages_id_seq OWNED BY public.unified_messages.id;


--
-- Name: user_credentials; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_credentials (
    id integer NOT NULL,
    user_id integer NOT NULL,
    platform character varying(30) NOT NULL,
    kind character varying(30) NOT NULL,
    label character varying(100),
    secret_encrypted text NOT NULL,
    expires_at timestamp with time zone,
    meta json,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    refresh_secret_encrypted text,
    vk_search_generation uuid,
    CONSTRAINT ck_user_credentials_vk_refresh_secret CHECK ((((platform)::text <> 'vk'::text) OR ((kind)::text <> 'user_token'::text) OR (((meta IS NULL) OR (NOT ((meta)::jsonb ? 'refresh_token'::text))) AND ((COALESCE(((meta)::jsonb -> 'refresh_available'::text), 'false'::jsonb) = 'true'::jsonb) = (refresh_secret_encrypted IS NOT NULL)))))
);


--
-- Name: user_credentials_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.user_credentials_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: user_credentials_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.user_credentials_id_seq OWNED BY public.user_credentials.id;


--
-- Name: user_service_plans; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_service_plans (
    user_id integer NOT NULL,
    plan_code character varying(20) NOT NULL,
    policy_version integer NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    plan_expires_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.users (
    id integer NOT NULL,
    username character varying(50) NOT NULL,
    email character varying(100) NOT NULL,
    hashed_password character varying(255) NOT NULL,
    is_active boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    role_id integer NOT NULL
);


--
-- Name: users_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.users_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: users_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.users_id_seq OWNED BY public.users.id;


--
-- Name: web_research_quotas; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.web_research_quotas (
    tenant_id integer NOT NULL,
    account_key character varying(80) NOT NULL,
    day_key character varying(10) NOT NULL,
    daily_used integer NOT NULL,
    daily_quota integer NOT NULL,
    burst_tokens double precision NOT NULL,
    burst_limit integer NOT NULL,
    rate_per_minute double precision NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_web_research_quotas_account_key CHECK (((length((account_key)::text) >= 1) AND (length((account_key)::text) <= 80))),
    CONSTRAINT ck_web_research_quotas_burst CHECK (((burst_tokens >= (0)::double precision) AND (burst_limit > 0) AND (rate_per_minute > (0)::double precision))),
    CONSTRAINT ck_web_research_quotas_daily CHECK (((daily_used >= 0) AND (daily_quota > 0) AND (daily_used <= daily_quota))),
    CONSTRAINT ck_web_research_quotas_day_key CHECK ((length((day_key)::text) = 10))
);


--
-- Name: workspace_authorization_grants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_authorization_grants (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    authorization_id integer NOT NULL,
    authorization_revision integer NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workspace_authorization_revision CHECK ((authorization_revision > 0))
);


--
-- Name: workspace_authorization_grants_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.workspace_authorization_grants_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: workspace_authorization_grants_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.workspace_authorization_grants_id_seq OWNED BY public.workspace_authorization_grants.id;


--
-- Name: workspace_connection_secrets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_connection_secrets (
    connection_id integer NOT NULL,
    secret_encrypted text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: workspace_connections; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_connections (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    owner_user_id integer NOT NULL,
    platform character varying(30) NOT NULL,
    provider_id character varying(50) NOT NULL,
    auth_method character varying(30) NOT NULL,
    schema_version integer NOT NULL,
    label character varying(100) NOT NULL,
    account_key character varying(320) NOT NULL,
    config json NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    state character varying(20) DEFAULT 'unverified'::character varying NOT NULL,
    checked_at timestamp with time zone,
    check_code character varying(40),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workspace_connection_state CHECK (((state)::text = ANY ((ARRAY['unverified'::character varying, 'verified'::character varying, 'error'::character varying, 'reauth'::character varying, 'disabled'::character varying])::text[])))
);


--
-- Name: workspace_connections_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.workspace_connections_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: workspace_connections_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.workspace_connections_id_seq OWNED BY public.workspace_connections.id;


--
-- Name: workspace_offboarding_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_offboarding_events (
    id integer NOT NULL,
    event_id character varying(32) NOT NULL,
    workspace_id integer NOT NULL,
    actor_id integer NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    reason_code character varying(32) NOT NULL,
    retention_policy character varying(24) NOT NULL,
    expired_audit_count integer DEFAULT 0 NOT NULL,
    outcome character varying(16) DEFAULT 'succeeded'::character varying NOT NULL,
    CONSTRAINT ck_workspace_offboarding_events_actor_id CHECK (((actor_id > 0) AND (actor_id <= 2147483647))),
    CONSTRAINT ck_workspace_offboarding_events_event_id CHECK (((event_id)::text ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT ck_workspace_offboarding_events_expired_audit_count CHECK ((expired_audit_count >= 0)),
    CONSTRAINT ck_workspace_offboarding_events_outcome CHECK (((outcome)::text = 'succeeded'::text)),
    CONSTRAINT ck_workspace_offboarding_events_reason_code CHECK (((reason_code)::text = ANY ((ARRAY['duplicate'::character varying, 'owner_request'::character varying, 'contract_ended'::character varying, 'test_completed'::character varying])::text[]))),
    CONSTRAINT ck_workspace_offboarding_events_retention_policy CHECK (((retention_policy)::text = ANY ((ARRAY['preserve'::character varying, 'expire_elapsed'::character varying])::text[]))),
    CONSTRAINT ck_workspace_offboarding_events_workspace_id CHECK (((workspace_id > 0) AND (workspace_id <= 2147483647)))
);


--
-- Name: workspace_offboarding_events_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.workspace_offboarding_events_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: workspace_offboarding_events_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.workspace_offboarding_events_id_seq OWNED BY public.workspace_offboarding_events.id;


--
-- Name: workspace_outbound_hosts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_outbound_hosts (
    id integer NOT NULL,
    tenant_id integer NOT NULL,
    host character varying(253) NOT NULL,
    approved_by_user_id integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workspace_outbound_hosts_host CHECK (((host)::text ~ '^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$'::text))
);


--
-- Name: workspace_outbound_hosts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.workspace_outbound_hosts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: workspace_outbound_hosts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.workspace_outbound_hosts_id_seq OWNED BY public.workspace_outbound_hosts.id;


--
-- Name: workspace_role_permission; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_role_permission (
    role_id integer NOT NULL,
    permission_id integer NOT NULL
);


--
-- Name: workspace_roles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_roles (
    id integer NOT NULL,
    codename character varying(32) NOT NULL,
    description text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_workspace_role_codename CHECK (((codename)::text = ANY (ARRAY[('owner'::character varying)::text, ('admin'::character varying)::text, ('manager'::character varying)::text, ('analyst'::character varying)::text, ('viewer'::character varying)::text])))
);


--
-- Name: workspace_roles_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.workspace_roles_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: workspace_roles_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.workspace_roles_id_seq OWNED BY public.workspace_roles.id;


--
-- Name: action_audit_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.action_audit_events ALTER COLUMN id SET DEFAULT nextval('public.action_audit_events_id_seq'::regclass);


--
-- Name: agent_feedback id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_feedback ALTER COLUMN id SET DEFAULT nextval('public.agent_feedback_id_seq'::regclass);


--
-- Name: agent_memory id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory ALTER COLUMN id SET DEFAULT nextval('public.agent_memory_id_seq'::regclass);


--
-- Name: agent_messages id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_messages ALTER COLUMN id SET DEFAULT nextval('public.agent_messages_id_seq'::regclass);


--
-- Name: agent_scenarios id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_scenarios ALTER COLUMN id SET DEFAULT nextval('public.bot_scenarios_id_seq'::regclass);


--
-- Name: agent_sessions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_sessions ALTER COLUMN id SET DEFAULT nextval('public.agent_sessions_id_seq'::regclass);


--
-- Name: ai_analytics id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ai_analytics ALTER COLUMN id SET DEFAULT nextval('public.ai_analytics_id_seq'::regclass);


--
-- Name: analyzed_content_receipts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts ALTER COLUMN id SET DEFAULT nextval('public.analyzed_content_receipts_id_seq'::regclass);


--
-- Name: bot_actions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions ALTER COLUMN id SET DEFAULT nextval('public.bot_actions_id_seq'::regclass);


--
-- Name: business_command_targets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_command_targets ALTER COLUMN id SET DEFAULT nextval('public.business_command_targets_id_seq'::regclass);


--
-- Name: business_commands id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands ALTER COLUMN id SET DEFAULT nextval('public.business_commands_id_seq'::regclass);


--
-- Name: calendar_choices id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices ALTER COLUMN id SET DEFAULT nextval('public.calendar_choices_id_seq'::regclass);


--
-- Name: calendar_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events ALTER COLUMN id SET DEFAULT nextval('public.calendar_events_id_seq'::regclass);


--
-- Name: collected_items id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collected_items ALTER COLUMN id SET DEFAULT nextval('public.collected_items_id_seq'::regclass);


--
-- Name: collection_candidates id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_candidates ALTER COLUMN id SET DEFAULT nextval('public.collection_candidates_id_seq'::regclass);


--
-- Name: collection_lane_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_lane_runs ALTER COLUMN id SET DEFAULT nextval('public.collection_lane_runs_id_seq'::regclass);


--
-- Name: collection_seen id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_seen ALTER COLUMN id SET DEFAULT nextval('public.collection_seen_id_seq'::regclass);


--
-- Name: contact_channel_stats id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_channel_stats ALTER COLUMN id SET DEFAULT nextval('public.contact_channel_stats_id_seq'::regclass);


--
-- Name: contact_consents id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_consents ALTER COLUMN id SET DEFAULT nextval('public.contact_consents_id_seq'::regclass);


--
-- Name: contact_identities id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_identities ALTER COLUMN id SET DEFAULT nextval('public.contact_identities_id_seq'::regclass);


--
-- Name: contact_merge_journal id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_merge_journal ALTER COLUMN id SET DEFAULT nextval('public.contact_merge_journal_id_seq'::regclass);


--
-- Name: contacts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contacts ALTER COLUMN id SET DEFAULT nextval('public.contacts_id_seq'::regclass);


--
-- Name: crm_entities id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities ALTER COLUMN id SET DEFAULT nextval('public.crm_entities_id_seq'::regclass);


--
-- Name: digest_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_runs ALTER COLUMN id SET DEFAULT nextval('public.digest_runs_id_seq'::regclass);


--
-- Name: digest_subscription_batches id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_batches ALTER COLUMN id SET DEFAULT nextval('public.digest_subscription_batches_id_seq'::regclass);


--
-- Name: digest_subscriptions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions ALTER COLUMN id SET DEFAULT nextval('public.digest_subscriptions_id_seq'::regclass);


--
-- Name: document_revisions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions ALTER COLUMN id SET DEFAULT nextval('public.document_revisions_id_seq'::regclass);


--
-- Name: document_templates id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_templates ALTER COLUMN id SET DEFAULT nextval('public.document_templates_id_seq'::regclass);


--
-- Name: entitlement_usage id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entitlement_usage ALTER COLUMN id SET DEFAULT nextval('public.entitlement_usage_id_seq'::regclass);


--
-- Name: file_catalog_objects id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_objects ALTER COLUMN id SET DEFAULT nextval('public.file_catalog_objects_id_seq'::regclass);


--
-- Name: file_catalog_observations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_observations ALTER COLUMN id SET DEFAULT nextval('public.file_catalog_observations_id_seq'::regclass);


--
-- Name: file_catalog_scans id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_scans ALTER COLUMN id SET DEFAULT nextval('public.file_catalog_scans_id_seq'::regclass);


--
-- Name: greeting_history id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history ALTER COLUMN id SET DEFAULT nextval('public.greeting_history_id_seq'::regclass);


--
-- Name: jobs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs ALTER COLUMN id SET DEFAULT nextval('public.jobs_id_seq'::regclass);


--
-- Name: knowledge_documents id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents ALTER COLUMN id SET DEFAULT nextval('public.knowledge_documents_id_seq'::regclass);


--
-- Name: knowledge_snippets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_snippets ALTER COLUMN id SET DEFAULT nextval('public.knowledge_snippets_id_seq'::regclass);


--
-- Name: legacy_task_ids id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.legacy_task_ids ALTER COLUMN id SET DEFAULT nextval('public.legacy_task_ids_id_seq'::regclass);


--
-- Name: llm_attempts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_attempts ALTER COLUMN id SET DEFAULT nextval('public.llm_attempts_id_seq'::regclass);


--
-- Name: llm_budget_days id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_days ALTER COLUMN id SET DEFAULT nextval('public.llm_budget_days_id_seq'::regclass);


--
-- Name: llm_budget_reservations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_reservations ALTER COLUMN id SET DEFAULT nextval('public.llm_budget_reservations_id_seq'::regclass);


--
-- Name: llm_catalogs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_catalogs ALTER COLUMN id SET DEFAULT nextval('public.llm_catalogs_id_seq'::regclass);


--
-- Name: llm_dispatch_leases id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_leases ALTER COLUMN id SET DEFAULT nextval('public.llm_dispatch_leases_id_seq'::regclass);


--
-- Name: llm_dispatch_receipts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_receipts ALTER COLUMN id SET DEFAULT nextval('public.llm_dispatch_receipts_id_seq'::regclass);


--
-- Name: llm_dispatch_reservation_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_events ALTER COLUMN id SET DEFAULT nextval('public.llm_dispatch_reservation_events_id_seq'::regclass);


--
-- Name: llm_dispatch_reservation_states id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_states ALTER COLUMN id SET DEFAULT nextval('public.llm_dispatch_reservation_states_id_seq'::regclass);


--
-- Name: llm_models id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_models ALTER COLUMN id SET DEFAULT nextval('public.llm_models_id_seq'::regclass);


--
-- Name: llm_outcome_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_outcome_events ALTER COLUMN id SET DEFAULT nextval('public.llm_outcome_events_id_seq'::regclass);


--
-- Name: llm_providers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_providers ALTER COLUMN id SET DEFAULT nextval('public.llm_providers_id_seq'::regclass);


--
-- Name: llm_rate_buckets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_rate_buckets ALTER COLUMN id SET DEFAULT nextval('public.llm_rate_buckets_id_seq'::regclass);


--
-- Name: llm_token_allowance_cycles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_cycles ALTER COLUMN id SET DEFAULT nextval('public.llm_token_allowance_cycles_id_seq'::regclass);


--
-- Name: llm_token_allowance_reservations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations ALTER COLUMN id SET DEFAULT nextval('public.llm_token_allowance_reservations_id_seq'::regclass);


--
-- Name: local_connector_pairings id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_pairings ALTER COLUMN id SET DEFAULT nextval('public.local_connector_pairings_id_seq'::regclass);


--
-- Name: local_connector_requests id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_requests ALTER COLUMN id SET DEFAULT nextval('public.local_connector_requests_id_seq'::regclass);


--
-- Name: local_connectors id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connectors ALTER COLUMN id SET DEFAULT nextval('public.local_connectors_id_seq'::regclass);


--
-- Name: login_attempts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.login_attempts ALTER COLUMN id SET DEFAULT nextval('public.login_attempts_id_seq'::regclass);


--
-- Name: message_threads id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads ALTER COLUMN id SET DEFAULT nextval('public.message_threads_id_seq'::regclass);


--
-- Name: model_types id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.model_types ALTER COLUMN id SET DEFAULT nextval('public.model_types_id_seq'::regclass);


--
-- Name: morning_brief_occurrences id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_occurrences ALTER COLUMN id SET DEFAULT nextval('public.morning_brief_occurrences_id_seq'::regclass);


--
-- Name: morning_brief_settings id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_settings ALTER COLUMN id SET DEFAULT nextval('public.morning_brief_settings_id_seq'::regclass);


--
-- Name: notification_deliveries id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries ALTER COLUMN id SET DEFAULT nextval('public.notification_deliveries_id_seq'::regclass);


--
-- Name: notification_receipts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_receipts ALTER COLUMN id SET DEFAULT nextval('public.notification_receipts_id_seq'::regclass);


--
-- Name: notifications id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notifications ALTER COLUMN id SET DEFAULT nextval('public.notifications_id_seq'::regclass);


--
-- Name: onec_query_history id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.onec_query_history ALTER COLUMN id SET DEFAULT nextval('public.onec_query_history_id_seq'::regclass);


--
-- Name: outbox_messages id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages ALTER COLUMN id SET DEFAULT nextval('public.outbox_messages_id_seq'::regclass);


--
-- Name: outbox_targets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets ALTER COLUMN id SET DEFAULT nextval('public.outbox_targets_id_seq'::regclass);


--
-- Name: permissions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.permissions ALTER COLUMN id SET DEFAULT nextval('public.permissions_new_id_seq'::regclass);


--
-- Name: personal_billing_accounts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_accounts ALTER COLUMN id SET DEFAULT nextval('public.personal_billing_accounts_id_seq'::regclass);


--
-- Name: personal_billing_cutovers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_cutovers ALTER COLUMN id SET DEFAULT nextval('public.personal_billing_cutovers_id_seq'::regclass);


--
-- Name: personal_connector_authorizations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_connector_authorizations ALTER COLUMN id SET DEFAULT nextval('public.personal_connector_authorizations_id_seq'::regclass);


--
-- Name: personal_legacy_attribution_consents id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents ALTER COLUMN id SET DEFAULT nextval('public.personal_legacy_attribution_consents_id_seq'::regclass);


--
-- Name: personal_legacy_attributions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions ALTER COLUMN id SET DEFAULT nextval('public.personal_legacy_attributions_id_seq'::regclass);


--
-- Name: personal_llm_billing_incidents id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_billing_incidents_id_seq'::regclass);


--
-- Name: personal_llm_bound_policies id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_bound_policies ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_bound_policies_id_seq'::regclass);


--
-- Name: personal_llm_budget_days id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_budget_days ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_budget_days_id_seq'::regclass);


--
-- Name: personal_llm_dispatches id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_dispatches_id_seq'::regclass);


--
-- Name: personal_llm_ledger_entries id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_ledger_entries_id_seq'::regclass);


--
-- Name: personal_llm_reservation_states id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_reservation_states_id_seq'::regclass);


--
-- Name: personal_llm_reservations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservations ALTER COLUMN id SET DEFAULT nextval('public.personal_llm_reservations_id_seq'::regclass);


--
-- Name: plan_model_grants id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plan_model_grants ALTER COLUMN id SET DEFAULT nextval('public.plan_model_grants_id_seq'::regclass);


--
-- Name: planner_event_claims id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_claims ALTER COLUMN id SET DEFAULT nextval('public.planner_event_claims_id_seq'::regclass);


--
-- Name: planner_event_groups id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups ALTER COLUMN id SET DEFAULT nextval('public.planner_event_groups_id_seq'::regclass);


--
-- Name: planner_event_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs ALTER COLUMN id SET DEFAULT nextval('public.planner_event_runs_id_seq'::regclass);


--
-- Name: planner_reminders id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders ALTER COLUMN id SET DEFAULT nextval('public.planner_reminders_id_seq'::regclass);


--
-- Name: planner_tasks id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks ALTER COLUMN id SET DEFAULT nextval('public.planner_tasks_id_seq'::regclass);


--
-- Name: platforms id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platforms ALTER COLUMN id SET DEFAULT nextval('public.platforms_id_seq'::regclass);


--
-- Name: roles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.roles ALTER COLUMN id SET DEFAULT nextval('public.roles_id_seq'::regclass);


--
-- Name: scenario_templates id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scenario_templates ALTER COLUMN id SET DEFAULT nextval('public.scenario_templates_id_seq'::regclass);


--
-- Name: service_plan_backfill_resolutions tenant_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_plan_backfill_resolutions ALTER COLUMN tenant_id SET DEFAULT nextval('public.service_plan_backfill_resolutions_tenant_id_seq'::regclass);


--
-- Name: social_sources id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources ALTER COLUMN id SET DEFAULT nextval('public.sources_id_seq'::regclass);


--
-- Name: source_objects id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_objects ALTER COLUMN id SET DEFAULT nextval('public.source_objects_id_seq'::regclass);


--
-- Name: task_backfill_records id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_records ALTER COLUMN id SET DEFAULT nextval('public.task_backfill_records_id_seq'::regclass);


--
-- Name: task_backfill_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_runs ALTER COLUMN id SET DEFAULT nextval('public.task_backfill_runs_id_seq'::regclass);


--
-- Name: task_billing_payers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_billing_payers ALTER COLUMN id SET DEFAULT nextval('public.task_billing_payers_id_seq'::regclass);


--
-- Name: task_chat_bindings id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings ALTER COLUMN id SET DEFAULT nextval('public.task_chat_bindings_id_seq'::regclass);


--
-- Name: task_decisions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decisions ALTER COLUMN id SET DEFAULT nextval('public.task_decisions_id_seq'::regclass);


--
-- Name: task_effect_receipts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_effect_receipts ALTER COLUMN id SET DEFAULT nextval('public.task_effect_receipts_id_seq'::regclass);


--
-- Name: task_runs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs ALTER COLUMN id SET DEFAULT nextval('public.task_runs_id_seq'::regclass);


--
-- Name: task_source_links id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_source_links ALTER COLUMN id SET DEFAULT nextval('public.task_source_links_id_seq'::regclass);


--
-- Name: task_triggers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers ALTER COLUMN id SET DEFAULT nextval('public.task_triggers_id_seq'::regclass);


--
-- Name: tasks id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks ALTER COLUMN id SET DEFAULT nextval('public.tasks_id_seq'::regclass);


--
-- Name: tenant_channels id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_channels ALTER COLUMN id SET DEFAULT nextval('public.tenant_channels_id_seq'::regclass);


--
-- Name: tenant_invites id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_invites ALTER COLUMN id SET DEFAULT nextval('public.tenant_invites_id_seq'::regclass);


--
-- Name: tenant_users id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_users ALTER COLUMN id SET DEFAULT nextval('public.tenant_users_id_seq'::regclass);


--
-- Name: tenants id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants ALTER COLUMN id SET DEFAULT nextval('public.tenants_id_seq'::regclass);


--
-- Name: trusted_outbound_host_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trusted_outbound_host_events ALTER COLUMN id SET DEFAULT nextval('public.trusted_outbound_host_events_id_seq'::regclass);


--
-- Name: trusted_outbound_hosts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trusted_outbound_hosts ALTER COLUMN id SET DEFAULT nextval('public.trusted_outbound_hosts_id_seq'::regclass);


--
-- Name: unified_messages id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages ALTER COLUMN id SET DEFAULT nextval('public.unified_messages_id_seq'::regclass);


--
-- Name: user_credentials id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials ALTER COLUMN id SET DEFAULT nextval('public.user_credentials_id_seq'::regclass);


--
-- Name: users id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users ALTER COLUMN id SET DEFAULT nextval('public.users_id_seq'::regclass);


--
-- Name: workspace_authorization_grants id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_authorization_grants ALTER COLUMN id SET DEFAULT nextval('public.workspace_authorization_grants_id_seq'::regclass);


--
-- Name: workspace_connections id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connections ALTER COLUMN id SET DEFAULT nextval('public.workspace_connections_id_seq'::regclass);


--
-- Name: workspace_offboarding_events id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_offboarding_events ALTER COLUMN id SET DEFAULT nextval('public.workspace_offboarding_events_id_seq'::regclass);


--
-- Name: workspace_outbound_hosts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_outbound_hosts ALTER COLUMN id SET DEFAULT nextval('public.workspace_outbound_hosts_id_seq'::regclass);


--
-- Name: workspace_roles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_roles ALTER COLUMN id SET DEFAULT nextval('public.workspace_roles_id_seq'::regclass);


--
-- Name: action_audit_events action_audit_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.action_audit_events
    ADD CONSTRAINT action_audit_events_pkey PRIMARY KEY (id);


--
-- Name: agent_feedback agent_feedback_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_feedback
    ADD CONSTRAINT agent_feedback_pkey PRIMARY KEY (id);


--
-- Name: agent_memory agent_memory_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory
    ADD CONSTRAINT agent_memory_pkey PRIMARY KEY (id);


--
-- Name: agent_messages agent_messages_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT agent_messages_pkey PRIMARY KEY (id);


--
-- Name: agent_sessions agent_sessions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT agent_sessions_pkey PRIMARY KEY (id);


--
-- Name: ai_analytics ai_analytics_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ai_analytics
    ADD CONSTRAINT ai_analytics_pkey PRIMARY KEY (id);


--
-- Name: alembic_version alembic_version_pkc; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alembic_version
    ADD CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num);


--
-- Name: analyzed_content_receipts analyzed_content_receipts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts
    ADD CONSTRAINT analyzed_content_receipts_pkey PRIMARY KEY (id);


--
-- Name: bot_actions bot_actions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT bot_actions_pkey PRIMARY KEY (id);


--
-- Name: agent_scenarios bot_scenarios_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_scenarios
    ADD CONSTRAINT bot_scenarios_pkey PRIMARY KEY (id);


--
-- Name: business_command_targets business_command_targets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_command_targets
    ADD CONSTRAINT business_command_targets_pkey PRIMARY KEY (id);


--
-- Name: business_commands business_commands_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands
    ADD CONSTRAINT business_commands_pkey PRIMARY KEY (id);


--
-- Name: calendar_choices calendar_choices_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices
    ADD CONSTRAINT calendar_choices_pkey PRIMARY KEY (id);


--
-- Name: calendar_events calendar_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT calendar_events_pkey PRIMARY KEY (id);


--
-- Name: case_comparison_revisions case_comparison_revisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.case_comparison_revisions
    ADD CONSTRAINT case_comparison_revisions_pkey PRIMARY KEY (id);


--
-- Name: collected_items collected_items_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collected_items
    ADD CONSTRAINT collected_items_pkey PRIMARY KEY (id);


--
-- Name: collection_candidates collection_candidates_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_candidates
    ADD CONSTRAINT collection_candidates_pkey PRIMARY KEY (id);


--
-- Name: collection_lane_runs collection_lane_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_lane_runs
    ADD CONSTRAINT collection_lane_runs_pkey PRIMARY KEY (id);


--
-- Name: collection_seen collection_seen_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_seen
    ADD CONSTRAINT collection_seen_pkey PRIMARY KEY (id);


--
-- Name: contact_channel_stats contact_channel_stats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_channel_stats
    ADD CONSTRAINT contact_channel_stats_pkey PRIMARY KEY (id);


--
-- Name: contact_consents contact_consents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_consents
    ADD CONSTRAINT contact_consents_pkey PRIMARY KEY (id);


--
-- Name: contact_identities contact_identities_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_identities
    ADD CONSTRAINT contact_identities_pkey PRIMARY KEY (id);


--
-- Name: contact_merge_journal contact_merge_journal_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_merge_journal
    ADD CONSTRAINT contact_merge_journal_pkey PRIMARY KEY (id);


--
-- Name: contacts contacts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contacts
    ADD CONSTRAINT contacts_pkey PRIMARY KEY (id);


--
-- Name: crm_entities crm_entities_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities
    ADD CONSTRAINT crm_entities_pkey PRIMARY KEY (id);


--
-- Name: digest_runs digest_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_runs
    ADD CONSTRAINT digest_runs_pkey PRIMARY KEY (id);


--
-- Name: digest_subscription_batches digest_subscription_batches_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_batches
    ADD CONSTRAINT digest_subscription_batches_pkey PRIMARY KEY (id);


--
-- Name: digest_subscription_occurrences digest_subscription_occurrences_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_occurrences
    ADD CONSTRAINT digest_subscription_occurrences_pkey PRIMARY KEY (job_id);


--
-- Name: digest_subscriptions digest_subscriptions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT digest_subscriptions_pkey PRIMARY KEY (id);


--
-- Name: document_approvals document_approvals_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT document_approvals_pkey PRIMARY KEY (id);


--
-- Name: document_revisions document_revisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT document_revisions_pkey PRIMARY KEY (id);


--
-- Name: document_templates document_templates_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_templates
    ADD CONSTRAINT document_templates_pkey PRIMARY KEY (id);


--
-- Name: entitlement_usage entitlement_usage_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entitlement_usage
    ADD CONSTRAINT entitlement_usage_pkey PRIMARY KEY (id);


--
-- Name: file_catalog_objects file_catalog_objects_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_objects
    ADD CONSTRAINT file_catalog_objects_pkey PRIMARY KEY (id);


--
-- Name: file_catalog_observations file_catalog_observations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_observations
    ADD CONSTRAINT file_catalog_observations_pkey PRIMARY KEY (id);


--
-- Name: file_catalog_scans file_catalog_scans_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_scans
    ADD CONSTRAINT file_catalog_scans_pkey PRIMARY KEY (id);


--
-- Name: file_insight_attempts file_insight_attempts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_attempts
    ADD CONSTRAINT file_insight_attempts_pkey PRIMARY KEY (id);


--
-- Name: file_insight_mounts file_insight_mounts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_mounts
    ADD CONSTRAINT file_insight_mounts_pkey PRIMARY KEY (connection_id);


--
-- Name: file_insight_object_states file_insight_object_states_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_object_states
    ADD CONSTRAINT file_insight_object_states_pkey PRIMARY KEY (object_id);


--
-- Name: file_private_insights file_private_insights_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT file_private_insights_pkey PRIMARY KEY (id);


--
-- Name: greeting_history greeting_history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history
    ADD CONSTRAINT greeting_history_pkey PRIMARY KEY (id);


--
-- Name: jobs jobs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (id);


--
-- Name: knowledge_documents knowledge_documents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT knowledge_documents_pkey PRIMARY KEY (id);


--
-- Name: knowledge_snippets knowledge_snippets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_snippets
    ADD CONSTRAINT knowledge_snippets_pkey PRIMARY KEY (id);


--
-- Name: legacy_task_ids legacy_task_ids_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.legacy_task_ids
    ADD CONSTRAINT legacy_task_ids_pkey PRIMARY KEY (id);


--
-- Name: llm_attempts llm_attempts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_attempts
    ADD CONSTRAINT llm_attempts_pkey PRIMARY KEY (id);


--
-- Name: llm_budget_days llm_budget_days_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_days
    ADD CONSTRAINT llm_budget_days_pkey PRIMARY KEY (id);


--
-- Name: llm_budget_reservations llm_budget_reservations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_reservations
    ADD CONSTRAINT llm_budget_reservations_pkey PRIMARY KEY (id);


--
-- Name: llm_catalogs llm_catalogs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_catalogs
    ADD CONSTRAINT llm_catalogs_pkey PRIMARY KEY (id);


--
-- Name: llm_dispatch_leases llm_dispatch_leases_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_leases
    ADD CONSTRAINT llm_dispatch_leases_pkey PRIMARY KEY (id);


--
-- Name: llm_dispatch_receipts llm_dispatch_receipts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_receipts
    ADD CONSTRAINT llm_dispatch_receipts_pkey PRIMARY KEY (id);


--
-- Name: llm_dispatch_reservation_events llm_dispatch_reservation_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_events
    ADD CONSTRAINT llm_dispatch_reservation_events_pkey PRIMARY KEY (id);


--
-- Name: llm_dispatch_reservation_states llm_dispatch_reservation_states_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_states
    ADD CONSTRAINT llm_dispatch_reservation_states_pkey PRIMARY KEY (id);


--
-- Name: llm_models llm_models_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_models
    ADD CONSTRAINT llm_models_pkey PRIMARY KEY (id);


--
-- Name: llm_outcome_events llm_outcome_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_outcome_events
    ADD CONSTRAINT llm_outcome_events_pkey PRIMARY KEY (id);


--
-- Name: llm_providers llm_providers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_providers
    ADD CONSTRAINT llm_providers_pkey PRIMARY KEY (id);


--
-- Name: llm_rate_buckets llm_rate_buckets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_rate_buckets
    ADD CONSTRAINT llm_rate_buckets_pkey PRIMARY KEY (id);


--
-- Name: llm_token_allowance_cycles llm_token_allowance_cycles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_cycles
    ADD CONSTRAINT llm_token_allowance_cycles_pkey PRIMARY KEY (id);


--
-- Name: llm_token_allowance_reservations llm_token_allowance_reservations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT llm_token_allowance_reservations_pkey PRIMARY KEY (id);


--
-- Name: local_connector_pairings local_connector_pairings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_pairings
    ADD CONSTRAINT local_connector_pairings_pkey PRIMARY KEY (id);


--
-- Name: local_connector_requests local_connector_requests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_requests
    ADD CONSTRAINT local_connector_requests_pkey PRIMARY KEY (id);


--
-- Name: local_connectors local_connectors_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connectors
    ADD CONSTRAINT local_connectors_pkey PRIMARY KEY (id);


--
-- Name: login_attempts login_attempts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.login_attempts
    ADD CONSTRAINT login_attempts_pkey PRIMARY KEY (id);


--
-- Name: maintenance_consents maintenance_consents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_consents
    ADD CONSTRAINT maintenance_consents_pkey PRIMARY KEY (id);


--
-- Name: maintenance_schedules maintenance_schedules_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_schedules
    ADD CONSTRAINT maintenance_schedules_pkey PRIMARY KEY (id);


--
-- Name: message_threads message_threads_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads
    ADD CONSTRAINT message_threads_pkey PRIMARY KEY (id);


--
-- Name: model_types model_types_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.model_types
    ADD CONSTRAINT model_types_pkey PRIMARY KEY (id);


--
-- Name: morning_brief_occurrences morning_brief_occurrences_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_occurrences
    ADD CONSTRAINT morning_brief_occurrences_pkey PRIMARY KEY (id);


--
-- Name: morning_brief_settings morning_brief_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_settings
    ADD CONSTRAINT morning_brief_settings_pkey PRIMARY KEY (id);


--
-- Name: morning_brief_writers morning_brief_writers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_writers
    ADD CONSTRAINT morning_brief_writers_pkey PRIMARY KEY (tenant_id, user_id);


--
-- Name: notification_deliveries notification_deliveries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_pkey PRIMARY KEY (id);


--
-- Name: notification_preferences notification_preferences_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_preferences
    ADD CONSTRAINT notification_preferences_pkey PRIMARY KEY (user_id);


--
-- Name: notification_receipts notification_receipts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_receipts
    ADD CONSTRAINT notification_receipts_pkey PRIMARY KEY (id);


--
-- Name: notifications notifications_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT notifications_pkey PRIMARY KEY (id);


--
-- Name: onec_query_history onec_query_history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.onec_query_history
    ADD CONSTRAINT onec_query_history_pkey PRIMARY KEY (id);


--
-- Name: outbox_attachment_refs outbox_attachment_refs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_attachment_refs
    ADD CONSTRAINT outbox_attachment_refs_pkey PRIMARY KEY (id);


--
-- Name: outbox_messages outbox_messages_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT outbox_messages_pkey PRIMARY KEY (id);


--
-- Name: outbox_reply_evidence outbox_reply_evidence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_reply_evidence
    ADD CONSTRAINT outbox_reply_evidence_pkey PRIMARY KEY (id);


--
-- Name: outbox_targets outbox_targets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT outbox_targets_pkey PRIMARY KEY (id);


--
-- Name: permissions permissions_new_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.permissions
    ADD CONSTRAINT permissions_new_pkey PRIMARY KEY (id);


--
-- Name: personal_billing_accounts personal_billing_accounts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_accounts
    ADD CONSTRAINT personal_billing_accounts_pkey PRIMARY KEY (id);


--
-- Name: personal_billing_cutovers personal_billing_cutovers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_cutovers
    ADD CONSTRAINT personal_billing_cutovers_pkey PRIMARY KEY (id);


--
-- Name: personal_connector_authorizations personal_connector_authorizations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_connector_authorizations
    ADD CONSTRAINT personal_connector_authorizations_pkey PRIMARY KEY (id);


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT personal_legacy_attribution_consents_pkey PRIMARY KEY (id);


--
-- Name: personal_legacy_attributions personal_legacy_attributions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents
    ADD CONSTRAINT personal_llm_billing_incidents_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_bound_policies
    ADD CONSTRAINT personal_llm_bound_policies_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_budget_days personal_llm_budget_days_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_budget_days
    ADD CONSTRAINT personal_llm_budget_days_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_dispatches personal_llm_dispatches_dispatch_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches
    ADD CONSTRAINT personal_llm_dispatches_dispatch_id_key UNIQUE (dispatch_id);


--
-- Name: personal_llm_dispatches personal_llm_dispatches_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches
    ADD CONSTRAINT personal_llm_dispatches_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_ledger_entries personal_llm_ledger_entries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries
    ADD CONSTRAINT personal_llm_ledger_entries_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_reservation_states personal_llm_reservation_states_dispatch_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states
    ADD CONSTRAINT personal_llm_reservation_states_dispatch_id_key UNIQUE (dispatch_id);


--
-- Name: personal_llm_reservation_states personal_llm_reservation_states_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states
    ADD CONSTRAINT personal_llm_reservation_states_pkey PRIMARY KEY (id);


--
-- Name: personal_llm_reservations personal_llm_reservations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservations
    ADD CONSTRAINT personal_llm_reservations_pkey PRIMARY KEY (id);


--
-- Name: plan_model_grants plan_model_grants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plan_model_grants
    ADD CONSTRAINT plan_model_grants_pkey PRIMARY KEY (id);


--
-- Name: planner_event_claims planner_event_claims_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_claims
    ADD CONSTRAINT planner_event_claims_pkey PRIMARY KEY (id);


--
-- Name: planner_event_groups planner_event_groups_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT planner_event_groups_pkey PRIMARY KEY (id);


--
-- Name: planner_event_runs planner_event_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT planner_event_runs_pkey PRIMARY KEY (id);


--
-- Name: planner_event_settings planner_event_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_settings
    ADD CONSTRAINT planner_event_settings_pkey PRIMARY KEY (tenant_id);


--
-- Name: planner_reminders planner_reminders_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders
    ADD CONSTRAINT planner_reminders_pkey PRIMARY KEY (id);


--
-- Name: planner_tasks planner_tasks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_pkey PRIMARY KEY (id);


--
-- Name: platforms platforms_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platforms
    ADD CONSTRAINT platforms_name_key UNIQUE (name);


--
-- Name: platforms platforms_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platforms
    ADD CONSTRAINT platforms_pkey PRIMARY KEY (id);


--
-- Name: provider_rate_budgets provider_rate_budgets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.provider_rate_budgets
    ADD CONSTRAINT provider_rate_budgets_pkey PRIMARY KEY (tenant_id, provider, account_key);


--
-- Name: role_permission role_permission_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.role_permission
    ADD CONSTRAINT role_permission_pkey PRIMARY KEY (role_id, permission_id);


--
-- Name: roles roles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.roles
    ADD CONSTRAINT roles_pkey PRIMARY KEY (id);


--
-- Name: scenario_templates scenario_templates_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scenario_templates
    ADD CONSTRAINT scenario_templates_pkey PRIMARY KEY (id);


--
-- Name: service_plan_backfill_resolutions service_plan_backfill_resolutions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_plan_backfill_resolutions
    ADD CONSTRAINT service_plan_backfill_resolutions_pkey PRIMARY KEY (tenant_id);


--
-- Name: service_plan_policies service_plan_policies_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_plan_policies
    ADD CONSTRAINT service_plan_policies_pkey PRIMARY KEY (plan_code, policy_version);


--
-- Name: source_objects source_objects_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_objects
    ADD CONSTRAINT source_objects_pkey PRIMARY KEY (id);


--
-- Name: social_sources sources_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT sources_pkey PRIMARY KEY (id);


--
-- Name: task_backfill_records task_backfill_records_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_records
    ADD CONSTRAINT task_backfill_records_pkey PRIMARY KEY (id);


--
-- Name: task_backfill_runs task_backfill_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_runs
    ADD CONSTRAINT task_backfill_runs_pkey PRIMARY KEY (id);


--
-- Name: task_billing_payers task_billing_payers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_billing_payers
    ADD CONSTRAINT task_billing_payers_pkey PRIMARY KEY (id);


--
-- Name: task_bindings task_bindings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_bindings
    ADD CONSTRAINT task_bindings_pkey PRIMARY KEY (tenant_id, task_id, revision, name);


--
-- Name: task_chat_bindings task_chat_bindings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT task_chat_bindings_pkey PRIMARY KEY (id);


--
-- Name: task_decision_links task_decision_links_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decision_links
    ADD CONSTRAINT task_decision_links_pkey PRIMARY KEY (tenant_id, task_id, source, source_id);


--
-- Name: task_decisions task_decisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decisions
    ADD CONSTRAINT task_decisions_pkey PRIMARY KEY (id);


--
-- Name: task_effect_receipts task_effect_receipts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_effect_receipts
    ADD CONSTRAINT task_effect_receipts_pkey PRIMARY KEY (id);


--
-- Name: task_links task_links_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_links
    ADD CONSTRAINT task_links_pkey PRIMARY KEY (tenant_id, from_task_id, relation, to_task_id);


--
-- Name: task_notes task_notes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_notes
    ADD CONSTRAINT task_notes_pkey PRIMARY KEY (id);


--
-- Name: task_participants task_participants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_participants
    ADD CONSTRAINT task_participants_pkey PRIMARY KEY (tenant_id, task_id, user_id, role);


--
-- Name: task_plan_revisions task_plan_revisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_plan_revisions
    ADD CONSTRAINT task_plan_revisions_pkey PRIMARY KEY (tenant_id, task_id, revision);


--
-- Name: task_runs task_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_pkey PRIMARY KEY (id);


--
-- Name: task_source_links task_source_links_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_source_links
    ADD CONSTRAINT task_source_links_pkey PRIMARY KEY (id);


--
-- Name: task_triggers task_triggers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers
    ADD CONSTRAINT task_triggers_pkey PRIMARY KEY (id);


--
-- Name: tasks tasks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_pkey PRIMARY KEY (id);


--
-- Name: telegram_login_attempts telegram_login_attempts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT telegram_login_attempts_pkey PRIMARY KEY (id);


--
-- Name: telegram_login_request_keys telegram_login_request_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_request_keys
    ADD CONSTRAINT telegram_login_request_keys_pkey PRIMARY KEY (owner_user_id, request_key);


--
-- Name: tenant_channels tenant_channels_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_channels
    ADD CONSTRAINT tenant_channels_pkey PRIMARY KEY (id);


--
-- Name: tenant_invites tenant_invites_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_invites
    ADD CONSTRAINT tenant_invites_pkey PRIMARY KEY (id);


--
-- Name: tenant_users tenant_users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_users
    ADD CONSTRAINT tenant_users_pkey PRIMARY KEY (id);


--
-- Name: tenants tenants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT tenants_pkey PRIMARY KEY (id);


--
-- Name: thread_triage_decisions thread_triage_decisions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.thread_triage_decisions
    ADD CONSTRAINT thread_triage_decisions_pkey PRIMARY KEY (id);


--
-- Name: today_result_reads today_result_reads_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.today_result_reads
    ADD CONSTRAINT today_result_reads_pkey PRIMARY KEY (tenant_id, user_id, run_id);


--
-- Name: today_task_dispositions today_task_dispositions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.today_task_dispositions
    ADD CONSTRAINT today_task_dispositions_pkey PRIMARY KEY (tenant_id, user_id, task_id);


--
-- Name: trusted_outbound_host_events trusted_outbound_host_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trusted_outbound_host_events
    ADD CONSTRAINT trusted_outbound_host_events_pkey PRIMARY KEY (id);


--
-- Name: trusted_outbound_hosts trusted_outbound_hosts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trusted_outbound_hosts
    ADD CONSTRAINT trusted_outbound_hosts_pkey PRIMARY KEY (id);


--
-- Name: unified_messages unified_messages_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT unified_messages_pkey PRIMARY KEY (id);


--
-- Name: action_audit_events uq_action_audit_events_event_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.action_audit_events
    ADD CONSTRAINT uq_action_audit_events_event_id UNIQUE (event_id);


--
-- Name: agent_sessions uq_agent_session_tenant_channel_chat; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT uq_agent_session_tenant_channel_chat UNIQUE (tenant_id, channel, chat_id);


--
-- Name: agent_sessions uq_agent_session_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT uq_agent_session_tenant_id UNIQUE (tenant_id, id);


--
-- Name: ai_analytics uq_analytics_source_date_period_context; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ai_analytics
    ADD CONSTRAINT uq_analytics_source_date_period_context UNIQUE (source_id, analysis_date, period_type, analysis_fingerprint);


--
-- Name: analyzed_content_receipts uq_analyzed_content_receipt_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts
    ADD CONSTRAINT uq_analyzed_content_receipt_identity UNIQUE (tenant_id, source_id, content_hash, analysis_fingerprint);


--
-- Name: document_approvals uq_approval_request; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT uq_approval_request UNIQUE (tenant_id, requester_user_id, request_idempotency_key);


--
-- Name: bot_actions uq_bot_actions_tenant_idempotency; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT uq_bot_actions_tenant_idempotency UNIQUE (tenant_id, idempotency_key);


--
-- Name: morning_brief_occurrences uq_brief_occurrence_job; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_occurrences
    ADD CONSTRAINT uq_brief_occurrence_job UNIQUE (job_id);


--
-- Name: morning_brief_occurrences uq_brief_occurrence_local_date; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_occurrences
    ADD CONSTRAINT uq_brief_occurrence_local_date UNIQUE (tenant_id, user_id, local_date);


--
-- Name: morning_brief_settings uq_brief_settings_recipient; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_settings
    ADD CONSTRAINT uq_brief_settings_recipient UNIQUE (tenant_id, user_id);


--
-- Name: morning_brief_settings uq_brief_settings_scope; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_settings
    ADD CONSTRAINT uq_brief_settings_scope UNIQUE (tenant_id, id, user_id);


--
-- Name: morning_brief_writers uq_brief_writer_alias; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_writers
    ADD CONSTRAINT uq_brief_writer_alias UNIQUE (tenant_id, alias_id);


--
-- Name: morning_brief_writers uq_brief_writer_settings; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_writers
    ADD CONSTRAINT uq_brief_writer_settings UNIQUE (tenant_id, settings_id);


--
-- Name: business_command_targets uq_business_command_target_idempotency; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_command_targets
    ADD CONSTRAINT uq_business_command_target_idempotency UNIQUE (tenant_id, target_idempotency_key);


--
-- Name: business_command_targets uq_business_command_target_ref; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_command_targets
    ADD CONSTRAINT uq_business_command_target_ref UNIQUE (tenant_id, command_id, target_ref);


--
-- Name: business_commands uq_business_commands_idempotency; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands
    ADD CONSTRAINT uq_business_commands_idempotency UNIQUE (tenant_id, actor_user_id, capability, idempotency_key);


--
-- Name: business_commands uq_business_commands_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands
    ADD CONSTRAINT uq_business_commands_tenant_id UNIQUE (tenant_id, id);


--
-- Name: calendar_choices uq_calendar_choice_owner; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices
    ADD CONSTRAINT uq_calendar_choice_owner UNIQUE (tenant_id, owner_user_id);


--
-- Name: calendar_events uq_calendar_event_source; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT uq_calendar_event_source UNIQUE (source_object_id);


--
-- Name: calendar_events uq_calendar_event_task; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT uq_calendar_event_task UNIQUE (tenant_id, task_id);


--
-- Name: calendar_events uq_calendar_event_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT uq_calendar_event_tenant UNIQUE (tenant_id, id);


--
-- Name: case_comparison_revisions uq_case_comparison_snapshot; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.case_comparison_revisions
    ADD CONSTRAINT uq_case_comparison_snapshot UNIQUE (tenant_id, case_evidence_id, snapshot_hash);


--
-- Name: collection_candidates uq_collection_candidates_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_candidates
    ADD CONSTRAINT uq_collection_candidates_identity UNIQUE (tenant_id, platform, kind, external_id);


--
-- Name: collection_seen uq_collection_seen_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_seen
    ADD CONSTRAINT uq_collection_seen_identity UNIQUE (tenant_id, source_id, content_type, external_id);


--
-- Name: contact_channel_stats uq_contact_channel_stats_contact_channel; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_channel_stats
    ADD CONSTRAINT uq_contact_channel_stats_contact_channel UNIQUE (tenant_id, contact_id, channel);


--
-- Name: contact_channel_stats uq_contact_channel_stats_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_channel_stats
    ADD CONSTRAINT uq_contact_channel_stats_tenant_id UNIQUE (tenant_id, id);


--
-- Name: contact_identities uq_contact_identity_connection; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_identities
    ADD CONSTRAINT uq_contact_identity_connection UNIQUE (tenant_id, kind, blind_index, connection_id);


--
-- Name: contacts uq_contacts_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contacts
    ADD CONSTRAINT uq_contacts_tenant_id UNIQUE (tenant_id, id);


--
-- Name: crm_entities uq_crm_entities_connection_external; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities
    ADD CONSTRAINT uq_crm_entities_connection_external UNIQUE (tenant_id, connection_id, entity_kind, external_id);


--
-- Name: crm_entities uq_crm_entities_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities
    ADD CONSTRAINT uq_crm_entities_tenant_id UNIQUE (tenant_id, id);


--
-- Name: digest_runs uq_digest_agent_task_period; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_runs
    ADD CONSTRAINT uq_digest_agent_task_period UNIQUE (agent_task_id, period_start, period_end);


--
-- Name: digest_subscription_occurrences uq_digest_subscription_occurrence; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_occurrences
    ADD CONSTRAINT uq_digest_subscription_occurrence UNIQUE (tenant_id, subscription_id, due_at);


--
-- Name: digest_subscriptions uq_digest_subscription_schedule; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT uq_digest_subscription_schedule UNIQUE (schedule_id);


--
-- Name: digest_subscriptions uq_digest_subscription_scope; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT uq_digest_subscription_scope UNIQUE (tenant_id, id);


--
-- Name: digest_subscriptions uq_digest_subscription_task; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT uq_digest_subscription_task UNIQUE (tenant_id, task_id);


--
-- Name: digest_subscription_batches uq_digest_subscription_window; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_batches
    ADD CONSTRAINT uq_digest_subscription_window UNIQUE (subscription_id, period_start, period_end);


--
-- Name: document_revisions uq_document_revision_document_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT uq_document_revision_document_identity UNIQUE (tenant_id, document_id, id);


--
-- Name: document_revisions uq_document_revision_version; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT uq_document_revision_version UNIQUE (tenant_id, document_id, version);


--
-- Name: document_templates uq_document_template_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_templates
    ADD CONSTRAINT uq_document_template_name UNIQUE (tenant_id, name);


--
-- Name: entitlement_usage uq_entitlement_usage_job_capability; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entitlement_usage
    ADD CONSTRAINT uq_entitlement_usage_job_capability UNIQUE (tenant_id, job_id, capability);


--
-- Name: file_catalog_objects uq_file_catalog_object_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_objects
    ADD CONSTRAINT uq_file_catalog_object_tenant UNIQUE (tenant_id, id);


--
-- Name: file_catalog_observations uq_file_catalog_observation; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_observations
    ADD CONSTRAINT uq_file_catalog_observation UNIQUE (tenant_id, object_id, number);


--
-- Name: file_catalog_objects uq_file_catalog_path; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_objects
    ADD CONSTRAINT uq_file_catalog_path UNIQUE (tenant_id, connection_id, root_key, path_key);


--
-- Name: file_catalog_scans uq_file_catalog_scan_connection; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_scans
    ADD CONSTRAINT uq_file_catalog_scan_connection UNIQUE (tenant_id, connection_id);


--
-- Name: file_insight_mounts uq_file_insight_mount_scope; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_mounts
    ADD CONSTRAINT uq_file_insight_mount_scope UNIQUE (tenant_id, connection_id);


--
-- Name: file_private_insights uq_file_private_insight_attempt; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT uq_file_private_insight_attempt UNIQUE (attempt_id);


--
-- Name: greeting_history uq_greeting_history_contact_event_year; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history
    ADD CONSTRAINT uq_greeting_history_contact_event_year UNIQUE (tenant_id, contact_id, event_type, year);


--
-- Name: greeting_history uq_greeting_history_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history
    ADD CONSTRAINT uq_greeting_history_tenant_id UNIQUE (tenant_id, id);


--
-- Name: knowledge_documents uq_knowledge_document_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT uq_knowledge_document_tenant UNIQUE (tenant_id, id);


--
-- Name: knowledge_snippets uq_knowledge_snippet_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_snippets
    ADD CONSTRAINT uq_knowledge_snippet_tenant UNIQUE (tenant_id, id);


--
-- Name: legacy_task_ids uq_legacy_task_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.legacy_task_ids
    ADD CONSTRAINT uq_legacy_task_identity UNIQUE (tenant_id, legacy_namespace, legacy_id);


--
-- Name: llm_attempts uq_llm_attempts_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_attempts
    ADD CONSTRAINT uq_llm_attempts_key UNIQUE (attempt_key);


--
-- Name: llm_budget_days uq_llm_budget_days_payer_day; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_days
    ADD CONSTRAINT uq_llm_budget_days_payer_day UNIQUE (tenant_id, utc_day);


--
-- Name: llm_budget_reservations uq_llm_budget_reservations_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_reservations
    ADD CONSTRAINT uq_llm_budget_reservations_identity UNIQUE (dispatch_id);


--
-- Name: llm_dispatch_leases uq_llm_dispatch_leases_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_leases
    ADD CONSTRAINT uq_llm_dispatch_leases_identity UNIQUE (lease_id);


--
-- Name: llm_dispatch_receipts uq_llm_dispatch_receipts_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_receipts
    ADD CONSTRAINT uq_llm_dispatch_receipts_identity UNIQUE (dispatch_id);


--
-- Name: llm_dispatch_reservation_events uq_llm_dispatch_reservation_event_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_events
    ADD CONSTRAINT uq_llm_dispatch_reservation_event_key UNIQUE (dispatch_id, event_key);


--
-- Name: llm_dispatch_reservation_states uq_llm_dispatch_reservation_state_dispatch; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_states
    ADD CONSTRAINT uq_llm_dispatch_reservation_state_dispatch UNIQUE (dispatch_id);


--
-- Name: llm_models uq_llm_model_provider_model; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_models
    ADD CONSTRAINT uq_llm_model_provider_model UNIQUE (provider_id, model_id);


--
-- Name: llm_outcome_events uq_llm_outcome_events_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_outcome_events
    ADD CONSTRAINT uq_llm_outcome_events_identity UNIQUE (event_id);


--
-- Name: llm_providers uq_llm_provider_catalog_uid; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_providers
    ADD CONSTRAINT uq_llm_provider_catalog_uid UNIQUE (catalog_id, uid);


--
-- Name: llm_providers uq_llm_provider_id_catalog; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_providers
    ADD CONSTRAINT uq_llm_provider_id_catalog UNIQUE (id, catalog_id);


--
-- Name: llm_token_allowance_cycles uq_llm_token_allowance_cycle_holder; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_cycles
    ADD CONSTRAINT uq_llm_token_allowance_cycle_holder UNIQUE (id, plan_holder_user_id, allowance_pool);


--
-- Name: llm_token_allowance_cycles uq_llm_token_allowance_cycle_start; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_cycles
    ADD CONSTRAINT uq_llm_token_allowance_cycle_start UNIQUE (plan_holder_user_id, cycle_started_at, allowance_pool);


--
-- Name: llm_token_allowance_reservations uq_llm_token_allowance_reservations_dispatch; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT uq_llm_token_allowance_reservations_dispatch UNIQUE (dispatch_id);


--
-- Name: local_connectors uq_local_connector_certificate; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connectors
    ADD CONSTRAINT uq_local_connector_certificate UNIQUE (tenant_id, cert_serial);


--
-- Name: local_connector_pairings uq_local_connector_pairing_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_pairings
    ADD CONSTRAINT uq_local_connector_pairing_id UNIQUE (pairing_id);


--
-- Name: local_connector_requests uq_local_connector_request; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_requests
    ADD CONSTRAINT uq_local_connector_request UNIQUE (tenant_id, device_id, request_id);


--
-- Name: local_connectors uq_local_connector_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connectors
    ADD CONSTRAINT uq_local_connector_tenant UNIQUE (tenant_id, id);


--
-- Name: login_attempts uq_login_attempts_scope_identifier; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.login_attempts
    ADD CONSTRAINT uq_login_attempts_scope_identifier UNIQUE (scope, identifier);


--
-- Name: maintenance_schedules uq_maintenance_legacy; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_schedules
    ADD CONSTRAINT uq_maintenance_legacy UNIQUE (legacy_id);


--
-- Name: maintenance_schedules uq_maintenance_workspace_name; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_schedules
    ADD CONSTRAINT uq_maintenance_workspace_name UNIQUE (tenant_id, name);


--
-- Name: message_threads uq_message_threads_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads
    ADD CONSTRAINT uq_message_threads_key UNIQUE (tenant_id, connection_id, channel, thread_key);


--
-- Name: message_threads uq_message_threads_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads
    ADD CONSTRAINT uq_message_threads_tenant_id UNIQUE (tenant_id, id);


--
-- Name: model_types uq_model_types_resource_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.model_types
    ADD CONSTRAINT uq_model_types_resource_key UNIQUE (resource_key);


--
-- Name: notification_deliveries uq_notification_delivery; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT uq_notification_delivery UNIQUE (notification_id, user_id, channel);


--
-- Name: notification_receipts uq_notification_receipt_owner; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_receipts
    ADD CONSTRAINT uq_notification_receipt_owner UNIQUE (notification_id, user_id);


--
-- Name: onec_query_history uq_onec_query_history_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.onec_query_history
    ADD CONSTRAINT uq_onec_query_history_tenant UNIQUE (tenant_id, id);


--
-- Name: outbox_attachment_refs uq_outbox_attachment_slot; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_attachment_refs
    ADD CONSTRAINT uq_outbox_attachment_slot UNIQUE (tenant_id, outbox_message_id, "position");


--
-- Name: outbox_targets uq_outbox_destination; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT uq_outbox_destination UNIQUE (tenant_id, message_id, channel, connection_id, identity_id);


--
-- Name: outbox_messages uq_outbox_message_request; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT uq_outbox_message_request UNIQUE (tenant_id, author_id, idempotency_key);


--
-- Name: outbox_messages uq_outbox_message_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT uq_outbox_message_tenant UNIQUE (tenant_id, id);


--
-- Name: outbox_reply_evidence uq_outbox_reply_evidence_message; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_reply_evidence
    ADD CONSTRAINT uq_outbox_reply_evidence_message UNIQUE (tenant_id, outbox_message_id);


--
-- Name: outbox_targets uq_outbox_target_attempt; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT uq_outbox_target_attempt UNIQUE (tenant_id, idempotency_key);


--
-- Name: outbox_targets uq_outbox_target_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT uq_outbox_target_tenant UNIQUE (tenant_id, id);


--
-- Name: permissions uq_permission_resource_action; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.permissions
    ADD CONSTRAINT uq_permission_resource_action UNIQUE (model_type_id, action_type);


--
-- Name: personal_billing_accounts uq_personal_billing_accounts_user; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_accounts
    ADD CONSTRAINT uq_personal_billing_accounts_user UNIQUE (user_id);


--
-- Name: personal_billing_cutovers uq_personal_billing_cutovers_account; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_cutovers
    ADD CONSTRAINT uq_personal_billing_cutovers_account UNIQUE (account_id);


--
-- Name: personal_connector_authorizations uq_personal_connector_owner; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_connector_authorizations
    ADD CONSTRAINT uq_personal_connector_owner UNIQUE (id, owner_user_id);


--
-- Name: personal_connector_authorizations uq_personal_connector_subject; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_connector_authorizations
    ADD CONSTRAINT uq_personal_connector_subject UNIQUE (owner_user_id, provider_id, auth_method, subject_key);


--
-- Name: personal_legacy_attributions uq_personal_legacy_attribution_consent; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT uq_personal_legacy_attribution_consent UNIQUE (consent_id);


--
-- Name: personal_legacy_attributions uq_personal_legacy_attribution_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT uq_personal_legacy_attribution_identity UNIQUE (source_key);


--
-- Name: personal_legacy_attribution_consents uq_personal_legacy_consent_identity_account; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT uq_personal_legacy_consent_identity_account UNIQUE (source_key, account_id);


--
-- Name: personal_llm_billing_incidents uq_personal_llm_billing_incident_event; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents
    ADD CONSTRAINT uq_personal_llm_billing_incident_event UNIQUE (event_id);


--
-- Name: personal_llm_bound_policies uq_personal_llm_bound_policy_version; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_bound_policies
    ADD CONSTRAINT uq_personal_llm_bound_policy_version UNIQUE (provider_row_id, model_row_id, version);


--
-- Name: personal_llm_budget_days uq_personal_llm_budget_day_account_day; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_budget_days
    ADD CONSTRAINT uq_personal_llm_budget_day_account_day UNIQUE (account_id, utc_day);


--
-- Name: personal_llm_ledger_entries uq_personal_llm_ledger_entry_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries
    ADD CONSTRAINT uq_personal_llm_ledger_entry_key UNIQUE (entry_key);


--
-- Name: personal_llm_ledger_entries uq_personal_llm_ledger_event_kind; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries
    ADD CONSTRAINT uq_personal_llm_ledger_event_kind UNIQUE (event_id, entry_kind);


--
-- Name: personal_llm_reservations uq_personal_llm_reservations_dispatch; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservations
    ADD CONSTRAINT uq_personal_llm_reservations_dispatch UNIQUE (dispatch_id);


--
-- Name: personal_llm_reservations uq_personal_llm_reservations_dispatch_account_day; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservations
    ADD CONSTRAINT uq_personal_llm_reservations_dispatch_account_day UNIQUE (dispatch_id, account_id, utc_day);


--
-- Name: planner_event_claims uq_planner_event_claim; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_claims
    ADD CONSTRAINT uq_planner_event_claim UNIQUE (tenant_id, contact_id, event_type, year);


--
-- Name: planner_event_runs uq_planner_event_claim_target; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT uq_planner_event_claim_target UNIQUE (tenant_id, id, event_type, year);


--
-- Name: planner_event_runs uq_planner_event_greeting_task; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT uq_planner_event_greeting_task UNIQUE (tenant_id, greeting_task_id);


--
-- Name: planner_event_groups uq_planner_event_group_greeting; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT uq_planner_event_group_greeting UNIQUE (tenant_id, greeting_task_id);


--
-- Name: planner_event_groups uq_planner_event_group_origin; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT uq_planner_event_group_origin UNIQUE (tenant_id, origin_contact_id, event_type, year);


--
-- Name: planner_event_runs uq_planner_event_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT uq_planner_event_tenant_id UNIQUE (tenant_id, id);


--
-- Name: planner_event_runs uq_planner_event_year; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT uq_planner_event_year UNIQUE (tenant_id, contact_id, event_type, year);


--
-- Name: planner_tasks uq_planner_occurrence; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT uq_planner_occurrence UNIQUE (tenant_id, series_id, occurrence_key);


--
-- Name: planner_reminders uq_planner_reminder_owner; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders
    ADD CONSTRAINT uq_planner_reminder_owner UNIQUE (tenant_id, task_id, recipient_user_id, channel);


--
-- Name: planner_tasks uq_planner_successor; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT uq_planner_successor UNIQUE (tenant_id, previous_occurrence_id);


--
-- Name: planner_tasks uq_planner_task_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT uq_planner_task_tenant UNIQUE (tenant_id, id);


--
-- Name: platforms uq_platforms_type; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platforms
    ADD CONSTRAINT uq_platforms_type UNIQUE (platform_type);


--
-- Name: roles uq_roles_codename; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.roles
    ADD CONSTRAINT uq_roles_codename UNIQUE (codename);


--
-- Name: source_objects uq_source_object_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_objects
    ADD CONSTRAINT uq_source_object_identity UNIQUE (tenant_id, connection_id, external_id);


--
-- Name: source_objects uq_source_object_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_objects
    ADD CONSTRAINT uq_source_object_tenant UNIQUE (tenant_id, id);


--
-- Name: social_sources uq_source_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT uq_source_tenant_id UNIQUE (tenant_id, id);


--
-- Name: social_sources uq_source_tenant_platform_external; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT uq_source_tenant_platform_external UNIQUE (tenant_id, platform_id, external_id);


--
-- Name: task_backfill_records uq_task_backfill_record; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_records
    ADD CONSTRAINT uq_task_backfill_record UNIQUE (tenant_id, run_id, legacy_namespace, legacy_id);


--
-- Name: task_backfill_runs uq_task_backfill_run_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_runs
    ADD CONSTRAINT uq_task_backfill_run_tenant UNIQUE (tenant_id, id);


--
-- Name: task_billing_payers uq_task_billing_payers_consent; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_billing_payers
    ADD CONSTRAINT uq_task_billing_payers_consent UNIQUE (agent_task_id, consent_version);


--
-- Name: task_chat_bindings uq_task_chat_binding_actor; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT uq_task_chat_binding_actor UNIQUE (tenant_id, user_id, task_id);


--
-- Name: task_chat_bindings uq_task_chat_binding_session; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT uq_task_chat_binding_session UNIQUE (tenant_id, session_id);


--
-- Name: task_effect_receipts uq_task_effect_receipt_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_effect_receipts
    ADD CONSTRAINT uq_task_effect_receipt_key UNIQUE (tenant_id, effect_key);


--
-- Name: tasks uq_task_occurrence; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT uq_task_occurrence UNIQUE (tenant_id, series_id, occurrence_key);


--
-- Name: task_runs uq_task_run_initial_job; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT uq_task_run_initial_job UNIQUE (job_id);


--
-- Name: task_runs uq_task_run_manual_intent; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT uq_task_run_manual_intent UNIQUE (tenant_id, manual_actor_id, request_key);


--
-- Name: task_runs uq_task_run_occurrence; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT uq_task_run_occurrence UNIQUE (tenant_id, trigger_id, occurrence_at);


--
-- Name: task_runs uq_task_run_scope; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT uq_task_run_scope UNIQUE (tenant_id, id);


--
-- Name: task_source_links uq_task_source_link_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_source_links
    ADD CONSTRAINT uq_task_source_link_identity UNIQUE (tenant_id, task_id, source_object_id, relation);


--
-- Name: tasks uq_task_successor; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT uq_task_successor UNIQUE (tenant_id, previous_occurrence_id);


--
-- Name: tasks uq_task_task_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT uq_task_task_tenant UNIQUE (tenant_id, id);


--
-- Name: task_triggers uq_task_trigger_scope; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers
    ADD CONSTRAINT uq_task_trigger_scope UNIQUE (tenant_id, task_id, id);


--
-- Name: task_triggers uq_task_trigger_task; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers
    ADD CONSTRAINT uq_task_trigger_task UNIQUE (tenant_id, task_id);


--
-- Name: telegram_login_attempts uq_telegram_login_request; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT uq_telegram_login_request UNIQUE (owner_user_id, request_key);


--
-- Name: tenant_channels uq_tenant_channel_chat; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_channels
    ADD CONSTRAINT uq_tenant_channel_chat UNIQUE (channel, chat_id);


--
-- Name: tenant_invites uq_tenant_invite_code_hash; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_invites
    ADD CONSTRAINT uq_tenant_invite_code_hash UNIQUE (code_hash);


--
-- Name: tenants uq_tenant_slug; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT uq_tenant_slug UNIQUE (slug);


--
-- Name: tenant_users uq_tenant_user_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_users
    ADD CONSTRAINT uq_tenant_user_identity UNIQUE (tenant_id, channel, external_user_id);


--
-- Name: thread_triage_decisions uq_thread_triage_decisions_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.thread_triage_decisions
    ADD CONSTRAINT uq_thread_triage_decisions_tenant_id UNIQUE (tenant_id, id);


--
-- Name: thread_triage_decisions uq_thread_triage_decisions_user_thread; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.thread_triage_decisions
    ADD CONSTRAINT uq_thread_triage_decisions_user_thread UNIQUE (tenant_id, decided_by_user_id, thread_id);


--
-- Name: trusted_outbound_host_events uq_trusted_outbound_host_events_event_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trusted_outbound_host_events
    ADD CONSTRAINT uq_trusted_outbound_host_events_event_id UNIQUE (event_id);


--
-- Name: trusted_outbound_hosts uq_trusted_outbound_hosts_host; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trusted_outbound_hosts
    ADD CONSTRAINT uq_trusted_outbound_hosts_host UNIQUE (host);


--
-- Name: unified_messages uq_unified_messages_origin; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT uq_unified_messages_origin UNIQUE (tenant_id, connection_id, channel, original_id);


--
-- Name: unified_messages uq_unified_messages_tenant_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT uq_unified_messages_tenant_id UNIQUE (tenant_id, id);


--
-- Name: workspace_authorization_grants uq_workspace_authorization_grant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_authorization_grants
    ADD CONSTRAINT uq_workspace_authorization_grant UNIQUE (tenant_id, authorization_id);


--
-- Name: workspace_connections uq_workspace_connection_account; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connections
    ADD CONSTRAINT uq_workspace_connection_account UNIQUE (tenant_id, owner_user_id, provider_id, auth_method, account_key);


--
-- Name: workspace_connections uq_workspace_connection_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connections
    ADD CONSTRAINT uq_workspace_connection_tenant UNIQUE (tenant_id, id);


--
-- Name: workspace_offboarding_events uq_workspace_offboarding_events_event_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_offboarding_events
    ADD CONSTRAINT uq_workspace_offboarding_events_event_id UNIQUE (event_id);


--
-- Name: workspace_offboarding_events uq_workspace_offboarding_events_workspace_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_offboarding_events
    ADD CONSTRAINT uq_workspace_offboarding_events_workspace_id UNIQUE (workspace_id);


--
-- Name: workspace_outbound_hosts uq_workspace_outbound_hosts_tenant_host; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_outbound_hosts
    ADD CONSTRAINT uq_workspace_outbound_hosts_tenant_host UNIQUE (tenant_id, host);


--
-- Name: workspace_roles uq_workspace_roles_codename; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_roles
    ADD CONSTRAINT uq_workspace_roles_codename UNIQUE (codename);


--
-- Name: user_credentials user_credentials_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials
    ADD CONSTRAINT user_credentials_pkey PRIMARY KEY (id);


--
-- Name: user_service_plans user_service_plans_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_service_plans
    ADD CONSTRAINT user_service_plans_pkey PRIMARY KEY (user_id);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);


--
-- Name: web_research_quotas web_research_quotas_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.web_research_quotas
    ADD CONSTRAINT web_research_quotas_pkey PRIMARY KEY (tenant_id, account_key);


--
-- Name: workspace_authorization_grants workspace_authorization_grants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_authorization_grants
    ADD CONSTRAINT workspace_authorization_grants_pkey PRIMARY KEY (id);


--
-- Name: workspace_connection_secrets workspace_connection_secrets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connection_secrets
    ADD CONSTRAINT workspace_connection_secrets_pkey PRIMARY KEY (connection_id);


--
-- Name: workspace_connections workspace_connections_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connections
    ADD CONSTRAINT workspace_connections_pkey PRIMARY KEY (id);


--
-- Name: workspace_offboarding_events workspace_offboarding_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_offboarding_events
    ADD CONSTRAINT workspace_offboarding_events_pkey PRIMARY KEY (id);


--
-- Name: workspace_outbound_hosts workspace_outbound_hosts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_outbound_hosts
    ADD CONSTRAINT workspace_outbound_hosts_pkey PRIMARY KEY (id);


--
-- Name: workspace_role_permission workspace_role_permission_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_role_permission
    ADD CONSTRAINT workspace_role_permission_pkey PRIMARY KEY (role_id, permission_id);


--
-- Name: workspace_roles workspace_roles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_roles
    ADD CONSTRAINT workspace_roles_pkey PRIMARY KEY (id);


--
-- Name: idx_ai_analytics_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ai_analytics_date ON public.ai_analytics USING btree (analysis_date);


--
-- Name: idx_ai_analytics_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ai_analytics_source ON public.ai_analytics USING btree (source_id);


--
-- Name: idx_ai_analytics_source_content_hash; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ai_analytics_source_content_hash ON public.ai_analytics USING btree (source_id, content_hash);


--
-- Name: idx_ai_analytics_topic_chain; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ai_analytics_topic_chain ON public.ai_analytics USING btree (topic_chain_id);


--
-- Name: idx_jobs_agent_task_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_jobs_agent_task_id ON public.jobs USING btree (agent_task_id);


--
-- Name: idx_jobs_status_run_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_jobs_status_run_at ON public.jobs USING btree (status, run_at);


--
-- Name: idx_llm_attempts_job; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_llm_attempts_job ON public.llm_attempts USING btree (job_id);


--
-- Name: idx_llm_attempts_source_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_llm_attempts_source_date ON public.llm_attempts USING btree (source_id, analysis_date);


--
-- Name: idx_sources_external_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sources_external_id ON public.social_sources USING btree (external_id);


--
-- Name: idx_sources_last_checked; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sources_last_checked ON public.social_sources USING btree (last_checked);


--
-- Name: idx_sources_platform_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sources_platform_id ON public.social_sources USING btree (platform_id);


--
-- Name: ix_action_audit_events_tenant_outcome_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_action_audit_events_tenant_outcome_time ON public.action_audit_events USING btree (tenant_id, outcome, occurred_at);


--
-- Name: ix_action_audit_events_tenant_time_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_action_audit_events_tenant_time_id ON public.action_audit_events USING btree (tenant_id, occurred_at, id);


--
-- Name: ix_agent_feedback_session_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_feedback_session_id ON public.agent_feedback USING btree (session_id);


--
-- Name: ix_agent_feedback_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_feedback_tenant_id ON public.agent_feedback USING btree (tenant_id);


--
-- Name: ix_agent_feedback_vote; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_feedback_vote ON public.agent_feedback USING btree (vote);


--
-- Name: ix_agent_memory_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_memory_tenant_id ON public.agent_memory USING btree (tenant_id);


--
-- Name: ix_agent_messages_session_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_messages_session_id ON public.agent_messages USING btree (session_id);


--
-- Name: ix_agent_messages_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_messages_tenant_id ON public.agent_messages USING btree (tenant_id);


--
-- Name: ix_agent_scenarios_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_scenarios_tenant_id ON public.agent_scenarios USING btree (tenant_id);


--
-- Name: ix_agent_scenarios_tenant_task_type; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_scenarios_tenant_task_type ON public.agent_scenarios USING btree (tenant_id, task_type);


--
-- Name: ix_agent_sessions_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_agent_sessions_tenant_id ON public.agent_sessions USING btree (tenant_id);


--
-- Name: ix_ai_analytics_normalized_label; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_ai_analytics_normalized_label ON public.ai_analytics USING btree (normalized_label);


--
-- Name: ix_ai_analytics_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_ai_analytics_tenant_id ON public.ai_analytics USING btree (tenant_id);


--
-- Name: ix_analyzed_content_receipts_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_analyzed_content_receipts_source ON public.analyzed_content_receipts USING btree (tenant_id, source_id);


--
-- Name: ix_approval_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_approval_due ON public.document_approvals USING btree (tenant_id, expires_at) WHERE ((status)::text = 'pending'::text);


--
-- Name: ix_approval_inbox_expiry; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_approval_inbox_expiry ON public.document_approvals USING btree (tenant_id, approver_user_id, status, expires_at, id);


--
-- Name: ix_bot_actions_agent_scenario_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_bot_actions_agent_scenario_id ON public.bot_actions USING btree (agent_scenario_id);


--
-- Name: ix_bot_actions_agent_task_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_bot_actions_agent_task_id ON public.bot_actions USING btree (agent_task_id);


--
-- Name: ix_bot_actions_source_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_bot_actions_source_id ON public.bot_actions USING btree (source_id);


--
-- Name: ix_bot_actions_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_bot_actions_status ON public.bot_actions USING btree (status);


--
-- Name: ix_bot_actions_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_bot_actions_tenant_id ON public.bot_actions USING btree (tenant_id);


--
-- Name: ix_business_command_targets_command; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_business_command_targets_command ON public.business_command_targets USING btree (tenant_id, command_id);


--
-- Name: ix_business_commands_tenant_capability; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_business_commands_tenant_capability ON public.business_commands USING btree (tenant_id, capability);


--
-- Name: ix_business_commands_tenant_state; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_business_commands_tenant_state ON public.business_commands USING btree (tenant_id, state);


--
-- Name: ix_collected_items_run_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collected_items_run_id ON public.collected_items USING btree (run_id);


--
-- Name: ix_collected_items_source_attempts; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collected_items_source_attempts ON public.collected_items USING btree (source_id, analyze_attempts);


--
-- Name: ix_collected_items_source_hash; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collected_items_source_hash ON public.collected_items USING btree (source_id, content_hash);


--
-- Name: ix_collected_items_source_published; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collected_items_source_published ON public.collected_items USING btree (source_id, published_at);


--
-- Name: ix_collected_items_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collected_items_tenant_id ON public.collected_items USING btree (tenant_id);


--
-- Name: ix_collected_items_tenant_selection; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collected_items_tenant_selection ON public.collected_items USING btree (tenant_id, selection_status);


--
-- Name: ix_collection_candidates_tenant_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collection_candidates_tenant_status ON public.collection_candidates USING btree (tenant_id, status);


--
-- Name: ix_collection_lane_runs_tenant_job; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collection_lane_runs_tenant_job ON public.collection_lane_runs USING btree (tenant_id, job_id);


--
-- Name: ix_collection_lane_runs_tenant_task; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collection_lane_runs_tenant_task ON public.collection_lane_runs USING btree (tenant_id, task_id);


--
-- Name: ix_collection_seen_tenant_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_collection_seen_tenant_source ON public.collection_seen USING btree (tenant_id, source_id);


--
-- Name: ix_commitment_event; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_commitment_event ON public.notifications USING btree (tenant_id, related_entity_id) WHERE ((related_entity_type)::text = 'commitment_reminder'::text);


--
-- Name: ix_contact_channel_stats_tenant_contact; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_contact_channel_stats_tenant_contact ON public.contact_channel_stats USING btree (tenant_id, contact_id);


--
-- Name: ix_contact_consent_contact; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_contact_consent_contact ON public.contact_consents USING btree (tenant_id, contact_id);


--
-- Name: ix_contact_identity_contact; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_contact_identity_contact ON public.contact_identities USING btree (tenant_id, contact_id);


--
-- Name: ix_contact_merge_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_contact_merge_source ON public.contact_merge_journal USING btree (tenant_id, source_contact_id);


--
-- Name: ix_contact_merge_target; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_contact_merge_target ON public.contact_merge_journal USING btree (tenant_id, target_contact_id);


--
-- Name: ix_contacts_tenant_id_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_contacts_tenant_id_id ON public.contacts USING btree (tenant_id, id);


--
-- Name: ix_crm_entities_tenant_contact; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_crm_entities_tenant_contact ON public.crm_entities USING btree (tenant_id, contact_id);


--
-- Name: ix_crm_entities_tenant_kind; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_crm_entities_tenant_kind ON public.crm_entities USING btree (tenant_id, entity_kind);


--
-- Name: ix_digest_runs_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_digest_runs_tenant_id ON public.digest_runs USING btree (tenant_id);


--
-- Name: ix_document_revisions_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_document_revisions_tenant_id ON public.document_revisions USING btree (tenant_id);


--
-- Name: ix_document_templates_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_document_templates_tenant_id ON public.document_templates USING btree (tenant_id);


--
-- Name: ix_entitlement_usage_daily; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_entitlement_usage_daily ON public.entitlement_usage USING btree (tenant_id, capability, admitted_at);


--
-- Name: ix_file_catalog_page; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_file_catalog_page ON public.file_catalog_objects USING btree (tenant_id, connection_id, root_key, id);


--
-- Name: ix_file_insight_attempt_expiry; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_file_insight_attempt_expiry ON public.file_insight_attempts USING btree (tenant_id, expires_at);


--
-- Name: ix_file_insight_attempt_scope; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_file_insight_attempt_scope ON public.file_insight_attempts USING btree (tenant_id, connection_id, object_id);


--
-- Name: ix_file_private_insight_expiry; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_file_private_insight_expiry ON public.file_private_insights USING btree (tenant_id, expires_at);


--
-- Name: ix_file_private_insight_quota; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_file_private_insight_quota ON public.file_private_insights USING btree (tenant_id, owner_id, connection_id, object_id);


--
-- Name: ix_greeting_history_tenant_year_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_greeting_history_tenant_year_status ON public.greeting_history USING btree (tenant_id, year, status);


--
-- Name: ix_jobs_task_run_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_jobs_task_run_id ON public.jobs USING btree (task_run_id);


--
-- Name: ix_jobs_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_jobs_tenant_id ON public.jobs USING btree (tenant_id);


--
-- Name: ix_knowledge_documents_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_knowledge_documents_tenant_id ON public.knowledge_documents USING btree (tenant_id);


--
-- Name: ix_knowledge_snippets_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_knowledge_snippets_tenant_id ON public.knowledge_snippets USING btree (tenant_id);


--
-- Name: ix_legacy_task_canonical; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_legacy_task_canonical ON public.legacy_task_ids USING btree (tenant_id, task_id);


--
-- Name: ix_llm_attempts_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_attempts_tenant_id ON public.llm_attempts USING btree (tenant_id);


--
-- Name: ix_llm_catalogs_owner_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_catalogs_owner_user_id ON public.llm_catalogs USING btree (owner_user_id);


--
-- Name: ix_llm_dispatch_leases_reclaim; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_dispatch_leases_reclaim ON public.llm_dispatch_leases USING btree (expires_at) WHERE (released_at IS NULL);


--
-- Name: ix_llm_dispatch_leases_scope; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_dispatch_leases_scope ON public.llm_dispatch_leases USING btree (scope, scope_key, model_family, expires_at);


--
-- Name: ix_llm_dispatch_receipts_tenant_day; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_dispatch_receipts_tenant_day ON public.llm_dispatch_receipts USING btree (tenant_id, utc_day);


--
-- Name: ix_llm_dispatch_reservation_events_dispatch; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_dispatch_reservation_events_dispatch ON public.llm_dispatch_reservation_events USING btree (dispatch_id, observed_at);


--
-- Name: ix_llm_dispatch_reservation_states_reconcile; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_dispatch_reservation_states_reconcile ON public.llm_dispatch_reservation_states USING btree (lease_until, dispatch_id) WHERE (((status)::text = ANY ((ARRAY['reserved'::character varying, 'dispatched'::character varying, 'unresolved'::character varying])::text[])) AND (lease_until IS NOT NULL));


--
-- Name: ix_llm_model_catalog_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_model_catalog_id ON public.llm_models USING btree (catalog_id);


--
-- Name: ix_llm_models_owner_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_models_owner_user_id ON public.llm_models USING btree (owner_user_id);


--
-- Name: ix_llm_outcome_events_tenant_receipt; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_outcome_events_tenant_receipt ON public.llm_outcome_events USING btree (tenant_id, dispatch_id, observed_at);


--
-- Name: ix_llm_provider_catalog_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_provider_catalog_id ON public.llm_providers USING btree (catalog_id);


--
-- Name: ix_llm_providers_owner_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_providers_owner_user_id ON public.llm_providers USING btree (owner_user_id);


--
-- Name: ix_llm_rate_buckets_lookup; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_rate_buckets_lookup ON public.llm_rate_buckets USING btree (scope, scope_key, unit);


--
-- Name: ix_llm_token_allowance_cycles_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_token_allowance_cycles_active ON public.llm_token_allowance_cycles USING btree (plan_holder_user_id, cycle_ends_at);


--
-- Name: ix_llm_token_allowance_reservations_holder_cycle; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_llm_token_allowance_reservations_holder_cycle ON public.llm_token_allowance_reservations USING btree (plan_holder_user_id, cycle_id);


--
-- Name: ix_local_connector_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_local_connector_owner ON public.local_connectors USING btree (tenant_id, owner_user_id, id);


--
-- Name: ix_local_connector_pairing_owner_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_local_connector_pairing_owner_created ON public.local_connector_pairings USING btree (tenant_id, owner_user_id, created_at);


--
-- Name: ix_local_connector_request_expiry; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_local_connector_request_expiry ON public.local_connector_requests USING btree (tenant_id, device_id, expires_at);


--
-- Name: ix_maintenance_consent_current; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_maintenance_consent_current ON public.maintenance_consents USING btree (tenant_id, schedule_id, id);


--
-- Name: ix_maintenance_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_maintenance_due ON public.maintenance_schedules USING btree (tenant_id, next_run_at, id) WHERE (enabled IS TRUE);


--
-- Name: ix_message_threads_tenant_contact; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_message_threads_tenant_contact ON public.message_threads USING btree (tenant_id, contact_id);


--
-- Name: ix_message_threads_tenant_last_msg; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_message_threads_tenant_last_msg ON public.message_threads USING btree (tenant_id, last_message_at, id);


--
-- Name: ix_notification_delivery_pending; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notification_delivery_pending ON public.notification_deliveries USING btree (tenant_id, state, next_attempt_at);


--
-- Name: ix_notification_receipts_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notification_receipts_user_id ON public.notification_receipts USING btree (user_id);


--
-- Name: ix_notifications_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notifications_tenant_id ON public.notifications USING btree (tenant_id);


--
-- Name: ix_onec_query_history_actor; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_onec_query_history_actor ON public.onec_query_history USING btree (tenant_id, user_id, created_at);


--
-- Name: ix_outbox_attachment_message; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_attachment_message ON public.outbox_attachment_refs USING btree (tenant_id, outbox_message_id);


--
-- Name: ix_outbox_dispatch; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_dispatch ON public.outbox_targets USING btree (tenant_id, dispatch_after) WHERE ((state)::text = 'approved'::text);


--
-- Name: ix_outbox_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_due ON public.outbox_messages USING btree (tenant_id, state, scheduled_at, id);


--
-- Name: ix_outbox_recover; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_recover ON public.outbox_targets USING btree (tenant_id, claimed_at) WHERE ((state)::text = 'claimed'::text);


--
-- Name: ix_outbox_reply_evidence_inbound; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_reply_evidence_inbound ON public.outbox_reply_evidence USING btree (tenant_id, inbound_message_id);


--
-- Name: ix_outbox_reply_evidence_thread; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_reply_evidence_thread ON public.outbox_reply_evidence USING btree (tenant_id, thread_id);


--
-- Name: ix_outbox_target_message; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_outbox_target_message ON public.outbox_targets USING btree (tenant_id, message_id, state);


--
-- Name: ix_personal_llm_dispatches_account_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_personal_llm_dispatches_account_created ON public.personal_llm_dispatches USING btree (account_id, created_at);


--
-- Name: ix_personal_llm_dispatches_workspace; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_personal_llm_dispatches_workspace ON public.personal_llm_dispatches USING btree (tenant_id);


--
-- Name: ix_plan_model_grant_order; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_plan_model_grant_order ON public.plan_model_grants USING btree (plan, capability, is_active, priority, llm_model_id);


--
-- Name: ix_plan_model_grants_llm_model_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_plan_model_grants_llm_model_id ON public.plan_model_grants USING btree (llm_model_id);


--
-- Name: ix_planner_reminder_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_planner_reminder_due ON public.planner_reminders USING btree (tenant_id, state, next_attempt_at);


--
-- Name: ix_planner_workspace_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_planner_workspace_due ON public.planner_tasks USING btree (tenant_id, status, due_at, due_date);


--
-- Name: ix_scenario_templates_task_type_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_scenario_templates_task_type_active ON public.scenario_templates USING btree (task_type, is_active, sort_order);


--
-- Name: ix_social_manager_llm_models_provider_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_social_manager_llm_models_provider_id ON public.llm_models USING btree (provider_id);


--
-- Name: ix_social_manager_users_email; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX ix_social_manager_users_email ON public.users USING btree (email);


--
-- Name: ix_social_manager_users_username; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX ix_social_manager_users_username ON public.users USING btree (username);


--
-- Name: ix_source_owner_card; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_source_owner_card ON public.social_sources USING btree (tenant_id, owner_card_id);


--
-- Name: ix_sources_owner_task_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_sources_owner_task_id ON public.social_sources USING btree (owner_task_id);


--
-- Name: ix_sources_owner_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_sources_owner_user_id ON public.social_sources USING btree (owner_user_id);


--
-- Name: ix_sources_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_sources_tenant_id ON public.social_sources USING btree (tenant_id);


--
-- Name: ix_task_assignee; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_assignee ON public.tasks USING btree (tenant_id, assignee_id, id);


--
-- Name: ix_task_backfill_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_backfill_active ON public.task_backfill_runs USING btree (tenant_id, status);


--
-- Name: ix_task_backfill_record_resolution; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_backfill_record_resolution ON public.task_backfill_records USING btree (tenant_id, outcome);


--
-- Name: ix_task_billing_payers_current; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_billing_payers_current ON public.task_billing_payers USING btree (tenant_id, agent_task_id, consent_version);


--
-- Name: ix_task_binding_connection; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_binding_connection ON public.task_bindings USING btree (connection_id);


--
-- Name: ix_task_binding_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_binding_source ON public.task_bindings USING btree (source_id);


--
-- Name: ix_task_chat_binding_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_chat_binding_user ON public.task_chat_bindings USING btree (tenant_id, user_id);


--
-- Name: ix_task_decision_reviewer; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_decision_reviewer ON public.task_decisions USING btree (tenant_id, task_id, reviewer_id);


--
-- Name: ix_task_effect_receipt_task_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_effect_receipt_task_time ON public.task_effect_receipts USING btree (tenant_id, task_id, reserved_at);


--
-- Name: ix_task_link_target; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_link_target ON public.task_links USING btree (tenant_id, to_task_id, relation);


--
-- Name: ix_task_notes_history; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_notes_history ON public.task_notes USING btree (tenant_id, task_id, created_at, id);


--
-- Name: ix_task_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_owner ON public.tasks USING btree (tenant_id, owner_user_id, id);


--
-- Name: ix_task_source_link_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_source_link_source ON public.task_source_links USING btree (tenant_id, source_object_id, relation);


--
-- Name: ix_task_trigger_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_trigger_due ON public.task_triggers USING btree (tenant_id, next_due_at) WHERE enabled;


--
-- Name: ix_task_workspace_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_task_workspace_due ON public.tasks USING btree (tenant_id, status, due_at, due_date);


--
-- Name: ix_telegram_login_owner_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_telegram_login_owner_created ON public.telegram_login_attempts USING btree (owner_user_id, created_at);


--
-- Name: ix_telegram_login_retention; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_telegram_login_retention ON public.telegram_login_attempts USING btree (state, created_at);


--
-- Name: ix_tenant_channels_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_tenant_channels_tenant_id ON public.tenant_channels USING btree (tenant_id);


--
-- Name: ix_tenant_invites_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_tenant_invites_tenant_id ON public.tenant_invites USING btree (tenant_id);


--
-- Name: ix_tenant_users_tenant_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_tenant_users_tenant_id ON public.tenant_users USING btree (tenant_id);


--
-- Name: ix_tenant_users_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_tenant_users_user_id ON public.tenant_users USING btree (user_id);


--
-- Name: ix_tenants_plan_holder_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_tenants_plan_holder_user_id ON public.tenants USING btree (plan_holder_user_id);


--
-- Name: ix_tenants_slug; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_tenants_slug ON public.tenants USING btree (slug);


--
-- Name: ix_thread_triage_decisions_tenant_user_thread; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_thread_triage_decisions_tenant_user_thread ON public.thread_triage_decisions USING btree (tenant_id, decided_by_user_id, thread_id);


--
-- Name: ix_unified_messages_tenant_contact_sent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_unified_messages_tenant_contact_sent ON public.unified_messages USING btree (tenant_id, contact_id, sent_at, id);


--
-- Name: ix_unified_messages_tenant_msgid_hash; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_unified_messages_tenant_msgid_hash ON public.unified_messages USING btree (tenant_id, connection_id, external_message_id_hash);


--
-- Name: ix_unified_messages_tenant_thread_sent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_unified_messages_tenant_thread_sent ON public.unified_messages USING btree (tenant_id, thread_id, sent_at, id);


--
-- Name: ix_user_credentials_user_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_user_credentials_user_id ON public.user_credentials USING btree (user_id);


--
-- Name: ix_user_credentials_user_platform; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_user_credentials_user_platform ON public.user_credentials USING btree (user_id, platform);


--
-- Name: ix_workspace_offboarding_events_occurred_at_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_workspace_offboarding_events_occurred_at_id ON public.workspace_offboarding_events USING btree (occurred_at, id);


--
-- Name: uq_agent_memory_tenant_scope_key_legacy; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_agent_memory_tenant_scope_key_legacy ON public.agent_memory USING btree (tenant_id, scope, key) WHERE (user_id IS NULL);


--
-- Name: uq_agent_memory_tenant_user_scope_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_agent_memory_tenant_user_scope_key ON public.agent_memory USING btree (tenant_id, user_id, scope, key) WHERE (user_id IS NOT NULL);


--
-- Name: uq_approval_pending_document; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_approval_pending_document ON public.document_approvals USING btree (tenant_id, document_id) WHERE ((status)::text = 'pending'::text);


--
-- Name: uq_collected_items_source_content_external; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_collected_items_source_content_external ON public.collected_items USING btree (source_id, content_type, external_id);


--
-- Name: uq_contact_identity_unbound; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_contact_identity_unbound ON public.contact_identities USING btree (tenant_id, kind, blind_index) WHERE (connection_id IS NULL);


--
-- Name: uq_llm_catalogs_one_personal_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_llm_catalogs_one_personal_owner ON public.llm_catalogs USING btree (owner_user_id) WHERE ((kind)::text = 'personal'::text);


--
-- Name: uq_llm_catalogs_one_platform; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_llm_catalogs_one_platform ON public.llm_catalogs USING btree (kind) WHERE ((kind)::text = 'platform'::text);


--
-- Name: uq_llm_rate_buckets_scope; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_llm_rate_buckets_scope ON public.llm_rate_buckets USING btree (scope, scope_key, unit, COALESCE(model_family, ''::character varying));


--
-- Name: uq_notifications_tenant_dedup; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_notifications_tenant_dedup ON public.notifications USING btree (tenant_id, dedup_key) WHERE (dedup_key IS NOT NULL);


--
-- Name: uq_plan_model_grant_active_default; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_plan_model_grant_active_default ON public.plan_model_grants USING btree (plan, capability) WHERE (is_active AND is_default);


--
-- Name: uq_plan_model_grant_membership; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_plan_model_grant_membership ON public.plan_model_grants USING btree (plan, capability, llm_model_id);


--
-- Name: uq_task_run_active; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_task_run_active ON public.task_runs USING btree (tenant_id, task_id) WHERE ((status)::text = ANY ((ARRAY['pending'::character varying, 'running'::character varying])::text[]));


--
-- Name: uq_telegram_login_pending_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_telegram_login_pending_owner ON public.telegram_login_attempts USING btree (owner_user_id) WHERE ((state)::text = ANY ((ARRAY['processing'::character varying, 'code'::character varying, 'password'::character varying])::text[]));


--
-- Name: uq_tenant_users_web_membership; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_tenant_users_web_membership ON public.tenant_users USING btree (tenant_id, user_id) WHERE (user_id IS NOT NULL);


--
-- Name: ux_scenario_templates_slug; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX ux_scenario_templates_slug ON public.scenario_templates USING btree (slug);


--
-- Name: llm_dispatch_receipts a_t101_retired; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER a_t101_retired BEFORE INSERT ON public.llm_dispatch_receipts FOR EACH ROW WHEN ((new.agent_task_id IS NOT NULL)) EXECUTE FUNCTION public.t101_refuse_legacy();


--
-- Name: personal_llm_dispatches a_t101_retired; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER a_t101_retired BEFORE INSERT ON public.personal_llm_dispatches FOR EACH ROW WHEN ((new.agent_task_id IS NOT NULL)) EXECUTE FUNCTION public.t101_refuse_legacy();


--
-- Name: social_sources a_t101_retired; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER a_t101_retired BEFORE INSERT OR UPDATE OF owner_task_id ON public.social_sources FOR EACH ROW WHEN ((new.owner_task_id IS NOT NULL)) EXECUTE FUNCTION public.t101_refuse_legacy();


--
-- Name: task_billing_payers a_t101_retired; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER a_t101_retired BEFORE INSERT ON public.task_billing_payers FOR EACH ROW EXECUTE FUNCTION public.t101_refuse_legacy();


--
-- Name: action_audit_events action_audit_events_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER action_audit_events_immutable BEFORE DELETE OR UPDATE ON public.action_audit_events FOR EACH ROW EXECUTE FUNCTION public.guard_action_audit_mutation();


--
-- Name: action_audit_events action_audit_events_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER action_audit_events_no_truncate BEFORE TRUNCATE ON public.action_audit_events FOR EACH STATEMENT EXECUTE FUNCTION public.guard_action_audit_mutation();


--
-- Name: personal_llm_dispatches b_t101_receipt; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER b_t101_receipt BEFORE INSERT ON public.personal_llm_dispatches FOR EACH ROW EXECUTE FUNCTION public.t101_check_receipt();


--
-- Name: contact_consents contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.contact_consents FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: contact_identities contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.contact_identities FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: contact_merge_journal contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.contact_merge_journal FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: contacts contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.contacts FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: crm_entities contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.crm_entities FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: document_approvals contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.document_approvals FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: greeting_history contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.greeting_history FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: message_threads contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.message_threads FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: outbox_messages contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.outbox_messages FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: outbox_reply_evidence contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.outbox_reply_evidence FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: outbox_targets contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.outbox_targets FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: planner_tasks contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.planner_tasks FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: tasks contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.tasks FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: thread_triage_decisions contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.thread_triage_decisions FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: unified_messages contact_pii_marker; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER contact_pii_marker BEFORE INSERT OR UPDATE ON public.unified_messages FOR EACH ROW EXECUTE FUNCTION public.bump_contact_pii_marker();


--
-- Name: knowledge_snippets document_detach_case_evidence; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER document_detach_case_evidence BEFORE DELETE ON public.knowledge_snippets FOR EACH ROW EXECUTE FUNCTION public.detach_document_case_evidence();


--
-- Name: contacts document_detach_contact; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER document_detach_contact BEFORE DELETE ON public.contacts FOR EACH ROW EXECUTE FUNCTION public.detach_document_contact();


--
-- Name: document_revisions document_revision_content_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER document_revision_content_immutable BEFORE UPDATE ON public.document_revisions FOR EACH ROW EXECUTE FUNCTION public.guard_document_revision_content();


--
-- Name: document_revisions document_revision_current; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER document_revision_current AFTER INSERT ON public.document_revisions FOR EACH ROW EXECUTE FUNCTION public.set_document_current_revision();


--
-- Name: file_catalog_objects file_insight_object_changed; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_object_changed AFTER UPDATE OF path, name, kind, root_key, path_key, observation_number ON public.file_catalog_objects FOR EACH ROW EXECUTE FUNCTION public.file_insight_object_hook();


--
-- Name: tenant_users file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER DELETE OR UPDATE OF is_active, role_id, user_id, tenant_id, channel ON public.tenant_users FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: tenants file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER UPDATE OF is_active ON public.tenants FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: users file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER UPDATE OF is_active, role_id ON public.users FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: workspace_connection_secrets file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER INSERT OR DELETE OR UPDATE ON public.workspace_connection_secrets FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: workspace_connections file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER UPDATE OF tenant_id, owner_user_id, config, account_key, is_active, state, provider_id, platform, auth_method, schema_version ON public.workspace_connections FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: workspace_role_permission file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER INSERT OR DELETE OR UPDATE ON public.workspace_role_permission FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: workspace_roles file_insight_revoke; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_insight_revoke AFTER DELETE OR UPDATE ON public.workspace_roles FOR EACH ROW EXECUTE FUNCTION public.file_insight_revoke_hook();


--
-- Name: file_catalog_observations file_observation_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER file_observation_immutable BEFORE UPDATE ON public.file_catalog_observations FOR EACH ROW EXECUTE FUNCTION public.guard_file_observation();


--
-- Name: llm_models guard_llm_catalog_custody; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_catalog_custody BEFORE INSERT OR UPDATE ON public.llm_models FOR EACH ROW EXECUTE FUNCTION public.guard_llm_catalog_custody();


--
-- Name: llm_providers guard_llm_catalog_custody; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_catalog_custody BEFORE INSERT OR UPDATE ON public.llm_providers FOR EACH ROW EXECUTE FUNCTION public.guard_llm_catalog_custody();


--
-- Name: llm_catalogs guard_llm_catalog_identity; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_catalog_identity BEFORE INSERT OR UPDATE ON public.llm_catalogs FOR EACH ROW EXECUTE FUNCTION public.guard_llm_catalog_identity();


--
-- Name: llm_providers guard_llm_credential_version; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_credential_version BEFORE INSERT OR UPDATE ON public.llm_providers FOR EACH ROW EXECUTE FUNCTION public.guard_llm_credential_version();


--
-- Name: llm_models guard_llm_managed_retirement; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_managed_retirement BEFORE DELETE ON public.llm_models FOR EACH ROW EXECUTE FUNCTION public.guard_llm_managed_retirement();


--
-- Name: llm_providers guard_llm_managed_retirement; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_managed_retirement BEFORE DELETE ON public.llm_providers FOR EACH ROW EXECUTE FUNCTION public.guard_llm_managed_retirement();


--
-- Name: llm_models guard_llm_model_capability; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_model_capability BEFORE INSERT OR UPDATE ON public.llm_models FOR EACH ROW EXECUTE FUNCTION public.guard_llm_model_capability();


--
-- Name: llm_providers guard_llm_provider_credential_custody; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_llm_provider_credential_custody BEFORE INSERT OR UPDATE ON public.llm_providers FOR EACH ROW EXECUTE FUNCTION public.guard_llm_provider_credential_custody();


--
-- Name: llm_models guard_personal_catalog_owner; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_personal_catalog_owner BEFORE UPDATE ON public.llm_models FOR EACH ROW EXECUTE FUNCTION public.guard_personal_catalog_owner();


--
-- Name: llm_providers guard_personal_catalog_owner; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_personal_catalog_owner BEFORE UPDATE ON public.llm_providers FOR EACH ROW EXECUTE FUNCTION public.guard_personal_catalog_owner();


--
-- Name: plan_model_grants guard_plan_model_grant_platform; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_plan_model_grant_platform BEFORE INSERT OR UPDATE ON public.plan_model_grants FOR EACH ROW EXECUTE FUNCTION public.guard_plan_model_grant_platform();


--
-- Name: agent_scenarios guard_workspace_ownership; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_workspace_ownership BEFORE UPDATE OF tenant_id ON public.agent_scenarios FOR EACH ROW EXECUTE FUNCTION public.guard_task_binding();


--
-- Name: social_sources guard_workspace_ownership; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_workspace_ownership BEFORE INSERT OR UPDATE OF tenant_id, owner_task_id ON public.social_sources FOR EACH ROW EXECUTE FUNCTION public.guard_task_binding();


--
-- Name: llm_models invalidate_llm_endpoint_version; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER invalidate_llm_endpoint_version AFTER UPDATE ON public.llm_models FOR EACH ROW EXECUTE FUNCTION public.invalidate_llm_endpoint_version();


--
-- Name: llm_budget_reservations llm_budget_reservations_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_budget_reservations_immutable BEFORE DELETE OR UPDATE ON public.llm_budget_reservations FOR EACH ROW EXECUTE FUNCTION public.reject_llm_budget_reservation_mutation();


--
-- Name: llm_budget_reservations llm_budget_reservations_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_budget_reservations_no_truncate BEFORE TRUNCATE ON public.llm_budget_reservations FOR EACH STATEMENT EXECUTE FUNCTION public.reject_llm_budget_reservation_mutation();


--
-- Name: llm_budget_reservations llm_budget_reservations_receipt_binding; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_budget_reservations_receipt_binding BEFORE INSERT ON public.llm_budget_reservations FOR EACH ROW EXECUTE FUNCTION public.check_llm_budget_reservation_receipt();


--
-- Name: llm_dispatch_receipts llm_dispatch_receipts_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_dispatch_receipts_immutable BEFORE DELETE OR UPDATE ON public.llm_dispatch_receipts FOR EACH ROW EXECUTE FUNCTION public.reject_llm_receipt_mutation();


--
-- Name: llm_dispatch_receipts llm_dispatch_receipts_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_dispatch_receipts_no_truncate BEFORE TRUNCATE ON public.llm_dispatch_receipts FOR EACH STATEMENT EXECUTE FUNCTION public.reject_llm_receipt_mutation();


--
-- Name: llm_dispatch_reservation_events llm_dispatch_reservation_events_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_dispatch_reservation_events_immutable BEFORE DELETE OR UPDATE ON public.llm_dispatch_reservation_events FOR EACH ROW EXECUTE FUNCTION public.reject_llm_dispatch_reservation_events_mutation();


--
-- Name: llm_dispatch_reservation_events llm_dispatch_reservation_events_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_dispatch_reservation_events_no_truncate BEFORE TRUNCATE ON public.llm_dispatch_reservation_events FOR EACH STATEMENT EXECUTE FUNCTION public.reject_llm_dispatch_reservation_events_mutation();


--
-- Name: llm_outcome_events llm_outcome_events_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_outcome_events_immutable BEFORE DELETE OR UPDATE ON public.llm_outcome_events FOR EACH ROW EXECUTE FUNCTION public.reject_llm_outcome_mutation();


--
-- Name: llm_outcome_events llm_outcome_events_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_outcome_events_no_truncate BEFORE TRUNCATE ON public.llm_outcome_events FOR EACH STATEMENT EXECUTE FUNCTION public.reject_llm_outcome_mutation();


--
-- Name: llm_outcome_events llm_outcome_events_receipt_binding; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_outcome_events_receipt_binding BEFORE INSERT ON public.llm_outcome_events FOR EACH ROW EXECUTE FUNCTION public.check_llm_outcome_receipt();


--
-- Name: llm_token_allowance_reservations llm_token_allowance_reservations_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_token_allowance_reservations_immutable BEFORE DELETE OR UPDATE ON public.llm_token_allowance_reservations FOR EACH ROW EXECUTE FUNCTION public.reject_llm_token_allowance_reservations_mutation();


--
-- Name: llm_token_allowance_reservations llm_token_allowance_reservations_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER llm_token_allowance_reservations_no_truncate BEFORE TRUNCATE ON public.llm_token_allowance_reservations FOR EACH STATEMENT EXECUTE FUNCTION public.reject_llm_token_allowance_reservations_mutation();


--
-- Name: jobs maintenance_admission_fence; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER maintenance_admission_fence BEFORE INSERT OR UPDATE OF agent_task_id, status ON public.jobs FOR EACH ROW EXECUTE FUNCTION public.fence_maintenance_schedule();


--
-- Name: maintenance_consents maintenance_consents_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER maintenance_consents_immutable BEFORE DELETE OR UPDATE ON public.maintenance_consents FOR EACH ROW EXECUTE FUNCTION public.reject_maintenance_consents_mutation();


--
-- Name: maintenance_consents maintenance_consents_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER maintenance_consents_no_truncate BEFORE TRUNCATE ON public.maintenance_consents FOR EACH STATEMENT EXECUTE FUNCTION public.reject_maintenance_consents_mutation();


--
-- Name: maintenance_consents maintenance_consents_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER maintenance_consents_validate BEFORE INSERT ON public.maintenance_consents FOR EACH ROW EXECUTE FUNCTION public.check_maintenance_consent();


--
-- Name: personal_billing_cutovers personal_billing_cutovers_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_billing_cutovers_immutable BEFORE DELETE OR UPDATE ON public.personal_billing_cutovers FOR EACH ROW EXECUTE FUNCTION public.reject_personal_billing_cutovers_mutation();


--
-- Name: personal_billing_cutovers personal_billing_cutovers_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_billing_cutovers_no_truncate BEFORE TRUNCATE ON public.personal_billing_cutovers FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_billing_cutovers_mutation();


--
-- Name: personal_billing_cutovers personal_billing_cutovers_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_billing_cutovers_validate BEFORE INSERT ON public.personal_billing_cutovers FOR EACH ROW EXECUTE FUNCTION public.check_personal_billing_cutover();


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_legacy_attribution_consents_immutable BEFORE DELETE OR UPDATE ON public.personal_legacy_attribution_consents FOR EACH ROW EXECUTE FUNCTION public.reject_personal_legacy_attribution_consents_mutation();


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_legacy_attribution_consents_no_truncate BEFORE TRUNCATE ON public.personal_legacy_attribution_consents FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_legacy_attribution_consents_mutation();


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_legacy_attribution_consents_validate BEFORE INSERT ON public.personal_legacy_attribution_consents FOR EACH ROW EXECUTE FUNCTION public.check_personal_legacy_attribution_consent();


--
-- Name: personal_legacy_attributions personal_legacy_attributions_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_legacy_attributions_immutable BEFORE DELETE OR UPDATE ON public.personal_legacy_attributions FOR EACH ROW EXECUTE FUNCTION public.reject_personal_legacy_attributions_mutation();


--
-- Name: personal_legacy_attributions personal_legacy_attributions_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_legacy_attributions_no_truncate BEFORE TRUNCATE ON public.personal_legacy_attributions FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_legacy_attributions_mutation();


--
-- Name: personal_legacy_attributions personal_legacy_attributions_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_legacy_attributions_validate BEFORE INSERT ON public.personal_legacy_attributions FOR EACH ROW EXECUTE FUNCTION public.check_personal_legacy_attribution_review();


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_billing_incidents_immutable BEFORE DELETE OR UPDATE ON public.personal_llm_billing_incidents FOR EACH ROW EXECUTE FUNCTION public.reject_personal_llm_billing_incidents_mutation();


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_billing_incidents_no_truncate BEFORE TRUNCATE ON public.personal_llm_billing_incidents FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_llm_billing_incidents_mutation();


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_billing_incidents_validate BEFORE INSERT ON public.personal_llm_billing_incidents FOR EACH ROW EXECUTE FUNCTION public.check_personal_llm_billing_incident();


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_bound_policies_immutable BEFORE DELETE OR UPDATE ON public.personal_llm_bound_policies FOR EACH ROW EXECUTE FUNCTION public.reject_personal_llm_bound_policies_mutation();


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_bound_policies_no_truncate BEFORE TRUNCATE ON public.personal_llm_bound_policies FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_llm_bound_policies_mutation();


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_bound_policies_validate BEFORE INSERT ON public.personal_llm_bound_policies FOR EACH ROW EXECUTE FUNCTION public.check_personal_llm_bound_policy();


--
-- Name: personal_llm_dispatches personal_llm_dispatches_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_dispatches_immutable BEFORE DELETE OR UPDATE ON public.personal_llm_dispatches FOR EACH ROW EXECUTE FUNCTION public.reject_personal_llm_dispatches_mutation();


--
-- Name: personal_llm_dispatches personal_llm_dispatches_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_dispatches_no_truncate BEFORE TRUNCATE ON public.personal_llm_dispatches FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_llm_dispatches_mutation();


--
-- Name: personal_llm_dispatches personal_llm_dispatches_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_dispatches_validate BEFORE INSERT ON public.personal_llm_dispatches FOR EACH ROW EXECUTE FUNCTION public.check_personal_llm_dispatch_account();


--
-- Name: personal_llm_ledger_entries personal_llm_ledger_entries_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_ledger_entries_immutable BEFORE DELETE OR UPDATE ON public.personal_llm_ledger_entries FOR EACH ROW EXECUTE FUNCTION public.reject_personal_llm_ledger_entries_mutation();


--
-- Name: personal_llm_ledger_entries personal_llm_ledger_entries_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_ledger_entries_no_truncate BEFORE TRUNCATE ON public.personal_llm_ledger_entries FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_llm_ledger_entries_mutation();


--
-- Name: personal_llm_ledger_entries personal_llm_ledger_entries_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_ledger_entries_validate BEFORE INSERT ON public.personal_llm_ledger_entries FOR EACH ROW EXECUTE FUNCTION public.check_personal_llm_ledger_entry();


--
-- Name: personal_llm_reservation_states personal_llm_reservation_states_event_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_reservation_states_event_validate BEFORE INSERT OR UPDATE ON public.personal_llm_reservation_states FOR EACH ROW EXECUTE FUNCTION public.check_personal_llm_reservation_state_event();


--
-- Name: personal_llm_reservations personal_llm_reservations_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_reservations_immutable BEFORE DELETE OR UPDATE ON public.personal_llm_reservations FOR EACH ROW EXECUTE FUNCTION public.reject_personal_llm_reservations_mutation();


--
-- Name: personal_llm_reservations personal_llm_reservations_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_reservations_no_truncate BEFORE TRUNCATE ON public.personal_llm_reservations FOR EACH STATEMENT EXECUTE FUNCTION public.reject_personal_llm_reservations_mutation();


--
-- Name: personal_llm_reservations personal_llm_reservations_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER personal_llm_reservations_validate BEFORE INSERT ON public.personal_llm_reservations FOR EACH ROW EXECUTE FUNCTION public.check_personal_llm_reservation();


--
-- Name: social_sources preserve_source_lane; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER preserve_source_lane BEFORE INSERT OR UPDATE OF owner_task_id, owner_card_id, lane_private, is_active ON public.social_sources FOR EACH ROW EXECUTE FUNCTION public.preserve_source_lane();


--
-- Name: morning_brief_writers protect_brief_writer_history; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER protect_brief_writer_history BEFORE DELETE OR UPDATE ON public.morning_brief_writers FOR EACH ROW EXECUTE FUNCTION public.protect_brief_writer_history();


--
-- Name: morning_brief_writers protect_brief_writer_history_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER protect_brief_writer_history_truncate BEFORE TRUNCATE ON public.morning_brief_writers FOR EACH STATEMENT EXECUTE FUNCTION public.protect_brief_writer_history_truncate();


--
-- Name: service_plan_backfill_resolutions service_plan_backfill_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER service_plan_backfill_immutable BEFORE DELETE OR UPDATE ON public.service_plan_backfill_resolutions FOR EACH ROW EXECUTE FUNCTION public.service_plan_policy_immutable();


--
-- Name: service_plan_backfill_resolutions service_plan_backfill_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER service_plan_backfill_no_truncate BEFORE TRUNCATE ON public.service_plan_backfill_resolutions FOR EACH STATEMENT EXECUTE FUNCTION public.service_plan_policy_immutable();


--
-- Name: service_plan_policies service_plan_policy_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER service_plan_policy_immutable BEFORE DELETE OR UPDATE ON public.service_plan_policies FOR EACH ROW EXECUTE FUNCTION public.service_plan_policy_immutable();


--
-- Name: service_plan_policies service_plan_policy_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER service_plan_policy_no_truncate BEFORE TRUNCATE ON public.service_plan_policies FOR EACH STATEMENT EXECUTE FUNCTION public.service_plan_policy_immutable();


--
-- Name: task_billing_payers task_billing_payers_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER task_billing_payers_immutable BEFORE DELETE OR UPDATE ON public.task_billing_payers FOR EACH ROW EXECUTE FUNCTION public.reject_task_billing_payers_mutation();


--
-- Name: task_billing_payers task_billing_payers_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER task_billing_payers_no_truncate BEFORE TRUNCATE ON public.task_billing_payers FOR EACH STATEMENT EXECUTE FUNCTION public.reject_task_billing_payers_mutation();


--
-- Name: task_billing_payers task_billing_payers_validate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER task_billing_payers_validate BEFORE INSERT ON public.task_billing_payers FOR EACH ROW EXECUTE FUNCTION public.check_task_billing_payer_consent();


--
-- Name: workspace_offboarding_events workspace_offboarding_events_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER workspace_offboarding_events_immutable BEFORE DELETE OR UPDATE ON public.workspace_offboarding_events FOR EACH ROW EXECUTE FUNCTION public.guard_workspace_offboarding_mutation();


--
-- Name: workspace_offboarding_events workspace_offboarding_events_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER workspace_offboarding_events_no_truncate BEFORE TRUNCATE ON public.workspace_offboarding_events FOR EACH STATEMENT EXECUTE FUNCTION public.guard_workspace_offboarding_mutation();


--
-- Name: agent_feedback agent_feedback_message_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_feedback
    ADD CONSTRAINT agent_feedback_message_id_fkey FOREIGN KEY (message_id) REFERENCES public.agent_messages(id) ON DELETE SET NULL;


--
-- Name: agent_feedback agent_feedback_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_feedback
    ADD CONSTRAINT agent_feedback_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;


--
-- Name: agent_feedback agent_feedback_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_feedback
    ADD CONSTRAINT agent_feedback_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: agent_memory agent_memory_evidence_message_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory
    ADD CONSTRAINT agent_memory_evidence_message_id_fkey FOREIGN KEY (evidence_message_id) REFERENCES public.agent_messages(id) ON DELETE SET NULL;


--
-- Name: agent_memory agent_memory_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory
    ADD CONSTRAINT agent_memory_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: agent_messages agent_messages_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT agent_messages_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;


--
-- Name: agent_messages agent_messages_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_messages
    ADD CONSTRAINT agent_messages_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: agent_sessions agent_sessions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT agent_sessions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: ai_analytics ai_analytics_parent_analysis_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ai_analytics
    ADD CONSTRAINT ai_analytics_parent_analysis_id_fkey FOREIGN KEY (parent_analysis_id) REFERENCES public.ai_analytics(id) ON DELETE SET NULL;


--
-- Name: ai_analytics ai_analytics_source_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ai_analytics
    ADD CONSTRAINT ai_analytics_source_id_fkey FOREIGN KEY (source_id) REFERENCES public.social_sources(id) ON DELETE CASCADE;


--
-- Name: ai_analytics ai_analytics_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ai_analytics
    ADD CONSTRAINT ai_analytics_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: analyzed_content_receipts analyzed_content_receipts_analytics_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts
    ADD CONSTRAINT analyzed_content_receipts_analytics_id_fkey FOREIGN KEY (analytics_id) REFERENCES public.ai_analytics(id) ON DELETE SET NULL;


--
-- Name: analyzed_content_receipts analyzed_content_receipts_scenario_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts
    ADD CONSTRAINT analyzed_content_receipts_scenario_id_fkey FOREIGN KEY (scenario_id) REFERENCES public.agent_scenarios(id) ON DELETE SET NULL;


--
-- Name: analyzed_content_receipts analyzed_content_receipts_source_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts
    ADD CONSTRAINT analyzed_content_receipts_source_id_fkey FOREIGN KEY (source_id) REFERENCES public.social_sources(id) ON DELETE CASCADE;


--
-- Name: analyzed_content_receipts analyzed_content_receipts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.analyzed_content_receipts
    ADD CONSTRAINT analyzed_content_receipts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: bot_actions bot_actions_agent_scenario_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT bot_actions_agent_scenario_id_fkey FOREIGN KEY (agent_scenario_id) REFERENCES public.agent_scenarios(id) ON DELETE SET NULL;


--
-- Name: bot_actions bot_actions_analytics_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT bot_actions_analytics_id_fkey FOREIGN KEY (analytics_id) REFERENCES public.ai_analytics(id) ON DELETE SET NULL;


--
-- Name: bot_actions bot_actions_confirmed_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT bot_actions_confirmed_by_fkey FOREIGN KEY (confirmed_by) REFERENCES public.tenant_users(id) ON DELETE SET NULL;


--
-- Name: bot_actions bot_actions_source_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT bot_actions_source_id_fkey FOREIGN KEY (source_id) REFERENCES public.social_sources(id) ON DELETE SET NULL;


--
-- Name: bot_actions bot_actions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT bot_actions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: agent_scenarios bot_scenarios_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_scenarios
    ADD CONSTRAINT bot_scenarios_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: business_command_targets business_command_targets_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_command_targets
    ADD CONSTRAINT business_command_targets_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: business_commands business_commands_actor_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands
    ADD CONSTRAINT business_commands_actor_user_id_fkey FOREIGN KEY (actor_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: business_commands business_commands_approved_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands
    ADD CONSTRAINT business_commands_approved_user_id_fkey FOREIGN KEY (approved_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: business_commands business_commands_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_commands
    ADD CONSTRAINT business_commands_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: calendar_choices calendar_choices_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices
    ADD CONSTRAINT calendar_choices_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.workspace_connections(id) ON DELETE SET NULL;


--
-- Name: calendar_choices calendar_choices_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices
    ADD CONSTRAINT calendar_choices_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: calendar_choices calendar_choices_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices
    ADD CONSTRAINT calendar_choices_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: calendar_choices calendar_choices_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_choices
    ADD CONSTRAINT calendar_choices_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: calendar_events calendar_events_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT calendar_events_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.planner_tasks(id) ON DELETE SET NULL;


--
-- Name: calendar_events calendar_events_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT calendar_events_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: calendar_events calendar_events_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT calendar_events_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.planner_tasks(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: case_comparison_revisions case_comparison_revisions_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.case_comparison_revisions
    ADD CONSTRAINT case_comparison_revisions_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: case_comparison_revisions case_comparison_revisions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.case_comparison_revisions
    ADD CONSTRAINT case_comparison_revisions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: collected_items collected_items_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collected_items
    ADD CONSTRAINT collected_items_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: collection_candidates collection_candidates_source_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_candidates
    ADD CONSTRAINT collection_candidates_source_id_fkey FOREIGN KEY (source_id) REFERENCES public.social_sources(id) ON DELETE SET NULL;


--
-- Name: collection_candidates collection_candidates_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_candidates
    ADD CONSTRAINT collection_candidates_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: collection_lane_runs collection_lane_runs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_lane_runs
    ADD CONSTRAINT collection_lane_runs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: collection_seen collection_seen_source_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_seen
    ADD CONSTRAINT collection_seen_source_id_fkey FOREIGN KEY (source_id) REFERENCES public.social_sources(id) ON DELETE CASCADE;


--
-- Name: collection_seen collection_seen_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.collection_seen
    ADD CONSTRAINT collection_seen_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: contact_channel_stats contact_channel_stats_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_channel_stats
    ADD CONSTRAINT contact_channel_stats_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: contact_consents contact_consents_tenant_id_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_consents
    ADD CONSTRAINT contact_consents_tenant_id_contact_id_fkey FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: contact_consents contact_consents_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_consents
    ADD CONSTRAINT contact_consents_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: contact_identities contact_identities_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_identities
    ADD CONSTRAINT contact_identities_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: contact_identities contact_identities_tenant_id_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_identities
    ADD CONSTRAINT contact_identities_tenant_id_contact_id_fkey FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: contact_identities contact_identities_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_identities
    ADD CONSTRAINT contact_identities_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: contact_merge_journal contact_merge_journal_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_merge_journal
    ADD CONSTRAINT contact_merge_journal_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: contact_merge_journal contact_merge_journal_tenant_id_source_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_merge_journal
    ADD CONSTRAINT contact_merge_journal_tenant_id_source_contact_id_fkey FOREIGN KEY (tenant_id, source_contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: contact_merge_journal contact_merge_journal_tenant_id_target_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_merge_journal
    ADD CONSTRAINT contact_merge_journal_tenant_id_target_contact_id_fkey FOREIGN KEY (tenant_id, target_contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: contacts contacts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contacts
    ADD CONSTRAINT contacts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: contacts contacts_tenant_id_merged_into_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contacts
    ADD CONSTRAINT contacts_tenant_id_merged_into_id_fkey FOREIGN KEY (tenant_id, merged_into_id) REFERENCES public.contacts(tenant_id, id);


--
-- Name: crm_entities crm_entities_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities
    ADD CONSTRAINT crm_entities_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: digest_runs digest_runs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_runs
    ADD CONSTRAINT digest_runs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: digest_subscription_batches digest_subscription_batches_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_batches
    ADD CONSTRAINT digest_subscription_batches_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.digest_runs(id);


--
-- Name: digest_subscription_batches digest_subscription_batches_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_batches
    ADD CONSTRAINT digest_subscription_batches_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: digest_subscription_batches digest_subscription_batches_tenant_id_subscription_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_batches
    ADD CONSTRAINT digest_subscription_batches_tenant_id_subscription_id_fkey FOREIGN KEY (tenant_id, subscription_id) REFERENCES public.digest_subscriptions(tenant_id, id) ON DELETE CASCADE;


--
-- Name: digest_subscription_occurrences digest_subscription_occurrences_tenant_id_subscription_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscription_occurrences
    ADD CONSTRAINT digest_subscription_occurrences_tenant_id_subscription_id_fkey FOREIGN KEY (tenant_id, subscription_id) REFERENCES public.digest_subscriptions(tenant_id, id) ON DELETE CASCADE;


--
-- Name: digest_subscriptions digest_subscriptions_creator_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT digest_subscriptions_creator_id_fkey FOREIGN KEY (creator_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: digest_subscriptions digest_subscriptions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT digest_subscriptions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: digest_subscriptions digest_subscriptions_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.digest_subscriptions
    ADD CONSTRAINT digest_subscriptions_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: document_approvals document_approvals_approver_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT document_approvals_approver_user_id_fkey FOREIGN KEY (approver_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: document_approvals document_approvals_requester_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT document_approvals_requester_user_id_fkey FOREIGN KEY (requester_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: document_approvals document_approvals_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT document_approvals_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: document_revisions document_revisions_tenant_id_document_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT document_revisions_tenant_id_document_id_fkey FOREIGN KEY (tenant_id, document_id) REFERENCES public.knowledge_documents(tenant_id, id) ON DELETE CASCADE;


--
-- Name: document_revisions document_revisions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT document_revisions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: document_templates document_templates_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_templates
    ADD CONSTRAINT document_templates_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: entitlement_usage entitlement_usage_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entitlement_usage
    ADD CONSTRAINT entitlement_usage_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_catalog_objects file_catalog_objects_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_objects
    ADD CONSTRAINT file_catalog_objects_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: file_catalog_objects file_catalog_objects_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_objects
    ADD CONSTRAINT file_catalog_objects_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_catalog_observations file_catalog_observations_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_observations
    ADD CONSTRAINT file_catalog_observations_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_catalog_observations file_catalog_observations_tenant_id_object_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_observations
    ADD CONSTRAINT file_catalog_observations_tenant_id_object_id_fkey FOREIGN KEY (tenant_id, object_id) REFERENCES public.file_catalog_objects(tenant_id, id) ON DELETE CASCADE;


--
-- Name: file_catalog_scans file_catalog_scans_actor_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_scans
    ADD CONSTRAINT file_catalog_scans_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: file_catalog_scans file_catalog_scans_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_scans
    ADD CONSTRAINT file_catalog_scans_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: file_catalog_scans file_catalog_scans_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_catalog_scans
    ADD CONSTRAINT file_catalog_scans_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_insight_attempts file_insight_attempts_object_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_attempts
    ADD CONSTRAINT file_insight_attempts_object_id_fkey FOREIGN KEY (object_id) REFERENCES public.file_insight_object_states(object_id) ON DELETE CASCADE;


--
-- Name: file_insight_attempts file_insight_attempts_owner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_attempts
    ADD CONSTRAINT file_insight_attempts_owner_id_fkey FOREIGN KEY (owner_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: file_insight_attempts file_insight_attempts_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_attempts
    ADD CONSTRAINT file_insight_attempts_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.file_insight_mounts(tenant_id, connection_id) ON DELETE CASCADE;


--
-- Name: file_insight_attempts file_insight_attempts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_attempts
    ADD CONSTRAINT file_insight_attempts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_insight_mounts file_insight_mounts_owner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_mounts
    ADD CONSTRAINT file_insight_mounts_owner_id_fkey FOREIGN KEY (owner_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: file_insight_mounts file_insight_mounts_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_mounts
    ADD CONSTRAINT file_insight_mounts_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: file_insight_mounts file_insight_mounts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_mounts
    ADD CONSTRAINT file_insight_mounts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_insight_object_states file_insight_object_states_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_object_states
    ADD CONSTRAINT file_insight_object_states_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.file_insight_mounts(tenant_id, connection_id) ON DELETE CASCADE;


--
-- Name: file_insight_object_states file_insight_object_states_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_object_states
    ADD CONSTRAINT file_insight_object_states_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: file_insight_object_states file_insight_object_states_tenant_id_object_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_insight_object_states
    ADD CONSTRAINT file_insight_object_states_tenant_id_object_id_fkey FOREIGN KEY (tenant_id, object_id) REFERENCES public.file_catalog_objects(tenant_id, id) ON DELETE CASCADE;


--
-- Name: file_private_insights file_private_insights_attempt_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT file_private_insights_attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES public.file_insight_attempts(id) ON DELETE CASCADE;


--
-- Name: file_private_insights file_private_insights_object_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT file_private_insights_object_id_fkey FOREIGN KEY (object_id) REFERENCES public.file_catalog_objects(id) ON DELETE CASCADE;


--
-- Name: file_private_insights file_private_insights_owner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT file_private_insights_owner_id_fkey FOREIGN KEY (owner_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: file_private_insights file_private_insights_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT file_private_insights_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.file_insight_mounts(tenant_id, connection_id) ON DELETE CASCADE;


--
-- Name: file_private_insights file_private_insights_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_private_insights
    ADD CONSTRAINT file_private_insights_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: action_audit_events fk_action_audit_events_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.action_audit_events
    ADD CONSTRAINT fk_action_audit_events_tenant FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: agent_memory fk_agent_memory_user_id_users; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory
    ADD CONSTRAINT fk_agent_memory_user_id_users FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: document_approvals fk_approval_document; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT fk_approval_document FOREIGN KEY (tenant_id, document_id) REFERENCES public.knowledge_documents(tenant_id, id) ON DELETE CASCADE;


--
-- Name: document_approvals fk_approval_revision; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_approvals
    ADD CONSTRAINT fk_approval_revision FOREIGN KEY (tenant_id, document_id, revision_id) REFERENCES public.document_revisions(tenant_id, document_id, id) ON DELETE CASCADE;


--
-- Name: bot_actions fk_bot_actions_approved_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bot_actions
    ADD CONSTRAINT fk_bot_actions_approved_user FOREIGN KEY (approved_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: agent_scenarios fk_bot_scenarios_image_llm_model; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_scenarios
    ADD CONSTRAINT fk_bot_scenarios_image_llm_model FOREIGN KEY (image_llm_model_id) REFERENCES public.llm_models(id) ON DELETE SET NULL;


--
-- Name: agent_scenarios fk_bot_scenarios_text_llm_model; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_scenarios
    ADD CONSTRAINT fk_bot_scenarios_text_llm_model FOREIGN KEY (text_llm_model_id) REFERENCES public.llm_models(id) ON DELETE SET NULL;


--
-- Name: agent_scenarios fk_bot_scenarios_video_llm_model; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_scenarios
    ADD CONSTRAINT fk_bot_scenarios_video_llm_model FOREIGN KEY (video_llm_model_id) REFERENCES public.llm_models(id) ON DELETE SET NULL;


--
-- Name: business_command_targets fk_business_command_target_command; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_command_targets
    ADD CONSTRAINT fk_business_command_target_command FOREIGN KEY (tenant_id, command_id) REFERENCES public.business_commands(tenant_id, id) ON DELETE CASCADE;


--
-- Name: calendar_events fk_calendar_event_source; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.calendar_events
    ADD CONSTRAINT fk_calendar_event_source FOREIGN KEY (tenant_id, source_object_id) REFERENCES public.source_objects(tenant_id, id) ON DELETE CASCADE;


--
-- Name: case_comparison_revisions fk_case_comparison_evidence; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.case_comparison_revisions
    ADD CONSTRAINT fk_case_comparison_evidence FOREIGN KEY (tenant_id, case_evidence_id) REFERENCES public.knowledge_snippets(tenant_id, id) ON DELETE CASCADE;


--
-- Name: contact_channel_stats fk_contact_channel_stats_contact; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.contact_channel_stats
    ADD CONSTRAINT fk_contact_channel_stats_contact FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: crm_entities fk_crm_entities_connection; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities
    ADD CONSTRAINT fk_crm_entities_connection FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: crm_entities fk_crm_entities_contact; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_entities
    ADD CONSTRAINT fk_crm_entities_contact FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE SET NULL (contact_id);


--
-- Name: knowledge_documents fk_document_case_evidence_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT fk_document_case_evidence_tenant FOREIGN KEY (tenant_id, case_evidence_id) REFERENCES public.knowledge_snippets(tenant_id, id);


--
-- Name: knowledge_documents fk_document_contact_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT fk_document_contact_tenant FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id);


--
-- Name: knowledge_documents fk_document_current_revision; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT fk_document_current_revision FOREIGN KEY (tenant_id, id, current_revision_id) REFERENCES public.document_revisions(tenant_id, document_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: knowledge_documents fk_document_owner_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT fk_document_owner_user FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: greeting_history fk_greeting_history_command; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history
    ADD CONSTRAINT fk_greeting_history_command FOREIGN KEY (tenant_id, command_id) REFERENCES public.business_commands(tenant_id, id) ON DELETE SET NULL;


--
-- Name: greeting_history fk_greeting_history_contact; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history
    ADD CONSTRAINT fk_greeting_history_contact FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: jobs fk_job_task_run_scope; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT fk_job_task_run_scope FOREIGN KEY (tenant_id, task_run_id) REFERENCES public.task_runs(tenant_id, id) ON DELETE CASCADE;


--
-- Name: jobs fk_jobs_initiated_by_user_id_users; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT fk_jobs_initiated_by_user_id_users FOREIGN KEY (initiated_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_budget_reservations fk_llm_budget_reservations_day; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_reservations
    ADD CONSTRAINT fk_llm_budget_reservations_day FOREIGN KEY (tenant_id, utc_day) REFERENCES public.llm_budget_days(tenant_id, utc_day) ON DELETE RESTRICT;


--
-- Name: llm_catalogs fk_llm_catalogs_owner_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_catalogs
    ADD CONSTRAINT fk_llm_catalogs_owner_user FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_models fk_llm_model_provider_catalog; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_models
    ADD CONSTRAINT fk_llm_model_provider_catalog FOREIGN KEY (provider_id, catalog_id) REFERENCES public.llm_providers(id, catalog_id) ON DELETE CASCADE;


--
-- Name: llm_models fk_llm_models_owner_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_models
    ADD CONSTRAINT fk_llm_models_owner_user FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_providers fk_llm_provider_catalog; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_providers
    ADD CONSTRAINT fk_llm_provider_catalog FOREIGN KEY (catalog_id) REFERENCES public.llm_catalogs(id) ON DELETE RESTRICT;


--
-- Name: llm_providers fk_llm_providers_owner_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_providers
    ADD CONSTRAINT fk_llm_providers_owner_user FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_dispatch_reservation_events fk_llm_reservation_event_receipt; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_events
    ADD CONSTRAINT fk_llm_reservation_event_receipt FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: llm_dispatch_reservation_states fk_llm_reservation_state_receipt; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_reservation_states
    ADD CONSTRAINT fk_llm_reservation_state_receipt FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: llm_token_allowance_cycles fk_llm_token_allowance_cycle_holder; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_cycles
    ADD CONSTRAINT fk_llm_token_allowance_cycle_holder FOREIGN KEY (plan_holder_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_token_allowance_reservations fk_llm_token_allowance_reservation_cycle; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT fk_llm_token_allowance_reservation_cycle FOREIGN KEY (cycle_id, plan_holder_user_id, allowance_pool) REFERENCES public.llm_token_allowance_cycles(id, plan_holder_user_id, allowance_pool) ON DELETE RESTRICT;


--
-- Name: llm_token_allowance_reservations fk_llm_token_reservation_holder; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT fk_llm_token_reservation_holder FOREIGN KEY (plan_holder_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_token_allowance_reservations fk_llm_token_reservation_receipt; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT fk_llm_token_reservation_receipt FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: message_threads fk_message_threads_connection; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads
    ADD CONSTRAINT fk_message_threads_connection FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: message_threads fk_message_threads_contact; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads
    ADD CONSTRAINT fk_message_threads_contact FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE SET NULL (contact_id);


--
-- Name: notification_deliveries fk_notification_delivery_receipt; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT fk_notification_delivery_receipt FOREIGN KEY (notification_id, user_id) REFERENCES public.notification_receipts(notification_id, user_id) ON DELETE CASCADE;


--
-- Name: personal_llm_billing_incidents fk_personal_llm_billing_incident_day; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents
    ADD CONSTRAINT fk_personal_llm_billing_incident_day FOREIGN KEY (account_id, utc_day) REFERENCES public.personal_llm_budget_days(account_id, utc_day) ON DELETE RESTRICT;


--
-- Name: personal_llm_ledger_entries fk_personal_llm_ledger_entries_day; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries
    ADD CONSTRAINT fk_personal_llm_ledger_entries_day FOREIGN KEY (account_id, utc_day) REFERENCES public.personal_llm_budget_days(account_id, utc_day) ON DELETE RESTRICT;


--
-- Name: personal_llm_reservation_states fk_personal_llm_reservation_states_day; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states
    ADD CONSTRAINT fk_personal_llm_reservation_states_day FOREIGN KEY (account_id, utc_day) REFERENCES public.personal_llm_budget_days(account_id, utc_day) ON DELETE RESTRICT;


--
-- Name: personal_llm_reservation_states fk_personal_llm_reservation_states_reservation; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states
    ADD CONSTRAINT fk_personal_llm_reservation_states_reservation FOREIGN KEY (dispatch_id, account_id, utc_day) REFERENCES public.personal_llm_reservations(dispatch_id, account_id, utc_day) ON DELETE RESTRICT;


--
-- Name: personal_llm_reservations fk_personal_llm_reservations_day; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservations
    ADD CONSTRAINT fk_personal_llm_reservations_day FOREIGN KEY (account_id, utc_day) REFERENCES public.personal_llm_budget_days(account_id, utc_day) ON DELETE RESTRICT;


--
-- Name: plan_model_grants fk_plan_model_grant_model; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plan_model_grants
    ADD CONSTRAINT fk_plan_model_grant_model FOREIGN KEY (llm_model_id) REFERENCES public.llm_models(id) ON DELETE RESTRICT;


--
-- Name: planner_event_claims fk_planner_event_claim_run; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_claims
    ADD CONSTRAINT fk_planner_event_claim_run FOREIGN KEY (tenant_id, run_id, event_type, year) REFERENCES public.planner_event_runs(tenant_id, id, event_type, year) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_event_runs fk_planner_event_contact; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT fk_planner_event_contact FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_event_runs fk_planner_event_greeting_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT fk_planner_event_greeting_tenant FOREIGN KEY (tenant_id, greeting_task_id) REFERENCES public.planner_tasks(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_event_groups fk_planner_event_group_greeting_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT fk_planner_event_group_greeting_tenant FOREIGN KEY (tenant_id, greeting_task_id) REFERENCES public.planner_tasks(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_event_groups fk_planner_event_group_root_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT fk_planner_event_group_root_tenant FOREIGN KEY (tenant_id, root_task_id) REFERENCES public.planner_tasks(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_event_groups fk_planner_event_group_run; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT fk_planner_event_group_run FOREIGN KEY (tenant_id, run_id) REFERENCES public.planner_event_runs(tenant_id, id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_event_runs fk_planner_event_root_tenant; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT fk_planner_event_root_tenant FOREIGN KEY (tenant_id, root_task_id) REFERENCES public.planner_tasks(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_reminders fk_planner_reminder_task; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders
    ADD CONSTRAINT fk_planner_reminder_task FOREIGN KEY (tenant_id, task_id) REFERENCES public.planner_tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: provider_rate_budgets fk_rate_budget_tenant_connection; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.provider_rate_budgets
    ADD CONSTRAINT fk_rate_budget_tenant_connection FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: document_revisions fk_revision_author_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT fk_revision_author_user FOREIGN KEY (author_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: document_revisions fk_revision_decision_actor_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.document_revisions
    ADD CONSTRAINT fk_revision_decision_actor_user FOREIGN KEY (decision_actor_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: service_plan_backfill_resolutions fk_service_plan_backfill_policy; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_plan_backfill_resolutions
    ADD CONSTRAINT fk_service_plan_backfill_policy FOREIGN KEY (plan_code, policy_version) REFERENCES public.service_plan_policies(plan_code, policy_version) ON DELETE RESTRICT;


--
-- Name: social_sources fk_source_owner_card; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT fk_source_owner_card FOREIGN KEY (tenant_id, owner_card_id) REFERENCES public.tasks(tenant_id, id) ON DELETE SET NULL (owner_card_id);


--
-- Name: social_sources fk_sources_owner_user_id_users; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT fk_sources_owner_user_id_users FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: task_bindings fk_task_binding_source_scope; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_bindings
    ADD CONSTRAINT fk_task_binding_source_scope FOREIGN KEY (tenant_id, source_id) REFERENCES public.social_sources(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: task_chat_bindings fk_task_chat_binding_session_scope; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT fk_task_chat_binding_session_scope FOREIGN KEY (tenant_id, session_id) REFERENCES public.agent_sessions(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_chat_bindings fk_task_chat_binding_task_scope; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT fk_task_chat_binding_task_scope FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: tasks fk_tasks_paused_by_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT fk_tasks_paused_by_user FOREIGN KEY (paused_by_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: telegram_login_attempts fk_telegram_login_recovery; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT fk_telegram_login_recovery FOREIGN KEY (recovery_authorization_id) REFERENCES public.personal_connector_authorizations(id) ON DELETE CASCADE;


--
-- Name: tenant_invites fk_tenant_invites_workspace_role; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_invites
    ADD CONSTRAINT fk_tenant_invites_workspace_role FOREIGN KEY (role_id) REFERENCES public.workspace_roles(id) ON DELETE SET NULL;


--
-- Name: tenant_users fk_tenant_users_workspace_role; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_users
    ADD CONSTRAINT fk_tenant_users_workspace_role FOREIGN KEY (role_id) REFERENCES public.workspace_roles(id) ON DELETE SET NULL;


--
-- Name: tenants fk_tenants_agent_model_id; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT fk_tenants_agent_model_id FOREIGN KEY (agent_model_id) REFERENCES public.llm_models(id) ON DELETE SET NULL;


--
-- Name: tenants fk_tenants_plan_holder_user; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT fk_tenants_plan_holder_user FOREIGN KEY (plan_holder_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: thread_triage_decisions fk_thread_triage_decisions_thread; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.thread_triage_decisions
    ADD CONSTRAINT fk_thread_triage_decisions_thread FOREIGN KEY (tenant_id, thread_id) REFERENCES public.message_threads(tenant_id, id) ON DELETE CASCADE;


--
-- Name: unified_messages fk_unified_messages_connection; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT fk_unified_messages_connection FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: unified_messages fk_unified_messages_contact; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT fk_unified_messages_contact FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE SET NULL (contact_id);


--
-- Name: unified_messages fk_unified_messages_thread; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT fk_unified_messages_thread FOREIGN KEY (tenant_id, thread_id) REFERENCES public.message_threads(tenant_id, id) ON DELETE SET NULL;


--
-- Name: user_service_plans fk_user_service_plan_policy; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_service_plans
    ADD CONSTRAINT fk_user_service_plan_policy FOREIGN KEY (plan_code, policy_version) REFERENCES public.service_plan_policies(plan_code, policy_version) ON DELETE RESTRICT;


--
-- Name: workspace_authorization_grants fk_workspace_authorization_owner; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_authorization_grants
    ADD CONSTRAINT fk_workspace_authorization_owner FOREIGN KEY (authorization_id, owner_user_id) REFERENCES public.personal_connector_authorizations(id, owner_user_id) ON DELETE CASCADE;


--
-- Name: greeting_history greeting_history_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.greeting_history
    ADD CONSTRAINT greeting_history_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: jobs jobs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: knowledge_documents knowledge_documents_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_documents
    ADD CONSTRAINT knowledge_documents_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: knowledge_snippets knowledge_snippets_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_snippets
    ADD CONSTRAINT knowledge_snippets_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: legacy_task_ids legacy_task_ids_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.legacy_task_ids
    ADD CONSTRAINT legacy_task_ids_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: legacy_task_ids legacy_task_ids_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.legacy_task_ids
    ADD CONSTRAINT legacy_task_ids_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: llm_attempts llm_attempts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_attempts
    ADD CONSTRAINT llm_attempts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: llm_budget_days llm_budget_days_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_days
    ADD CONSTRAINT llm_budget_days_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: llm_budget_reservations llm_budget_reservations_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_reservations
    ADD CONSTRAINT llm_budget_reservations_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: llm_budget_reservations llm_budget_reservations_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_budget_reservations
    ADD CONSTRAINT llm_budget_reservations_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: llm_dispatch_receipts llm_dispatch_receipts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_dispatch_receipts
    ADD CONSTRAINT llm_dispatch_receipts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: llm_outcome_events llm_outcome_events_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_outcome_events
    ADD CONSTRAINT llm_outcome_events_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: llm_outcome_events llm_outcome_events_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_outcome_events
    ADD CONSTRAINT llm_outcome_events_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: llm_token_allowance_reservations llm_token_allowance_reservations_actor_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT llm_token_allowance_reservations_actor_user_id_fkey FOREIGN KEY (actor_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: llm_token_allowance_reservations llm_token_allowance_reservations_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.llm_token_allowance_reservations
    ADD CONSTRAINT llm_token_allowance_reservations_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: local_connector_pairings local_connector_pairings_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_pairings
    ADD CONSTRAINT local_connector_pairings_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: local_connector_pairings local_connector_pairings_tenant_id_device_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_pairings
    ADD CONSTRAINT local_connector_pairings_tenant_id_device_id_fkey FOREIGN KEY (tenant_id, device_id) REFERENCES public.local_connectors(tenant_id, id) ON DELETE CASCADE;


--
-- Name: local_connector_pairings local_connector_pairings_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_pairings
    ADD CONSTRAINT local_connector_pairings_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: local_connector_requests local_connector_requests_tenant_id_device_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_requests
    ADD CONSTRAINT local_connector_requests_tenant_id_device_id_fkey FOREIGN KEY (tenant_id, device_id) REFERENCES public.local_connectors(tenant_id, id) ON DELETE CASCADE;


--
-- Name: local_connector_requests local_connector_requests_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connector_requests
    ADD CONSTRAINT local_connector_requests_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: local_connectors local_connectors_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connectors
    ADD CONSTRAINT local_connectors_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: local_connectors local_connectors_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.local_connectors
    ADD CONSTRAINT local_connectors_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: maintenance_consents maintenance_consents_payer_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_consents
    ADD CONSTRAINT maintenance_consents_payer_user_id_fkey FOREIGN KEY (payer_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: maintenance_consents maintenance_consents_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_consents
    ADD CONSTRAINT maintenance_consents_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: maintenance_schedules maintenance_schedules_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_schedules
    ADD CONSTRAINT maintenance_schedules_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: message_threads message_threads_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.message_threads
    ADD CONSTRAINT message_threads_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: morning_brief_occurrences morning_brief_occurrences_tenant_id_settings_id_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_occurrences
    ADD CONSTRAINT morning_brief_occurrences_tenant_id_settings_id_user_id_fkey FOREIGN KEY (tenant_id, settings_id, user_id) REFERENCES public.morning_brief_settings(tenant_id, id, user_id) ON DELETE CASCADE;


--
-- Name: morning_brief_settings morning_brief_settings_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_settings
    ADD CONSTRAINT morning_brief_settings_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: morning_brief_settings morning_brief_settings_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_settings
    ADD CONSTRAINT morning_brief_settings_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: morning_brief_writers morning_brief_writers_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.morning_brief_writers
    ADD CONSTRAINT morning_brief_writers_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: notification_deliveries notification_deliveries_notification_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_notification_id_fkey FOREIGN KEY (notification_id) REFERENCES public.notifications(id) ON DELETE CASCADE;


--
-- Name: notification_deliveries notification_deliveries_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: notification_deliveries notification_deliveries_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: notification_preferences notification_preferences_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_preferences
    ADD CONSTRAINT notification_preferences_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: notification_receipts notification_receipts_notification_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_receipts
    ADD CONSTRAINT notification_receipts_notification_id_fkey FOREIGN KEY (notification_id) REFERENCES public.notifications(id) ON DELETE CASCADE;


--
-- Name: notification_receipts notification_receipts_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_receipts
    ADD CONSTRAINT notification_receipts_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: notifications notifications_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT notifications_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: onec_query_history onec_query_history_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.onec_query_history
    ADD CONSTRAINT onec_query_history_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.workspace_connections(id) ON DELETE CASCADE;


--
-- Name: onec_query_history onec_query_history_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.onec_query_history
    ADD CONSTRAINT onec_query_history_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: onec_query_history onec_query_history_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.onec_query_history
    ADD CONSTRAINT onec_query_history_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: outbox_attachment_refs outbox_attachment_refs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_attachment_refs
    ADD CONSTRAINT outbox_attachment_refs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: outbox_attachment_refs outbox_attachment_refs_tenant_id_outbox_message_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_attachment_refs
    ADD CONSTRAINT outbox_attachment_refs_tenant_id_outbox_message_id_fkey FOREIGN KEY (tenant_id, outbox_message_id) REFERENCES public.outbox_messages(tenant_id, id) ON DELETE CASCADE;


--
-- Name: outbox_messages outbox_messages_approved_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT outbox_messages_approved_by_fkey FOREIGN KEY (approved_by) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: outbox_messages outbox_messages_author_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT outbox_messages_author_id_fkey FOREIGN KEY (author_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: outbox_messages outbox_messages_tenant_id_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT outbox_messages_tenant_id_contact_id_fkey FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE RESTRICT;


--
-- Name: outbox_messages outbox_messages_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_messages
    ADD CONSTRAINT outbox_messages_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: outbox_reply_evidence outbox_reply_evidence_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_reply_evidence
    ADD CONSTRAINT outbox_reply_evidence_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: outbox_reply_evidence outbox_reply_evidence_tenant_id_inbound_message_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_reply_evidence
    ADD CONSTRAINT outbox_reply_evidence_tenant_id_inbound_message_id_fkey FOREIGN KEY (tenant_id, inbound_message_id) REFERENCES public.unified_messages(tenant_id, id) ON DELETE CASCADE;


--
-- Name: outbox_reply_evidence outbox_reply_evidence_tenant_id_outbox_message_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_reply_evidence
    ADD CONSTRAINT outbox_reply_evidence_tenant_id_outbox_message_id_fkey FOREIGN KEY (tenant_id, outbox_message_id) REFERENCES public.outbox_messages(tenant_id, id) ON DELETE CASCADE;


--
-- Name: outbox_reply_evidence outbox_reply_evidence_tenant_id_thread_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_reply_evidence
    ADD CONSTRAINT outbox_reply_evidence_tenant_id_thread_id_fkey FOREIGN KEY (tenant_id, thread_id) REFERENCES public.message_threads(tenant_id, id) ON DELETE CASCADE;


--
-- Name: outbox_targets outbox_targets_tenant_id_command_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT outbox_targets_tenant_id_command_id_fkey FOREIGN KEY (tenant_id, command_id) REFERENCES public.business_commands(tenant_id, id) ON DELETE RESTRICT;


--
-- Name: outbox_targets outbox_targets_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT outbox_targets_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE RESTRICT;


--
-- Name: outbox_targets outbox_targets_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT outbox_targets_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: outbox_targets outbox_targets_tenant_id_message_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbox_targets
    ADD CONSTRAINT outbox_targets_tenant_id_message_id_fkey FOREIGN KEY (tenant_id, message_id) REFERENCES public.outbox_messages(tenant_id, id) ON DELETE CASCADE;


--
-- Name: permissions permissions_new_model_type_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.permissions
    ADD CONSTRAINT permissions_new_model_type_id_fkey FOREIGN KEY (model_type_id) REFERENCES public.model_types(id);


--
-- Name: personal_billing_accounts personal_billing_accounts_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_accounts
    ADD CONSTRAINT personal_billing_accounts_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_billing_cutovers personal_billing_cutovers_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_cutovers
    ADD CONSTRAINT personal_billing_cutovers_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.personal_billing_accounts(id) ON DELETE RESTRICT;


--
-- Name: personal_billing_cutovers personal_billing_cutovers_reviewed_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_billing_cutovers
    ADD CONSTRAINT personal_billing_cutovers_reviewed_by_user_id_fkey FOREIGN KEY (reviewed_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_connector_authorizations personal_connector_authorizations_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_connector_authorizations
    ADD CONSTRAINT personal_connector_authorizations_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT personal_legacy_attribution_consents_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.personal_billing_accounts(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_attempt_key_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT personal_legacy_attribution_consents_attempt_key_fkey FOREIGN KEY (attempt_key) REFERENCES public.llm_attempts(attempt_key) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_consented_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT personal_legacy_attribution_consents_consented_by_user_id_fkey FOREIGN KEY (consented_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT personal_legacy_attribution_consents_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attribution_consents personal_legacy_attribution_consents_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attribution_consents
    ADD CONSTRAINT personal_legacy_attribution_consents_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.personal_billing_accounts(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_attempt_key_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_attempt_key_fkey FOREIGN KEY (attempt_key) REFERENCES public.llm_attempts(attempt_key) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_consent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_consent_id_fkey FOREIGN KEY (consent_id) REFERENCES public.personal_legacy_attribution_consents(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_consented_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_consented_by_user_id_fkey FOREIGN KEY (consented_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.llm_dispatch_receipts(dispatch_id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_reviewed_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_reviewed_by_user_id_fkey FOREIGN KEY (reviewed_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_legacy_attributions personal_legacy_attributions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_legacy_attributions
    ADD CONSTRAINT personal_legacy_attributions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents
    ADD CONSTRAINT personal_llm_billing_incidents_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.personal_billing_accounts(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents
    ADD CONSTRAINT personal_llm_billing_incidents_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.personal_llm_reservations(dispatch_id) ON DELETE RESTRICT;


--
-- Name: personal_llm_billing_incidents personal_llm_billing_incidents_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_billing_incidents
    ADD CONSTRAINT personal_llm_billing_incidents_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.llm_outcome_events(event_id) ON DELETE RESTRICT;


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_model_row_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_bound_policies
    ADD CONSTRAINT personal_llm_bound_policies_model_row_id_fkey FOREIGN KEY (model_row_id) REFERENCES public.llm_models(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_provider_row_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_bound_policies
    ADD CONSTRAINT personal_llm_bound_policies_provider_row_id_fkey FOREIGN KEY (provider_row_id) REFERENCES public.llm_providers(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_bound_policies personal_llm_bound_policies_reviewed_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_bound_policies
    ADD CONSTRAINT personal_llm_bound_policies_reviewed_by_user_id_fkey FOREIGN KEY (reviewed_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_budget_days personal_llm_budget_days_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_budget_days
    ADD CONSTRAINT personal_llm_budget_days_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.personal_billing_accounts(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_dispatches personal_llm_dispatches_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches
    ADD CONSTRAINT personal_llm_dispatches_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.personal_billing_accounts(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_dispatches personal_llm_dispatches_initiated_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches
    ADD CONSTRAINT personal_llm_dispatches_initiated_by_user_id_fkey FOREIGN KEY (initiated_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_dispatches personal_llm_dispatches_payer_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches
    ADD CONSTRAINT personal_llm_dispatches_payer_user_id_fkey FOREIGN KEY (payer_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_dispatches personal_llm_dispatches_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_dispatches
    ADD CONSTRAINT personal_llm_dispatches_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: personal_llm_ledger_entries personal_llm_ledger_entries_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries
    ADD CONSTRAINT personal_llm_ledger_entries_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.personal_llm_reservations(dispatch_id) ON DELETE RESTRICT;


--
-- Name: personal_llm_ledger_entries personal_llm_ledger_entries_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_ledger_entries
    ADD CONSTRAINT personal_llm_ledger_entries_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.llm_outcome_events(event_id) ON DELETE RESTRICT;


--
-- Name: personal_llm_reservation_states personal_llm_reservation_states_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states
    ADD CONSTRAINT personal_llm_reservation_states_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.personal_llm_reservations(dispatch_id) ON DELETE RESTRICT;


--
-- Name: personal_llm_reservation_states personal_llm_reservation_states_latest_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservation_states
    ADD CONSTRAINT personal_llm_reservation_states_latest_event_id_fkey FOREIGN KEY (latest_event_id) REFERENCES public.llm_outcome_events(event_id) ON DELETE RESTRICT;


--
-- Name: personal_llm_reservations personal_llm_reservations_dispatch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.personal_llm_reservations
    ADD CONSTRAINT personal_llm_reservations_dispatch_id_fkey FOREIGN KEY (dispatch_id) REFERENCES public.personal_llm_dispatches(dispatch_id) ON DELETE RESTRICT;


--
-- Name: planner_event_claims planner_event_claims_tenant_id_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_claims
    ADD CONSTRAINT planner_event_claims_tenant_id_contact_id_fkey FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) ON DELETE CASCADE;


--
-- Name: planner_event_claims planner_event_claims_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_claims
    ADD CONSTRAINT planner_event_claims_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: planner_event_groups planner_event_groups_greeting_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT planner_event_groups_greeting_task_id_fkey FOREIGN KEY (greeting_task_id) REFERENCES public.planner_tasks(id) ON DELETE SET NULL;


--
-- Name: planner_event_groups planner_event_groups_root_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT planner_event_groups_root_task_id_fkey FOREIGN KEY (root_task_id) REFERENCES public.planner_tasks(id) ON DELETE SET NULL;


--
-- Name: planner_event_groups planner_event_groups_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_groups
    ADD CONSTRAINT planner_event_groups_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: planner_event_runs planner_event_runs_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT planner_event_runs_contact_id_fkey FOREIGN KEY (contact_id) REFERENCES public.contacts(id) ON DELETE SET NULL;


--
-- Name: planner_event_runs planner_event_runs_greeting_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT planner_event_runs_greeting_task_id_fkey FOREIGN KEY (greeting_task_id) REFERENCES public.planner_tasks(id) ON DELETE SET NULL;


--
-- Name: planner_event_runs planner_event_runs_root_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT planner_event_runs_root_task_id_fkey FOREIGN KEY (root_task_id) REFERENCES public.planner_tasks(id) ON DELETE SET NULL;


--
-- Name: planner_event_runs planner_event_runs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_runs
    ADD CONSTRAINT planner_event_runs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: planner_event_settings planner_event_settings_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_settings
    ADD CONSTRAINT planner_event_settings_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: planner_event_settings planner_event_settings_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_event_settings
    ADD CONSTRAINT planner_event_settings_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: planner_reminders planner_reminders_notification_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders
    ADD CONSTRAINT planner_reminders_notification_id_fkey FOREIGN KEY (notification_id) REFERENCES public.notifications(id) ON DELETE SET NULL;


--
-- Name: planner_reminders planner_reminders_recipient_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders
    ADD CONSTRAINT planner_reminders_recipient_user_id_fkey FOREIGN KEY (recipient_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: planner_reminders planner_reminders_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_reminders
    ADD CONSTRAINT planner_reminders_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: planner_tasks planner_tasks_assignee_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_assignee_id_fkey FOREIGN KEY (assignee_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: planner_tasks planner_tasks_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_contact_id_fkey FOREIGN KEY (contact_id) REFERENCES public.contacts(id) ON DELETE SET NULL;


--
-- Name: planner_tasks planner_tasks_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: planner_tasks planner_tasks_tenant_id_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_tenant_id_contact_id_fkey FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_tasks planner_tasks_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: planner_tasks planner_tasks_tenant_id_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_tenant_id_parent_id_fkey FOREIGN KEY (tenant_id, parent_id) REFERENCES public.planner_tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: planner_tasks planner_tasks_tenant_id_previous_occurrence_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_tenant_id_previous_occurrence_id_fkey FOREIGN KEY (tenant_id, previous_occurrence_id) REFERENCES public.planner_tasks(tenant_id, id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;


--
-- Name: planner_tasks planner_tasks_tenant_id_series_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.planner_tasks
    ADD CONSTRAINT planner_tasks_tenant_id_series_id_fkey FOREIGN KEY (tenant_id, series_id) REFERENCES public.planner_tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: provider_rate_budgets provider_rate_budgets_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.provider_rate_budgets
    ADD CONSTRAINT provider_rate_budgets_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: role_permission role_permission_permission_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.role_permission
    ADD CONSTRAINT role_permission_permission_id_fkey FOREIGN KEY (permission_id) REFERENCES public.permissions(id);


--
-- Name: role_permission role_permission_role_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.role_permission
    ADD CONSTRAINT role_permission_role_id_fkey FOREIGN KEY (role_id) REFERENCES public.roles(id);


--
-- Name: source_objects source_objects_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_objects
    ADD CONSTRAINT source_objects_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) ON DELETE CASCADE;


--
-- Name: source_objects source_objects_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_objects
    ADD CONSTRAINT source_objects_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: social_sources sources_platform_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT sources_platform_id_fkey FOREIGN KEY (platform_id) REFERENCES public.platforms(id) ON DELETE CASCADE;


--
-- Name: social_sources sources_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.social_sources
    ADD CONSTRAINT sources_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_backfill_records task_backfill_records_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_records
    ADD CONSTRAINT task_backfill_records_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_backfill_records task_backfill_records_tenant_id_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_records
    ADD CONSTRAINT task_backfill_records_tenant_id_run_id_fkey FOREIGN KEY (tenant_id, run_id) REFERENCES public.task_backfill_runs(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_backfill_records task_backfill_records_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_records
    ADD CONSTRAINT task_backfill_records_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id);


--
-- Name: task_backfill_runs task_backfill_runs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_backfill_runs
    ADD CONSTRAINT task_backfill_runs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_billing_payers task_billing_payers_consented_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_billing_payers
    ADD CONSTRAINT task_billing_payers_consented_by_user_id_fkey FOREIGN KEY (consented_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: task_billing_payers task_billing_payers_payer_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_billing_payers
    ADD CONSTRAINT task_billing_payers_payer_user_id_fkey FOREIGN KEY (payer_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: task_billing_payers task_billing_payers_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_billing_payers
    ADD CONSTRAINT task_billing_payers_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE RESTRICT;


--
-- Name: task_bindings task_bindings_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_bindings
    ADD CONSTRAINT task_bindings_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.workspace_connections(id) ON DELETE SET NULL;


--
-- Name: task_bindings task_bindings_source_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_bindings
    ADD CONSTRAINT task_bindings_source_id_fkey FOREIGN KEY (source_id) REFERENCES public.social_sources(id) ON DELETE SET NULL;


--
-- Name: task_bindings task_bindings_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_bindings
    ADD CONSTRAINT task_bindings_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.workspace_connections(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: task_bindings task_bindings_tenant_id_task_id_revision_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_bindings
    ADD CONSTRAINT task_bindings_tenant_id_task_id_revision_fkey FOREIGN KEY (tenant_id, task_id, revision) REFERENCES public.task_plan_revisions(tenant_id, task_id, revision) ON DELETE CASCADE;


--
-- Name: task_chat_bindings task_chat_bindings_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT task_chat_bindings_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_chat_bindings task_chat_bindings_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_chat_bindings
    ADD CONSTRAINT task_chat_bindings_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: task_decision_links task_decision_links_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decision_links
    ADD CONSTRAINT task_decision_links_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_decision_links task_decision_links_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decision_links
    ADD CONSTRAINT task_decision_links_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_decisions task_decisions_reviewer_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decisions
    ADD CONSTRAINT task_decisions_reviewer_id_fkey FOREIGN KEY (reviewer_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: task_decisions task_decisions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decisions
    ADD CONSTRAINT task_decisions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_decisions task_decisions_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_decisions
    ADD CONSTRAINT task_decisions_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_effect_receipts task_effect_receipts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_effect_receipts
    ADD CONSTRAINT task_effect_receipts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_links task_links_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_links
    ADD CONSTRAINT task_links_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_links task_links_tenant_id_from_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_links
    ADD CONSTRAINT task_links_tenant_id_from_task_id_fkey FOREIGN KEY (tenant_id, from_task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_links task_links_tenant_id_to_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_links
    ADD CONSTRAINT task_links_tenant_id_to_task_id_fkey FOREIGN KEY (tenant_id, to_task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_notes task_notes_author_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_notes
    ADD CONSTRAINT task_notes_author_id_fkey FOREIGN KEY (author_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: task_notes task_notes_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_notes
    ADD CONSTRAINT task_notes_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_participants task_participants_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_participants
    ADD CONSTRAINT task_participants_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_participants task_participants_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_participants
    ADD CONSTRAINT task_participants_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: task_plan_revisions task_plan_revisions_scheduled_principal_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_plan_revisions
    ADD CONSTRAINT task_plan_revisions_scheduled_principal_id_fkey FOREIGN KEY (scheduled_principal_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: task_plan_revisions task_plan_revisions_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_plan_revisions
    ADD CONSTRAINT task_plan_revisions_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_runs task_runs_payer_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_payer_user_id_fkey FOREIGN KEY (payer_user_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: task_runs task_runs_principal_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_principal_id_fkey FOREIGN KEY (principal_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: task_runs task_runs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_runs task_runs_tenant_id_task_id_revision_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_tenant_id_task_id_revision_fkey FOREIGN KEY (tenant_id, task_id, revision) REFERENCES public.task_plan_revisions(tenant_id, task_id, revision) ON DELETE CASCADE;


--
-- Name: task_runs task_runs_tenant_id_task_id_trigger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_tenant_id_task_id_trigger_id_fkey FOREIGN KEY (tenant_id, task_id, trigger_id) REFERENCES public.task_triggers(tenant_id, task_id, id) ON DELETE CASCADE;


--
-- Name: task_source_links task_source_links_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_source_links
    ADD CONSTRAINT task_source_links_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_source_links task_source_links_tenant_id_source_object_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_source_links
    ADD CONSTRAINT task_source_links_tenant_id_source_object_id_fkey FOREIGN KEY (tenant_id, source_object_id) REFERENCES public.source_objects(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_source_links task_source_links_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_source_links
    ADD CONSTRAINT task_source_links_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: task_triggers task_triggers_principal_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers
    ADD CONSTRAINT task_triggers_principal_id_fkey FOREIGN KEY (principal_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: task_triggers task_triggers_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers
    ADD CONSTRAINT task_triggers_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: task_triggers task_triggers_tenant_id_task_id_revision_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_triggers
    ADD CONSTRAINT task_triggers_tenant_id_task_id_revision_fkey FOREIGN KEY (tenant_id, task_id, revision) REFERENCES public.task_plan_revisions(tenant_id, task_id, revision) ON DELETE CASCADE;


--
-- Name: tasks tasks_assignee_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_assignee_id_fkey FOREIGN KEY (assignee_id) REFERENCES public.users(id) ON DELETE SET NULL;


--
-- Name: tasks tasks_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_contact_id_fkey FOREIGN KEY (contact_id) REFERENCES public.contacts(id) ON DELETE SET NULL;


--
-- Name: tasks tasks_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: tasks tasks_tenant_id_contact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_tenant_id_contact_id_fkey FOREIGN KEY (tenant_id, contact_id) REFERENCES public.contacts(tenant_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: tasks tasks_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: tasks tasks_tenant_id_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_tenant_id_parent_id_fkey FOREIGN KEY (tenant_id, parent_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: tasks tasks_tenant_id_previous_occurrence_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_tenant_id_previous_occurrence_id_fkey FOREIGN KEY (tenant_id, previous_occurrence_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;


--
-- Name: tasks tasks_tenant_id_series_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_tenant_id_series_id_fkey FOREIGN KEY (tenant_id, series_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: telegram_login_attempts telegram_login_attempts_authorization_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT telegram_login_attempts_authorization_id_fkey FOREIGN KEY (authorization_id) REFERENCES public.personal_connector_authorizations(id) ON DELETE SET NULL;


--
-- Name: telegram_login_attempts telegram_login_attempts_grant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT telegram_login_attempts_grant_id_fkey FOREIGN KEY (grant_id) REFERENCES public.workspace_authorization_grants(id) ON DELETE SET NULL;


--
-- Name: telegram_login_attempts telegram_login_attempts_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT telegram_login_attempts_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: telegram_login_attempts telegram_login_attempts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_attempts
    ADD CONSTRAINT telegram_login_attempts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: telegram_login_request_keys telegram_login_request_keys_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.telegram_login_request_keys
    ADD CONSTRAINT telegram_login_request_keys_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: tenant_channels tenant_channels_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_channels
    ADD CONSTRAINT tenant_channels_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: tenant_invites tenant_invites_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_invites
    ADD CONSTRAINT tenant_invites_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: tenant_users tenant_users_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_users
    ADD CONSTRAINT tenant_users_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: tenant_users tenant_users_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_users
    ADD CONSTRAINT tenant_users_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: thread_triage_decisions thread_triage_decisions_decided_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.thread_triage_decisions
    ADD CONSTRAINT thread_triage_decisions_decided_by_user_id_fkey FOREIGN KEY (decided_by_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: thread_triage_decisions thread_triage_decisions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.thread_triage_decisions
    ADD CONSTRAINT thread_triage_decisions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: today_result_reads today_result_reads_tenant_id_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.today_result_reads
    ADD CONSTRAINT today_result_reads_tenant_id_run_id_fkey FOREIGN KEY (tenant_id, run_id) REFERENCES public.task_runs(tenant_id, id) ON DELETE CASCADE;


--
-- Name: today_result_reads today_result_reads_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.today_result_reads
    ADD CONSTRAINT today_result_reads_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: today_task_dispositions today_task_dispositions_tenant_id_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.today_task_dispositions
    ADD CONSTRAINT today_task_dispositions_tenant_id_task_id_fkey FOREIGN KEY (tenant_id, task_id) REFERENCES public.tasks(tenant_id, id) ON DELETE CASCADE;


--
-- Name: today_task_dispositions today_task_dispositions_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.today_task_dispositions
    ADD CONSTRAINT today_task_dispositions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: unified_messages unified_messages_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.unified_messages
    ADD CONSTRAINT unified_messages_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: user_credentials user_credentials_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials
    ADD CONSTRAINT user_credentials_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: user_service_plans user_service_plans_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_service_plans
    ADD CONSTRAINT user_service_plans_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: users users_role_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_role_id_fkey FOREIGN KEY (role_id) REFERENCES public.roles(id);


--
-- Name: web_research_quotas web_research_quotas_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.web_research_quotas
    ADD CONSTRAINT web_research_quotas_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: workspace_authorization_grants workspace_authorization_grants_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_authorization_grants
    ADD CONSTRAINT workspace_authorization_grants_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: workspace_connection_secrets workspace_connection_secrets_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connection_secrets
    ADD CONSTRAINT workspace_connection_secrets_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.workspace_connections(id) ON DELETE CASCADE;


--
-- Name: workspace_connections workspace_connections_owner_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connections
    ADD CONSTRAINT workspace_connections_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: workspace_connections workspace_connections_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_connections
    ADD CONSTRAINT workspace_connections_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: workspace_outbound_hosts workspace_outbound_hosts_approved_by_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_outbound_hosts
    ADD CONSTRAINT workspace_outbound_hosts_approved_by_user_id_fkey FOREIGN KEY (approved_by_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;


--
-- Name: workspace_outbound_hosts workspace_outbound_hosts_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_outbound_hosts
    ADD CONSTRAINT workspace_outbound_hosts_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;


--
-- Name: workspace_role_permission workspace_role_permission_permission_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_role_permission
    ADD CONSTRAINT workspace_role_permission_permission_id_fkey FOREIGN KEY (permission_id) REFERENCES public.permissions(id) ON DELETE CASCADE;


--
-- Name: workspace_role_permission workspace_role_permission_role_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_role_permission
    ADD CONSTRAINT workspace_role_permission_role_id_fkey FOREIGN KEY (role_id) REFERENCES public.workspace_roles(id) ON DELETE CASCADE;


--
-- PostgreSQL database dump complete
--

