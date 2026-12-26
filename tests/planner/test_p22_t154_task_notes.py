"""Exercise real route, CSRF, canonical access, PostgreSQL and encrypted note storage."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import String, cast, select, update

from app.admin.csrf import CSRFTokenManager
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import TenantUser, WorkspaceRole
from app.models.planner.canonical_task import task_notes
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.workspace.task_notes import PAGE_SIZE
from app.web.task_surface import router
from tests.planner.test_p22_t01_task_identity_db import actor, task_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def web(monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager(uuid4().hex)
    app.include_router(router, prefix="/web")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, {"_csrf": app.state.csrf_manager.generate_token()}


async def test_card_access_and_opaque_links(web, task_world):  # noqa: F811
    client, csrf = web
    with actor(task_world, 0):
        task = await task_service.create(CreateTask(title="Notes", visibility="workspace"))
        other = await task_service.create(CreateTask(title="Other", visibility="workspace"))
        url = f"/web/tasks/{task.id}/notes"
        assert (await client.post(url, data={"body": "missing csrf"})).status_code == 403
        for bad in (" ", "x" * 4001, "a\x00b"):
            assert (await client.post(url, data={**csrf, "body": bad})).status_code == 404
        assert (await client.get(url)).json()["items"] == []
        mine = (await client.post(url, data={**csrf, "body": "private text"})).json()["focus"]
        team = (await client.post(url, data={**csrf, "team": "on", "body": "team text"})).json()["focus"]
        assert (await task_service.get(task.id)).version == task.version
        response = await client.get(url, params={"note": mine})
        assert response.headers["cache-control"] == "private, no-store"
        assert [item["body"] for item in response.json()["items"]] == ["private text"]
        async with async_session_maker() as session:
            raw = await session.scalars(
                select(cast(task_notes.c.body_encrypted, String)).where(task_notes.c.task_id == task.id)
            )
            values = raw.all()
            assert len(values) == 2 and all(
                value.startswith("pii:v1:") and "private text" not in value and "team text" not in value
                for value in values
            )
    with actor(task_world, 1):
        missing = await client.get(url, params={"note": str(uuid4())})
        assert missing.status_code == 404
        for path, params in (
            (url, {"note": mine}),
            (url, {"before": mine}),
            (f"/web/tasks/{other.id}/notes", {"note": team}),
        ):
            refused = await client.get(path, params=params)
            assert refused.status_code == 404 and refused.content == missing.content
        public = (await client.get(url)).json()
        assert public["older"] is None and [item["id"] for item in public["items"]] == [team]
        assert public["items"][0]["own"] is False
        assert (await client.get(url, params={"note": team})).json()["focus"] == team
    with actor(task_world, 2, workspace=1):
        assert (await client.get(url)).status_code == 404
        assert (await client.get(url, params={"note": team})).content == missing.content
        assert (await client.post(url, data={**csrf, "body": "foreign"})).status_code == 404

    async with async_session_maker() as session, session.begin():
        viewer = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "viewer"))
        await session.execute(
            update(TenantUser).where(TenantUser.user_id == task_world.users[1].id).values(role_id=viewer)
        )
    with actor(task_world, 1, role="viewer"):
        assert (await client.post(url, data={**csrf, "body": "for team", "team": "on"})).status_code == 404
        own = (await client.post(url, data={**csrf, "body": "viewer private"})).json()["focus"]
        assert [row["id"] for row in (await client.get(url)).json()["items"]] == [team, own]
    with actor(task_world, 0):
        assert (await client.get(url, params={"note": own})).content == missing.content
        await task_service.update(
            task.id, UpdateTask(scope="occurrence", expected_version=task.version, visibility="private")
        )
        assert (await client.get(url, params={"note": team})).content == missing.content
        assert (await client.post(url, data={**csrf, "body": "team", "team": "on"})).status_code == 404
        assert [row["id"] for row in (await client.get(url)).json()["items"]] == [mine]
    with actor(task_world, 1, role="viewer"):
        assert (await client.get(url)).status_code == 404
        assert (await client.get(url, params={"note": own})).content == missing.content
        assert (await client.post(url, data={**csrf, "body": "stale"})).status_code == 404


async def test_pagination_and_tied_timestamp_order(web, task_world):  # noqa: F811
    client, _ = web
    with actor(task_world, 0):
        task = await task_service.create(CreateTask(title="Long history"))
        url = f"/web/tasks/{task.id}/notes"
        ids = sorted(uuid4() for _ in range(PAGE_SIZE + 2))
        async with async_session_maker() as session, session.begin():
            await session.execute(
                task_notes.insert(),
                [
                    dict(
                        tenant_id=task_world.tenants[0].id,
                        task_id=task.id,
                        id=key,
                        author_id=task_world.users[0].id,
                        team=False,
                        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                        body_encrypted=str(key),
                    )
                    for key in reversed(ids)
                ],
            )
        first = (await client.get(url)).json()
        older = (await client.get(url, params={"before": first["older"]})).json()
        assert older["older"] is None
        assert [row["body"] for row in older["items"] + first["items"]] == list(map(str, ids))
