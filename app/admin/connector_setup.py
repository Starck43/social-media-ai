"""Catalog-driven connector setup and layered diagnosis for operators (P22-T09).

One read-only page answers "which layer is missing?" per installed service and
per account: deployment installation, the signed-in actor's account, and the
workspace binding. It never renders a credential value, length, prefix, login or
configuration; deployment keys only report ``configured``/``missing``.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from fastapi import HTTPException
from sqladmin import BaseView, expose
from starlette.requests import Request

from app.core.config import settings
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.integrations.catalog.task_capabilities import CAPABILITIES
from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections
from app.services.social.connector_authorizations import connector_authorizations
from app.types import PlatformType

DEPLOYMENT_KEYS: dict[str, tuple[str, ...]] = {
    "vk": ("VK_APP_ID", "VK_SERVICE_KEY"),
    "telegram": ("TELEGRAM_BOT_TOKEN", "TELEGRAM_API_ID", "TELEGRAM_API_HASH"),
}

SERVICE_LABELS = {
    "bitrix24": "Битрикс24",
    "vk": "ВКонтакте",
    "telegram": "Телеграм",
    "yandex_mail": "Яндекс Почта",
    "mailru_mail": "Почта Mail.ru",
    "gmail": "Gmail",
    "custom_mail": "Почта (IMAP)",
    "yandex_disk": "Яндекс Диск",
    "mailru_cloud": "Облако Mail.ru",
    "local_gateway": "Локальный коннектор",
}

ACTIVATION = {
    "vk": "Задайте VK_APP_ID и VK_SERVICE_KEY в .env, перезапустите сервис, затем включите платформу VK.",
    "telegram": "Для бота задайте TELEGRAM_BOT_TOKEN. Для личного входа зарегистрируйте приложение на my.telegram.org/apps и задайте TELEGRAM_API_ID и TELEGRAM_API_HASH в .env. Перезапустите сервис.",
}
ACTIVATION_DEFAULT = "Подключение создаётся в рабочем пространстве оператором с правом на источники."

ROTATION = {
    "deployment": "Заменить значение в .env и перезапустить сервис. Действует на все пространства; в задачи не копируется.",
    "platform": "Изменить несекретные параметры платформы в админке; секреты в params не хранятся.",
    "workspace": "Обновить секрет в настройках подключения рабочего пространства.",
    "personal": "Повторный вход личной авторизации в приложении; прежняя сессия отзывается.",
}

LAYER_LABELS = {
    "installation_missing": "Не настроена установка",
    "account_revoked": "Аккаунт отозван или требует входа",
    "binding_unavailable": "Привязка к пространству недоступна",
    "ok": "Готово",
}
LAYER_REMEDY = {
    "installation_missing": "Администратор развёртывания: ключи в .env и запись платформы.",
    "account_revoked": "Владелец аккаунта: повторный вход в подключениях.",
    "binding_unavailable": "Оператор пространства: выдать или вернуть разрешение для пространства.",
    "ok": "—",
}
LAYER_MUTABLE_BY = {
    "installation_missing": "Только .env и «Платформа» (несекретные поля); значения в админке не показываются.",
    "account_revoked": "Личные подключения / настройки пространства; не админская форма модели.",
    "binding_unavailable": "Разрешения пространства в приложении; не админская форма модели.",
    "ok": "—",
}
BAD_ACCOUNT_STATES = frozenset({"reauth", "revoked", "error", "disabled"})
ACCOUNT_STATES = frozenset({"active", "verified", "unverified"})


def diagnose_layer(*, installation_ok: bool, account_state: str | None, binding_active: bool | None) -> str:
    """Name the first missing layer, outermost first."""
    if not installation_ok:
        return "installation_missing"
    if account_state in BAD_ACCOUNT_STATES or account_state not in ACCOUNT_STATES:
        return "account_revoked"
    if binding_active is False:
        return "binding_unavailable"
    return "ok"


def _layer(layer: str) -> dict[str, str]:
    return {
        "layer": layer,
        "layer_label": LAYER_LABELS[layer],
        "remedy": LAYER_REMEDY[layer],
        "mutable_by": LAYER_MUTABLE_BY[layer],
    }


def _platform_state(platform: Any) -> str:
    if platform is None:
        return "missing"
    return "active" if getattr(platform, "is_active", False) else "inactive"


def service_keys(provider: str) -> tuple[str, ...]:
    """Catalog keys first, then the documented deployment keys, without duplicates."""
    keys = [k for cap in CAPABILITIES.values() if cap.provider == provider for k in cap.installation_keys]
    return tuple(dict.fromkeys([*keys, *DEPLOYMENT_KEYS.get(provider, ())]))


def installation_ok(provider: str, platforms: dict[Any, Any], config: Any | None = None) -> bool:
    config = settings if config is None else config
    keys = service_keys(provider)
    if any(not getattr(config, key, None) for key in keys):
        return False
    platform_type = _platform_type(provider)
    return platform_type is None or _platform_state(platforms.get(platform_type)) == "active"


def _platform_type(provider: str) -> PlatformType | None:
    for cap in CAPABILITIES.values():
        if cap.provider == provider and cap.platform_type is not None:
            return cap.platform_type
    return None


def installed_services(config: Any, platforms: dict[Any, Any]) -> list[dict[str, Any]]:
    """One allowlisted row per catalog provider; deployment keys show presence only."""
    grouped: OrderedDict[str, list[tuple[str, Any]]] = OrderedDict()
    for capability_id, cap in CAPABILITIES.items():
        grouped.setdefault(cap.provider, []).append((capability_id, cap))
    rows = []
    for provider, entries in grouped.items():
        deployment = [
            {"key": key, "status": "configured" if getattr(config, key, None) else "missing"}
            for key in service_keys(provider)
        ]
        platform_type = _platform_type(provider)
        platform_state = _platform_state(platforms.get(platform_type)) if platform_type is not None else None
        missing = [f"{item['key']}" for item in deployment if item["status"] == "missing"]
        if platform_state in {"missing", "inactive"}:
            missing.append(f"platform:{platform_state}")
        fields = [
            {"field": item["key"], "owner": "deployment", "secret": True, "rotation": ROTATION["deployment"]}
            for item in deployment
        ]
        if platform_type is not None:
            fields.append(
                {"field": "Platform.params", "owner": "platform", "secret": False, "rotation": ROTATION["platform"]}
            )
        fields.append(
            {
                "field": "account",
                "owner": "personal" if any(c.pin_kind.value == "grant" for _, c in entries) else "workspace",
                "secret": True,
                "rotation": ROTATION[
                    "personal" if any(c.pin_kind.value == "grant" for _, c in entries) else "workspace"
                ],
            }
        )
        rows.append(
            {
                "provider": provider,
                "label": SERVICE_LABELS.get(provider, provider),
                "deployment": deployment,
                "platform": platform_state,
                "missing": missing,
                "activation": ACTIVATION.get(provider, ACTIVATION_DEFAULT),
                "fields": fields,
                "methods": [
                    {
                        "capability": capability_id,
                        "method": cap.method or "—",
                        "direction": cap.direction.value,
                        "kind": cap.kind.value,
                    }
                    for capability_id, cap in entries
                ],
            }
        )
    return rows


def account_diagnostics(
    accounts: list[dict], connections: list[dict], grants: list[dict], *, platforms: dict[Any, Any], workspace: bool
) -> list[dict[str, Any]]:
    """Per-account layer diagnosis, re-projected to ids, labels and layer text only."""
    active_by_auth: dict[Any, bool] = {}
    for grant in grants:
        active_by_auth[grant["authorization_id"]] = active_by_auth.get(grant["authorization_id"], False) or bool(
            grant["is_active"]
        )
    rows = []
    telegram_ok = installation_ok("telegram", platforms)
    for row in accounts:
        binding = active_by_auth.get(row["authorization_id"], False) if workspace else None
        layer = diagnose_layer(installation_ok=telegram_ok, account_state=row["state"], binding_active=binding)
        rows.append({"kind": "personal", "id": row["authorization_id"], "label": "Телеграм", **_layer(layer)})
    for row in connections:
        provider = row.get("provider_id") or ""
        state = "active" if row["state"] in {"verified", "unverified"} else row["state"]
        ok = installation_ok(provider, platforms) if provider in DEPLOYMENT_KEYS else True
        layer = diagnose_layer(installation_ok=ok, account_state=state, binding_active=True)
        rows.append({"kind": "workspace", "id": row["id"], "label": row["label"], **_layer(layer)})
    return rows


async def _platforms() -> dict[Any, Any]:
    from app.models import Platform

    try:
        rows = await Platform.objects.all().all()
    except Exception:  # noqa: BLE001 - an unreadable registry is reported as missing, never as a 500
        return {}
    return {row.platform_type: row for row in rows}


class ConnectorSetupAdmin(BaseView):
    """Read-only setup view per installed service; secrets never render."""

    name = "Настройка подключений"
    name_plural = "Настройка подключений"
    icon = "fa fa-plug"
    category = "Пользователи и доступ"
    category_icon = "fa fa-users"

    def is_accessible(self, request: Request) -> bool:
        actor = getattr(request.state, "admin_user", None)
        return bool(actor and actor.is_active and actor.has_admin_access())

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/connector-setup", methods=["GET"])
    async def connector_setup(self, request: Request):
        if not self.is_accessible(request):
            raise HTTPException(403, "Доступ к подключениям запрещён")
        actor = request.state.admin_user
        if type(actor.id) is not int or actor.id <= 0:
            raise HTTPException(403, "Доступ к подключениям запрещён")
        try:
            with tenant_scope():
                accounts = await connector_authorizations.list_personal(actor_id=actor.id)
        except ConnectionDenied:
            raise HTTPException(403, "Доступ к подключениям запрещён") from None

        tenant_id = current_tenant_id()
        if is_bypass():
            raw = request.session.get("app_tenant_id")
            try:
                tenant_id = int(raw) if raw is not None and not isinstance(raw, bool) else None
            except (TypeError, ValueError):
                tenant_id = None
        connections: list[dict] = []
        grants: list[dict] = []
        workspace_available = False
        if type(tenant_id) is int and tenant_id > 0:
            try:
                with tenant_scope(tenant_id):
                    connections, _ = await workspace_connections.list_for_actor(tenant_id=tenant_id, actor_id=actor.id)
                workspace_available = True
            except ConnectionDenied:
                pass
            if workspace_available:
                try:
                    with tenant_scope(tenant_id):
                        grants = await connector_authorizations.list_grants(tenant_id=tenant_id, actor_id=actor.id)
                except ConnectionDenied:
                    grants = []
        from app.services.connections.provider_oauth import (
            MAILRU_MAIL_CALLBACK_PATH,
            SLACK_CALLBACK_PATH,
            YANDEX_CALENDAR_CALLBACK_PATH,
            YANDEX_MAIL_CALLBACK_PATH,
            mailru_mail_oauth_configured,
            slack_oauth_configured,
            yandex_calendar_oauth_configured,
            yandex_mail_oauth_configured,
        )
        from app.services.file_workspace.yandex_oauth import CALLBACK_PATH, oauth_configured
        from app.web.source_connect import google_calendar_oauth_configured

        platforms = await _platforms()
        response = await self.templates.TemplateResponse(
            request,
            "sqladmin/connector_setup.html",
            {
                "title": self.name,
                "model_view": self,
                "quick_login": [
                    ("Яндекс Диск", "yandex_disk", oauth_configured(), CALLBACK_PATH),
                    ("Яндекс Почта", "yandex_mail", yandex_mail_oauth_configured(), YANDEX_MAIL_CALLBACK_PATH),
                    ("Почта Mail.ru", "mailru_mail", mailru_mail_oauth_configured(), MAILRU_MAIL_CALLBACK_PATH),
                    (
                        "Google Календарь",
                        "google_calendar",
                        google_calendar_oauth_configured(),
                        "/settings/oauth/google_calendar/callback",
                    ),
                    (
                        "Яндекс Календарь",
                        "yandex_calendar",
                        yandex_calendar_oauth_configured(),
                        YANDEX_CALENDAR_CALLBACK_PATH,
                    ),
                    ("Slack", "slack", slack_oauth_configured(), SLACK_CALLBACK_PATH),
                ],
                "services": installed_services(settings, platforms),
                "diagnostics": account_diagnostics(
                    accounts, connections, grants, platforms=platforms, workspace=workspace_available
                ),
                "workspace_available": workspace_available,
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response
