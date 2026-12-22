#!/usr/bin/env bash
# Detached model. No arguments, repository configuration, DSN, or network listener.
set -euo pipefail
test "$#" -eq 0
: "${PGBIN:?Provide an absolute path to installed PostgreSQL server and client binaries}"
[[ "$PGBIN" = /* ]]
mode="${MODEL_MODE:-socket}"
[[ "$mode" == socket || "$mode" == single ]]
here="$(cd -- "$(dirname -- "$0")" && pwd -P)"
work="$(mktemp -d /tmp/p22-t105-proof.XXXXXXXX)"
boot=model_bootstrap
db=custody_proof
port=56541
clean_env=(env -i "PATH=$PATH" "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-}" "LC_ALL=C")
ctl() { "${clean_env[@]}" "$PGBIN/pg_ctl" -D "$work/pg" "$@"; }
cleanup() {
    rc=$?
    trap - EXIT
    if [[ -e "$work/pg/postmaster.pid" ]]; then
        ctl -w -m immediate stop >/dev/null || { printf '%s\n' "Temporary server stop failed." >&2; exit 1; }
    fi
    rm -rf -- "$work"
    [[ ! -e "$work" ]]
    printf 'temporary cluster removed\n'
    exit "$rc"
}
trap cleanup EXIT
mkdir -m 0700 "$work/socket"
"${clean_env[@]}" "$PGBIN/initdb" --no-locale --encoding=UTF8 --username="$boot" --auth=trust -D "$work/pg" >/dev/null
start() {
    ctl -w -l "$work/server.log" -o "-c listen_addresses='' -k $work/socket -p $port -c unix_socket_permissions=0700" start >/dev/null || { cat "$work/server.log" >&2; return 1; }
}
single_sql() {
    local user="$1"; shift
    local input output
    case "${1:-}" in
        -c) input="$2" ;;
        -f) input="$(cat -- "$2")" ;;
        "") input="$(cat)" ;;
        *) return 2 ;;
    esac
    # This mode must never call the socket-specific contention test.
    output="$(
        { printf 'SET SESSION AUTHORIZATION "%s";\n\n' "$user"; printf '%s\n\n' "$input" | sed '/^[[:space:]]*$/d'; } |
        "${clean_env[@]}" "$PGBIN/postgres" --single -j -D "$work/pg" \
            -c log_error_verbosity=verbose -c log_min_messages=error "$db" 2>&1
    )" || { printf '%s\n' "$output" >&2; return 1; }
    if grep -Eq ' (ERROR|FATAL|PANIC): ' <<<"$output"; then
        printf '%s\n' "$output" >&2; return 1
    fi
    printf '%s\n' "$output" | awk '/^[[:blank:]]+1: .* = "/ {
        sub(/^[[:blank:]]+1: [^=]+ = "/, ""); sub(/"\t\(typeid = .*$/, ""); print
    }'
}
q() {
    if [[ "$mode" == single ]]; then single_sql "$@"; return; fi
    local user="$1"; shift
    "${clean_env[@]}" "$PGBIN/psql" -XqAt --no-password -h "$work/socket" -p "$port" -U "$user" -d "$db" \
        -v ON_ERROR_STOP=1 -v VERBOSITY=verbose "$@"
}
if [[ "$mode" == socket ]]; then
    start
    "${clean_env[@]}" "$PGBIN/createdb" --no-password -h "$work/socket" -p "$port" -U "$boot" "$db"
    [[ -z "$(q "$boot" -c 'SHOW listen_addresses')" ]]
else
    printf 'Single-user backend: no socket, no login authentication, no concurrent-session proof.\n'
    db=postgres
fi
q "$boot" -c "SELECT version()"
q "$boot" -f "$here/model.sql"
op=model_operator_a
other=model_operator_b
app=model_app_a
reviewer=model_reviewer_a
n=0
check() {
    if [[ "$2" != "$3" ]]; then
        printf 'FAIL %s: want <%s>, got <%s>\n' "$1" "$2" "$3" >&2
        exit 1
    fi
    n=$((n + 1))
    printf 'PASS %s\n' "$1"
}
deny() {
    local got
    if got="$(q "$1" -c "$2" 2>&1)"; then
        printf 'Unexpected success as %s\n' "$1" >&2; exit 1
    fi
    grep -q '42501:' <<<"$got"
}
issue() { q "$reviewer" -c "SELECT lane_api.review($1, 7, 'model_operator_a', $2, $3)"; }
apply() { q "$1" -c "SELECT lane_api.apply($2)"; }
snapshot() {
    q "$boot" <<'SQL'
SELECT jsonb_build_array(
    (SELECT jsonb_agg(to_jsonb(t) ORDER BY tenant, source) FROM lane_data.lanes t),
    (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM lane_data.decisions t),
    (SELECT jsonb_agg(to_jsonb(t) ORDER BY decision) FROM lane_data.receipts t),
    (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM lane_data.evidence t),
    (SELECT jsonb_agg(to_jsonb(t) ORDER BY unknown_id) FROM lane_data.reconciliations t),
    (SELECT jsonb_agg(to_jsonb(t) ORDER BY tenant, source, run_ref) FROM lane_data.details t)
);
SQL
}
tuple() {
    q "$boot" -c "SELECT concat_ws(':',source,first_tenure,principal,generation,private,active,
          legacy_on,canonical_on,fence,cursor_slot) FROM lane_data.lanes WHERE tenant=1 AND source=7"
}
q "$boot" <<'SQL'
INSERT INTO lane_data.evidence VALUES (10, 1, 7, 0, 10, 10, 'unused', NULL, NULL, NULL, NULL);
INSERT INTO lane_data.details VALUES (1, 7, 70, 'synthetic old history'), (1, 8, 71, 'unrelated old history');
SQL
check "no private/foreign source in generic scope" 8 "$(q "$app" -c 'SELECT lane_api.eligible()')"
check "named reviewer can record exact decision" REVIEWED "$(issue 100 true 10)"
before="$(snapshot)"
deny "$app" 'SELECT lane_api.apply(100)'
deny "$reviewer" 'SELECT lane_api.apply(100)'
deny "$op" "SELECT lane_api.review(101,7,'model_operator_a',true,10)"
deny "$op" 'UPDATE lane_data.lanes SET fence=10'
check "ordinary app, reviewer and operator cannot make ungranted writes" "$before" "$(snapshot)"
check "foreign operator sees HOLD" HOLD "$(apply "$other" 100)"
check "foreign operator mutation-free" "$before" "$(snapshot)"
check "rollback path first applied inside its open transaction" APPLIED_PENDING_COMMIT \
    "$(q "$op" -c 'BEGIN; SELECT lane_api.apply(100); ROLLBACK;')"
check "rollback does not consume decision, change writer, or persist receipt" "$before" "$(snapshot)"

if [[ "$mode" == socket ]]; then
    # A separate session holds the lane while the model uses its NOWAIT policy.
    q "$boot" >/dev/null <<'SQL' &
SET application_name='t105-proof-contender';
BEGIN;
SELECT source FROM lane_data.lanes WHERE tenant=1 AND source=7 FOR UPDATE;
SELECT pg_sleep(5);
ROLLBACK;
SQL
    locking_pid=$!
    ready_query="SELECT count(*) FROM pg_stat_activity WHERE application_name='t105-proof-contender'
                 AND state='active' AND wait_event='PgSleep'"
    ready=0
    for ((i = 0; i < 80; i++)); do
        ready="$(q "$boot" -c "$ready_query")"
        [[ "$ready" == 1 ]] && break
        sleep 0.025
    done
    [[ "$ready" == 1 ]]
    check "contended lane returns HOLD" HOLD "$(apply "$op" 100)"
    wait "$locking_pid"
    check "contended attempt is mutation-free" "$before" "$(snapshot)"
else
    printf 'NOT RUN contention / concurrent session checks (socket required)\n'
fi

q "$op" <<'SQL'
BEGIN;
SELECT lane_api.apply(100);
-- The granted routine is not an ambient owner-write permission.
DO $$
BEGIN
    BEGIN
        UPDATE lane_data.lanes SET canonical_on=false, legacy_on=true WHERE tenant=1 AND source=7;
        RAISE EXCEPTION 'ordinary update unexpectedly allowed';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END $$;
COMMIT;
SQL
check "committed forward in a fresh session preserves source, tenure, principal and D0" \
    '7:41:51:1:t:t:f:t:1:10' "$(tuple)"
check "forward created transfer receipt, not effect proof" '1:0' \
    "$(q "$boot" -c "SELECT (SELECT count(*) FROM lane_data.receipts)::text || ':' ||
       (SELECT count(*) FROM lane_data.evidence WHERE disposition='settled')::text")"
before="$(snapshot)"
check "consumed decision cannot be reused" HOLD "$(apply "$op" 100)"
check "pre-transfer task preview is stale" STALE "$(q "$app" -c 'SELECT lane_api.check_delete(7,180,0)')"
check "fresh active-owner task deletion held during handback" HOLD "$(q "$app" -c 'SELECT lane_api.check_delete(7,180,1)')"
check "replay and deletion observations are mutation-free" "$before" "$(snapshot)"
check "private still excluded after transfer" 8 "$(q "$app" -c 'SELECT lane_api.eligible()')"

q "$boot" -c "INSERT INTO lane_data.evidence VALUES (11,1,7,1,10,10,'unused',NULL,NULL,NULL,NULL)"
check "independent review for D0 handback" REVIEWED "$(issue 110 false 11)"
check "reverse proved non-admitted case" APPLIED_PENDING_COMMIT "$(apply "$op" 110)"
check "fresh session sees L only at D0 again" '7:41:51:1:t:t:t:f:2:10' "$(tuple)"

q "$boot" -c "INSERT INTO lane_data.evidence VALUES (20,1,7,2,10,10,'unused',NULL,NULL,NULL,NULL)"
check "review for a separate settled case" REVIEWED "$(issue 200 true 20)"
check "reserve a second same-fence decision for stale test" REVIEWED "$(issue 201 true 20)"
check "separate forward before settled case" APPLIED_PENDING_COMMIT "$(apply "$op" 200)"
q "$boot" <<'SQL'
INSERT INTO lane_data.evidence VALUES
    (21,1,7,3,10,10,'unknown',NULL,NULL,NULL,NULL),
    (22,2,7,3,10,10,'unused',NULL,NULL,NULL,NULL);
SQL
check "unknown-outcome decision stays non-operative" REVIEWED "$(issue 210 false 21)"
check "foreign witness decision stays non-operative" REVIEWED "$(issue 211 false 22)"
before="$(snapshot)"
check "stale fence decision cannot run" HOLD "$(apply "$op" 201)"
check "unknown outcome holds" HOLD "$(apply "$op" 210)"
check "cross-tenant witness holds" HOLD "$(apply "$op" 211)"
check "refused decisions are not consumed" "$before" "$(snapshot)"

# Privileged fixture, not an implementation of the worker or proof issuer.
# The witness has four stable lineage references; compaction clears only modeled detail.
q "$boot" <<'SQL'
BEGIN;
INSERT INTO lane_data.details VALUES (1,7,100,'synthetic settled run'), (1,7,180,'later independent control detail');
INSERT INTO lane_data.evidence VALUES
    (23,1,7,3,10,11,'settled',90,100,101,102),
    (24,1,7,3,11,11,'unused',NULL,NULL,NULL,NULL);
UPDATE lane_data.lanes SET cursor_slot=11 WHERE tenant=1 AND source=7;
UPDATE lane_data.details SET payload=NULL WHERE run_ref IN (70,71,100);
COMMIT;
SQL
if [[ "$mode" == socket ]]; then
    ctl -w -m fast stop >/dev/null
    start
fi
check "compact profile survives closing and reopening PostgreSQL" '3:1' "$(q "$boot" -c "SELECT
    count(*) FILTER (WHERE payload IS NULL)::text || ':' ||
    count(*) FILTER (WHERE payload IS NOT NULL)::text FROM lane_data.details")"
check "absence of compact proof is represented by a missing witness" REVIEWED "$(issue 220 false 999)"
check "positive compact proof can be independently reviewed" REVIEWED "$(issue 221 false 23)"
check "fresh review for revocation test" REVIEWED "$(issue 222 false 23)"
check "fresh review for expiry test" REVIEWED "$(issue 223 false 23)"
check "later unused witness is entered for refusal" REVIEWED "$(issue 224 false 24)"
check "fresh review for superseded-forward test" REVIEWED "$(issue 225 false 23)"
q "$boot" -c "UPDATE lane_data.decisions SET forward_ticket=100 WHERE id=225;"
before="$(snapshot)"
check "later unused D1 does not establish non-admission at D0" HOLD "$(apply "$op" 224)"
check "unreconciled UNKNOWN and settlement at the same D0 hold" HOLD "$(apply "$op" 221)"
check "wrong-position and contradictory proof refusals are mutation-free" "$before" "$(snapshot)"
q "$boot" -c "INSERT INTO lane_data.reconciliations VALUES (21,23);"
before="$(snapshot)"
check "valid D0 settlement bound to a superseded forward receipt holds" HOLD "$(apply "$op" 225)"
check "superseded forward receipt refusal is mutation-free" "$before" "$(snapshot)"
q "$boot" -c "UPDATE lane_data.decisions SET expires_at='2001-01-01Z' WHERE id=223;
             UPDATE lane_data.lanes SET grant_current=false WHERE tenant=1 AND source=7;"
before="$(snapshot)"
check "revoked grant holds even with valid retained proof" HOLD "$(apply "$op" 222)"
check "revocation attempt is mutation-free" "$before" "$(snapshot)"
q "$boot" -c 'UPDATE lane_data.lanes SET grant_current=true WHERE tenant=1 AND source=7;'
before="$(snapshot)"
check "missing retained witness holds" HOLD "$(apply "$op" 220)"
check "expired decision holds" HOLD "$(apply "$op" 223)"
check "missing/expired attempts are mutation-free" "$before" "$(snapshot)"
check "handback from independently settled witness" APPLIED_PENDING_COMMIT "$(apply "$op" 221)"
check "fresh session sees L only at D1 and same source/tenure/grant" '7:41:51:1:t:t:t:f:4:11' "$(tuple)"
check "retained compact evidence and unrelated control unchanged by handback" '90:100:101:102:11:1' \
    "$(q "$boot" -c "SELECT concat_ws(':',claim_ref,run_ref,job_ref,item_ref,next_slot,
       (SELECT count(*) FROM lane_data.lanes WHERE source=8 AND fence=0 AND legacy_on))
       FROM lane_data.evidence WHERE id=23")"
before="$(snapshot)"
check "settled handback decision cannot be applied again" HOLD "$(apply "$op" 221)"
check "settled handback replay is mutation-free" "$before" "$(snapshot)"
printf '%s checks passed\n' "$n"
