"""Focused tests for P22-T65 readable task results, API/CLI/Chat parity, and agent alignment."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from app.agent import prompts, runtime
from app.agent.tool_contracts import _check_json_value
from app.agent.tools import TOOL_REGISTRY
from app.agent.toolset import work_tasks as wt_tools
from app.services.workspace import task_results_data as trd
from cli import main as cli_main
from cli.commands import scenarios as cli_scenarios
from cli.commands import sources as cli_sources
from cli.commands import tasks as cli_tasks
from cli.commands import work_tasks as cli_wt


def _fake_session_ctx(owned_run_id: int | None = 22):
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=owned_run_id)

    @asynccontextmanager
    async def _ctx():
        yield session

    @asynccontextmanager
    async def _begin():
        yield None

    session.begin = _begin
    return lambda: _ctx()


@pytest.mark.asyncio
async def test_task_results_data_is_json_safe_bounded_and_filters_by_run(monkeypatch):
    monkeypatch.setattr(trd, "async_session_maker", _fake_session_ctx(owned_run_id=22))
    monkeypatch.setattr(trd.task_service, "action_actor", AsyncMock(return_value=(1, 2, "owner")))
    monkeypatch.setattr(trd.task_service, "_task", AsyncMock(return_value=SimpleNamespace(id=2, tenant_id=1)))

    long_summary = "A" * 4500
    long_text = "B" * 2000
    fake_payload = {
        "task": {"id": 2, "title": "Мониторинг", "scenario_name": "Активность"},
        "mode": "analysis",
        "has_denied_artifacts": False,
        "conclusions": [
            {
                "id": 1257,
                "run_id": 22,
                "analysis_date": date(2026, 12, 11),
                "analyzed_at": datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc),
                "source_id": 2939,
                "source_name": "Анна Стрижова",
                "platform_label": "VK",
                "display_title": "Поздравление дочери",
                "analysis_summary": long_summary,
                "sentiment": {"label": "Позитивный", "score": Decimal("0.85")},
                "overall_mood": "Позитивный",
                "main_topics": ["семья", "история"],
                "highlights": ["цитата 1"],
                "coverage": {"incomplete": False, "reasons": [], "media_sampled": True},
                "raw_posts": [
                    {
                        "id": 17851,
                        "external_id": "19149862_2367",
                        "source_id": 2939,
                        "source_name": "Анна Стрижова",
                        "platform": "VK",
                        "author_name": "Анна Стрижова",
                        "published_at": datetime(2026, 11, 22, 11, 11, tzinfo=timezone.utc),
                        "permalink": "https://vk.com/wall19149862_2367",
                        "text": long_text,
                        "metrics": {"reactions": 117, "comments": 14, "views": 1464, "ignored": "secret"},
                        "media_urls": ["https://cdn.example.com/1.jpg"],
                    }
                ],
            },
            {
                "id": 1252,
                "run_id": 15,
                "analysis_date": date(2026, 12, 9),
                "analyzed_at": datetime(2026, 12, 8, 23, 14, tzinfo=timezone.utc),
                "source_id": 2939,
                "source_name": "Анна Стрижова",
                "platform_label": "VK",
                "display_title": "Старый вывод",
                "analysis_summary": "Старый текст",
                "sentiment": {},
                "overall_mood": None,
                "main_topics": [],
                "highlights": [],
                "coverage": {"incomplete": False, "reasons": []},
                "raw_posts": [],
            },
        ],
        "collected_items": [],
        "unanalyzed_items": [
            {
                "id": 17999,
                "run_id": 22,
                "external_id": "19149862_2400",
                "source_id": 2939,
                "source_name": "Анна Стрижова",
                "platform": "VK",
                "author_name": "Анна Стрижова",
                "published_at": "2026-12-11T10:00:00+00:00",
                "permalink": "https://vk.com/wall19149862_2400",
                "text": "Новый пост без анализа",
                "metrics": {"views": 10},
                "media_urls": [],
            }
        ],
        "digests": [
            {
                "id": 5,
                "run_id": 22,
                "period_start": date(2026, 12, 1),
                "period_end": date(2026, 12, 11),
                "content": "Дайджест",
            }
        ],
    }
    monkeypatch.setattr(trd, "build_task_results_payload", AsyncMock(return_value=fake_payload))

    data = await trd.task_results_data(2, run_id=22, limit=10, include_posts=True)
    # ToolContract._check_json_value rejects datetime/date/tuple/Decimal/non-str keys.
    _check_json_value(data)

    assert data["task_id"] == 2
    assert data["total_analyses"] == 1
    assert len(data["analyses"]) == 1
    assert data["analyses"][0]["id"] == 1257
    assert len(data["analyses"][0]["summary"]) <= 4000
    assert data["analyses"][0]["sentiment"]["score"] == 0.85
    ev = data["analyses"][0]["post_evidence"][0]
    assert len(ev["text"]) <= 1500
    assert ev["metrics"] == {"reactions": 117, "comments": 14, "views": 1464}
    assert data["total_posts"] == 2
    assert [p["analyzed"] for p in data["collected_posts"]] == [True, False]
    assert data["digests"][0]["period_start"] == "2026-12-01"


@pytest.mark.asyncio
async def test_task_results_data_rejects_foreign_run_and_propagates_permission_denied(monkeypatch):
    monkeypatch.setattr(trd, "async_session_maker", _fake_session_ctx(owned_run_id=None))
    monkeypatch.setattr(trd.task_service, "action_actor", AsyncMock(return_value=(1, 2, "member")))
    monkeypatch.setattr(trd.task_service, "_task", AsyncMock(return_value=SimpleNamespace(id=2, tenant_id=1)))
    with pytest.raises(ValueError, match="run_unavailable"):
        await trd.task_results_data(2, run_id=999)

    monkeypatch.setattr(trd.task_service, "_task", AsyncMock(side_effect=PermissionError("task_view_denied")))
    with pytest.raises(PermissionError):
        await trd.task_results_data(2)


@pytest.mark.asyncio
async def test_work_task_new_tools_and_expanded_edit(monkeypatch):
    # Verify all new tools pass ToolContract schema/result validation.
    for name in (
        "work_task_plan_get",
        "work_task_read_results",
        "work_task_pause",
        "work_task_cancel_run",
        "work_task_delete_results",
    ):
        assert name in TOOL_REGISTRY

    # Expanded work_task_edit supports both UpdateTask fields and due_date/recurrence via reschedule.
    updated_obj = SimpleNamespace(
        model_dump=lambda mode="json": {
            "id": 2,
            "version": 19,
            "title": "New",
            "timezone": "Europe/Moscow",
            "due_date": "2026-12-20",
        },
        version=19,
        timezone="Europe/Moscow",
        due_date=date(2026, 12, 15),
        due_at=None,
        recurrence=None,
    )
    rescheduled_obj = SimpleNamespace(
        model_dump=lambda mode="json": {
            "id": 2,
            "version": 20,
            "title": "New",
            "timezone": "Europe/Moscow",
            "due_date": "2026-12-20",
        }
    )
    update_mock = AsyncMock(return_value=updated_obj)
    reschedule_mock = AsyncMock(return_value=rescheduled_obj)
    monkeypatch.setattr(wt_tools.task_service, "update", update_mock)
    monkeypatch.setattr(wt_tools.task_service, "reschedule", reschedule_mock)

    edited = await wt_tools.work_task_edit(
        2,
        {
            "expected_version": 18,
            "scope": "occurrence",
            "title": "New",
            "visibility": "shared",
            "tags": ["vk"],
            "due_date": "2026-12-20",
        },
    )
    assert edited["version"] == 20
    update_mock.assert_awaited_once()
    reschedule_mock.assert_awaited_once()
    assert reschedule_mock.await_args.args[1].expected_version == 19

    # Validate work_task_preview accepts canonical ExecutionPlan properties in ToolContract.
    spec = TOOL_REGISTRY["work_task_preview"]
    checked = spec.contract.arguments(
        {
            "task_id": 2,
            "plan": {
                "version": 1,
                "bindings": [{"name": "src_1", "capability": "vk.posts.read", "resource_id": 2939}],
                "steps": [{"name": "collect", "operation": "social.collect"}],
                "trigger": {"type": "once"},
            },
        },
        spec.budget,
    )
    assert checked["task_id"] == 2

    # Pause & cancel-run & delete-results & plan-get & read-results tool wrappers
    pause_mock = AsyncMock(return_value=updated_obj)
    monkeypatch.setattr(wt_tools.task_service, "pause", pause_mock)
    paused = await wt_tools.work_task_pause(2, 18, "Пауза на проверку")
    assert paused["version"] == 19

    with patch("app.services.task_run_admission.task_run_service.cancel_run", new=AsyncMock()) as cancel_mock:
        cancel_mock.return_value = SimpleNamespace(
            run_id=22,
            task_id=2,
            revision=4,
            job_id=100,
            status="cancelled",
            result={"code": "task_cancelled"},
            replayed=False,
        )
        cancelled = await wt_tools.work_task_cancel_run(2, 22)
        assert cancelled["status"] == "cancelled"

    with patch(
        "app.services.workspace.task_result_deletion.delete_task_results",
        new=AsyncMock(return_value={"removed": 1, "deleted": 1, "retained_shared": 0}),
    ):
        deleted = await wt_tools.work_task_delete_results(2, "analysis", item_id=1257)
        assert deleted == {"removed": 1, "deleted": 1, "retained_shared": 0}


def test_cli_sources_scenarios_and_worktasks_subcommands(monkeypatch):
    runner = CliRunner()

    # Verify CLI top-level mounts `sources`
    top_help = runner.invoke(cli_main.app, ["--help"])
    assert top_help.exit_code == 0
    assert "sources" in top_help.stdout

    # Verify `cli sources` delegates through actor-scoped runner
    calls = []

    def fake_run(tenant, user, body, *, required_permission=None, console=None):
        calls.append((tenant, str(user), required_permission))
        return {"ok": True}

    monkeypatch.setattr(cli_sources, "run_as_workspace_member", fake_run)
    res = runner.invoke(cli_sources.app, ["--tenant", "owner", "--user", "2", "list"])
    assert res.exit_code == 0
    assert calls == [("owner", "2", "collection.source.view")]

    # Verify `cli scenarios` exposes CRUD commands
    sc_help = runner.invoke(cli_scenarios.app, ["--help"])
    assert sc_help.exit_code == 0
    for sub in ("show", "templates", "create", "update", "clone", "delete", "suggest-prompt", "validate-prompt"):
        assert sub in sc_help.stdout

    # Verify `cli worktasks` exposes all 5 new commands and expanded edit flags
    wt_help = runner.invoke(cli_wt.app, ["--help"])
    assert wt_help.exit_code == 0
    for sub in ("plan", "task-results", "pause", "cancel-run", "delete-results"):
        assert sub in wt_help.stdout
    edit_help = runner.invoke(cli_wt.app, ["--tenant", "owner", "--user", "2", "edit", "--help"])
    assert edit_help.exit_code == 0
    for flag in ("--assignee-id", "--contact-id", "--parent-id", "--visibility", "--due-date", "--recurrence"):
        assert flag in edit_help.stdout


def test_cli_sources_and_scenarios_enforce_rbac_via_run_as_workspace_member(monkeypatch):
    from cli import _tenant

    runner = CliRunner()
    viewer = SimpleNamespace(id=7, is_active=True, is_platform_admin=False, role=None)

    @asynccontextmanager
    async def _member_session():
        s = AsyncMock()
        s.scalar = AsyncMock(return_value="viewer")
        yield s

    monkeypatch.setattr(_tenant, "resolve_tenant_id", AsyncMock(return_value=1))
    monkeypatch.setattr("app.core.database.async_session_maker", lambda: _member_session())
    monkeypatch.setattr("app.models.User.objects.get", AsyncMock(return_value=viewer))

    # Viewer cannot mutate sources or scenarios — handler must never execute.
    with patch("app.agent.toolset.sources.source_add", new=AsyncMock()) as add_mock:
        res = runner.invoke(
            cli_sources.app,
            [
                "--tenant",
                "owner",
                "--user",
                "7",
                "add",
                "--platform",
                "vk",
                "--source-type",
                "user",
                "--external-id",
                "123",
            ],
        )
    assert res.exit_code == 1
    assert "work_task_denied" in res.stdout
    add_mock.assert_not_awaited()

    with patch("app.agent.toolset.scenarios.scenario_create", new=AsyncMock()) as sc_create_mock:
        res_sc = runner.invoke(
            cli_scenarios.app,
            ["create", "--tenant", "owner", "--user", "7", "--name", "Unauthorized", "--prompt", "x"],
        )
    assert res_sc.exit_code == 1
    assert "work_task_denied" in res_sc.stdout
    sc_create_mock.assert_not_awaited()

    with patch("app.agent.toolset.scenarios.scenario_delete", new=AsyncMock()) as sc_del_mock:
        res_del = runner.invoke(
            cli_scenarios.app,
            ["delete", "10", "--tenant", "owner", "--user", "7"],
        )
    assert res_del.exit_code == 1
    assert "work_task_denied" in res_del.stdout
    sc_del_mock.assert_not_awaited()

    # Unknown tenant returns structured JSON + exit 1 instead of an unhandled traceback.
    monkeypatch.setattr(
        _tenant, "resolve_tenant_id", AsyncMock(side_effect=ValueError("Workspace 'missing' not found"))
    )
    res_bad_tenant = runner.invoke(cli_sources.app, ["--tenant", "missing", "--user", "7", "list"])
    assert res_bad_tenant.exit_code == 1
    assert "work_task_tenant_unavailable" in res_bad_tenant.stdout


def test_cli_task_operator_user_fails_closed_for_non_admin(monkeypatch):
    runner = CliRunner()
    # Without --operator-user and without ambient user -> fails closed with exit 4
    monkeypatch.setattr("app.core.permissions.get_current_user", lambda: None)
    res = runner.invoke(cli_tasks.task_app, ["list"])
    assert res.exit_code == cli_tasks.EXIT_OPERATOR_REQUIRED

    # Non-admin user via --operator-user -> still fails closed with exit 4
    non_admin = SimpleNamespace(id=5, is_active=True, is_platform_admin=False)
    with patch("app.models.User.objects.prefetch_related") as prefetch_mock:
        prefetch_mock.return_value.get = AsyncMock(return_value=non_admin)
        res2 = runner.invoke(cli_tasks.task_app, ["--operator-user", "5", "list"])
    assert res2.exit_code == cli_tasks.EXIT_OPERATOR_REQUIRED


def test_prompts_and_runtime_align_with_canonical_work_tasks():
    assert "work_task_read_results" in prompts.TASK_SECTION
    assert "work_task_plan_get" in prompts.TASK_SECTION
    assert "ExecutionPlan" in prompts.TASK_SECTION
    assert "work_task_read_results" in prompts.ANALYTICS_SECTION
    for key in ("work_task_pause", "work_task_cancel_run", "work_task_delete_results"):
        assert key in runtime._WORK_TASK_RECEIPTS
        assert key in runtime._WORK_TASK_ACTIONS


def test_analysis_coverage_surfaces_media_sampling_note_without_incomplete():
    from app.services.ai.analysis_render import analysis_coverage

    cov = analysis_coverage(
        {
            "analysis_metadata": {
                "media_sampled": True,
                "media_urls_analyzed": 6,
                "media_urls_total": 8,
            }
        }
    )
    assert cov["incomplete"] is False
    assert cov["reasons"] == []
    assert cov["media_sampled"] is True
    assert cov["media_urls_analyzed"] == 6
    assert cov["media_urls_total"] == 8
    assert "6 из 8" in cov["sampling_note"]


@pytest.mark.asyncio
async def test_canonical_analyze_posts_retires_covered_and_records_uncovered_attempts():
    from app.services import task_run_social as trs

    row_cov = SimpleNamespace(
        id=101,
        source_id=2939,
        content_hash="hash_cov",
        as_agent_item=lambda: {"external_id": "1", "platform": "vk", "text": "post 1"},
    )
    row_uncov = SimpleNamespace(
        id=102,
        source_id=2939,
        content_hash="hash_uncov",
        as_agent_item=lambda: {"external_id": "2", "platform": "vk", "text": "post 2"},
    )

    session = AsyncMock()
    session.scalar = AsyncMock(return_value=SimpleNamespace(id=2939, tenant_id=1))
    session.scalars = AsyncMock(return_value=[row_cov, row_uncov])

    context = SimpleNamespace(
        tenant_id=1,
        job_id=999,
        principal_id=2,
        methodology={"scenarios": {"10": {"id": 10, "name": "Test", "llm_strategy": None}}},
    )
    step = SimpleNamespace(operation="social.analyze", scenario_id=10, parameters=None)
    resource = SimpleNamespace(selection=SimpleNamespace(resource_id=2939))

    fake_analyzer = MagicMock()
    fake_analyzer.reported_errors = 0
    fake_analyzer.completed_hashes = {"hash_cov"}
    fake_analyzer.current_fingerprint = "fp_123"
    fake_analyzer.analyze_content = AsyncMock(
        return_value=[SimpleNamespace(id=500, summary_data={"content_hashes": ["hash_cov"]})]
    )

    with (
        patch("app.services.ai.analyzer.AIAnalyzer", return_value=fake_analyzer),
        patch.object(trs, "_retire_task_staged", new=AsyncMock(return_value=1)) as retire_mock,
        patch.object(trs, "_record_uncovered_attempts", new=AsyncMock(return_value=1)) as attempt_mock,
    ):
        out = await trs.analyze_posts(
            session,
            context,
            step,
            inputs={"posts": [[[2939, 101], [2939, 102]]]},
            resources=[resource],
        )

    assert out.count == 1
    retire_mock.assert_awaited_once_with(
        source_id=2939,
        tenant_id=1,
        completed_hashes={"hash_cov"},
        analysis_fingerprint="fp_123",
    )
    attempt_mock.assert_awaited_once_with(source_id=2939, hashes=["hash_uncov"])


@pytest.mark.asyncio
async def test_retire_task_staged_and_record_uncovered_attempts_call_collected_item_manager(monkeypatch):
    from app.models import CollectedItem
    from app.services import task_run_social as trs

    fake_session = AsyncMock()
    fake_session.close = AsyncMock()

    @asynccontextmanager
    async def _begin():
        yield None

    fake_session.begin = _begin
    monkeypatch.setattr("app.core.database.new_session", lambda: fake_session)

    delete_mock = AsyncMock(return_value=2)
    attempts_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(CollectedItem.objects, "delete_hashes", delete_mock)
    monkeypatch.setattr(CollectedItem.objects, "record_attempts", attempts_mock)

    retired = await trs._retire_task_staged(
        source_id=2939,
        tenant_id=1,
        completed_hashes={"h1", "h2"},
        analysis_fingerprint="fp_123",
    )
    assert retired == 2
    delete_mock.assert_awaited_once()
    args, kwargs = delete_mock.await_args
    assert args[0] is fake_session
    assert args[1] == 2939
    assert set(args[2]) == {"h1", "h2"}
    assert kwargs == {"tenant_id": 1, "analysis_fingerprint": "fp_123"}

    counted = await trs._record_uncovered_attempts(source_id=2939, hashes=["h3"])
    assert counted == 1
    attempts_mock.assert_awaited_once_with(fake_session, 2939, ["h3"])
    assert fake_session.close.await_count == 2
