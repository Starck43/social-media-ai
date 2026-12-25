"""Operator-only task history, previews, confirmed delivery and legacy refusals.

The root CLI mounts this Typer group as ``task``. Workspace scope and execution
contracts are shared with the existing task use cases; this module owns only the
operator transport.
"""

from __future__ import annotations

from contextlib import closing
from enum import Enum
from functools import wraps

import typer

from .task_output import emit_task_json, is_json_output, set_task_output_format

EXIT_OK = 0
EXIT_COMMAND_FAILED = 1
EXIT_USAGE = 2
EXIT_TARGET_UNRESOLVED = 3
EXIT_OPERATOR_REQUIRED = 4


class TaskOutputFormat(str, Enum):
    HUMAN = "human"
    JSON = "json"


def _json_command(command: str):
    """Wrap a task command in the stable JSON/exit-code contract."""

    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            if not is_json_output():
                return function(*args, **kwargs)
            try:
                result = function(*args, **kwargs)
            except typer.Exit as error:
                try:
                    exit_code = int(error.exit_code)
                except (TypeError, ValueError):
                    exit_code = EXIT_COMMAND_FAILED
                emit_task_json(command, exit_code)
                raise
            except Exception:
                emit_task_json(command, EXIT_COMMAND_FAILED)
                raise typer.Exit(EXIT_COMMAND_FAILED) from None
            safe_result = result
            if command in {"task collect", "task digest", "task analyze", "task prune", "task learn", "task reflect"}:
                status = result.get("status") if isinstance(result, dict) else None
                allowed_statuses = {
                    "done",
                    "failed",
                    "partial",
                    "partial_success",
                    "requires_review",
                    "not_claimed",
                    "unknown",
                }
                safe_result = {"status": status if status in allowed_statuses else "unknown"}
            emit_task_json(command, EXIT_OK, safe_result)
            return result

        return wrapped

    return decorate


def _run_platform(coro):
    """Run an async command with the tenant guard switched off (developer mode).

    The CLI is a developer tool, not a user surface: it reads and mutates every
    workspace, so the guard is bypassed and a create without an explicit tenant
    lands in the bootstrap workspace. End users never reach this path — API and
    web requests are pinned to their own workspace by `ApiScopeMiddleware` and
    `TenantUIMiddleware`. Commands that must write into a specific workspace take
    `--tenant` and switch the scope on for that block.
    """
    import asyncio

    from app.core.permissions import operator_permission_scope
    from app.core.tenant_context import tenant_scope

    with tenant_scope(bypass=True), operator_permission_scope():
        return asyncio.run(coro)


class OperatorIdentityRequired(PermissionError):
    """The task operator surface needs a fresh authenticated platform admin."""


def _require_operator_context() -> None:
    """Fail closed unless the caller supplied an authenticated operator context."""
    from app.core.permissions import get_current_user

    actor = get_current_user()
    if (
        actor is None
        or type(getattr(actor, "id", None)) is not int
        or actor.id <= 0
        or not getattr(actor, "is_active", False)
        or not getattr(actor, "is_platform_admin", False)
    ):
        raise OperatorIdentityRequired


def _run_task_platform(coro):
    """Revalidate the ambient operator and bind the fresh actor for audit."""
    import asyncio

    from app.core.permissions import get_current_user, operator_permission_scope, permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import User
    from app.services.planner.legacy_migration import LegacyExecutionTransferred

    async def _authenticated():
        actor = get_current_user()
        actor_id = getattr(actor, "id", None)
        if type(actor_id) is not int or actor_id <= 0:
            raise OperatorIdentityRequired
        fresh_actor = await User.objects.prefetch_related("role").get(id=actor_id, is_active=True)
        if fresh_actor is None or not fresh_actor.is_platform_admin:
            raise OperatorIdentityRequired
        with permission_scope(fresh_actor), operator_permission_scope():
            return await coro

    try:
        # A failed operator check leaves the command coroutine unstarted.
        with closing(coro), tenant_scope(bypass=True), operator_permission_scope():
            return asyncio.run(_authenticated())
    except LegacyExecutionTransferred as error:
        from .task_output import task_print

        task_print("[yellow]Schedule transferred. Review the task as a workspace member.[/yellow]")
        task_print(f"worktasks --tenant <workspace> --user <member> resolve agent {error.schedule_id}")
        raise typer.Exit(EXIT_TARGET_UNRESOLVED) from None
    except OperatorIdentityRequired:
        from .task_output import task_print as rprint

        rprint("[red]An authenticated active platform admin context is required.[/red]")
        raise typer.Exit(EXIT_OPERATOR_REQUIRED) from None


task_app = typer.Typer(help="Operator task history and previews. Use worktasks for card changes and launches.")


@task_app.callback()
def _task_operator_boundary(
    output: TaskOutputFormat = typer.Option(
        TaskOutputFormat.HUMAN,
        "--output",
        help="Output format",
    ),
    operator_user: int | None = typer.Option(
        None,
        "--operator-user",
        min=1,
        help="Active platform admin user ID to bind as operator context",
    ),
) -> None:
    """Label and gate the group before any task subcommand can execute."""
    output_format = output.value if isinstance(output, TaskOutputFormat) else output
    if output_format not in {"human", "json"}:
        from .task_output import task_print

        task_print("[red]--output must be human or json[/red]")
        raise typer.Exit(EXIT_USAGE)
    set_task_output_format(output_format)
    explicit_operator = isinstance(operator_user, int) and not isinstance(operator_user, bool)
    if explicit_operator:
        import asyncio

        from app.core.database import async_engine
        from app.core.permissions import set_current_user
        from app.core.tenant_context import tenant_scope
        from app.models import User

        async def _load_operator():
            try:
                with tenant_scope(bypass=True):
                    return await User.objects.prefetch_related("role").get(id=operator_user, is_active=True)
            finally:
                await async_engine.dispose()

        actor = asyncio.run(_load_operator())
    try:
        if explicit_operator:
            # An invalid explicit choice must not inherit the host operator.
            if actor is None or not actor.is_platform_admin:
                raise OperatorIdentityRequired
            set_current_user(actor)
        _require_operator_context()
    except OperatorIdentityRequired:
        if is_json_output():
            emit_task_json("task", EXIT_OPERATOR_REQUIRED)
        else:
            from .task_output import task_print

            task_print("[red]An authenticated active platform admin context is required.[/red]")
        raise typer.Exit(EXIT_OPERATOR_REQUIRED) from None
    except Exception:
        if is_json_output():
            emit_task_json("task", EXIT_COMMAND_FAILED)
            raise typer.Exit(EXIT_COMMAND_FAILED) from None
        raise


async def _require_explicit_tenant(tenant: str | None) -> int:
    """Resolve a concrete workspace; mutations never use bypass/bootstrap scope."""
    from .._tenant import resolve_tenant_id

    if not isinstance(tenant, str) or not tenant.strip():
        from .task_output import task_print as rprint

        rprint("[red]Specify --tenant to target exactly one workspace.[/red]")
        raise typer.Exit(EXIT_USAGE)
    try:
        tenant_id = await resolve_tenant_id(tenant)
    except ValueError:
        from .task_output import task_print as rprint

        rprint("[red]Workspace not found.[/red]")
        raise typer.Exit(EXIT_TARGET_UNRESOLVED) from None
    if tenant_id is None:
        from .task_output import task_print as rprint

        rprint("[red]Specify --tenant to target exactly one workspace.[/red]")
        raise typer.Exit(EXIT_USAGE)
    return tenant_id


@task_app.command("vk-connections")
@_json_command("task vk-connections")
def task_vk_connections_cmd(
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or ID"),
    user: int = typer.Option(..., "--user", help="Active workspace member; only their own connections"),
):
    """Read connection metadata and capabilities without resolving tokens."""
    import json

    from .task_output import task_print as rprint

    async def _catalog():
        from app.core.permissions import permission_scope
        from app.core.tenant_context import tenant_scope
        from app.models import User
        from app.services.social.vk_connections import connection_catalog

        tenant_id = await _require_explicit_tenant(tenant)
        actor = await User.objects.get(id=user, is_active=True)
        if actor is None:
            raise PermissionError("vk_access_actor_required")
        with tenant_scope(tenant_id), permission_scope(actor):
            return await connection_catalog(tenant_id=tenant_id, actor_id=user)

    try:
        catalog = _run_task_platform(_catalog())
    except PermissionError:
        rprint("[red]VK connection access denied[/red]")
        raise typer.Exit(1) from None
    rprint(json.dumps(catalog, ensure_ascii=False, indent=2))
    return catalog


@task_app.command("vk-search-categories")
@_json_command("task vk-search-categories")
def task_vk_search_categories_cmd():
    """List declared VK search-result categories and their evidence status."""
    import json

    from app.services.collection.search_categories import category_catalog

    from .task_output import task_print as rprint

    catalog = {"categories": category_catalog(), "gate": "docs/audit/q/q-5.md"}
    rprint(json.dumps(catalog, ensure_ascii=False, indent=2))
    return catalog


@task_app.command("plan")
@_json_command("task plan")
def task_plan_cmd(
    plan_json: str = typer.Argument(..., help="Canonical social task plan as JSON"),
    job_type: str = typer.Option("analyze", "--job-type", help="collect or analyze"),
    tenant: str = typer.Option(None, "--tenant", help="Workspace slug or ID for a live entitlement preview"),
    user: int | None = typer.Option(None, "--user", help="Active member for a read-only VK connection preview"),
):
    """Preview a plan; --tenant adds a read-only workspace entitlement decision."""
    import json as _json

    from app.services.task_plans import apply_task_plan

    from .task_output import task_print as rprint

    try:
        if len(plan_json) > 65_536:
            raise ValueError("Task plan JSON exceeds 64 KiB")
        raw = _json.loads(plan_json)
        if not isinstance(raw, dict):
            raise ValueError("Task plan must be a JSON object")
        payload = apply_task_plan({}, raw, job_type=job_type)
    except (TypeError, ValueError) as error:
        rprint(f"[red]Invalid task plan: {error}[/red]")
        raise typer.Exit(1) from None
    entitlement_preview = {"allowed": None, "reason": "workspace_required", "checked": False}
    vk_access_preview = {
        "checked": False,
        "reason": "workspace_required",
        "selection": payload["task_plan"].get("vk_access"),
    }
    if tenant:
        from app.core.tenant_context import tenant_scope
        from app.services.collection.entitlement_policy import preview_entitlements

        async def _preview():
            tenant_id = await _require_explicit_tenant(tenant)
            with tenant_scope(tenant_id):
                from app.services.social.vk_task_access import preview_vk_access

                entitlements = await preview_entitlements(payload)
                if user is None:
                    return entitlements, await preview_vk_access(payload["task_plan"])
                from app.core.permissions import permission_scope
                from app.models import User

                actor = await User.objects.get(id=user, is_active=True)
                if actor is None:
                    raise ValueError("vk_access_actor_required")
                with permission_scope(actor):
                    return entitlements, await preview_vk_access(payload["task_plan"])

        entitlement_preview, vk_access_preview = _run_task_platform(_preview())
    result = {
        "task_plan": payload["task_plan"],
        "entitlements": entitlement_preview,
        "vk_access": vk_access_preview,
    }
    rprint(_json.dumps(result, ensure_ascii=False, indent=2))
    rprint("[dim]Preview only. Access, payer eligibility and platform coverage are checked at execution.[/dim]")
    return result


@task_app.command("entitlements")
@_json_command("task entitlements")
def task_entitlements_cmd(
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or ID"),
):
    """Inspect current product grants and availability; consume no usage."""
    import json as _json

    from app.core.tenant_context import tenant_scope
    from app.models.managers.entitlement_manager import EntitlementManager

    from .task_output import task_print as rprint

    async def _inspect():
        tenant_id = await _require_explicit_tenant(tenant)
        with tenant_scope(tenant_id):
            return await EntitlementManager().inspect()

    result = _run_task_platform(_inspect())
    rprint(_json.dumps(result, ensure_ascii=False, indent=2))
    return result


@task_app.command("list")
@_json_command("task list")
def task_list():
    """List all tasks."""

    from rich.table import Table

    from app.core.database import async_session_maker
    from app.models import AgentTask, Tenant
    from app.tasks.schedule_storage import legacy_schedules_available

    from .task_output import task_print as rprint

    async def _run():
        rows = []
        async with async_session_maker() as db:
            if await legacy_schedules_available(db):
                rows = await (
                    AgentTask.objects.filter(session=db)
                    .outerjoin(Tenant, Tenant.id == AgentTask.tenant_id)
                    .values(
                        AgentTask.id,
                        Tenant.slug,
                        AgentTask.name,
                        AgentTask.cron_expr,
                        AgentTask.job_type,
                        AgentTask.is_active,
                        AgentTask.next_run_at,
                        AgentTask.last_status,
                    )
                    .order_by(AgentTask.id)
                    .rows()
                )
        table = Table(title="AgentTasks (all workspaces)")
        json_rows = []
        for col in ("id", "workspace", "name", "cron", "job", "active", "next_run_at", "last_status"):
            table.add_column(col)
        for s in rows:
            status = s.last_status if s.last_status in {"ok", "failed", "skipped", "queued"} else None
            next_run_at = s.next_run_at.isoformat() if s.next_run_at else None
            json_rows.append(
                {
                    "id": s.id,
                    "workspace": s.slug or "?",
                    "name": s.name,
                    "cron": s.cron_expr,
                    "job": s.job_type,
                    "active": s.is_active,
                    "next_run_at": next_run_at,
                    "last_status": status,
                }
            )
            table.add_row(
                str(s.id),
                s.slug or "?",
                s.name,
                s.cron_expr,
                s.job_type,
                "yes" if s.is_active else "no",
                s.next_run_at.strftime("%Y-%m-%d %H:%M") if s.next_run_at else "—",
                s.last_status or "—",
            )
        rprint(table)
        return json_rows

    return _run_task_platform(_run())


@task_app.command("result")
@_json_command("task result")
def task_result_cmd(
    task_id: int = typer.Argument(..., help="AgentTask ID"),
    job_id: int = typer.Option(None, "--job-id", help="Read one retained run instead of the latest run"),
    limit: int = typer.Option(5, min=1, max=10, help="Maximum permitted analysis summaries"),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or ID"),
):
    """Read bounded task status and permitted analysis summaries."""
    from rich.table import Table

    from app.core.tenant_context import tenant_scope
    from app.services.task_results import task_result

    from .task_output import task_print as rprint

    async def _run():
        tenant_id = await _require_explicit_tenant(tenant)
        with tenant_scope(tenant_id):
            result = await task_result(task_id, job_id=job_id, limit=limit)
        if result is None:
            rprint("[yellow]Task or run not found[/yellow]")
            raise typer.Exit(EXIT_TARGET_UNRESOLVED)
        rprint(
            f"Task {result['task_id']} · status={result['status'] or 'unknown'} · "
            f"job={result['job_id'] or '—'} ({result['job_status']}) · coverage={result['coverage']}"
        )
        if result["counts"]:
            rprint("Counts: " + ", ".join(f"{key}={value}" for key, value in result["counts"].items()))
        if result["analyses"]:
            table = Table(title="Recent analyses")
            table.add_column("ID")
            table.add_column("Title")
            table.add_column("Summary")
            table.add_column("Evidence")
            table.add_column("URL")
            for analysis in result["analyses"]:
                ev_list = analysis.get("post_evidence") or []
                media_cnt = sum(len(item.get("media_urls") or []) for item in ev_list)
                ev_info = f"{len(ev_list)} posts / {media_cnt} media" if ev_list else "—"
                table.add_row(
                    str(analysis["id"]),
                    analysis["title"],
                    analysis["summary"] or "—",
                    ev_info,
                    analysis["url"],
                )
            rprint(table)
        else:
            rprint("No analysis summaries are available to this operator.")
        return result

    return _run_task_platform(_run())


def _retired_write(
    ctx: typer.Context, tenant: str = typer.Option(..., "--tenant"), name: str | None = typer.Argument(None)
):
    """Reject obsolete commands without interpreting their payload as a member intent."""
    from app.core.tenant_context import tenant_scope
    from app.models import AgentTask

    from .task_output import task_print

    command = ctx.info_name

    async def resolve():
        tenant_id = await _require_explicit_tenant(tenant)
        if command in {"pause", "remove", "update"} and name:
            from app.core.database import async_session_maker
            from app.tasks.schedule_storage import legacy_schedules_available

            with tenant_scope(tenant_id):
                async with async_session_maker() as db:
                    if await legacy_schedules_available(db):
                        return (
                            await AgentTask.objects.filter(session=db, name=name, tenant_id=tenant_id)
                            .values(AgentTask.id)
                            .scalar()
                        )
        return None

    schedule_id = _run_task_platform(resolve())
    task_print("Legacy writes are retired. Use worktasks as a workspace member.")
    if schedule_id is not None:
        task_print(f"worktasks --tenant <workspace> --user <member> resolve agent {schedule_id}")
    raise typer.Exit(EXIT_TARGET_UNRESOLVED)


for _jt in ("add", "remove", "pause", "update", "collect", "digest", "analyze", "prune", "learn", "reflect"):
    task_app.command(
        name=_jt, hidden=True, context_settings={"allow_extra_args": True, "ignore_unknown_options": True}
    )(_json_command(f"task {_jt}")(_retired_write))


@task_app.command("digest-send")
@_json_command("task digest-send")
def task_digest_send_cmd(
    task_id: int = typer.Argument(..., help="Composed AgentTask ID"),
    job_id: int = typer.Option(..., "--job-id", help="Retained run containing the generated report"),
    tenant: str = typer.Option(..., "--tenant", help="Workspace slug or ID"),
    confirm: bool = typer.Option(False, "--confirm", help="Explicitly confirm delivery of this frozen report"),
):
    """Send an existing report with per-part receipts; never regenerate it."""
    if confirm is not True:
        raise typer.Exit(EXIT_USAGE)
    from app.core.tenant_context import tenant_scope
    from app.services.task_digest_delivery import send_task_digest

    from .task_output import task_print as rprint

    async def _run():
        tenant_id = await _require_explicit_tenant(tenant)
        with tenant_scope(tenant_id):
            result = await send_task_digest(task_id, job_id)
        rprint(f"Report delivery: {result['status']} ({result['sent_parts']}/{result['total_parts']} parts)")
        return result

    return _run_task_platform(_run())
