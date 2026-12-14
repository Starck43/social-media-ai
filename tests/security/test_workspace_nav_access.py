"""Sections a member's access level cannot open are not offered and explain themselves.

The sidebar and the mobile bar list only sections the caller may view; a direct
visit to a hidden section answers 403 with the reason and the caller's level
instead of an empty page. Writes keep their own `guard_web` check.
"""

from __future__ import annotations

import re

from app.models import User
from app.types import WorkspaceRoleType
from app.web.nav import NAV_ITEMS, SOURCES_SECTION, allows, section_of
from tests.web.test_web_settings import _cleanup, _client, _drop_workspaces, _invitee, _login, _register


def _sidebar_links(html: str) -> set[str]:
    """Section hrefs offered by the desktop navigation, not content links.

    A settings tab or a content link can share a section's href, so the answer
    comes from inside `nav#nav-desktop`, where every entry carries a label.
    """
    daily_nav = re.findall(r'<nav id="nav-desktop".*?</nav>', html, re.S)
    assert daily_nav, "the page renders the desktop navigation"
    return set(re.findall(r'<a href="(/[^"]*)" aria-label="[^"]*" data-tooltip="[^"]*"', daily_nav[0]))


class _Perms:
    """A `WebPerms` double keyed by catalog resource keys."""

    def __init__(self, rights: set[tuple[str, str]]):
        self._rights = rights

    def can(self, model_name, action) -> bool:
        return (model_name, action) in self._rights


# ── pure rules ─────────────────────────────────────────────────────────────


def test_each_gated_section_names_its_view_right() -> None:
    required = {item.key: item.required_permission for item in NAV_ITEMS}
    # Sources is a setup surface outside NAV_ITEMS (see nav.py); its section
    # still names the same view right and gates deep links via section_of.
    assert SOURCES_SECTION.required_permission == "collection.source.view"
    assert "sources" not in required
    assert required["scenarios"] == "analysis.scenario.view"
    assert required["tasks"] == "scheduling.task.view"
    assert required["analytics"] == "analysis.result.view"
    assert required["digests"] == "notifications.digest_run.view"
    # Always reachable once signed in: the dashboard. Personal settings are
    # not a NAV_ITEMS entry at all (account-menu surface, gates nothing).
    assert required["dashboard"] is None
    assert "settings" not in required


def test_section_of_matches_the_section_and_its_subpages_only() -> None:
    # /web/tasks is the agent-tasks surface; numeric detail IDs belong to the
    # canonical planner (nav.py section_of), legacy /edit bookmarks keep the
    # scheduling gate.
    assert section_of("/tasks").key == "agent_tasks"
    assert section_of("/tasks/12/edit").key == "agent_tasks"
    assert section_of("/web/tasks/12").key == "planner"
    assert section_of("/web/sources").key == "sources"
    assert section_of("/scenarios/new").key == "scenarios"
    assert section_of("/taskschedule") is None
    assert section_of("/") is None
    assert section_of("/settings") is None


def test_allows_fails_closed_without_perms() -> None:
    tasks = next(item for item in NAV_ITEMS if item.key == "tasks")
    dashboard = next(item for item in NAV_ITEMS if item.key == "dashboard")
    assert not allows(tasks, None)
    assert allows(dashboard, None)
    assert allows(tasks, _Perms({("scheduling.task", "view")}))
    assert not allows(tasks, _Perms({("collection.source", "view")}))


# ── flows ──────────────────────────────────────────────────────────────────


async def test_viewer_sees_only_viewable_sections_and_a_reason_on_direct_access() -> None:
    owner: User | None = None
    viewer: User | None = None
    tenant_id = None
    try:
        async with await _client() as c:
            owner, tenant_id = await _register(c, "NavOwn")
            page = await c.get("/settings")
            # Sources is a setup surface, not a sidebar entry (nav.py); its
            # access is asserted by direct visit below.
            for href in ("/web/scenarios", "/web/tasks", "/web/analytics", "/web/digests"):
                assert href in _sidebar_links(page.text), f"owner misses {href}"
            assert (await c.get("/web/scenarios")).status_code == 200
            viewer = await _invitee("NavViewer", WorkspaceRoleType.VIEWER, tenant_id)

        async with await _client() as c:
            await _login(c, viewer.username)
            page = await c.get("/settings")
            for href in ("/web/analytics", "/web/digests"):
                assert href in _sidebar_links(page.text), f"viewer misses {href}"
            # Scenarios are not offered. Tasks stays in the sidebar: allows()
            # admits planner.task.view holders (viewer included) to the pinned
            # entry, while the agent-tasks surface itself is scheduling-gated
            # below and explains the denial instead of opening.
            for href in ("/web/scenarios",):
                assert href not in _sidebar_links(page.text), f"viewer is offered {href}"
            assert "/web/tasks" in _sidebar_links(page.text), "viewer misses /web/tasks (planner.task.view)"

            for path in ("/web/scenarios", "/web/tasks"):
                resp = await c.get(path)
                assert resp.status_code == 403, path
                assert "data-section-denied" in resp.text
                assert "Наблюдатель" in resp.text
            # Numeric task details belong to the planner section, which the
            # viewer may view: a missing task is a 404, not a section denial.
            assert (await c.get("/web/tasks/999999")).status_code == 404
            assert (await c.get("/web/sources")).status_code == 200
    finally:
        await _cleanup(owner, viewer)
        await _drop_workspaces(tenant_id)


async def test_a_role_change_opens_the_section() -> None:
    from app.models.managers.tenant_manager import tenant_users
    from app.models.tenancy.workspace_role import WorkspaceRole

    owner: User | None = None
    member: User | None = None
    tenant_id = None
    try:
        async with await _client() as c:
            owner, tenant_id = await _register(c, "NavPromo")
            member = await _invitee("NavPromoMember", WorkspaceRoleType.VIEWER, tenant_id)
        row = [m for m in await tenant_users.web_memberships_for_tenant(tenant_id) if m.user_id == member.id][0]

        async with await _client() as c:
            await _login(c, member.username)
            assert (await c.get("/web/tasks")).status_code == 403
            admin = await WorkspaceRole.objects.get(codename=WorkspaceRoleType.ADMIN.value)
            await tenant_users.update_by_id(row.id, role_id=admin.id)
            resp = await c.get("/web/tasks")
            assert resp.status_code == 200
            assert "/web/tasks" in _sidebar_links(resp.text)
    finally:
        await _cleanup(owner, member)
        await _drop_workspaces(tenant_id)
