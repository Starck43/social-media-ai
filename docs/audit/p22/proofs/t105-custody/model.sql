-- Test model only. Bootstrap exclusively via run.sh in its disposable database.
BEGIN;
CREATE ROLE model_definer NOLOGIN;
CREATE ROLE model_operator_a LOGIN;
CREATE ROLE model_operator_b LOGIN;
CREATE ROLE model_app_a LOGIN;
CREATE ROLE model_reviewer_a LOGIN;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA lane_data;
CREATE SCHEMA lane_api AUTHORIZATION model_definer;
REVOKE ALL ON SCHEMA lane_data, lane_api FROM PUBLIC;
GRANT USAGE ON SCHEMA lane_data TO model_definer;
GRANT USAGE ON SCHEMA lane_api TO model_operator_a, model_operator_b, model_app_a, model_reviewer_a;
ALTER DEFAULT PRIVILEGES FOR ROLE model_definer REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE TABLE lane_data.actors (
    login name PRIMARY KEY, tenant integer NOT NULL, kind text NOT NULL
);
INSERT INTO lane_data.actors VALUES
    ('model_operator_a', 1, 'operator'), ('model_operator_b', 2, 'operator'),
    ('model_app_a', 1, 'app'), ('model_reviewer_a', 1, 'reviewer');

CREATE TABLE lane_data.lanes (
    tenant integer NOT NULL, source integer NOT NULL, first_tenure integer NOT NULL,
    private boolean NOT NULL, active boolean NOT NULL, grant_current boolean NOT NULL,
    principal integer NOT NULL, generation integer NOT NULL,
    legacy_task integer NOT NULL, canonical_task integer NOT NULL, plan text NOT NULL,
    legacy_on boolean NOT NULL, canonical_on boolean NOT NULL,
    fence integer NOT NULL, cursor_slot integer NOT NULL,
    PRIMARY KEY (tenant, source),
    CHECK (legacy_on <> canonical_on)
);
-- Slot 10 = D0, 11 = D1. All fixture identities are synthetic.
INSERT INTO lane_data.lanes VALUES
    (1, 7, 41, true, true, true, 51, 1, 80, 180, 'rev-5/pin-a', true, false, 0, 10),
    (1, 8, 42, false, true, true, 52, 1, 81, 181, 'control', true, false, 0, 10),
    (2, 7, 43, true, true, true, 53, 1, 82, 182, 'foreign', true, false, 0, 10);

-- The harness plays an independent reconciler; it cannot be called by the modeled actors.
-- Durable proof has no payload/content or credentials. This is not a PK/FK model of app Jobs.
CREATE TABLE lane_data.evidence (
    id integer PRIMARY KEY, tenant integer NOT NULL, source integer NOT NULL,
    fence integer NOT NULL, slot integer NOT NULL, next_slot integer NOT NULL,
    disposition text NOT NULL CHECK (disposition IN ('unused', 'unknown', 'settled')),
    claim_ref integer, run_ref integer, job_ref integer, item_ref integer,
    CHECK ((disposition = 'settled' AND next_slot > slot AND
                num_nonnulls(claim_ref, run_ref, job_ref, item_ref) = 4) OR
           (disposition IN ('unused', 'unknown') AND next_slot = slot AND
                num_nonnulls(claim_ref, run_ref, job_ref, item_ref) = 0))
);
-- Only an independent reconciler may resolve a previously UNKNOWN position.
-- The proof validator also verifies both rows have the same exact scope.
CREATE TABLE lane_data.reconciliations (
    unknown_id integer PRIMARY KEY REFERENCES lane_data.evidence(id),
    settled_id integer NOT NULL UNIQUE REFERENCES lane_data.evidence(id),
    CHECK (unknown_id <> settled_id)
);
CREATE TABLE lane_data.details (
    tenant integer NOT NULL, source integer NOT NULL, run_ref integer NOT NULL, payload text,
    PRIMARY KEY (tenant, source, run_ref)
);
CREATE TABLE lane_data.decisions (
    id integer PRIMARY KEY, tenant integer NOT NULL, source integer NOT NULL,
    reviewer name NOT NULL, operator name NOT NULL, forward boolean NOT NULL,
    fence integer NOT NULL, cursor_slot integer NOT NULL, first_tenure integer NOT NULL,
    principal integer NOT NULL, generation integer NOT NULL,
    legacy_task integer NOT NULL, canonical_task integer NOT NULL, plan text NOT NULL,
    evidence_id integer NOT NULL, forward_ticket integer, expires_at timestamptz NOT NULL, consumed_at timestamptz
);
CREATE TABLE lane_data.receipts (
    decision integer PRIMARY KEY, tenant integer NOT NULL, source integer NOT NULL,
    new_fence integer NOT NULL, cursor_slot integer NOT NULL, forward boolean NOT NULL,
    UNIQUE (tenant, source, new_fence)
);
GRANT SELECT ON lane_data.actors, lane_data.lanes, lane_data.evidence, lane_data.decisions,
    lane_data.receipts, lane_data.reconciliations TO model_definer;
GRANT UPDATE (legacy_on, canonical_on, fence) ON lane_data.lanes TO model_definer;
GRANT UPDATE (consumed_at) ON lane_data.decisions TO model_definer;
GRANT INSERT ON lane_data.decisions, lane_data.receipts TO model_definer;

SET ROLE model_definer;

CREATE FUNCTION lane_api.review(
    decision integer, reviewed_source integer, intended_operator name, forward boolean, witness integer
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    actor lane_data.actors%ROWTYPE;
    l lane_data.lanes%ROWTYPE;
    previous_forward integer;
BEGIN
    SELECT * INTO actor FROM lane_data.actors WHERE login = session_user AND kind = 'reviewer';
    IF NOT FOUND OR NOT EXISTS (
        SELECT FROM lane_data.actors WHERE login = intended_operator AND tenant = actor.tenant AND kind = 'operator'
    ) THEN RETURN 'HOLD'; END IF;
    SELECT * INTO l FROM lane_data.lanes WHERE tenant = actor.tenant AND source = reviewed_source;
    IF NOT FOUND OR NOT l.private OR NOT l.active THEN RETURN 'HOLD'; END IF;
    IF NOT forward THEN
        SELECT fr.decision INTO previous_forward FROM lane_data.receipts fr
            WHERE fr.tenant = l.tenant AND fr.source = l.source AND fr.new_fence = l.fence AND fr.forward;
        IF NOT FOUND THEN RETURN 'HOLD'; END IF;
    END IF;
    INSERT INTO lane_data.decisions VALUES (
        decision, actor.tenant, l.source, session_user, intended_operator, forward,
        l.fence, l.cursor_slot, l.first_tenure, l.principal, l.generation,
        l.legacy_task, l.canonical_task, l.plan, witness, previous_forward, clock_timestamp() + interval '1 hour', NULL
    );
    RETURN 'REVIEWED';
END $$;

CREATE FUNCTION lane_api.apply(ticket integer)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    a lane_data.actors%ROWTYPE;
    d lane_data.decisions%ROWTYPE;
    l lane_data.lanes%ROWTYPE;
    w lane_data.evidence%ROWTYPE;
    expected_d0 integer;
BEGIN
    SELECT * INTO a FROM lane_data.actors WHERE login = session_user AND kind = 'operator';
    IF NOT FOUND THEN RETURN 'HOLD'; END IF;
    SELECT * INTO d FROM lane_data.decisions
        WHERE id = ticket AND tenant = a.tenant AND operator = session_user FOR UPDATE NOWAIT;
    IF NOT FOUND OR d.consumed_at IS NOT NULL THEN RETURN 'HOLD'; END IF;
    SELECT * INTO l FROM lane_data.lanes
        WHERE tenant = d.tenant AND source = d.source FOR UPDATE NOWAIT;
    IF NOT FOUND OR NOT l.private OR NOT l.active OR NOT l.grant_current
        OR l.legacy_on <> d.forward OR d.expires_at <= clock_timestamp()
        OR NOT EXISTS (SELECT FROM lane_data.actors
                       WHERE login = d.reviewer AND tenant = d.tenant AND kind = 'reviewer')
        OR (l.fence, l.cursor_slot, l.first_tenure, l.principal, l.generation, l.legacy_task, l.canonical_task, l.plan)
        IS DISTINCT FROM
           (d.fence, d.cursor_slot, d.first_tenure, d.principal, d.generation, d.legacy_task, d.canonical_task, d.plan)
    THEN RETURN 'HOLD'; END IF;
    IF d.forward THEN
        expected_d0 := l.cursor_slot;
    ELSE
        -- The persisted forward receipt, not the current cursor or caller,
        -- fixes which occurrence this handback must resolve.
        SELECT fr.cursor_slot INTO expected_d0 FROM lane_data.receipts fr
            WHERE fr.decision = d.forward_ticket AND fr.forward
            AND fr.tenant = l.tenant AND fr.source = l.source AND fr.new_fence = l.fence;
        IF NOT FOUND THEN RETURN 'HOLD'; END IF;
    END IF;
    SELECT * INTO w FROM lane_data.evidence WHERE id = d.evidence_id
        AND tenant = l.tenant AND source = l.source AND fence = l.fence AND slot = expected_d0;
    IF NOT FOUND OR w.next_slot <> l.cursor_slot
        OR (w.disposition <> 'unused' AND (d.forward OR w.disposition <> 'settled'))
    THEN RETURN 'HOLD'; END IF;

    -- One unambiguous witness at that exact position. UNKNOWN survives until
    -- an explicit, same-position reconciliation names the selected settlement.
    IF EXISTS (
        SELECT FROM lane_data.evidence other
        WHERE other.tenant = l.tenant AND other.source = l.source AND other.fence = l.fence
          AND other.slot = expected_d0 AND other.id <> w.id
          AND NOT (
              other.disposition = 'unknown' AND w.disposition = 'settled' AND EXISTS (
                  SELECT FROM lane_data.reconciliations r
                  WHERE r.unknown_id = other.id AND r.settled_id = w.id
              )
          )
    ) THEN RETURN 'HOLD'; END IF;

    UPDATE lane_data.lanes SET legacy_on = NOT d.forward, canonical_on = d.forward, fence = l.fence + 1
        WHERE tenant = l.tenant AND source = l.source;
    UPDATE lane_data.decisions SET consumed_at = clock_timestamp() WHERE id = d.id;
    INSERT INTO lane_data.receipts VALUES (d.id, l.tenant, l.source, l.fence + 1, l.cursor_slot, d.forward);
    RETURN 'APPLIED_PENDING_COMMIT';
EXCEPTION WHEN lock_not_available THEN
    RETURN 'HOLD';
END $$;

-- Deletion gate model: deliberately no deletion path and no grant to delete rows.
CREATE FUNCTION lane_api.check_delete(requested_source integer, requested_task integer, preview_fence integer)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT COALESCE((
        SELECT CASE WHEN l.fence <> preview_fence THEN 'STALE'
                    WHEN l.private AND l.active AND l.canonical_on THEN 'HOLD' ELSE 'OUT_OF_MODEL' END
        FROM lane_data.lanes l JOIN lane_data.actors a ON a.tenant = l.tenant
        WHERE a.login = session_user AND a.kind = 'app'
          AND l.source = requested_source AND l.canonical_task = requested_task
    ), 'HOLD')
$$;

CREATE FUNCTION lane_api.eligible()
RETURNS SETOF integer LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT l.source FROM lane_data.lanes l JOIN lane_data.actors a ON a.tenant = l.tenant
    WHERE a.login = session_user AND a.kind = 'app' AND l.active AND NOT l.private
$$;

RESET ROLE;
GRANT EXECUTE ON FUNCTION lane_api.review(integer, integer, name, boolean, integer) TO model_reviewer_a;
GRANT EXECUTE ON FUNCTION lane_api.apply(integer) TO model_operator_a, model_operator_b;
GRANT EXECUTE ON FUNCTION lane_api.check_delete(integer, integer, integer), lane_api.eligible() TO model_app_a;
COMMIT;
