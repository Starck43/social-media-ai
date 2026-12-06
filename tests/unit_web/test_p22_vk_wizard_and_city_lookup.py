"""Isolated unit tests for VK canonical read access, city lookup, error hints, and simplified wizard."""

from __future__ import annotations

import ast
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.source_import_isolation import load_isolated_source

ROOT = Path(__file__).resolve().parents[2]
identifiers = load_isolated_source("vk_wiz_identifiers", ROOT / "app/utils/identifiers.py")
policy = load_isolated_source(
    "vk_wiz_policy",
    ROOT / "app/services/social/vk_access.py",
    {"app.utils.identifiers": identifiers},
)
refresh_status = load_isolated_source("vk_wiz_refresh_status", ROOT / "app/services/social/refresh_status.py")
connections = load_isolated_source(
    "vk_wiz_connections",
    ROOT / "app/services/social/vk_connections.py",
    {
        "app.services.social.refresh_status": refresh_status,
        "app.services.social.vk_access": policy,
    },
)


def _mod(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


class _FakeCol:
    def __init__(self, name: str):
        self.name = name


class _FakeUserCredential:
    id = _FakeCol("id")
    user_id = _FakeCol("user_id")
    is_active = _FakeCol("is_active")
    expires_at = _FakeCol("expires_at")
    meta = _FakeCol("meta")


class _FakeRow:
    def __init__(self, *, active=True, expires_at=None, meta=None, token="tok-1"):
        self.id = 7
        self.user_id = 3
        self.is_active = active
        self.expires_at = expires_at
        self.meta = meta if meta is not None else {"scope": "vkid.personal_info"}
        self._token = token

    def reveal(self) -> str:
        return self._token


class _FakeQuery:
    def __init__(self, row):
        self._row = row

    def values(self, *_cols):
        return self

    async def first(self):
        return self._row

    async def first_row(self):
        return self._row


class CanonicalVKReadAndWizardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor = SimpleNamespace(id=3)
        self.membership = SimpleNamespace(tenant_id=10, is_active=True)
        self.row = _FakeRow(expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        self.manager = SimpleNamespace(filter=lambda **_kw: _FakeQuery(self.row))
        self.settings = SimpleNamespace(
            VK_SERVICE_KEY="vk-service-key-test",
            VK_SERVICE_METHOD_GRANTS=None,
            VK_SERVICE_GRANTED_SCOPES=None,
            VK_SERVICE_METHOD_SCOPES={},
        )
        action_type = SimpleNamespace(VIEW="view", ANALYZE="analyze", UPDATE="update")
        fake_modules = {
            "app": _mod("app"),
            "app.core": _mod("app.core"),
            "app.core.permissions": _mod("app.core.permissions", get_current_user=lambda: self.actor),
            "app.core.tenant_context": _mod(
                "app.core.tenant_context", current_tenant_id=lambda: 10, is_bypass=lambda: False
            ),
            "app.core.config": _mod("app.core.config", settings=self.settings),
            "app.types": _mod("app.types", ActionType=action_type),
            "app.models": _mod(
                "app.models",
                Tenant=SimpleNamespace(objects=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id=10)))),
                User=SimpleNamespace(objects=SimpleNamespace(get=AsyncMock(return_value=self.actor))),
            ),
            "app.models.managers": _mod("app.models.managers"),
            "app.models.managers.tenant_manager": _mod(
                "app.models.managers.tenant_manager",
                tenant_users=SimpleNamespace(
                    web_memberships=AsyncMock(return_value=[self.membership]),
                    member_grants=AsyncMock(
                        return_value={("source", "view"), ("source", "analyze"), ("agenttask", "update")}
                    ),
                ),
            ),
            "app.models.managers.user_credential_manager": _mod(
                "app.models.managers.user_credential_manager", user_credentials=self.manager
            ),
            "app.models.identity": _mod("app.models.identity"),
            "app.models.identity.user_credential": _mod(
                "app.models.identity.user_credential", UserCredential=_FakeUserCredential
            ),
            "app.services": _mod("app.services"),
            "app.services.social": _mod("app.services.social"),
            "app.services.social.credentials": _mod(
                "app.services.social.credentials", resolve_token=AsyncMock(return_value="svc-secret")
            ),
            "app.utils.identifiers": identifiers,
        }
        self._patcher = patch.dict(sys.modules, fake_modules)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    async def test_canonical_read_allows_service_key_defaults_when_grants_unset(self):
        api = policy.VKSelection("api")
        for method in ("wall.get", "newsfeed.search", "database.getCities"):
            dec = await connections.check_canonical_read_access(
                api, tenant_id=10, actor_id=3, required_methods=frozenset({method})
            )
            self.assertTrue(dec.allowed, f"expected {method} allowed: {dec}")
        token = await connections.resolve_selected_token(
            api,
            tenant_id=10,
            actor_id=3,
            required_methods=frozenset({"database.getCities"}),
            canonical_read=True,
        )
        self.assertEqual(token, "svc-secret")

    async def test_canonical_read_still_enforces_explicit_service_grants(self):
        self.settings.VK_SERVICE_METHOD_GRANTS = ["wall.get"]
        self.settings.VK_SERVICE_METHOD_SCOPES = {"wall.get": []}
        api = policy.VKSelection("api")
        ok = await connections.check_canonical_read_access(
            api, tenant_id=10, actor_id=3, required_methods=frozenset({"wall.get"})
        )
        denied = await connections.check_canonical_read_access(
            api, tenant_id=10, actor_id=3, required_methods=frozenset({"database.getCities"})
        )
        self.assertTrue(ok.allowed)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "method_not_granted")

    async def test_canonical_read_allows_active_oauth_user_token_without_manual_grants(self):
        user_sel = policy.VKSelection("user", 7)
        # Non-canonical check_selected_access remains strictly fail-closed.
        strict = await connections.check_selected_access(
            user_sel, tenant_id=10, actor_id=3, required_methods=frozenset({"wall.get"})
        )
        self.assertFalse(strict.allowed)
        self.assertEqual(strict.reason, "method_grants_unknown")
        # Canonical read path allows active personal VK token for user-mode methods.
        canonical = await connections.check_canonical_read_access(
            user_sel, tenant_id=10, actor_id=3, required_methods=frozenset({"wall.get", "groups.search"})
        )
        self.assertTrue(canonical.allowed)
        # Expired or revoked tokens still fail closed under canonical_read.
        self.row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        expired = await connections.check_canonical_read_access(
            user_sel, tenant_id=10, actor_id=3, required_methods=frozenset({"wall.get"})
        )
        self.assertFalse(expired.allowed)
        self.assertEqual(expired.reason, "connection_expired")

    def test_population_translate_handles_selected_vk_and_connection_denied_errors(self):
        pop_path = ROOT / "app/services/collection/population.py"
        pop_src = pop_path.read_text(encoding="utf-8")
        tree = ast.parse(pop_src, filename=str(pop_path))
        wanted = {"POPULATION_HINTS", "_API_ERROR_RE", "_EXPECTED_ERROR_KINDS", "MAX_TEXT", "_SELECTED_VK_ERRORS"}
        fns = {"PopulationError", "_brief", "_error_kind", "_translate"}
        body = [
            node
            for node in tree.body
            if (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in wanted)
            or (isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in fns)
        ]

        class _AuthReq(Exception):
            pass

        scope = {"re": __import__("re"), "Any": object, "AuthorizationRequired": _AuthReq}
        exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), str(pop_path), "exec"), scope)
        translate = scope["_translate"]

        err_1051 = translate(RuntimeError("vk_selected_profile_error"), hint_prefix="город не удалось определить")
        self.assertEqual(err_1051.code, "api_1051")
        self.assertIn("VK_SERVICE_KEY", err_1051.hint)
        self.assertNotIn("ошибка поиска", err_1051.hint)

        class VKConnectionDenied(PermissionError):
            pass

        err_denied = translate(VKConnectionDenied("method_grants_unknown"), hint_prefix="город не удалось определить")
        self.assertEqual(err_denied.code, "population_auth_required")
        self.assertNotIn("ошибка поиска", err_denied.hint)

    def test_error_step_keeps_user_on_relevant_wizard_step(self):
        ts_path = ROOT / "app/web/task_surface.py"
        tree = ast.parse(ts_path.read_text(encoding="utf-8"), filename=str(ts_path))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_editor_error_step")
        scope = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), str(ts_path), "exec"), scope)
        step_for = scope["_editor_error_step"]
        self.assertEqual(step_for(ValueError("resource_unavailable"), {"task_type": "social"}), "sources")
        self.assertEqual(step_for(ValueError("population_city_ambiguous"), {"task_type": "social"}), "sources")
        self.assertEqual(step_for(ValueError("invalid_schedule"), {"task_type": "social"}), "schedule")
        self.assertEqual(step_for(ValueError("payer_consent_required"), {"task_type": "social"}), "scenario")
        self.assertEqual(step_for(ValueError("mail_connection_required"), {"task_type": "mail"}), "mail")

    def test_simplified_wizard_template_and_js_contracts(self):
        auto_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
        js = (ROOT / "app/static/js/task-editor.js").read_text(encoding="utf-8")
        self.assertNotIn("/web/tasks/discovery/sandbox", auto_tpl)
        self.assertNotIn('data-task-step="queries"', auto_tpl)
        self.assertNotIn('data-task-step="location"', auto_tpl)
        self.assertNotIn('data-task-step="digest"', auto_tpl)
        for required in (
            'data-task-step="type"',
            'data-task-step="mail"',
            'data-task-step="platform"',
            'data-task-step="sources"',
            'data-task-step="period"',
            'data-task-step="scenario"',
            'data-task-step="schedule"',
            "data-vk-city-box",
            "data-vk-city-lookup",
            'data-vk-cities-endpoint="/web/tasks/vk-cities"',
            'name="city_id"',
            'id="task-queries"',
            'name="digest"',
            'name="source_types"',
            "task-editor-sources-card",
            "legacy_schedule_block",
        ):
            self.assertIn(required, auto_tpl)
        self.assertIn("bindVkCityLookup", js)
        self.assertIn("/web/tasks/vk-cities", js)
        # Phrase preview must use the same «Типы источников» scope as the task.
        self.assertIn('input[name="source_types"]:checked', js)
        self.assertIn('params.append("source_types", input.value)', js)
        # Missing access is fixed at the point of need, not only in settings.
        self.assertIn("data-vk-connect", auto_tpl)
        self.assertIn("/connections/vk/authorize", auto_tpl)
        self.assertIn('data.code === "population_auth_required"', js)
        self.assertIn('connect.href = "/connections/vk/authorize"', js)
        progress_tpl = (ROOT / "app/web/templates/web/task_run_progress.html").read_text(encoding="utf-8")
        self.assertIn('"/connections/vk/authorize"', progress_tpl)
        self.assertIn('"population_auth_required"', progress_tpl)

    def test_no_raw_cron_or_search_everywhere_and_concise_task_schedules(self):
        auto_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
        card_tpl = (ROOT / "app/web/templates/web/_task_item_card.html").read_text(encoding="utf-8")
        detail_tpl = (ROOT / "app/web/templates/web/task_hub_detail.html").read_text(encoding="utf-8")
        js = (ROOT / "app/static/js/task-editor.js").read_text(encoding="utf-8")

        # 1. No search_everywhere checkbox and no buried <details> on sources step
        sources_section = auto_tpl.split('data-task-step="sources"', 1)[1].split('data-task-step="period"', 1)[0]
        self.assertNotIn('name="search_everywhere"', auto_tpl)
        self.assertNotIn("<details", sources_section)
        self.assertIn('name="source_ids"', sources_section)
        self.assertIn('name="usernames"', sources_section)
        self.assertIn('name="source_types"', sources_section)

        # 2. No city-without-phrases JS blocker when sources are selected
        self.assertNotIn("Укажите хотя бы одну фразу, чтобы использовать фильтр по городу.", js)

        # 3. No raw cron selector in wizard schedule step
        self.assertNotIn("Выражение cron", auto_tpl)
        self.assertIn("legacy_schedule_block(", auto_tpl)

        # 4. Task card & detail display concise human-readable schedule_label
        self.assertIn("item.get('schedule_label')", card_tpl)
        self.assertIn("task-hub-pill--schedule", card_tpl)
        self.assertIn("task.trigger.get('schedule_label')", detail_tpl)

    def test_cron_to_human_concise_weekdays_and_custom_days(self):
        cron_path = ROOT / "app/tasks/cron.py"
        tree = ast.parse(cron_path.read_text(encoding="utf-8"), filename=str(cron_path))
        wanted = {"DOW_RU", "_field", "_expand_dow", "cron_to_human"}
        nodes = [
            node
            for node in tree.body
            if (isinstance(node, ast.FunctionDef) and node.name in wanted)
            or (isinstance(node, ast.Assign) and any(getattr(t, "id", "") in wanted for t in node.targets))
        ]
        scope = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(cron_path), "exec"), scope)
        cron_to_human = scope["cron_to_human"]

        self.assertEqual(cron_to_human(None), "—")
        self.assertEqual(cron_to_human("@once"), "Разово")
        self.assertEqual(cron_to_human("0 9 * * *"), "Ежедневно в 09:00")
        self.assertEqual(cron_to_human("0 9 * * 1-5"), "По будням в 09:00")
        self.assertEqual(cron_to_human("0 9 * * 1,2,3,4,5"), "По будням в 09:00")
        self.assertEqual(cron_to_human("0 10 * * 6,7"), "По выходным в 10:00")
        self.assertEqual(cron_to_human("0 10 * * 6-7"), "По выходным в 10:00")
        self.assertEqual(cron_to_human("0 5 * * 1"), "Еженедельно (Пн) в 05:00")
        self.assertEqual(cron_to_human("30 8 * * 1,3,5"), "Пн, Ср, Пт в 08:30")
        self.assertEqual(cron_to_human("0 */6 * * *"), "Каждые 6 ч")
        self.assertEqual(cron_to_human("0 4 1 * *"), "Ежемесячно 1-го в 04:00")

    def test_social_plan_allows_sources_without_phrases_and_phrases_without_sources(self):
        te_path = ROOT / "app/web/task_editor.py"
        te_src = te_path.read_text(encoding="utf-8")
        tree = ast.parse(te_src, filename=str(te_path))

        # Verify pure helpers: _selected_source_types, _discovery_flags, _normalize_username, _infer_vk_source_type
        helper_names = {"_selected_source_types", "_discovery_flags", "_normalize_username", "_infer_vk_source_type"}
        assign_names = {"_VK_COMMUNITY_SOURCE_TYPES"}
        nodes = [
            node
            for node in tree.body
            if (isinstance(node, ast.FunctionDef) and node.name in helper_names)
            or (isinstance(node, ast.Assign) and any(getattr(t, "id", "") in assign_names for t in node.targets))
        ]
        import re as _re

        class _FakeST:
            def __init__(self, v):
                self.db_value = v

            def __repr__(self):
                return self.db_value

        _all_st = {v: _FakeST(v) for v in ("user", "group", "public", "page", "event", "search", "channel")}

        class _FakeSourceType:
            USER = _all_st["user"]
            GROUP = _all_st["group"]
            PUBLIC = _all_st["public"]
            PAGE = _all_st["page"]
            EVENT = _all_st["event"]
            SEARCH = _all_st["search"]

            @classmethod
            def get_by_value(cls, val):
                return _all_st.get(val)

        scope = {
            "re": _re,
            "SourceType": _FakeSourceType,
            "PLATFORM_SOURCE_TYPES": {
                "vk": [{"value": v} for v in ("user", "group", "public", "page", "event", "search")],
                "telegram": [{"value": v} for v in ("channel", "group", "supergroup", "chat", "user")],
            },
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(te_path), "exec"), scope)

        self.assertEqual(scope["_normalize_username"]("https://vk.com/club12345?from=top"), "club12345")
        self.assertEqual(scope["_normalize_username"]("@durov"), "durov")
        self.assertEqual(scope["_infer_vk_source_type"]("club123", ["user"]).db_value, "group")
        self.assertEqual(scope["_infer_vk_source_type"]("public99", ["user"]).db_value, "public")
        self.assertEqual(scope["_infer_vk_source_type"]("durov", ["group"]).db_value, "group")
        self.assertEqual(scope["_discovery_flags"](["user"]), (True, False))
        self.assertEqual(scope["_discovery_flags"](["group", "public"]), (False, True))
        self.assertEqual(scope["_discovery_flags"](["user", "group"]), (True, True))
        self.assertEqual(scope["_discovery_flags"]([]), (True, True))

        # Verify social_plan code allows selected sources with empty queries even when city is present
        self.assertIn(
            'if platform == "vk" and queries and (form.get("city", "").strip() or form.get("city_id")):', te_src
        )
        self.assertIn('elif platform == "vk" and not queries and (global_search or has_anchor):', te_src)

    def test_draft_persistence_and_repeated_source_types_wiring(self):
        drafts_path = ROOT / "app/services/task_editor_drafts.py"
        drafts_src = drafts_path.read_text(encoding="utf-8")
        tree = ast.parse(drafts_src, filename=str(drafts_path))
        wanted_funcs = {"_draft_value", "clean_fields"}
        wanted_assigns = {"FIELDS"}
        nodes = [
            node
            for node in tree.body
            if (isinstance(node, ast.FunctionDef) and node.name in wanted_funcs)
            or (isinstance(node, ast.Assign) and any(getattr(t, "id", "") in wanted_assigns for t in node.targets))
        ]
        import json as _json
        from collections.abc import Mapping as _Mapping

        scope = {"json": _json, "Mapping": _Mapping}
        exec(
            compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(drafts_path), "exec"), scope
        )

        class _MultiForm(dict):
            def __init__(self, items):
                super().__init__()
                self._lists = {}
                for k, v in items:
                    self._lists.setdefault(k, []).append(v)
                    self[k] = v

            def getlist(self, k):
                return list(self._lists.get(k, []))

        sample = _MultiForm(
            [
                ("_csrf", "secret-token"),
                ("task_type", "social"),
                ("platform", "vk"),
                ("source_ids", "11"),
                ("source_ids", "22"),
                ("source_types", "user"),
                ("source_types", "group"),
                ("usernames", "durov"),
                ("city", "Киров"),
                ("city_id", "66"),
                ("cron_expr", "0 9 * * 1-5"),
                ("pay_with_own_account", "yes"),
            ]
        )
        cleaned = scope["clean_fields"](sample)
        self.assertEqual(cleaned["task_type"], "social")
        self.assertEqual(cleaned["source_ids"], ["11", "22"])
        self.assertEqual(cleaned["source_types"], ["user", "group"])
        self.assertEqual(cleaned["cron_expr"], "0 9 * * 1-5")
        self.assertEqual(cleaned["city_id"], "66")
        self.assertNotIn("pay_with_own_account", cleaned)
        self.assertNotIn("_csrf", cleaned)

        surf_src = (ROOT / "app/web/task_surface.py").read_text(encoding="utf-8")
        compose_src = (ROOT / "app/web/task_compose.py").read_text(encoding="utf-8")
        # Every form_checked call with source_ids must also allow repeated source_types
        for filename, text in [("task_surface.py", surf_src), ("task_compose.py", compose_src)]:
            for line in text.splitlines():
                if "_form_checked(" in line and '"source_ids"' in line:
                    self.assertIn('"source_types"', line, f"Missing source_types in {filename}: {line}")

        self.assertIn('@router.post("/tasks/{task_id}/automation/draft")', surf_src)
        self.assertIn("draft = await read_draft(task_id)", surf_src)
        self.assertIn("await save_draft(task.id, task.version, form)", surf_src)

    def test_cleaner_wizard_markup_stepper_and_focus_hygiene(self):
        auto_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
        qc_tpl = (ROOT / "app/web/templates/web/task_quick_create.html").read_text(encoding="utf-8")
        css = (ROOT / "app/static/css/task-editor.css").read_text(encoding="utf-8")
        js = (ROOT / "app/static/js/task-editor.js").read_text(encoding="utf-8")

        self.assertIn("data-wizard-stepper", auto_tpl)
        self.assertIn("task-editor-choice-card", auto_tpl)
        self.assertIn("task-editor-footer--split", auto_tpl)
        # No floating arrow button inside step_header and no duplicate К задаче link inside review step
        self.assertNotIn('aria-label="Назад" hidden>←</button>', auto_tpl)
        review_section = auto_tpl.split('data-task-step="review"')[1]
        self.assertNotIn(">К задаче<", review_section)

        self.assertIn("data-draft-endpoint", qc_tpl)
        self.assertIn("data-draft-status", qc_tpl)
        self.assertIn("task-editor-top-bar", qc_tpl)

        self.assertIn("h2:focus", css)
        self.assertIn(".task-wizard-stepper[hidden]", css)

        self.assertIn("renderStepper()", js)
        self.assertIn("saveServerDraft", js)
        self.assertIn("clearSessionDraft", js)

    def test_header_without_inline_back_link_collect_only_schedule_and_clean_review(self):
        qc_tpl = (ROOT / "app/web/templates/web/task_quick_create.html").read_text(encoding="utf-8")
        auto_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
        detail_tpl = (ROOT / "app/web/templates/web/task_hub_detail.html").read_text(encoding="utf-8")
        css = (ROOT / "app/static/css/task-editor.css").read_text(encoding="utf-8")
        js = (ROOT / "app/static/js/task-editor.js").read_text(encoding="utf-8")
        te_src = (ROOT / "app/web/task_editor.py").read_text(encoding="utf-8")

        # 1. Card header has no "К задаче" link before the title; back link lives in page_actions outside card
        self.assertIn("{% block page_actions %}", qc_tpl)
        top_bar_section = qc_tpl.split('<div class="task-editor-top-bar">')[1].split("</div>")[0]
        self.assertNotIn("К задаче", top_bar_section)
        self.assertIn("task-editor-top-task", top_bar_section)
        self.assertNotIn("max-width: 26rem", css)
        self.assertIn("flex: 1 1 auto;", css)

        # 2. Collect-only tasks can still configure schedule & social-only option is gated by task_type
        self.assertIn("data-social-only-option", auto_tpl)
        self.assertNotIn("data-no-scenario-submit", auto_tpl)
        self.assertNotIn("Без сценария расписание и сводка не требуются", auto_tpl)
        self.assertIn('{ id: "schedule", label: "Расписание" }', js)
        self.assertIn("socialOnlyOpt.disabled = !isSocialTask", js)
        self.assertIn("{% if 'schedule' in refs %}", detail_tpl)

        # 3. Review step hides internal L1/L2 service-key jargon; VK Source rows default to auto mode
        self.assertNotIn("Поиск по людям и сообществам недоступен с сервисным подключением", auto_tpl)
        self.assertIn('params={"mode": "auto"}', te_src)
        self.assertIn('params={"query": queries[0], "mode": "auto"}', te_src)

    async def test_validate_plan_payer_allows_owner_mode_and_superuser(self):
        plans_path = ROOT / "app/services/task_execution_plans.py"
        plans_src = plans_path.read_text(encoding="utf-8")
        tree = ast.parse(plans_src, filename=str(plans_path))
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "validate_plan_payer")

        class _Err(Exception):
            pass

        scope = {
            "OPERATIONS": {"social.analyze": SimpleNamespace(llm=True), "social.collect": SimpleNamespace(llm=False)},
            "ExecutionPlanError": _Err,
            "select": lambda *a, **k: SimpleNamespace(where=lambda *wa, **wk: None),
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), str(plans_path), "exec"), scope)
        validate_plan_payer = scope["validate_plan_payer"]

        plan_llm = SimpleNamespace(
            steps=[SimpleNamespace(operation="social.analyze")],
            dry_run=False,
            pay_with_own_account=True,
        )

        # 1. Owner mode (PERSONAL_BILLING_ENABLED=False) -> returns principal_id without requiring PersonalBillingAccount
        fake_mods_owner = {
            "app.core.config": _mod("app.core.config", settings=SimpleNamespace(PERSONAL_BILLING_ENABLED=False)),
            "app.models": _mod("app.models", PersonalBillingAccount=object(), User=object()),
        }
        with patch.dict(sys.modules, fake_mods_owner):
            payer = await validate_plan_payer(
                SimpleNamespace(get=AsyncMock(), scalar=AsyncMock(return_value=None)), plan_llm, 42
            )
        self.assertEqual(payer, 42)

        # 2. Superuser with PERSONAL_BILLING_ENABLED=True -> returns principal_id without blocking
        fake_mods_su = {
            "app.core.config": _mod("app.core.config", settings=SimpleNamespace(PERSONAL_BILLING_ENABLED=True)),
            "app.models": _mod("app.models", PersonalBillingAccount=object(), User=object()),
        }
        su_session = SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(id=7, is_superuser=True)),
            scalar=AsyncMock(return_value=None),
        )
        with patch.dict(sys.modules, fake_mods_su):
            payer_su = await validate_plan_payer(su_session, plan_llm, 7)
        self.assertEqual(payer_su, 7)

    def test_no_payer_checkbox_no_duplicate_modal_title_and_vanilla_schedule_builder(self):
        auto_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
        qc_tpl = (ROOT / "app/web/templates/web/task_quick_create.html").read_text(encoding="utf-8")
        sched_tpl = (ROOT / "app/web/templates/web/_task_schedule_fields.html").read_text(encoding="utf-8")
        sched_js = (ROOT / "app/static/js/task-schedule.js").read_text(encoding="utf-8")
        te_src = (ROOT / "app/web/task_editor.py").read_text(encoding="utf-8")

        self.assertNotIn("Оплачивать анализ из моего аккаунта", auto_tpl)
        self.assertNotIn("Анализ оплачивается из вашего аккаунта", auto_tpl)
        self.assertIn('"pay_with_own_account": bool(scenario_id),', te_src)

        self.assertIn(
            "{% if not embedded_editor and editing_task and not compose_editor and editing_task.title %}", qc_tpl
        )

        self.assertNotIn("x-data=", sched_tpl)
        self.assertIn("data-schedule-builder", sched_tpl)
        self.assertIn("data-sched-preset=", sched_tpl)
        self.assertIn("data-sched-day=", sched_tpl)
        self.assertIn("initTaskScheduleBuilders", sched_js)


if __name__ == "__main__":
    unittest.main()
