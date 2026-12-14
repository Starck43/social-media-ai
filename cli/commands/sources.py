"""Actor-scoped source management CLI over the shared agent toolset."""

from __future__ import annotations

import typer
from rich.console import Console

from cli._tenant import run_as_workspace_member

app = typer.Typer(
    name="sources",
    help="Manage workspace content sources: list, search, add, enable, disable, delete",
)
console = Console()

_SCOPE: dict[str, str | None] = {"tenant": None, "user": None}


@app.callback()
def _sources_scope(
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or id"),
    user: int = typer.Option(..., "--user", min=1, help="Active workspace member; the canonical actor"),
) -> None:
    """Source commands run strictly as the declared workspace member."""
    _SCOPE["tenant"], _SCOPE["user"] = tenant, str(user)


def _run(body, *, required_permission: str):
    return run_as_workspace_member(
        _SCOPE["tenant"],
        _SCOPE["user"],
        body,
        required_permission=required_permission,
        console=console,
    )


@app.command("list")
def list_cmd(
    all_sources: bool = typer.Option(False, "--all", help="Include inactive sources"),
    limit: int = typer.Option(20, "--limit", min=1, max=100),
):
    """List workspace sources visible to the member."""
    from app.agent.toolset import sources as tool

    _run(
        lambda: tool.sources_list(only_active=not all_sources, limit=limit),
        required_permission="collection.source.view",
    )


@app.command("search")
def search_cmd(
    query: str = typer.Option(..., "--query", "-q", help="Search string"),
    platform: str = typer.Option("vk", "--platform", help="Platform (vk)"),
    kind: str = typer.Option("group", "--kind", help="group|page|event|user"),
    city: str | None = typer.Option(None, "--city", help="City name to narrow search"),
    limit: int = typer.Option(10, "--limit", min=1, max=50),
):
    """Search communities or people on a social platform."""
    from app.agent.toolset import sources as tool

    _run(
        lambda: tool.sources_search(platform=platform, query=query, kind=kind, city=city, limit=limit),
        required_permission="collection.source.view",
    )


@app.command("add")
def add_cmd(
    platform: str = typer.Option(..., "--platform", help="vk|telegram|max"),
    source_type: str = typer.Option(..., "--source-type", help="user|group|channel|page|public|chat|search"),
    external_id: str = typer.Option(..., "--external-id", help="Platform ID or username"),
    name: str | None = typer.Option(None, "--name", help="Display name"),
    query: str | None = typer.Option(None, "--query", help="Search phrase for source_type=search"),
    mode: str = typer.Option("auto", "--mode", help="auto|api|user"),
):
    """Add a new content source to the workspace."""
    from app.agent.toolset import sources as tool

    _run(
        lambda: tool.source_add(
            platform=platform,
            source_type=source_type,
            external_id=external_id,
            name=name,
            query=query,
            mode=mode,
        ),
        required_permission="collection.source.create",
    )


@app.command("enable")
def enable_cmd(source_id: int = typer.Argument(..., min=1)):
    """Re-enable a previously disabled source."""
    from app.agent.toolset import sources as tool

    _run(lambda: tool.source_enable(source_id), required_permission="collection.source.update")


@app.command("disable")
def disable_cmd(source_id: int = typer.Argument(..., min=1)):
    """Disable collection for a source."""
    from app.agent.toolset import sources as tool

    _run(lambda: tool.source_disable(source_id), required_permission="collection.source.update")


@app.command("delete")
def delete_cmd(
    source_id: int = typer.Argument(..., min=1),
    review: str = typer.Option(
        "", "--review", help="Snapshot from the preceding delete preview (valid for ten minutes)"
    ),
    confirm: bool = typer.Option(False, "--confirm", help="Permanently delete the source and its analytics"),
):
    """Delete an unused workspace source and its analytics. To stop collection, use disable."""
    from app.agent.toolset import sources as tool

    async def action():
        if confirm:
            return await tool.source_delete(source_id, confirmation=review)
        result = await tool.preview_source_delete(source_id)
        if "error" not in result:
            result.update(
                code="confirmation_required",
                error="Проверьте последствия и повторите с --confirm --review TOKEN. Источник и аналитика будут удалены безвозвратно.",
            )
        return result

    # Keep the signed review on a single line even on narrow terminals.
    run_as_workspace_member(
        _SCOPE["tenant"],
        _SCOPE["user"],
        action,
        required_permission="collection.source.delete",
        console=Console(width=4096),
    )
