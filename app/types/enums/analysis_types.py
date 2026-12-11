"""Analysis-related enum types."""

from enum import Enum

from app.utils.db_enums import DatabaseEnum, database_enum


# Analysis types (AnalyticsType). The db_value is what a scenario stores in
# `AgentScenario.analysis_types` (a JSON list of strings) and what
# `JSONSchemaBuilder.SCHEMA_FIELDS` is keyed by — keep the two in sync.
@database_enum
class AnalysisType(DatabaseEnum, Enum):
    """Types of AI analysis."""

    # Format: NAME = ("db_value", "Display Name", "Emoji")

    # Baseline analysis
    SENTIMENT = ("sentiment", "Анализ тональности", "😊")
    TRENDS = ("trends", "Обнаружение трендов", "📈")
    ENGAGEMENT = ("engagement", "Вовлеченность", "👥")
    KEYWORDS = ("keywords", "Ключевые слова", "🔍")
    TOPICS = ("topics", "Темы", "💡")
    TOXICITY = ("toxicity", "Токсичность", "⚠️")
    DEMOGRAPHICS = ("demographics", "Демография", "👤")

    # Specialized analysis
    VIRAL_DETECTION = ("viral_detection", "Вирусный потенциал", "🔥")
    INFLUENCER_ACTIVITY = ("influencer", "Активность инфлюенсеров", "⭐")
    COMPETITOR_TRACKING = ("competitor", "Мониторинг конкурентов", "🔎")
    CUSTOMER_INTENT = ("intent", "Намерения клиентов", "🎯")
    BRAND_MENTIONS = ("brand_mentions", "Упоминания бренда", "🏷️")
    HASHTAG_ANALYSIS = ("hashtag_analysis", "Анализ хэштегов", "#️⃣")

    @property
    def label_no_emoji(self) -> str:
        """Display name without the emoji (for compact widgets and prompts)."""
        return self._display_name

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
            return [(a.db_value, a.label) for a in cls]
        return [(a.name, a.label) for a in cls]

    @classmethod
    def get_by_value(cls, value: str):
        """Get enum by database value."""
        for analysis in cls:
            if analysis.db_value == value:
                return analysis
        return None

    @classmethod
    def get_by_name(cls, name: str):
        """Get enum by name."""
        try:
            return cls[name]
        except KeyError:
            return None

    @classmethod
    def all_db_values(cls) -> list[str]:
        """All db_value strings, in enum definition order."""
        return [a.db_value for a in cls]

    @classmethod
    def as_dict(cls) -> dict[str, "AnalysisType"]:
        """Map db_value → enum member for O(1) lookup."""
        return {a.db_value: a for a in cls}

    @classmethod
    def all_labels_no_emoji(cls) -> dict[str, str]:
        """Map db_value → label_no_emoji for all types."""
        return {a.db_value: a.label_no_emoji for a in cls}

    def __str__(self) -> str:
        return self.name


@database_enum
class SentimentLabel(DatabaseEnum, Enum):
    """Sentiment analysis labels."""

    # Format: NAME = ("db_value", "Display Name", "Emoji")
    POSITIVE = ("positive", "Позитивный", "😊")
    NEGATIVE = ("negative", "Негативный", "😞")
    NEUTRAL = ("neutral", "Нейтральный", "😐")
    MIXED = ("mixed", "Смешанный", "🤔")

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
        for sentiment in cls:
            if sentiment.db_value == value:
                return sentiment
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
class PeriodType(DatabaseEnum, Enum):
    """Types of analysis periods."""

    DAY = ("day", "Ежедневно", "📅")
    WEEK = ("week", "Еженедельно", "📆")
    MONTH = ("month", "Ежемесячно", "📊")
    CUSTOM = ("custom", "Пользовательский", "⚙️")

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

    def __str__(self) -> str:
        return self.display_name

    @property
    def label(self):
        """Get label with emoji."""
        return f"{self._emoji} {self._display_name}"

    @classmethod
    def choices(cls, use_db_value: bool = False):
        """Get choices for form fields (store_as_name=True by default)."""
        if use_db_value:
            return [(p.db_value, p.label) for p in cls]
        return [(p.name, p.label) for p in cls]


SCENARIO_TASK_TYPE_META: dict[str, tuple[str, str]] = {
    "social": ("Мониторинг соцсетей", "Публикации, комментарии и активность в VK, Telegram и MAX"),
    "mail": ("Почта и переписка", "Письма, диалоги и обращения по отправителям"),
    "documents": ("Документы и файлы", "Договоры, отчёты, таблицы и папки на диске"),
    "general": ("Общие задачи", "Универсальный анализ произвольных материалов и заметок"),
}


class ScenarioTaskType(str, Enum):
    """Task-type group for scenario categorization, grouping, and prompt shape."""

    SOCIAL = "social"
    MAIL = "mail"
    DOCUMENTS = "documents"
    GENERAL = "general"

    @property
    def label(self) -> str:
        return SCENARIO_TASK_TYPE_META[self.value][0]

    @property
    def description(self) -> str:
        return SCENARIO_TASK_TYPE_META[self.value][1]

    @classmethod
    def ordered(cls) -> tuple["ScenarioTaskType", ...]:
        return (cls.SOCIAL, cls.MAIL, cls.DOCUMENTS, cls.GENERAL)

    @classmethod
    def choices(cls) -> list[tuple[str, str]]:
        return [(item.value, item.label) for item in cls.ordered()]

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(item.value for item in cls.ordered())

    @classmethod
    def normalize(cls, raw: str | None, *, default: str = "social") -> str:
        value = str(raw or "").strip().lower()
        if value in SCENARIO_TASK_TYPE_META:
            return value
        return default


THINKING_EFFORT_META: dict[str, tuple[str, str]] = {
    "low": ("Быстрый", "Экономичный режим: быстрые ответы для типовых задач"),
    "medium": ("Сбалансированный", "Оптимальный баланс скорости и глубины разбора"),
    "high": ("Глубокий", "Вдумчивый анализ: выше точность и детализация, выше расход"),
}


class ThinkingEffort(str, Enum):
    """Reasoning depth preference for a scenario."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @property
    def label(self) -> str:
        return THINKING_EFFORT_META[self.value][0]

    @property
    def hint(self) -> str:
        return THINKING_EFFORT_META[self.value][1]

    @classmethod
    def ordered(cls) -> tuple["ThinkingEffort", ...]:
        return (cls.LOW, cls.MEDIUM, cls.HIGH)

    @classmethod
    def choices(cls) -> list[tuple[str, str]]:
        return [(item.value, item.label) for item in cls.ordered()]

    @classmethod
    def values(cls) -> tuple[str, ...]:
        return tuple(item.value for item in cls.ordered())

    @classmethod
    def normalize(cls, raw: str | None, *, default: str = "medium") -> str:
        value = str(raw or "").strip().lower()
        if value in THINKING_EFFORT_META:
            return value
        return default

    def to_llm_strategy(self, include_media: bool = True) -> str:
        if self is ThinkingEffort.LOW:
            return "cost_efficient"
        if self is ThinkingEffort.HIGH:
            return "quality"
        return "multimodal" if include_media else "cost_efficient"

    @classmethod
    def from_llm_strategy(cls, strategy: str | None) -> str:
        val = str(getattr(strategy, "value", strategy) or "").strip().lower()
        if val == "quality":
            return cls.HIGH.value
        if val == "cost_efficient":
            return cls.LOW.value
        return cls.MEDIUM.value
