"""Run the retired schedule view handlers without loading any database stack."""

import __future__

import ast
import builtins
import unittest
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace as Box
from unittest.mock import AsyncMock

__source_only__ = True


class HTTPError(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail


class WorkspaceError(Exception):
    pass


def unexpected_database_access(*args, **kwargs):
    raise AssertionError("Retired bookmarks must not open a history session")


class RegisteredViewBoundary:
    session_maker = staticmethod(unexpected_database_access)
    page_size = 50
    page_size_options = [25, 50, 100, 200]
    column_labels = {}
    column_formatters = {}
    column_type_formatters = {}

    @staticmethod
    def _build_formatter_request_support(formatters):
        return {key: False for key in formatters}

    @staticmethod
    def get_admin_user(request):
        return request.state.admin_user

    @staticmethod
    def validate_page_number(value, default):
        return default if value is None else int(value)


def load_view():
    state = Box(tenant=7, bypass=False)
    verified = AsyncMock(return_value={"pks": "71,72"})

    @contextmanager
    def tenant_scope(tenant, *, bypass):
        previous = (state.tenant, state.bypass)
        state.tenant, state.bypass = tenant, bypass
        try:
            yield
        finally:
            state.tenant, state.bypass = previous

    modules = {
        "app.admin.actions": Box(verified_action_form=verified),
        "app.core.database": Box(async_session_maker=unexpected_database_access),
        "sqlalchemy": Box(select=unexpected_database_access),
        "app.core.tenant_context": Box(
            TenantContextError=WorkspaceError,
            current_tenant_id=lambda: state.tenant,
            is_bypass=lambda: state.bypass,
            tenant_scope=tenant_scope,
        ),
    }

    def import_mock(name, *args, **kwargs):
        if name.startswith(("app.", "sqlalchemy")):
            if name not in modules:
                raise AssertionError(f"Retired handlers attempted a runtime import: {name}")
            return modules[name]
        return builtins.__import__(name, *args, **kwargs)

    source = Path(__file__).resolve().parents[2] / "app" / "admin" / "view_modules" / "operations.py"
    tree = ast.parse(source.read_text())
    view = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == "AgentTaskAdmin")

    def metadata(**kwargs):
        def mark(method):
            method.route_metadata = kwargs
            return method

        return mark

    context = {
        "__builtins__": {**vars(builtins), "__import__": import_mock},
        "Any": object,
        "BaseAdmin": RegisteredViewBoundary,
        "asynccontextmanager": asynccontextmanager,
        "legacy_schedules_available": unexpected_database_access,
        "ActionType": Box(UPDATE="update"),
        "HTTPException": HTTPError,
        "Request": object,
        "RedirectResponse": lambda location, status_code: Box(location=location, status_code=status_code),
        "Pagination": Box,
        "action": metadata,
        "expose": lambda path, **kwargs: metadata(path=path, **kwargs),
        "valid_job_key": lambda key: type(key) is int and 0 < key <= 2_147_483_647,
    }
    code = compile(ast.Module(body=[view], type_ignores=[]), str(source), "exec", __future__.annotations.compiler_flag)
    exec(code, context)
    return context["AgentTaskAdmin"](), state, verified


def request(pk="71", **query):
    return Box(
        query_params=query,
        path_params={"pk": pk},
        state=Box(admin_user=Box(id=4, is_active=True, is_superuser=False)),
        session={},
        url_for=lambda name, identity: f"/admin/{identity}/{name.split(':', 1)[1]}",
    )


class RetiredTaskAdminTest(unittest.IsolatedAsyncioTestCase):
    async def test_empty_list_details_and_export_do_not_read_storage(self):
        view, state, _ = load_view()
        page = await view.list(request(page="12", pageSize="25", sortBy="name"))
        self.assertEqual((page.rows, page.count, page.page, page.page_size), ([], 0, 1, 25))
        self.assertFalse(view.is_visible(request()))
        self.assertEqual(view._export_prop_names, view._list_prop_names)
        self.assertIn("dry_run", view._export_prop_names)
        self.assertNotIn("payload", view._export_prop_names)
        self.assertEqual(await view.get_model_objects(request()), [])
        self.assertIsNone(await view.get_object_for_details(request()))
        self.assertEqual(await view.count(request()), 0)
        for query in ({"sortBy": "payload"}, {"pageSize": "-1"}):
            with self.assertRaises(HTTPError) as caught:
                await view.list(request(**query))
            self.assertEqual(caught.exception.status_code, 400)
        state.tenant = None
        with self.assertRaises(WorkspaceError):
            await view.get_model_objects(request())
        self.assertIsNone(await view.get_object_for_details(request(pk="not-an-id")))

    async def test_bookmarks_verify_post_and_never_disclose_schedule_existence(self):
        view, state, verified = load_view()
        expected = ("/admin/agent-task/list", 303)
        self.assertEqual(view.permission_model, "agenttask")
        self.assertEqual(view.action_permissions, {"run-now": "update"})
        self.assertFalse(view.run_now_action.route_metadata["add_in_list"])
        for handle in (view.run_now_action, view.run_now_submit):
            req = request()
            response = await handle(req)
            self.assertEqual((response.location, response.status_code), expected)
            self.assertEqual(req.session, {})
        verified.assert_awaited_once()
        verified.side_effect = HTTPError(403, "signed form rejected")
        with self.assertRaises(HTTPError):
            await view.run_now_submit(request())
        expected_workspace = (state.tenant, state.bypass)
        for raw in (71, 72, 2_147_483_648, True, 0):
            req = request()
            response = await view._run_task_now(req, raw)
            self.assertEqual((response.location, response.status_code), expected)
            self.assertEqual(req.session, {})
            self.assertEqual((state.tenant, state.bypass), expected_workspace)
        req = request()
        req.state.admin_user.is_active = False
        with self.assertRaises(HTTPError):
            await view._run_task_now(req, 71)
        self.assertEqual(view.vk_connections.route_metadata["path"], "/vk-connections")
        self.assertEqual(view.vk_search_categories.route_metadata["path"], "/vk-search-categories")
