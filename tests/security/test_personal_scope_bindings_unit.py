"""Actual-source scope and task-link checks with local doubles, never an engine."""

from __future__ import annotations

import ast
import builtins
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("_scope_loader", ROOT / "tests/source_import_isolation.py")
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)
load = loader.load_isolated_source


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.actor = NS(id=2, is_active=True)
        self.context = load(
            "isolated.context",
            ROOT / "app/core/personal_catalog_context.py",
            {
                "app.core.permissions": NS(get_current_user=lambda: self.actor),
            },
        )

    def test_missing_or_inactive_actor_fails_closed(self):
        self.actor.is_active = False
        with self.assertRaises(PermissionError):
            self.context.current_catalog_owner_id()
        self.actor = None
        with self.assertRaises(PermissionError):
            self.context.current_catalog_owner_id()

    def test_nested_trusted_execution_restores_actor_context(self):
        self.assertEqual(self.context.current_catalog_owner_id(), 2)
        with self.context.catalog_execution_scope(3):
            self.assertEqual(self.context.current_catalog_owner_id(), 3)
            with self.context.catalog_execution_scope(4):
                self.assertEqual(self.context.current_catalog_owner_id(), 4)
            self.assertEqual(self.context.current_catalog_owner_id(), 3)
        self.assertEqual(self.context.current_catalog_owner_id(), 2)

    def test_denied_catalog_shadows_actor_and_nested_worker_owner(self):
        with self.context.catalog_execution_scope(3):
            with self.context.without_catalog_access():
                with self.assertRaises(PermissionError):
                    self.context.current_catalog_owner_id()
            self.assertEqual(self.context.current_catalog_owner_id(), 3)
        self.assertEqual(self.context.current_catalog_owner_id(), 2)

    def test_foreign_model_and_provider_cannot_use_credentials(self):
        for model_owner, provider_owner in ((3, 3), (2, 3), (3, 2)):
            with self.assertRaises(PermissionError):
                self.context.assert_catalog_model(
                    NS(owner_user_id=model_owner, provider=NS(owner_user_id=provider_owner))
                )
        self.context.assert_catalog_model(NS(owner_user_id=2, provider=NS(owner_user_id=2)))

    def test_boolean_or_invalid_catalog_identity_rejected(self):
        for value in (True, None, 0, -1, "2"):
            with self.subTest(value=value), self.assertRaises(PermissionError):
                with self.context.catalog_execution_scope(value):
                    pass

    def test_personal_api_paths_match_mounted_llm_namespace_and_boundaries(self):
        tree = ast.parse((ROOT / "app/core/api_scope.py").read_text())
        node = next(n for n in tree.body if getattr(n, "name", None) == "_is_personal_catalog_path")
        scope = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<actual-personal-api-path>", "exec"), scope)
        check = scope["_is_personal_catalog_path"]
        for root in ("/api/v1/llm/llm-models", "/api/v1/llm/llm-providers"):
            for suffix in ("", "/", "/123"):
                self.assertTrue(check(root + suffix))
            self.assertFalse(check(root + "-other"))
        for wrong in ("/api/v1/llm-models", "/api/v1/llm/other", "/api/v1/users"):
            self.assertFalse(check(wrong))

    def test_base_manager_personal_predicate_and_stamping_actual_methods(self):
        tree = ast.parse((ROOT / "app/models/managers/base_manager.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BaseManager")
        nodes = [
            n
            for n in cls.body
            if isinstance(n, ast.FunctionDef) and n.name in {"_personal_criterion", "_personal_values"}
        ]
        scope = {"is_bypass": lambda: False}
        normal_import = builtins.__import__

        def imports(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "app.core.personal_catalog_context":
                return self.context
            return normal_import(name, globals, locals, fromlist, level)

        scope["__builtins__"] = dict(vars(builtins), __import__=imports)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<actual-personal-manager>", "exec"), scope)
        manager = NS(model=NS(__personal_scoped__=True, owner_user_id=sa.column("owner_user_id")))
        predicate = scope["_personal_criterion"](manager)
        self.assertEqual(predicate[0].right.value, 2)
        self.assertEqual(scope["_personal_values"](manager, {}), {"owner_user_id": 2})
        with self.assertRaises(PermissionError):
            scope["_personal_values"](manager, {"owner_user_id": 3})
        with self.assertRaises(ValueError):
            scope["_personal_values"](manager, {"is_default": True})

    def test_media_resolution_reuses_the_owner_predicate(self):
        """No capability may resolve or fail over into another owner's catalog."""
        path = ROOT / "app/models/managers/llm_model_manager.py"
        source = path.read_text()
        tree = ast.parse(source)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LLMModelManager")
        methods = {
            n.name: ast.get_source_segment(source, n)
            for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for name in ("resolve_default_model", "capability_candidates", "get_model_for_capability"):
            with self.subTest(method=name):
                self.assertIn("eligible_owned_model", methods[name])
                self.assertIn("current_catalog_owner_id", methods[name])
        client = (ROOT / "app/services/ai/llm_client.py").read_text()
        fn = next(
            n for n in ast.parse(client).body if isinstance(n, ast.AsyncFunctionDef) and n.name == "resolve_model"
        )
        self.assertIn("_eligible_text_model(m, None)", ast.get_source_segment(client, fn))
        analyzer = (ROOT / "app/services/ai/analyzer.py").read_text()
        self.assertIn("eligible_owned_model", analyzer)
        self.assertIn("current_catalog_owner_id", analyzer)


class WorkerScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_pure_collect_cannot_inherit_ambient_actor_or_worker_catalog(self):
        context = load(
            "isolated.worker_context",
            ROOT / "app/core/personal_catalog_context.py",
            {
                "app.core.permissions": NS(get_current_user=lambda: NS(id=2, is_active=True)),
            },
        )
        execution = load(
            "isolated.worker",
            ROOT / "app/services/ai/catalog_execution.py",
            {
                "app.core.personal_catalog_context": context,
                "app.models": NS(TaskBillingPayer=NS()),
            },
        )
        job = NS(job_type="collect", agent_task_id=None, initiated_by_user_id=None, tenant_id=10)

        async def handler(payload):
            with self.assertRaises(PermissionError):
                context.current_catalog_owner_id()
            return payload

        with context.catalog_execution_scope(3):
            self.assertEqual(await execution.run_with_job_catalog(job, handler, {"value": 1}), {"value": 1})
            self.assertEqual(context.current_catalog_owner_id(), 3)
        self.assertEqual(context.current_catalog_owner_id(), 2)


if __name__ == "__main__":
    unittest.main()
