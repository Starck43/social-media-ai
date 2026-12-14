"""Frozen T96 ownership gate. Run as a module for the read-only review inventory."""

import hashlib
import json
import re
from pathlib import Path

import sqlalchemy as sa


def inventory(connection, schema):
    """Emit selectors, not names, credentials or inferred sharing decisions."""
    s = connection.dialect.identifier_preparer.quote_schema(schema)
    # Bind the review to the actual database, table and tuple versions. Any
    # intervening row update (including assignment followed by release) requires
    # fresh evidence. xmin is a short-lived drift check, not historical proof.
    database, relation = connection.execute(
        sa.text("SELECT current_database(), CAST(to_regclass(:table) AS oid)"), {"table": f"{s}.sources"}
    ).one()
    rows = connection.execute(
        sa.text(
            f"""
            WITH generated AS (
                SELECT DISTINCT j.tenant_id, item.source_id
                FROM {s}.jobs j
                CROSS JOIN LATERAL json_array_elements_text(
                    CASE WHEN json_typeof(j.payload #> '{{_effective_snapshot,generated_source_ids}}') = 'array'
                         THEN j.payload #> '{{_effective_snapshot,generated_source_ids}}' ELSE '[]'::json END
                ) AS item(source_id)
            )
            SELECT src.tenant_id, src.id, src.xmin::text, g.source_id IS NOT NULL,
                   EXISTS (SELECT FROM {s}.task_bindings b
                           WHERE b.tenant_id = src.tenant_id AND b.source_id = src.id),
                   EXISTS (SELECT FROM {s}.collection_seen c
                           WHERE c.tenant_id = src.tenant_id AND c.source_id = src.id)
                   OR EXISTS (SELECT FROM {s}.collected_items c
                              WHERE c.tenant_id = src.tenant_id AND c.source_id = src.id)
            FROM {s}.sources src
            LEFT JOIN generated g ON g.tenant_id = src.tenant_id AND g.source_id = src.id::text
            WHERE src.owner_task_id IS NULL ORDER BY src.tenant_id, src.id
        """
        )
    )
    return {
        "database": database,
        "schema": schema,
        "relation": relation,
        "ownerless": [
            {
                "tenant_id": tenant,
                "source_id": source,
                "row_version": version,
                "generated_lane_snapshot": generated,
                "saved_binding": binding,
                "collection_history": history,
                "decision": "unresolved",
                "evidence_sha256": None,
            }
            for tenant, source, version, generated, binding, history in rows
        ],
    }


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate ownership review field")
    return result


def reviewed_private_ids(snapshot, options):
    """Fail closed before DDL. Reviewer and evidence authenticity are checked out of band."""
    path = options.get("t96_review")
    expected = options.get("t96_review_sha256")
    if not snapshot["ownerless"] and path is None and expected is None:
        return []
    if not path or not expected:
        raise RuntimeError(
            "T96: historical ownership review required; run python -m migrations.bridges.p22t96_ownership"
        )
    manifest = Path(path)
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise RuntimeError("T96: ownership review digest mismatch")
    review = json.loads(raw, object_pairs_hook=_unique_pairs)
    verified = set()
    private = []
    for row in review["ownerless"]:
        decision = row["decision"]
        proof = row["evidence_sha256"]
        if (
            decision not in ("shared", "released_private")
            or not isinstance(proof, str)
            or not re.fullmatch("[0-9a-f]{64}", proof)
        ):
            raise RuntimeError("T96: unresolved historical ownership or missing independent evidence")
        if proof not in verified:
            # Only a redacted external attestation, not raw content. An ID or
            # digest typed into the template without its evidence is insufficient.
            artifact = manifest.parent / "evidence" / proof
            if not artifact.is_file() or artifact.is_symlink() or not artifact.stat().st_size:
                raise RuntimeError("T96: missing independent ownership evidence")
            with artifact.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != proof:
                    raise RuntimeError("T96: ownership evidence digest mismatch")
            verified.add(proof)
        if decision == "shared" and row["generated_lane_snapshot"]:
            raise RuntimeError("T96: shared decision conflicts with generated lane history")
        if decision == "released_private":
            private.append(row["source_id"])
        row.update(decision="unresolved", evidence_sha256=None)
    # Compare canonical JSON rather than Python equality (True == 1). The
    # ordered inventory also rejects duplicates, omissions and wrong tenants.
    if json.dumps(review, sort_keys=True) != json.dumps(snapshot, sort_keys=True):
        raise RuntimeError("T96: historical ownership inventory changed; repeat preflight and review")
    return private


def preflight(connection, schema):
    with connection.begin():
        connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        s = connection.dialect.identifier_preparer.quote_schema(schema)
        if connection.scalars(sa.text(f"SELECT version_num FROM {s}.alembic_version")).all() != ["0175"]:
            raise RuntimeError("T96: expected the pre-expansion revision 0175")
        return inventory(connection, schema)


if __name__ == "__main__":
    from app.core.config import settings
    from app.core.database import engine

    with engine.connect() as conn:
        print(json.dumps(preflight(conn, settings.DB_SCHEMA), indent=2))
