"""Navigation contract, isolated from the application database."""

from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader

from tests.source_import_isolation import load_isolated_source

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def resource_for(key):
    return SimpleNamespace(key=key, model_name=key)


nav = load_isolated_source(
    "_p20_t06_nav", ROOT / "app/web/nav.py", {"app.core.access_catalog": SimpleNamespace(resource_for=resource_for)}
)

EXPECTED = {
    "dashboard": ("/web/", None),
    "chat": ("/web/chat", None),
    "communications": ("/web/communications", "scheduling.action.view"),
    "tasks": ("/web/tasks", "scheduling.task.view"),
    "contacts": ("/web/contacts", "contacts.contact.view"),
    "cases": ("/web/cases", "scheduling.action.view"),
    "knowledge": ("/web/knowledge", "analysis.result.view"),
    "documents": ("/web/documents", "analysis.result.view"),
    "scenarios": ("/web/scenarios", "analysis.scenario.view"),
    "analytics": ("/web/analytics", "analysis.result.view"),
    "digests": ("/web/digests", "notifications.digest_run.view"),
    "files": ("/web/knowledge/files", "analysis.result.view"),
}


class Perms:
    def __init__(self, allowed=(), chat=False):
        self.allowed = set(allowed)
        self.can_open_chat = chat

    def can(self, resource, action):
        return (resource, action) in self.allowed


def test_all_routes_are_unique_ready_and_keep_permissions():
    assert len(nav.NAV_ITEMS) == len(EXPECTED)
    assert len({item.key for item in nav.NAV_ITEMS}) == len(EXPECTED)
    assert {item.key: (item.href, item.required_permission) for item in nav.NAV_ITEMS} == EXPECTED
    assert all(item.ready for item in nav.NAV_ITEMS)
    for item in nav.NAV_ITEMS:
        if item.key == "chat":
            assert not nav.allows(item, Perms())
            assert nav.allows(item, Perms(chat=True))
        elif item.required_permission:
            resource, _, action = item.required_permission.rpartition(".")
            assert not nav.allows(item, Perms())
            assert nav.allows(item, Perms({(resource, action)}))
            section = nav.section_of(item.href)
            if item.key == "tasks":
                assert section.key == "agent_tasks"
                assert section.href == item.href
                assert section.required_permission == item.required_permission
            else:
                assert section == item
        else:
            assert nav.allows(item, Perms())


def test_group_order_and_mobile_order_are_stable():
    assert list(dict.fromkeys(item.group for item in nav.NAV_ITEMS)) == [
        "pinned",
        "agent",
        "messages",
        "docs",
    ]
    assert [item.key for item in nav.MOBILE_NAV_ITEMS] == ["dashboard", "chat", "communications", "tasks"]
    assert all(item.ready for item in nav.MOBILE_NAV_ITEMS)
    assert all(item.group_label == nav.NAV_GROUP_LABELS[item.group] for item in nav.NAV_ITEMS)


def test_template_orders_accessible_groups_and_exposes_drawer_button():
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["ui_label"] = str
    template = env.get_template("web/_shell_nav.html")
    user = SimpleNamespace(username="Test", role=None, has_admin_access=lambda: False)
    html = template.render(menu_id="desktop", user=user, tenant=None, nav=nav.NAV_ITEMS, workspaces=[], perms=None)
    assert 'aria-label="Основные разделы"' in html
    # With a tenant, headings and links use the same source order.
    tenant = SimpleNamespace(id=1, name="Example")
    html = template.render(menu_id="desktop", user=user, tenant=tenant, nav=nav.NAV_ITEMS, workspaces=[], perms=None)
    offsets = [html.index(f'class="shell-nav-group">{label}</h2>') for label in nav.NAV_GROUP_LABELS.values() if label]
    assert offsets == sorted(offsets)
    base = (ROOT / "app/web/templates/web/base.html").read_text()
    assert 'aria-label="Быстрая навигация"' not in base
    assert 'aria-controls="navigation-drawer"' in base


def test_admin_console_link_targets_the_mounted_console():
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["ui_label"] = str
    template = env.get_template("web/_shell_nav.html")
    user = SimpleNamespace(username="Test", role=None, has_admin_access=lambda: True)
    html = template.render(menu_id="desktop", user=user, tenant=None, nav=nav.NAV_ITEMS, workspaces=[], perms=None)
    # The console is mounted at /admin (app/admin/setup.py, base_url="/admin");
    # /web/admin/ is served by no route.
    assert 'href="/admin/"' in html
    assert "/web/admin/" not in html


def test_mobile_drawer_opener_skips_embedded():
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["ui_label"] = str
    env.globals["static_v"] = lambda path: "/static/" + path
    env.globals["url_for"] = lambda name, path: "/static/" + path
    user = SimpleNamespace(id=1, username="Test", role=None, has_admin_access=lambda: False)
    tenant = SimpleNamespace(id=1, name="Example")
    perms = SimpleNamespace(is_owner=True, can_manage_workspace=lambda _: False)
    allowed = Perms({("scheduling.task", "view")}, chat=False)
    mobile = tuple(item for item in nav.MOBILE_NAV_ITEMS if nav.allows(item, allowed))
    context = dict(
        user=user,
        tenant=tenant,
        perms=perms,
        request=SimpleNamespace(query_params={}),
        nav=(),
        mobile_nav=mobile,
        workspaces=[],
        csrf="test",
        section="dashboard",
        member_level=None,
        flashes=[],
    )
    html = env.get_template("web/base.html").render(**context)
    assert 'class="shell-mobile-bar"' not in html
    assert 'id="navigation-drawer"' in html
    assert 'data-dialog-open="navigation-drawer"' in html
    context["request"] = SimpleNamespace(query_params={"embedded": "1"})
    assert 'data-dialog-open="navigation-drawer"' not in env.get_template("web/base.html").render(**context)


def test_unified_tasks_hub_is_visible_for_either_task_kind_and_legacy_paths_stay_gated():
    tasks = next(item for item in nav.NAV_ITEMS if item.key == "tasks")
    assert tasks.href == "/web/tasks"
    assert nav.allows(tasks, Perms({("planner.task", "view")}))
    assert nav.allows(tasks, Perms({("scheduling.task", "view")}))
    assert not nav.allows(tasks, Perms())
    # Bare task and planner routes still resolve their authorization sections.
    assignments = nav.section_of("/tasks")
    assert assignments is not None and assignments.key == "agent_tasks"
    assert assignments.required_permission == "scheduling.task.view"
    planner = nav.section_of("/planner")
    assert planner is not None and planner.key == "planner"
    assert planner.required_permission == "planner.task.view"
