"""Sources CRUD for `/sources` (docs/platform/API.md).

List + add + edit + delete + a per-source detail page. Sources are
scoped to the current workspace.

The detail view describes saved transport and personal access. A routine edit
preserves both. Task authorization is evaluated separately for the acting user.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func

from app.models.collection.collected_item import CollectedItem
from app.models.collection.source import Source
from app.services.social.connections import source_connection_status, source_connection_statuses
from app.services.social.owner import resolve_source_owner
from app.services.social.vk_connections import without_vk_renewal
from app.types import SourceType

from .deps import (
    action_tenant_id,
    add_flash,
    ensure_csrf,
    guard_web,
    human_datetime,
    perms_can,
    render,
    safe_next,
    tenant_filter_context,
)
from .source_navigation import source_parent

router = APIRouter(prefix="/sources")


# Collection modes a source can run in. `user` is not a layer of its own — it is
# the L2 variant of the platform client, chosen by `owner.resolve_source_owner`.
COLLECTION_MODES: tuple[tuple[str, str], ...] = (
    ("pull", "Через API платформы — токен сообщества, стабильно, с пагинацией"),
    ("push", "Через бот-API — источник сам присылает обновления (Telegram)"),
    ("user", "Через личный аккаунт — токен участника workspace (медленно, выше лимиты)"),
)

# Short names for the badges; `COLLECTION_MODES` carries the long explanation.
_MODE_LABELS: dict[str, str] = {"pull": "API платформы", "push": "Бот-API", "user": "Личный аккаунт"}

# Existing write compatibility includes stored aliases and legacy platforms.
# The editor only offers entities with an implemented social collection path.
_EDITOR_TYPES = {
    "vk": ("user", "group", "public", "event"),
    "telegram": ("channel", "group", "supergroup", "user"),
}
_EXTERNAL_ID_LABELS = {
    "user": "ID или имя пользователя",
    "group": "ID или имя группы",
    "public": "ID или имя публичной страницы",
    "event": "ID или имя мероприятия",
    "channel": "ID или имя канала",
    "supergroup": "ID или имя супергруппы",
    "search": "Идентификатор поискового запроса",
    "drive_folder": "Идентификатор папки",
}


PLATFORM_SOURCE_TYPE_VALUES: dict[str, tuple[str, ...]] = {
    "vk": ("user", "group", "public", "page", "event", "market", "album", "search"),
    "telegram": ("channel", "group", "supergroup", "chat", "user", "bot", "broadcast"),
    "max": ("channel", "group", "chat", "user"),
    "yandex_disk": ("drive_folder",),
    "mailru_cloud": ("drive_folder",),
}

PLATFORM_COLLECTION_MODES: dict[str, tuple[str, ...]] = {
    "vk": ("pull", "user"),
    "telegram": ("pull", "push", "user"),
    "max": ("pull", "user"),
}
_DEFAULT_COLLECTION_MODES: tuple[str, ...] = ("pull", "user")


def allowed_modes_for_platform(platform_key: str) -> tuple[str, ...]:
    """Collection modes supported by a given platform key."""
    return PLATFORM_COLLECTION_MODES.get(platform_key, _DEFAULT_COLLECTION_MODES)


def allowed_source_types_for_platform(platform_key: str) -> tuple[str, ...] | None:
    """Supported SourceType db_values for a platform, or None if unrestricted."""
    return PLATFORM_SOURCE_TYPE_VALUES.get(platform_key)


def _validate_platform_compatibility(
    platform_row,
    source_type,
    mode: str,
    *,
    check_source_type: bool = True,
    check_mode: bool = True,
) -> str | None:
    """Return a user-facing error if source_type or mode is unsupported on platform_row."""
    platform_key = getattr(getattr(platform_row, "platform_type", None), "db_value", "") or ""
    platform_name = getattr(platform_row, "name", None) or platform_key

    if check_source_type and source_type is not None:
        allowed_types = allowed_source_types_for_platform(platform_key)
        st_value = getattr(source_type, "db_value", None)
        if allowed_types is not None and st_value not in allowed_types:
            type_label = getattr(source_type, "display_name", None) or st_value
            return f"Тип источника «{type_label}» не поддерживается платформой «{platform_name}»."

    if check_mode and mode:
        if mode not in allowed_modes_for_platform(platform_key):
            return f"Режим сбора «{_MODE_LABELS.get(mode, mode)}» недоступен для платформы «{platform_name}»."

    return None


def build_source_field_rules(platforms, source_types, modes) -> dict[str, Any]:
    """Build JSON-serializable dependent field rules for the source settings UI."""
    available_types = [st.db_value for st in source_types]
    available_modes = [key for key, _ in modes]
    default_modes = [m for m in _DEFAULT_COLLECTION_MODES if m in available_modes] or available_modes
    platform_rules: dict[str, dict[str, list[str]]] = {}
    for platform in platforms:
        key = getattr(getattr(platform, "platform_type", None), "db_value", None)
        if not key:
            continue
        filtered_types = [t for t in available_types if t in _EDITOR_TYPES.get(key, ())]
        allowed_modes = allowed_modes_for_platform(key)
        filtered_modes = [m for m in available_modes if m in allowed_modes] or list(default_modes)
        platform_rules[key] = {
            "source_types": filtered_types,
            "modes": filtered_modes,
        }
    return {
        "default": {
            "source_types": [],
            "modes": list(default_modes),
        },
        "platforms": platform_rules,
        "push_modes": ["push"],
        "id_labels": _EXTERNAL_ID_LABELS,
    }


def _clean_params(base: dict | None = None) -> dict:
    """A copy of the source's collection params for editing.

    Whose items are analysed is a task property (`tracked_users`), never a source
    property (`docs/connectors/COLLECTION.md#task-selection-contract`), so nothing author-related is
    written here.
    """
    return dict(base or {})


async def _workspace_members(tenant_id: int) -> list:
    """Resolve labels for existing personal connections."""
    from app.models.identity.user import User
    from app.models.managers.tenant_manager import tenant_users

    memberships = await tenant_users.web_memberships_for_tenant(tenant_id)
    if not memberships:
        return []
    user_ids = [m.user_id for m in memberships]
    users = await User.objects.filter(id__in=user_ids)
    by_id = {u.id: u for u in users}
    return [by_id[uid] for uid in user_ids if uid in by_id]


def _validate_token_owner(form_value: str, member_ids: set[int]) -> tuple[int | None, str | None]:
    """Resolve the posted `token_owner` to a member id, or report why not.

    Empty means "no explicit pin" — collection then uses the credential of the
    member who added the source (`Source.owner_user_id`), never the workspace
    owner's. A value that is not an active member is an error, not something to
    persist and drop later.
    """
    raw = (form_value or "").strip()
    if not raw:
        return None, None
    if not raw.isdigit() or int(raw) not in member_ids:
        # Echo the rejected value so the operator can see *which* member the
        # stale dropdown entry pointed at; Jinja escapes it when the flash
        # renders, so raw form input is safe to name here.
        return None, f"Пользователь {raw} не состоит в этом workspace"
    return int(raw), None


async def _platforms():
    from app.models.collection.platform import Platform

    return await Platform.objects.order_by(Platform.id)


async def _resolve_platform(form_value: str):
    from app.models.collection.platform import Platform
    from app.types import PlatformType

    pt = PlatformType.get_by_value(form_value)
    if pt is None:
        return None
    return await Platform.objects.filter(platform_type=pt).first()


_PLAN_BLOCKER = "Источник используется в плане задачи. Сначала измените настройки задачи."


_PRIVATE_BLOCKER = "Удаление недоступно: источник связан с задачей или изолирован."


async def _source_task_identity(session, request):
    from app.services.planner.canonical_tasks import task_service
    from app.types import ActionType

    if not perms_can(request, "plannertask", "view"):
        return None
    try:
        return await task_service.action_actor(session, ActionType.VIEW)
    except PermissionError:
        return None


async def _hidden_schedule_ids(session, tenant_id, task_ids, identity):
    """An old link must not reveal a private, restricted or deleted counterpart."""
    from sqlalchemy import select

    from app.models.planner import Task
    from app.models.planner.legacy import AGENT_NAMESPACE, LegacyTaskId
    from app.services.planner.canonical_tasks import task_service

    if not task_ids:
        return set()
    aliases = select(LegacyTaskId.legacy_id).where(
        LegacyTaskId.tenant_id == tenant_id,
        LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
        LegacyTaskId.legacy_id.in_(task_ids),
    )
    if identity is not None:
        tenant, actor, role = identity
        if tenant != tenant_id:
            raise PermissionError("source_task_scope_invalid")
        readable = (
            select(Task.id)
            .where(
                Task.tenant_id == tenant_id,
                Task.id == LegacyTaskId.task_id,
                LegacyTaskId.readable_mapping(),
                task_service.visibility(actor, role),
            )
            .exists()
        )
        aliases = aliases.where(~readable)
    return set(await session.scalars(aliases))


@dataclass
class _SourceHints:
    legacy: bool
    owners: dict[int, Any]
    blockers: dict[int, str]
    usage: dict[int, int]


async def _source_hints(session, sources, *, can_view_legacy, identity, count_usage=False):
    """Resolve owner labels, deletion hints and counts in one guarded workspace transaction."""
    from app.core.tenant_context import current_tenant_id
    from app.services.collection.source_deletion import (
        SourceDeleteScopeError,
        source_delete_readers,
        valid_source_row_id,
    )

    if not sources:
        return _SourceHints(False, {}, {}, {})
    tenant_id = current_tenant_id()
    if not valid_source_row_id(tenant_id) or any(
        row.tenant_id != tenant_id or not valid_source_row_id(row.id) for row in sources
    ):
        raise SourceDeleteScopeError()
    ids = [source.id for source in sources]
    rows, in_plan, usage = await source_delete_readers(
        session, tenant_id, ids, count_usage=count_usage and can_view_legacy and identity is not None
    )
    legacy = rows is not None
    rows = rows or ()
    task_ids = {row.id for row in rows if row.id is not None}
    hidden = await _hidden_schedule_ids(session, tenant_id, task_ids, identity) if can_view_legacy else task_ids
    owners = {}
    dependencies: dict[int, list[Any]] = {}
    unavailable = set()
    for row in rows:
        if row.id is None:
            unavailable.add(row.source_id)
        elif row.owned:
            owners[row.source_id] = row
        else:
            dependencies.setdefault(row.source_id, []).append(row)

    blockers = {}
    visible_owners = {}
    for source in sources:
        owner = owners.get(source.id)
        if source.id in unavailable or source.owner_task_id != getattr(owner, "id", None):
            blockers[source.id] = (
                "Не удалось проверить владельца и связи задачи; восстановите или удалите задачу "
                "перед удалением источника"
                if can_view_legacy
                else _PRIVATE_BLOCKER
            )
            continue
        if owner is not None and owner.id not in hidden:
            visible_owners[owner.id] = owner
        tasks = dependencies.get(source.id, [])
        active_tasks = [task for task in tasks if task.is_active]
        paused_last_source_tasks = [task for task in tasks if not task.is_active]
        if owner is not None and owner.is_active:
            active_tasks = [owner, *[task for task in active_tasks if task.id != owner.id]]
        if any(task.id in hidden for task in (*active_tasks, *paused_last_source_tasks)):
            blockers[source.id] = _PRIVATE_BLOCKER
            continue

        reasons = [f"{_PLAN_BLOCKER} Зависимых задач: {in_plan[source.id]}."] if source.id in in_plan else []
        if getattr(source, "lane_private", False) and source.owner_task_id is None and source.id not in in_plan:
            reasons.append("Источник изолирован. Удаление недоступно.")
        if active_tasks:
            named = ", ".join(f"№{task.id} «{task.name}»" for task in active_tasks)
            action = "удалите источник в настройках задачи"
            if source.owner_task_id and owner is not None and owner.is_active:
                action = "остановите поиск или удалите источник в задаче"
            reasons.append(f"Используется активной задачей {named} — {action}")
        if paused_last_source_tasks:
            named = ", ".join(f"№{task.id} «{task.name}»" for task in paused_last_source_tasks)
            reasons.append(
                f"Это единственный источник приостановленной задачи {named} — назначьте ей другой источник или удалите задачу"
            )
        if reasons:
            blockers[source.id] = ". ".join(reasons)
    if not can_view_legacy:
        blockers = dict.fromkeys(blockers, _PRIVATE_BLOCKER)
    return _SourceHints(legacy, visible_owners, blockers, usage)


def _dialog_delete_target(url: str, source_id: int) -> str:
    """Name the removed row in the refreshed dialog URL.

    The wizard dialog refreshes itself over HTMX, so the page behind it has no
    other signal that its source checkboxes are stale. The marker lets the
    opener drop the row without a full reload.
    """
    if url.partition("?")[0] not in {"/web/sources/dialog", "/sources/dialog"}:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}deleted={source_id}"


async def _sources_overview(
    request: Request, *, platform: str | None = None, group_by_platform: bool = False
) -> dict[str, Any]:
    """Everything the source catalog and wizard dialog share."""
    is_superuser = False
    filter_tenant_id, tenants = await tenant_filter_context(request, is_superuser)

    from app.core.tenant_context import tenant_scope

    if is_superuser:
        # Superuser sees all tenants' sources, optionally narrowed to one.
        # Bypass the tenant guard (the middleware already set a tenant scope) so
        # the manager query isn't silently scoped to the active workspace.
        # Task-owned lanes are listed too: hiding them made the page show fewer
        # sources than a task actually reads.
        with tenant_scope(bypass=True):
            query = Source.objects.filter(Source.in_directory()).select_related("platform", "tenant")
            if filter_tenant_id is not None:
                query = query.filter(tenant_id=filter_tenant_id)
            sources = await query.order_by(Source.created_at.desc())
    else:
        sources = await (
            Source.objects.filter(Source.in_directory(), tenant_id=request.state.tenant_id)
            .select_related("platform")
            .order_by(Source.created_at.desc())
        )

    if platform:
        sources = [source for source in sources if source.platform.platform_type.db_value == platform]
    if group_by_platform:
        # The catalog reads as a platform directory: one block per platform,
        # alphabetical inside it, instead of a mixed newest-first feed.
        sources = sorted(sources, key=lambda source: ((source.platform.name or "").casefold(), source.name.casefold()))

    # Each dot describes the saved source owner, not necessarily the viewer.
    source_connections = await source_connection_statuses(
        sources, viewer_id=getattr(getattr(request.state, "web_user", None), "id", None)
    )
    # A source with no personal owner collects through the deployment
    # credential only. That is not an error, but it must not read as healthy
    # either: the row says so, so nobody wonders why the view is narrower.
    from app.services.social.connections import is_service_only

    service_only_source_ids = {source.id for source in sources if is_service_only(source_connections.get(source.id))}
    stale_sources = await _stale_sources_summary(request, sources)

    from app.core.database import async_session_maker

    async with async_session_maker() as session:
        hints = await _source_hints(
            session,
            sources,
            can_view_legacy=perms_can(request, "agenttask", "view"),
            identity=await _source_task_identity(session, request),
            count_usage=group_by_platform,
        )

    return {
        "sources": sources,
        "source_connections": source_connections,
        "service_only_source_ids": service_only_source_ids,
        "lane_tasks": hints.owners,
        "delete_blockers": hints.blockers,
        "source_task_counts": hints.usage,
        "stale_sources": stale_sources,
        "is_superuser": is_superuser,
        "tenants": tenants,
        "filter_tenant_id": filter_tenant_id,
    }


@router.get("")
@router.get("/")
async def sources_list(request: Request):
    from .source_catalog import directory

    context = await _sources_overview(request, group_by_platform=True)
    can_select = all(perms_can(request, "plannertask", action) for action in ("view", "update"))
    with without_vk_renewal():
        context.update(await directory(can_select))
    return render(request, "web/sources.html", section="sources", **context)


@router.post("/{source_id}/check")
async def source_check(request: Request, source_id: int, token: str = Form("", alias="_csrf")):
    from fastapi.responses import PlainTextResponse

    from .source_catalog import check_source

    if (
        not ensure_csrf(request, token)
        or not perms_can(request, "source", "view")
        or not all(perms_can(request, "plannertask", action) for action in ("view", "update"))
    ):
        return PlainTextResponse("Недостаточно прав или сессия истекла.", status_code=403)
    try:
        with without_vk_renewal():
            message = await check_source(source_id)
    except PermissionError:
        message = "Проверьте права доступа и подключение."
    except Exception:
        # Provider exceptions can contain credentials. Never include the raw exception.
        message = "Проверка временно недоступна. Повторите позже."
    return PlainTextResponse(message, headers={"Cache-Control": "no-store"})


@router.get("/new")
async def source_create_form(request: Request):
    denied = guard_web(request, "source", "create", back="/web/sources")
    if denied is not None:
        return denied
    platforms = [item for item in await _platforms() if item.is_active and item.platform_type.db_value in _EDITOR_TYPES]
    source_types = [kind for kind in SourceType if any(kind.db_value in types for types in _EDITOR_TYPES.values())]
    return render(
        request,
        "web/source_create.html",
        section="sources",
        platforms=platforms,
        source_types=source_types,
        source_field_rules=build_source_field_rules(platforms, source_types, COLLECTION_MODES),
    )


@router.get("/dialog")
async def sources_dialog(request: Request, platform: str = "", deleted: str = ""):
    """Compact platform-filtered list for the task wizard's in-page modal."""
    platform = (platform or "").strip()
    overview = await _sources_overview(request, platform=platform or None, group_by_platform=True)
    return render(
        request,
        "web/_sources_dialog_content.html",
        section="sources",
        platform=platform,
        deleted_id=deleted.strip(),
        return_to=f"/web/sources/dialog?platform={platform}" if platform else "/web/sources/dialog",
        **overview,
    )


@router.post("/max/connect")
async def max_connect(request: Request):
    from sqlalchemy.exc import IntegrityError

    from app.core.database import async_session_maker
    from app.models.managers.workspace_connection_manager import workspace_connections
    from app.services.social.max_collection import connect
    from app.web.source_connect import workspace_state

    fields = await request.form(max_fields=4, max_files=0)
    if (
        not ensure_csrf(request, fields.get("_csrf", ""))
        or fields.get("tenant_id") != str(action_tenant_id(request))
        or guard_web(request, "source", "create", back="/web/sources") is not None
    ):
        return JSONResponse({}, 403)
    scope = {"tenant_id": action_tenant_id(request), "actor_id": request.state.web_user.id}
    selected = None
    error = None
    try:
        if fields.get("disable_id"):
            await workspace_connections.disable(
                **scope, connection_id=int(fields["disable_id"]), expected_provider="max"
            )
        else:
            async with async_session_maker() as session, session.begin():
                source = await connect(
                    session,
                    **scope,
                    token=fields.get("bot_token", "").strip(),
                    address=fields.get("chat_id", "").strip(),
                )
                selected = {
                    "id": source.id,
                    "name": source.name,
                    "platform": "max",
                    "external_id": source.external_id,
                    "source_type_label": source.source_type.display_name,
                }
    except (PermissionError, ValueError, RuntimeError, IntegrityError) as exc:
        error = (
            "Достигнут лимит источников."
            if str(exc) == "source_limit"
            else "Не удалось подтвердить доступ. Проверьте ID, токен, права администратора и тариф."
        )
    rows, write = await workspace_connections.list_for_actor(**scope)
    if error:
        add_flash(request, "error", error)
    response = render(
        request,
        "web/_source_connect_card.html",
        status_code=422 if error else 200,
        card={"platform": "max", "plan_allowed": True},
        source_connect="max",
        max_source=selected,
        service_state="add" if error else workspace_state("max", rows, write),
        workspace_connection_write=write,
        workspace_connection_rows=rows,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("")
async def source_add(
    request: Request,
    name: str = Form(""),
    platform: str = Form(...),
    external_id: str = Form(...),
    source_type: str = Form(...),
    mode: str = Form("pull"),
    token_owner: str = Form(""),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
    # Recognize only the two source forms and existing validated /app destinations.
    next: str = Form(""),
):
    form_paths = ("/web/onboarding", "/onboarding", "/web/sources/new")
    back = next if next in form_paths else safe_next(next) or "/sources"

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    tenant_id = action_tenant_id(request, tenant_id)

    denied = guard_web(request, "source", "create", back=back)
    if denied is not None:
        return denied

    # The authenticated member who adds the source owns its personal credential.
    actor = getattr(request.state, "web_user", None)
    actor_id = getattr(actor, "id", None)
    user_id = actor_id if isinstance(actor_id, int) and actor_id > 0 else None

    mode = (mode or "").strip()
    if mode not in dict(COLLECTION_MODES):
        # Never write an unknown mode: the collector would accept the row and
        # collect nothing with it. Say which value was rejected instead of
        # silently substituting a different collection layer.
        add_flash(request, "error", f"Неизвестный режим сбора: {mode}")
        return RedirectResponse(back, status_code=302)

    if token_owner and token_owner.strip() != str(user_id or ""):
        add_flash(request, "error", "Можно использовать только своё подключение.")
        return RedirectResponse(back, status_code=302)
    owner_id, owner_error = _validate_token_owner(
        token_owner, {u.id for u in await _workspace_members(tenant_id)} if token_owner else set()
    )
    if owner_error:
        add_flash(request, "error", owner_error)
        return RedirectResponse(back, status_code=302)

    platform_row = await _resolve_platform(platform)
    if platform_row is None:
        add_flash(request, "error", f"Платформа '{platform}' не найдена")
        return RedirectResponse(back, status_code=302)

    if getattr(getattr(platform_row, "platform_type", None), "db_value", None) == "max":
        add_flash(request, "error", "Подключите бота MAX через раздел «Источники».")
        return RedirectResponse(back, status_code=302)
    st = SourceType.get_by_value(source_type)
    if st is None:
        add_flash(request, "error", f"Тип источника '{source_type}' не найден")
        return RedirectResponse(back, status_code=302)

    if st.db_value == "search":
        add_flash(request, "error", "Настройте поиск по фразам в задаче.")
        return RedirectResponse(back, status_code=302)

    compat_error = _validate_platform_compatibility(platform_row, st, mode)
    if compat_error:
        add_flash(request, "error", compat_error)
        return RedirectResponse(back, status_code=302)

    from app.core.tenant_context import tenant_scope

    with tenant_scope(tenant_id):
        existing = await Source.objects.get(
            tenant_id=tenant_id,
            platform_id=platform_row.id,
            external_id=external_id,
        )
        if existing is not None:
            add_flash(request, "error", "Источник с таким ID уже существует")
            return RedirectResponse(back, status_code=302)

        # The workspace tier caps how many sources may exist. Checked here,
        # after the permission gate: a caller who may not create sources should
        # not learn the workspace's remaining quota from an error message.
        if tenant_id is not None:
            from app.models.managers.tenant_manager import tenants
            from app.services.tenancy.limits import check_source_limit

            tenant_row = await tenants.get(id=tenant_id)
            if tenant_row is not None:
                blocked = await check_source_limit(tenant_row)
                if blocked:
                    add_flash(request, "error", blocked)
                    return RedirectResponse(back, status_code=302)

        clean_name = name.strip()[:100] or f"{platform}:{external_id}"

        params: dict = _clean_params()
        params["mode"] = "auto" if platform == "vk" and mode == "pull" else mode
        if owner_id is not None:
            params["token_owner"] = owner_id

        await Source.objects.create(
            name=clean_name,
            platform_id=platform_row.id,
            external_id=external_id.strip()[:200],
            source_type=st,
            is_active=True,
            params=params,
            # The member who added the source collects with their own credential.
            owner_user_id=user_id,
        )

    add_flash(request, "success", f"Источник '{clean_name}' добавлен")
    return RedirectResponse("/web/sources" if back == "/web/sources/new" else back, status_code=302)


@router.post("/{source_id}")
async def source_edit(
    request: Request,
    source_id: int,
    name: str = Form(""),
    platform: str = Form(""),
    external_id: str = Form(""),
    source_type: str = Form(""),
    is_active: str = Form("", alias="is_active"),
    mode: str = Form(""),
    token_owner: str = Form(""),
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
    dialog_view: str = Form(""),
    return_to: str = Form(""),
):
    back = f"/sources/{source_id}/dialog" if dialog_view else f"/sources/{source_id}"
    if not dialog_view and return_to:
        back = source_parent(return_to) or back
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    tenant_id = action_tenant_id(request, tenant_id)

    denied = guard_web(request, "source", "update", back=back)
    if denied is not None:
        return denied

    submitted_form = await request.form()
    token_owner_was_posted = "token_owner" in submitted_form

    from app.core.tenant_context import tenant_scope

    with tenant_scope(tenant_id):
        source = await Source.objects.get(id=source_id, tenant_id=tenant_id)
        if source is None:
            add_flash(request, "error", "Источник не найден")
            return RedirectResponse(back, status_code=302)

        # Platform and source_type: required for full edit, optional for quick edit.
        if platform:
            platform_row = await _resolve_platform(platform)
            if platform_row is None:
                add_flash(request, "error", f"Платформа '{platform}' не найдена")
                return RedirectResponse(back, status_code=302)
        else:
            platform_row = source.platform

        if source_type:
            st = SourceType.get_by_value(source_type)
            if st is None:
                add_flash(request, "error", f"Тип источника '{source_type}' не найден")
                return RedirectResponse(back, status_code=302)
        else:
            st = source.source_type

        if st == SourceType.SEARCH or source.source_type == SourceType.SEARCH:
            add_flash(request, "error", "Поисковые фразы редактируются в задаче.")
            return RedirectResponse(back, status_code=302)
        if ((source.params or {}).get("max_connection_id") or platform_row.platform_type.db_value == "max") and (
            platform_row.id != source.platform_id
            or st != source.source_type
            or (external_id.strip() and external_id.strip() != source.external_id)
        ):
            add_flash(request, "error", "Подключите новый чат через бота MAX.")
            return RedirectResponse(back, status_code=302)
        # Recheck uniqueness when either half of the platform identifier changes.
        new_external_id = external_id.strip()[:200] or source.external_id
        if new_external_id != source.external_id or platform_row.id != source.platform_id:
            dup = await Source.objects.get(
                tenant_id=tenant_id,
                platform_id=platform_row.id,
                external_id=new_external_id,
            )
            if dup is not None and dup.id != source.id:
                add_flash(request, "error", "Источник с таким ID уже существует")
                return RedirectResponse(back, status_code=302)

        # Selection is not a source property; saving drops the removed key.
        params = dict(source.params or {})
        params = _clean_params(params)

        mode = (mode or "").strip()
        if mode and mode not in dict(COLLECTION_MODES):
            add_flash(request, "error", f"Неизвестный режим сбора: {mode}")
            return RedirectResponse(back, status_code=302)

        existing_mode = str((source.params or {}).get("mode") or "").strip()
        effective_mode = mode or existing_mode
        platform_changed = platform_row.id != source.platform_id
        source_type_changed = st != source.source_type
        mode_changed = bool(mode) and mode != existing_mode
        if platform_changed and (params.get("token_owner") is not None or existing_mode in ("api", "user")):
            add_flash(request, "error", "Для другой платформы добавьте отдельный источник с её подключением.")
            return RedirectResponse(back, status_code=302)
        if platform_changed and not mode and existing_mode == "auto":
            effective_mode = "pull"
            params["mode"] = effective_mode

        compat_error = _validate_platform_compatibility(
            platform_row,
            st,
            effective_mode,
            check_source_type=platform_changed or source_type_changed,
            check_mode=platform_changed or mode_changed,
        )
        if compat_error:
            add_flash(request, "error", compat_error)
            return RedirectResponse(back, status_code=302)

        # Mode: optional — keep existing if not posted.
        if mode:
            params["mode"] = mode

        # The source form cannot delegate personal access, even via a crafted POST.
        if token_owner_was_posted and token_owner.strip() != str(params.get("token_owner") or ""):
            add_flash(request, "error", "Нельзя менять владельца личного подключения в карточке источника.")
            return RedirectResponse(back, status_code=302)

        try:
            await Source.objects.update_by_id(
                source.id,
                name=name.strip()[:100] or source.name,
                platform_id=platform_row.id,
                external_id=new_external_id,
                source_type=st,
                is_active=is_active == "on",
                params=params,
            )
        except PermissionError:
            add_flash(
                request,
                "error",
                "Сначала уберите выбор Telegram-аккаунта в настройках источника, затем измените цель и выберите аккаунт заново.",
            )
            return RedirectResponse(back, status_code=303)

    add_flash(request, "success", "Источник обновлён")
    return RedirectResponse(back, status_code=302)


async def _source_detail_data(request: Request, source_id: int) -> dict[str, Any]:
    """The detail page and its dialog share one tenant-safe read path."""
    from app.core.tenant_context import tenant_scope
    from app.models.analysis.ai_analytics import AIAnalytics
    from app.web.tasks import _diagnostics_admin

    is_superuser = False
    filter_tenant_id, _tenants = await tenant_filter_context(request, is_superuser)

    with tenant_scope(bypass=True) if is_superuser else nullcontext():
        source = await Source.objects.filter(id=source_id).select_related("platform", "tenant").first()
        if source is not None and not is_superuser and source.tenant_id != request.state.tenant_id:
            source = None
        if source is None:
            return {"source": None, "filter_tenant_id": filter_tenant_id}
        analytics = await (
            AIAnalytics.objects.filter(source_id=source.id).order_by(AIAnalytics.created_at.desc()).limit(10)
        )
        analytics_count = await (
            AIAnalytics.objects.filter(source_id=source.id).values(func.count(AIAnalytics.id)).scalar(0)
        )

    from app.core.database import async_session_maker

    can_view_legacy_tasks = perms_can(request, "agenttask", "view")
    can_view_canonical_tasks = perms_can(request, "plannertask", "view")
    can_view_tasks = can_view_legacy_tasks or can_view_canonical_tasks
    schedules = []
    canonical_tasks = []
    readiness_tasks = None
    async with async_session_maker() as session:
        identity = await _source_task_identity(session, request)
        hints = await _source_hints(session, [source], can_view_legacy=can_view_legacy_tasks, identity=identity)
        if hints.legacy and can_view_legacy_tasks:
            from app.services.collection.source_deletion import source_schedule_readers

            # Readiness includes all-active schedules. Only explicit links appear in the list.
            readiness_tasks = await source_schedule_readers(
                session, source.tenant_id, source.id, source_is_active=source.is_active, with_readiness=True
            )
            explicit = [task for task in readiness_tasks if task.linked]
            # Only unmapped schedules can be shown under a historical name. Even when
            # a mapping is readable its canonical card is rendered separately below.
            mapped = await _hidden_schedule_ids(session, source.tenant_id, {task.id for task in explicit}, None)
            schedules = [_schedule_view(task) for task in explicit if task.id not in mapped]
        if identity is not None:
            canonical_tasks = await _source_canonical_tasks(session, source.id, identity)
    delete_blocker = hints.blockers.get(source.id)
    is_ready, readiness_hint = await _readiness(
        source,
        readiness_tasks,
        canonical_tasks=canonical_tasks,
    )

    mode_key = (source.params or {}).get("mode", "pull")
    from app.services.social.telegram_modes import is_bot_push

    if getattr(source.platform.platform_type, "db_value", None) == "telegram" and is_bot_push(source.params):
        mode_key = "push"

    recent = [_analysis_row(analysis) for analysis in analytics]
    scores = [row["sentiment"] for row in recent if row["sentiment"] is not None]
    sentiment_label = f"{sum(scores) / len(scores):.2f}" if scores else "—"

    members = await _workspace_members(source.tenant_id)
    member_map = {member.id: member for member in members}
    raw_owner_id = (source.params or {}).get("token_owner")
    owner_id = int(raw_owner_id) if str(raw_owner_id or "").isdigit() else None
    token_owner = member_map.get(owner_id)
    # The credential status below belongs to the owner `resolve_source_owner`
    # picks, which may be the recorded creator rather than `token_owner`. The
    # authorization button must only appear for that same person, otherwise it
    # would authenticate the viewer and leave the shown status unchanged.
    source_owner_id = await resolve_source_owner(source)
    source_owner = member_map.get(source_owner_id) if source_owner_id is not None else None
    if source_owner:
        owner_label = source_owner.username
    elif source_owner_id is not None:
        owner_label = f"Сохранённый участник #{source_owner_id}"
    else:
        owner_label = "Не назначено"
    owner_connection = await source_connection_status(source)

    with tenant_scope(source.tenant_id):
        # Use the per-item attempt ceiling and a single snapshot for both counters.
        exhausted = CollectedItem.analyze_attempts >= CollectedItem.give_up_after_attempts
        queue = await (
            CollectedItem.objects.filter(source_id=source.id)
            .values(
                exhausted,
                func.count(CollectedItem.id),
                func.min(CollectedItem.created_at),
                func.max(CollectedItem.analyze_attempts),
            )
            .group_by(exhausted)
            .rows()
        )
        backlog = {
            stopped: {"count": count, "oldest": human_datetime(oldest), "attempts": attempts}
            for stopped, count, oldest, attempts in queue
        }
        pending_count = sum(item["count"] for item in backlog.values())
        given_up = backlog.get(True, {}).get("count", 0)

    platforms = [
        item
        for item in await _platforms()
        if item.id == source.platform_id or (item.is_active and item.platform_type.db_value in _EDITOR_TYPES)
    ]
    offered = {kind for item in platforms for kind in _EDITOR_TYPES.get(item.platform_type.db_value, ())}
    source_types = [kind for kind in SourceType if kind.db_value in offered or kind == source.source_type]
    return {
        "source": source,
        "filter_tenant_id": filter_tenant_id,
        "mode": _mode_view(mode_key, source.platform.platform_type.db_value),
        "modes": COLLECTION_MODES,
        "mode_labels": _MODE_LABELS,
        "members": members,
        "token_owner": token_owner,
        "source_owner_id": source_owner_id,
        "source_owner": source_owner,
        "orphaned_owner_id": owner_id if owner_id is not None and token_owner is None else None,
        "owner_label": owner_label,
        "owner_connection": owner_connection,
        "schedules": schedules,
        "canonical_tasks": canonical_tasks,
        "can_view_tasks": can_view_tasks,
        "delete_blocker": delete_blocker,
        "can_update": perms_can(request, "source", "update"),
        "can_delete": perms_can(request, "source", "delete"),
        "can_delete_unprocessed": _diagnostics_admin(request),
        "is_superuser": is_superuser,
        "is_ready": is_ready,
        "readiness_hint": readiness_hint,
        "pending_count": pending_count,
        "given_up": given_up,
        "analytics_count": analytics_count,
        "recent_count": len(recent),
        "sentiment_label": sentiment_label,
        "backlog": backlog,
        "can_view_analytics": perms_can(request, "aianalytics", "view"),
        "sentiment_history": [row for row in reversed(recent) if row["sentiment"] is not None],
        "last_checked_label": _last_checked_label(source.last_checked),
        "platforms": platforms,
        "source_types": source_types,
        "source_field_rules": build_source_field_rules(platforms, source_types, COLLECTION_MODES),
        "viewer_id": getattr(getattr(request.state, "web_user", None), "id", None),
    }


@router.get("/{source_id}")
async def source_detail(request: Request, source_id: int):
    """Show source settings, source-level statistics, and linked tasks."""
    return render(
        request,
        "web/source_detail.html",
        section="sources",
        source_back=source_parent(request.query_params.get("return_to")) or "/web/sources",
        source_page=source_parent(request.url.path + ("?" + request.url.query if request.url.query else "")),
        **(await _source_detail_data(request, source_id)),
    )


@router.get("/{source_id}/dialog")
async def source_detail_dialog(request: Request, source_id: int):
    """The same detail body, rendered for the settings/wizard edit modal."""
    data = await _source_detail_data(request, source_id)
    return render(
        request,
        "web/_source_detail_body.html",
        section="sources",
        dialog_view=True,
        **data,
    )


async def _source_has_running_job(source_id: int) -> dict:
    """Whether a collect or analyze job is queued or running for this source.

    Returns ``{"collect": bool, "analyze": bool}`` so the template can show
    the right label — "Сбор…" vs "Анализ…" — instead of a generic "Выполняется".
    """
    from app.models.managers.job_manager import JobManager

    return await JobManager().source_activity(source_id)


def _mode_view(mode_key: str, platform: str = "") -> dict:
    """Describe saved transport without rewriting legacy aliases on a normal edit."""
    if platform == "max":
        label, hint = "Бот MAX", "Чтение сообщений доступно только боту с правами администратора этого чата или канала."
    elif platform == "telegram" and mode_key == "push":
        label, hint = "Через бота", "Бот получает новые сообщения после подключения к чату."
    elif platform == "vk" and mode_key == "api":
        label, hint = "Через сервис", "Для источника сохранён доступ через сервис VK."
    elif mode_key == "user" or platform == "telegram":
        label, hint = "Личный аккаунт", "Для чтения нужен доступ к источнику через подключённый аккаунт."
    else:
        label, hint = "Автоматически", "Способ чтения зависит от платформы, действий задачи и доступных подключений."
    return {"key": mode_key, "label": label, "hint": hint, "is_push": platform == "telegram" and mode_key == "push"}


def _analysis_row(a) -> dict:
    """One analysis row, pre-formatted for the table."""
    from app.services.ai.analysis_render import render_analysis

    display = render_analysis(a.summary_data)
    cost = a.estimated_cost
    return {
        "id": a.id,
        "analysis_date": a.analysis_date.strftime("%d.%m.%Y") if a.analysis_date else "—",
        "main_topics": a.main_topics or [],
        "sentiment": display["sentiment"]["score"],
        "analysis_incomplete": display["coverage"]["incomplete"],
        "llm_model": a.llm_model,
        "cost_usd": float(cost) / 100 if cost is not None else None,
    }


def _schedule_view(task) -> dict:
    """A task as the schedule list needs it."""
    from app.tasks.cron import cron_to_human

    effective = task.effective_active
    return {
        "id": task.id,
        "name": task.name,
        "is_active": task.is_active,
        "effective_active": effective,
        "cron_label": cron_to_human(task.cron_expr),
        "next_run_label": human_datetime(task.next_run_at) if effective else "не запланирован",
    }


def _canonical_schedule_view(task, trigger) -> dict[str, Any]:
    from app.services.planner.canonical_tasks import task_service
    from app.services.workspace.task_hub import STATUS_LABELS
    from app.tasks.cron import cron_to_human

    paused = getattr(task, "paused_at", None) is not None
    is_active = task.status in {"todo", "in_progress"} and not paused
    status_label = "На паузе" if paused else STATUS_LABELS.get(task.status, task.status)
    cron_expr = (trigger.cron_expression or "").strip() if trigger is not None else ""
    cron_label = cron_to_human(cron_expr) if cron_expr and cron_expr != "@once" else ""
    if trigger is None:
        schedule = "Без расписания"
    elif trigger.enabled:
        next_run = human_datetime(trigger.next_due_at, empty="не запланирован")
        schedule = f"{cron_label or 'По расписанию'} · Следующий запуск {next_run}"
    else:
        schedule = f"{cron_label or 'По расписанию'} (пауза)"
    return {
        "id": task.id,
        "name": task_service.project(task).title,
        "href": f"/web/tasks/{task.id}",
        "effective_active": bool(is_active and trigger is not None and trigger.enabled),
        "caption": f"{status_label} · {schedule}",
    }


def _visible_source_tasks(keys, identity):
    from sqlalchemy import select

    from app.models.planner import Task
    from app.services.planner.canonical_tasks import task_service

    tenant_id, actor_id, role = identity
    return (
        select(Task)
        .join(keys, keys.c.reader_id == Task.id)
        .where(Task.tenant_id == tenant_id, Task.id > 0, task_service.visibility(actor_id, role))
        .order_by(Task.id.desc())
    )


async def _source_canonical_tasks(session, source_id: int, identity):
    from sqlalchemy import select

    from app.models.planner import TaskTrigger
    from app.services.collection.source_deletion import current_source_reader_keys

    tenant_id = identity[0]
    keys = await current_source_reader_keys(session, tenant_id, [source_id])
    rows = list(await session.scalars(_visible_source_tasks(keys, identity)))
    if not rows:
        return []
    triggers = {
        trigger.task_id: trigger
        for trigger in await session.scalars(
            select(TaskTrigger).where(
                TaskTrigger.tenant_id == tenant_id,
                TaskTrigger.task_id.in_([row.id for row in rows]),
            )
        )
    }
    return [_canonical_schedule_view(row, triggers.get(row.id)) for row in rows]


def _last_checked_label(last_checked) -> str:
    return human_datetime(last_checked, empty="не проверялся")


def _stale_window_hours() -> int:
    """Configured freshness window for an active source, in hours."""
    from app.core.config import settings

    return int(getattr(settings, "SOURCE_STALE_HOURS", 24))


async def _stale_sources_summary(request: Request, sources: list) -> dict | None:
    """Stale subset of the rows this page renders, or None without `source.view`.

    `SourceManager.get_sources_for_monitoring` is the one staleness predicate —
    active, and never checked or checked before `SOURCE_STALE_HOURS` — so the
    page cannot drift from what the rest of the system calls "needs
    monitoring". It answers for the whole visible tenant, so its ids are
    intersected with the rendered rows: a superuser page counts the sources it
    actually lists, not every workspace's.

    A source that was never checked is counted and named separately. Filing it
    under "stale" would claim a check that never happened; calling it "fresh"
    because there is no timestamp to compare is the opposite lie.

    Task-owned query lanes (`owner_task_id`) are left out: their runs follow the
    owning task's schedule, so a paused or weekly task cannot raise a 24h alert
    here. Lanes stay visible on the page itself.
    """
    if not perms_can(request, "source", "view"):
        return None

    from app.models.managers.source_manager import SourceManager

    hours = _stale_window_hours()
    ordinary = [row for row in sources if getattr(row, "owner_task_id", None) is None]
    stale_ids = {row.id for row in await SourceManager().get_sources_for_monitoring(hours_since_check=hours)}
    rows = [row for row in ordinary if row.id in stale_ids]
    active_total = sum(1 for row in ordinary if row.is_active)
    never_ids = frozenset(row.id for row in rows if row.last_checked is None)
    return {
        "hours": hours,
        "count": len(rows),
        "active_total": active_total,
        "never": len(never_ids),
        "ids": frozenset(row.id for row in rows),
        "never_ids": never_ids,
    }


# How many collect runs to scan for a source's history. Deep enough to show a
# weekly rhythm; the SQLAdmin queue is the place to debug the schedule
# itself, so this is a history strip, not a log viewer.
# Raw items shown per unanalysed run in «Что собрано». Enough to recognise what
# came back without turning the history table into a wall of text; the permalink
# next to each line is the way to read the rest.


async def _readiness(source, schedules, *, canonical_tasks=()) -> tuple[bool, str]:
    """Why nothing is coming out of this source — or True when nothing is wrong.

    The reasons are ordered as an operator would hit them, so the hint names
    the first thing to fix instead of listing candidates. A missing personal
    token comes first among the *collection* reasons: without it the source can
    only be read with the community token, which is exactly the case where it
    looks alive but silently returns nothing.
    """
    if not source.is_active:
        return False, "Источник выключен — сбор по нему не идёт."
    if not any(task["effective_active"] for task in canonical_tasks):
        legacy_active = any(task.effective_active for task in schedules or ())
        if canonical_tasks and not legacy_active:
            return False, "Есть связанные задачи, но нет активного расписания сбора."
        if schedules is not None and not legacy_active:
            if not schedules:
                return False, "Ни одна задача не ссылается на этот источник — сбор не запускается."
            if not any(task.is_active for task in schedules):
                return False, "Все задачи по этому источнику на паузе."
            return False, "Задачи не выполняются: проверьте, что назначенный сценарий активен."
    from app.services.social.connections import _platform_key
    from app.services.social.telegram_modes import is_bot_push

    if (source.params or {}).get("mode", "pull") == "push" or (
        _platform_key(source) == "telegram" and is_bot_push(source.params)
    ):
        # Nothing to schedule: pushes arrive on the channel listener's own.
        return False, "Push-источник наполняет канал Telegram — проверьте, что бот подключён."

    # An L2 source whose owner never authorized reads as "collected, empty"
    # forever; saying so here is cheaper than discovering it in a digest.
    status = await source_connection_status(source)
    if status is not None and status.needs_action:
        if status.platform == "max":
            return False, status.detail
        return False, f"{status.label}: {status.detail.lower()} — личный доступ нужен для сбора."
    return True, ""


@router.post("/{source_id}/delete-unprocessed")
async def source_delete_unprocessed(
    request: Request,
    source_id: int,
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
    return_to: str = Form(""),
):
    """Remove raw staged content for one source; analytics remain unchanged."""
    back = (return_to and source_parent(return_to)) or f"/sources/{source_id}"
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    from app.web.tasks import _diagnostics_admin

    if not _diagnostics_admin(request):
        add_flash(request, "error", "Удалять необработанный контент может только администратор")
        return RedirectResponse(back, status_code=302)

    active_tenant_id = action_tenant_id(request, tenant_id)
    if type(active_tenant_id) is not int or active_tenant_id <= 0:
        add_flash(request, "error", "Не удалось определить workspace источника")
        return RedirectResponse("/sources", status_code=302)

    from app.core.database import new_session
    from app.core.tenant_context import tenant_scope
    from app.models.managers.job_manager import JobManager

    session = new_session()
    try:
        with tenant_scope(active_tenant_id):
            async with session.begin():
                # Serialize with source-job admission. The active-job check and
                # delete share one transaction so queued work cannot race cleanup.
                await JobManager.lock_source_admission(session, active_tenant_id)
                source = await Source.objects.get(id=source_id, tenant_id=active_tenant_id, session=session)
                if source is None:
                    add_flash(request, "error", "Источник не найден")
                    return RedirectResponse("/sources", status_code=302)
                running = await _source_has_running_job(source_id)
                if running["collect"] or running["analyze"]:
                    add_flash(
                        request, "info", "Нельзя удалить контент, пока сбор или анализ ожидает запуска или выполняется"
                    )
                    return RedirectResponse(back, status_code=302)
                deleted = await CollectedItem.objects.delete_unprocessed_for_source(
                    session, source_id, active_tenant_id
                )
    finally:
        await session.close()

    if deleted:
        add_flash(request, "success", f"Удалено необработанных записей: {deleted}")
    else:
        add_flash(request, "info", "Необработанного контента для удаления нет")
    return RedirectResponse(back, status_code=302)


@router.post("/{source_id}/delete-review")
async def source_delete_review(
    request: Request,
    source_id: int,
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
):
    from app.core.database import async_session_maker
    from app.core.tenant_context import tenant_scope
    from app.services.collection.source_delete_review import blocked_message, reviewed_source_delete
    from app.services.collection.source_deletion import SourceDeleteBlocked, SourceDeleteScopeError

    headers = {"Cache-Control": "no-store"}
    if not ensure_csrf(request, token) or guard_web(request, "source", "delete", back="/sources") is not None:
        return JSONResponse({"error": "Обновите страницу и проверьте доступ."}, status_code=403, headers=headers)
    tenant = action_tenant_id(request, tenant_id)
    try:
        with tenant_scope(tenant):
            async with async_session_maker() as session, session.begin():
                result = await reviewed_source_delete(session, source_id=source_id, tenant_id=tenant)
    except (PermissionError, SourceDeleteScopeError):
        return JSONResponse(
            {"error": "Не удалось проверить доступ и связи источника."}, status_code=403, headers=headers
        )
    if result is None:
        return JSONResponse({"error": "Источник не найден"}, status_code=404, headers=headers)
    if isinstance(result, SourceDeleteBlocked):
        return JSONResponse({"error": blocked_message(result)}, status_code=409, headers=headers)
    return JSONResponse({"message": result.message(), "confirmation": result.sign()}, headers=headers)


@router.post("/{source_id}/delete")
async def source_delete(
    request: Request,
    source_id: int,
    token: str = Form("", alias="_csrf"),
    tenant_id: int | None = Form(default=None),
    return_to: str = Form(""),
    confirmation: str = Form(""),
):
    parent = source_parent(return_to, after_delete=True)
    list_back = parent or "/sources"
    detail_back = parent or f"/sources/{source_id}"
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(list_back, status_code=302)

    tenant_id = action_tenant_id(request, tenant_id)

    denied = guard_web(request, "source", "delete", back=list_back)
    if denied is not None:
        return denied

    from app.core.database import new_session
    from app.core.tenant_context import tenant_scope
    from app.services.collection.source_delete_review import blocked_message, reviewed_source_delete
    from app.services.collection.source_deletion import SourceDeleteBlocked, SourceDeleteScopeError

    session = new_session()
    try:
        with tenant_scope(tenant_id):
            async with session.begin():
                removal = await reviewed_source_delete(
                    session, source_id=source_id, tenant_id=tenant_id, confirmation=confirmation
                )
                if isinstance(removal, SourceDeleteBlocked) and removal.blocking_tasks:
                    if not perms_can(request, "agenttask", "view") or await _hidden_schedule_ids(
                        session,
                        tenant_id,
                        {task.task_id for task in removal.blocking_tasks},
                        await _source_task_identity(session, request),
                    ):
                        add_flash(request, "error", blocked_message(removal))
                        return RedirectResponse(detail_back, status_code=302)
    except PermissionError:
        add_flash(request, "error", "Проверьте доступ к источнику.")
        return RedirectResponse(list_back, status_code=302)
    except SourceDeleteScopeError:
        add_flash(
            request,
            "error",
            "Не удалось проверить связи задач источника; проверьте или удалите связанную задачу перед удалением источника",
        )
        return RedirectResponse(detail_back, status_code=302)
    finally:
        await session.close()

    if isinstance(removal, SourceDeleteBlocked):
        if removal.hold:
            add_flash(request, "error", blocked_message(removal))
        if removal.in_task_plan:
            add_flash(request, "error", _PLAN_BLOCKER)
        if removal.active_tasks:
            ids = ", ".join(f"№{task.task_id}" for task in removal.active_tasks)
            if len(removal.active_tasks) == 1:
                add_flash(request, "error", f"Источник используется активной задачей {ids} — удалите его в задаче")
            else:
                add_flash(request, "error", f"Источник используется активными задачами {ids} — удалите их в задачах")
        if removal.last_source_tasks:
            names = ", ".join(f"«{task.name}»" for task in removal.last_source_tasks)
            if len(removal.last_source_tasks) == 1:
                add_flash(
                    request,
                    "error",
                    f"Источник — единственный у задачи {names}: выберите ей другой источник "
                    "или удалите задачу, прежде чем удалять источник",
                )
            else:
                add_flash(
                    request,
                    "error",
                    f"Источник — единственный у задач {names}: выберите им другие источники "
                    "или удалите эти задачи, прежде чем удалять источник",
                )
        return RedirectResponse(detail_back, status_code=302)

    if removal is None:
        add_flash(request, "error", "Источник не найден")
        return RedirectResponse(list_back, status_code=302)

    add_flash(request, "success", f"Источник '{removal.name}' удалён вместе с его аналитикой")
    return RedirectResponse(_dialog_delete_target(list_back, source_id), status_code=302)
