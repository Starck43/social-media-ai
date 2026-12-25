"""Synthetic lifecycle statuses through real canonical producer and personal projection."""

from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import pytest

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,result,expected",
    [
        ("done", {"coverage": "complete"}, "success"),
        ("done", {"coverage": "partial"}, "warning"),
        ("failed", {"code": "task_execution_failed"}, "error"),
        ("unknown", {"code": "task_outcome_unknown"}, "warning"),
        ("cancelled", {"code": "task_cancelled"}, "cancelled"),
    ],
)
async def test_exact_authorized_run_supplies_toast_status(monkeypatch, status, result, expected):
    from app.core import database
    from app.jobs.dispatcher import _notify_canonical_run
    from app.services.notifications import inbox as mod
    from app.services.notifications.service import notify
    from app.services.planner.canonical_tasks import task_service

    events = []
    rows = [(11, 22, status)]
    user = NS(id=5)
    run = NS(id=11, task_id=22, status=status, result=result)
    task = NS(id=22, title_encrypted="Синтетическая задача")
    scalar_rows = iter([NS(task_run_id=11), run, task])

    class Session:
        async def scalar(self, _query):
            return next(scalar_rows)

        async def execute(self, query):
            sql = str(query.compile(compile_kwargs={"literal_binds": True}))
            assert "task_runs.status" in sql
            assert "task_runs.tenant_id = 7" in sql and "tasks.tenant_id = 7" in sql
            assert "task_runs.id IN (11)" in sql
            return rows

    @asynccontextmanager
    async def session():
        yield Session()

    async def create(**event):
        assert event.pop("recipient_user_ids") == [user.id]
        assert event["dedup_key"] == "task-run:11:outcome"
        assert event["entity_type"] == "canonical_task"
        events.append(
            NS(
                **event,
                id=33,
                tenant_id=7,
                notification_type=event["ntype"],
                related_entity_type=event["entity_type"],
                related_entity_id=event["entity_id"],
            )
        )

    async def identity(_session, _action, *, member_channel):
        assert member_channel == "web"
        return None, user.id, "owner"

    channel = mod.PersonalInbox(user)

    async def grants(tenant_id):
        return frozenset() if tenant_id == 7 else None

    monkeypatch.setattr(database, "async_session_maker", session)
    monkeypatch.setattr(notify, "create", create)
    monkeypatch.setattr(task_service, "action_actor", identity)
    monkeypatch.setattr(mod, "has_permission", lambda *_args: False)
    monkeypatch.setattr(channel, "_origin_grants", grants)
    await _notify_canonical_run(NS(tenant_id=7, initiated_by_user_id=user.id, job_id=3))

    (event,) = events
    (entry,) = await channel._project([(None, event)])
    assert "Синтетическая задача" in entry.event.title
    assert entry.destination == "/web/tasks/22"
    assert entry.toast_status == expected

    # Running or mismatched receipt snapshots must not become success.
    rows[:] = [(11, 22, "running")]
    (entry,) = await channel._project([(None, event)])
    assert entry.toast_status is None
    rows[:] = [(11, 23, status)]
    assert not await channel._project([(None, event)])
    rows[:] = [(11, 22, status)]
    event.title = ""
    (entry,) = await channel._project([(None, event)])
    assert entry.toast_status is None
    event.tenant_id = 8
    assert not await channel._project([(None, event)])
