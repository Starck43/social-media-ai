"""Only the disposable t96_cycle cluster, bootstrapped by actual Alembic migrations."""

import hashlib
import json
from argparse import Namespace
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker, engine
from app.models import Job
from app.models.collection.collection_seen import CollectionSeen
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from migrations.bridges.p22t96_ownership import inventory
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.jobs.test_p22_t96_lane_lifetime_db import _check_quarantine, _lane
from tests.shared.legacy_schedules import AgentTask
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [
    pytest.mark.tenancy,
    pytest.mark.asyncio,
    pytest.mark.skipif(settings.DB_SCHEMA != "t96_cycle", reason="requires a disposable t96_cycle migration chain"),
]


def _permissions(conn):
    hashes = {}
    for table in (
        "model_types",
        "permissions",
        "roles",
        "role_permission",
        "workspace_roles",
        "workspace_role_permission",
    ):
        records = conn.scalars(text(f"SELECT to_jsonb(t)::text FROM t96_cycle.{table} t ORDER BY 1"))
        hashes[table] = hashlib.sha256("\n".join(records).encode()).hexdigest()
    return hashes


def _head(conn):
    return conn.execute(text("SELECT version_num FROM t96_cycle.alembic_version")).scalar_one()


def _cycle(tmp_path, shared, foreign, lane, recorded, owner, tenant):
    config = Config("tests/fixtures/historical/alembic.ini", cmd_opts=Namespace(x=[]))
    head = ScriptDirectory.from_config(config).get_current_head()
    # One transaction means a failed case never leaves the test schema downgraded.
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        assert _head(conn) == head
        before = _permissions(conn)
        command.downgrade(config, "0188")
        original_permissions = _permissions(conn)
        command.downgrade(config, "0175")
        assert _head(conn) == "0175" and _permissions(conn) == original_permissions
        lanes = {"tenant": tenant, "ids": [lane, recorded]}
        conn.execute(
            text("UPDATE t96_cycle.sources SET owner_task_id = :owner WHERE tenant_id=:tenant AND id=ANY(:ids)"),
            dict(lanes, owner=owner),
        )
        # Simulate one original, retained 0175 admission. The second release
        # has no remaining snapshot. Neither automatically establishes consent.
        snapshot = {
            "version": 1,
            "task_id": owner,
            "task_payload": {"source_ids": [shared, recorded]},
            "generated_source_ids": [recorded],
        }
        conn.execute(
            Job.__table__.insert().values(
                tenant_id=tenant,
                agent_task_id=owner,
                job_type="collect",
                status="done",
                run_at=datetime.now(timezone.utc),
                payload={"_effective_snapshot": snapshot},
            )
        )
        for change in ("owner_task_id = NULL, is_active = FALSE", "is_active = TRUE"):
            conn.execute(text(f"UPDATE t96_cycle.sources SET {change} WHERE tenant_id=:tenant AND id=ANY(:ids)"), lanes)
        conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        report = inventory(conn, "t96_cycle")
        rows = {r["source_id"]: r for r in report["ownerless"]}
        assert set(rows) == {shared, foreign, lane, recorded}
        assert rows[shared]["saved_binding"] and rows[shared]["collection_history"] and rows[lane]["collection_history"]
        assert rows[recorded]["generated_lane_snapshot"] and not rows[shared]["generated_lane_snapshot"]
        assert not rows[lane]["generated_lane_snapshot"]
        assert all(r["decision"] == "unresolved" for r in rows.values())
        with pytest.raises(RuntimeError, match="review required"), conn.begin_nested():
            command.upgrade(config, head)
        assert _head(conn) == "0175" and _permissions(conn) == original_permissions

        directory = tmp_path / "evidence"
        directory.mkdir()
        # The test knows provenance from the recorded fixture operations, not
        # from collection, activity or the presence of a shared plan binding.
        for source, row in rows.items():
            decision = "released_private" if source in (lane, recorded) else "shared"
            proof = f"synthetic fixture log: {row['tenant_id']}/{source} {decision}".encode()
            digest = hashlib.sha256(proof).hexdigest()
            (directory / digest).write_bytes(proof)
            row.update(decision=decision, evidence_sha256=digest)
        raw = json.dumps(report).encode()
        path = tmp_path / "review.json"
        path.write_bytes(raw)
        config.cmd_opts.x = [f"t96_review={path}", f"t96_review_sha256={hashlib.sha256(raw).hexdigest()}"]
        with pytest.raises(RuntimeError, match="inventory changed"), conn.begin_nested():
            conn.execute(text("UPDATE t96_cycle.sources SET is_active = FALSE WHERE id = :id"), {"id": shared})
            command.upgrade(config, head)
        command.upgrade(config, head)
        assert _head(conn) == head and _permissions(conn) == before
        with pytest.raises(RuntimeError, match="private source state"), conn.begin_nested():
            command.downgrade(config, "0175")
        assert _head(conn) == head and _permissions(conn) == before


async def test_historical_release_cannot_become_shared(workspace, vk_sources, tmp_path):
    assert require_isolated_schema() == "t96_cycle"
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        assert set(conn.scalars(text("SELECT id FROM t96_cycle.social_sources"))) == set(vk_sources)

    tenant = workspace.tenants[0].id
    shared, foreign = vk_sources
    with workspace.scope():
        readers = []
        for title in ("First shared reader", "Second shared reader"):
            card = await task_service.create(CreateTask(title=title))
            readers.append(await execution_plan_service.publish(card.id, card.version, _vk_collect(shared)))
        async with async_session_maker() as db, db.begin():
            owner = AgentTask(tenant_id=tenant, name="Synthetic owner", cron_expr="0 9 * * *", job_type="collect")
            db.add(owner)
            await db.flush()
            owner_id = owner.id
            lane = await _lane(db, workspace, shared)
            recorded = await _lane(db, workspace, shared, external_id="recorded")
            db.add(CollectionSeen(tenant_id=tenant, source_id=shared, external_id="shared", content_hash="b" * 64))
        _cycle(tmp_path, shared, foreign, lane, recorded, owner_id, tenant)
        await _check_quarantine(workspace, recorded, shared)
        await _check_quarantine(workspace, lane, shared)
        for ref in readers:
            admitted = await execution_plan_service.load_for_admission(ref.task_id, ref.revision)
            assert [r.selection.resource_id for r in admitted.resources] == [shared]
