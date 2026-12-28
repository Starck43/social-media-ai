-- Disposable PostgreSQL 16 only. Run atomically in the guarded T105 fixture.
-- Append one simulated D1 reservation. No schedule changes, dispatch or real grants.
BEGIN;
DO $$
BEGIN
    IF current_database() <> 't105_history' OR current_setting('cluster_name') <> 't105_private_history'
       OR inet_server_addr() IS NOT NULL OR current_setting('listen_addresses') <> ''
       OR (SELECT version_num FROM test_schema.alembic_version) IS DISTINCT FROM '0005'
    THEN RAISE EXCEPTION 'isolated Initial 0005 rehearsal required';
    END IF;
END $$;

CREATE ROLE t105_clock LOGIN;
CREATE ROLE t105_accounting LOGIN;
CREATE ROLE t105_issuer LOGIN;
CREATE ROLE t105_reviewer LOGIN;
CREATE ROLE t105_operator LOGIN;
CREATE ROLE t105_broker NOLOGIN;
GRANT USAGE ON SCHEMA test_schema TO t105_clock, t105_accounting, t105_issuer,
    t105_reviewer, t105_operator, t105_broker;

-- A trusted schedule witness supplies the first unused UTC occurrence independently
-- of the run and disabled trigger. No updates, no guessing a missing next slot.
CREATE TABLE test_schema.t105_checkpoint (
    checkpoint uuid PRIMARY KEY,
    tenant_id integer NOT NULL,
    source_id integer NOT NULL UNIQUE,
    pin bytea NOT NULL UNIQUE,
    d0 timestamptz NOT NULL,
    d1 timestamptz NOT NULL CHECK (isfinite(d1) AND d1 > d0),
    first_unused boolean NOT NULL,
    subject_id bigint NOT NULL CHECK (subject_id > 0),
    app_id bigint NOT NULL CHECK (app_id > 0)
);
CREATE TABLE test_schema.t105_settlement (
    ledger_id uuid PRIMARY KEY,
    checkpoint uuid NOT NULL REFERENCES test_schema.t105_checkpoint,
    run_id integer NOT NULL,
    job_id integer NOT NULL,
    payer_id integer NOT NULL,
    item_id integer NOT NULL,
    state text NOT NULL CHECK (state IN ('unknown', 'settled')),
    charge_units integer NOT NULL
);
CREATE TABLE test_schema.t105_consent (
    generation uuid PRIMARY KEY,
    checkpoint uuid NOT NULL REFERENCES test_schema.t105_checkpoint,
    principal_id integer NOT NULL,
    subject_id bigint NOT NULL,
    app_id bigint NOT NULL,
    method text NOT NULL,
    scope text NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE test_schema.t105_decision (
    ticket uuid PRIMARY KEY,
    checkpoint uuid NOT NULL REFERENCES test_schema.t105_checkpoint,
    generation uuid NOT NULL REFERENCES test_schema.t105_consent,
    ledger_id uuid NOT NULL REFERENCES test_schema.t105_settlement,
    expires_at timestamptz NOT NULL
);
CREATE TABLE test_schema.t105_revoked (generation uuid PRIMARY KEY REFERENCES test_schema.t105_consent);
CREATE TABLE test_schema.t105_withdrawn (ticket uuid PRIMARY KEY REFERENCES test_schema.t105_decision);
CREATE TABLE test_schema.t105_reservation (
    checkpoint uuid PRIMARY KEY REFERENCES test_schema.t105_checkpoint,
    ticket uuid NOT NULL UNIQUE REFERENCES test_schema.t105_decision,
    trigger_id integer NOT NULL,
    occurrence_at timestamptz NOT NULL,
    UNIQUE (trigger_id, occurrence_at)
);
GRANT INSERT ON test_schema.t105_checkpoint TO t105_clock;
GRANT INSERT ON test_schema.t105_settlement TO t105_accounting;
GRANT INSERT ON test_schema.t105_consent, test_schema.t105_revoked TO t105_issuer;
GRANT INSERT ON test_schema.t105_decision, test_schema.t105_withdrawn TO t105_reviewer;

-- This restricted cohort has a single source, binding, scheduled run, attempt
-- and item. Bind the recorded tenure, exact plan and claim, never display data
-- cleared by ordinary compaction. A digest is a drift check, never consent.
CREATE VIEW test_schema.t105_history AS
SELECT s.tenant_id, s.id AS source_id, t.owner_user_id AS principal_id,
       g.id AS trigger_id, r.occurrence_at AS d0, r.id AS run_id, j.id AS job_id, i.id AS item_id,
       r.status = 'done' AND j.status = 'done' AND j.finished_at >= j.started_at
           AND j.locked_at IS NULL AND j.llm_cost IS NULL AS terminal,
       sha256(convert_to(jsonb_build_array(
           s.tenant_id, s.id, extract(epoch FROM s.created_at), s.external_id, s.params, s.platform_id,
           t.id, t.version, t.owner_user_id, m.id, m.role_id, p.revision, p.definition_encrypted, b.name,
           g.id, g.cron_expression, g.timezone_name, r.id, r.fingerprint, r.payer_user_id,
           j.id, j.attempts, extract(epoch FROM j.started_at), i.id, i.content_hash
       )::text, 'UTF8')) AS pin
FROM test_schema.social_sources s
JOIN test_schema.platforms v ON v.id = s.platform_id AND v.platform_type = 'vk' AND v.is_active
JOIN test_schema.tasks t ON t.tenant_id = s.tenant_id AND t.id = s.owner_card_id AND t.owner_user_id = s.owner_user_id
JOIN test_schema.tenants n ON n.id = t.tenant_id AND n.plan_holder_user_id = t.owner_user_id AND n.is_active
JOIN test_schema.users u ON u.id = t.owner_user_id AND u.is_active
JOIN test_schema.tenant_users m ON m.tenant_id = t.tenant_id AND m.user_id = u.id AND m.channel = 'web' AND m.is_active
JOIN test_schema.workspace_roles w ON w.id = m.role_id AND w.codename = 'owner'
JOIN test_schema.task_plan_revisions p ON p.tenant_id = t.tenant_id AND p.task_id = t.id AND p.scheduled_principal_id = u.id
JOIN test_schema.task_bindings b ON b.tenant_id = p.tenant_id AND b.task_id = t.id AND b.revision = p.revision
    AND b.kind = 'social_source' AND b.source_id = s.id
JOIN test_schema.task_triggers g ON g.tenant_id = p.tenant_id AND g.task_id = t.id AND g.revision = p.revision
    AND g.principal_id = u.id AND NOT g.enabled AND g.next_due_at IS NULL
    -- A disabled T165 search can still own a recovery window, even without a hold.
    AND g.search_from IS NULL AND g.search_hold IS NULL
JOIN test_schema.task_runs r ON r.tenant_id = p.tenant_id AND r.task_id = t.id AND r.revision = p.revision
    AND r.trigger_id = g.id AND r.principal_id = u.id AND r.payer_user_id = u.id
JOIN test_schema.jobs j ON j.tenant_id = r.tenant_id AND j.id = r.job_id AND j.task_run_id = r.id
    AND j.job_type = 'task.execute' AND j.attempts = 1 AND j.started_at IS NOT NULL
    AND j.initiated_by_user_id = r.principal_id
JOIN test_schema.collected_items i ON i.tenant_id = s.tenant_id AND i.source_id = s.id AND i.run_id = j.id
WHERE s.source_type = 'SEARCH' AND s.lane_private AND NOT s.is_active
    AND t.deleted_at IS NULL AND t.paused_at IS NULL AND t.status IN ('todo', 'in_progress')
    AND NOT EXISTS (SELECT FROM test_schema.task_plan_revisions x WHERE x.task_id = t.id AND x.revision > p.revision)
    AND NOT EXISTS (SELECT FROM test_schema.task_bindings x WHERE (x.source_id = s.id OR x.task_id = t.id)
                    AND (x.task_id, x.revision, x.name) <> (t.id, b.revision, b.name))
    AND NOT EXISTS (SELECT FROM test_schema.task_runs x WHERE x.task_id = t.id AND x.id <> r.id
                    AND (x.trigger_id IS NOT NULL OR x.status <> 'done' OR x.job_id IS NOT NULL))
    -- This witness covers only pre-batch history. A T166 cursor can outlive its Job,
    -- and even a completed batch has no attested settlement in this protocol.
    AND NOT EXISTS (SELECT FROM test_schema.task_search_batches x
                    WHERE x.run_id = r.id OR (x.tenant_id, x.task_id, x.revision) = (t.tenant_id, t.id, p.revision))
    AND NOT EXISTS (SELECT FROM test_schema.jobs x WHERE x.task_run_id = r.id AND x.id <> j.id)
    AND NOT EXISTS (SELECT FROM test_schema.collected_items x WHERE x.run_id = j.id AND x.id <> i.id)
    AND NOT EXISTS (SELECT FROM test_schema.task_effect_receipts x WHERE x.tenant_id = t.tenant_id
                    AND (x.task_id = t.id OR x.run_id = r.id OR x.job_id = j.id));

CREATE VIEW test_schema.t105_review AS
SELECT d.ticket, c.checkpoint, h.trigger_id, c.d1, d.expires_at AS decision_expiry, a.expires_at AS consent_expiry
FROM test_schema.t105_history h
JOIN test_schema.t105_checkpoint c USING (tenant_id, source_id, pin, d0)
JOIN test_schema.t105_settlement l ON l.checkpoint = c.checkpoint AND l.state = 'settled' AND l.charge_units = 0
    AND (l.run_id, l.job_id, l.item_id, l.payer_id) = (h.run_id, h.job_id, h.item_id, h.principal_id)
JOIN test_schema.t105_consent a ON a.checkpoint = c.checkpoint AND a.principal_id = h.principal_id
    AND a.subject_id = c.subject_id AND a.app_id = c.app_id AND a.method = 'newsfeed.search'
    AND a.scope = 'synthetic-private-search'
JOIN test_schema.t105_decision d ON d.checkpoint = c.checkpoint AND d.generation = a.generation AND d.ledger_id = l.ledger_id
WHERE h.terminal AND c.first_unused
    AND NOT EXISTS (SELECT FROM test_schema.t105_revoked x WHERE x.generation = a.generation)
    AND NOT EXISTS (SELECT FROM test_schema.t105_withdrawn x WHERE x.ticket = d.ticket)
    AND NOT EXISTS (SELECT FROM test_schema.t105_settlement x
                    WHERE x.checkpoint = c.checkpoint AND x.ledger_id <> l.ledger_id)
    AND NOT EXISTS (SELECT FROM test_schema.t105_consent x WHERE x.checkpoint = c.checkpoint
                    AND x.generation <> a.generation);

-- Any second generation fences the original checkpoint, even if later revoked.
-- EXCLUSIVE also conflicts with the ROW SHARE lock taken while arming
-- a trigger via SELECT FOR UPDATE, before the scheduler writes anything.
-- It recursively fences all inputs in this private cluster. UPDATE on an inherently non-updatable view permits that LOCK on PG16
-- without granting the broker UPDATE or SELECT on the underlying app tables.
GRANT SELECT, UPDATE ON test_schema.t105_review TO t105_broker;
GRANT INSERT ON test_schema.t105_reservation TO t105_broker;
CREATE FUNCTION test_schema.t105_reserve(requested uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF session_user <> 't105_operator' OR current_setting('transaction_isolation') <> 'read committed'
       OR current_database() <> 't105_history' OR current_setting('cluster_name') <> 't105_private_history'
       OR inet_server_addr() IS NOT NULL OR current_setting('listen_addresses') <> ''
    THEN RETURN false;
    END IF;
    LOCK TABLE test_schema.t105_review IN EXCLUSIVE MODE NOWAIT;
    INSERT INTO test_schema.t105_reservation (checkpoint, ticket, trigger_id, occurrence_at)
      SELECT checkpoint, ticket, trigger_id, d1 FROM test_schema.t105_review
      WHERE ticket = requested AND isfinite(decision_expiry) AND isfinite(consent_expiry)
        AND clock_timestamp() < least(decision_expiry, consent_expiry)
      ON CONFLICT DO NOTHING;
    RETURN FOUND;
EXCEPTION WHEN lock_not_available THEN RETURN false;
END $$;
ALTER FUNCTION test_schema.t105_reserve(uuid) OWNER TO t105_broker;
REVOKE ALL ON FUNCTION test_schema.t105_reserve(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION test_schema.t105_reserve(uuid) TO t105_operator;
COMMIT;
