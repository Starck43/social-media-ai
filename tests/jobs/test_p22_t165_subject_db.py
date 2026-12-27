"""A new personal VK login on the same row must not receive the next page."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import CollectedItem
from app.models.identity.user_credential import UserCredential
from app.models.planner import TaskRun, TaskTrigger
from app.services.social.base import BaseClient
from app.utils.crypto import encrypt_secret
from tests.jobs.test_p22_t165_schedule_db import _execute, _jobs, _tick

pytest_plugins = ("tests.jobs.test_p22_t165_schedule_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.mark.parametrize("subject", [8451, None])
async def test_vk_subject_change_between_pages_stops_before_second_request(search, monkeypatch, subject):
    calls = []

    async def first_page(_client, method, params, **kwargs):
        calls.append((method, params["offset"]))
        assert calls == [("wall.get", 0)] and params["count"] == 1
        assert kwargs["form_data"] is True and params["access_token"] == "test-access-1"
        async with async_session_maker() as db, db.begin():
            row = await db.get(UserCredential, search.pin, with_for_update={"nowait": True})
            row.meta = {**row.meta, "user_id": subject}
            row.secret_encrypted = encrypt_secret("different-account")
        post = {"id": 9, "owner_id": -101, "date": int((search.start + timedelta(hours=1)).timestamp()), "text": "test"}
        return {"response": {"count": 2, "items": [post]}}

    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 1)
    monkeypatch.setattr(BaseClient, "_make_request", first_page)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "failed"
    assert calls == [("wall.get", 0)] and not search.refresh
    async with async_session_maker() as db:
        assert (await db.get(UserCredential, search.pin)).reveal() == "different-account"
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start
        assert trigger.search_hold["reason"] == "support"
        failed = await db.get(TaskRun, run.id)
        assert failed.status == "failed" and not failed.result.get("search_ready")
        assert await db.scalar(select(CollectedItem.id).where(CollectedItem.source_id == search.source)) is None
