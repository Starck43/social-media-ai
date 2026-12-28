"""Offline task delegation. Every launch uses persisted principals, never HTTP clients."""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim
from app.models import CollectedItem, Source, TenantUser, WorkspaceRole
from app.models.identity.user_credential import UserCredential
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, UpdateParticipation, task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_execution_plans import execution_plan_service
from app.services.task_query_edit import QueryEdit
from app.services.task_run_admission import task_run_service
from app.services.task_run_social import scheduled_search_start
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import _authorize_step, _snapshot
from app.services.task_search_recovery import hold_search, record_coverage
from app.services.workspace.task_hub import sync_collaborators
from app.services.workspace.task_results_view import task_results_payload
from app.web.task_editor import load_editor_task
from app.web.task_surface import router
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@contextmanager
def guest(workspace):
    with (
        tenant_scope(workspace.tenants[0].id),
        permission_scope(workspace.other_user, member_grants=workspace_grants("analyst")),
    ):
        yield


@pytest.fixture
async def shared(workspace, vk_sources):
    async with async_session_maker() as db, db.begin():
        member = await db.scalar(select(TenantUser).where(TenantUser.user_id == workspace.other_user.id))
        member.role_id = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "analyst"))
        (await db.get(Source, vk_sources[0])).owner_user_id = workspace.user.id
        methods = ["groups.getById", "users.get", "wall.get", "newsfeed.search"]
        credential = UserCredential(
            user_id=workspace.user.id,
            platform="vk",
            kind="user_token",
            is_active=True,
            secret_encrypted="synthetic-no-transport",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            meta={"user_id": "123", "vk_method_grants": methods, "vk_method_scopes": {name: [] for name in methods}},
        )
        db.add(credential)
        await db.flush()
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Review synthetic posts", visibility="shared"))
        draft = json.loads(_vk_collect(vk_sources[0]))
        draft["social_plan"]["vk_access"] = draft["bindings"][0]["credential_pin"]["selection"] = {
            "mode": "user",
            "credential_id": credential.id,
        }
        draft["social_plan"]["collection"]["queries"] = ["first"]
        await execution_plan_service.publish(task.id, task.version, json.dumps(draft))
        return await task_service.get(task.id)


async def grant(workspace, task, run=False, edit=False, enabled=True):
    with workspace.scope():
        return await api.set_participant(
            UpdateParticipation(
                expected_version=task.version,
                user_id=workspace.other_user.id,
                role="collaborator",
                enabled=enabled,
                can_run=run,
                can_edit_queries=edit,
            ),
            task.id,
        )


@pytest.mark.parametrize(("run", "edit"), [(False, False), (False, True), (True, False), (True, True)])
async def test_matrix(workspace, shared, run, edit):
    current = await grant(workspace, shared, run, edit)
    uid = workspace.other_user.id
    with workspace.scope(), pytest.raises(PlannerConflict):
        await sync_collaborators(current.id, [uid], expected_version=shared.version, grants={uid: (True, True)})
    with guest(workspace):
        assert (await task_service.get(current.id)).id == current.id
        assert "vk_access" not in json.dumps(await api.get_plan(current.id, revision=None))
        assert (await api.run_results((await _owner_receipt(workspace, current)).run_id))["items"] == []
        current = await task_service.get(current.id)
        with pytest.raises(PermissionError):
            await execution_plan_service.publish(current.id, current.version, "{}")
        with pytest.raises(HTTPException) as exc:
            await api.set_participant(
                UpdateParticipation(
                    expected_version=current.version, user_id=uid, role="collaborator", enabled=True, can_run=True
                ),
                current.id,
            )
        assert exc.value.status_code == 403
        request = QueryEdit(expected_version=current.version, step="read_posts", queries=["second"])
        if edit:
            ref = await api.update_queries(request, current.id)
            assert ref.revision == 2
            with pytest.raises(HTTPException) as exc:
                await api.update_queries(request, current.id)
            assert exc.value.status_code == 409
        else:
            with pytest.raises(HTTPException) as exc:
                await api.update_queries(request, current.id)
            assert exc.value.status_code == 403
        if run:
            receipt = await api.run_task(current.id, idempotency_key="delegated", expected_revision=2 if edit else 1)
            async with async_session_maker() as db:
                actual = await db.get(TaskRun, receipt.run_id)
                assert actual.principal_id == uid
                plan, _ = _snapshot(actual)
                assert plan.social_plan["collection"]["queries"] == (["second"] if edit else ["first"])
                assert (await _authorize_step(db, actual, plan, plan.steps[0], {}))[3][0].actor_id == workspace.user.id
        else:
            with pytest.raises(HTTPException) as exc:
                await api.run_task(current.id, idempotency_key="denied", expected_revision=2 if edit else 1)
            assert exc.value.status_code == 403


async def _owner_receipt(workspace, current):
    with workspace.scope():
        receipt = await task_run_service.admit_manual(current.id, expected_revision=1, request_key="owner")
        await task_run_service.cancel_run(current.id, receipt.run_id)
        return receipt


async def test_shared_receipt_only_and_no_live_credential_dependency(workspace, shared, vk_sources):
    current = await grant(workspace, shared)
    receipt = await _owner_receipt(workspace, current)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            row = await db.get(TaskRun, receipt.run_id)
            (await db.scalar(select(UserCredential).filter_by(user_id=workspace.user.id))).is_active = False
            first, unrelated = (
                CollectedItem(
                    tenant_id=row.tenant_id,
                    source_id=vk_sources[0],
                    content_hash=letter * 64,
                    external_id=letter,
                    platform="vk",
                    text=label,
                )
                for letter, label in (("a", "Reported item"), ("b", "Unrelated history"))
            )
            db.add_all([first, unrelated])
            await db.flush()
            row.result = {
                "artifacts": {"read_posts": [{"kind": "collected", "source_ids": [vk_sources[0]], "id": first.id}]}
            }
    with guest(workspace):
        assert (await api.run_results(receipt.run_id))["items"] == [
            {"kind": "collected", "source_id": vk_sources[0], "id": first.id}
        ]
        payload = json.dumps(await task_results_payload(shared.id), default=str)
        assert "Reported item" in payload and "Unrelated history" not in payload
        assert "credential_id" not in payload and "synthetic-no-transport" not in payload


async def test_revoked_grant_membership_and_other_tasks(workspace, shared):
    granted = await grant(workspace, shared, True, True)
    with workspace.scope():
        unrelated = await task_service.create(CreateTask(title="Unrelated"))
    with guest(workspace):
        receipt = await task_run_service.admit_manual(shared.id, expected_revision=1, request_key="queue")
        with pytest.raises(PlannerUnavailable):
            await task_service.get(unrelated.id)
    with workspace.scope(index=1), pytest.raises(PlannerUnavailable):
        await task_service.get(shared.id)
    with workspace.scope():
        granted = await task_service.get(shared.id)
    viewer = await grant(workspace, granted)
    with guest(workspace):
        assert (await task_run_service.get_receipt(receipt.run_id)).task_id == shared.id
        with pytest.raises(PermissionError):
            await task_run_service.admit_manual(shared.id, expected_revision=1, request_key="queue")
    async with async_session_maker() as db, db.begin():
        with tenant_scope(workspace.tenants[0].id), pytest.raises(PermissionError):
            actual = await db.get(TaskRun, receipt.run_id)
            plan, _ = _snapshot(actual)
            await _authorize_step(db, actual, plan, plan.steps[0], {})
    await grant(workspace, viewer, enabled=False)
    with guest(workspace), pytest.raises(PlannerUnavailable):
        await task_service.get(shared.id)
    async with async_session_maker() as db, db.begin():
        member = await db.scalar(select(TenantUser).where(TenantUser.user_id == workspace.other_user.id))
        member.is_active = False
    with guest(workspace), pytest.raises(PermissionError):
        await task_service.get(shared.id)


async def test_web_invitation_then_settings(workspace, shared):
    server = FastAPI()
    server.add_middleware(SessionMiddleware, secret_key="synthetic")
    server.mount("/static", StaticFiles(directory="app/static"), name="static")
    server.state.csrf_manager = SimpleNamespace(
        generate_token=lambda: "test", verify_token=lambda token: token == "test"
    )
    server.include_router(router, prefix="/web")
    uid = workspace.other_user.id
    async with AsyncClient(transport=ASGITransport(app=server), base_url="http://test") as client:
        with workspace.scope():
            response = await client.post(
                "/web/tasks/new",
                data={
                    "_csrf": "test",
                    "title": "Invitation",
                    "intent": "save",
                    "visibility": "shared",
                    "collaborator_ids": str(uid),
                },
            )
            assert response.status_code == 303
            task_id = int(response.headers["location"].split("?")[0].split("#")[0].split("/")[-1])
            card = await client.get(f"/web/tasks/{task_id}")
            assert (
                card.status_code == 200
                and f'data-collab-chip="{uid}"' in card.text
                and "data-member-grants" not in card.text
            )
            form = {
                "_csrf": "test",
                "title": shared.title,
                "visibility": "shared",
                "expected_version": str(shared.version),
                "collaborator_ids": str(uid),
                "grants_present": "1",
                f"can_edit_queries_{uid}": "1",
            }
            assert (await client.post(f"/web/tasks/{shared.id}/edit", data=form)).status_code == 303
            current = await task_service.get(shared.id)
            trigger = await task_trigger_service.configure(
                shared.id, revision=1, expected_version=current.version, enabled=True
            )
            assert trigger.enabled
        with guest(workspace):
            card = await client.get(f"/web/tasks/{shared.id}")
            assert card.status_code == 200
            assert f'action="/web/tasks/{shared.id}/queries' in card.text
            assert f'action="/web/tasks/{shared.id}/run"' not in card.text
            assert (await client.post(f"/web/tasks/{shared.id}/edit", data=form)).status_code == 403
            assert "Сохранение приостановит расписание" in card.text
            with pytest.raises(PermissionError):
                await load_editor_task(shared.id)
            changed = await client.post(
                f"/web/tasks/{shared.id}/queries",
                data={
                    "_csrf": "test",
                    "expected_version": str(trigger.task_version),
                    "step": "read_posts",
                    "queries": "new",
                },
            )
            assert changed.status_code == 303
            current = await task_service.get(shared.id)
            with pytest.raises(PermissionError):
                await task_trigger_service.configure(
                    shared.id, revision=2, expected_version=current.version, enabled=True
                )
        with workspace.scope():
            async with async_session_maker() as db:
                paused = await db.get(TaskTrigger, trigger.trigger_id)
                assert paused.revision == 2 and not paused.enabled and paused.next_due_at is paused.search_from is None
            card = await client.get(f"/web/tasks/{shared.id}")
            assert "Запросы изменились. Расписание на паузе." in card.text
            assert f'action="/web/tasks/{shared.id}/schedule/preview' in card.text
            with pytest.raises(PlannerConflict):
                await task_trigger_service.configure(
                    shared.id, revision=1, expected_version=trigger.task_version, enabled=True
                )
            resumed = await task_trigger_service.configure(
                shared.id, revision=2, expected_version=current.version, enabled=True
            )
            assert resumed.enabled and resumed.next_due_at is not None


async def test_query_change_discards_live_search_cursor_and_retains_previous_receipt(workspace, shared):
    """A historical coverage marker cannot resume or skip a new search."""
    tenant_id = workspace.tenants[0].id
    current = await grant(workspace, shared, run=True, edit=True)
    with workspace.scope():
        trigger = await task_trigger_service.configure(
            current.id, revision=1, expected_version=current.version, enabled=True
        )
    old_due = trigger.next_due_at - timedelta(days=20)
    with tenant_scope(tenant_id):
        async with async_session_maker() as db, db.begin():
            (await db.get(TaskTrigger, trigger.trigger_id)).next_due_at = old_due
        assert (await task_trigger_service.tick(tenant_id, old_due))["enqueued"] == 1
        async with async_session_maker() as db:
            prior = (await db.scalars(select(TaskRun).filter_by(task_id=shared.id))).one()
        claim = JobClaim.capture(await JobManager.claim_job(prior.job_id))
        # Supply local provider coverage at the worker boundary, then let the
        # real job completion project it into the trigger's rolling cursor.
        coverage = {"lane": "scheduled_search", "status": "done", "covered_to": old_due.isoformat(), "exhausted": True}
        result = {"steps": {"read_posts": {"status": "done", "sources": [coverage]}}, "search_ready": ["read_posts"]}
        async with async_session_maker() as db, db.begin():
            (await db.get(TaskRun, prior.id)).result = result
        await JobManager().mark_done(prior.job_id, claim=claim)
        async with async_session_maker() as db, db.begin():
            saved = await db.get(TaskRun, prior.id)
            assert saved.status == "done" and saved.result == result
            plan, _, old_search = _snapshot(saved, with_search=True)
            assert plan.social_plan["collection"]["queries"] == ["first"]
            assert datetime.fromisoformat(old_search["from"]) < old_due
            cursor = await db.get(TaskTrigger, trigger.trigger_id)
            assert cursor.search_from == old_due
            await hold_search(db, cursor, plan, cursor.next_due_at, ValueError("social_collection_limit"))
        async with async_session_maker() as db:
            held = await db.get(TaskTrigger, trigger.trigger_id)
            assert held.search_hold["reason"] == "limit" and held.search_from == old_due and not held.enabled
    with guest(workspace):
        edited = await api.update_queries(
            QueryEdit(expected_version=trigger.task_version, step="read_posts", queries=["new terms"]), shared.id
        )
        assert edited.revision == 2
        async with async_session_maker() as db:
            revised = await db.get(TaskTrigger, trigger.trigger_id)
            assert not revised.enabled and revised.next_due_at is None
            assert revised.search_hold is None and revised.search_from is None
            assert (await db.scalars(select(TaskRun.id).filter_by(task_id=shared.id))).all() == [prior.id]
        rearmed = await task_trigger_service.configure(
            shared.id, revision=2, expected_version=edited.task_version, enabled=True
        )
    with tenant_scope(tenant_id):
        async with async_session_maker() as db, db.begin():
            # Even a late coverage replay from the old receipt is fenced.
            previous = await db.get(TaskRun, prior.id)
            await record_coverage(db, previous)
            assert (await db.get(TaskTrigger, trigger.trigger_id)).search_from is None
        assert (await task_trigger_service.tick(tenant_id, rearmed.next_due_at))["enqueued"] == 1
        async with async_session_maker() as db:
            previous = await db.get(TaskRun, prior.id)
            assert previous.result == result and previous.admitted_inputs_encrypted == prior.admitted_inputs_encrypted
            assert previous.fingerprint == prior.fingerprint and previous.status == "done"
            fresh = (await db.scalars(select(TaskRun).filter_by(task_id=shared.id, revision=2))).one()
            new_plan, _, new_search = _snapshot(fresh, with_search=True)
            assert fresh.principal_id == workspace.other_user.id
            assert new_plan.social_plan["collection"]["queries"] == ["new terms"]
            expected = scheduled_search_start(new_plan, rearmed.next_due_at)
            assert datetime.fromisoformat(new_search["from"]) == expected > old_due
            assert (await db.get(TaskTrigger, trigger.trigger_id)).search_from == expected
