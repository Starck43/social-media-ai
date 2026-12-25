"""A selected collection is authored and armed without a legacy scheduler row."""

import asyncio
import json

import pytest
from sqlalchemy import select

from app.agent.toolset import work_tasks as tools
from app.core.database import async_session_maker
from app.models import Job, Source
from app.models.planner import LegacyTaskId, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.execution_plan_contracts import parse_execution_plan
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def card(workspace):
    with workspace.scope():
        created = await tools.work_task_create({"title": "Synthetic collection"})
        yield created
    await purge_tenant_audit_events(workspace.tenants[0].id)


def _draft(source_id):
    return {
        "social_plan": {
            "platforms": ["vk"],
            "source_scope": "selected",
            "source_ids": [source_id],
            "vk_access": {"mode": "api"},
            "window": {"type": "rolling", "days": 7},
            "collection": {"content_types": ["posts"], "limit": 25},
            "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"},
        }
    }


async def _empty(tenant, *models):
    async with async_session_maker() as session:
        for model in (AgentTask, LegacyTaskId, Job, TaskRun, *models):
            assert (await session.scalar(select(model).filter_by(tenant_id=tenant).limit(1))) is None


async def test_preview_publish_and_arm_are_three_distinct_commands(workspace, vk_sources, card):
    tenant = workspace.tenants[0].id
    task_id = card["id"]
    draft = _draft(vk_sources[0])
    preview = await tools.work_task_preview(task_id, draft)
    assert preview.get("runnable") is True, preview
    assert preview["scheduled"] and not preview["payer_required"]
    assert preview["operations"] == ["social.collect"]
    raw = preview["execution_plan"]
    plan = parse_execution_plan(json.dumps(raw))
    assert plan.social_plan["window"] == draft["social_plan"]["window"]
    assert plan.social_plan["collection"]["limit"] == 25
    assert plan.bindings[0].resource_id == vk_sources[0]
    assert plan.bindings[0].selection().vk_access.mode == "api"
    assert not plan.pay_with_own_account
    assert "execution_plan" not in await tools.work_task_preview(task_id, raw)
    assert "error" in await tools.work_task_publish(task_id, card["version"], draft)
    await _empty(tenant, TaskPlanRevision, TaskTrigger)
    saved = await tools.work_task_publish(task_id, preview["task_version"], raw)
    assert saved["revision"] == 1
    await _empty(tenant, TaskTrigger)
    armed = await tools.work_task_schedule(task_id, True, saved["revision"], saved["task_version"])
    assert armed["enabled"] and armed["timezone_name"] == "Europe/Kirov"
    assert armed["cron_expression"] == "0 9 * * *" and armed["next_due_at"]
    await _empty(tenant)
    paused = await tools.work_task_schedule(task_id, False, saved["revision"], armed["task_version"])
    assert not paused["enabled"] and paused["next_due_at"] is None


async def test_compact_preview_refuses_foreign_sources_and_rechecks_at_publish(workspace, vk_sources, card):
    task_id = card["id"]
    assert "error" in await tools.work_task_preview(task_id, _draft(vk_sources[1]))
    search = _draft(vk_sources[0])
    search["social_plan"]["collection"]["queries"] = ["synthetic"]
    # The fixture has wall.get access but no newsfeed.search grant.
    assert "error" in await tools.work_task_preview(task_id, search)
    preview = await tools.work_task_preview(task_id, _draft(vk_sources[0]))
    assert "execution_plan" in preview, preview
    async with async_session_maker() as db, db.begin():
        (await db.get(Source, vk_sources[0])).is_active = False
    assert "error" in await tools.work_task_publish(task_id, card["version"], preview["execution_plan"])
    await _empty(workspace.tenants[0].id, TaskPlanRevision, TaskTrigger)


async def test_cli_and_api_preserve_the_same_expanded_plan(workspace, vk_sources, card, tmp_path, monkeypatch):
    from app.api.v2 import tasks as api
    from app.schemas.work_tasks import PlanDraft, PlanPreview
    from cli.commands import work_tasks as cli

    draft = _draft(vk_sources[0])
    draft["social_plan"]["trigger"] = {"type": "once"}
    draft["social_plan"]["window"] = {"type": "since", "start": "2026-02-01"}
    result = await api.preview_plan(PlanDraft(plan=draft), task_id=card["id"])
    response = PlanPreview.model_validate(result).model_dump(exclude_unset=True)
    assert response["execution_plan"]["trigger"]["type"] == "once"
    assert not response["scheduled"]
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(draft), encoding="utf-8")
    from typer.testing import CliRunner

    monkeypatch.setattr(cli, "_SCOPE", {})

    async def preview_as(actor):
        return await asyncio.to_thread(
            CliRunner().invoke,
            cli.app,
            [
                "--tenant",
                str(workspace.tenants[0].id),
                "--user",
                str(actor.id),
                "preview",
                str(card["id"]),
                "--plan",
                str(path),
            ],
        )

    owner = await preview_as(workspace.user)
    assert owner.exit_code == 0, owner.output
    assert json.loads(owner.stdout) == response
    viewer = await preview_as(workspace.other_user)
    assert viewer.exit_code == 1 and "execution_plan" not in json.loads(viewer.stdout)
    await _empty(workspace.tenants[0].id, TaskPlanRevision, TaskTrigger)


async def test_manual_confirmation_cannot_follow_a_republished_plan(workspace, vk_sources, card):
    tenant = workspace.tenants[0].id
    task_id = card["id"]
    draft = _draft(vk_sources[0])
    draft["social_plan"]["trigger"] = {"type": "once"}
    preview = await tools.work_task_preview(task_id, draft)
    initial = await tools.work_task_publish(task_id, card["version"], preview["execution_plan"])
    draft["social_plan"]["collection"]["limit"] = 10
    replacement = await tools.work_task_preview(task_id, draft)
    current = await tools.work_task_publish(task_id, initial["task_version"], replacement["execution_plan"])
    assert "error" in await tools.work_task_run(task_id, "stale", expected_revision=initial["revision"])
    await _empty(tenant, TaskTrigger)
    receipt = await tools.work_task_run(task_id, "confirmed", expected_revision=current["revision"])
    replay = await tools.work_task_run(task_id, "confirmed", expected_revision=current["revision"])
    assert replay["replayed"] and replay["run_id"] == receipt["run_id"]
    async with async_session_maker() as db:
        job = (await db.scalars(select(Job).filter_by(tenant_id=tenant))).one()
        assert job.task_run_id == receipt["run_id"] and job.agent_task_id is None
        assert not await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant))


async def test_api_and_cli_run_only_the_reviewed_collection(workspace, vk_sources, card, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from typer.testing import CliRunner

    from app.api.v2 import tasks as api
    from cli.commands import work_tasks as cli

    tenant = workspace.tenants[0].id
    task_id = card["id"]
    draft = _draft(vk_sources[0])
    draft["social_plan"]["trigger"] = {"type": "once"}

    async def publish(version, limit):
        draft["social_plan"]["collection"]["limit"] = limit
        preview = await tools.work_task_preview(task_id, draft)
        return await tools.work_task_publish(task_id, version, preview["execution_plan"])

    first = await publish(card["version"], 20)
    current = await publish(first["task_version"], 10)
    app = FastAPI()
    app.include_router(api.router)
    # Supply the fixture actor instead of authenticating over the network.
    route = next(route for route in api.router.routes if route.endpoint is api.run_task)
    for dependency in route.dependant.dependencies:
        app.dependency_overrides[dependency.call] = lambda: None
    monkeypatch.setattr(cli, "_SCOPE", {})

    async def run_cli(revision):
        args = ["--tenant", str(tenant), "--user", str(workspace.user.id), "run", str(task_id)]
        args.extend(["--request-key", "confirmed"])
        if revision is not None:
            args.extend(["--expected-revision", str(revision)])
        return await asyncio.to_thread(CliRunner().invoke, cli.app, args)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def run_api(revision):
            return await client.post(
                f"/tasks/{task_id}/runs",
                headers={"Idempotency-Key": "confirmed"},
                params={"expected_revision": revision} if revision is not None else {},
            )

        assert (await run_api(first["revision"])).status_code == 409
        assert (await run_api(0)).status_code == 422
        stale = await run_cli(first["revision"])
        assert stale.exit_code == 1 and "error" in json.loads(stale.stdout)
        await _empty(tenant, TaskTrigger)
        accepted = await run_api(current["revision"])
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["revision"] == current["revision"]
        assert (await run_api(first["revision"])).status_code == 409
        assert (await run_api(None)).json()["replayed"]
        assert json.loads((await run_cli(None)).stdout)["replayed"]
        # Starting a run may update the card status independently of the plan.
        started = await tools.work_task_get(task_id)
        latest = await publish(started["version"], 5)
        assert "revision" in latest, latest
        assert latest["revision"] > current["revision"]
        assert (await run_api(None)).status_code == 409
        replayed = await run_api(current["revision"])
        assert replayed.status_code == 202 and replayed.json()["replayed"]
        assert replayed.json()["run_id"] == accepted.json()["run_id"]
        replay = await run_cli(current["revision"])
        assert replay.exit_code == 0, replay.output
        receipt = json.loads(replay.stdout)
        assert receipt["replayed"] and receipt["run_id"] == accepted.json()["run_id"]
    async with async_session_maker() as db:
        job = (await db.scalars(select(Job).filter_by(tenant_id=tenant))).one()
        assert job.task_run_id == receipt["run_id"] and job.agent_task_id is None
        assert not await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant))
