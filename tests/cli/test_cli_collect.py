"""Tests for the manual collection CLI (cli/commands/collect.py)."""

import pytest

from app.core.tenant_context import tenant_scope
from app.models import CollectedItem, Job
from cli.commands.collect import _parse_date

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("01-05-2025", "2025-05-01"),
        ("01.05.2025", "2025-05-01"),
        ("2025-05-01", "2025-05-01"),
    ],
)
def test_parse_date_valid(value, expected):
    assert str(_parse_date(value)) == expected


def test_parse_date_none():
    assert _parse_date(None) is None


def test_parse_date_invalid():
    with pytest.raises(Exception):
        _parse_date("not-a-date")


@pytest.mark.tenancy
async def test_a_tenant_scoped_collect_gets_a_job_and_stamps_run_id(monkeypatch, workspace, vk_sources):
    """The manual CLI branch stages raw rows under its acquired job."""
    from app.jobs.dispatcher import run_job_inline

    tenant, source_id = workspace.tenants[0], vk_sources[0]

    class FakeClient:
        async def collect_data(self, source, content_type):
            assert source.id == source_id
            return [{"id": "item-1", "text": "hello", "published_at": "2026-10-01", "platform": "vk"}]

    monkeypatch.setattr("app.services.monitoring.collector.get_social_client", lambda platform_obj: FakeClient())
    with tenant_scope(bypass=True):
        outcome = await run_job_inline("collect", {"source_ids": [source_id]}, tenant_id=tenant.id)
    assert outcome and outcome.get("status") == "done", outcome
    with workspace.scope():
        job = await Job.objects.get(id=outcome["job_id"])
        assert job is not None and job.job_type == "collect" and job.tenant_id == tenant.id
        item = await CollectedItem.objects.filter(source_id=source_id).first()
        assert item is not None and item.run_id == job.id


def test_collect_cmd_has_dry_on_and_writes_dry_run_payload():
    """`--dry-on` кладёт `payload["dry_run"] = True` — иначе репетиция не дошла бы до хендлера.

    AST-проверка без БД: тот же контракт, что в `test_cli_selection_flags.py`,
    продублирован здесь, чтобы file-owner мог гонять этот файл отдельно.
    """
    import ast
    from pathlib import Path

    tree = ast.parse(
        (Path(__file__).resolve().parents[2] / "cli" / "commands" / "collect.py").read_text(encoding="utf-8")
    )
    source = ast.unparse(tree)
    assert "if dry_on:" in source
    assert "payload['dry_run'] = True" in source
    assert "--dry-on" in source


def test_collect_has_no_trace_of_excluded():
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "cli" / "commands" / "collect.py").read_text(encoding="utf-8")
    locations = [
        f"{number}: {line.strip()[:80]}"
        for number, line in enumerate(source.splitlines(), start=1)
        if "--excluded" in line or "excluded_users" in line
    ]
    assert not locations, "collect.py ещё содержит excluded:\n" + "\n".join(locations)
