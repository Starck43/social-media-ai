"""T100 refusals are the only CLI entry points for retired schedule actions."""

from inspect import unwrap

from cli import main
from cli.commands import tasks

__source_only__ = True


def test_operator_modules_cannot_launch_or_mutate_an_old_schedule_directly():
    writers = {
        "_add_task",
        "_remove_task",
        "_run_task",
        "_make_task_run_command",
        "task_add",
        "task_remove",
        "task_update",
        "task_pause",
    }
    for module in (main, tasks):
        assert writers.isdisjoint(vars(module)), (module.__name__, writers.intersection(vars(module)))


def test_all_retired_names_only_route_to_the_refusal_handler():
    retired = {"add", "remove", "update", "pause", "collect", "digest", "analyze", "prune", "learn", "reflect"}
    assert main.task_app is tasks.task_app
    commands = [command for command in main.task_app.registered_commands if command.name in retired]
    assert len(commands) == len(retired)
    assert {command.name for command in commands} == retired
    assert all(command.hidden and unwrap(command.callback) is tasks._retired_write for command in commands)


def test_collection_writes_stop_before_operator_scope_file_and_network(monkeypatch, tmp_path):
    from pathlib import Path
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from cli.commands import collection

    def unexpected(coro):
        coro.close()
        raise AssertionError("retired command reached operator execution")

    existing = tmp_path / "private.txt"
    existing.write_text("private-sentinel", encoding="utf-8")
    read = Mock(side_effect=AssertionError("retired command read the import file"))
    monkeypatch.setattr(collection, "_run", unexpected)
    monkeypatch.setattr(Path, "read_text", read)
    for args in (
        ["lanes", "71", "--query", "private", "--retire-source", "5"],
        ["import", "71", "--file", str(existing)],
        ["import", "71", "--file", str(tmp_path / "missing.txt")],
        ["import", "71", "--community", "private"],
    ):
        result = CliRunner().invoke(main.app, ["collection", *args, "--tenant", "private", "--apply"])
        assert result.exit_code == tasks.EXIT_TARGET_UNRESOLVED, (result.output, result.exception)
        assert "worktasks" in result.output and "resolve agent 71" in result.output
        assert "private" not in result.output
    read.assert_not_called()
