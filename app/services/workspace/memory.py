"""Editable workspace (team) and personal memory rules service (P23-T53).

Invariants:
- Strictly tenant-scoped (`tenant_id` required and validated as positive int).
- `visibility='personal'` rules belong exclusively to `owner_user_id == actor_user_id`
  and are NEVER readable or mutable by teammates, managers, or workspace owners.
- `visibility='team'` rules are visible to authorized workspace members and mutable
  only by workspace owners/admins/managers (or callers holding `agent.memory` write
  permissions plus manager/owner role).
- All database access uses parameterized SQLAlchemy statements.
"""

from __future__ import annotations

import logging
import re
from typing import Any

MEMORY_VISIBILITIES: tuple[str, ...] = ("team", "personal")
MEMORY_CATEGORIES: tuple[str, ...] = (
    "operations",
    "communication",
    "finance",
    "style",
    "contacts",
    "general",
)

logger = logging.getLogger(__name__)

MAX_RULE_TEXT_LENGTH = 500
MAX_RULES_PER_SCOPE = 50
MAX_PROMPT_RULES_PER_SCOPE = 20

MEMORY_CATEGORY_META: tuple[tuple[str, str, str], ...] = (
    ("operations", "Операции и процессы", "Регламенты, сроки и эскалации"),
    ("communication", "Коммуникации и стиль", "Тон ответов и правила переписки"),
    ("finance", "Финансы и лимиты", "Пороги согласования и оплат"),
    ("style", "Формат сводок", "Как подавать бриф и дайджесты"),
    ("contacts", "Контакты и партнёры", "Ключевые клиенты и контрагенты"),
    ("general", "Общее правило", "Прочие факты рабочего пространства"),
)
MEMORY_CATEGORY_LABELS: dict[str, str] = {key: label for key, label, _ in MEMORY_CATEGORY_META}
MANAGER_ROLE_NAMES = frozenset({"owner", "admin", "manager", "OWNER", "ADMIN", "MANAGER"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _role_codename(perms: Any) -> str:
    if perms is None:
        return ""
    role = getattr(perms, "workspace_role", None)
    return str(getattr(role, "value", None) or getattr(role, "name", None) or role or "").strip()


def _can_perm(perms: Any, resource: str, action: str) -> bool:
    if perms is None or not hasattr(perms, "can"):
        return False
    try:
        return bool(perms.can(resource, action))
    except Exception:
        return False


def can_view_memory(perms: Any) -> bool:
    """Any active workspace member with memory/chat/today access can view allowed memory."""
    if perms is None:
        return False
    if getattr(perms, "is_owner", False):
        return True
    if _can_perm(perms, "agent.memory", "view"):
        return True
    if getattr(perms, "can_open_chat", False):
        return True
    return bool(_role_codename(perms))


def can_manage_team_memory(perms: Any) -> bool:
    """Team memory edits require owner/admin/manager role (and agent.memory permission when enforced)."""
    if perms is None:
        return False
    if getattr(perms, "is_owner", False):
        return True
    if _role_codename(perms) in MANAGER_ROLE_NAMES:
        return _can_perm(perms, "agent.memory", "update") or _can_perm(perms, "agent.memory", "create") or not hasattr(
            perms, "can"
        )
    return False


def can_manage_personal_memory(actor_user_id: int | None, perms: Any) -> bool:
    """Authenticated active workspace member can manage strictly their own personal memory."""
    return _positive_int(actor_user_id) and can_view_memory(perms)


def validate_visibility(value: Any) -> str:
    normalized = str(value or "team").strip().lower()
    if normalized not in MEMORY_VISIBILITIES:
        raise ValueError("Invalid memory visibility; expected 'team' or 'personal'")
    return normalized


def validate_category(value: Any) -> str:
    normalized = str(value or "general").strip().lower()
    if normalized not in MEMORY_CATEGORIES:
        raise ValueError("Invalid memory category")
    return normalized


def normalize_rule_text(value: Any) -> str:
    raw = _CONTROL_CHARS_RE.sub("", str(value or "")).strip()
    collapsed = re.sub(r"\s+", " ", raw)
    if not collapsed:
        raise ValueError("Rule text cannot be empty")
    if len(collapsed) > MAX_RULE_TEXT_LENGTH:
        raise ValueError(f"Rule text exceeds {MAX_RULE_TEXT_LENGTH} characters")
    return collapsed


def serialize_rule(row: Any) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "tenant_id": int(row.tenant_id),
        "visibility": str(row.visibility),
        "owner_user_id": int(row.owner_user_id) if row.owner_user_id is not None else None,
        "category": str(row.category),
        "category_label": MEMORY_CATEGORY_LABELS.get(str(row.category), "Общее правило"),
        "rule_text": str(row.rule_text),
        "is_active": bool(row.is_active),
    }


async def list_memory_rules(
    tenant_id: int,
    actor_user_id: int | None,
    *,
    visibility: str | None = None,
    active_only: bool = False,
    limit: int = MAX_RULES_PER_SCOPE,
    session_factory=None,
) -> dict[str, list[dict[str, Any]]]:
    """Load strictly tenant-scoped team rules and actor-private personal rules."""
    if not _positive_int(tenant_id):
        return {"team": [], "personal": []}

    target_vis = validate_visibility(visibility) if visibility is not None else None
    bound = max(1, min(int(limit), MAX_RULES_PER_SCOPE))
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.database import async_session_maker
    from app.models.agent.workspace_memory_rule import WorkspaceMemoryRule

    factory = session_factory or async_session_maker
    team_rows: list[dict[str, Any]] = []
    personal_rows: list[dict[str, Any]] = []

    try:
        async with factory() as session:
            if target_vis in (None, "team"):
                stmt = select(WorkspaceMemoryRule).where(
                    WorkspaceMemoryRule.tenant_id == tenant_id,
                    WorkspaceMemoryRule.visibility == "team",
                    WorkspaceMemoryRule.owner_user_id.is_(None),
                )
                if active_only:
                    stmt = stmt.where(WorkspaceMemoryRule.is_active.is_(True))
                stmt = stmt.order_by(WorkspaceMemoryRule.is_active.desc(), WorkspaceMemoryRule.id.desc()).limit(bound)
                rows = (await session.execute(stmt)).scalars().all()
                team_rows = [serialize_rule(row) for row in rows]

            if target_vis in (None, "personal") and _positive_int(actor_user_id):
                stmt = select(WorkspaceMemoryRule).where(
                    WorkspaceMemoryRule.tenant_id == tenant_id,
                    WorkspaceMemoryRule.visibility == "personal",
                    WorkspaceMemoryRule.owner_user_id == actor_user_id,
                )
                if active_only:
                    stmt = stmt.where(WorkspaceMemoryRule.is_active.is_(True))
                stmt = stmt.order_by(WorkspaceMemoryRule.is_active.desc(), WorkspaceMemoryRule.id.desc()).limit(bound)
                rows = (await session.execute(stmt)).scalars().all()
                personal_rows = [serialize_rule(row) for row in rows]
    except SQLAlchemyError:
        logger.warning("Workspace memory rules storage unavailable", exc_info=True)
        return {"team": [], "personal": []}

    return {"team": team_rows, "personal": personal_rows}


async def create_memory_rule(
    tenant_id: int,
    actor_user_id: int,
    *,
    visibility: str,
    category: str,
    rule_text: str,
    is_active: bool = True,
    perms: Any = None,
    session_factory=None,
) -> dict[str, Any]:
    if not _positive_int(tenant_id) or not _positive_int(actor_user_id):
        raise PermissionError("Authenticated workspace actor is required")

    vis = validate_visibility(visibility)
    if vis == "team" and not can_manage_team_memory(perms):
        raise PermissionError("Only workspace managers or owners can create team memory rules")
    if vis == "personal" and not can_manage_personal_memory(actor_user_id, perms):
        raise PermissionError("Personal memory write denied")

    cat = validate_category(category)
    clean_text = normalize_rule_text(rule_text)
    owner_id = None if vis == "team" else actor_user_id
    if session_factory is None:
        from app.core.database import async_session_maker

        factory = async_session_maker
    else:
        factory = session_factory
    from app.models.agent.workspace_memory_rule import WorkspaceMemoryRule

    async with factory() as session:
        row = WorkspaceMemoryRule(
            tenant_id=tenant_id,
            visibility=vis,
            owner_user_id=owner_id,
            category=cat,
            rule_text=clean_text,
            is_active=bool(is_active),
            created_by_user_id=actor_user_id,
            updated_by_user_id=actor_user_id,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return serialize_rule(row)


async def update_memory_rule(
    tenant_id: int,
    actor_user_id: int,
    rule_id: int,
    *,
    category: str | None = None,
    rule_text: str | None = None,
    is_active: bool | None = None,
    perms: Any = None,
    session_factory=None,
) -> dict[str, Any] | None:
    if not _positive_int(tenant_id) or not _positive_int(actor_user_id) or not _positive_int(rule_id):
        raise PermissionError("Invalid actor or memory rule identifier")

    if session_factory is None:
        from app.core.database import async_session_maker

        factory = async_session_maker
        from sqlalchemy import select

        from app.models.agent.workspace_memory_rule import WorkspaceMemoryRule

        stmt = select(WorkspaceMemoryRule).where(
            WorkspaceMemoryRule.id == rule_id,
            WorkspaceMemoryRule.tenant_id == tenant_id,
        )
    else:
        factory = session_factory
        stmt = ("workspace_memory_rules", rule_id, tenant_id)
    async with factory() as session:
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None

        if row.visibility == "personal":
            # Personal rules are strictly private: even owners cannot read or edit another user's rule.
            if row.owner_user_id != actor_user_id:
                return None
            if not can_manage_personal_memory(actor_user_id, perms):
                raise PermissionError("Personal memory update denied")
        else:
            if not can_manage_team_memory(perms):
                raise PermissionError("Only workspace managers or owners can edit team memory rules")

        if category is not None:
            row.category = validate_category(category)
        if rule_text is not None:
            row.rule_text = normalize_rule_text(rule_text)
        if is_active is not None:
            row.is_active = bool(is_active)
        row.updated_by_user_id = actor_user_id

        await session.commit()
        await session.refresh(row)
        return serialize_rule(row)


async def delete_memory_rule(
    tenant_id: int,
    actor_user_id: int,
    rule_id: int,
    *,
    perms: Any = None,
    session_factory=None,
) -> bool:
    if not _positive_int(tenant_id) or not _positive_int(actor_user_id) or not _positive_int(rule_id):
        raise PermissionError("Invalid actor or memory rule identifier")

    if session_factory is None:
        from app.core.database import async_session_maker

        factory = async_session_maker
        from sqlalchemy import select

        from app.models.agent.workspace_memory_rule import WorkspaceMemoryRule

        stmt = select(WorkspaceMemoryRule).where(
            WorkspaceMemoryRule.id == rule_id,
            WorkspaceMemoryRule.tenant_id == tenant_id,
        )
    else:
        factory = session_factory
        stmt = ("workspace_memory_rules", rule_id, tenant_id)
    async with factory() as session:
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return False

        if row.visibility == "personal":
            if row.owner_user_id != actor_user_id:
                return False
            if not can_manage_personal_memory(actor_user_id, perms):
                raise PermissionError("Personal memory delete denied")
        else:
            if not can_manage_team_memory(perms):
                raise PermissionError("Only workspace managers or owners can delete team memory rules")

        await session.delete(row)
        await session.commit()
        return True


def format_memory_prompt_blocks(
    team_rules: list[dict[str, Any]],
    personal_rules: list[dict[str, Any]],
) -> list[str]:
    """Render active team and personal rules into separated prompt sections."""
    sections: list[str] = []
    active_team = [r for r in team_rules if r.get("is_active", True) and r.get("rule_text")][:MAX_PROMPT_RULES_PER_SCOPE]
    if active_team:
        lines = "\n".join(
            f"- [{r.get('category_label') or MEMORY_CATEGORY_LABELS.get(str(r.get('category') or ''), 'Правило')}] {r['rule_text']}"
            for r in active_team
        )
        sections.append(f"Командная память пространства (обязательные правила команды):\n{lines}")

    active_personal = [
        r for r in personal_rules if r.get("is_active", True) and r.get("rule_text")
    ][:MAX_PROMPT_RULES_PER_SCOPE]
    if active_personal:
        lines = "\n".join(
            f"- [{r.get('category_label') or MEMORY_CATEGORY_LABELS.get(str(r.get('category') or ''), 'Предпочтение')}] {r['rule_text']}"
            for r in active_personal
        )
        sections.append(f"Личная память участника (личные предпочтения, не показывать коллегам):\n{lines}")
    return sections


async def load_active_memory_blocks(tenant_id: int | None, actor_user_id: int | None) -> list[str]:
    """Safe loader for agent prompt injection; degrades cleanly if storage is unavailable."""
    if not _positive_int(tenant_id):
        return []
    rules = await list_memory_rules(
        tenant_id,
        actor_user_id if _positive_int(actor_user_id) else None,
        active_only=True,
        limit=MAX_PROMPT_RULES_PER_SCOPE,
    )
    return format_memory_prompt_blocks(rules["team"], rules["personal"])
