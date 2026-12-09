"""Real PostgreSQL tests for P22-T40 task_hub scenario/delegable gating and detail/list parity."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from starlette.middleware.sessions import SessionMiddleware

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import PersonalBillingAccount
from app.services.workspace import task_hub
from app.web.task_surface import router

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def p22_t40_client():
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="local-test-session")
    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    app.include_router(router, prefix="/web")
    app.state.csrf_manager = SimpleNamespace(
        generate_token=lambda: "test-form-token", verify_token=lambda value: value == "test-form-token"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://editor.test") as client:
        yield client


def _social_form(source_id: int, **extra) -> dict:
    return {
        "_csrf": "test-form-token",
        "intent": "preview",
        "task_type": "social",
        "platform": "vk",
        "source_ids": str(source_id),
        "queries": "brand\nfeedback",
        "queries_match": "any",
        "schedule_type": "weekdays",
        "schedule_time": "09:15",
        "schedule_timezone": "Europe/Moscow",
        "digest": "no",
        **extra,
    }


async def test_hydrated_task_list_and_card_gate_delegate_by_scenario_only(
    workspace, vk_sources, p22_t40_client, monkeypatch
):
    own, _ = vk_sources
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    account = PersonalBillingAccount(
        user_id=workspace.user.id,
        is_active=True,
        daily_limit_usd=Decimal("1"),
        configured_at=datetime.now(timezone.utc),
        policy_version="personal-daily-cap-v1",
    )
    async with async_session_maker() as session, session.begin():
        session.add(account)

    try:
        with workspace.scope():
            # 1. Plain manual task (no plan) -> delegable=True, has_scenario=False
            plain_created = await p22_t40_client.post(
                "/web/tasks/new", data={"_csrf": "test-form-token", "title": "Manual DB task"}
            )
            assert plain_created.status_code == 303
            plain_id = int(plain_created.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])

            # 2. Scheduled social collection task WITHOUT scenario -> has_scenario=False, delegable=True
            sched_preview = await p22_t40_client.post(
                "/web/tasks/new", data=_social_form(own, title="Scheduled no scenario DB task")
            )
            assert sched_preview.status_code == 200
            sched_editor = re.search(
                r'<form method="post" action="(/web/tasks/\d+/(?:automation|compose))"', sched_preview.text
            ).group(1)
            sched_token = re.search(r'name="confirmation" value="([^"]+)"', sched_preview.text).group(1)
            sched_pub = await p22_t40_client.post(
                sched_editor,
                data={
                    **_social_form(own),
                    "intent": "publish",
                    "expected_version": "1",
                    "confirmation": sched_token,
                },
            )
            assert sched_pub.status_code == 303
            sched_id = int(sched_pub.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])

            # 3. Task WITH scenario attached -> has_scenario=True, delegable=False
            sc_created = await p22_t40_client.post(
                "/web/tasks/new",
                data={
                    **_social_form(own, title="Scenario DB task"),
                    "intent": "scenario",
                    "scenario_name": "Brand Pulse",
                    "scenario_prompt": "Summarize mentions.",
                },
            )
            assert sc_created.status_code == 200
            scenario_id = re.search(
                r'name="scenario_id" value="(\d+)".*?data-popover-option="\1" aria-selected="true"><span data-popover-option-label>Brand Pulse</span>',
                sc_created.text,
                re.S,
            ).group(1)
            sc_preview = await p22_t40_client.post(
                "/web/tasks/new",
                data=_social_form(
                    own,
                    title="Scenario DB task",
                    scenario_id=scenario_id,
                    pay_with_own_account="yes",
                ),
            )
            assert sc_preview.status_code == 200
            sc_editor = re.search(
                r'<form method="post" action="(/web/tasks/\d+/(?:automation|compose))"', sc_preview.text
            ).group(1)
            sc_token = re.search(r'name="confirmation" value="([^"]+)"', sc_preview.text).group(1)
            sc_pub = await p22_t40_client.post(
                sc_editor,
                data={
                    **_social_form(own, scenario_id=scenario_id, pay_with_own_account="yes"),
                    "intent": "publish",
                    "expected_version": "1",
                    "confirmation": sc_token,
                },
            )
            assert sc_pub.status_code == 303
            assert "setup_saved=1" in sc_pub.headers["location"]
            sc_id = int(sc_pub.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])

            listed = await task_hub.task_list(scope="mine", status="open")
            by_id = {row["id"]: row for row in listed["items"]}

            assert by_id[plain_id]["has_scenario"] is False
            assert by_id[plain_id]["delegable"] is False

            # Scheduled collection without scenario has a dialog but nothing to run
            assert by_id[sched_id]["has_scenario"] is False
            assert by_id[sched_id]["delegable"] is False
            assert by_id[sched_id]["run_revision"] == 1

            # An attached scenario is exactly what may be delegated
            assert by_id[sc_id]["has_scenario"] is True
            assert by_id[sc_id]["delegable"] is True
            assert by_id[sc_id]["scenario_name"] == "Brand Pulse"

            sched_card = await task_hub.card(sched_id)
            assert sched_card["task"]["has_scenario"] is False
            assert sched_card["task"]["trigger"] is not None
            assert any(act["reference"] == "open_task_chat" for act in sched_card["actions"]["actions"])
            assert not any(act["reference"] == "delegate_task" for act in sched_card["actions"]["actions"])

            sc_card = await task_hub.card(sc_id)
            assert sc_card["task"]["has_scenario"] is True
            assert any(act["reference"] == "open_task_chat" for act in sc_card["actions"]["actions"])
            assert any(act["reference"] == "delegate_task" for act in sc_card["actions"]["actions"])

            # Every open task shows its dialog. The detail card hides the onboarding
            # CTAs once the task is configured, so «Поручить агенту» lives in the
            # action menu (sc_card above), not in the detail body.
            sched_detail = await p22_t40_client.get(f"/web/tasks/{sched_id}")
            assert sched_detail.status_code == 200
            assert "Чат с агентом" in sched_detail.text
            assert "Поручить агенту" not in sched_detail.text
            assert "Завершить задачу" in sched_detail.text
            assert "Удалить задачу" in sched_detail.text

            sc_detail = await p22_t40_client.get(f"/web/tasks/{sc_id}")
            assert sc_detail.status_code == 200
            assert "Чат с агентом" in sc_detail.text
            assert "Поручить агенту" not in sc_detail.text
            assert "Завершить задачу" in sc_detail.text
            assert "Удалить задачу" in sc_detail.text
    finally:
        async with async_session_maker() as session, session.begin():
            await session.execute(
                delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == workspace.user.id)
            )
