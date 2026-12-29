"""Canonical work-task CLI (P22-T07).

`worktasks` is the operator transport for the canonical task; it calls the same
agent-toolset handlers as the assistant, which call the same services as
`/api/v2/tasks`. There is no CLI-only rule: rights, versions, admission and
confirmation all come from the service behind the command.
"""

from __future__ import annotations

import json

import typer
from rich.console import Console

from cli._tenant import run_as_workspace_member

app = typer.Typer(
    name="worktasks",
    help=(
        "Canonical work tasks: list, show, create, edit, participant, queries, draft, plan, preview, publish, "
        "run, cancel-run, pause, close, reopen, schedule, delete, task-results, delete-results, decide"
    ),
)
console = Console()

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


_SCOPE: dict[str, str | None] = {"tenant": None, "user": None}


@app.callback()
def _worktasks_scope(
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member; the canonical actor"),
) -> None:
    """Canonical task commands run as one explicit workspace member, never as a bypass."""
    _SCOPE["tenant"], _SCOPE["user"] = tenant, str(user)


def _run(body):
    """One CLI body as the declared actor inside the declared workspace."""
    return run_as_workspace_member(_SCOPE["tenant"], _SCOPE["user"], body, console=console)


def _request_key(value: str | None) -> str:
    import uuid

    key = (value or "").strip() or uuid.uuid4().hex
    if not 1 <= len(key) <= 128:
        console.print_json(json.dumps({"error": "Request key must be 1-128 characters", "code": "invalid_arguments"}))
        raise typer.Exit(EXIT_USAGE)
    return key


@app.command("list")
def list_cmd(
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    before_id: int | None = typer.Option(None, "--before-id", min=1),
    view: str | None = typer.Option(None, "--view", help="mine|team"),
):
    """List canonical tasks visible to the caller."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_list(limit=limit, before_id=before_id, view=view))


@app.command("sources")
def sources_cmd(task_kind: str = typer.Option(..., "--task-kind", help="Kind of work; not a provider ID")):
    """List compatible bindings for a canonical task, without publishing it."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_sources(task_kind))


@app.command("show")
def show_cmd(task_id: int = typer.Argument(..., min=1)):
    """Read one task by canonical id."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_get(task_id))


@app.command("create")
def create_cmd(
    title: str = typer.Option(..., "--title", "-t", help="Task title"),
    description: str = typer.Option("", "--description", "-d"),
    visibility: str = typer.Option("private", "--visibility", help="private|shared|workspace"),
    priority: str = typer.Option("medium", "--priority"),
    due_date: str | None = typer.Option(None, "--due-date"),
    due_at: str | None = typer.Option(None, "--due-at", help="ISO 8601 with offset"),
    timezone: str = typer.Option("UTC", "--timezone"),
    recurrence: str | None = typer.Option(None, "--recurrence"),
):
    """Create one canonical task."""
    from app.agent.toolset import work_tasks as tool

    payload = {
        "title": title,
        "description": description,
        "visibility": visibility,
        "priority": priority,
        "timezone": timezone,
    }
    for key, value in (("due_date", due_date), ("due_at", due_at), ("recurrence", recurrence)):
        if value is not None:
            payload[key] = value
    _run(lambda: tool.work_task_create(payload))


@app.command("edit")
def edit_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
    scope: str = typer.Option("occurrence", "--scope", help="occurrence|series"),
    title: str | None = typer.Option(None, "--title"),
    description: str | None = typer.Option(None, "--description"),
    priority: str | None = typer.Option(None, "--priority"),
    status: str | None = typer.Option(None, "--status"),
    visibility: str | None = typer.Option(None, "--visibility", help="private|shared|workspace"),
    category: str | None = typer.Option(None, "--category"),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags"),
    assignee_id: int | None = typer.Option(None, "--assignee-id", min=1),
    contact_id: int | None = typer.Option(None, "--contact-id", min=1),
    parent_id: int | None = typer.Option(None, "--parent-id", min=1),
    due_date: str | None = typer.Option(None, "--due-date"),
    due_at: str | None = typer.Option(None, "--due-at", help="ISO 8601 with offset"),
    timezone: str | None = typer.Option(None, "--timezone"),
    recurrence: str | None = typer.Option(None, "--recurrence"),
):
    """Edit a task; a stale version is refused instead of overwritten."""
    from app.agent.toolset import work_tasks as tool

    changes: dict[str, object] = {"expected_version": expected_version, "scope": scope}
    for key, value in (
        ("title", title),
        ("description", description),
        ("priority", priority),
        ("status", status),
        ("visibility", visibility),
        ("category", category),
        ("assignee_id", assignee_id),
        ("contact_id", contact_id),
        ("parent_id", parent_id),
        ("due_date", due_date),
        ("due_at", due_at),
        ("timezone", timezone),
        ("recurrence", recurrence),
    ):
        if value is not None:
            changes[key] = value
    if tags is not None:
        changes["tags"] = [part.strip() for part in tags.split(",") if part.strip()]
    _run(lambda: tool.work_task_edit(task_id, changes))


def _review_change(name: str, args: dict) -> None:
    from app.agent.runtime import _human_confirmation
    from app.agent.tool_contracts import ToolInputError
    from app.agent.tools import TOOL_REGISTRY

    spec = TOOL_REGISTRY[name]
    try:
        checked = spec.contract.arguments(args, spec.budget)
    except ToolInputError:
        raise typer.BadParameter("Invalid work task request") from None
    typer.confirm(_human_confirmation(name, checked), default=False, abort=True, err=True)
    run_as_workspace_member(
        _SCOPE["tenant"],
        _SCOPE["user"],
        lambda: spec.handler(**checked),
        required_permission=spec.required_permission,
        console=console,
    )


@app.command("participant")
def participant_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
    user_id: int = typer.Option(..., "--user-id", min=1, help="Affected workspace member"),
    role: str = typer.Option(..., "--role", help="collaborator|watcher"),
    enabled: bool = typer.Option(..., "--enable/--disable"),
    can_run: bool = typer.Option(False, "--can-run"),
    can_edit_queries: bool = typer.Option(False, "--can-edit-queries"),
):
    """Review a role replacement or removal. Omitted rights are off."""
    _review_change(
        "work_task_set_participant",
        dict(
            task_id=task_id,
            expected_version=expected_version,
            user_id=user_id,
            role=role,
            enabled=enabled,
            can_run=can_run,
            can_edit_queries=can_edit_queries,
        ),
    )


@app.command("queries")
def queries_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
    step: str = typer.Option(..., "--step", help="Existing search step"),
    queries: list[str] = typer.Option(..., "--query", help="Repeat for each replacement query"),
):
    """Review replacement queries. Saving pauses the existing schedule."""
    _review_change(
        "work_task_update_queries",
        dict(task_id=task_id, expected_version=expected_version, step=step, queries=queries),
    )


@app.command("plan")
def plan_cmd(
    task_id: int = typer.Argument(..., min=1),
    revision: int | None = typer.Option(None, "--revision", min=1, help="Plan revision (default: latest)"),
):
    """Read the published execution plan without exposing encrypted blobs or secrets."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_plan_get(task_id, revision=revision))


@app.command("revisions")
def revisions_cmd(
    task_id: int = typer.Argument(..., min=1),
    limit: int = typer.Option(20, "--limit", min=1, max=50),
):
    """Read plan revision summaries and scenario drift."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_revisions(task_id, limit=limit))


@app.command("sync-scenario")
def sync_scenario_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
):
    """Publish the current scenario in place of the reviewed task methodology."""
    from app.agent.toolset import work_tasks as tool
    from app.services.task_execution_plans import execution_plan_service

    # Use the service's scenario origin. The chat handler records an agent edit.
    _run(lambda: tool._call(execution_plan_service.sync_task_scenario(task_id, expected_version=expected_version)))


def _check_template_choice(scenario_id: int | None, collection_only: bool) -> None:
    if (scenario_id is not None) == collection_only:
        raise typer.BadParameter("Choose --scenario-id or --collection-only")


@app.command("instruction-template-preview")
def instruction_template_preview_cmd(
    task_id: int = typer.Argument(..., min=1),
    scenario_id: int | None = typer.Option(None, "--scenario-id", min=1),
    collection_only: bool = typer.Option(False, "--collection-only"),
):
    """Preview the instructions before switching templates."""
    from app.agent.toolset import work_tasks as tool

    _check_template_choice(scenario_id, collection_only)
    _run(lambda: tool.work_task_instruction_template_preview(task_id, scenario_id))


@app.command("instruction-template-apply")
def instruction_template_apply_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
    scenario_id: int | None = typer.Option(None, "--scenario-id", min=1),
    collection_only: bool = typer.Option(False, "--collection-only"),
    expected_template_signature: str | None = typer.Option(None, "--template-signature"),
):
    """Save the reviewed template as a new task revision."""
    from app.agent.toolset import work_tasks as tool

    _check_template_choice(scenario_id, collection_only)
    if bool(expected_template_signature) == collection_only:
        raise typer.BadParameter("Pass the preview's --template-signature with --scenario-id")
    _run(
        lambda: tool.work_task_instruction_template_apply(
            task_id, scenario_id, expected_version, expected_template_signature
        )
    )


@app.command("rollback-revision")
def rollback_revision_cmd(
    task_id: int = typer.Argument(..., min=1),
    target_revision: int = typer.Option(..., "--target-revision", min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
):
    """Append a new revision from an earlier plan, keeping all existing revisions."""
    from app.agent.toolset import work_tasks as tool
    from app.services.task_execution_plans import execution_plan_service

    _run(
        lambda: tool._call(
            execution_plan_service.rollback_revision(task_id, target_revision, expected_version=expected_version)
        )
    )


@app.command("task-results")
def task_results_cmd(
    task_id: int = typer.Argument(..., min=1),
    run_id: int | None = typer.Option(None, "--run-id", min=1, help="Filter by a specific run"),
    limit: int = typer.Option(20, "--limit", min=1, max=50),
    include_posts: bool = typer.Option(True, "--posts/--no-posts", help="Include collected posts"),
):
    """Read conclusions, post evidence, collected posts, and digests for a task."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_read_results(task_id, run_id=run_id, limit=limit, include_posts=include_posts))


@app.command("pause")
def pause_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
    comment: str = typer.Option(..., "--comment", help="Required reason for pausing the task"),
    pause_schedule: bool = typer.Option(True, "--pause-schedule/--keep-schedule"),
):
    """Pause an open task with a comment and optionally disable its schedule."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_pause(task_id, expected_version, comment, pause_schedule=pause_schedule))


@app.command("cancel-run")
def cancel_run_cmd(
    task_id: int = typer.Argument(..., min=1),
    run_id: int = typer.Argument(..., min=1),
):
    """Cancel an active task run."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_cancel_run(task_id, run_id))


@app.command("delete-results")
def delete_results_cmd(
    task_id: int = typer.Argument(..., min=1),
    kind: str = typer.Option(..., "--kind", help="analysis|collected|all"),
    item_id: int | None = typer.Option(None, "--item-id", min=1, help="Single analysis or collected item id"),
):
    """Delete task-owned results while preserving shared workspace data."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_delete_results(task_id, kind, item_id=item_id))


@app.command("draft")
def draft_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
    fields_json: str = typer.Option(..., "--fields", help="JSON object of unfinished editor fields"),
):
    """Save unfinished task-editor fields for the same task; never publishes or runs."""
    from app.agent.toolset import work_tasks as tool

    try:
        fields = json.loads(fields_json)
    except ValueError:
        fields = None
    if not isinstance(fields, dict):
        console.print_json(
            json.dumps({"error": "Fields must be a JSON object", "code": "invalid_arguments"}, ensure_ascii=False)
        )
        raise typer.Exit(EXIT_USAGE) from None
    _run(lambda: tool.work_task_editor_draft(task_id, expected_version, fields))


@app.command("preview")
def preview_cmd(
    task_id: int = typer.Argument(..., min=1),
    plan_file: str = typer.Option(..., "--plan", help="Path to a JSON execution plan"),
):
    """Validate a plan without publishing or running it."""
    from pathlib import Path

    from app.agent.toolset import work_tasks as tool

    try:
        plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        console.print_json(json.dumps({"error": "Plan must be a readable JSON object", "code": "invalid_arguments"}))
        raise typer.Exit(EXIT_USAGE) from None
    _run(lambda: tool.work_task_preview(task_id, plan))


@app.command("publish")
def publish_cmd(
    task_id: int = typer.Argument(..., min=1),
    plan_file: str = typer.Option(..., "--plan", help="Path to a JSON execution plan"),
    expected_version: int = typer.Option(..., "--version", min=1),
    launch_request_key: str | None = typer.Option(
        None, "--launch-request-key", help="Save and immediately launch with this stable key"
    ),
):
    """Publish a plan version, optionally saving and launching it in one step."""
    from pathlib import Path

    from app.agent.toolset import work_tasks as tool

    try:
        plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        console.print_json(json.dumps({"error": "Plan must be readable JSON", "code": "invalid_arguments"}))
        raise typer.Exit(EXIT_USAGE) from None
    if launch_request_key is None:
        _run(lambda: tool.work_task_publish(task_id, expected_version, plan))
    else:
        _run(lambda: tool.work_task_publish(task_id, expected_version, plan, launch_request_key=launch_request_key))


@app.command("complete")
def complete_cmd(
    task_id: int = typer.Argument(..., min=1),
    expected_version: int = typer.Option(..., "--version", min=1),
):
    """Complete work on a task with its expected version."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_complete(task_id, expected_version))


@app.command("close")
def close_cmd(
    task_id: int = typer.Argument(..., min=1),
    confirm: str | None = typer.Option(None, "--confirm", help="Token from the preview"),
):
    """Preview the effects of closing the task version, or confirm with its token."""
    from app.agent.toolset import work_tasks as tool

    if confirm is None:
        _run(lambda: tool.work_task_close_preview(task_id))
        return
    _run(lambda: tool.work_task_close(task_id, confirm))


@app.command("reopen")
def reopen_cmd(
    task_id: int = typer.Argument(..., min=1),
    reactivate_schedule: bool = typer.Option(
        False, "--reactivate-schedule", help="Re-arm a paused schedule as part of the reopening"
    ),
    confirm: str | None = typer.Option(None, "--confirm", help="Token from the preview"),
):
    """Preview reopening this closed task, or confirm with its token."""
    from app.agent.toolset import work_tasks as tool

    if confirm is None:
        _run(lambda: tool.work_task_reopen_preview(task_id, reactivate_schedule))
        return
    _run(lambda: tool.work_task_reopen(task_id, confirm, reactivate_schedule))


@app.command("schedule")
def schedule_cmd(
    task_id: int = typer.Argument(..., min=1),
    revision: int = typer.Option(..., "--revision", min=1, help="Published plan revision"),
    enabled: bool = typer.Option(..., "--on/--off", help="Arm or pause the schedule"),
    expected_version: int = typer.Option(..., "--version", min=1),
):
    """Pause or arm the published schedule; a manual run stays a separate command."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_schedule(task_id, enabled, revision, expected_version))


@app.command("delete")
def delete_cmd(
    task_id: int = typer.Argument(..., min=1),
    scope: str = typer.Option("occurrence", "--scope", help="occurrence|series"),
    confirm: str | None = typer.Option(None, "--confirm", help="Signed token from the preview"),
):
    """Preview a deletion, or confirm it with the token the preview returned."""
    from app.agent.toolset import work_tasks as tool

    if confirm is None:
        _run(lambda: tool.work_task_delete_preview(task_id, scope))
        return
    _run(lambda: tool.work_task_delete(task_id, scope, confirm))


@app.command("run")
def run_cmd(
    task_id: int = typer.Argument(..., min=1),
    request_key: str | None = typer.Option(None, "--request-key", help="Stable key; a repeat returns the same receipt"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=1, help="Reviewed plan revision"),
):
    """Run the reviewed revision manually, defaulting to the current plan."""
    from app.agent.toolset import work_tasks as tool

    key = _request_key(request_key)
    _run(lambda: tool.work_task_run(task_id, key, expected_revision=expected_revision))


@app.command("runs")
def runs_cmd(
    task_id: int = typer.Argument(..., min=1),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    before_id: int | None = typer.Option(None, "--before-id", min=1),
):
    """Show run receipts, newest first."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_runs(task_id, limit=limit, before_id=before_id))


@app.command("results")
def results_cmd(run_id: int = typer.Argument(..., min=1)):
    """Read permitted run artifacts and source coverage."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_results(run_id))


@app.command("actions")
def actions_cmd(task_id: int = typer.Argument(..., min=1)):
    """Show available actions and pending decisions."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_actions(task_id))


@app.command("decide")
def decide_cmd(
    task_id: int = typer.Argument(..., min=1),
    reference: str = typer.Option(..., "--reference", help="local:<id>, command:<id>, document:<id>"),
    outcome: str = typer.Option("accepted", "--outcome", help="accepted|rejected"),
    preview: bool = typer.Option(False, "--preview", help="Only prepare; prints the signed confirmation token"),
    confirm: str | None = typer.Option(None, "--confirm", help="Token from the preview"),
    reason: str = typer.Option("", "--reason"),
):
    """Preview a decision, then close it with the returned token."""
    from app.agent.toolset import work_tasks as tool

    if confirm is None:
        if not preview:
            console.print_json(
                json.dumps({"error": "Pass --preview to prepare or --confirm to decide", "code": "invalid_arguments"})
            )
            raise typer.Exit(EXIT_USAGE)
        _run(lambda: tool.work_task_decision_preview(task_id, reference, outcome))
        return
    _run(lambda: tool.work_task_decide(task_id, confirm, reason))


@app.command("resolve")
def resolve_cmd(
    namespace: str = typer.Argument(..., min=1),
    legacy_id: int = typer.Argument(..., min=1),
):
    """Resolve an opaque legacy reference to its canonical task."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_resolve_legacy(namespace, legacy_id))


@app.command("run-window")
def run_window_cmd(
    hours: int = typer.Option(24, "--hours", min=1, max=168),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    before_at: str | None = typer.Option(None, "--before-at"),
    before_id: int | None = typer.Option(None, "--before-id", min=1),
):
    """List authorized task run results over a rolling window."""
    from app.agent.toolset import work_tasks as tool

    _run(lambda: tool.work_task_run_window(hours=hours, limit=limit, before_at=before_at, before_id=before_id))
