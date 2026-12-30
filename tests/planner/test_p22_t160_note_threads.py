"""Real task note routes on the isolated PostgreSQL workspace fixture."""

import asyncio
from uuid import UUID

import pytest
from sqlalchemy import String, cast, select, update

from app.core.database import async_session_maker
from app.models import TenantUser, WorkspaceRole
from app.models.planner.canonical_task import task_notes
from app.services.planner.canonical_tasks import CreateTask, task_service
from tests.planner.test_p22_t01_task_identity_db import actor, task_world  # noqa: F401
from tests.planner.test_p22_t154_task_notes import web  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


def focused(response):
    assert response.status_code == 200
    page = response.json()
    return next(item for item in page["items"] if item["id"] == page["focus"])


async def test_reply_audience_author_csrf_and_hard_delete_keep_child_ciphertext(web, task_world):  # noqa: F811
    client, csrf = web
    with actor(task_world, 0):
        task = await task_service.create(CreateTask(title="Synthetic thread", visibility="workspace"))
        other = await task_service.create(CreateTask(title="Other card", visibility="workspace"))
        path = f"/web/tasks/{task.id}/notes"
        private = focused(await client.post(path, data={**csrf, "body": "private-original"}))
        team = focused(await client.post(path, data={**csrf, "body": "team-original", "team": "on"}))
        private_child = focused(
            await client.post(path, data={**csrf, "body": "private-reply", "reply_to_id": private["id"]})
        )
        assert private_child["reply"] == {"id": private["id"], "excerpt": "private-original"}
        wrong_path = f"/web/tasks/{other.id}/notes"
        for url, parent, check in ((path, private, "on"), (path, team, None), (wrong_path, team, "on")):
            form = {**csrf, "body": "denied", "reply_to_id": parent["id"]}
            if check:
                form["team"] = check
            assert (await client.post(url, data=form)).status_code == 404

    team_path = f"{path}/{team['id']}"
    with actor(task_world, 1):
        assert (
            await client.post(path, data={**csrf, "body": "foreign", "reply_to_id": private["id"]})
        ).status_code == 404
        edit = await client.patch(team_path, data={**csrf, "body": "not the author", "edit_version": ""})
        assert edit.status_code == 404
        assert (await client.request("DELETE", team_path, data=csrf)).status_code == 404
        child = focused(
            await client.post(path, data={**csrf, "body": "reply-survives", "team": "on", "reply_to_id": team["id"]})
        )
        assert child["reply"] == {"id": team["id"], "excerpt": "team-original"}

    c = task_notes.c
    child_id = UUID(child["id"])
    parent_id = UUID(team["id"])
    cipher = select(cast(c.body_encrypted, String)).where(c.id == child_id)
    async with async_session_maker() as session:
        before = await session.scalar(cipher)
    with actor(task_world, 0):
        assert (await client.request("DELETE", team_path)).status_code == 403
        assert (await client.patch(team_path, data={"body": "missing token", "edit_version": ""})).status_code == 403
        edited = focused(
            await client.patch(team_path, data={**csrf, "body": "edited parent", "edit_version": team["edit_version"]})
        )
        assert edited["edited"] and edited["edit_version"]
        assert (await client.patch(team_path, data={**csrf, "body": "stale", "edit_version": ""})).status_code == 409
        refreshed = focused(await client.get(path, params={"note": child["id"]}))
        assert refreshed["reply"] == {"id": team["id"], "excerpt": "edited parent"}
        deletion = await client.request("DELETE", team_path, data=csrf)
        assert deletion.status_code == 200 and "edited parent" not in deletion.text
        assert (await client.get(path, params={"note": team["id"]})).status_code == 404
        assert (await task_service.get(task.id)).version == task.version
    with actor(task_world, 1):
        surviving = focused(await client.get(path, params={"note": child["id"]}))
        assert surviving["body"] == "reply-survives" and surviving["reply"] is None
    async with async_session_maker() as session:
        assert await session.scalar(select(c.id).where(c.id == parent_id)) is None
        assert await session.scalar(cipher) == before
        assert (await session.execute(select(c.reply_to_id).where(c.id == child_id))).one() == (None,)


async def test_edit_compare_and_set_and_reply_against_delete_serialize(web, task_world):  # noqa: F811
    client, csrf = web
    with actor(task_world, 0):
        task = await task_service.create(CreateTask(title="Synthetic concurrent replies"))
        path = f"/web/tasks/{task.id}/notes"
        parent = focused(await client.post(path, data={**csrf, "body": "parent"}))
        note_path = f"{path}/{parent['id']}"
        competing_edits = await asyncio.gather(
            client.patch(note_path, data={**csrf, "body": "edit one", "edit_version": ""}),
            client.patch(note_path, data={**csrf, "body": "edit two", "edit_version": ""}),
        )
        assert sorted(reply.status_code for reply in competing_edits) == [200, 409]
        answer, deletion = await asyncio.gather(
            client.post(path, data={**csrf, "body": "concurrent reply", "reply_to_id": parent["id"]}),
            client.request("DELETE", note_path, data=csrf),
        )
        assert deletion.status_code == 200 and answer.status_code in (200, 404)
        page = (await client.get(path)).json()
        assert not any(item["id"] == parent["id"] for item in page["items"])
        if answer.status_code == 200:
            assert len(page["items"]) == 1 and page["items"][0]["reply"] is None
        else:
            assert page["items"] == []


async def test_downgraded_author_cannot_change_team_note_but_can_edit_personal(web, task_world):  # noqa: F811
    client, csrf = web
    with actor(task_world, 0):
        task = await task_service.create(CreateTask(title="Fresh grants", visibility="workspace"))
    with actor(task_world, 1):
        path = f"/web/tasks/{task.id}/notes"
        team = focused(await client.post(path, data={**csrf, "team": "on", "body": "team note"}))
        personal = focused(await client.post(path, data={**csrf, "body": "personal note"}))
    async with async_session_maker() as session, session.begin():
        viewer = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "viewer"))
        await session.execute(
            update(TenantUser).where(TenantUser.user_id == task_world.users[1].id).values(role_id=viewer)
        )
    with actor(task_world, 1, role="viewer"):
        team_path = f"{path}/{team['id']}"
        assert (await client.patch(team_path, data={**csrf, "body": "denied", "edit_version": ""})).status_code == 404
        assert (await client.request("DELETE", team_path, data=csrf)).status_code == 404
        current = focused(
            await client.patch(f"{path}/{personal['id']}", data={**csrf, "body": "own updated", "edit_version": ""})
        )
        assert current["body"] == "own updated"
