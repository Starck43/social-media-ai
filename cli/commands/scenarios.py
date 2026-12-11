"""Manage bot scenarios via CLI.

Seeding a default scenario per tenant, listing scenarios, etc.
"""

import typer

app = typer.Typer(name="scenarios", help="Manage bot scenarios")


BASIC_MONITORING_SCOPE = {
    "event_based": True,
    "max_events_per_analysis": 50,
    "sentiment": {
        "categories": ["Позитивный", "Нейтральный", "Негативный"],
        "detect_sarcasm": True,
    },
    "keywords": {
        "entity_types": ["Персоны", "Организации", "Продукты"],
        "max_keywords": 10,
    },
}


def _run(coro):
    """Run an async command as the platform owner (bypass tenant scope)."""
    import asyncio

    from app.core.tenant_context import tenant_scope

    with tenant_scope(bypass=True):
        return asyncio.run(coro)


async def _resolve_tenant_id(value: str) -> int:
    from app.models import Tenant

    if value.isdigit():
        tenant = await Tenant.objects.get(id=int(value))
    else:
        tenant = await Tenant.objects.filter(slug=value).first()
    if tenant is None:
        raise ValueError(f"Workspace {value!r} not found")
    return tenant.id


@app.command("seed-default")
def seed_default(
    tenant: str = typer.Option("owner", "--tenant", help="Workspace slug or id"),
    force: bool = typer.Option(False, "--force", help="Replace existing default scenario"),
):
    """Seed a basic monitoring default scenario for a workspace."""
    from rich import print as rprint

    from app.models import AgentScenario

    async def _seed():
        from app.services.ai.llm_client import resolve_model

        tid = await _resolve_tenant_id(tenant)

        # The CLI runs under `tenant_scope(bypass=True)`, so the manager is not
        # narrowed to one workspace: filter explicitly on the target's id.
        existing = await AgentScenario.objects.filter(tenant_id=tid, is_default=True, is_active=True)
        existing_sc = existing[0] if existing else None

        if existing_sc and not force:
            rprint(f"[yellow]Default scenario already exists: {existing_sc.name} (id={existing_sc.id})[/yellow]")
            rprint("[dim]Use --force to replace it[/dim]")
            return

        if existing_sc:
            await AgentScenario.objects.update_by_id(existing_sc.id, is_default=False)
            rprint(f"[dim]Cleared is_default on existing scenario {existing_sc.id}[/dim]")

        default_model = await resolve_model()
        text_llm_model_id = default_model.id if default_model else None

        new_scenario = await AgentScenario.objects.create(
            tenant_id=tid,
            name="Базовый мониторинг",
            description="Стандартный сценарий: анализ настроений и ключевых слов.",
            content_types=["text"],
            analysis_types=["sentiment", "keywords"],
            scope=BASIC_MONITORING_SCOPE,
            is_active=True,
            is_default=True,
            text_llm_model_id=text_llm_model_id,
        )
        rprint(f"[green]Seeded default scenario: id={new_scenario.id}, name={new_scenario.name!r}[/green]")

    try:
        _run(_seed())
    except Exception as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(1)


@app.command("list")
def list_scenarios(
    tenant: str = typer.Option("owner", "--tenant", help="Workspace slug or id"),
):
    """List agent scenarios for a workspace."""
    from rich import print as rprint
    from rich.table import Table

    from app.services.ai.scenario_builder import ScenarioBuilder

    async def _list():
        tid = await _resolve_tenant_id(tenant)
        scenarios = await AgentScenario.objects.filter(tenant_id=tid)

        table = Table(title=f"Agent scenarios — workspace {tid}")
        for col in ("id", "name", "task_type", "thinking_effort", "is_active", "analysis_types", "media_types"):
            table.add_column(col)
        for s in scenarios:
            table.add_row(
                str(s.id),
                s.name,
                getattr(s, "task_type", "social") or "social",
                getattr(s, "thinking_effort", "medium") or "medium",
                "yes" if s.is_active else "no",
                ",".join(s.analysis_types or []),
                ",".join(ScenarioBuilder.media_types_for(s.content_types or [])),
            )
        rprint(table)

    _run(_list())


@app.command("output-schema")
def output_schema(
    scenario_id: int = typer.Argument(..., help="Scenario id"),
    add_field: list[str] = typer.Option([], "--add-field", help="Extra output field as 'name:type' (repeatable)"),
    require_field: list[str] = typer.Option([], "--require", help="Field name to mark as required (repeatable)"),
    base_prompt_file: str = typer.Option(None, "--base-prompt-file", help="UTF-8 file with the new base prompt"),
    tenant: str = typer.Option("owner", "--tenant", help="Workspace slug or id"),
    apply: bool = typer.Option(False, "--apply", help="Write changes (default: dry-run)"),
):
    """Set an explicit output_schema for a scenario (dry-run unless --apply).

    The stored schema is extended with the requested fields; the derived
    contract of the scenario stays intact. Without --apply nothing is written.
    """
    import difflib
    import json
    from pathlib import Path

    from rich import print as rprint

    from app.services.ai.scenario_output_fields import (
        base_output_schema,
        merge_extra_fields,
        parse_field_spec,
    )

    def _diff(stored: dict, merged: dict) -> str:
        before = json.dumps(stored or {}, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
        after = json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
        lines = list(difflib.unified_diff(before, after, "stored", "new", lineterm=""))
        return "\n".join(lines) or "(no change)"

    try:
        # The field specs and the prompt file are checked before any database
        # access, so a typo never reaches the scenario row.
        extra_fields = {}
        for spec in add_field or []:
            name, prop = parse_field_spec(spec)
            extra_fields[name] = prop

        new_prompt = None
        if base_prompt_file:
            path = Path(base_prompt_file)
            if not path.is_file():
                raise ValueError(f"Prompt file not found: {path}")
            new_prompt = path.read_text(encoding="utf-8").rstrip("\n")
            if not new_prompt.strip():
                raise ValueError(f"Prompt file is empty: {path}")
    except Exception as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(1)

    async def _run_output_schema():
        from app.models import AgentScenario

        tid = await _resolve_tenant_id(tenant)
        scenario = await AgentScenario.objects.filter(tenant_id=tid, id=scenario_id).first()
        if scenario is None:
            raise ValueError(f"Scenario {scenario_id} not found in workspace {tid}")

        stored = scenario.output_schema or {}
        # A stored schema wins over the derived one: re-deriving would drop
        # fields that were added earlier.
        base, origin = base_output_schema(stored, scenario.analysis_types or [], scenario.scope or {})
        merged, warnings = merge_extra_fields(base, extra_fields, list(require_field or []))

        for warning in warnings:
            rprint(f"[yellow]Warning: {warning}[/yellow]")

        rprint(f"[dim]Scenario {scenario_id} (workspace {tid}), base schema: {origin}[/dim]")
        rprint("[bold]output_schema that would be stored:[/bold]")
        rprint(json.dumps(merged, ensure_ascii=False, indent=2))
        rprint("[bold]Diff against the stored schema:[/bold]")
        rprint(_diff(stored, merged))

        if new_prompt is not None:
            rprint("[bold]base_prompt — current:[/bold]")
            rprint(scenario.base_prompt or "<empty>")
            rprint("[bold]base_prompt — new:[/bold]")
            rprint(new_prompt)

        if not apply:
            rprint("[yellow]Dry-run: nothing was written (pass --apply to store)[/yellow]")
            return

        updates = {"output_schema": merged}
        if new_prompt is not None:
            updates["base_prompt"] = new_prompt
        # Per-row ORM write: the persistence guard validates the contract on flush.
        await AgentScenario.objects.update_by_id(scenario_id, **updates)
        saved = await AgentScenario.objects.get(id=scenario_id)
        rprint("[green]Stored output_schema:[/green]")
        rprint(json.dumps(saved.output_schema, ensure_ascii=False, indent=2))
        if new_prompt is not None:
            rprint("[green]Stored base_prompt:[/green]")
            rprint(saved.base_prompt or "<empty>")

    try:
        _run(_run_output_schema())
    except Exception as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(1)


def _split_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


@app.command("show")
def show_scenario(
    scenario_id: int = typer.Argument(..., min=1),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
):
    """Read full fields of one scenario as a workspace member."""
    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    run_as_workspace_member(
        tenant, user, lambda: tool.scenario_get(scenario_id), required_permission="analysis.scenario.view"
    )


@app.command("templates")
def list_templates(
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
):
    """List built-in scenario templates."""
    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    run_as_workspace_member(
        tenant, user, lambda: tool.scenario_templates(), required_permission="analysis.scenario.view"
    )


@app.command("create")
def create_scenario(
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
    name: str = typer.Option(..., "--name", help="Scenario name"),
    task_type: str = typer.Option("social", "--task-type", help="Task type group: social, mail, documents, general"),
    template_key: str | None = typer.Option(None, "--template-key", help="Optional template key"),
    description: str | None = typer.Option(None, "--description"),
    include_media: bool | None = typer.Option(None, "--include-media/--text-only", help="Enable media analysis"),
    thinking_effort: str = typer.Option("medium", "--thinking-effort", help="Reasoning depth: low, medium, high"),
    model_id: int | None = typer.Option(None, "--model-id", help="Single LLM model ID"),
    content_types: str | None = typer.Option(None, "--content-types", help="Comma-separated content types"),
    analysis_types: str | None = typer.Option(None, "--analysis-types", help="Comma-separated analysis types"),
    prompt: str | None = typer.Option(None, "--prompt", help="Base prompt text"),
    json_file: str | None = typer.Option(None, "--json-file", help="Optional JSON file with scope/prompts"),
):
    """Create a new scenario as a workspace member."""
    import json
    from pathlib import Path

    from rich.console import Console

    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    extra: dict = {}
    if json_file:
        try:
            loaded = json.loads(Path(json_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            Console().print_json(json.dumps({"error": "Invalid JSON file", "code": "invalid_arguments"}))
            raise typer.Exit(2) from None
        if not isinstance(loaded, dict):
            Console().print_json(json.dumps({"error": "JSON file must contain an object", "code": "invalid_arguments"}))
            raise typer.Exit(2)
        extra = loaded

    run_as_workspace_member(
        tenant,
        user,
        lambda: tool.scenario_create(
            name=name,
            task_type=extra.get("task_type", task_type),
            template_key=template_key,
            description=description if description is not None else extra.get("description"),
            include_media=include_media if include_media is not None else extra.get("include_media"),
            thinking_effort=extra.get("thinking_effort", thinking_effort),
            llm_model_id=model_id if model_id is not None else extra.get("llm_model_id"),
            content_types=_split_csv(content_types) if content_types is not None else extra.get("content_types"),
            analysis_types=_split_csv(analysis_types) if analysis_types is not None else extra.get("analysis_types"),
            scope=extra.get("scope"),
            base_prompt=prompt if prompt is not None else extra.get("base_prompt"),
            summary_prompt=extra.get("summary_prompt"),
            media_overrides=extra.get("media_overrides"),
        ),
        required_permission="analysis.scenario.create",
    )


@app.command("update")
def update_scenario(
    scenario_id: int = typer.Argument(..., min=1),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
    changes_json: str | None = typer.Option(None, "--changes-json", help="JSON object of changes"),
    name: str | None = typer.Option(None, "--name"),
    task_type: str | None = typer.Option(None, "--task-type"),
    description: str | None = typer.Option(None, "--description"),
    include_media: bool | None = typer.Option(None, "--include-media/--text-only"),
    thinking_effort: str | None = typer.Option(None, "--thinking-effort"),
    model_id: int | None = typer.Option(None, "--model-id"),
    prompt: str | None = typer.Option(None, "--prompt"),
    is_active: bool | None = typer.Option(None, "--active/--inactive"),
):
    """Update a scenario partially as a workspace member."""
    import json

    from rich.console import Console

    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    changes: dict = {}
    if changes_json:
        try:
            parsed = json.loads(changes_json)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            Console().print_json(json.dumps({"error": "changes-json must be an object", "code": "invalid_arguments"}))
            raise typer.Exit(2)
        changes.update(parsed)
    for key, val in (
        ("name", name),
        ("task_type", task_type),
        ("description", description),
        ("include_media", include_media),
        ("thinking_effort", thinking_effort),
        ("llm_model_id", model_id),
        ("base_prompt", prompt),
        ("is_active", is_active),
    ):
        if val is not None:
            changes[key] = val

    run_as_workspace_member(
        tenant, user, lambda: tool.scenario_update(scenario_id, changes), required_permission="analysis.scenario.update"
    )


@app.command("clone")
def clone_scenario(
    source_id: int = typer.Argument(..., min=1),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
    name: str = typer.Option(..., "--name", help="Name for the cloned scenario"),
    changes_json: str | None = typer.Option(None, "--changes-json", help="Optional JSON object of overrides"),
):
    """Clone an existing scenario under a new name."""
    import json

    from rich.console import Console

    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    changes = None
    if changes_json:
        try:
            changes = json.loads(changes_json)
        except ValueError:
            changes = None
        if not isinstance(changes, dict):
            Console().print_json(json.dumps({"error": "changes-json must be an object", "code": "invalid_arguments"}))
            raise typer.Exit(2)

    run_as_workspace_member(
        tenant,
        user,
        lambda: tool.scenario_clone(source_id, name, changes=changes),
        required_permission="analysis.scenario.create",
    )


@app.command("delete")
def delete_scenario(
    scenario_id: int = typer.Argument(..., min=1),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
):
    """Delete a scenario by id."""
    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    run_as_workspace_member(
        tenant, user, lambda: tool.scenario_delete(scenario_id), required_permission="analysis.scenario.delete"
    )


@app.command("suggest-prompt")
def suggest_prompt_cmd(
    description: str = typer.Argument(..., min=1),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
):
    """Generate an analysis prompt from a task description."""
    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    run_as_workspace_member(
        tenant, user, lambda: tool.scenario_suggest_prompt(description), required_permission="analysis.scenario.view"
    )


@app.command("validate-prompt")
def validate_prompt_cmd(
    prompt: str = typer.Argument(..., min=1),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member"),
):
    """Validate template variables inside a scenario prompt."""
    from app.agent.toolset import scenarios as tool
    from cli._tenant import run_as_workspace_member

    run_as_workspace_member(
        tenant, user, lambda: tool.scenario_validate_prompt(prompt), required_permission="analysis.scenario.view"
    )
