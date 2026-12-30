"""The `/app` navigation as data (docs/platform/API.md).

Section labels and routes live here, not in the template, so a page cannot
appear and leave a dead link behind. `render()` puts `nav` into the context and
the sidebar and mobile drawer both iterate it, marking the active entry by
`section`.

`ready=False` means the section has a plan but no page yet: it renders as a
disabled item with a "скоро" badge instead of a `#` link that silently does
nothing. Landing the page is one flag flip — no template surgery.

Add sidebar items only for a module’s own objects opened daily. Integrations
are connections in Settings and appear as context or sources, not new entries.
"""

from __future__ import annotations

from typing import Any, NamedTuple


class NavItem(NamedTuple):
    key: str
    href: str
    label: str
    ready: bool = True
    required_permission: str | None = None  # catalog key, e.g. "collection.source.view"
    icon: str = "circle"
    group: str = "overview"
    group_label: str = ""


# `pinned` items sit above the first heading without one: the daily entries a
# person opens first (home, chat, contacts). Empty label means "no heading".
NAV_GROUP_LABELS: dict[str, str] = {
    "pinned": "",
    "agent": "Агент",
    "messages": "Общение",
    "docs": "Документация",
}


# Proposal v9: home and tasks are pinned above the groups as the two everyday
# entries. One «Агент» group holds the whole agent story in reading order -- the
# conversation, its inputs (sources), its results (analysis and delivered
# digests) and its scenarios. Sources sits here behind collection.source.view
# (P22-T102). Communication holds the correspondence registry and the
# contact cards it comes from; approvals are decisions on work, so they surface on
# the task card (P22-T08 «Ждут моего решения») and through the header «На
# согласовании» chip, not as a section of their own. The rest is grouped by the work it belongs to --
# documentation (with the document-backed supplier comparison), reports and the
# assistant's inputs/scenarios. Commitments are not a section: P22-T15 turns them
# into dated tasks, so the legacy catalogue keeps its URL without a menu slot. Connection setup (1C)
# stays in account settings. Job operations belong to SQLAdmin.
NAV_ITEMS: tuple[NavItem, ...] = (
    # Pinned: the entries opened every day, above the first group heading.
    NavItem("dashboard", "/web/", "Сегодня", icon="home", group="pinned", group_label=""),
    NavItem(
        "tasks",
        "/web/tasks",
        "Задачи",
        required_permission="planner.task.view",
        icon="calendar",
        group="pinned",
        group_label="",
    ),
    # Агент: the conversation, what it produced and what it reads from.
    NavItem("chat", "/web/chat", "Чат с агентом", icon="chat", group="agent", group_label="Агент"),
    NavItem(
        "sources",
        "/web/sources",
        "Источники",
        required_permission="collection.source.view",
        icon="database",
        group="agent",
        group_label="Агент",
    ),
    NavItem(
        "analytics",
        "/web/analytics",
        "Аналитика",
        required_permission="analysis.result.view",
        icon="chart",
        group="agent",
        group_label="Агент",
    ),
    NavItem(
        "digests",
        "/web/digests",
        "Рассылки",
        required_permission="notifications.digest_run.view",
        icon="document",
        group="agent",
        group_label="Агент",
    ),
    NavItem(
        "scenarios",
        "/web/scenarios",
        "Сценарии",
        required_permission="analysis.scenario.view",
        icon="layers",
        group="agent",
        group_label="Агент",
    ),
    # Общение
    NavItem(
        "communications",
        "/web/communications",
        "Переписка",
        required_permission="scheduling.action.view",
        icon="inbox",
        group="messages",
        group_label="Общение",
    ),
    NavItem(
        "contacts",
        "/web/contacts",
        "Контакты",
        required_permission="contacts.contact.view",
        icon="users",
        group="messages",
        group_label="Общение",
    ),
    # Документация
    NavItem(
        "documents",
        "/web/documents",
        "Документы и версии",
        required_permission="analysis.result.view",
        icon="document",
        group="docs",
        group_label="Документация",
    ),
    NavItem(
        "knowledge",
        "/web/knowledge",
        "База знаний",
        required_permission="analysis.result.view",
        icon="database",
        group="docs",
        group_label="Документация",
    ),
    NavItem(
        "files",
        "/web/knowledge/files",
        "Файлы",
        required_permission="analysis.result.view",
        icon="clip",
        group="docs",
        group_label="Документация",
    ),
    NavItem(
        "cases",
        "/web/cases",
        "Закупки",
        required_permission="scheduling.action.view",
        icon="briefcase",
        group="docs",
        group_label="Документация",
    ),
)

# Setup surfaces stay reachable without sitting in the daily sidebar: connections
# (1C) and settings live behind the account menu and deep links. Sources moved
# into NAV_ITEMS under «Агент» (P22-T102); keep the name for existing importers.
SOURCES_SECTION = next(item for item in NAV_ITEMS if item.key == "sources")

PLANNER_SECTION = NavItem("planner", "/web/planner", "Мои дела", required_permission="planner.task.view")

# Proposed O-3 composition; More is a drawer button in the template.
MOBILE_NAV_KEYS: tuple[str, ...] = ("dashboard", "tasks", "chat", "communications")
MOBILE_NAV_ITEMS: tuple[NavItem, ...] = tuple(
    item for key in MOBILE_NAV_KEYS for item in NAV_ITEMS if item.key == key and item.ready
)


def allows(item: NavItem, perms: Any) -> bool:
    """True when the caller may open the section (no requirement = everyone signed in)."""
    if item.key == "chat":
        return bool(perms is not None and getattr(perms, "can_open_chat", False))
    if item.required_permission is None:
        return True
    # The right is a catalog key, not `model.action`: resource keys carry their
    # own dots (`scheduling.task.view`), so splitting on the last one would ask
    # about a resource called `scheduling` and hide every such section.
    from app.core.access_catalog import resource_for

    resource_key, _, action = item.required_permission.rpartition(".")
    resource = resource_for(resource_key)
    if resource is None:
        return False
    # A `WebPerms` answers in model names; tests pass a stub keyed by catalog
    # resource keys, as `NavItem.required_permission` is written.
    return perms is not None and (perms.can(resource.model_name, action) or perms.can(resource.key, action))


def section_of(path: str) -> NavItem | None:
    """The gated section a `/web` path belongs to, or None (dashboard, settings, auth)."""
    if path.startswith("/") and not path.startswith("/web"):
        path = f"/web{path}"
    if path == SOURCES_SECTION.href or path.startswith(SOURCES_SECTION.href + "/"):
        return SOURCES_SECTION
    if path == "/web/planner" or path.startswith("/web/planner/"):
        return PLANNER_SECTION
    # The task list uses its pinned navigation entry below. Keep the existing
    # subpage gates separate from the list, including old edit bookmarks.
    if path.startswith("/web/tasks/"):
        task_id, separator, subpage = path.removeprefix("/web/tasks/").partition("/")
        if task_id.isdecimal() and (not separator or subpage == "process"):
            return PLANNER_SECTION
    if path.startswith("/web/tasks/") and path != "/web/tasks/":
        return NavItem("agent_tasks", "/web/tasks", "Поручения агенту", required_permission="scheduling.task.view")
    # `/knowledge/files` nests under `/knowledge`, so the deepest match
    # owns the section; a shorter prefix never shadows a nested page.
    matches = [
        item
        for item in NAV_ITEMS
        if item.ready
        and (item.required_permission is not None or item.key == "chat")
        and (path == item.href or path.startswith(item.href + "/"))
    ]
    if not matches:
        return None
    return max(matches, key=lambda item: len(item.href))
