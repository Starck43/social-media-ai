"""Platform and source-related enum types."""

from enum import Enum

from app.utils.db_enums import DatabaseEnum, database_enum


@database_enum
class PlatformType(DatabaseEnum, Enum):
    """Social media, corporate, cloud drive, and local gateway platforms."""

    # Format: NAME = ("db_value", "Display Name", "Emoji")
    VK = ("vk", "ВКонтакте", "🔵")
    TELEGRAM = ("telegram", "Telegram", "✈️")
    EMAIL = ("email", "Почта IMAP/SMTP", "✉️")
    BITRIX24 = ("bitrix24", "Битрикс24 CRM", "🏢")
    ONEC = ("onec", "1С:Предприятие OData", "📊")
    YANDEX_DISK = ("yandex_disk", "Яндекс.Диск", "☁️")
    MAILRU_CLOUD = ("mailru_cloud", "Облако Mail.ru", "🌩️")
    LOCAL_GATEWAY = ("local_gateway", "Локальный шлюз", "🖧")
    MAX = ("max", "MAX", "💬")

    def __init__(self, db_value, display_name, emoji):
        self._db_value = db_value
        self._display_name = display_name
        self._emoji = emoji

    @property
    def db_value(self):
        return self._db_value

    @property
    def display_name(self):
        return self._display_name

    @property
    def emoji(self):
        return self._emoji

    @property
    def label(self):
        """Get label with emoji."""
        return f"{self._emoji} {self._display_name}"

    @classmethod
    def choices(cls, use_db_value: bool = True):
        """Get choices for form fields."""
        if use_db_value:
            return [(p.db_value, p.label) for p in cls]
        return [(p.name, p.label) for p in cls]

    @classmethod
    def get_by_value(cls, value: str):
        """Get enum by database value."""
        for platform in cls:
            if platform.db_value == value:
                return platform
        return None

    @classmethod
    def get_by_name(cls, name: str):
        """Get enum by name."""
        try:
            return cls[name]
        except KeyError:
            return None

    def __str__(self) -> str:
        # Must match `choices()`, which yields `db_value` ('vk', 'telegram').
        # Returning `self.name` ('VK', 'TELEGRAM') made every `str()`-based check
        # reject a valid choice: the admin form's AnyOf validator compared
        # 'TELEGRAM' against the choice list and silently kept the old value.
        return self.db_value


@database_enum
class SourceType(DatabaseEnum, Enum):
    """Types of content sources in social networks and external connectors."""

    # Format: NAME = ("db_value", "Display Name", "Emoji")

    # Common types
    USER = ("user", "Пользователь", "👤")
    GROUP = ("group", "Группа", "👥")
    CHANNEL = ("channel", "Канал", "📢")
    CHAT = ("chat", "Чат", "💬")
    PAGE = ("page", "Страница", "📄")

    # VK specific
    PUBLIC = ("public", "Публичная страница", "📰")
    EVENT = ("event", "Мероприятие", "🎉")
    MARKET = ("market", "Магазин", "🛒")
    ALBUM = ("album", "Альбом", "📸")
    # A global search query (VK `newsfeed.search`), not a wall: the source's
    # params carry the phrase and optional owner/date filters.
    SEARCH = ("search", "Глобальный поиск", "🔎")

    # Telegram specific
    SUPERGROUP = ("supergroup", "Супергруппа", "👥+")
    BOT = ("bot", "Бот", "🤖")
    BROADCAST = ("broadcast", "Рассылка", "📻")

    # Cloud drive & document folder mounting (P12-T02)
    DRIVE_FOLDER = ("drive_folder", "Папка облачного диска", "📁")

    def __init__(self, db_value, display_name, emoji):
        self._db_value = db_value
        self._display_name = display_name
        self._emoji = emoji

    @property
    def db_value(self):
        return self._db_value

    @property
    def display_name(self):
        return self._display_name

    @property
    def emoji(self):
        return self._emoji

    @property
    def label(self):
        """Get label with emoji."""
        return f"{self._emoji} {self._display_name}"

    @classmethod
    def choices(cls, use_db_value: bool = False):
        """Get choices for form fields (store_as_name=True by default)."""
        if use_db_value:
            return [(s.db_value, s.label) for s in cls]
        return [(s.name, s.label) for s in cls]

    @classmethod
    def get_by_value(cls, value: str):
        """Get enum by database value."""
        for source_type in cls:
            if source_type.db_value == value:
                return source_type
        return None

    @classmethod
    def get_by_name(cls, name: str):
        """Get enum by name."""
        try:
            return cls[name]
        except KeyError:
            return None

    def __str__(self) -> str:
        return self.name


@database_enum
class MonitoringStatus(DatabaseEnum, Enum):
    """Status of source monitoring."""

    # Format: NAME = ("db_value", "Display Name", "Emoji")
    ACTIVE = ("active", "Активен", "✅")
    PAUSED = ("paused", "Приостановлен", "⏸️")
    ERROR = ("error", "Ошибка", "❌")
    DISABLED = ("disabled", "Отключен", "⛔")

    def __init__(self, db_value, display_name, emoji):
        self._db_value = db_value
        self._display_name = display_name
        self._emoji = emoji

    @property
    def db_value(self):
        return self._db_value

    @property
    def display_name(self):
        return self._display_name

    @property
    def emoji(self):
        return self._emoji

    @property
    def label(self):
        """Get label with emoji."""
        return f"{self._emoji} {self._display_name}"

    @classmethod
    def choices(cls, use_db_value: bool = True):
        """Get choices for form fields."""
        if use_db_value:
            return [(s.db_value, s.label) for s in cls]
        return [(s.name, s.label) for s in cls]

    @classmethod
    def get_by_value(cls, value: str):
        """Get enum by database value."""
        for status in cls:
            if status.db_value == value:
                return status
        return None

    @classmethod
    def get_by_name(cls, name: str):
        """Get enum by name."""
        try:
            return cls[name]
        except KeyError:
            return None
