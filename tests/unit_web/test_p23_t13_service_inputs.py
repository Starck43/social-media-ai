"""Offline provider input checks. Only Bitrix HTTP is replaced by a fixture."""

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from starlette.datastructures import FormData

from app.core.pii import encrypt_pii
from app.integrations.bitrix24.client import Bitrix24AccessDeniedError, Bitrix24RateLimitError
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import TaskKind, operation_ports
from app.integrations.task_resource_pins import WorkspaceAccountPin, WorkspaceConnectionPin
from app.integrations.task_resources import ScopedResource
from app.models import WorkspaceConnection
from app.services import task_run_crm
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.task_editor_drafts import clean_fields
from app.services.task_run_worker import TaskStepUnavailable
from app.services.task_source_eligibility import disk_choice_key
from app.web.deps import templates
from app.web.task_editor import _decode_editor_plan, editor_kind
from app.web.task_service_inputs import correspondence_description

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def test_erp_request_has_no_admitted_port_or_fallback():
    assert not operation_ports("erp.read")
    for key in ("erp", "onec"):
        with pytest.raises(ValueError, match="^erp_unavailable$"):
            editor_kind(FormData({"task_type": key}), default=TaskKind.SOCIAL)


def test_cleared_draft_does_not_restore_previous_membership():
    crm = clean_fields(FormData({"task_type": "crm", "crm_select": "selected"}))
    assert crm["crm_connection_ids"] == [] and crm["disk_key"] == [] and crm["crm_deal_files"] == "no"
    mail = clean_fields(FormData({"task_type": "mail", "mail_select": "selected"}))
    assert mail["mail_connection_ids"] == []


def test_correspondence_displays_only_approved_scope():
    for mail in (True, False):
        key = "test@example.invalid"
        consent = {"grant_id": str(uuid4()), "owner_user_id": 7, "account_key": key, "active": True}
        consent.update({"folders": ["INBOX"]} if mail else {"chat_id": -98765})
        row = WorkspaceConnection(
            id=21,
            tenant_id=1,
            owner_user_id=7,
            state="verified",
            is_active=True,
            account_key=key,
            schema_version=CATALOG_VERSION,
            provider_id="mailru_mail" if mail else "telegram",
            auth_method="app_password" if mail else "bot_token",
            config={"imap_folders": ["INBOX", "Private"], "history_intake": consent},
        )
        expected = "Заголовки IMAP · INBOX" if mail else "Telegram · журнал разрешённого чата"
        assert correspondence_description(row) == expected
        consent["active"] = False
        assert correspondence_description(row) is None
        row.config = {}
        assert "только сохранённые метаданные" in correspondence_description(row)
        row.state = "reauth"
        assert correspondence_description(row) is None


def _review():
    crm = [
        {
            "name": name,
            "capability": "bitrix24.deals.list",
            "resource_id": cid,
            "credential_pin": asdict(WorkspaceConnectionPin(str(cid % 10) * 64)),
        }
        for name, cid in [("crm", 12), ("crm_2", 11)]
    ]
    disks = [
        {
            "name": name,
            "capability": "mailru_cloud.folders.list",
            "resource_id": cid,
            "path": folder,
            "credential_pin": {"kind": "account", "digest": str(cid % 10) * 64},
        }
        for name, cid, folder in [("folder", 23, "/first"), ("folder_2", 24, "/second")]
    ]
    return {
        "bindings": crm + disks,
        "steps": [
            {
                "name": "crm_read",
                "operation": "crm.read",
                "bindings": ["crm", "crm_2"],
                "parameters": {
                    "connection": 12,
                    "entity_kind": "deal",
                    "destination": "preview",
                    "dry_run": True,
                    "max_items": 4,
                    "watermark": "2026-01-01T12:00:00+00:00",
                },
                "on_failure": "continue_partial",
            },
            {
                "name": "list_files",
                "operation": "disk.list_folder",
                "bindings": ["folder", "folder_2"],
                "parameters": {"max_items": 42},
                "on_failure": "continue_partial",
            },
        ],
    }


def _decode(raw):
    return _decode_editor_plan(SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": raw}))))


def test_only_deal_preview_with_distinct_folders_round_trips():
    raw = _review()
    values = _decode(raw)
    assert values["crm_connection_ids"] == ["12", "11"]
    # Discovery serializes the complete account pin, including the optional
    # connection_id. Short-form stored wire pins must reopen as the same choice.
    assert values["disk_key"] == [
        disk_choice_key(
            {
                "resource_id": binding["resource_id"],
                "capability": binding["capability"],
                "path": binding["path"],
                "credential_pin": asdict(WorkspaceAccountPin(binding["credential_pin"]["digest"])),
            }
        )
        for binding in raw["bindings"][2:]
    ]
    assert values["crm_deal_files"] == "yes" and values["disk_limit"] == "42"
    assert values["crm_watermark"] == raw["steps"][0]["parameters"]["watermark"]
    raw["bindings"][3] = {**raw["bindings"][2], "name": "folder_2"}
    with pytest.raises(ValueError):
        _decode(raw)
    raw = _review()
    raw["steps"][0]["parameters"]["entity_kind"] = "contact"
    for binding in raw["bindings"][:2]:
        binding["capability"] = "bitrix24.contacts.list"
    with pytest.raises(ValueError, match="unsupported_editor_plan"):
        _decode(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_per_portal_paging_dedup_and_hard_stop(monkeypatch, denied):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    plan = parse_execution_plan(json.dumps(_review()))
    calls = []

    async def transport(*, tenant_id, actor_id, connection_id, method_name, params, session):
        assert (tenant_id, actor_id, method_name) == (1, 7, "crm.deal.list")
        assert params["filter[>DATE_MODIFY]"] == plan.steps[0].parameters["watermark"]
        calls.append((connection_id, params["start"]))
        if connection_id == 11:
            raise Bitrix24AccessDeniedError() if denied else Bitrix24RateLimitError()
        if params["start"] == 0:
            return {"result": [{"ID": "18"}, {"ID": "19"}], "next": 2}
        return {"result": [{"ID": "19"}, {"ID": "20"}], "next": 4}

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", transport)
    context = SimpleNamespace(plan=plan, tenant_id=1, principal_id=7)
    resources = [ScopedResource(1, 7, b.capability, b.selection()) for b in plan.bindings[:2]]
    call = task_run_crm.read_crm(None, context, plan.steps[0], {}, resources)
    if denied:
        with pytest.raises(TaskStepUnavailable, match="policy_revoked") as failure:
            await call
        assert failure.value.authorization
    else:
        result = await call
        assert result.truncated and result.count == 3
        assert [row["external_id"] for row in result.output[0]["preview_items"]] == ["18", "19", "20"]
        assert result.coverage[0]["watermark"] is None and result.coverage[0]["pages"] == 2
        assert result.coverage[1]["status"] == "unavailable" and result.coverage[1]["connection_id"] == 11
        assert result.references[0]["evidence"] == "fixture"
    assert calls == [(12, 0), (12, 2), (11, 0)]


def _editor(values, kind="crm"):
    options = {
        "platforms": {"vk": "ВКонтакте"},
        "sources": [],
        "scenarios": [],
        "has_crm_connection": True,
        "crm_connections": [
            {"id": 11, "label": "Portal A", "ready": True, "entities": ["deal", "contact"]},
            {"id": 12, "label": "Portal B", "ready": True, "entities": ["deal"]},
        ],
        "connections": [{"id": 55, "is_correspondence": True, "label": "Mail", "account_key": "fixture"}],
        "disk_folders": [
            {"disk_key": key, "disk_name": label, "provider": "mailru_cloud", "binding": {"resource_id": cid}}
            for key, label, cid in [("a", "Folder A", 1), ("b", "Folder B", 2)]
        ],
        "crm_fixture": True,
        "erp_unavailable": True,
    }
    steps = templates.env.get_template("web/_task_editor_automation.html").render(
        values=values,
        task_type=kind,
        human_fields=True,
        selected_sources=[],
        timezone_name="UTC",
        automation=options,
        can_connect=True,
    )
    return (
        f'<form data-task-editor data-initial-step="{kind}" data-task-id="17"><input name="_csrf" value="fixture">'
        "<div data-task-step-controls></div><div data-task-summary></div>" + steps + "</form>"
    )


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1366, "light")])
def test_deal_inputs_in_editor_and_reopened_draft(width, theme):
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 840})
        page.set_default_timeout(4500)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", lambda route: route.abort())

        def render(values):
            css = "".join(
                (ROOT / f"app/static/css/{name}.css").read_text() for name in ("theme", "ui", "shell", "task-editor")
            )
            scripts = "".join(
                f"<script>{(ROOT / f'app/static/js/{name}.js').read_text()}</script>"
                for name in ("shell", "task-editor", "task-folders")
            )
            # Reopen on a fresh document, just like the saved task link. Replacing
            # the HTML in-place would leave the old window's event handlers alive.
            body = (
                f'<html data-theme="{theme}"><style>{css}</style><body class="task-editor">'
                f"{_editor(values)}{scripts}</body></html>"
            )
            url = "http://editor.test/web/tasks/17/automation"
            page.route(url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=body), times=1)
            page.goto(url)

        render({})
        crm = page.locator('[data-task-step="crm"]')
        assert crm.locator("input[name=crm_connection_ids]:checked").count() == 0
        expect(crm.locator("[data-deal-folders]")).to_be_hidden()
        expect(crm.locator('input[value="12"]')).to_be_disabled()
        crm.locator("#task-crm-entity-trigger").click()
        page.locator('#task-crm-entity-popover [data-popover-option="deal"]').click()
        expect(crm.locator("#task-crm-dest-trigger")).to_be_hidden()
        expect(crm.locator("[name=crm_dry_run]")).to_be_disabled()
        for cid in ("12", "11"):
            crm.locator(f'[name=crm_connection_ids][value="{cid}"]').press("Space")
        crm.locator("[name=crm_deal_files]").press("Space")
        crm.locator("[data-task-next]").click()
        layer = page.locator("[data-folder-layer]")
        expect(layer).to_be_visible()
        assert layer.evaluate("el => el.matches(':modal')") == (width < 1024)
        for key in ("b", "a"):
            layer.locator(f'[name=disk_key][value="{key}"]').press("Space")
        layer.locator("[data-task-next]").click()
        expect(page.locator('[data-task-step="schedule"]')).to_be_visible()
        page.locator('[data-task-step="schedule"] .task-editor-back').click()
        expect(layer).to_be_visible()
        items = page.evaluate("Array.from(new FormData(document.querySelector('form')))")
        fields = clean_fields(FormData(items))
        assert fields["crm_connection_ids"] == ["12", "11"] and fields["disk_key"] == ["b", "a"]
        render(fields)
        expect(crm.locator("[name=crm_deal_files]")).to_be_checked()
        assert crm.locator("[data-service-selected] input").evaluate_all("xs => xs.map(x=>x.value)") == ["12", "11"]
        assert layer.locator("[data-disk-selected] input").evaluate_all("xs => xs.map(x=>x.value)") == ["b", "a"]
        crm.locator("#task-crm-entity-trigger").click()
        page.locator('#task-crm-entity-popover [data-popover-option="contact"]').click()
        expect(crm.locator("#task-crm-dest-trigger")).to_be_visible()
        assert page.evaluate("new FormData(document.querySelector('form')).getAll('disk_key')") == []
        assert page.evaluate("new FormData(document.querySelector('form')).getAll('crm_connection_ids')") == ["11"]
        assert not errors
        browser.close()


def test_mail_and_telegram_connection_return_keeps_draft_and_explicit_membership():
    choices = [{"id": 55, "label": "Mail"}]
    accounts = templates.env.get_template("web/_task_service_inputs.html").module.accounts
    scripts = "".join(
        f"<script>{(ROOT / f'app/static/js/{name}.js').read_text()}</script>" for name in ("shell", "task-editor")
    )
    html = _editor({"mail_connection_ids": ["55"]}, "mail")
    html += '<dialog id="source-connect-dialog" class="shell-dialog"><button type="button" data-dialog-close>Cancel</button></dialog>'
    url = "http://editor.test/web/tasks/17/automation"
    refresh = "http://editor.test/web/tasks/service-inputs?task_kind=mail"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(4000)
        page.route("**/*", lambda route: route.abort())
        page.route(url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html + scripts))
        page.route(
            refresh,
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body=str(
                    accounts("messages.read_connected", "mail_connection_ids", "Почта и мессенджеры", choices, [])
                ),
            ),
        )
        page.goto(url)
        step = page.locator('[data-task-step="mail"]')

        def close(provider):
            step.locator(f'[data-source-connect="{provider}"]').click()
            with page.expect_response(refresh):
                page.locator("#source-connect-dialog [data-dialog-close]").click()
            expect(step).to_be_visible()

        close("email")
        expect(step.locator('[value="55"]')).to_be_checked()
        choices.append({"id": 66, "label": "Telegram"})
        close("telegram")
        expect(step.locator('[value="66"]')).not_to_be_checked()
        step.locator('[value="66"]').check()
        choices.append({"id": 77, "label": "Mail 2"})
        close("email")
        expect(step.locator('[value="77"]')).not_to_be_checked()
        assert page.evaluate("new FormData(document.querySelector('form')).getAll('mail_connection_ids')") == [
            "55",
            "66",
        ]
        choices.pop(0)
        close("telegram")
        expect(step.locator('[value="55"]')).to_have_count(0)
        expect(step.locator('[value="66"]')).to_be_checked()
        expect(step.locator("[data-service-status]")).to_contain_text("Часть аккаунтов недоступна")
        browser.close()
