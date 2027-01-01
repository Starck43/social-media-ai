"""Versioned connector form contracts; importing this package performs no I/O.

WORKSPACE_PROVIDERS owns the generic mail form. Provider-specific flows such
as 1C use their own authorization, forms and network policy; a descriptor alone
never grants network access.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Mapping

CATALOG_VERSION = 1  # Saved mail contract remains compatible.
PRESENTATION_VERSION = 1


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"
    required: bool = True
    hint: str = ""
    example: str = ""


@dataclass(frozen=True)
class Method:
    id: str
    label: str
    fields: tuple[Field, ...]
    hint: str = ""


@dataclass(frozen=True)
class OAuthMethod(Method):
    """Provider-neutral OAuth 2.0 authorization-code + PKCE descriptor (P13-T08).

    Client credentials (`client_config_keys`) come exclusively from deployment
    configuration, never from user form input. A global application (P14-T05)
    leaves them empty and resolves credentials from the operator's secret source.
    """

    authorize_url: str = ""
    token_url: str = ""
    scopes: tuple[str, ...] = ()
    pkce: bool = True
    redirect_path: str = ""
    client_config_keys: tuple[str, str] = ("", "")
    revoke_url: str = ""
    allowed_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Provider:
    id: str
    platform: str
    label: str
    methods: tuple[Method, ...]
    # Configuration defaults are immutable, non-secret, and not an indication
    # of a working adapter or permission to connect to arbitrary hosts.
    defaults: tuple[tuple[str, str | int | bool], ...] = ()
    source_url: str = ""
    description: str = ""
    category: str = ""
    category_key: str = ""
    icon_asset: str = ""
    availability: str = "unavailable"  # personal | mail_check | workspace_health | unavailable
    capabilities: tuple[str, ...] = ()
    setup_hint: str = ""
    auth_protocol: str = ""
    auth_type: str = ""
    api_base_url: str = ""
    api_version: str | None = None
    oauth_base_url: str | None = None
    oauth_token_url: str | None = None
    data_boundary: str = "cloud"
    correspondence: bool = False


_MAIL_FIELDS = (
    Field("account_login", "Адрес электронной почты", kind="email", example="name@example.com"),
    Field(
        "app_password",
        "Пароль приложения",
        kind="secret",
        hint="Создайте отдельный пароль для почтового приложения. Основной пароль от почты не подходит.",
    ),
)

_CUSTOM_MAIL_FIELDS = (
    Field("account_login", "Адрес электронной почты", kind="email", example="name@example.com"),
    Field(
        "app_password",
        "Пароль приложения",
        kind="secret",
        hint="Используйте отдельный пароль приложения или пароль внешнего клиента.",
    ),
)


MAILRU = Provider(
    id="mailru_mail",
    platform="email",
    label="Почта Mail.ru",
    methods=(
        Method(
            "app_password",
            "Пароль приложения",
            _MAIL_FIELDS,
            hint="Почта → Настройки → Безопасность → Пароли для внешних приложений. Выберите доступ к Почте, не к Облаку.",
        ),
    ),
    defaults=(
        ("imap_host", "imap.mail.ru"),
        ("imap_port", 993),
        ("imap_tls", True),
        ("smtp_host", "smtp.mail.ru"),
        ("smtp_port", 465),
        ("smtp_tls", True),
        ("send_enabled", False),
    ),
    source_url="https://help.mail.ru/mail/login/mailer",
)

YANDEX_MAIL = Provider(
    id="yandex_mail",
    platform="email",
    label="Яндекс Почта",
    methods=(
        Method(
            "app_password",
            "Пароль приложения",
            _MAIL_FIELDS,
            hint="В настройках почты разрешите доступ по IMAP и паролям приложений.",
        ),
    ),
    defaults=(
        ("imap_host", "imap.yandex.ru"),
        ("imap_port", 993),
        ("imap_tls", True),
        ("smtp_host", "smtp.yandex.ru"),
        ("smtp_port", 465),
        ("smtp_tls", True),
        ("send_enabled", False),
    ),
    source_url="https://yandex.ru/support/yandex-360/customers/mail/ru/mail-clients/others",
)

GMAIL = Provider(
    id="gmail",
    platform="email",
    label="Gmail",
    methods=(
        Method(
            "app_password",
            "Пароль приложения",
            _MAIL_FIELDS,
            hint="Включите двухэтапную проверку Google и создайте пароль приложения для Почты.",
        ),
    ),
    defaults=(
        ("imap_host", "imap.gmail.com"),
        ("imap_port", 993),
        ("imap_tls", True),
        ("smtp_host", "smtp.gmail.com"),
        ("smtp_port", 465),
        ("smtp_tls", True),
        ("send_enabled", False),
    ),
    source_url="https://support.google.com/accounts/answer/185833",
)

CUSTOM_MAIL = Provider(
    id="custom_mail",
    platform="email",
    label="Другой почтовый сервис",
    methods=(Method("app_password", "IMAP/SMTP", _CUSTOM_MAIL_FIELDS),),
    defaults=(
        ("imap_port", 993),
        ("imap_tls", True),
        ("smtp_port", 465),
        ("smtp_tls", True),
        ("send_enabled", False),
    ),
)

VK = Provider(
    id="vk",
    platform="vk",
    label="ВКонтакте",
    methods=(
        Method("oauth", "Войти через VK ID", ()),
        Method("user_token", "Личный токен", (Field("user_token", "Личный токен VK", kind="secret"),)),
    ),
)

TELEGRAM = Provider(
    id="telegram",
    platform="telegram",
    label="Telegram",
    methods=(Method("session", "Сессия MTProto", (Field("session", "Сессия Telegram", kind="secret"),)),),
)

YANDEX_DISK = Provider(
    id="yandex_disk",
    platform="yandex_disk",
    label="Яндекс.Диск",
    methods=(Method("oauth_token", "OAuth-токен", (Field("oauth_token", "OAuth-токен Яндекс.Диска", kind="secret"),)),),
)

MAILRU_CLOUD = Provider(
    id="mailru_cloud",
    platform="mailru_cloud",
    label="Облако Mail.ru",
    methods=(
        Method(
            "webdav_password",
            "Пароль приложения WebDAV",
            (
                Field("account_login", "Адрес электронной почты", kind="email"),
                Field("webdav_password", "Пароль приложения WebDAV", kind="secret"),
            ),
        ),
    ),
)

# Presentation is code-owned. A descriptor, field schema or icon does not
# authorize a connection or implement a transport. Availability describes the
# existing route, not health, account permissions or future capabilities.
BITRIX24_OAUTH_METHOD = OAuthMethod(
    id="oauth2",
    label="OAuth 2.0 (Локальное приложение портала)",
    fields=(Field("portal_domain", "Домен портала Битрикс24", example="company.bitrix24.ru"),),
    authorize_url="https://oauth.bitrix.info/oauth/authorize/",
    token_url="https://oauth.bitrix.info/oauth/token/",
    revoke_url="https://oauth.bitrix.info/oauth/revoke/",
    scopes=("crm", "user"),
    pkce=True,
    redirect_path="/settings/oauth/bitrix24/callback",
    # P14-T05: a global application's credentials come from the operator's secret source
    # (`app.integrations.oauth.credentials`), never from deployment settings.
    allowed_hosts=(
        "oauth.bitrix.info",
        "*.bitrix24.ru",
        "*.bitrix24.by",
        "*.bitrix24.kz",
        "*.bitrix24.com",
        "*.bitrix24.eu",
        "*.bitrix24.de",
    ),
)

BITRIX24 = Provider(
    "bitrix24",
    "bitrix24",
    "Битрикс24 CRM",
    (
        BITRIX24_OAUTH_METHOD,
        Method("webhook_secret", "Входящий вебхук", (Field("webhook_secret", "Вебхук", kind="secret"),)),
    ),
)
ONEC = Provider(
    "onec",
    "onec",
    "1С:Предприятие OData",
    (
        Method(
            "odata_credentials",
            "Учётные данные OData",
            (Field("login", "Логин"), Field("password", "Пароль", kind="secret")),
        ),
        Method(
            "odata_write_credentials",
            "Учётные данные OData (запись с подтверждением)",
            (Field("login", "Логин"), Field("password", "Пароль", kind="secret")),
        ),
    ),
)
LOCAL_GATEWAY = Provider(
    "local_gateway",
    "local_gateway",
    "Локальный шлюз",
    (Method("mtls_fingerprint", "Отпечаток сертификата", (Field("mtls_fingerprint", "Отпечаток сертификата"),)),),
)

VK = replace(
    VK,
    description="Сбор закрытых сообществ и личной стены, где токен сообщества бессилен",
    category="Социальная платформа",
    category_key="social",
    correspondence=True,
    icon_asset="icons/providers/vk.svg",
    availability="personal",
    capabilities=("personal_access",),
    setup_hint="Можно вставить личный токен вручную, но он не продлевается — OAuth надёжнее.",
    auth_protocol="VK ID OAuth 2.1 PKCE",
    auth_type="oauth",
    api_base_url="https://api.vk.com/method",
    api_version="5.199",
    oauth_base_url="https://id.vk.ru",
    oauth_token_url="https://id.vk.ru/oauth2/auth",
    data_boundary="cloud",
)
TELEGRAM = replace(
    TELEGRAM,
    description="Чтение закрытых чатов и истории, куда бот не добавлен",
    category="Мессенджер / MTProto",
    category_key="social",
    correspondence=True,
    icon_asset="icons/providers/telegram.svg",
    availability="personal",
    capabilities=("personal_access",),
    setup_hint="Нужен api_id и api_hash с my.telegram.org и файл сессии.",
    auth_protocol="MTProto Session / Bot API",
    auth_type="bot",
    api_base_url="https://api.telegram.org",
    data_boundary="cloud",
)
MAILRU = replace(
    MAILRU,
    description="Настройка ящика и проверка входа по IMAP.",
    category="Почтовый коннектор",
    category_key="mail",
    correspondence=True,
    icon_asset="icons/providers/mailru-mail.svg",
    availability="mail_check",
    capabilities=("save_configuration", "imap_login_check"),
    setup_hint="Создайте отдельный пароль приложения для Почты.",
    auth_protocol="IMAP TLS",
    auth_type="imap_smtp",
    api_base_url="https://imap.mail.ru",
    data_boundary="company",
)
YANDEX_MAIL = replace(
    YANDEX_MAIL,
    description="Настройка ящика и проверка входа по IMAP.",
    category="Почтовый коннектор",
    category_key="mail",
    correspondence=True,
    icon_asset="icons/providers/yandex-mail.svg",
    availability="mail_check",
    capabilities=("save_configuration", "imap_login_check"),
    setup_hint="Разрешите IMAP и создайте пароль приложения.",
    auth_protocol="IMAP TLS",
    auth_type="imap_smtp",
    api_base_url="https://imap.yandex.ru",
    data_boundary="company",
)
GMAIL = replace(
    GMAIL,
    description="Настройка Gmail и проверка входа по IMAP.",
    category="Почтовый коннектор",
    category_key="mail",
    correspondence=True,
    icon_asset="icons/providers/gmail.svg",
    availability="mail_check",
    capabilities=("save_configuration", "imap_login_check"),
    setup_hint="Включите IMAP в Gmail и используйте пароль приложения.",
    auth_protocol="IMAP TLS",
    auth_type="imap_smtp",
    api_base_url="https://imap.gmail.com",
    data_boundary="company",
)
CUSTOM_MAIL = replace(
    CUSTOM_MAIL,
    description="Подключение почтового сервиса по IMAP через TLS; адрес сервера определяется по домену ящика.",
    category="Почтовый коннектор",
    category_key="mail",
    correspondence=True,
    icon_asset="icons/providers/custom-mail.svg",
    availability="mail_check",
    capabilities=("save_configuration", "imap_login_check"),
    setup_hint="Для нестандартного сервера используйте домен, для которого доступен адрес imap.<домен>.",
    auth_protocol="IMAP TLS",
    auth_type="imap_smtp",
    api_base_url="https://imap.yandex.ru",
    data_boundary="company",
)
YANDEX_DISK = replace(
    YANDEX_DISK,
    description="Подключение папки Яндекс.Диска для просмотра списка файлов.",
    category="Облачный диск и документы",
    category_key="cloud_drive",
    icon_asset="icons/providers/yandex-disk.svg",
    setup_hint="Войдите через Яндекс или используйте личный токен на чтение.",
    auth_protocol="OAuth 2.0",
    auth_type="oauth_webdav",
    api_base_url="https://cloud-api.yandex.net/v1/disk",
    data_boundary="cloud",
    source_url="https://yandex.ru/dev/disk/rest/",
)
MAILRU_CLOUD = replace(
    MAILRU_CLOUD,
    description="Подключение папки Облака Mail.ru для просмотра списка файлов.",
    category="Облачный диск и документы",
    category_key="cloud_drive",
    icon_asset="icons/providers/mailru-cloud.svg",
    setup_hint="Войдите с паролем внешнего приложения.",
    auth_protocol="WebDAV",
    auth_type="webdav_app_password",
    api_base_url="https://webdav.cloud.mail.ru",
    data_boundary="cloud",
    source_url="https://id.mail.ru/security",
)
BITRIX24 = replace(
    BITRIX24,
    description="Синхронизация с Битрикс24 пока не реализована.",
    category="CRM / Корпоративный портал",
    category_key="crm",
    icon_asset="icons/providers/bitrix24.svg",
    setup_hint="Форма и транспорт пока недоступны.",
    auth_protocol="REST Webhook (планируется)",
    auth_type="webhook_oauth",
    api_base_url="https://oauth.bitrix.info/rest",
    data_boundary="company",
)
ONEC = replace(
    ONEC,
    description="Подключение 1С по публичному HTTPS: OData или HTTP-служба, проверка доступности.",
    category="Учётная система (ERP / 1С)",
    category_key="erp",
    icon_asset="icons/providers/onec.svg",
    availability="workspace_health",
    capabilities=("health_check",),
    setup_hint="Сначала владелец или администратор разрешает точный домен в пространстве.",
    auth_protocol="HTTPS Basic / OData или HTTP-служба",
    auth_type="odata_basic",
    api_base_url="https://1c.company.local/erp/odata/standard.odata",
    data_boundary="company",
)
LOCAL_GATEWAY = replace(
    LOCAL_GATEWAY,
    description="Подключение устройства через отдельное приложение для macOS или Windows.",
    category="Локальный шлюз",
    category_key="gateway",
    icon_asset="icons/providers/local-gateway.svg",
    setup_hint="Веб-сопряжение пока недоступно; используется отдельный клиент с парным mTLS.",
    auth_protocol="Парный mTLS",
    auth_type="mtls_paired",
    api_base_url="https://gateway.local/v1",
    data_boundary="local_only",
)

GOOGLE_DRIVE = Provider(
    id="google_drive",
    platform="google_drive",
    label="Google Диск",
    methods=(
        OAuthMethod(
            id="oauth2",
            label="Google Диск",
            fields=(),
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth?access_type=offline&prompt=consent",
            token_url="https://oauth2.googleapis.com/token",
            scopes=("https://www.googleapis.com/auth/drive.metadata.readonly",),
            redirect_path="/settings/oauth/google_drive/callback",
            client_config_keys=("GOOGLE_DRIVE_CLIENT_ID", "GOOGLE_DRIVE_CLIENT_SECRET"),
            allowed_hosts=("accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com"),
        ),
    ),
    description="Выбор рабочих папок на Google Диске.",
    category="Облачный диск",
    category_key="cloud",
    availability="workspace_cloud",
    icon_asset="icons/providers/google-drive.svg",
    capabilities=("google_drive.metadata.read",),
    setup_hint="Войдите через Google и выберите папки на своём Диске.",
    auth_protocol="OAuth 2.0",
    auth_type="oauth2",
    api_base_url="https://www.googleapis.com/drive/v3",
    data_boundary="cloud",
)

GOOGLE_CALENDAR = Provider(
    id="google_calendar",
    platform="calendar",
    label="Google Calendar",
    methods=tuple(
        OAuthMethod(
            id=method_id,
            label="Google Calendar",
            fields=(),
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth?access_type=offline&prompt=consent",
            token_url="https://oauth2.googleapis.com/token",
            scopes=(
                "https://www.googleapis.com/auth/" + scope,
                "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
            ),
            client_config_keys=("GOOGLE_CALENDAR_CLIENT_ID", "GOOGLE_CALENDAR_CLIENT_SECRET"),
            allowed_hosts=("accounts.google.com", "oauth2.googleapis.com"),
        )
        for method_id, scope in (("oauth2", "calendar.events"), ("oauth2_readonly", "calendar.events.readonly"))
    ),
    description="Синхронизация событий Google Calendar по OAuth 2.0 с выбором календаря и режима доступа.",
    category="Календарь",
    category_key="calendar",
    availability="workspace_calendar",
    capabilities=("calendar.events.read",),
    setup_hint="Выберите календарь (по умолчанию primary) и режим доступа: только чтение или чтение и запись с явным согласием.",
    auth_protocol="OAuth 2.0",
    auth_type="oauth2",
    api_base_url="https://www.googleapis.com/calendar/v3",
    data_boundary="cloud",
    icon_asset="icons/providers/google-calendar.svg",
)

YANDEX_CALENDAR = Provider(
    id="yandex_calendar",
    platform="yandex_calendar",
    label="Яндекс Календарь",
    methods=(
        Method(
            "app_password",
            "Пароль приложения CalDAV",
            (
                Field("login", "Логин Яндекса", kind="email", example="name@yandex.ru"),
                Field("app_password", "Пароль приложения", kind="secret"),
            ),
        ),
    ),
    description="Синхронизация событий Яндекс Календаря по CalDAV с выбором календаря и режима доступа.",
    category="Календарь",
    category_key="calendar",
    availability="workspace_calendar",
    capabilities=("calendar.events.read",),
    setup_hint="Создайте пароль приложения в Яндекс ID для раздела «Календари», найдите календари и выберите нужный.",
    auth_protocol="CalDAV / App Password",
    auth_type="caldav_app_password",
    api_base_url="https://caldav.yandex.ru",
    data_boundary="cloud",
    icon_asset="icons/providers/yandex-calendar.svg",
    source_url="https://id.yandex.ru/security/app-passwords",
)

MAX = Provider(
    id="max",
    platform="max",
    label="MAX",
    methods=(Method("bot_token", "Токен бота MAX", (Field("bot_token", "Токен бота MAX", kind="secret"),)),),
    description="Сбор сообщений и публикаций из выбранных чатов и каналов MAX.",
    category="Мессенджер",
    category_key="social",
    availability="workspace_social",
    capabilities=("max.posts.read",),
    setup_hint="Добавьте бота администратором чата или канала и укажите его токен и ID чата.",
    auth_protocol="Bot API",
    auth_type="bot",
    api_base_url="https://platform-api2.max.ru",
    data_boundary="cloud",
)

# Passive descriptors only. The generic OAuth callbacks do not implement Slack user_scope
# or Jira's cloudId selection. Never expose those as ready-to-install generic flows.
JIRA_CLOUD = Provider(
    id="jira_cloud",
    platform="jira",
    label="Jira Cloud",
    methods=(Method("oauth2_3lo", "OAuth 2.0 (3LO)", ()),),
    api_base_url="https://api.atlassian.com/ex/jira",
    api_version="3",
    auth_protocol="OAuth 2.0 (3LO)",
    auth_type="oauth2_3lo",
    capabilities=("jira.issues.list", "jira.issues.get", "external_task.transition.v1"),
    source_url="https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/",
)
SLACK = Provider(
    id="slack",
    platform="slack",
    label="Slack",
    methods=(Method("oauth2_user", "OAuth 2.0 (user_scope)", ()),),
    description="Подключение рабочего пространства Slack для привязки сообщений из выбранных каналов к задачам (без отправки).",
    category="Рабочий чат",
    category_key="social",
    availability="workspace_work",
    setup_hint="Используется пользовательский OAuth 2.0 только для чтения выбранных каналов; сообщения в Slack не отправляются.",
    api_base_url="https://slack.com/api",
    auth_protocol="OAuth 2.0 (user_scope)",
    auth_type="oauth2_user",
    data_boundary="cloud",
    icon_asset="icons/providers/slack.svg",
    capabilities=("slack.message.resolve",),
    source_url="https://docs.slack.dev/reference/methods/conversations.history/",
)


PROVIDERS: Mapping[str, Provider] = MappingProxyType(
    {
        p.id: p
        for p in (
            GOOGLE_CALENDAR,
            GOOGLE_DRIVE,
            YANDEX_CALENDAR,
            JIRA_CLOUD,
            SLACK,
            VK,
            TELEGRAM,
            MAX,
            MAILRU,
            YANDEX_MAIL,
            GMAIL,
            CUSTOM_MAIL,
            YANDEX_DISK,
            MAILRU_CLOUD,
            BITRIX24,
            ONEC,
            LOCAL_GATEWAY,
        )
    }
)

# Canonical platform-level catalog lookup for the PlatformType values.
PLATFORM_PROVIDERS: Mapping[str, Provider] = MappingProxyType(
    {
        "vk": VK,
        "telegram": TELEGRAM,
        "max": MAX,
        "email": YANDEX_MAIL,
        "bitrix24": BITRIX24,
        "onec": ONEC,
        "yandex_disk": YANDEX_DISK,
        "mailru_cloud": MAILRU_CLOUD,
        "local_gateway": LOCAL_GATEWAY,
    }
)

WORKSPACE_PROVIDERS = (MAILRU, YANDEX_MAIL, GMAIL, CUSTOM_MAIL)
WORKSPACE_PROVIDER_IDS = frozenset(p.id for p in WORKSPACE_PROVIDERS)


class InvalidConnectorInput(ValueError):
    """A value-free input error safe to show or log."""


def validate_input(provider_id: str, method_id: str, values: Mapping[str, object]) -> tuple[dict, dict]:
    """Validate a declared form and separate non-secret configuration from secrets.

    Defaults are fixed by the provider rather than accepted from the form. This
    helper does not write anything or authorize network access. Callers must
    authenticate, enforce workspace ownership and encrypt the returned secrets.
    """
    provider = PROVIDERS.get(provider_id)
    if provider is None:
        raise InvalidConnectorInput("unknown_provider")
    method = next((m for m in provider.methods if m.id == method_id), None)
    if method is None:
        raise InvalidConnectorInput("unknown_auth_method")
    if not isinstance(values, Mapping) or set(values) - {field.name for field in method.fields}:
        raise InvalidConnectorInput("unknown_field")

    config = dict(provider.defaults)
    secrets = {}
    for field in method.fields:
        raw = values.get(field.name, "")
        if not isinstance(raw, str):
            raise InvalidConnectorInput(f"invalid_{field.name}")
        value = raw.strip()
        if not value:
            if field.required:
                raise InvalidConnectorInput(f"required_{field.name}")
            continue
        if len(value) > 8192 or any(ord(ch) < 32 for ch in value):
            raise InvalidConnectorInput(f"invalid_{field.name}")
        if field.kind == "email":
            local, separator, domain = value.partition("@")
            if (
                not separator
                or len(value) > 254
                or len(local) > 64
                or local.startswith(".")
                or local.endswith(".")
                or ".." in local
                or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", local)
                or not re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+",
                    domain,
                )
            ):
                raise InvalidConnectorInput(f"invalid_{field.name}")
        if field.kind == "secret":
            secrets[field.name] = value
        else:
            config[field.name] = value
    return config, secrets
