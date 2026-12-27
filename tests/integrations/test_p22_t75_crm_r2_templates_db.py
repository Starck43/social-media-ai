"""Real PostgreSQL acceptance tests for P22-T75 R2 CRM templates (no live Bitrix24 I/O)."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, func, select, update

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.dispatcher import _execute_claimed
from app.models import AgentScenario
from app.models.analysis.scenario_template import ScenarioTemplate
from app.models.contacts.core import Contact, ContactIdentity
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.services import task_run_crm
from app.services.ai.scenario_templates import expand_template_async
from app.services.crm.greetings import ALLOWLISTED_CONTEXT_KEYS, GreetingDraftOutput
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.types import ActionType
from app.utils.crypto import encrypt_secret
from app.web import task_editor
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_R2_SLUGS = ("crm_duplicate_contacts", "crm_upcoming_birthdays", "crm_deals_digest")


def _load_r2_migration():
    path = _REPO_ROOT / "tests/fixtures/historical/versions" / "p22t75_crm_r2_templates.py"
    spec = importlib.util.spec_from_file_location("p22t75_crm_r2_templates_db_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _run_r2_migration(direction: str) -> None:
    """Execute the real ``p22t75_crm_r2_templates`` upgrade/downgrade against the isolated test schema."""
    mod = _load_r2_migration()

    def _apply(sync_conn):
        ctx = MigrationContext.configure(sync_conn)
        with Operations.context(ctx):
            if direction == "upgrade":
                mod.upgrade()
            else:
                mod.downgrade()

    async with async_session_maker() as session, session.begin():
        conn = await session.connection()
        await conn.run_sync(_apply)


async def _crm_connection(workspace, *, label: str) -> int:
    domain = f"portal-{uuid4().hex[:8]}.bitrix24.invalid"
    async with async_session_maker() as session, session.begin():
        conn = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            label=label,
            account_key=domain,
            config={"domain": domain},
            state="verified",
            is_active=True,
        )
        session.add(conn)
        await session.flush()
        session.add(
            WorkspaceConnectionSecret(
                connection_id=conn.id,
                secret_encrypted=encrypt_secret(json.dumps({"access_token": "synthetic-bitrix-token"})),
            )
        )
        return conn.id


async def _scenario_from_template(workspace, slug: str) -> int:
    draft = await expand_template_async(slug)
    async with async_session_maker() as session, session.begin():
        row = AgentScenario(
            tenant_id=workspace.tenants[0].id,
            name=f"{draft.name} {uuid4().hex[:6]}",
            description=draft.description,
            task_type=draft.task_type,
            thinking_effort=draft.thinking_effort,
            content_types=list(draft.content_types),
            analysis_types=list(draft.analysis_types),
            scope=dict(draft.scope),
            base_prompt=draft.base_prompt,
            is_active=True,
        )
        session.add(row)
        await session.flush()
        return row.id


async def _cleanup_crm_contacts(tenant_id: int) -> None:
    async with async_session_maker() as session, session.begin():
        await session.execute(delete(ContactIdentity).where(ContactIdentity.tenant_id == tenant_id))
        await session.execute(delete(Contact).where(Contact.tenant_id == tenant_id))


async def _run_job_to_completion(job_id: int) -> dict:
    claim = await JobManager.claim_job(job_id)
    assert claim is not None
    return await _execute_claimed(claim)


def _real_launch_form(*, scenario_id: int, connection_ids: list[int]) -> dict:
    """Mirror the real ``_task_editor_automation.html`` submission including default/unchecked dry-run fields."""
    return {
        "task_type": "crm",
        "crm_scenario_id": str(scenario_id),
        "crm_connection_ids": [str(cid) for cid in connection_ids],
        "crm_entity_kind": "contact",
        "crm_destination": "contact_core",
        "crm_dedup_key": "email",
        "crm_max_items": "200",
        "crm_dry_run_present": "1",
        # crm_dry_run intentionally omitted (unchecked) to prove server-side read-only lock
    }


async def test_r2_migration_upgrade_downgrade_preserves_preexisting_slug(workspace):
    require_isolated_schema()

    # Start clean for the 3 R2 slugs on the isolated schema.
    async with async_session_maker() as session, session.begin():
        await session.execute(delete(ScenarioTemplate).where(ScenarioTemplate.slug.in_(_R2_SLUGS)))

    # Pre-insert a custom row colliding with crm_deals_digest (no seeded_by marker).
    async with async_session_maker() as session, session.begin():
        session.add(
            ScenarioTemplate(
                slug="crm_deals_digest",
                name="Pre-existing custom deals template",
                description="Must survive downgrade",
                task_type="crm",
                thinking_effort="low",
                include_media=False,
                content_types=["text"],
                analysis_types=[],
                prompt_variables=["source_name"],
                scope={"crm": {"entity_kind": "deal", "destination": "preview", "dry_run": True}},
                base_prompt="Custom prompt",
                is_active=True,
                sort_order=999,
            )
        )

    await _run_r2_migration("upgrade")
    async with async_session_maker() as session:
        rows_up = {
            row.slug: row
            for row in (await session.scalars(select(ScenarioTemplate).where(ScenarioTemplate.slug.in_(_R2_SLUGS))))
        }
    assert set(rows_up) == set(_R2_SLUGS)
    assert rows_up["crm_deals_digest"].name == "Pre-existing custom deals template"
    assert "seeded_by" not in (rows_up["crm_deals_digest"].scope or {})
    assert rows_up["crm_duplicate_contacts"].scope.get("seeded_by") == "p22t75_crm_r2_templates"
    assert rows_up["crm_upcoming_birthdays"].scope.get("seeded_by") == "p22t75_crm_r2_templates"

    # Downgrade removes ONLY rows seeded by this migration, keeping the pre-existing custom row intact.
    await _run_r2_migration("downgrade")
    async with async_session_maker() as session:
        rows_down = {
            row.slug: row
            for row in (await session.scalars(select(ScenarioTemplate).where(ScenarioTemplate.slug.in_(_R2_SLUGS))))
        }
    assert set(rows_down) == {"crm_deals_digest"}
    assert rows_down["crm_deals_digest"].name == "Pre-existing custom deals template"

    # Clean up custom row and verify full upgrade -> downgrade -> upgrade cycle.
    async with async_session_maker() as session, session.begin():
        await session.execute(delete(ScenarioTemplate).where(ScenarioTemplate.slug == "crm_deals_digest"))
    await _run_r2_migration("upgrade")
    await _run_r2_migration("downgrade")
    await _run_r2_migration("upgrade")
    async with async_session_maker() as session:
        final_slugs = set(
            await session.scalars(select(ScenarioTemplate.slug).where(ScenarioTemplate.slug.in_(_R2_SLUGS)))
        )
    assert final_slugs == set(_R2_SLUGS)


async def test_r2_crm_templates_seeded_and_contact_templates_run_readonly_without_pii(workspace, monkeypatch):
    require_isolated_schema()
    tenant_id = workspace.tenants[0].id
    await _cleanup_crm_contacts(tenant_id)
    # setup_test_db uses Base.metadata.create_all without running data migrations; apply seed idempotently.
    await _run_r2_migration("upgrade")

    async with async_session_maker() as session:
        seeded = list(await session.scalars(select(ScenarioTemplate).where(ScenarioTemplate.slug.in_(_R2_SLUGS))))
    seeded_by_slug = {row.slug: row for row in seeded}
    assert set(seeded_by_slug) == set(_R2_SLUGS)
    for row in seeded_by_slug.values():
        assert row.task_type == "crm"
        assert row.is_active is True
        assert row.scope["crm"]["dry_run"] is True
        assert row.scope["crm"]["destination"] == "preview"
        assert "connection" not in row.scope["crm"]

    conn1 = await _crm_connection(workspace, label="Portal Alpha")
    conn2 = await _crm_connection(workspace, label="Portal Beta")

    today = datetime.now(timezone.utc).date()
    bday_in_3_days = today + timedelta(days=3)
    bday_str = f"1991-{bday_in_3_days.month:02d}-{bday_in_3_days.day:02d}"

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.contact.list"
        if connection_id == conn1:
            return {
                "result": [
                    {
                        "ID": "101",
                        "NAME": "Private Ivan",
                        "LAST_NAME": "Secretov",
                        "EMAIL": [{"VALUE": "dup.user@example.invalid"}],
                        "BIRTHDATE": bday_str,
                        "DATE_MODIFY": "2026-05-01T10:00:00+00:00",
                    },
                    {
                        "ID": "102",
                        "NAME": "Private Ivan Dup",
                        "EMAIL": [{"VALUE": "DUP.USER@example.invalid"}],
                        "DATE_MODIFY": "2026-05-02T10:00:00+00:00",
                    },
                ]
            }
        return {
            "result": [
                {
                    "ID": "101",
                    "NAME": "Beta Contact",
                    "EMAIL": [{"VALUE": "dup.user@example.invalid"}],
                    "DATE_MODIFY": "2026-05-01T10:00:00+00:00",
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    with workspace.scope():
        # 1. Duplicate contacts template via real launch form with unchecked dry-run
        dup_scenario_id = await _scenario_from_template(workspace, "crm_duplicate_contacts")
        dup_task = await task_service.create(CreateTask(title="R2 CRM duplicate contacts"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            dup_plan, _ = await task_editor.crm_plan(
                session,
                identity,
                _real_launch_form(scenario_id=dup_scenario_id, connection_ids=[conn1, conn2]),
            )
        dup_pub = await execution_plan_service.publish(
            dup_task.id, dup_task.version, json.dumps(dup_plan), require_runnable=True
        )
        dup_adm = await task_run_service.admit_manual(
            dup_task.id, expected_revision=dup_pub.revision, request_key=f"r2-dup-{uuid4().hex[:8]}"
        )
        dup_outcome = await _run_job_to_completion(dup_adm.job_id)
        assert dup_outcome["status"] == "done"

        dup_results = await task_run_service.results(dup_adm.run_id)
        assert dup_results["crm"]["summary"]["crm_mode"] == "duplicates"
        assert dup_results["crm"]["summary"]["dry_run"] is True
        assert dup_results["crm"]["summary"]["evidence"] == "fixture"
        assert dup_results["crm"]["summary"]["duplicates"] == 1
        assert dup_results["crm"]["summary"]["duplicate_groups"] == 1
        assert dup_results["crm"]["summary"]["written"] == 0
        dup_json = json.dumps(dup_results, ensure_ascii=False)
        for forbidden in ("Private Ivan", "Secretov", "dup.user@example.invalid", "Beta Contact"):
            assert forbidden not in dup_json

        # 2. Upcoming birthdays template via real launch form (P14-T04 schedule + greeting drafts)
        bday_scenario_id = await _scenario_from_template(workspace, "crm_upcoming_birthdays")
        bday_task = await task_service.create(CreateTask(title="R2 CRM upcoming birthdays"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            bday_plan, _ = await task_editor.crm_plan(
                session,
                identity,
                _real_launch_form(scenario_id=bday_scenario_id, connection_ids=[conn1, conn2]),
            )
        bday_pub = await execution_plan_service.publish(
            bday_task.id, bday_task.version, json.dumps(bday_plan), require_runnable=True
        )
        bday_adm = await task_run_service.admit_manual(
            bday_task.id, expected_revision=bday_pub.revision, request_key=f"r2-bday-{uuid4().hex[:8]}"
        )
        bday_outcome = await _run_job_to_completion(bday_adm.job_id)
        assert bday_outcome["status"] == "done"

        bday_results = await task_run_service.results(bday_adm.run_id)
        assert bday_results["crm"]["summary"]["crm_mode"] == "birthdays"
        assert bday_results["crm"]["summary"]["dry_run"] is True
        assert bday_results["crm"]["summary"]["upcoming_birthdays"] >= 1
        assert bday_results["crm"]["summary"]["reminder_matches"] >= 1
        assert bday_results["crm"]["summary"]["greeting_drafts"] >= 1
        assert bday_results["crm"]["summary"]["written"] == 0
        by_conn = {c["connection_id"]: c for c in bday_results["crm"]["connections"]}
        assert by_conn[conn1]["approval_capability"] == "crm.greeting_send.v1"
        assert by_conn[conn1]["send_enabled"] is False
        assert by_conn[conn1]["preview_items"]
        first_draft = by_conn[conn1]["preview_items"][0]
        validated = GreetingDraftOutput(
            subject=first_draft["draft_subject"],
            draft_text=first_draft["draft_text"],
            tone=first_draft["draft_tone"],
        )
        assert "днём рождения" in validated.subject.lower()
        assert set(first_draft["draft_context_keys"]) <= ALLOWLISTED_CONTEXT_KEYS
        assert first_draft["draft_placeholder_pii_redacted"] is True

        bday_json = json.dumps(bday_results, ensure_ascii=False)
        for forbidden in ("Private Ivan", "Secretov", bday_str):
            assert forbidden not in bday_json

        # Read-only R2 templates wrote zero Contact rows
        async with async_session_maker() as session:
            contact_count = await session.scalar(select(func.count(Contact.id)).where(Contact.tenant_id == tenant_id))
            assert contact_count == 0


async def test_r2_deals_digest_multi_connection_staleness_and_revocation_isolation(workspace, monkeypatch):
    require_isolated_schema()
    await _run_r2_migration("upgrade")
    conn1 = await _crm_connection(workspace, label="Deals Portal A")
    conn2 = await _crm_connection(workspace, label="Deals Portal B")
    seen_filters: list[dict] = []

    stale_ts = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    fresh_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.deal.list"
        seen_filters.append(dict(params or {}))
        if connection_id == conn1:
            return {
                "result": [
                    {
                        "ID": "501",
                        "TITLE": "Secret Client Deal +79991112233",
                        "STAGE_ID": "PREPARATION",
                        "CURRENCY_ID": "RUB",
                        "DATE_MODIFY": stale_ts,
                    },
                    {
                        "ID": "502",
                        "TITLE": "Active Deal Alpha",
                        "STAGE_ID": "NEW",
                        "CURRENCY_ID": "RUB",
                        "DATE_MODIFY": fresh_ts,
                    },
                ]
            }
        return {
            "result": [
                {
                    "ID": "601",
                    "TITLE": "Secret Portal B Client",
                    "STAGE_ID": "PROPOSAL",
                    "CURRENCY_ID": "USD",
                    "DATE_MODIFY": stale_ts,
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    with workspace.scope():
        deals_scenario_id = await _scenario_from_template(workspace, "crm_deals_digest")
        deals_task = await task_service.create(CreateTask(title="R2 CRM deals digest"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            deals_plan, _ = await task_editor.crm_plan(
                session,
                identity,
                _real_launch_form(scenario_id=deals_scenario_id, connection_ids=[conn1, conn2]),
            )
        published = await execution_plan_service.publish(
            deals_task.id, deals_task.version, json.dumps(deals_plan), require_runnable=True
        )
        admitted = await task_run_service.admit_manual(
            deals_task.id, expected_revision=published.revision, request_key=f"r2-deals-{uuid4().hex[:8]}"
        )
        outcome = await _run_job_to_completion(admitted.job_id)
        assert outcome["status"] == "done"
        assert all(p.get("filter[CLOSED]") == "0" for p in seen_filters)

        before = await task_run_service.results(admitted.run_id)
        assert before["crm"]["summary"]["crm_mode"] == "deals_digest"
        assert before["crm"]["summary"]["dry_run"] is True
        assert before["crm"]["summary"]["total_read"] == 3
        assert before["crm"]["summary"]["stale_deals"] == 2
        assert sorted(before["crm"]["summary"]["connection_ids"]) == sorted([conn1, conn2])

        before_json = json.dumps(before, ensure_ascii=False)
        for forbidden in ("Secret Client Deal", "+79991112233", "Active Deal Alpha", "Secret Portal B Client"):
            assert forbidden not in before_json

        # Revoke connection 2 -> results() hides connection 2 and recomputes stale_deals & total_read.
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection).where(WorkspaceConnection.id == conn2).values(state="reauth")
            )
        after = await task_run_service.results(admitted.run_id)
        assert after["crm"]["summary"]["connection_ids"] == [conn1]
        assert after["crm"]["summary"]["total_read"] == 2
        assert after["crm"]["summary"]["stale_deals"] == 1
        assert [c["connection_id"] for c in after["crm"]["connections"]] == [conn1]
