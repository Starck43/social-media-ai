-- Test fixture only. Never imported by a migration or runtime.
-- The Python harness also verifies the private socket and data-directory root.
DO $$
BEGIN
    IF current_database() <> 't105_proof' OR inet_server_addr() IS NOT NULL
        OR current_setting('listen_addresses') <> ''
        OR (SELECT count(*) <> 1 OR count(*) FILTER (
                WHERE version_num = 'p22t105_vk_generation') <> 1
            FROM t12_drill.alembic_version)
        OR NOT EXISTS (
            SELECT 1 FROM pg_namespace
            WHERE nspname = 't12_drill'
              AND nspowner = (SELECT oid FROM pg_roles WHERE rolname = session_user)
              AND nspacl IS NOT NULL AND nspacl = acldefault('n', nspowner)
        )
    THEN RAISE EXCEPTION 'private synthetic T105 PostgreSQL target required';
    END IF;
END
$$;

CREATE ROLE t105_proof_keeper NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE t105_proof_finalizer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE t105_proof_issuer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE t105_proof_reviewer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE t105_proof_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;

CREATE SCHEMA t105_proof AUTHORIZATION t105_proof_keeper;
GRANT USAGE ON SCHEMA t105_proof TO
    t105_proof_finalizer, t105_proof_issuer, t105_proof_reviewer, t105_proof_worker;
GRANT USAGE ON SCHEMA t12_drill TO t105_proof_keeper;
GRANT SELECT (id, user_id, platform, kind, is_active, vk_search_generation),
    UPDATE (secret_encrypted) ON t12_drill.user_credentials TO t105_proof_keeper;
-- PostgreSQL requires an UPDATE column privilege to take a row-share lock.
-- The non-login function owner needs this only for locking, not membership mutation.
GRANT SELECT (tenant_id, user_id, is_active), UPDATE (is_active)
    ON t12_drill.tenant_users TO t105_proof_keeper;

SET LOCAL ROLE t105_proof_keeper;

CREATE TABLE t105_proof.records (
    id uuid PRIMARY KEY,
    tenant_id integer NOT NULL,
    owner_id integer NOT NULL,
    credential_id integer NOT NULL,
    pin jsonb NOT NULL CHECK (
        jsonb_typeof(pin) = 'object' AND
        pin ?& ARRAY['tenant_id', 'owner_id', 'credential_id', 'subject', 'app', 'method',
                     'policy_revision', 'effective_scopes', 'required_scopes'] AND
        pin -> 'tenant_id' = to_jsonb(tenant_id) AND
        pin -> 'owner_id' = to_jsonb(owner_id) AND
        pin -> 'credential_id' = to_jsonb(credential_id) AND
        pin ->> 'method' = 'newsfeed.search' AND
        pin -> 'effective_scopes' = '["fixture.scope"]'::jsonb AND
        pin -> 'required_scopes' = '["fixture.scope"]'::jsonb
    ),
    expires_at timestamptz NOT NULL,
    generation uuid,
    finalized_at timestamptz,
    issued_at timestamptz,
    reviewed_at timestamptz,
    used_at timestamptz,
    revoked_at timestamptz,
    CHECK ((generation IS NULL) = (finalized_at IS NULL)),
    CHECK (issued_at IS NULL OR finalized_at IS NOT NULL),
    CHECK (reviewed_at IS NULL OR issued_at IS NOT NULL),
    CHECK (used_at IS NULL OR reviewed_at IS NOT NULL)
);

-- A seeded fixture record is the mock transport outcome, *not* an OAuth receipt.
-- The authorized finalizer writes the actual candidate vault row normally and
-- persists the resulting generation with synthetic facts in this transaction.
CREATE FUNCTION t105_proof.finalize(target uuid, synthetic_ciphertext text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    fact t105_proof.records%ROWTYPE;
    new_generation uuid;
BEGIN
    IF session_user <> 't105_proof_finalizer' THEN RETURN false; END IF;
    SELECT * INTO fact FROM t105_proof.records WHERE id = target FOR UPDATE;
    IF NOT FOUND OR fact.finalized_at IS NOT NULL OR fact.revoked_at IS NOT NULL
        OR clock_timestamp() >= fact.expires_at
    THEN RETURN false;
    END IF;
    PERFORM 1 FROM t12_drill.tenant_users
    WHERE tenant_id = fact.tenant_id AND user_id = fact.owner_id AND is_active FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE t12_drill.user_credentials SET secret_encrypted = synthetic_ciphertext
    WHERE id = fact.credential_id AND user_id = fact.owner_id
      AND platform = 'vk' AND kind = 'user_token' AND is_active
    RETURNING vk_search_generation INTO new_generation;
    IF NOT FOUND THEN RETURN false; END IF;
    IF new_generation IS NULL THEN RAISE EXCEPTION 'fixture write did not produce a generation'; END IF;
    UPDATE t105_proof.records SET generation = new_generation, finalized_at = clock_timestamp() WHERE id = target;
    RETURN true;
END
$$;

-- One internal fixture procedure. role checks here are in addition to ACL checks
-- on function and table, and use the authenticated DB session, never an argument.
CREATE FUNCTION t105_proof.advance(target uuid, want jsonb, expected_generation uuid, step text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    fact t105_proof.records%ROWTYPE;
BEGIN
    IF step IS NULL OR NOT (
           (step = 'issue' AND session_user = 't105_proof_issuer')
        OR (step IN ('review', 'revoke') AND session_user = 't105_proof_reviewer')
        OR (step = 'consume' AND session_user = 't105_proof_worker')
    ) THEN RETURN false;
    END IF;
    SELECT * INTO fact FROM t105_proof.records WHERE id = target FOR UPDATE;
    IF NOT FOUND OR fact.finalized_at IS NULL OR fact.pin IS DISTINCT FROM want
        OR fact.generation IS DISTINCT FROM expected_generation OR fact.revoked_at IS NOT NULL
    THEN RETURN false;
    END IF;
    IF step = 'revoke' THEN
        UPDATE t105_proof.records SET revoked_at = clock_timestamp() WHERE id = target;
        RETURN true;
    END IF;
    PERFORM 1 FROM t12_drill.tenant_users
    WHERE tenant_id = fact.tenant_id AND user_id = fact.owner_id AND is_active FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM t12_drill.user_credentials
    WHERE id = fact.credential_id AND user_id = fact.owner_id AND vk_search_generation = fact.generation
      AND platform = 'vk' AND kind = 'user_token' AND is_active FOR SHARE;
    IF NOT FOUND OR clock_timestamp() >= fact.expires_at THEN RETURN false; END IF;
    CASE step
        WHEN 'issue' THEN
            UPDATE t105_proof.records SET issued_at = clock_timestamp()
            WHERE id = target AND issued_at IS NULL;
        WHEN 'review' THEN
            UPDATE t105_proof.records SET reviewed_at = clock_timestamp()
            WHERE id = target AND issued_at IS NOT NULL AND reviewed_at IS NULL;
        WHEN 'consume' THEN
            UPDATE t105_proof.records SET used_at = clock_timestamp()
            WHERE id = target AND reviewed_at IS NOT NULL AND used_at IS NULL;
        ELSE RETURN false;
    END CASE;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION t105_proof.finalize(uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION t105_proof.advance(uuid, jsonb, uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION t105_proof.finalize(uuid, text) TO t105_proof_finalizer;
GRANT EXECUTE ON FUNCTION t105_proof.advance(uuid, jsonb, uuid, text) TO
    t105_proof_issuer, t105_proof_reviewer, t105_proof_worker;
RESET ROLE;
