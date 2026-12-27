"""P22-T27 tests: catalog connector settings, no Platform.params, plan gating, and migration 0164."""

from __future__ import annotations

import ast
import enum
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from tests.source_import_isolation import load_isolated_source

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _fake_db_enums():
    fake_config = types.ModuleType("app.core.config")
    fake_config.settings = NS(
        DB_SCHEMA="test_schema",
        VK_REDIRECT_URI="https://deploy.example.invalid/api/v1/social/callback",
        USER_SERVICE_PLANS_ENABLED=False,
    )
    fake_sa = types.ModuleType("sqlalchemy")
    fake_sa.Enum = lambda *args, **kwargs: NS(args=args, kwargs=kwargs)
    fake_sa.TypeDecorator = type("TypeDecorator", (), {})
    fake_sa_orm = types.ModuleType("sqlalchemy.orm")
    fake_sa_orm.mapped_column = lambda *args, **kwargs: None
    db_enums = load_isolated_source(
        "_p22_t27_db_enums",
        ROOT / "app/utils/db_enums.py",
        {"app.core.config": fake_config, "sqlalchemy": fake_sa, "sqlalchemy.orm": fake_sa_orm},
    )
    platform_types = load_isolated_source(
        "_p22_t27_platform_types",
        ROOT / "app/types/enums/platform_types.py",
        {"app.utils.db_enums": db_enums},
    )
    return fake_config, db_enums, platform_types


def _load_task_capabilities():
    _, _, platform_types = _fake_db_enums()
    fake_pins = types.ModuleType("app.integrations.resource_pins")

    class PinKind(str, enum.Enum):
        ACCOUNT = "account"
        GRANT = "grant"
        VK_CREDENTIAL = "vk_credential"
        ENV = "env"

    fake_pins.PinKind = PinKind

    fake_types_pkg = types.ModuleType("app.types")
    fake_types_pkg.PlatformType = platform_types.PlatformType

    return load_isolated_source(
        "_p22_t27_task_capabilities",
        ROOT / "app/integrations/catalog/task_capabilities.py",
        {
            "app.integrations.resource_pins": fake_pins,
            "app.types": fake_types_pkg,
        },
    )


def _load_tenancy():
    plan_catalog = load_isolated_source(
        "app.services.tenancy.plan_catalog",
        ROOT / "app/services/tenancy/plan_catalog.py",
    )
    task_caps = _load_task_capabilities()
    collection_entitlements = load_isolated_source(
        "app.services.collection.entitlements",
        ROOT / "app/services/collection/entitlements.py",
        {"app.integrations.catalog.task_capabilities": task_caps},
    )
    tenancy_caps = load_isolated_source(
        "app.services.tenancy.capabilities",
        ROOT / "app/services/tenancy/capabilities.py",
        {"app.services.collection.entitlements": collection_entitlements},
    )
    fake_cfg, _, _ = _fake_db_enums()
    tenancy_entitlements = load_isolated_source(
        "app.services.tenancy.entitlements",
        ROOT / "app/services/tenancy/entitlements.py",
        {
            "app.core.config": fake_cfg,
            "app.services.tenancy.capabilities": tenancy_caps,
            "app.services.tenancy.plan_catalog": plan_catalog,
        },
    )
    return task_caps, collection_entitlements, plan_catalog, tenancy_entitlements


class CatalogConnectorSettingsTests(unittest.IsolatedAsyncioTestCase):
    def test_no_production_module_reads_platform_params(self):
        app_root = ROOT / "app"
        offenders: list[str] = []
        for py_file in sorted(app_root.rglob("*.py")):
            tree = ast.parse(py_file.read_text(), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == "params":
                    if isinstance(node.value, ast.Name) and node.value.id in {"platform", "Platform"}:
                        offenders.append(f"{py_file.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [], f"Production code must not read platform.params: {offenders}")

    def test_platform_model_and_admin_remove_params_column(self):
        model_tree = ast.parse((ROOT / "app/models/collection/platform.py").read_text())
        platform_cls = next(n for n in model_tree.body if isinstance(n, ast.ClassDef) and n.name == "Platform")
        assigned = set()
        for item in platform_cls.body:
            if isinstance(item, ast.Assign):
                for target in item.targets:
                    if isinstance(target, ast.Name):
                        assigned.add(target.id)
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                assigned.add(item.target.id)
        self.assertNotIn("params", assigned)
        self.assertIn("platform_type", assigned)
        self.assertIn("is_active", assigned)

        admin_tree = ast.parse((ROOT / "app/admin/view_modules/sources.py").read_text())
        platform_admin = next(n for n in admin_tree.body if isinstance(n, ast.ClassDef) and n.name == "PlatformAdmin")
        platform_admin_src = ast.unparse(platform_admin)
        self.assertNotIn("Platform.params", platform_admin_src)
        self.assertNotIn("'params'", platform_admin_src)
        self.assertNotIn('"params"', platform_admin_src)

    def test_catalog_constants_and_deployment_redirect_uri(self):
        fake_config, _, _ = _fake_db_enums()
        import app.integrations.catalog as catalog

        platform_config = load_isolated_source(
            "_p22_t27_platform_config",
            ROOT / "app/services/social/platform_config.py",
            {
                "app.integrations.catalog": catalog,
                "app.core.config": fake_config,
            },
        )
        vk_cfg = platform_config.catalog_platform_config("vk")
        self.assertEqual(vk_cfg["api_base_url"], "https://api.vk.com/method")
        self.assertEqual(vk_cfg["api_version"], "5.199")
        self.assertEqual(vk_cfg["oauth_base_url"], "https://id.vk.ru")
        self.assertEqual(vk_cfg["oauth_token_url"], "https://id.vk.ru/oauth2/auth")
        self.assertEqual(vk_cfg["redirect_uri"], "https://deploy.example.invalid/api/v1/social/callback")
        for dead_key in ("capabilities", "write_capabilities", "rate_limit_per_hour"):
            self.assertNotIn(dead_key, vk_cfg)

        tg_cfg = platform_config.catalog_platform_config("telegram")
        self.assertEqual(tg_cfg["api_base_url"], "https://api.telegram.org")
        self.assertEqual(
            platform_config.require_platform_param(NS(is_active=True), "api_base_url", default_kind="vk"),
            "https://api.vk.com/method",
        )
        with self.assertRaises(platform_config.PlatformConfigurationError):
            platform_config.require_platform_param(NS(is_active=False), "api_base_url", default_kind="vk")

    def test_task_capabilities_declare_product_rights_and_differentiate_plans(self):
        task_caps, collection_ent, plan_catalog, tenancy_ent = _load_tenancy()
        self.assertEqual(task_caps.CAPABILITIES["vk.posts.read"].capability, "connector.vk.read")
        self.assertEqual(task_caps.CAPABILITIES["vk.posts.search"].capability, "connector.vk.search")
        self.assertEqual(task_caps.CAPABILITIES["telegram.session.read"].capability, "connector.telegram.read")
        self.assertEqual(collection_ent.CAPABILITIES, task_caps.PRODUCT_CAPABILITIES)
        self.assertEqual(task_caps.connector_product_capabilities("vk"), ("connector.vk.read", "connector.vk.search"))

        starter = NS(plan="starter", plan_expires_at=None, is_active=True)
        pro = NS(plan="pro", plan_expires_at=None, is_active=True)
        business = NS(plan="business", plan_expires_at=None, is_active=True)

        self.assertEqual(
            plan_catalog.PLAN_CATALOG["starter"].capabilities,
            ("connector.vk.read", "connector.telegram.read"),
        )
        starter_vk = tenancy_ent.decide(starter, task_caps.connector_product_capabilities("vk"))
        self.assertFalse(starter_vk.allowed)
        self.assertEqual(starter_vk.denials, ({"capability": "connector.vk.search", "reason": "not_granted"},))
        self.assertTrue(tenancy_ent.decide(starter, task_caps.connector_product_capabilities("telegram")).allowed)
        self.assertTrue(tenancy_ent.decide(pro, task_caps.connector_product_capabilities("vk")).allowed)
        self.assertTrue(tenancy_ent.decide(business, task_caps.connector_product_capabilities("vk")).allowed)

    async def test_connect_route_refuses_vk_for_starter_and_allows_pro(self):
        task_caps, _, _, tenancy_ent = _load_tenancy()

        tree = ast.parse((ROOT / "app/web/connections.py").read_text())
        function = next(n for n in tree.body if getattr(n, "name", None) == "connection_authorize")
        function.decorator_list = []
        module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))

        class FakeRedirect:
            def __init__(self, url, status_code):
                self.url = url
                self.status_code = status_code

        flashes: list[tuple[str, str]] = []
        oauth_mock = AsyncMock(return_value="https://id.vk.com/authorize?client_id=ok")
        scope = {
            "Request": object,
            "CONNECTIONS_BY_PLATFORM": {"vk": NS(is_oauth=True, title="VK")},
            "BACK": "/settings?tab=connections",
            "safe_next": lambda value: value if value.startswith("/") else None,
            "add_flash": lambda _req, level, text: flashes.append((level, text)),
            "RedirectResponse": FakeRedirect,
        }
        exec(compile(module, "app/web/connections.py", "exec"), scope)

        task_caps_mod = types.ModuleType("app.integrations.catalog.task_capabilities")
        task_caps_mod.connector_product_capabilities = task_caps.connector_product_capabilities
        ent_mod = types.ModuleType("app.services.tenancy.entitlements")
        ent_mod.decide = tenancy_ent.decide
        cfg_mod = types.ModuleType("app.services.social.platform_config")
        cfg_mod.PlatformConfigurationError = ValueError
        oauth_mod = types.ModuleType("app.services.social.vk_oauth")
        oauth_mod.build_authorize_url = oauth_mock

        with patch.dict(
            sys.modules,
            {
                "app.integrations.catalog.task_capabilities": task_caps_mod,
                "app.services.tenancy.entitlements": ent_mod,
                "app.services.social.platform_config": cfg_mod,
                "app.services.social.vk_oauth": oauth_mod,
            },
        ):
            starter_req = NS(
                state=NS(
                    tenant_id=7,
                    web_user=NS(id=11),
                    tenant=NS(id=7, plan="starter", plan_expires_at=None, is_active=True),
                )
            )
            denied = await scope["connection_authorize"](starter_req, "vk")
            self.assertEqual((denied.url, denied.status_code), ("/settings?tab=connections", 302))
            self.assertEqual(len(flashes), 1)
            self.assertIn("connector.vk.search", flashes[0][1])
            oauth_mock.assert_not_awaited()

            pro_req = NS(
                state=NS(
                    tenant_id=8,
                    web_user=NS(id=11),
                    tenant=NS(id=8, plan="pro", plan_expires_at=None, is_active=True),
                )
            )
            allowed = await scope["connection_authorize"](pro_req, "vk")
            self.assertEqual(allowed.url, "https://id.vk.com/authorize?client_id=ok")
            oauth_mock.assert_awaited_once_with(8, user_id=11)

    async def test_credentials_post_and_api_social_start_refuse_starter_vk(self):
        task_caps, _, _, tenancy_ent = _load_tenancy()
        task_caps_mod = types.ModuleType("app.integrations.catalog.task_capabilities")
        task_caps_mod.connector_product_capabilities = task_caps.connector_product_capabilities
        ent_mod = types.ModuleType("app.services.tenancy.entitlements")
        ent_mod.decide = tenancy_ent.decide

        class FakeRedirect:
            def __init__(self, url, status_code):
                self.url = url
                self.status_code = status_code

        class FakeHTTPException(Exception):
            def __init__(self, status_code, detail):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        # 1. POST /web/settings/credentials
        settings_tree = ast.parse((ROOT / "app/web/settings.py").read_text())
        cred_fn = next(n for n in settings_tree.body if getattr(n, "name", None) == "credential_store")
        cred_fn.decorator_list = []
        cred_mod = ast.fix_missing_locations(ast.Module(body=[cred_fn], type_ignores=[]))
        flashes: list[tuple[str, str]] = []
        store_mock = AsyncMock()
        vault_mod = types.ModuleType("app.models.managers.user_credential_manager")
        vault_mod.user_credentials = NS(store=store_mock)
        cred_scope = {
            "Request": object,
            "Form": lambda *a, **k: "",
            "BACK": "/settings",
            "SELF_SERVICE_KINDS": {"vk": (("user_token", "VK token"),)},
            "_personal_access": lambda _req: (11, 7),
            "ensure_csrf": lambda _req, _tok: True,
            "add_flash": lambda _req, level, text: flashes.append((level, text)),
            "RedirectResponse": FakeRedirect,
        }
        exec(compile(cred_mod, "app/web/settings.py", "exec"), cred_scope)

        # 2. GET /api/v1/social/start
        social_tree = ast.parse((ROOT / "app/api/v1/endpoints/social.py").read_text())
        start_fn = next(n for n in social_tree.body if getattr(n, "name", None) == "vk_oauth_start")
        start_fn.decorator_list = []
        social_mod = ast.fix_missing_locations(ast.Module(body=[start_fn], type_ignores=[]))
        oauth_mock = AsyncMock(return_value="https://id.vk.ru/authorize")
        tenant_mgr_mod = types.ModuleType("app.models.managers.tenant_manager")
        starter_tenant = NS(id=7, plan="starter", plan_expires_at=None, is_active=True)
        tenant_mgr_mod.tenants = NS(get=AsyncMock(return_value=starter_tenant))
        social_scope = {
            "Request": object,
            "HTTPException": FakeHTTPException,
            "JSONResponse": lambda payload: payload,
            "PlatformConfigurationError": ValueError,
            "build_authorize_url": oauth_mock,
        }
        exec(compile(social_mod, "app/api/v1/endpoints/social.py", "exec"), social_scope)

        with patch.dict(
            sys.modules,
            {
                "app.integrations.catalog.task_capabilities": task_caps_mod,
                "app.services.tenancy.entitlements": ent_mod,
                "app.models.managers.user_credential_manager": vault_mod,
                "app.models.managers.tenant_manager": tenant_mgr_mod,
            },
        ):
            starter_post = NS(
                state=NS(tenant=NS(id=7, plan="starter", plan_expires_at=None, is_active=True)),
            )
            store = cred_scope["credential_store"]
            post_resp = await store(starter_post, kind="vk::user_token", secret="tok", label="")
            self.assertEqual((post_resp.url, post_resp.status_code), ("/settings?tab=connections", 302))
            self.assertIn("connector.vk.search", flashes[0][1])
            store_mock.assert_not_awaited()

            api_req = NS(state=NS(tenant_id=7, tenant=None, api_user=NS(id=11)))
            with self.assertRaises(FakeHTTPException) as ctx:
                await social_scope["vk_oauth_start"](api_req)
            self.assertEqual(ctx.exception.status_code, 403)
            expected = ({"capability": "connector.vk.search", "reason": "not_granted"},)
            self.assertEqual(ctx.exception.detail["denials"], expected)
            oauth_mock.assert_not_awaited()

    async def test_settings_page_connections_tab_resolves_tenant_and_gates_vk(self):
        import app.integrations.catalog as catalog

        task_caps, _, _, tenancy_ent = _load_tenancy()
        settings_path = ROOT / "app/web/settings.py"
        settings_src = settings_path.read_text()
        settings_ast = ast.parse(settings_src, filename=str(settings_path))
        page_fn = next(n for n in settings_ast.body if getattr(n, "name", None) == "settings_page")
        page_fn.decorator_list = []
        page_mod = ast.fix_missing_locations(
            ast.Module(
                body=[
                    ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                    page_fn,
                ],
                type_ignores=[],
            )
        )

        class FakeDenied(PermissionError):
            pass

        conn_spec = NS(
            platform="vk",
            title="VK",
            purpose="Сбор",
            is_oauth=True,
            manual_hint="hint",
        )
        tg_spec = NS(
            platform="telegram",
            title="Telegram",
            purpose="Сбор",
            is_oauth=False,
            manual_hint="hint",
        )
        vault_mod = types.ModuleType("app.models.managers.user_credential_manager")
        vault_mod.user_credentials = NS(web_metadata_for_user=AsyncMock(return_value=[]))
        ws_mod = types.ModuleType("app.models.managers.workspace_connection_manager")
        ws_mod.ConnectionDenied = FakeDenied
        ws_mod.workspace_connections = NS(list_for_actor=AsyncMock(return_value=([], True)))
        ya_mod = types.ModuleType("app.services.file_workspace.yandex_oauth")
        ya_mod.oauth_configured = lambda: False
        social_conn_mod = types.ModuleType("app.services.social.connections")
        social_conn_mod.CONNECTIONS = (conn_spec, tg_spec)
        social_conn_mod.build_workspace_connectors = lambda **_kw: []
        social_conn_mod.connection_statuses = AsyncMock(return_value=[])
        social_conn_mod.credential_matches_workspace = lambda *_a: True
        social_conn_mod.ConnectionStatus = None
        task_caps_mod = types.ModuleType("app.integrations.catalog.task_capabilities")
        task_caps_mod.connector_product_capabilities = task_caps.connector_product_capabilities
        ent_mod = types.ModuleType("app.services.tenancy.entitlements")
        ent_mod.decide = tenancy_ent.decide

        rendered: dict[str, object] = {}

        def fake_render(_req, _tpl, **ctx):
            rendered.clear()
            rendered.update(ctx)
            return NS(headers={})

        scope = {
            "Request": object,
            "HTMLResponse": lambda text, status_code=200: NS(text=text, status_code=status_code, headers={}),
            "SELF_SERVICE_KINDS": {},
            "_visible_tabs": lambda *_a: ("connections",),
            "_visible_tab": lambda *_a: "connections",
            "_workspace_access": lambda *_a: True,
            "_yandex_browse_csrf": lambda _r: "csrf",
            "render": fake_render,
        }
        exec(compile(page_mod, str(settings_path), "exec"), scope)

        with patch.dict(
            sys.modules,
            {
                "app.integrations.catalog": catalog,
                "app.integrations.catalog.task_capabilities": task_caps_mod,
                "app.models.managers.user_credential_manager": vault_mod,
                "app.models.managers.workspace_connection_manager": ws_mod,
                "app.services.file_workspace.yandex_oauth": ya_mod,
                "app.services.social.connections": social_conn_mod,
                "app.services.tenancy.entitlements": ent_mod,
            },
        ):
            fn = scope["settings_page"]
            perms = NS(can_manage_workspace=lambda tid: tid == 7, can=lambda model, action: False)
            for plan_name, expected_vk in [("starter", False), ("pro", True)]:
                req = NS(
                    query_params={"tab": "connections"},
                    state=NS(
                        tenant_id=7,
                        tenant=NS(id=7, plan=plan_name, plan_expires_at=None, is_active=True),
                        web_user=NS(id=11, username="u"),
                        web_perms=perms,
                    ),
                )
                await fn(req)
                cards = {c["platform"]: c for c in rendered["connections"]}
                self.assertEqual(cards["vk"]["plan_allowed"], expected_vk)
                self.assertTrue(cards["telegram"]["plan_allowed"])
                if not expected_vk:
                    self.assertIn("connector.vk.search", cards["vk"]["unavailable_reason"])

            missing_tenant_req = NS(
                query_params={"tab": "connections"},
                state=NS(
                    tenant_id=7,
                    tenant=None,
                    web_user=NS(id=11, username="u"),
                    web_perms=perms,
                ),
            )
            await fn(missing_tenant_req)
            cards = {c["platform"]: c for c in rendered["connections"]}
            self.assertFalse(cards["vk"]["plan_allowed"])

    async def test_credentials_oauth_post_refuses_starter_vk_and_missing_tenant(self):
        task_caps, _, _, tenancy_ent = _load_tenancy()
        task_caps_mod = types.ModuleType("app.integrations.catalog.task_capabilities")
        task_caps_mod.connector_product_capabilities = task_caps.connector_product_capabilities
        ent_mod = types.ModuleType("app.services.tenancy.entitlements")
        ent_mod.decide = tenancy_ent.decide

        class FakeHTTPException(Exception):
            def __init__(self, status_code, detail):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        cred_path = ROOT / "app/api/v1/endpoints/credentials.py"
        cred_tree = ast.parse(cred_path.read_text(), filename=str(cred_path))
        oauth_fn = next(n for n in cred_tree.body if getattr(n, "name", None) == "oauth_credential")
        oauth_fn.decorator_list = []
        oauth_mod = ast.fix_missing_locations(ast.Module(body=[oauth_fn], type_ignores=[]))

        oauth_mock = AsyncMock(return_value="https://id.vk.ru/authorize?state=ok")
        vk_oauth_mod = types.ModuleType("app.services.social.vk_oauth")
        vk_oauth_mod.build_authorize_url = oauth_mock
        tenant_ctx_mod = types.ModuleType("app.core.tenant_context")
        tenant_ctx_mod.current_tenant_id = lambda: 7
        tenant_mgr_mod = types.ModuleType("app.models.managers.tenant_manager")
        get_mock = AsyncMock()
        tenant_mgr_mod.tenants = NS(get=get_mock)

        scope = {
            "CredentialOauthRequest": object,
            "User": object,
            "Depends": lambda x: x,
            "require_model_perm": lambda *_a: None,
            "ActionType": NS(CONFIGURE="configure"),
            "HTTPException": FakeHTTPException,
        }
        exec(compile(oauth_mod, str(cred_path), "exec"), scope)

        with patch.dict(
            sys.modules,
            {
                "app.integrations.catalog.task_capabilities": task_caps_mod,
                "app.services.tenancy.entitlements": ent_mod,
                "app.services.social.vk_oauth": vk_oauth_mod,
                "app.core.tenant_context": tenant_ctx_mod,
                "app.models.managers.tenant_manager": tenant_mgr_mod,
            },
        ):
            fn = scope["oauth_credential"]
            req_body = NS(platform="vk")
            caller = NS(id=11)

            get_mock.return_value = NS(id=7, plan="starter", plan_expires_at=None, is_active=True)
            with self.assertRaises(FakeHTTPException) as ctx:
                await fn(req_body, current_user=caller)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(
                ctx.exception.detail["denials"],
                ({"capability": "connector.vk.search", "reason": "not_granted"},),
            )
            oauth_mock.assert_not_awaited()

            get_mock.return_value = None
            with self.assertRaises(FakeHTTPException) as ctx_missing:
                await fn(req_body, current_user=caller)
            self.assertEqual(ctx_missing.exception.status_code, 403)
            self.assertEqual(ctx_missing.exception.detail["denials"][0]["reason"], "workspace_inactive")
            oauth_mock.assert_not_awaited()

            get_mock.return_value = NS(id=7, plan="pro", plan_expires_at=None, is_active=True)
            ok = await fn(req_body, current_user=caller)
            self.assertEqual(ok["authorize_url"], "https://id.vk.ru/authorize?state=ok")
            oauth_mock.assert_awaited_once_with(7, user_id=11)

    def test_migration_0165_is_reversible_and_reports_dropped_keys_at_warning(self):
        mig_path = ROOT / "tests/fixtures/historical/versions/0165_p22t27_drop_platform_params.py"
        mig_src = mig_path.read_text()
        mig_ast = ast.parse(mig_src, filename=str(mig_path))
        fn_names = {node.name for node in mig_ast.body if isinstance(node, ast.FunctionDef)}
        self.assertTrue({"upgrade", "downgrade", "classify_platform_params", "_emit_drop_report"}.issubset(fn_names))
        self.assertIn("drop_column", mig_src)
        self.assertIn("add_column", mig_src)

        fake_sa = types.ModuleType("sqlalchemy")
        fake_sa.text = lambda val: val
        fake_alembic = types.ModuleType("alembic")
        fake_alembic.op = NS()
        fake_cfg, _, _ = _fake_db_enums()
        import app.integrations.catalog as catalog

        platform_config = load_isolated_source(
            "_p22_t27_mig_pc",
            ROOT / "app/services/social/platform_config.py",
            {"app.integrations.catalog": catalog, "app.core.config": fake_cfg},
        )
        migration = load_isolated_source(
            "_p22_t27_mig_0165",
            mig_path,
            {
                "sqlalchemy": fake_sa,
                "alembic": fake_alembic,
                "app.core.config": fake_cfg,
                "app.services.social.platform_config": platform_config,
            },
            module_imports={"sqlalchemy": fake_sa},
        )
        self.assertEqual(migration.revision, "0165")
        self.assertEqual(migration.down_revision, "0164")
        report = migration.classify_platform_params(
            "vk",
            {
                "api_base_url": "https://api.vk.com/method",
                "api_version": "5.199",
                "redirect_uri": "https://old.example.invalid/cb",
                "capabilities": ["wall.get"],
                "write_capabilities": [],
                "rate_limit_per_hour": 1000,
                "custom_operator_flag": "yes",
            },
        )
        self.assertEqual(report["reproduced_from_catalog"], ["api_base_url", "api_version"])
        self.assertEqual(report["deployment_config"], ["redirect_uri"])
        self.assertEqual(
            report["dropped_dead_keys"],
            ["capabilities", "rate_limit_per_hour", "write_capabilities"],
        )
        self.assertEqual(report["dropped_custom_keys"], ["custom_operator_flag"])
        self.assertEqual(report["malformed_params"], [])

        dead_only = migration.classify_platform_params("vk", {"capabilities": ["wall.get"]})
        with self.assertLogs(migration.logger, level="WARNING") as logs:
            self.assertTrue(migration._emit_drop_report("vk", dead_only))
        self.assertTrue(any("dead_dropped=['capabilities']" in msg for msg in logs.output))

        malformed = migration.classify_platform_params("vk", "not-a-dict")
        self.assertEqual(malformed["malformed_params"], ["str"])
        with self.assertLogs(migration.logger, level="WARNING") as malformed_logs:
            self.assertTrue(migration._emit_drop_report("vk", malformed))
        self.assertTrue(any("malformed=['str']" in msg for msg in malformed_logs.output))

    def test_settings_template_progressive_disclosure_and_plan_gate_markup(self):
        template = (ROOT / "app/web/templates/web/settings.html").read_text()
        css = (ROOT / "app/static/css/settings.css").read_text()
        js = (ROOT / "app/static/js/settings.js").read_text()

        self.assertEqual(template.count("<nav "), 1)
        self.assertIn('id="connectors-filter-tabs"', template)
        self.assertIn('role="tablist"', template)
        self.assertIn("data-connector-category", template)
        self.assertIn("data-connector-search", template)
        self.assertIn('id="connectors-search"', template)
        self.assertIn("settings-connector-quickbar", template)
        self.assertIn("settings-connector-drawer", template)
        self.assertIn("settings-connector-dl-row", template)
        self.assertIn("settings-connector-plan-gate", template)
        self.assertIn("data-plan-gated", template)
        self.assertIn("Дополнительные настройки и ручной ключ", template)
        self.assertIn("Технические детали", template)
        self.assertIn("Подключить в 1 клик", template)

        for cls in (
            ".settings-connector-card",
            ".settings-connector-toggle",
            ".settings-connectors-controls",
            ".settings-connector-filters",
            ".settings-connector-search-icon",
            ".settings-connector-pill",
            ".settings-connector-quickbar",
            ".settings-connector-drawer--dashed",
            ".settings-connector-tech",
            ".settings-connector-dl-row",
            ".settings-connector-plan-gate",
            "html.dark .settings-page .settings-connector-btn--primary",
        ):
            self.assertIn(cls, css)
        for marker in (
            "settings-connector-card",
            "settings-connector-toggle",
            "settings-connector-search-icon",
            "settings-connector-pill",
            "settings-connector-drawer--dashed",
            "settings-connector-tech",
        ):
            self.assertIn(marker, template)
        yandex_tpl = (ROOT / "app/web/templates/web/_yandex_disk_connections.html").read_text()
        mail_tpl = (ROOT / "app/web/templates/web/_mail_connections.html").read_text()
        self.assertNotIn("<details open", yandex_tpl)
        self.assertIn("settings-connector-drawer--dashed", yandex_tpl)
        self.assertIn("settings-connector-drawer--dashed", mail_tpl)
        self.assertIn("data-connector-filter", js)
        self.assertIn("data-connectors-search", js)


if __name__ == "__main__":
    unittest.main()
