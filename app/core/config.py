from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.settings_views import (
    SENSITIVE_FIELDS,
    CollectionSettingsView,
    DatabaseSettingsView,
    LLMSettingsView,
    SecuritySettingsView,
)

load_dotenv()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # Игнорируем лишние переменные в .env
    )

    @property
    def database(self) -> DatabaseSettingsView:
        return DatabaseSettingsView.from_settings(self)

    @property
    def security(self) -> SecuritySettingsView:
        return SecuritySettingsView.from_settings(self)

    @property
    def collection(self) -> CollectionSettingsView:
        return CollectionSettingsView.from_settings(self)

    @property
    def llm(self) -> LLMSettingsView:
        return LLMSettingsView.from_settings(self)

    def safe_dict(self) -> dict:
        """Explicit log/diagnostic representation; legacy model_dump stays compatible."""
        values = self.model_dump(mode="json")
        return {name: "<redacted>" if name in SENSITIVE_FIELDS else value for name, value in values.items()}

    # Настройки приложения
    ENVIRONMENT: str = "development"
    # None: development/test only; explicit True opts into exposure in any environment.
    API_DOCS_ENABLED: bool | None = None
    BACKEND_CORS_ORIGINS: list[str] = [
        "http://localhost:3000",  # React dev server
        "http://localhost:8000",  # FastAPI dev server
        # "https://real-domain.com",
    ]
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    SECRET_KEY: str = Field(repr=False)
    DEBUG: bool = False

    # Local gateway is default-OFF; deployment requires independent security review.
    LOCAL_CONNECTOR_ENABLED: bool = False
    LOCAL_CONNECTOR_SECURITY_REVIEWED: bool = False
    LOCAL_CONNECTOR_CA_CERT: str = ""
    LOCAL_CONNECTOR_CA_KEY: SecretStr = Field(default=SecretStr(""), repr=False)
    LOCAL_CONNECTOR_SIGNING_KEY: SecretStr = Field(default=SecretStr(""), repr=False)
    LOCAL_CONNECTOR_PAIRING_KEY: SecretStr = Field(default=SecretStr(""), repr=False)
    LOCAL_CONNECTOR_KEY_ID: str = "local-gateway-v1"

    # Admin settings
    ADMIN_ENABLED: bool = True
    # P12-T12 catalog read UI only. Requires 0124; does not enable provider refresh,
    # open-original, extraction, writes or local-only execution.
    FILE_CATALOG_UI_ENABLED: bool = False
    # Explicit private actions; requires 0128, reviewed deployment and user consent.
    FILE_WORKSPACE_ACTIONS_ENABLED: bool = False
    # Historical result view/delete only; does not register a save/version provider.
    FILE_PRIVATE_RESULTS_UI_ENABLED: bool = False

    # Rate limiting settings
    CHANGE_PASSWORD_RATE_LIMIT: str = "5/minute"
    LOGIN_TIMEOUT_MINUTES: int = 15  # Lockout duration and counting window, shared across login surfaces
    MAX_LOGIN_ATTEMPTS: int = 5  # Failed attempts per account before the shared lockout
    LOGIN_IP_MAX_ATTEMPTS: int = 20  # Failed attempts per client address, across all accounts

    # People one workspace may hold (owner + invited members), across every tier.
    # The tier's own `max_team_members` still applies; whichever is tighter wins.
    # Deployment-wide for now; per-workspace settings tables are a later task.
    MAX_WORKSPACE_MEMBERS: int = Field(default=2, ge=1)

    # Collection freshness. An active source that has not been checked for
    # longer than this is reported on the sources page. Collection runs on the
    # workspace's own schedule, so the window is a deployment decision, not a
    # constant buried in a template.
    SOURCE_STALE_HOURS: int = Field(default=24, ge=1)

    # Password settings
    PASSWORD_MIN_LENGTH: int = Field(default_factory=lambda data: 6 if data.get("ENVIRONMENT") == "development" else 8)
    PASSWORD_REQUIRE_UPPERCASE: bool = True
    PASSWORD_REQUIRE_LOWERCASE: bool = True
    PASSWORD_REQUIRE_NUMBERS: bool = True
    PASSWORD_REQUIRE_SPECIAL: bool = False  # Set to True to require special characters

    # API настройки
    TOKEN_URL: str = "/api/v1/auth/login"
    # Public links (including unsubscribe URLs) require an explicitly configured host.
    PUBLIC_BASE_URL: str = ""
    CALENDAR_EVENT_WRITE_ENABLED: bool = False
    KILL_CALENDAR_EVENT_WRITE: bool = False
    CONTACT_PROFILE_SHARING_ENABLED: bool = False
    CONTACT_LOCAL_MERGE_ENABLED: bool = False
    GMAIL_API_ENABLED: bool = False
    GMAIL_API_CLIENT_ID: str = ""
    GMAIL_API_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    GOOGLE_DRIVE_CLIENT_ID: str = ""
    GOOGLE_DRIVE_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    GOOGLE_CALENDAR_CLIENT_ID: str = ""
    GOOGLE_CALENDAR_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    YANDEX_DISK_CLIENT_ID: str = ""
    YANDEX_DISK_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    YANDEX_DISK_CREATE_ENABLED: bool = False
    YANDEX_DISK_WRITE_CLIENT_ID: str = ""
    YANDEX_DISK_WRITE_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    YANDEX_MAIL_CLIENT_ID: str = ""
    YANDEX_MAIL_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    YANDEX_CALENDAR_CLIENT_ID: str = ""
    YANDEX_CALENDAR_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    MAILRU_OAUTH_CLIENT_ID: str = ""
    MAILRU_OAUTH_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    SLACK_OAUTH_CLIENT_ID: str = ""
    SLACK_OAUTH_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    SOCIAL_WIDGET_ORIGIN: str = ""
    GOOGLE_AUTH_CLIENT_ID: str = ""
    GOOGLE_AUTH_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    YANDEX_AUTH_CLIENT_ID: str = ""
    YANDEX_AUTH_CLIENT_SECRET: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    UNSUBSCRIBE_TOKEN_TTL_SECONDS: int = Field(default=90 * 86400, ge=60)

    # JWT настройки: only HMAC with SECRET_KEY; asymmetric algorithms are refused
    # so a public key can never be accepted as an HMAC secret.
    ALGORITHM: str = "HS256"

    @field_validator("ALGORITHM")
    @classmethod
    def _hmac_algorithm_only(cls, value: str) -> str:
        if value not in ("HS256", "HS384", "HS512"):
            raise ValueError("ALGORITHM must be HS256, HS384 or HS512")
        return value

    # Production may shorten the configured lifetime but never exceed one hour.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=60 * 24 * 30, ge=1)
    # Refresh токен истекает через 30 дней
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    def get_token_expire_minutes(self) -> int:
        """Get token expiration time in minutes based on environment."""
        if self.ENVIRONMENT == "production":
            return min(self.ACCESS_TOKEN_EXPIRE_MINUTES, 60)
        return self.ACCESS_TOKEN_EXPIRE_MINUTES

    POSTGRES_URL: str = Field(repr=False)
    REDIS_URL: str = Field(
        default="redis://localhost:6379/0", repr=False
    )  # Active admin SlowAPI storage and frozen Celery compatibility
    DB_SCHEMA: str = "public"
    DB_TEST_SCHEMA: str = "test_schema"
    # Connection pool for the async engine: `pool` (default) reuses
    # connections, `null` opens a new one per session.
    #
    # A pooled asyncpg connection belongs to the event loop that created it.
    # The test suite runs several unittest-style cases in their own loop per
    # test, so a reused connection would cross a loop boundary and fail with
    # "got Future attached to a different loop". There, `null` is the only
    # correct setting: no connection is ever carried into another loop.
    DB_POOL: str = "pool"

    # External platform credentials (optional — integrations are enabled based on presence).
    # Application/infrastructure config, one-per-deployment: read from here. Personal
    # L2 secrets (VK user_token, Telegram MTProto parts) live in `user_credentials`.
    VK_APP_ID: str | None = None
    VK_SERVICE_KEY: str | None = Field(
        default=None, repr=False
    )  # VK console "Сервисный ключ доступа" — L1 service token
    # Explicit deployment-owned VK grant metadata. Empty means unknown/no grant;
    # never infer these from a token's presence or OAuth login scopes.
    VK_SERVICE_METHOD_GRANTS: list[str] | None = None
    VK_SERVICE_GRANTED_SCOPES: list[str] | None = None
    VK_SERVICE_METHOD_SCOPES: dict[str, list[str]] = Field(default_factory=dict)
    VK_CLIENT_ACCESS_KEY: str | None = Field(
        default=None, repr=False
    )  # VK console "Защищённый ключ" — OAuth client secret
    # Deployment egress trust boundary; exact OAuth hostnames, comma-separated.
    VK_OAUTH_ALLOWED_HOSTS: str = "id.vk.ru"
    # Deployment-owned callback URI; provider constants live in app.integrations.catalog.
    VK_OAUTH_BASE_URL: str = "https://id.vk.ru"  # Legacy 0120 migration input only
    VK_REDIRECT_URI: str = ""  # Optional full override for the callback derived from PUBLIC_BASE_URL.
    VK_REQUEST_TIMEOUT: float = 30.0

    # Bitrix24 global application (P14-T05): the OAuth client secret never travels in
    # environment configuration. The deployment knows only the path of an operator-supplied
    # secret file and the name of the secret inside it. Empty path means no application
    # credentials; resolution then fails closed with `bitrix_credentials_unavailable`.
    BITRIX24_APP_SECRET_FILE: str = ""
    BITRIX24_APP_SECRET_NAME: str = "client_secret"
    # Rollback-only bridge: read `BITRIX24_CLIENT_ID` / `BITRIX24_CLIENT_SECRET` from
    # deployment settings when the operator store is not in place yet. Default OFF, and
    # never consulted while `BITRIX24_APP_SECRET_FILE` is set.
    BITRIX24_LEGACY_ENV_CREDENTIALS: bool = False

    TELEGRAM_BOT_TOKEN: str | None = Field(default=None, repr=False)
    TELEGRAM_REQUEST_TIMEOUT: float = 30.0
    # Dark launch only. Enable separately after migrations, final tests/audit
    # and deployment approval; never fall back to a vault for selected grants.
    TELEGRAM_ACCOUNT_RUNTIME_ENABLED: bool = False
    # Deprecated compatibility inputs only, NOT personal runtime fallbacks.
    # New MTProto reads require an explicit personal authorization/workspace grant.
    TELEGRAM_API_ID: str | None = None
    TELEGRAM_API_HASH: str | None = Field(default=None, repr=False)
    TELEGRAM_ADMIN_CHAT_ID: str | None = None  # Fixed operator alerts only; no workspace/digest fallback

    # Common social collection defaults
    # Operational ceilings across all sources, phrases and retries in one approved batch.
    SOCIAL_BATCH_SCANNED: int = Field(100, ge=1)
    SOCIAL_BATCH_INPUTS: int = Field(30, ge=1)
    SOCIAL_BATCH_SECONDS: int = Field(120, ge=1)
    SOCIAL_PAGE_SIZE: int = 50
    SOCIAL_MAX_PAGES: int = 20
    # Hard ceiling on rows fetched per source in one run. A typo in a date
    # window or an accidental "all history" must not park a wall's full archive
    # in `collected_items`; an operator can raise it per source with
    # `params.collection.limit`, never above `SOCIAL_COLLECT_HARD_LIMIT`.
    SOCIAL_COLLECT_LIMIT: int = 1000
    SOCIAL_COLLECT_HARD_LIMIT: int = 1000
    SOCIAL_REQUEST_TIMEOUT: float = 30.0
    # Platform rate limits during collection: retries of a short limit and the cap
    # on one pause (seconds). A limit that does not clear defers the source.
    SOCIAL_RATE_LIMIT_RETRIES: int = 2
    SOCIAL_RATE_LIMIT_MAX_WAIT: float = 10.0

    # --- Channels / owner allowlist ---
    TELEGRAM_OWNER_IDS: str = ""  # comma-separated Telegram user ids allowed to talk to the agent
    TELEGRAM_DIGEST_CHANNEL_ID: str = ""  # Deprecated, ignored by digest delivery; use workspace channel bindings

    # MAX messenger (Bot API: https://dev.max.ru)
    MAX_BOT_TOKEN: str | None = Field(default=None, repr=False)
    MAX_API_URL: str = "https://platform-api2.max.ru"
    MAX_OWNER_ID: str = ""  # MAX user id allowed to talk to the agent
    MAX_CHANNEL_ID: str = ""  # Deprecated, ignored by digest delivery; use workspace channel bindings

    # --- Tenancy ---
    # Shared bot model: clients bind their chats via invite codes
    # (/start <code>); chats are resolved to tenants from the DB.
    CREDENTIALS_KEY: str | None = Field(default=None, repr=False)  # Fernet key for tenant secrets
    # --- Personal data (P13-T02, D8) ---
    # Separate from CREDENTIALS_KEY on purpose: credential and personal-data keys
    # must never share one compromise. First encryption key is the active one;
    # the rest keep older ciphertext readable during rotation.
    PII_ENCRYPTION_KEYS: str | None = Field(default=None, repr=False)  # ordered Fernet keys, comma-separated
    PII_INDEX_KEY: str | None = Field(default=None, repr=False)  # HMAC-SHA256 key for blind indexes; kept stable
    RATE_LIMIT_KEY: SecretStr | None = Field(default=None, repr=False, exclude=True)  # stable, separate HMAC key
    DEFAULT_TENANT_SLUG: str = "owner"  # slug of the bootstrap tenant

    # --- Task runner ---
    # Internal digest claim pilot only. No public producer prepares native rows.
    DIGEST_CANONICAL_DELIVERY_ENABLED: bool = False
    DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED: bool = False
    # Internal owner-approved, explicitly nominated digest only.
    DIGEST_PROTECTED_HANDOFF_ENABLED: bool = False
    # Internal inbox pilot only; no global tick or public configuration.
    NATIVE_MORNING_BRIEF_ENABLED: bool = False
    BRIEF_WRITER_SELECTOR_ENABLED: bool = False
    # Unrouted owner-confirmed signed Inbox custody; separate from the disposable selector.
    BRIEF_PROTECTED_HANDOFF_ENABLED: bool = False
    # Local cached-data preview only; never a provider dispatch or payer grant.
    NATIVE_EFFECT_PREVIEW_ENABLED: bool = False
    # Requires an injected synthetic sink and a private disposable database.
    NATIVE_EFFECT_REHEARSAL_ENABLED: bool = False
    NOTIFICATION_CLEANUP_INTERVAL_HOURS: int = Field(default=24, gt=0)
    SCHEDULER_ENABLED: bool = True
    SCHEDULER_POLL_SECONDS: int = 30
    # Opt-in same-host runtime presence. API/runtime must share this trusted
    # local POSIX directory; never use a distributed/network filesystem lease.
    RUNTIME_STATE_DIR: Path | None = None

    @field_validator("RUNTIME_STATE_DIR")
    @classmethod
    def _absolute_runtime_state_dir(cls, value: Path | None) -> Path | None:
        if value is not None:
            value = value.expanduser()
            if not value.is_absolute():
                raise ValueError("RUNTIME_STATE_DIR must be an absolute path")
        return value

    # --- Outbox attachment spool ---
    # Attachment bytes are transient: an approved document is rendered, hashed and
    # delivered, and the file lives only from render until dispatch plus this TTL.
    # Long-term file storage belongs to the owner's own cloud or local store
    # (S3 connector per D9), never to PostgreSQL, which would grow without bound
    # across thousands of tenants. The directory must stay outside static roots;
    # `app.services.attachments.spool` enforces 0o700 directories and 0o600 files.
    ATTACHMENT_STORAGE_DIR: Path | None = None
    ATTACHMENT_MAX_FILE_BYTES: int = Field(default=5 * 1024 * 1024, ge=1)
    ATTACHMENT_MAX_TOTAL_BYTES: int = Field(default=10 * 1024 * 1024, ge=1)
    ATTACHMENT_SPOOL_TTL_SECONDS: int = Field(default=900, ge=60)

    @field_validator("ATTACHMENT_STORAGE_DIR")
    @classmethod
    def _absolute_attachment_storage_dir(cls, value: Path | None) -> Path | None:
        if value is not None:
            value = value.expanduser()
            if not value.is_absolute():
                raise ValueError("ATTACHMENT_STORAGE_DIR must be an absolute path")
        return value

    @model_validator(mode="after")
    def _attachment_total_not_below_file(self) -> "Settings":
        if self.ATTACHMENT_MAX_TOTAL_BYTES < self.ATTACHMENT_MAX_FILE_BYTES:
            raise ValueError("ATTACHMENT_MAX_TOTAL_BYTES must not be below ATTACHMENT_MAX_FILE_BYTES")
        return self

    # Workspace subscriptions: selecting a provider never enables checkout.
    # Live payments are deliberately unsupported by this foundation. Test stores
    # use the same API host; the merchant credentials, not a URL, select test mode.
    SUBSCRIPTION_PAYMENT_PROVIDER: Literal["yookassa"] = "yookassa"
    SUBSCRIPTION_PAYMENT_MODE: Literal["test"] = "test"
    SUBSCRIPTION_CHECKOUT_ENABLED: bool = False
    # Additive tariff storage can ship before the separately approved cutover.
    USER_SERVICE_PLANS_ENABLED: bool = False
    YOOKASSA_SHOP_ID: str = ""
    YOOKASSA_SECRET_KEY: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    YOOKASSA_RETURN_URL: str = ""
    YOOKASSA_HTTP_TIMEOUT: float = Field(default=15.0, ge=1.0, le=30.0)

    @field_validator("YOOKASSA_SHOP_ID")
    @classmethod
    def _yookassa_shop_id(cls, value: str) -> str:
        value = value.strip()
        if value and (not value.isascii() or not value.isdecimal()):
            raise ValueError("YOOKASSA_SHOP_ID must be an ASCII numeric merchant ID")
        return value

    @field_validator("YOOKASSA_RETURN_URL")
    @classmethod
    def _yookassa_return_url(cls, value: str) -> str:
        from urllib.parse import urlsplit

        value = value.strip()
        if not value:
            return value
        try:
            url = urlsplit(value)
            port = url.port
        except ValueError:
            raise ValueError("YOOKASSA_RETURN_URL must be a valid HTTPS URL") from None
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.fragment
            or port not in (None, 443, 8443)
            or any(character.isspace() or ord(character) < 32 for character in value)
        ):
            raise ValueError("YOOKASSA_RETURN_URL requires HTTPS without credentials or a fragment")
        return value

    # Personal budget admission is opt-in until schema and real acceptance pass.
    PERSONAL_BILLING_ENABLED: bool = False
    SCHEDULER_TIMEZONE: str = "Europe/Moscow"

    # --- Agent ---
    AGENT_MODEL: str | None = None  # explicit LLMModel name; auto-resolved when empty
    AGENT_HISTORY_LIMIT: int = 20  # soft replay boundary, aligned to user turns
    AGENT_CONTEXT_LIMIT: int = 131072  # total estimated input plus output reserve
    AGENT_MAX_ITERATIONS: int = 6  # max tool-call rounds per user message
    AGENT_DAILY_COST_LIMIT: float = 5.0  # USD cap across agent + digests per day
    AGENT_MAX_TOKENS: int = 2048  # reply size cap for chat
    AGENT_TEMPERATURE: float = 0.3
    AGENT_SYSTEM_PROMPT: str | None = None  # system prompt for agent chat; falls back to built-in default

    # --- Background jobs ---
    TASK_RUN_HISTORY_LIMIT: int = Field(default=10, ge=1, le=100)
    TASK_OUTCOME_TOAST_SECONDS: int = Field(default=4, ge=1, le=30)

    JOB_MAX_ATTEMPTS: int = 3
    JOB_RETRY_BACKOFF_SECONDS: int = 300

    # --- Data retention ---
    # Calendar months to keep analysis results and unanalysed raw content. The
    # daily prune removes older rows, measured by their last write, not by the
    # publication date. Minimum 1; deleted rows are not recoverable from the app.
    DATA_RETENTION_MONTHS: int = Field(default=1, ge=1)

    LOG_LEVEL: str = "WARNING"
    LOG_DIR: Path = Field(default_factory=lambda: Path.home() / ".social-media-ai" / "logs")

    @field_validator("LOG_DIR")
    @classmethod
    def _absolute_log_dir(cls, value: Path) -> Path:
        value = value.expanduser()
        if not value.is_absolute():
            raise ValueError("LOG_DIR must be an absolute path")
        return value

    def telegram_owner_ids(self) -> list[int]:
        """Parse TELEGRAM_OWNER_IDS ('1, 2, 3') into a list of ints."""
        return [int(x) for x in self.TELEGRAM_OWNER_IDS.replace(" ", "").split(",") if x]

    def max_owner_ids(self) -> list[int]:
        """Parse MAX_OWNER_ID ('1, 2') into a list of ints."""
        return [int(x) for x in self.MAX_OWNER_ID.replace(" ", "").split(",") if x]

    # LLM rate limiting
    LLM_REQUEST_DELAY: int = 1000  # Default rate limit delay in milliseconds
    # P21-T14 shared cross-process provider rate budget (dormant until set:
    # 0 RPM/TPM/concurrency means the acquirer passes attempts through). The
    # acquirer itself is the single seam wiring; no live dispatch is enabled.
    LLM_RATE_RPM: int = 0  # requests per minute per bucket scope
    LLM_RATE_TPM: int = 0  # tokens per minute per bucket scope
    LLM_RATE_CONCURRENCY: int = 0  # max in-flight attempts per pool key
    LLM_RATE_MAX_WAIT_SECONDS: float = 8.0  # bounded wait before denial
    LLM_RATE_LEASE_TTL_SECONDS: float = 60.0  # in-flight lease expiry
    LLM_RATE_LOCK_TIMEOUT_MS: int = 250  # per-statement lock timeout
    LLM_DEFAULT_TIMEOUT: float = 60.0  # Request timeout in seconds
    # Opaque alias -> deployment environment name. Personal catalogs never use it.
    LLM_MANAGED_CREDENTIAL_REFS: dict[str, str] = Field(default_factory=dict, repr=False)
    # The dispatch seam stays dormant until P21-T13...P21-T16 provide the foundations.
    LLM_DISPATCH_SEAM_ENABLED: bool = False


settings = Settings()
