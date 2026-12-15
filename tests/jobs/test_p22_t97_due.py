"""Query semantics only. PostgreSQL locking and plans require the separate drill."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine

from app.models.scheduling.agent_task import MaintenanceSchedule
from app.tasks.maintenance import SYSTEM_NAMES, due_schedules


def test_due_batch_preserves_all_known_names_under_definition_drift():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    table = MaintenanceSchedule.__table__
    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {table.schema: None}})
    with engine.begin() as db:
        table.create(db)

        def add(key, name, *, tenant=1, enabled=True, offset=0):
            db.execute(
                table.insert().values(
                    legacy_id=key,
                    name=name,
                    tenant_id=tenant,
                    enabled=enabled,
                    next_run_at=now + timedelta(seconds=offset),
                    definition_hash="unused",
                )
            )

        names = sorted(SYSTEM_NAMES)
        add(1, names[0], tenant=2)
        add(2, "disabled", enabled=False, offset=-100)
        add(3, "future", offset=1)
        assert db.execute(due_schedules(1, now)).all() == []
        for key in range(4, 24):
            add(key, f"unknown-{key}", offset=-60)
        for key, name in enumerate(names, 24):
            add(key, name, offset=-key if key > 24 else 0)
        expected = list(reversed(range(24, 24 + len(names))))
        assert db.execute(due_schedules(1, now)).scalars().all() == [*expected, 4]
