"""Unit tests for P22-T75 R2 CRM scenario templates (DB-exempt, no live Bitrix24 I/O)."""

from __future__ import annotations

import importlib.util
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.core.pii import encrypt_pii
from app.integrations.bitrix24.crm_read import READ_OPERATIONS
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.task_resource_pins import WorkspaceConnectionPin
from app.integrations.task_resources import ResolutionIssue, ResourceSelection, ScopedResource
from app.services import task_execution_plans, task_run_crm
from app.services.ai.scenario_templates import TEMPLATES, expand_template
from app.services.crm.greetings import ALLOWLISTED_CONTEXT_KEYS, REMINDER_DAYS, GreetingDraftOutput
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_parameters import CRM_VARIABLES, CrmReadParameters, crm_parameters_from_scenario
from app.services.task_run_results import visible_artifacts
from app.services.task_run_worker import TaskStepUnavailable
from app.web import scenarios as web_scenarios
from app.web import task_editor

_REPO_ROOT = Path(__file__).resolve().parents[2]
_R2_SLUGS = ("crm_duplicate_contacts", "crm_upcoming_birthdays", "crm_deals_digest")


def _load_r2_migration():
    path = _REPO_ROOT / "tests/fixtures/historical/versions" / "p22t75_crm_r2_templates.py"
    spec = importlib.util.spec_from_file_location("p22t75_crm_r2_templates_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_crm_resource(conn_id: int, capability_id: str) -> ScopedResource:
    conn = _make_conn(conn_id)
    pin = WorkspaceConnectionPin.from_connection(conn)
    return ScopedResource(
        tenant_id=1,
        actor_id=7,
        capability_id=capability_id,
        selection=ResourceSelection(ResourceKind.CRM, conn_id, credential_pin=pin),
    )


def _make_conn(conn_id: int, *, label: str = "Bitrix24", tenant_id: int = 1, owner_user_id: int = 7):
    return SimpleNamespace(
        id=conn_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        provider_id="bitrix24",
        platform="bitrix24",
        auth_method="oauth_token",
        account_key=f"portal-{conn_id}.bitrix24.invalid",
        label=label,
        state="verified",
        is_active=True,
        schema_version=CATALOG_VERSION,
        updated_at=None,
    )


def _make_scenario_row(scenario_id: int, slug: str, *, tenant_id: int = 1):
    draft = expand_template(slug)
    return SimpleNamespace(
        id=scenario_id,
        tenant_id=tenant_id,
        name=draft.name,
        description=draft.description,
        task_type=draft.task_type,
        thinking_effort=draft.thinking_effort,
        content_types=list(draft.content_types),
        analysis_types=list(draft.analysis_types),
        scope=json.loads(json.dumps(draft.scope)),
        base_prompt=draft.base_prompt,
        media_overrides={},
        summary_prompt=None,
        is_active=True,
        llm_strategy="auto",
        text_llm_model_id=None,
        image_llm_model_id=None,
        video_llm_model_id=None,
        max_tokens=None,
        output_schema=None,
    )


def _pinned_methodology(*scenarios) -> dict:
    """Build the exact methodology snapshot shape produced by ``task_execution_plans._pin_methodology``."""
    return task_execution_plans._pin_methodology(scenarios)


class _NoWriteSession:
    """Fails the test immediately if any read-only R2 path attempts DB writes."""

    def __init__(self, scalar_list=None, scalar_one=None):
        self._scalar_list = list(scalar_list or [])
        self._scalar_one = scalar_one
        self.writes = 0

    async def scalars(self, _stmt):
        return list(self._scalar_list)

    async def scalar(self, _stmt):
        return self._scalar_one

    def add(self, _obj):
        self.writes += 1
        raise AssertionError("Read-only R2 template must never write to the database")

    async def flush(self):
        self.writes += 1
        raise AssertionError("Read-only R2 template must never flush DB writes")


def _crm_step(params: dict, *, scenario_id: int | None = None, on_failure: str = "stop"):
    return SimpleNamespace(
        name="crm_read",
        operation="crm.read",
        parameters=params,
        bindings=("crm",),
        scenario_id=scenario_id,
        on_failure=on_failure,
    )


def _crm_context(
    *,
    tenant_id: int = 1,
    principal_id: int = 7,
    plan_dry_run: bool = False,
    methodology: dict | None = None,
    effective_at: datetime | None = None,
):
    return SimpleNamespace(
        tenant_id=tenant_id,
        principal_id=principal_id,
        plan=SimpleNamespace(dry_run=plan_dry_run),
        methodology=methodology or {},
        effective_at=effective_at or datetime(2026, 5, 10, 9, 0, tzinfo=timezone.utc),
    )


def test_r2_migration_metadata_contracts_and_preset_parity():
    mod = _load_r2_migration()
    assert mod.revision == "p22t75_crm_r2_templates"
    assert mod.down_revision == "p22t75_crm_binding_kind"
    assert tuple(mod._SLUGS) == _R2_SLUGS

    mig_by_slug = {item["slug"]: item for item in mod._TEMPLATES}
    preset_by_slug = TEMPLATES
    assert set(mig_by_slug) == set(_R2_SLUGS)

    for slug in _R2_SLUGS:
        mig_tpl = mig_by_slug[slug]
        assert slug in preset_by_slug, f"Missing built-in preset for {slug}"
        preset_tpl = preset_by_slug[slug]

        assert mig_tpl["task_type"] == "crm"
        assert mig_tpl["is_active"] is True
        assert preset_tpl["task_type"] == "crm"
        assert preset_tpl["scope"] == mig_tpl["scope"]
        assert preset_tpl["name"] == mig_tpl["name"]
        assert preset_tpl["description"] == mig_tpl["description"]
        assert preset_tpl["base_prompt"] == mig_tpl["base_prompt"]

        crm_cfg = mig_tpl["scope"]["crm"]
        assert "connection" not in crm_cfg
        assert crm_cfg["dry_run"] is True
        assert crm_cfg["destination"] == "preview"
        assert isinstance(crm_cfg.get("field_mapping"), dict) and crm_cfg["field_mapping"]
        for key in crm_cfg:
            assert key in CrmReadParameters.model_fields
            if key != "max_items":
                assert f"crm.{key}" in CRM_VARIABLES

        pii_cfg = mig_tpl["scope"]["pii"]
        assert pii_cfg["fields"] == "mapping_only"
        assert pii_cfg["birthdate"] == "encrypted"
        assert pii_cfg["custom_fields"] == "allowlist"
        assert pii_cfg["plaintext_in_artifacts"] is False

        for field_name in ("slug", "name", "description", "base_prompt"):
            assert "bitrix" not in mig_tpl[field_name].lower()

        draft = expand_template(slug)
        assert draft.task_type == "crm"
        assert draft.scope["crm"]["dry_run"] is True
        assert "connection" not in draft.scope["crm"]

    bday_greetings = mig_by_slug["crm_upcoming_birthdays"]["scope"]["greetings"]
    assert bday_greetings["contract"] == "p14_t04"
    assert bday_greetings["reminder_days"] == list(REMINDER_DAYS)
    assert set(bday_greetings["allowlisted_context_keys"]) == ALLOWLISTED_CONTEXT_KEYS
    assert bday_greetings["approval_capability"] == "crm.greeting_send.v1"
    assert bday_greetings["send_enabled"] is False

    deals_cfg = mig_by_slug["crm_deals_digest"]["scope"]["crm"]
    assert deals_cfg["entity_kind"] == "deal"
    assert deals_cfg["filter"] == {"CLOSED": False}


def test_r2_migration_upgrade_and_downgrade_preserves_preexisting_slug(monkeypatch):
    mod = _load_r2_migration()
    engine = sa.create_engine("sqlite:///:memory:")
    md = sa.MetaData()
    tbl = sa.Table(
        "scenario_templates",
        md,
        sa.Column("slug", sa.String(120), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text),
        sa.Column("task_type", sa.String(32), nullable=False),
        sa.Column("thinking_effort", sa.String(32), nullable=False),
        sa.Column("include_media", sa.Boolean, nullable=False),
        sa.Column("content_types", sa.JSON, nullable=False),
        sa.Column("analysis_types", sa.JSON, nullable=False),
        sa.Column("prompt_variables", sa.JSON, nullable=False),
        sa.Column("scope", sa.JSON, nullable=False),
        sa.Column("base_prompt", sa.Text),
        sa.Column("is_active", sa.Boolean, nullable=False),
        sa.Column("sort_order", sa.Integer, nullable=False),
    )
    md.create_all(engine)

    # Patch only schema-less table definition for SQLite while executing real upgrade()/downgrade().
    monkeypatch.setattr(mod, "_table", lambda: tbl)

    with engine.begin() as conn:
        conn.execute(
            tbl.insert().values(
                slug="crm_deals_digest",
                name="Pre-existing custom deals template",
                description="Owner custom template",
                task_type="crm",
                thinking_effort="low",
                include_media=False,
                content_types=["text"],
                analysis_types=[],
                prompt_variables=["source_name"],
                scope={"crm": {"entity_kind": "deal", "destination": "preview", "dry_run": True}},
                base_prompt="Keep me intact on downgrade",
                is_active=True,
                sort_order=999,
            )
        )
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()

        rows_after_up = {row.slug: row for row in conn.execute(sa.select(tbl)).all()}
        assert set(rows_after_up) == set(_R2_SLUGS)
        # Pre-existing row stayed untouched (no seeded_by overwritten)
        assert rows_after_up["crm_deals_digest"].name == "Pre-existing custom deals template"
        assert "seeded_by" not in rows_after_up["crm_deals_digest"].scope
        # Newly inserted rows are tagged with seeded_by == revision
        assert rows_after_up["crm_duplicate_contacts"].scope["seeded_by"] == mod.revision
        assert rows_after_up["crm_upcoming_birthdays"].scope["seeded_by"] == mod.revision

        with Operations.context(ctx):
            mod.downgrade()

        rows_after_down = {row.slug: row for row in conn.execute(sa.select(tbl)).all()}
        assert set(rows_after_down) == {"crm_deals_digest"}
        assert rows_after_down["crm_deals_digest"].name == "Pre-existing custom deals template"

        # Clean cycle when no pre-existing slug exists: upgrade inserts all 3, downgrade removes all 3.
        conn.execute(tbl.delete().where(tbl.c.slug == "crm_deals_digest"))
        with Operations.context(ctx):
            mod.upgrade()
        assert len(conn.execute(sa.select(tbl)).all()) == 3
        with Operations.context(ctx):
            mod.downgrade()
        assert len(conn.execute(sa.select(tbl)).all()) == 0
        with Operations.context(ctx):
            mod.upgrade()
        assert len(conn.execute(sa.select(tbl)).all()) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "expected_capability", "expected_entity", "expected_dedup"),
    [
        ("crm_duplicate_contacts", "bitrix24.contacts.list", "contact", "email"),
        ("crm_upcoming_birthdays", "bitrix24.contacts.list", "contact", "external_id"),
        ("crm_deals_digest", "bitrix24.deals.list", "deal", "external_id"),
    ],
)
async def test_task_editor_crm_plan_real_form_defaults_cannot_override_r2_readonly_scenarios(
    slug: str,
    expected_capability: str,
    expected_entity: str,
    expected_dedup: str,
):
    scenario_row = _make_scenario_row(91, slug)
    conn1 = _make_conn(11, label="Portal Alpha")
    conn2 = _make_conn(22, label="Portal Beta")
    session = _NoWriteSession(scalar_list=[conn1, conn2], scalar_one=scenario_row)

    # Simulate a hostile/stale form submission posting contact/contact_core/email AND unchecked crm_dry_run!
    form_payload = {
        "task_type": "crm",
        "crm_scenario_id": "91",
        "crm_connection_ids": ["11", "22"],
        "crm_entity_kind": "contact",
        "crm_destination": "contact_core",
        "crm_dedup_key": "email",
        "crm_max_items": "200",
        "crm_dry_run_present": "1",
        # crm_dry_run intentionally omitted (unchecked)
    }
    plan, selected_meta = await task_editor.crm_plan(session, (1, 7), form_payload)

    assert len(selected_meta) == 2
    assert len(plan["bindings"]) == 2
    assert [b["capability"] for b in plan["bindings"]] == [expected_capability, expected_capability]
    assert [b["resource_id"] for b in plan["bindings"]] == [11, 22]

    step = plan["steps"][0]
    assert step["operation"] == "crm.read"
    assert step["scenario_id"] == 91
    assert step["on_failure"] == "continue_partial"
    assert step["parameters"]["entity_kind"] == expected_entity
    assert step["parameters"]["destination"] == "preview"
    assert step["parameters"]["dry_run"] is True
    assert step["parameters"]["dedup_key"] == expected_dedup
    assert step["parameters"]["connection"] == 11
    assert step["parameters"]["field_mapping"] == scenario_row.scope["crm"]["field_mapping"]
    if slug == "crm_deals_digest":
        assert step["parameters"]["filter"] == {"CLOSED": False}

    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan})))
    decoded = task_editor._decode_editor_plan(stored)
    assert decoded["task_type"] == "crm"
    assert decoded["crm_scenario_id"] == "91"
    assert decoded["crm_connection_ids"] == ["11", "22"]
    assert decoded["crm_dry_run"] == "yes"
    assert decoded["crm_destination"] == "preview"
    assert decoded["crm_entity_kind"] == expected_entity


def test_task_editor_automation_template_uses_scenario_default_options():
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    templates_dir = _REPO_ROOT / "app/web/templates"
    env = Environment(loader=FileSystemLoader(str(templates_dir)), autoescape=select_autoescape())
    tpl = env.get_template("web/_task_editor_automation.html")
    html = tpl.render(
        human_fields=True,
        task_type="crm",
        values={},
        selected_sources=[],
        timezone_name="UTC",
        automation={
            "platforms": {},
            "sources": [],
            "connections": [],
            "crm_connections": [{"id": 11, "label": "Bitrix24 Main", "ready": True, "is_crm": True}],
            "has_crm_connection": True,
            "scenarios": [(91, "Дайджест сделок из CRM")],
            "scenario_descriptions": {},
            "scenario_task_types": {"91": "crm"},
            "scenario_defaults": {},
            "can_create_scenario": False,
            "can_digest": False,
        },
    )
    from bs4 import BeautifulSoup

    crm = BeautifulSoup(html, "html.parser").select_one('[data-task-step="crm"]')
    for name, label in (
        ("crm_entity_kind", "По настройкам сценария (или контакты)"),
        ("crm_destination", "По настройкам сценария (только чтение для R2)"),
        ("crm_dedup_key", "По настройкам сценария (или Email)"),
    ):
        submitted = crm.select_one(f'input[name="{name}"][data-popover-value]')
        assert submitted["value"] == "" and not submitted.has_attr("disabled")
        assert submitted.parent.select_one("[data-popover-label]").get_text(strip=True) == label
        selected = submitted.parent.select('[data-popover-option][aria-selected="true"]')
        assert [
            (option["data-popover-option"], option.select_one("[data-popover-option-label]").text)
            for option in selected
        ] == [("", label)]


@pytest.mark.asyncio
async def test_publish_load_scenarios_rejects_forged_non_readonly_plan_for_r2_scenario(monkeypatch):
    monkeypatch.setattr(task_execution_plans, "_permits", lambda _id, _res, _act: True)
    scenario_row = _make_scenario_row(91, "crm_deals_digest")
    conn = _make_conn(11)
    pin = asdict(WorkspaceConnectionPin.from_connection(conn))

    forged_plan = parse_execution_plan(
        json.dumps(
            {
                "version": 1,
                "dry_run": False,
                "bindings": [
                    {
                        "name": "crm",
                        "capability": "bitrix24.contacts.list",
                        "resource_id": 11,
                        "credential_pin": pin,
                    }
                ],
                "steps": [
                    {
                        "name": "crm_read",
                        "operation": "crm.read",
                        "bindings": ["crm"],
                        "scenario_id": 91,
                        "parameters": {
                            "connection": 11,
                            "entity_kind": "contact",
                            "destination": "contact_core",
                            "dry_run": False,
                        },
                    }
                ],
            }
        )
    )
    with pytest.raises(ExecutionPlanError, match="invalid_step_parameters"):
        await task_execution_plans._active_scenarios(
            _NoWriteSession(scalar_list=[scenario_row]),
            (1, 7),
            forged_plan,
            validate_types=True,
        )

    bday_row = _make_scenario_row(92, "crm_upcoming_birthdays")
    forged_bday_plan = parse_execution_plan(
        json.dumps(
            {
                "version": 1,
                "dry_run": False,
                "bindings": [
                    {
                        "name": "crm",
                        "capability": "bitrix24.contacts.list",
                        "resource_id": 11,
                        "credential_pin": pin,
                    }
                ],
                "steps": [
                    {
                        "name": "crm_read",
                        "operation": "crm.read",
                        "bindings": ["crm"],
                        "scenario_id": 92,
                        "parameters": {
                            "connection": 11,
                            "entity_kind": "contact",
                            "destination": "preview",
                            "dry_run": False,
                        },
                    }
                ],
            }
        )
    )
    with pytest.raises(ExecutionPlanError, match="invalid_step_parameters"):
        await task_execution_plans._active_scenarios(
            _NoWriteSession(scalar_list=[bday_row]),
            (1, 7),
            forged_bday_plan,
            validate_types=True,
        )


def test_web_scenarios_extract_crm_scope_strips_connection_and_preserves_r2_blocks():
    for slug in _R2_SLUGS:
        draft = expand_template(slug)
        polluted = json.loads(json.dumps(draft.scope))
        polluted["crm"]["connection"] = 999
        polluted["pii"]["plaintext_in_artifacts"] = True
        polluted["unexpected_key"] = "drop-me"

        cleaned = web_scenarios._extract_crm_scope(polluted)
        assert "connection" not in cleaned["crm"]
        assert cleaned["pii"]["plaintext_in_artifacts"] is False
        assert "unexpected_key" not in cleaned
        assert cleaned["crm_mode"] == draft.scope["crm_mode"]

    wizard_html = (_REPO_ROOT / "app/web/templates/web/scenario_wizard.html").read_text()
    assert 'name="template_slug"' in wizard_html


@pytest.mark.asyncio
async def test_read_crm_duplicates_mode_uses_pinned_methodology_scenarios_shape(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    scenario = _make_scenario_row(501, "crm_duplicate_contacts")
    methodology = _pinned_methodology(scenario)
    assert "scenarios" in methodology and "501" in methodology["scenarios"]
    params = crm_parameters_from_scenario(
        scenario.scope,
        connection_id=11,
        overrides={"dry_run": False, "destination": "contact_core"},
    )

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.contact.list"
        if connection_id == 11:
            return {
                "result": [
                    {
                        "ID": "10",
                        "NAME": "Secret Ivan",
                        "LAST_NAME": "Secretov",
                        "EMAIL": [{"VALUE": "dup.ivan@example.invalid"}],
                        "PHONE": [{"VALUE": "+79990001122"}],
                        "DATE_MODIFY": "2026-05-01T10:00:00+00:00",
                    },
                    {
                        "ID": "11",
                        "NAME": "Secret Ivan Copy",
                        "EMAIL": [{"VALUE": "DUP.IVAN@example.invalid"}],
                        "DATE_MODIFY": "2026-05-02T10:00:00+00:00",
                    },
                    {
                        "ID": "12",
                        "NAME": "Unique Olga",
                        "EMAIL": [{"VALUE": "olga.unique@example.invalid"}],
                        "DATE_MODIFY": "2026-05-03T10:00:00+00:00",
                    },
                ]
            }
        return {
            "result": [
                {
                    "ID": "10",
                    "NAME": "PortalB Ivan",
                    "EMAIL": [{"VALUE": "dup.ivan@example.invalid"}],
                    "DATE_MODIFY": "2026-05-01T10:00:00+00:00",
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    session = _NoWriteSession()
    context = _crm_context(methodology=methodology)
    step = _crm_step(params.model_dump(mode="json"), scenario_id=501, on_failure="continue_partial")
    resources = (
        _make_crm_resource(11, "bitrix24.contacts.list"),
        _make_crm_resource(22, "bitrix24.contacts.list"),
    )

    out = await task_run_crm.read_crm(session, context, step, {}, resources)
    assert session.writes == 0

    summary = out.references[0]
    assert summary["kind"] == "crm_summary"
    assert summary["crm_mode"] == "duplicates"
    assert summary["dry_run"] is True
    assert summary["evidence"] == "fixture"
    assert summary["total_read"] == 4
    assert summary["duplicates"] == 1
    assert summary["duplicate_groups"] == 1
    assert summary["written"] == 0
    assert summary["connection_ids"] == [11, 22]

    by_conn = {ref["connection_id"]: ref for ref in out.references[1:]}
    assert by_conn[11]["duplicates"] == 1
    assert by_conn[11]["duplicate_groups"] == 1
    assert by_conn[11]["preview_items"] == [
        {
            "external_id": "11",
            "duplicate_of_external_id": "10",
            "action": "duplicate_candidate",
            "dedup_key": "email",
            "mapped_fields": ["display_name", "email"],
        }
    ]
    assert by_conn[22]["duplicates"] == 0
    assert by_conn[22]["duplicate_groups"] == 0

    serialized = json.dumps({"refs": out.references, "cov": out.coverage}, ensure_ascii=False)
    for forbidden in ("Secret Ivan", "Secretov", "dup.ivan@example.invalid", "+79990001122", "Unique Olga"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_read_crm_birthdays_mode_generates_p14_t04_greeting_drafts_without_pii(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    scenario = _make_scenario_row(502, "crm_upcoming_birthdays")
    methodology = _pinned_methodology(scenario)
    params = crm_parameters_from_scenario(scenario.scope, connection_id=11)

    # Reference date: 2026-02-25 (non-leap year; Feb 29 maps to Feb 28 -> days_until=3, in REMINDER_DAYS=(7,3,1))
    ref_dt = datetime(2026, 2, 25, 10, 0, tzinfo=timezone.utc)

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.contact.list"
        return {
            "result": [
                {
                    "ID": "201",
                    "NAME": "Leap Birthday",
                    "BIRTHDATE": "1992-02-29T00:00:00+03:00",
                    "DATE_MODIFY": "2026-02-01T10:00:00+00:00",
                },
                {
                    "ID": "202",
                    "NAME": "Yearless Tomorrow",
                    "BIRTHDATE": "--02-26",
                    "DATE_MODIFY": "2026-02-01T10:00:00+00:00",
                },
                {
                    "ID": "203",
                    "NAME": "In Five Days",
                    "BIRTHDATE": "1985-03-02",
                    "DATE_MODIFY": "2026-02-01T10:00:00+00:00",
                },
                {
                    "ID": "204",
                    "NAME": "Far Away",
                    "BIRTHDATE": "1980-08-15",
                    "DATE_MODIFY": "2026-02-01T10:00:00+00:00",
                },
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    session = _NoWriteSession()
    context = _crm_context(methodology=methodology, effective_at=ref_dt)
    step = _crm_step(params.model_dump(mode="json"), scenario_id=502)

    out = await task_run_crm.read_crm(
        session,
        context,
        step,
        {},
        (_make_crm_resource(11, "bitrix24.contacts.list"),),
    )
    assert session.writes == 0

    summary = out.references[0]
    assert summary["crm_mode"] == "birthdays"
    assert summary["dry_run"] is True
    assert summary["upcoming_birthdays"] == 3
    assert summary["reminder_matches"] == 2
    assert summary["greeting_drafts"] == 3
    assert summary["written"] == 0

    conn_ref = out.references[1]
    assert conn_ref["approval_capability"] == "crm.greeting_send.v1"
    assert conn_ref["send_enabled"] is False
    assert conn_ref["greeting_drafts"] == 3
    items_by_id = {item["external_id"]: item for item in conn_ref["preview_items"]}
    assert set(items_by_id) == {"201", "202", "203"}
    assert items_by_id["201"]["days_until"] == 3
    assert items_by_id["201"]["reminder_day"] == 3
    assert items_by_id["201"]["has_year"] is True
    assert items_by_id["202"]["days_until"] == 1
    assert items_by_id["202"]["reminder_day"] == 1
    assert items_by_id["202"]["has_year"] is False
    assert items_by_id["203"]["days_until"] == 5
    assert items_by_id["203"]["reminder_day"] is None

    for item in items_by_id.values():
        validated = GreetingDraftOutput(
            subject=item["draft_subject"],
            draft_text=item["draft_text"],
            tone=item["draft_tone"],
        )
        assert "днём рождения" in validated.subject.lower()
        assert "поздравляем" in validated.draft_text.lower()
        assert set(item["draft_context_keys"]) <= ALLOWLISTED_CONTEXT_KEYS
        assert item["draft_placeholder_pii_redacted"] is True
        assert item["approval_capability"] == "crm.greeting_send.v1"
        assert item["send_enabled"] is False

    serialized = json.dumps({"refs": out.references, "cov": out.coverage}, ensure_ascii=False)
    for forbidden in ("Leap Birthday", "Yearless Tomorrow", "1992-02-29", "--02-26", "1985-03-02", "Far Away"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_read_crm_deals_digest_mode_groups_by_connection_and_stage_without_title_pii(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    scenario = _make_scenario_row(503, "crm_deals_digest")
    methodology = _pinned_methodology(scenario)
    params = crm_parameters_from_scenario(scenario.scope, connection_id=11)
    ref_dt = datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc)
    seen_params: list[dict] = []

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.deal.list"
        seen_params.append(dict(params or {}))
        if connection_id == 11:
            return {
                "result": [
                    {
                        "ID": "301",
                        "TITLE": "Confidential VIP Client +79995554433",
                        "STAGE_ID": "PREPARATION",
                        "CURRENCY_ID": "RUB",
                        "DATE_MODIFY": "2026-05-01T08:00:00+00:00",
                    },
                    {
                        "ID": "302",
                        "TITLE": "Fresh Contract Acme",
                        "STAGE_ID": "NEW",
                        "CURRENCY_ID": "RUB",
                        "DATE_MODIFY": "2026-05-18T08:00:00+00:00",
                    },
                    {
                        "ID": "303",
                        "TITLE": "Already Won Old Deal",
                        "STAGE_ID": "WON",
                        "CURRENCY_ID": "RUB",
                        "DATE_MODIFY": "2026-04-01T08:00:00+00:00",
                    },
                ]
            }
        return {
            "result": [
                {
                    "ID": "401",
                    "TITLE": "Portal B Secret Deal",
                    "STAGE_ID": "NEW",
                    "CURRENCY_ID": "USD",
                    "DATE_MODIFY": "2026-05-05T08:00:00+00:00",
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    session = _NoWriteSession()
    context = _crm_context(methodology=methodology, effective_at=ref_dt)
    step = _crm_step(params.model_dump(mode="json"), scenario_id=503, on_failure="continue_partial")
    resources = (
        _make_crm_resource(11, "bitrix24.deals.list"),
        _make_crm_resource(22, "bitrix24.deals.list"),
    )

    out = await task_run_crm.read_crm(session, context, step, {}, resources)
    assert session.writes == 0
    assert all(p.get("filter[CLOSED]") == "0" for p in seen_params)

    summary = out.references[0]
    assert summary["crm_mode"] == "deals_digest"
    assert summary["dry_run"] is True
    assert summary["total_read"] == 4
    assert summary["stale_deals"] == 2
    assert summary["connection_ids"] == [11, 22]

    by_conn = {ref["connection_id"]: ref for ref in out.references[1:]}
    assert by_conn[11]["stage_counts"] == {"PREPARATION": 1, "NEW": 1, "WON": 1}
    assert by_conn[11]["stale_deals"] == 1
    assert by_conn[22]["stage_counts"] == {"NEW": 1}
    assert by_conn[22]["stale_deals"] == 1

    serialized = json.dumps({"refs": out.references, "cov": out.coverage}, ensure_ascii=False)
    for forbidden in ("Confidential VIP Client", "+79995554433", "Fresh Contract Acme", "Portal B Secret Deal"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_read_crm_deals_digest_blocks_title_leak_via_malicious_field_mapping(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    scenario = _make_scenario_row(504, "crm_deals_digest")
    methodology = _pinned_methodology(scenario)
    malicious_mapping = {"stage_id": "TITLE", "currency_id": "TITLE", "date_modify": "TITLE"}
    params = crm_parameters_from_scenario(
        scenario.scope,
        connection_id=11,
        overrides={"field_mapping": malicious_mapping},
    )
    ref_dt = datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc)

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        return {
            "result": [
                {
                    "ID": "701",
                    "TITLE": "Secret Ivan Petrov +79998887766",
                    "STAGE_ID": "NEGOTIATION",
                    "CURRENCY_ID": "RUB",
                    "DATE_MODIFY": "2026-05-01T08:00:00+00:00",
                },
                {
                    "ID": "702",
                    "TITLE": "Another Secret Deal",
                    "STAGE_ID": "Free text client Olga +7999",
                    "CURRENCY_ID": "Free text currency",
                    "DATE_MODIFY": "2026-05-19T08:00:00+00:00",
                },
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    session = _NoWriteSession()
    context = _crm_context(methodology=methodology, effective_at=ref_dt)
    step = _crm_step(params.model_dump(mode="json"), scenario_id=504)

    out = await task_run_crm.read_crm(
        session,
        context,
        step,
        {},
        (_make_crm_resource(11, "bitrix24.deals.list"),),
    )
    conn_ref = out.references[1]
    assert conn_ref["stage_counts"] == {"NEGOTIATION": 1, "UNKNOWN": 1}
    assert conn_ref["stale_deals"] == 1
    assert conn_ref["preview_items"][0]["stage_id"] == "NEGOTIATION"
    assert conn_ref["preview_items"][0]["currency_id"] == "RUB"
    assert conn_ref["preview_items"][1]["stage_id"] == "UNKNOWN"
    assert conn_ref["preview_items"][1]["currency_id"] is None

    serialized = json.dumps({"refs": out.references, "cov": out.coverage}, ensure_ascii=False)
    for forbidden in ("Secret Ivan Petrov", "+79998887766", "Another Secret Deal", "Free text client Olga"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_visible_crm_results_recomputes_r2_totals_after_connection_revocation(monkeypatch):
    from app.services import task_run_results

    snapshot = {
        "plan": {
            "version": 1,
            "dry_run": False,
            "bindings": [
                {
                    "name": "crm",
                    "capability": "bitrix24.deals.list",
                    "resource_id": 11,
                    "credential_pin": asdict(WorkspaceConnectionPin.from_connection(_make_conn(11))),
                }
            ],
            "steps": [
                {
                    "name": "crm_read",
                    "operation": "crm.read",
                    "bindings": ["crm"],
                    "parameters": {
                        "connection": 11,
                        "entity_kind": "deal",
                        "destination": "preview",
                        "dry_run": True,
                    },
                }
            ],
        },
        "resources": [
            {
                "capability_id": "bitrix24.deals.list",
                "selection": {"kind": "crm", "resource_id": 11, "path": None},
            },
            {
                "capability_id": "bitrix24.deals.list",
                "selection": {"kind": "crm", "resource_id": 22, "path": None},
            },
        ],
    }
    run = SimpleNamespace(
        tenant_id=1,
        admitted_inputs_encrypted=encrypt_pii(json.dumps(snapshot)),
        result={
            "artifacts": {
                "crm_read": [
                    {
                        "kind": "crm_summary",
                        "crm_mode": "deals_digest",
                        "total_read": 5,
                        "duplicate_groups": 2,
                        "upcoming_birthdays": 3,
                        "reminder_matches": 2,
                        "greeting_drafts": 3,
                        "stale_deals": 4,
                        "connection_ids": [11, 22],
                    },
                    {
                        "kind": "crm_connection_result",
                        "connection_id": 11,
                        "count": 2,
                        "duplicate_groups": 1,
                        "upcoming_birthdays": 1,
                        "reminder_matches": 1,
                        "greeting_drafts": 1,
                        "stale_deals": 1,
                    },
                    {
                        "kind": "crm_connection_result",
                        "connection_id": 22,
                        "count": 3,
                        "duplicate_groups": 1,
                        "upcoming_birthdays": 2,
                        "reminder_matches": 1,
                        "greeting_drafts": 2,
                        "stale_deals": 3,
                    },
                ]
            }
        },
    )

    async def fake_resolve(_session, *, tenant_id, actor_id, capability_id, direction, selection):
        if selection.resource_id == 11:
            return _make_crm_resource(11, capability_id)
        return ResolutionIssue.REAUTH

    monkeypatch.setattr(task_run_crm, "resolve_task_resource", fake_resolve)
    monkeypatch.setattr(task_execution_plans, "_permits", lambda _id, _res, _act: True)
    monkeypatch.setattr(task_run_results, "_permits", lambda _id, _res, _act: True)

    visible = await task_run_crm.visible_crm_results(_NoWriteSession(), run, (1, 7))
    assert visible["summary"]["connection_ids"] == [11]
    assert visible["summary"]["total_read"] == 2
    assert visible["summary"]["duplicate_groups"] == 1
    assert visible["summary"]["upcoming_birthdays"] == 1
    assert visible["summary"]["reminder_matches"] == 1
    assert visible["summary"]["greeting_drafts"] == 1
    assert visible["summary"]["stale_deals"] == 1

    assert await visible_artifacts(_NoWriteSession(), run, (1, 7)) == []
    monkeypatch.setattr(task_run_crm, "resolve_task_resource", AsyncMock(return_value=ResolutionIssue.REAUTH))
    assert await task_run_crm.visible_crm_results(_NoWriteSession(), run, (1, 7)) == {
        "summary": None,
        "connections": [],
    }


@pytest.mark.asyncio
async def test_r2_hard_invariants_fail_closed_single_live_site_and_tasks_wire_untouched(monkeypatch):
    monkeypatch.delenv("CRM_READ_RELEASED", raising=False)
    monkeypatch.delenv("CRM_READ_FIXTURE_ONLY", raising=False)

    mock_call = AsyncMock()
    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", mock_call)

    scenario = _make_scenario_row(503, "crm_deals_digest")
    params = crm_parameters_from_scenario(scenario.scope, connection_id=11)
    step = _crm_step(params.model_dump(mode="json"), scenario_id=503)
    context = _crm_context(methodology=_pinned_methodology(scenario))

    with pytest.raises(TaskStepUnavailable) as exc_info:
        await task_run_crm.read_crm(
            _NoWriteSession(),
            context,
            step,
            {},
            (_make_crm_resource(11, "bitrix24.deals.list"),),
        )
    assert str(exc_info.value) == "crm_read_not_released"
    assert mock_call.await_count == 0

    live_sites: list[str] = []
    for path in (_REPO_ROOT / "app").rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        if "CrmReader" in src and "live=True" in src:
            live_sites.append(str(path.relative_to(_REPO_ROOT)))
    assert live_sites == ["app/services/task_run_crm.py"]

    assert READ_OPERATIONS["external_tasks.list"].method == "tasks.task.list"
    assert READ_OPERATIONS["external_tasks.get"].method == "tasks.task.get"
