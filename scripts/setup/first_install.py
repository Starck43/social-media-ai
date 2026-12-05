"""Initialize role catalogs and create the first platform owner on a fresh install.

The stage deploy runs this before starting the public API. It is safe to run on
ordinary redeploys: an existing owner is left unchanged, and an installation
with users but no owner fails closed instead of guessing an account to promote.
"""

from __future__ import annotations

import asyncio
import getpass
import re
import sys

from sqlalchemy import func, select, text

from app.core.tenant_context import tenant_scope
from app.models import ModelType, Permission, PlatformRole, Tenant, User, WorkspaceRole
from app.services.user.permissions import RolePermissionService
from app.types import ActionType, PlatformRoleType

LOCK_NAMESPACE = 0x50375409
LOCK_KEY = 1


class FirstInstallError(RuntimeError):
    """The installation cannot be bootstrapped safely."""


def _owner_input() -> tuple[str, str, str, str]:
    if not sys.stdin.isatty():
        raise FirstInstallError(
            "This is a clean installation. Re-run the staging deploy from an interactive SSH terminal "
            "to create the first platform owner."
        )
    login = input("First owner username: ").strip()
    email = input("First owner e-mail: ").strip()
    workspace_name = input("Workspace name [My workspace]: ").strip() or "My workspace"
    password = getpass.getpass("First owner password (minimum 8 characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if len(login) < 3 or len(login) > 50:
        raise FirstInstallError("Owner username must be between 3 and 50 characters")
    if not email or len(email) > 100 or "@" not in email:
        raise FirstInstallError("A valid owner e-mail address is required")
    from app.core.validators import validate_password

    is_valid, error = validate_password(password)
    if not is_valid:
        raise FirstInstallError(error)
    if password != confirmation:
        raise FirstInstallError("Passwords do not match")
    return login, email, workspace_name, password


def _workspace_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")[:40]
    return slug or "owner-workspace"


def _seed_role_grants() -> None:
    """Install the versioned admin and workspace-role presets additively."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.core.access_catalog import SUPERUSER_ONLY_PERMISSIONS, workspace_grants
    from app.core.database import engine
    from app.models.identity.role import role_permission
    from app.models.tenancy.workspace_role import workspace_role_permission

    def action_key(action) -> tuple[ActionType, str]:
        if isinstance(action, ActionType):
            resolved = action
        else:
            resolved = ActionType[str(action).strip().upper()]
        return resolved, resolved.db_value

    with engine.begin() as connection:
        permission_rows = connection.execute(
            select(Permission.id, ModelType.resource_key, ModelType.model_name, Permission.action_type).join(
                ModelType, Permission.model_type_id == ModelType.id
            )
        ).all()
        by_model_action = {
            (model_name, action_key(action)[1]): permission_id
            for permission_id, _resource, model_name, action in permission_rows
        }
        by_resource_action = {
            (resource, action_key(action)[1]): permission_id
            for permission_id, resource, _model, action in permission_rows
        }
        admin_id = connection.execute(
            select(PlatformRole.id).where(PlatformRole.codename == PlatformRoleType.ADMIN.value)
        ).scalar_one()
        admin_grants = [
            {"role_id": admin_id, "permission_id": permission_id}
            for (resource, action), permission_id in sorted(by_resource_action.items())
            if (resource, action_key(action)[0]) not in SUPERUSER_ONLY_PERMISSIONS
        ]
        if admin_grants:
            connection.execute(pg_insert(role_permission).on_conflict_do_nothing(), admin_grants)

        workspace_rows = connection.execute(select(WorkspaceRole.id, WorkspaceRole.codename)).all()
        for role_id, codename in workspace_rows:
            grants = workspace_grants(codename)
            links = [
                {"role_id": role_id, "permission_id": by_model_action[(model, action.db_value)]}
                for model, action in grants
                if (model, action.db_value) in by_model_action
            ]
            if links:
                connection.execute(pg_insert(workspace_role_permission).on_conflict_do_nothing(), links)


async def _owner_exists(session) -> str | None:
    return await session.scalar(
        select(User.username)
        .join(PlatformRole, PlatformRole.id == User.role_id)
        .where(PlatformRole.codename == PlatformRoleType.SUPERUSER.value)
        .limit(1)
    )


async def initialize_first_install() -> None:
    from app.core.config import settings
    from app.core.database import async_session_maker
    from app.core.hashing import get_password_hash
    from app.models.managers.tenant_manager import tenants
    from scripts.setup.permissions import _seed_model_types, _seed_permissions
    from scripts.setup.roles import seed_roles_async

    # Catalogs are additive and safe on every deploy; accounts and grants are not.
    with tenant_scope(bypass=True):
        await seed_roles_async()
        await _seed_model_types()
        await _seed_permissions()
        await RolePermissionService.assign_default_permissions()

    async with async_session_maker() as session:
        existing_owner = await _owner_exists(session)
        if existing_owner is not None:
            print(
                f"Platform owner already configured ({existing_owner}); catalogs ensured, "
                "no account or grant changes made"
            )
            return
        existing_users = await session.scalar(select(func.count(User.id)))
    if existing_users:
        raise FirstInstallError(
            "Accounts exist but no platform owner is configured; refusing to guess or promote an account. "
            "Use the reviewed owner-recovery procedure."
        )

    login, email, workspace_name, password = _owner_input()
    if settings.USER_SERVICE_PLANS_ENABLED:
        raise FirstInstallError(
            "Initial workspace creation needs account service-plan provisioning; "
            "use its approved provisioning procedure before first install."
        )

    with tenant_scope(bypass=True):
        # Canonical grants belong to a fresh install only. A routine redeploy must
        # not silently widen an existing role.
        _seed_role_grants()

        async with async_session_maker() as session, session.begin():
            # The deploy keeps the API stopped through this command. This lock
            # also serializes two simultaneous operator bootstrap attempts.
            await session.execute(
                text("SELECT pg_catalog.pg_advisory_xact_lock(:namespace, :key)"),
                {"namespace": LOCK_NAMESPACE, "key": LOCK_KEY},
            )
            existing_owner = await _owner_exists(session)
            if existing_owner is not None:
                print(f"Platform owner already configured ({existing_owner}); no account changes made")
                return
            if await session.scalar(select(func.count(User.id))):
                raise FirstInstallError(
                    "An account was created during bootstrap; refusing to assign platform ownership."
                )

            role_id = await session.scalar(
                select(PlatformRole.id).where(PlatformRole.codename == PlatformRoleType.SUPERUSER.value)
            )
            if role_id is None:
                raise FirstInstallError("Platform role catalog is missing superuser")
            account = User(
                username=login,
                email=email,
                hashed_password=get_password_hash(password),
                is_active=True,
                role_id=role_id,
            )
            session.add(account)
            await session.flush()

            slug = _workspace_slug(workspace_name)
            if await session.scalar(select(Tenant.id).where(Tenant.slug == slug)) is not None:
                raise FirstInstallError("Workspace slug already exists; choose a different workspace name")
            await tenants.create_owned_workspace(
                user_id=account.id,
                name=workspace_name[:100],
                slug=slug,
                session=session,
            )

    print(f"First platform owner created: {login}; workspace initialized")


def main() -> int:
    try:
        asyncio.run(initialize_first_install())
    except FirstInstallError as error:
        print(f"first_install: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
