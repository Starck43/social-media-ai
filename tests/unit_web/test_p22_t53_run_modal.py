"""P22-T53: bounded launch outcomes and the terminal run notification."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.jobs import dispatcher
from app.services.task_run_outcomes import notification_summary, run_outcome

__source_only__ = True


def _run(status, result=None):
    return NS(status=status, result=result or {})


def test_finished_run_reports_bounded_counts():
    outcome = run_outcome(
        _run(
            "done",
            {
                "steps": {
                    "collect": {"status": "done", "count": 12},
                    "analyze": {"status": "done", "count": 3},
                },
                "coverage": "complete",
                "artifacts": {"collect": [{"kind": "collected", "id": 1, "source_ids": [7]}]},
            },
        )
    )

    assert outcome["tone"] == "ok" and outcome["title"] == "Выполнено"
    assert {"label": "Обработано записей", "value": 15} in outcome["counts"]


def test_partial_coverage_is_a_warning_not_success():
    outcome = run_outcome(_run("done", {"coverage": "partial", "steps": {}}))

    assert outcome["tone"] == "warning" and outcome["title"] == "Выполнено частично"


def test_refusal_code_keeps_its_fixed_explanation():
    outcome = run_outcome(_run("failed", {"code": "reauth_required", "auth_provider": "vk"}))

    assert outcome["tone"] == "error"
    assert outcome["title"] == "Нужно заново подключить доступ к источнику"
    assert "авторизация истекла" in outcome["hint"].lower() or "авторизация истекла" in outcome["hint"]
    assert outcome["auth_url"] == "/connections/vk/authorize" and outcome["auth_label"]


def test_live_outcome_renders_the_authorization_link():
    from pathlib import Path

    from jinja2 import Environment, FileSystemLoader

    templates = Path(__file__).resolve().parents[2] / "app/web/templates"
    env = Environment(loader=FileSystemLoader(templates), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    html = env.get_template("web/_task_run_live.html").render(
        receipt={
            "run_id": 9,
            "status": "failed",
            "status_label": "Ошибка",
            "effective_at": None,
            "waiting_reason": "",
            "phases": [],
            "live": False,
        },
        outcome=run_outcome(_run("failed", {"code": "reauth_required", "auth_provider": "vk"})),
    )

    assert 'href="/connections/vk/authorize"' in html
    assert "Обновить подключение" in html


def test_skipped_and_superseded_runs_are_quiet_facts():
    skipped = run_outcome(_run("skipped", {"reason": "active_run"}))
    superseded = run_outcome(_run("cancelled", {"reason": "superseded"}))

    assert skipped["tone"] == "quiet" and "ещё выполняется" in skipped["message"]
    assert superseded["tone"] == "quiet" and "новым" in superseded["message"]


def test_notification_summary_names_the_task_and_status():
    title, message, tone = notification_summary("Собрать сводку", _run("failed", {"code": "reauth_required"}))

    assert title == "Задача «Собрать сводку»: Нужно заново подключить доступ к источнику"
    assert "подключение источника" in message.lower()
    assert tone == "error"


def test_notification_summary_includes_bounded_counters():
    title, message, tone = notification_summary(
        "Task", _run("done", {"steps": {"collect": {"status": "done", "count": 12}}})
    )
    assert "Шагов выполнено: 1" in message
    assert "Обработано записей: 12" in message
    assert tone == "ok"


class _Session:
    def __init__(self, results):
        self.results = list(results)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def scalar(self, _query):
        return self.results.pop(0) if self.results else None


@pytest.mark.asyncio
async def test_terminal_canonical_run_creates_one_bounded_notification(monkeypatch):
    job = NS(id=5, task_run_id=9, tenant_id=1)
    run = NS(id=9, task_id=2, status="failed", result={"code": "reauth_required"})
    task = NS(id=2, title_encrypted="Собрать сводку")
    monkeypatch.setattr("app.core.database.async_session_maker", lambda: _Session([job, run, task]))
    create = AsyncMock()
    monkeypatch.setattr("app.services.notifications.service.notify.create", create)

    await dispatcher._notify_canonical_run(NS(job_id=5, tenant_id=1, initiated_by_user_id=8))

    create.assert_awaited_once()
    kwargs = create.await_args.kwargs
    assert kwargs["dedup_key"] == "task-run:9:outcome"
    assert kwargs["recipient_user_ids"] == [8]
    assert kwargs["severity"] == "action_required"
    assert "Собрать сводку" in kwargs["title"]


@pytest.mark.asyncio
async def test_live_canonical_run_does_not_notify(monkeypatch):
    job = NS(id=5, task_run_id=9, tenant_id=1)
    run = NS(id=9, task_id=2, status="running", result={})
    monkeypatch.setattr("app.core.database.async_session_maker", lambda: _Session([job, run]))
    create = AsyncMock()
    monkeypatch.setattr("app.services.notifications.service.notify.create", create)

    await dispatcher._notify_canonical_run(NS(job_id=5, tenant_id=1, initiated_by_user_id=8))

    create.assert_not_awaited()


@pytest.mark.parametrize(
    "provider,target",
    [
        ("vk", "/connections/vk/authorize"),
        ("telegram", "/web/settings/telegram-accounts"),
        ("mailru_mail", "/web/settings?tab=connections#conn-ws-email"),
        ("yandex_mail", "/web/settings?tab=connections#conn-ws-email"),
        ("gmail", "/web/settings?tab=connections#conn-ws-email"),
        ("custom_mail", "/web/settings?tab=connections#conn-ws-email"),
        ("mailru_cloud", "/web/settings?tab=connections#conn-ws-mailru_cloud"),
        ("yandex_disk", "/web/settings?tab=connections#conn-ws-yandex_disk"),
        ("bitrix24", "/web/settings?tab=connections#conn-ws-bitrix24"),
    ],
)
def test_provider_specific_action_is_bounded(provider, target):
    for code in ("reauth_required", "reauthorization_required"):
        outcome = run_outcome(
            _run("failed", {"code": code, "auth_provider": provider, "auth_url": "https://untrusted.invalid/"})
        )
        assert outcome["auth_url"] == target and outcome["auth_provider"] == provider
        assert "untrusted" not in repr(outcome)


@pytest.mark.parametrize("provider", [None, "", "unknown", "https://untrusted.invalid", ["vk"], {"provider": "vk"}])
def test_old_and_untrusted_authorization_errors_never_guess_vk(provider):
    outcome = run_outcome(_run("failed", {"code": "reauth_required", "auth_provider": provider}))
    assert outcome["auth_url"] == "/web/settings?tab=connections"
    assert "auth_provider" not in outcome
    assert "auth_url" not in run_outcome(_run("failed", {"code": "task_execution_failed", "auth_provider": "vk"}))


def test_only_failed_auth_sources_choose_action():
    entries = [
        {"provider": "vk", "status": "done"},
        {
            "provider": "yandex_disk",
            "status": "unavailable",
            "error": "reauthorization_required",
            "folder": "private-folder",
            "connection_id": 91342,
        },
    ]
    result = {"coverage": "partial", "steps": {"read": {"status": "done", "sources": entries}}}
    action = run_outcome(_run("done", result))
    assert (
        action["auth_url"].endswith("#conn-ws-yandex_disk")
        and "91342" not in repr(action)
        and "private-folder" not in repr(action)
    )
    result["code"] = "task_step_unavailable"
    assert run_outcome(_run("failed", result))["auth_provider"] == "yandex_disk"
    entries.append({"provider": "bitrix24", "status": "unavailable", "error": "reauthorization_required"})
    assert run_outcome(_run("failed", result))["auth_url"] == "/web/settings?tab=connections"


def test_participant_never_reconnects_someone_elses_account():
    for run in (
        _run("failed", {"code": "reauth_required", "auth_provider": "vk"}),
        _run(
            "done",
            {
                "coverage": "partial",
                "steps": {
                    "disk": {
                        "sources": [
                            {"status": "unavailable", "provider": "mailru_cloud", "error": "reauthorization_required"}
                        ]
                    }
                },
            },
        ),
    ):
        assert "auth_url" in run_outcome(run)
        assert not {"auth_provider", "auth_url", "auth_label"}.intersection(run_outcome(run, own_run=False))


def test_direct_vk_login_only_for_personal_selection():
    from app.integrations.catalog.task_capabilities import ResourceKind
    from app.integrations.task_resources import ResolutionIssue, ResourceSelection
    from app.services.execution_plan_contracts import binding_failure
    from app.services.social.vk_access import VKSelection
    from app.services.task_run_worker import TaskRunStopped

    for pin, expected in [(VKSelection("user", 77), "vk"), (VKSelection("api"), None), (None, None)]:
        selection = ResourceSelection(ResourceKind.SOCIAL_SOURCE, 1, vk_access=pin)
        error = binding_failure(ResolutionIssue.REAUTH, "vk.posts.read", selection, error_type=TaskRunStopped)
        assert str(error) == "reauth_required" and error.auth_provider == expected
