"""Resolve a workspace for a CLI command.

The CLI runs with the tenant guard switched off (developer mode — see
`cli/main.py::_run_platform`), so a command that must act *inside* one
workspace resolves it explicitly by slug or id and runs inside that scope.
`credentials` and `scenarios` already took a `--tenant` option; this module is
the single implementation they all share.

An empty value means "no explicit workspace" — callers either fall back to the
bootstrap tenant (creates) or stay global (reads).
"""

from __future__ import annotations


async def resolve_tenant_id(value: str | None) -> int | None:
    """Workspace id for a slug or numeric id; None when `value` is empty."""
    from app.models.managers.tenant_manager import tenants

    if value is None or not str(value).strip():
        return None

    raw = str(value).strip()
    tenant = await tenants.get(id=int(raw)) if raw.isdigit() else await tenants.get_by_slug(raw)
    if tenant is None:
        raise ValueError(f"Workspace {raw!r} not found")
    return tenant.id


async def tenant_label(tenant_id: int) -> str:
    """`slug (name)` for CLI output, or `?` when the row is gone."""
    from app.models.managers.tenant_manager import tenants

    tenant = await tenants.get(id=tenant_id)
    return f"{tenant.slug} ({tenant.name})" if tenant else "?"


def run_as_workspace_member(
    tenant: str | None,
    user: str | int | None,
    body,
    *,
    required_permission: str | None = None,
    console=None,
):
    """Run an async CLI operation strictly inside the declared member's workspace and role grants."""
    import asyncio
    import json

    import typer
    from rich.console import Console
    from sqlalchemy import select

    from app.core.access_catalog import resolve_permission_key, workspace_grants
    from app.core.database import async_session_maker
    from app.core.permissions import get_current_user, has_permission_by_codename, permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import TenantUser, User, WorkspaceRole

    out = console or Console()

    async def _main():
        tenant_id = await resolve_tenant_id(tenant)
        if tenant_id is None:
            raise ValueError("work_task_tenant_required")
        actor = await User.objects.get(id=int(user), is_active=True)
        if actor is None:
            raise PermissionError("work_task_actor_required")
        async with async_session_maker() as session:
            role = await session.scalar(
                select(WorkspaceRole.codename)
                .join(TenantUser, TenantUser.role_id == WorkspaceRole.id)
                .where(
                    TenantUser.tenant_id == tenant_id,
                    TenantUser.user_id == actor.id,
                    TenantUser.is_active.is_(True),
                )
            )
        if role is None:
            raise PermissionError("work_task_actor_required")
        with tenant_scope(tenant_id), permission_scope(actor, member_grants=workspace_grants(role)):
            if required_permission is not None:
                if resolve_permission_key(required_permission) is None or not has_permission_by_codename(
                    get_current_user(), required_permission
                ):
                    raise PermissionError("work_task_denied")
            return await body()

    try:
        result = asyncio.run(_main())
    except ValueError as exc:
        out.print_json(json.dumps({"error": str(exc), "code": "work_task_tenant_unavailable"}, ensure_ascii=False))
        raise typer.Exit(1) from None
    except PermissionError:
        out.print_json(json.dumps({"error": "Permission denied", "code": "work_task_denied"}, ensure_ascii=False))
        raise typer.Exit(1) from None
    out.print_json(json.dumps(result, ensure_ascii=False, default=str))
    if isinstance(result, dict) and result.get("error"):
        raise typer.Exit(1)
    return result
