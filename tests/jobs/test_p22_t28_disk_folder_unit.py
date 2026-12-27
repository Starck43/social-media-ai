"""DB-exempt unit tests for P22-T28 disk.list_folder contracts, factory, walking, and errors."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.file_workspace import mailru_webdav, yandex_disk
from app.integrations.file_workspace.policy import ReadOnlyFolderPolicy
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.integrations.task_resources import ResourceSelection, ScopedResource
from app.models.managers.file_catalog_manager import CatalogCapacityError, CatalogInputError, _cloud_policy
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.models.planner.execution_plan import BINDING_TARGET_CHECK
from app.services import task_run_disk, task_run_operations
from app.services.execution_plan_contracts import (
    OPERATIONS,
    Binding,
    ExecutionPlanError,
    parse_execution_plan,
)
from app.services.task_execution_plans import _binding_values
from app.services.task_parameters import (
    DiskReadParameters,
    ParameterError,
    editor_error_field,
    editor_fields,
    parse_step_parameters,
)
from app.services.task_run_worker import StepContext, TaskStepUnavailable, validate_runtime_plan
from tests.shared.execution_plan_payloads import mail_plan

__source_only__ = True


def _disk_plan(
    *,
    capability: str = "yandex_disk.folders.list",
    path: str | None = "/work",
    parameters: dict | None = None,
    max_items: int | None = None,
    window: dict | None = None,
    on_failure: str = "stop",
    extra_bindings: list[dict] | None = None,
) -> dict:
    bindings = [
        {
            "name": "folder_one",
            "capability": capability,
            "resource_id": 11,
            "path": path,
            "workspace_account": "a" * 64,
        }
    ]
    step_bindings = ["folder_one"]
    if extra_bindings:
        for binding in extra_bindings:
            bindings.append(binding)
            step_bindings.append(binding["name"])
    step: dict = {
        "name": "list_files",
        "operation": "disk.list_folder",
        "bindings": step_bindings,
        "on_failure": on_failure,
    }
    if parameters is not None:
        step["parameters"] = parameters
    if max_items is not None:
        step["max_items"] = max_items
    if window is not None:
        step["window"] = window
    return {
        "version": 1,
        "trigger": {"type": "once"},
        "bindings": bindings,
        "steps": [step],
    }


def _context(plan) -> StepContext:
    return StepContext(
        run_id=7,
        tenant_id=3,
        principal_id=9,
        payer_user_id=None,
        effective_at=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
        methodology={},
        plan=plan,
        job_id=42,
    )


def _resource(capability: str = "yandex_disk.folders.list", resource_id: int = 11, path: str = "/work"):
    return ScopedResource(
        tenant_id=3,
        actor_id=9,
        capability_id=capability,
        selection=ResourceSelection(
            kind=ResourceKind.DISK_FOLDER,
            resource_id=resource_id,
            path=path,
            credential_pin=WorkspaceAccountPin("a" * 64),
        ),
    )


# ---------------------------------------------------------------------------
# 1. Plan contract, parameter model, editor handoff, and binding mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capability", ["yandex_disk.folders.list", "mailru_cloud.folders.list"])
def test_disk_plan_parses_and_validates_for_both_cloud_providers(capability):
    plan = parse_execution_plan(json.dumps(_disk_plan(capability=capability, parameters={"max_items": 200})))
    assert OPERATIONS["disk.list_folder"].output == "files"
    assert OPERATIONS["disk.list_folder"].resource_kind == ResourceKind.DISK_FOLDER
    assert OPERATIONS["disk.list_folder"].partial is True
    assert "disk.list_folder" in task_run_operations.OPERATIONS
    validate_runtime_plan(plan)
    selection = plan.bindings[0].selection()
    assert selection.kind == ResourceKind.DISK_FOLDER
    assert selection.resource_id == 11
    assert selection.path == "/work"
    assert _binding_values(plan.bindings[0]) == {
        "kind": "disk_folder",
        "source_id": None,
        "connection_id": 11,
    }


def test_paired_root_and_portal_stay_excluded_from_binding_selection():
    paired = Binding(name="local_dir", capability="local_gateway.search", resource_id=1, path="/docs")
    with pytest.raises(ExecutionPlanError, match="^unsupported_capability$"):
        paired.selection()
    portal = Binding(name="portal_src", capability="bitrix.portal.read", resource_id=1)
    with pytest.raises(ExecutionPlanError, match="^unsupported_capability$"):
        portal.selection()


def test_disk_parameters_enforce_bounds_refuse_recursive_and_forbid_folder_path():
    parsed = parse_step_parameters("disk.list_folder", {"max_items": 100})
    assert isinstance(parsed, DiskReadParameters)
    assert parsed.max_items == 100 and parsed.recursive is False

    parsed_false = parse_step_parameters("disk.list_folder", {"max_items": 1, "recursive": False})
    assert parsed_false.max_items == 1 and parsed_false.recursive is False

    for bad in (
        {},
        {"max_items": 0},
        {"max_items": 5000},
        {"max_items": True},
        {"max_items": "10"},
        {"max_items": 10, "recursive": True},
        {"max_items": 10, "folder": "/work"},
        {"max_items": 10, "folder_path": "/work"},
        {"max_items": 10, "window": {"type": "rolling", "days": 7}},
    ):
        with pytest.raises(ParameterError, match="^invalid_step_parameters$"):
            parse_step_parameters("disk.list_folder", bad)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"parameters": None, "max_items": None},
        {"parameters": {"max_items": 0}},
        {"parameters": {"max_items": 5000}},
        {"parameters": {"max_items": 10, "recursive": True}},
        {"parameters": {"max_items": 10}, "max_items": 10},
        {"max_items": 10, "window": {"type": "rolling", "days": 7}},
        {"max_items": 0},
        {"max_items": 5000},
    ],
)
def test_disk_plan_refuses_invalid_step_parameters_and_windows(kwargs):
    raw = json.dumps(_disk_plan(**kwargs))
    with pytest.raises(ExecutionPlanError, match="^invalid_execution_plan$"):
        parse_execution_plan(raw)


def test_editor_fields_and_error_field_for_disk_list_folder():
    assert editor_fields(("disk.list_folder",), (ResourceKind.DISK_FOLDER,)) == ("folder_path", "max_items")
    assert editor_fields(("disk.list_folder",)) == ("folder_path", "max_items")

    with pytest.raises(ParameterError) as exc_limit:
        parse_step_parameters("disk.list_folder", {"max_items": 0})
    assert editor_error_field(exc_limit.value, ("disk.list_folder",), (ResourceKind.DISK_FOLDER,)) == "max_items"

    with pytest.raises(ParameterError) as exc_rec:
        parse_step_parameters("disk.list_folder", {"max_items": 10, "recursive": True})
    assert editor_error_field(exc_rec.value, ("disk.list_folder",), (ResourceKind.DISK_FOLDER,)) is None


def test_existing_social_and_mail_plans_remain_valid_and_check_constraint_includes_disk_folder():
    social_raw = {
        "version": 1,
        "trigger": {"type": "once"},
        "bindings": [
            {
                "name": "vk_feed",
                "capability": "vk.posts.read",
                "resource_id": 5,
                "vk_access": {"mode": "api"},
            }
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk_feed"],
            }
        ],
    }
    social = parse_execution_plan(json.dumps(social_raw))
    mail = parse_execution_plan(json.dumps(mail_plan(12, "b" * 64)))
    assert _binding_values(social.bindings[0]) == {"kind": "social_source", "source_id": 5, "connection_id": None}
    assert _binding_values(mail.bindings[0]) == {"kind": "mail_folder", "source_id": None, "connection_id": 12}
    assert social.steps[0].operation == "social.collect"
    assert "'disk_folder'" in BINDING_TARGET_CHECK
    assert "'mail_folder'" in BINDING_TARGET_CHECK
    assert "'social_source'" in BINDING_TARGET_CHECK


# ---------------------------------------------------------------------------
# 2. Multi-provider FileCatalogManager._cloud_policy checks
# ---------------------------------------------------------------------------


def _fake_connection(**overrides):
    base = {
        "is_active": True,
        "provider_id": "yandex_disk",
        "platform": "yandex_disk",
        "auth_method": "oauth_token",
        "state": "verified",
        "schema_version": CATALOG_VERSION,
        "config": {"file_policy": {"version": 1, "root": "disk:/work", "restrictions": []}},
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_cloud_policy_defaults_to_yandex_only_and_allows_explicit_mailru_provider():
    # Default call (used by folder_permissions.policy_view, file_insight_manager, list_connections)
    # stays scoped to yandex_disk so mailru_cloud cannot enter unrelated paths implicitly.
    _, y_root_default = _cloud_policy(_fake_connection(provider_id="yandex_disk", platform="yandex_disk"))
    assert y_root_default == "disk:/work"
    mailru_ok = _fake_connection(provider_id="mailru_cloud", platform="mailru_cloud", auth_method="webdav_password")
    with pytest.raises(ConnectionDenied):
        _cloud_policy(mailru_ok)
    _, m_root = _cloud_policy(mailru_ok, provider="mailru_cloud")
    assert m_root == "disk:/work"
    _, m_root_any = _cloud_policy(mailru_ok, provider=None)
    assert m_root_any == "disk:/work"

    # Unverified mailru_cloud, wrong auth method, provider mismatch, inactive, extra config keys all denied.
    for bad in (
        {
            "provider_id": "mailru_cloud",
            "platform": "mailru_cloud",
            "auth_method": "webdav_password",
            "state": "unverified",
        },
        {"provider_id": "mailru_cloud", "platform": "mailru_cloud", "auth_method": "oauth_token"},
        {"provider_id": "yandex_disk", "platform": "mailru_cloud"},
        {"provider_id": "local_gateway", "platform": "local_gateway"},
        {"is_active": False},
        {"config": {"file_policy": {"version": 1, "root": "disk:/work", "restrictions": []}, "extra": True}},
    ):
        with pytest.raises(ConnectionDenied):
            _cloud_policy(_fake_connection(**bad), provider=None)

    with pytest.raises(ConnectionDenied):
        _cloud_policy(_fake_connection(provider_id="yandex_disk", platform="yandex_disk"), provider="mailru_cloud")


# ---------------------------------------------------------------------------
# 3. Runtime handler: explicit provider factory, paging, zero-object, errors
# ---------------------------------------------------------------------------


async def test_disk_handler_uses_explicit_provider_factory_for_both_providers(monkeypatch):
    seen = []

    async def fake_refresh(**kwargs):
        seen.append(kwargs)
        return {"created": 2, "metadata_changed": 0, "admitted": 2, "next_offset": None, "truncated": False}

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", fake_refresh)
    plan = parse_execution_plan(
        json.dumps(
            _disk_plan(
                capability="yandex_disk.folders.list",
                parameters={"max_items": 50},
                extra_bindings=[
                    {
                        "name": "folder_two",
                        "capability": "mailru_cloud.folders.list",
                        "resource_id": 22,
                        "path": "/docs",
                        "workspace_account": "c" * 64,
                    }
                ],
            )
        )
    )
    resources = (
        _resource("yandex_disk.folders.list", 11, "/work"),
        _resource("mailru_cloud.folders.list", 22, "/docs"),
    )
    out = await task_run_disk.list_disk_folder(None, _context(plan), plan.steps[0], {}, resources)
    assert set(task_run_disk.DISK_PROVIDER_FACTORIES) == {"yandex_disk", "mailru_cloud"}
    assert [call["provider"] for call in seen] == ["yandex_disk", "mailru_cloud"]
    assert all(call["client"] is not None for call in seen)
    assert out.count == 4
    assert [row["provider"] for row in out.coverage] == ["yandex_disk", "mailru_cloud"]
    assert all(row["status"] == "done" and row["pages"] == 1 and row["truncated"] is False for row in out.coverage)


async def test_disk_handler_walks_bounded_pages_until_max_items_and_marks_truncated(monkeypatch):
    calls = []

    async def fake_refresh(**kwargs):
        calls.append((kwargs["offset"], kwargs["limit"]))
        if kwargs["offset"] == 0:
            return {"created": 100, "metadata_changed": 0, "admitted": 100, "next_offset": 100, "truncated": False}
        assert kwargs["offset"] == 100 and kwargs["limit"] == 50
        return {"created": 50, "metadata_changed": 0, "admitted": 50, "next_offset": 150, "truncated": False}

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", fake_refresh)
    plan = parse_execution_plan(json.dumps(_disk_plan(parameters={"max_items": 150})))
    out = await task_run_disk.list_disk_folder(
        None, _context(plan), plan.steps[0], {}, (_resource("yandex_disk.folders.list", 11, "/work"),)
    )
    assert calls == [(0, 100), (100, 50)]
    assert out.count == 150
    assert out.coverage == (
        {
            "connection_id": 11,
            "provider": "yandex_disk",
            "folder": "/work",
            "status": "done",
            "admitted": 150,
            "created": 150,
            "metadata_changed": 0,
            "pages": 2,
            "truncated": True,
        },
    )


async def test_zero_object_folder_and_idempotent_replay_distinguish_clean_success(monkeypatch):
    async def empty_refresh(**_kwargs):
        return {"created": 0, "metadata_changed": 0, "admitted": 0, "next_offset": None, "truncated": False}

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", empty_refresh)
    plan = parse_execution_plan(json.dumps(_disk_plan(parameters={"max_items": 20})))
    empty_out = await task_run_disk.list_disk_folder(
        None, _context(plan), plan.steps[0], {}, (_resource("yandex_disk.folders.list", 11, "/work/empty"),)
    )
    assert empty_out.count == 0
    assert empty_out.coverage[0]["status"] == "done"
    assert empty_out.coverage[0]["admitted"] == 0
    assert empty_out.coverage[0]["pages"] == 1
    assert empty_out.coverage[0]["truncated"] is False
    assert "error" not in empty_out.coverage[0]

    async def replay_refresh(**_kwargs):
        return {"created": 0, "metadata_changed": 0, "admitted": 3, "next_offset": None, "truncated": False}

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", replay_refresh)
    replay_out = await task_run_disk.list_disk_folder(
        None, _context(plan), plan.steps[0], {}, (_resource("yandex_disk.folders.list", 11, "/work"),)
    )
    assert replay_out.count == 3
    assert replay_out.coverage[0]["created"] == 0
    assert replay_out.coverage[0]["metadata_changed"] == 0
    assert replay_out.coverage[0]["admitted"] == 3


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (CatalogCapacityError("catalog_quota"), "catalog_quota"),
        (ConnectionDenied(), "policy_revoked"),
        (MetadataError("folder_unavailable"), "folder_unavailable"),
        (MetadataError("reauthorization_required"), "reauthorization_required"),
        (MetadataError("invalid_credentials"), "reauthorization_required"),
        (MetadataError("access_denied"), "policy_revoked"),
        (MetadataError("rate_limited"), "provider_unavailable"),
        (MetadataError("provider_unavailable"), "provider_unavailable"),
        (CatalogInputError("invalid_page"), "provider_unavailable"),
    ],
)
async def test_disk_handler_maps_distinct_bounded_failure_codes(monkeypatch, error, expected_code):
    async def failing_refresh(**_kwargs):
        raise error

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", failing_refresh)
    plan = parse_execution_plan(json.dumps(_disk_plan(parameters={"max_items": 20}, on_failure="stop")))
    with pytest.raises(TaskStepUnavailable, match=f"^{expected_code}$"):
        await task_run_disk.list_disk_folder(
            None, _context(plan), plan.steps[0], {}, (_resource("yandex_disk.folders.list", 11, "/work"),)
        )


async def test_continue_partial_records_per_folder_failure_without_hiding_healthy_folder(monkeypatch):
    async def mixed_refresh(**kwargs):
        if kwargs["connection_id"] == 11:
            raise MetadataError("folder_unavailable")
        return {"created": 2, "metadata_changed": 0, "admitted": 2, "next_offset": None, "truncated": False}

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", mixed_refresh)
    plan = parse_execution_plan(
        json.dumps(
            _disk_plan(
                parameters={"max_items": 20},
                on_failure="continue_partial",
                extra_bindings=[
                    {
                        "name": "folder_two",
                        "capability": "mailru_cloud.folders.list",
                        "resource_id": 22,
                        "path": "/docs",
                        "workspace_account": "c" * 64,
                    }
                ],
            )
        )
    )
    out = await task_run_disk.list_disk_folder(
        None,
        _context(plan),
        plan.steps[0],
        {},
        (
            _resource("yandex_disk.folders.list", 11, "/work/missing"),
            _resource("mailru_cloud.folders.list", 22, "/docs"),
        ),
    )
    assert out.count == 2
    assert out.coverage[0]["status"] == "unavailable"
    assert out.coverage[0]["error"] == "folder_unavailable"
    assert out.coverage[1]["status"] == "done"
    assert out.coverage[1]["admitted"] == 2


# ---------------------------------------------------------------------------
# 4. Provider 404 -> folder_unavailable transport checks & migration head check
# ---------------------------------------------------------------------------


async def test_yandex_and_mailru_transports_map_404_to_folder_unavailable(monkeypatch):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(404))) as client:
        with pytest.raises(MetadataError, match="^folder_unavailable$"):
            await yandex_disk.list_folder(
                client, token="test-token", folder="/work/gone", policy=ReadOnlyFolderPolicy("/work")
            )

    async def fake_request_once(*_args, **_kwargs):
        return SimpleNamespace(status_code=404, _body=b"")

    monkeypatch.setattr(mailru_webdav, "_request_once", fake_request_once)
    with pytest.raises(MetadataError, match="^folder_unavailable$"):
        await mailru_webdav.list_mailru_folder(
            account="user@mail.ru",
            password="app-password",
            folder="/work/gone",
            policy=ReadOnlyFolderPolicy("/work"),
        )


def test_alembic_single_head_and_disk_binding_migration_rollback_contract():
    repo_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(repo_root / "tests/fixtures/historical/alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    script_dir = ScriptDirectory.from_config(cfg)
    (head,) = script_dir.get_heads()
    assert "p22t28_disk_folder_binding" in {r.revision for r in script_dir.iterate_revisions(head, "base")}
    rev = script_dir.get_revision("p22t28_disk_folder_binding")
    assert rev.down_revision == "0168"
    source = Path(rev.path).read_text()
    assert "Cannot downgrade while disk_folder bindings exist" in source
    assert "DELETE FROM" in source and "task_plan_revisions" in source


async def test_stop_after_partial_admit_carries_multi_folder_coverage_on_exception(monkeypatch):
    calls = 0

    async def partial_then_quota(**kwargs):
        nonlocal calls
        calls += 1
        if kwargs["connection_id"] == 11:
            return {"created": 2, "metadata_changed": 0, "admitted": 2, "next_offset": None, "truncated": False}
        if kwargs["offset"] == 0:
            return {"created": 100, "metadata_changed": 0, "admitted": 100, "next_offset": 100, "truncated": False}
        raise CatalogCapacityError("catalog_quota")

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", partial_then_quota)
    plan = parse_execution_plan(
        json.dumps(
            _disk_plan(
                parameters={"max_items": 200},
                on_failure="stop",
                extra_bindings=[
                    {
                        "name": "folder_two",
                        "capability": "mailru_cloud.folders.list",
                        "resource_id": 22,
                        "path": "/docs",
                        "workspace_account": "c" * 64,
                    }
                ],
            )
        )
    )
    with pytest.raises(TaskStepUnavailable, match="^catalog_quota$") as exc_info:
        await task_run_disk.list_disk_folder(
            None,
            _context(plan),
            plan.steps[0],
            {},
            (
                _resource("yandex_disk.folders.list", 11, "/work"),
                _resource("mailru_cloud.folders.list", 22, "/docs"),
            ),
        )
    assert calls == 3
    assert exc_info.value.coverage == (
        {
            "connection_id": 11,
            "provider": "yandex_disk",
            "folder": "/work",
            "status": "done",
            "admitted": 2,
            "created": 2,
            "metadata_changed": 0,
            "pages": 1,
            "truncated": False,
        },
        {
            "connection_id": 22,
            "provider": "mailru_cloud",
            "folder": "/docs",
            "status": "unavailable",
            "error": "catalog_quota",
            "admitted": 100,
            "created": 100,
            "metadata_changed": 0,
            "pages": 1,
            "truncated": True,
        },
    )


async def test_continue_partial_all_unavailable_preserves_distinct_per_folder_reasons(monkeypatch):
    async def all_fail(**kwargs):
        if kwargs["connection_id"] == 11:
            raise MetadataError("folder_unavailable")
        raise ConnectionDenied()

    monkeypatch.setattr(task_run_disk, "refresh_catalog_page", all_fail)
    plan = parse_execution_plan(
        json.dumps(
            _disk_plan(
                parameters={"max_items": 20},
                on_failure="continue_partial",
                extra_bindings=[
                    {
                        "name": "folder_two",
                        "capability": "mailru_cloud.folders.list",
                        "resource_id": 22,
                        "path": "/docs",
                        "workspace_account": "c" * 64,
                    }
                ],
            )
        )
    )
    with pytest.raises(TaskStepUnavailable, match="^folder_unavailable$") as exc_info:
        await task_run_disk.list_disk_folder(
            None,
            _context(plan),
            plan.steps[0],
            {},
            (
                _resource("yandex_disk.folders.list", 11, "/work/missing"),
                _resource("mailru_cloud.folders.list", 22, "/docs/revoked"),
            ),
        )
    assert [(row["provider"], row["status"], row["error"]) for row in exc_info.value.coverage] == [
        ("yandex_disk", "unavailable", "folder_unavailable"),
        ("mailru_cloud", "unavailable", "policy_revoked"),
    ]


async def test_worker_execute_step_persists_failed_step_sources_for_stop_and_continue_partial(monkeypatch):
    from contextlib import asynccontextmanager

    from app.services import task_run_worker

    saved_runs = []

    class _FakeSession:
        @asynccontextmanager
        async def begin(self):
            yield

        @asynccontextmanager
        async def begin_nested(self):
            yield

    @asynccontextmanager
    async def fake_session_maker():
        yield _FakeSession()

    for mode in ("stop", "continue_partial"):
        run = SimpleNamespace(result={}, checkpoint_encrypted=None)
        saved_runs.append((mode, run))
        plan = parse_execution_plan(json.dumps(_disk_plan(parameters={"max_items": 20}, on_failure=mode)))
        coverage = (
            {
                "connection_id": 11,
                "provider": "yandex_disk",
                "folder": "/work",
                "status": "unavailable",
                "error": "folder_unavailable",
                "admitted": 5,
                "created": 5,
                "metadata_changed": 0,
                "pages": 1,
                "truncated": True,
            },
        )

        async def fake_locked_run(_session, _claim, _run=run):
            return _run

        async def fake_perform_step(*_args, _cov=coverage, **_kwargs):
            raise TaskStepUnavailable("folder_unavailable", coverage=_cov)

        monkeypatch.setattr(task_run_worker, "async_session_maker", fake_session_maker)
        monkeypatch.setattr(task_run_worker, "_locked_run", fake_locked_run)
        monkeypatch.setattr(task_run_worker, "_perform_step", fake_perform_step)

        if mode == "stop":
            with pytest.raises(task_run_worker.TaskRunStopped, match="^task_step_unavailable$"):
                await task_run_worker._execute_step(SimpleNamespace(), plan, {}, plan.steps[0])
        else:
            await task_run_worker._execute_step(SimpleNamespace(), plan, {}, plan.steps[0])

        step_record = run.result["steps"]["list_files"]
        assert step_record["status"] == "unavailable"
        assert step_record["error"] == "folder_unavailable"
        assert step_record["sources"] == list(coverage)


def test_file_catalog_owned_helper_defaults_to_yandex_disk():
    import inspect

    from app.models.managers.file_catalog_manager import _owned

    assert inspect.signature(_owned).parameters["provider"].default == "yandex_disk"


async def test_disk_reauth_maps_to_reauthorization_required_while_mail_keeps_reauth_required(monkeypatch):
    from app.integrations.task_resources import ResolutionIssue
    from app.services import task_execution_plans, task_run_admission, task_run_worker

    assert task_run_admission._permitted_result({"code": "reauthorization_required"}) == {
        "code": "reauthorization_required"
    }

    async def fake_resolve(_session, _identity, _capability, _selection):
        return ResolutionIssue.REAUTH

    monkeypatch.setattr(task_execution_plans, "_permits", lambda *_args: True)
    monkeypatch.setattr(task_execution_plans, "_resolve", fake_resolve)
    disk_plan = parse_execution_plan(json.dumps(_disk_plan(parameters={"max_items": 10})))
    with pytest.raises(ExecutionPlanError, match="^reauthorization_required$"):
        await task_execution_plans._validate_resources(None, (1, 2, "owner"), disk_plan)

    mail_plan_obj = parse_execution_plan(json.dumps(mail_plan(12, "b" * 64)))
    with pytest.raises(ExecutionPlanError, match="^reauth_required$"):
        await task_execution_plans._validate_resources(None, (1, 2, "owner"), mail_plan_obj)

    async def fake_resolve_worker(_session, **_kwargs):
        return ResolutionIssue.REAUTH

    monkeypatch.setattr(task_run_worker, "resolve_task_resource", fake_resolve_worker)
    fake_run = SimpleNamespace(tenant_id=1, principal_id=2)
    with pytest.raises(task_run_worker.TaskRunStopped, match="^reauthorization_required$"):
        await task_run_worker._resolve_bindings(None, fake_run, disk_plan, disk_plan.steps[0], {})
    with pytest.raises(task_run_worker.TaskRunStopped, match="^reauth_required$"):
        await task_run_worker._resolve_bindings(None, fake_run, mail_plan_obj, mail_plan_obj.steps[0], {})
