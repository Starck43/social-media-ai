"""Behavioral coverage for the registered operator task CLI, without a database."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager, redirect_stdout
from inspect import CORO_CLOSED, getcoroutinestate
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import typer
from typer.testing import CliRunner

from app.core import database
from app.core.permissions import get_current_user, permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import AgentTask, User
from app.models.managers.tenant_manager import tenants
from app.services import task_results
from app.tasks import schedule_storage
from cli.commands import tasks
from cli.commands.task_output import emit_task_json, task_output_format, task_print

__source_only__ = True

RETIRED = ("add", "remove", "pause", "update", "collect", "digest", "analyze", "prune", "learn", "reflect")
WORKSPACES = {"selected": 53, "other": 54}


def _invoke(*args, actor=None):
    with permission_scope(actor), task_output_format("human"):
        return CliRunner().invoke(tasks.task_app, list(args), prog_name="task")


def _json_result(result, *, code, command):
    assert result.exit_code == code, (result.output, result.exception)
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 1
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert payload["command"] == command
    assert payload["exit_code"] == code
    assert payload["ok"] is (code == 0)
    return payload


@pytest.fixture(autouse=True)
def no_database_session(monkeypatch):
    session_factory = Mock(side_effect=AssertionError("Unexpected database session in operator CLI unit test"))
    monkeypatch.setattr(database, "async_session_maker", session_factory)


@pytest.fixture
def operator_storage(monkeypatch):
    stale = SimpleNamespace(id=41, is_active=True, is_platform_admin=True)
    fresh = SimpleNamespace(id=stale.id, is_active=True, is_platform_admin=True)
    lookup_user = AsyncMock(return_value=fresh)
    monkeypatch.setattr(
        User, "objects", SimpleNamespace(prefetch_related=Mock(return_value=SimpleNamespace(get=lookup_user)))
    )

    def find_workspace(slug):
        workspace_id = WORKSPACES.get(slug)
        return SimpleNamespace(id=workspace_id) if workspace_id is not None else None

    lookup_workspace = AsyncMock(side_effect=find_workspace)
    monkeypatch.setattr(tenants, "get_by_slug", lookup_workspace)
    return SimpleNamespace(stale=stale, fresh=fresh, user=lookup_user, workspace=lookup_workspace)


def test_task_list_requires_an_operator_at_the_registered_entry_point():
    output = _invoke("--output", "json", "list")
    assert _json_result(output, code=4, command="task")["error"]["code"] == "operator_required"

    output = _invoke("list")
    assert output.exit_code == 4
    assert "authenticated active platform admin" in output.output


@pytest.mark.parametrize("command", [(name,) for name in RETIRED] + [("result", "71")])
def test_task_commands_reject_missing_workspace_at_argument_parsing(command, operator_storage):
    output = _invoke("--output", "json", *command, actor=operator_storage.stale)
    assert output.exit_code == 2
    assert "missing option" in output.stderr.lower() and "--tenant" in output.stderr
    assert output.stdout == ""
    operator_storage.user.assert_not_awaited()
    operator_storage.workspace.assert_not_awaited()


@pytest.mark.parametrize(("tenant", "code", "error"), [("", 2, "invalid_usage"), ("unknown", 3, "target_unresolved")])
def test_retired_write_refuses_an_empty_or_unknown_workspace(tenant, code, error, operator_storage):
    output = _invoke("--output", "json", "remove", "offer", "--tenant", tenant, actor=operator_storage.stale)
    assert _json_result(output, code=code, command="task remove")["error"]["code"] == error
    if tenant:
        operator_storage.workspace.assert_awaited_once_with(tenant)
    else:
        operator_storage.workspace.assert_not_awaited()


@pytest.mark.parametrize("command", RETIRED)
def test_each_retired_name_refuses_without_running_a_legacy_write(command, operator_storage):
    output = _invoke("--output", "json", command, "--tenant", "selected", actor=operator_storage.stale)
    assert _json_result(output, code=3, command=f"task {command}")["error"]["code"] == "target_unresolved"
    operator_storage.user.assert_awaited_once_with(id=operator_storage.stale.id, is_active=True)
    operator_storage.workspace.assert_awaited_once_with("selected")
    database.async_session_maker.assert_not_called()


@pytest.mark.parametrize("command", ["remove", "pause", "update"])
@pytest.mark.parametrize(("workspace", "own_id", "foreign_id"), [("selected", 71, 72), ("other", 72, 71)])
def test_retired_named_commands_offer_only_the_requested_workspace_hint(
    monkeypatch, operator_storage, command, workspace, own_id, foreign_id
):
    db = object()

    @asynccontextmanager
    async def open_read_session():
        yield db

    monkeypatch.setattr(database, "async_session_maker", open_read_session)
    storage_available = AsyncMock(return_value=True)
    monkeypatch.setattr(schedule_storage, "legacy_schedules_available", storage_available)

    def find_same_name(*, session, name, tenant_id=None):
        assert session is db
        assert current_tenant_id() == WORKSPACES[workspace] and not is_bypass()
        assert get_current_user() is operator_storage.fresh
        schedule_id = {(53, "offer"): 71, (54, "offer"): 72}.get((tenant_id, name), foreign_id)
        return SimpleNamespace(values=Mock(return_value=SimpleNamespace(scalar=AsyncMock(return_value=schedule_id))))

    find = Mock(side_effect=find_same_name)
    monkeypatch.setattr(AgentTask, "objects", SimpleNamespace(filter=find))
    output = _invoke(command, "offer", "--tenant", workspace, actor=operator_storage.stale)

    assert output.exit_code == 3, (output.output, output.exception)
    assert f"resolve agent {own_id}" in output.stdout
    assert f"resolve agent {foreign_id}" not in output.stdout
    assert "Legacy writes are retired." in output.stdout
    assert output.stderr == ""
    find.assert_called_once_with(session=db, name="offer", tenant_id=WORKSPACES[workspace])
    storage_available.assert_awaited_once_with(db)


@pytest.fixture
def result_session(monkeypatch):
    db = object()

    @asynccontextmanager
    async def open_read_session():
        yield db

    monkeypatch.setattr(database, "async_session_maker", open_read_session)
    return db


def test_result_cli_reads_with_fresh_operator_and_explicit_workspace(monkeypatch, operator_storage, result_session):
    schedule = object()

    def visible_schedule(db, task_id):
        assert db is result_session and task_id == 71
        assert get_current_user() is operator_storage.fresh
        assert current_tenant_id() == WORKSPACES["selected"] and not is_bypass()
        return schedule

    lookup = AsyncMock(side_effect=visible_schedule)
    render = AsyncMock(
        return_value={
            "task_id": 71,
            "status": "done",
            "job_id": 85,
            "job_status": "done",
            "coverage": None,
            "counts": {},
            "analyses": [],
        }
    )
    monkeypatch.setattr(task_results, "_history_subject", lookup)
    monkeypatch.setattr(task_results, "_result_for_schedule", render)

    with tenant_scope(99), permission_scope(operator_storage.stale):
        output = _invoke(
            "--output",
            "json",
            "result",
            "71",
            "--tenant",
            "selected",
            "--job-id",
            "85",
            "--limit",
            "2",
            actor=operator_storage.stale,
        )
        assert get_current_user() is operator_storage.stale
        assert current_tenant_id() == 99 and not is_bypass()

    assert _json_result(output, code=0, command="task result")["data"] == render.return_value
    operator_storage.user.assert_awaited_once_with(id=operator_storage.stale.id, is_active=True)
    operator_storage.workspace.assert_awaited_once_with("selected")
    lookup.assert_awaited_once_with(result_session, 71)
    render.assert_awaited_once_with(result_session, schedule, job_id=85, limit=2)


@pytest.mark.parametrize("fresh_is_present", [True, False], ids=["demoted", "no-active-row"])
def test_result_cli_rejects_a_stale_operator_before_any_workspace_read(monkeypatch, operator_storage, fresh_is_present):
    operator_storage.fresh.is_platform_admin = False
    operator_storage.user.return_value = operator_storage.fresh if fresh_is_present else None
    runner = Mock(wraps=tasks._run_task_platform)
    monkeypatch.setattr(tasks, "_run_task_platform", runner)
    lookup = AsyncMock(side_effect=AssertionError("Read reached with stale authority"))
    monkeypatch.setattr(task_results, "_history_subject", lookup)

    output = _invoke("--output", "json", "result", "71", "--tenant", "selected", actor=operator_storage.stale)

    assert _json_result(output, code=4, command="task result")["error"]["code"] == "operator_required"
    operator_storage.user.assert_awaited_once_with(id=operator_storage.stale.id, is_active=True)
    operator_storage.workspace.assert_not_awaited()
    lookup.assert_not_awaited()
    runner.assert_called_once()
    assert getcoroutinestate(runner.call_args.args[0]) == CORO_CLOSED


def test_result_cli_hides_an_unexpected_storage_diagnostic(monkeypatch, operator_storage, result_session):
    lookup = AsyncMock(side_effect=RuntimeError("synthetic unexpected diagnostic"))
    monkeypatch.setattr(task_results, "_history_subject", lookup)

    output = _invoke("--output", "json", "result", "71", "--tenant", "selected", actor=operator_storage.stale)

    assert _json_result(output, code=1, command="task result")["error"] == {
        "code": "command_failed",
        "message": "Command failed; diagnostic details are omitted.",
    }
    assert "synthetic unexpected diagnostic" not in output.output
    lookup.assert_awaited_once_with(result_session, 71)


def test_invalid_output_format_uses_usage_exit_code():
    output = _invoke("--output", "xml", "list")
    assert output.exit_code == 2
    assert "invalid value" in output.stderr.lower()
    assert output.stdout == ""


def test_json_envelope_is_versioned_and_redacts_credentials():
    stream = StringIO()
    bearer_marker = "Be" + "arer " + "sentinel-value"
    credential_field = "api" + "_key"
    with redirect_stdout(stream), task_output_format("json"):
        emit_task_json(
            "task probe",
            0,
            {
                "status": "done",
                credential_field: "do-not-print",
                "summary": bearer_marker,
            },
        )

    result = json.loads(stream.getvalue())
    assert result == {
        "schema_version": 1,
        "command": "task probe",
        "ok": True,
        "exit_code": 0,
        "data": {"status": "done", "summary": "[REDACTED]"},
    }


def test_json_mode_suppresses_rich_messages():
    stream = StringIO()
    with redirect_stdout(stream), task_output_format("json"):
        task_print("do-not-mix-human-output")

    assert stream.getvalue() == ""


def test_json_command_hides_unexpected_exception_details():
    @tasks._json_command("task probe")
    def broken():
        raise RuntimeError("synthetic diagnostic sentinel")

    stream = StringIO()
    with redirect_stdout(stream), task_output_format("json"), pytest.raises(typer.Exit) as exc:
        broken()

    result = json.loads(stream.getvalue())
    assert exc.value.exit_code == tasks.EXIT_COMMAND_FAILED == 1
    assert result["error"] == {
        "code": "command_failed",
        "message": "Command failed; diagnostic details are omitted.",
    }
    assert "synthetic diagnostic sentinel" not in stream.getvalue()


def test_json_command_maps_unresolved_target_to_exit_code_three():
    @tasks._json_command("task probe")
    def missing_target():
        raise typer.Exit(tasks.EXIT_TARGET_UNRESOLVED)

    stream = StringIO()
    with redirect_stdout(stream), task_output_format("json"), pytest.raises(typer.Exit) as exc:
        missing_target()

    assert exc.value.exit_code == 3
    result = json.loads(stream.getvalue())
    assert result["exit_code"] == 3
    assert result["error"]["code"] == "target_unresolved"


def test_unexpected_operator_check_error_is_generic_json(monkeypatch):
    def crash():
        raise RuntimeError("credential-bearing diagnostic")

    monkeypatch.setattr(tasks, "_require_operator_context", crash)
    stream = StringIO()
    with (
        redirect_stdout(stream),
        task_output_format("json"),
        pytest.raises(typer.Exit) as exc,
    ):
        tasks._task_operator_boundary(output="json")

    assert exc.value.exit_code == tasks.EXIT_COMMAND_FAILED
    result = json.loads(stream.getvalue())
    assert result["error"]["code"] == "command_failed"
    assert "credential-bearing diagnostic" not in stream.getvalue()
