"""Analysis-related enum types."""

import re
from dataclasses import dataclass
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
    "crm": ("CRM и клиенты", "Контакты, сделки и задачи из подключённой CRM"),
}


class ScenarioTaskType(str, Enum):
    """Task-type group for scenario categorization, grouping, and prompt shape."""

    SOCIAL = "social"
    MAIL = "mail"
    DOCUMENTS = "documents"
    GENERAL = "general"
    CRM = "crm"

    @property
    def label(self) -> str:
        return SCENARIO_TASK_TYPE_META[self.value][0]

    @property
    def description(self) -> str:
        return SCENARIO_TASK_TYPE_META[self.value][1]

    @classmethod
    def ordered(cls) -> tuple["ScenarioTaskType", ...]:
        return (cls.SOCIAL, cls.MAIL, cls.DOCUMENTS, cls.GENERAL, cls.CRM)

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


@dataclass(frozen=True)
class PromptVariableMeta:
    """Typed metadata for one scenario prompt variable."""

    label: str
    hint: str
    group: str
    group_label: str
    task_types: tuple[str, ...]
    prompt_line: str
    auto_included: bool = False
    default_for: tuple[str, ...] = ()


PROMPT_VARIABLE_META: dict[str, PromptVariableMeta] = {
    "text": PromptVariableMeta(
        label="Текст материалов",
        hint="Собранные публикации, письма или содержимое документов — подставляется автоматически",
        group="core",
        group_label="Основные данные",
        task_types=("social", "mail", "documents", "general"),
        prompt_line="{text}",
        auto_included=True,
    ),
    "platform": PromptVariableMeta(
        label="Площадка (VK / Telegram / MAX)",
        hint="Название соцсети, из которой собраны публикации",
        group="context",
        group_label="Контекст источника",
        task_types=("social",),
        prompt_line="Площадка: {platform}",
        default_for=("social",),
    ),
    "source_name": PromptVariableMeta(
        label="Название источника",
        hint="Сообщество, канал, профиль, почтовый ящик или папка",
        group="context",
        group_label="Контекст источника",
        task_types=("social", "mail", "documents", "general"),
        prompt_line="Источник: {source_name}",
        default_for=("social", "mail", "documents", "general"),
    ),
    "source_type": PromptVariableMeta(
        label="Тип источника",
        hint="Пользователь, группа, публичная страница, канал или чат",
        group="context",
        group_label="Контекст источника",
        task_types=("social",),
        prompt_line="Тип источника: {source_type}",
    ),
    "date_range": PromptVariableMeta(
        label="Период анализа",
        hint="Диапазон дат собранных материалов",
        group="context",
        group_label="Контекст источника",
        task_types=("social", "mail", "documents", "general"),
        prompt_line="Период анализа: {date_range}",
        default_for=("social", "mail", "documents", "general"),
    ),
    "total_posts": PromptVariableMeta(
        label="Количество публикаций",
        hint="Общее число постов в выборке",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Количество публикаций: {total_posts}",
        default_for=("social",),
    ),
    "total_reactions": PromptVariableMeta(
        label="Всего реакций (лайков)",
        hint="Суммарное количество лайков и реакций по выборке",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Всего реакций: {total_reactions}",
    ),
    "total_comments": PromptVariableMeta(
        label="Всего комментариев",
        hint="Суммарное количество комментариев в выборке",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Всего комментариев: {total_comments}",
    ),
    "avg_reactions": PromptVariableMeta(
        label="Среднее число реакций на пост",
        hint="Средняя вовлечённость по реакциям",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Среднее число реакций на пост: {avg_reactions}",
    ),
    "avg_comments": PromptVariableMeta(
        label="Среднее число комментариев на пост",
        hint="Средняя обсуждаемость публикаций",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Среднее число комментариев на пост: {avg_comments}",
    ),
    "user_activity_summary": PromptVariableMeta(
        label="Сводка активности пользователя",
        hint="Посты, комментарии и лайки пользователя за период",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Сводка активности пользователя: {user_activity_summary}",
    ),
    "liked_posts_count": PromptVariableMeta(
        label="Количество лайкнутых постов",
        hint="Сколько публикаций пользователь отметил лайком",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Лайкнутых публикаций: {liked_posts_count}",
    ),
    "comments_to_others_count": PromptVariableMeta(
        label="Комментарии к чужим постам",
        hint="Сколько комментариев автор оставил в чужих сообществах и профилях",
        group="metrics",
        group_label="Статистика и активность соцсетей",
        task_types=("social",),
        prompt_line="Комментариев к чужим постам: {comments_to_others_count}",
    ),
    "payload_instruction": PromptVariableMeta(
        label="Цели и фильтры задачи",
        hint="Бренды, конкуренты, ключевые фразы и условия из настроек задачи",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social", "mail", "documents", "general"),
        prompt_line="{payload_instruction}",
        default_for=("social", "mail", "documents", "general"),
    ),
    "brands": PromptVariableMeta(
        label="Отслеживаемые бренды",
        hint="Список брендов из параметров задачи",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social",),
        prompt_line="Отслеживаемые бренды: {brands}",
    ),
    "competitors": PromptVariableMeta(
        label="Конкуренты",
        hint="Список конкурентов для сравнения",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social",),
        prompt_line="Конкуренты: {competitors}",
    ),
    "hashtags": PromptVariableMeta(
        label="Хэштеги",
        hint="Целевые хэштеги из параметров задачи",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social",),
        prompt_line="Хэштеги: {hashtags}",
    ),
    "influencer_names": PromptVariableMeta(
        label="Целевые авторы и инфлюенсеры",
        hint="Список авторов, за которыми следит задача",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social",),
        prompt_line="Целевые авторы: {influencer_names}",
    ),
    "keywords_list": PromptVariableMeta(
        label="Ключевые фразы",
        hint="Поисковые слова и фразы, заданные в задаче",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social", "mail", "documents", "general"),
        prompt_line="Ключевые фразы: {keywords_list}",
    ),
    "topic_list": PromptVariableMeta(
        label="Приоритетные темы",
        hint="Темы, на которые нужно обратить особое внимание",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social", "mail", "documents", "general"),
        prompt_line="Приоритетные темы: {topic_list}",
    ),
    "trigger_condition": PromptVariableMeta(
        label="Условие срабатывания",
        hint="Правило триггера из связанной задачи",
        group="targets",
        group_label="Цели и параметры задачи",
        task_types=("social",),
        prompt_line="Условие срабатывания: {trigger_condition}",
    ),
}


class PromptVariable(str, Enum):
    """Typed registry of prompt context variables shown in Russian and bound to `{key}` placeholders."""

    TEXT = "text"
    PLATFORM = "platform"
    SOURCE_NAME = "source_name"
    SOURCE_TYPE = "source_type"
    DATE_RANGE = "date_range"
    TOTAL_POSTS = "total_posts"
    TOTAL_REACTIONS = "total_reactions"
    TOTAL_COMMENTS = "total_comments"
    AVG_REACTIONS = "avg_reactions"
    AVG_COMMENTS = "avg_comments"
    USER_ACTIVITY_SUMMARY = "user_activity_summary"
    LIKED_POSTS_COUNT = "liked_posts_count"
    COMMENTS_TO_OTHERS_COUNT = "comments_to_others_count"
    PAYLOAD_INSTRUCTION = "payload_instruction"
    BRANDS = "brands"
    COMPETITORS = "competitors"
    HASHTAGS = "hashtags"
    INFLUENCER_NAMES = "influencer_names"
    KEYWORDS_LIST = "keywords_list"
    TOPIC_LIST = "topic_list"
    TRIGGER_CONDITION = "trigger_condition"

    @property
    def meta(self) -> PromptVariableMeta:
        return PROMPT_VARIABLE_META[self.value]

    @property
    def label(self) -> str:
        return self.meta.label

    @property
    def hint(self) -> str:
        return self.meta.hint

    @property
    def group(self) -> str:
        return self.meta.group

    @property
    def group_label(self) -> str:
        return self.meta.group_label

    @property
    def auto_included(self) -> bool:
        return self.meta.auto_included

    @property
    def prompt_line(self) -> str:
        return self.meta.prompt_line

    @classmethod
    def get_by_value(cls, raw: str | None) -> "PromptVariable | None":
        key = str(raw or "").strip()
        try:
            return cls(key)
        except ValueError:
            return None

    @classmethod
    def for_task_type(cls, task_type: str | None, *, include_auto: bool = False) -> list["PromptVariable"]:
        tt = ScenarioTaskType.normalize(task_type)
        items: list[PromptVariable] = []
        for member in cls:
            if not include_auto and member.auto_included:
                continue
            if tt in member.meta.task_types:
                items.append(member)
        return items

    @classmethod
    def default_for_task_type(cls, task_type: str | None) -> list[str]:
        tt = ScenarioTaskType.normalize(task_type)
        return [member.value for member in cls if not member.auto_included and tt in member.meta.default_for]

    @classmethod
    def normalize_list(
        cls, raw_values: list[str] | tuple[str, ...] | None, *, task_type: str | None = None
    ) -> list[str]:
        allowed = (
            {m.value for m in cls.for_task_type(task_type, include_auto=False)}
            if task_type is not None
            else {m.value for m in cls if not m.auto_included}
        )
        result: list[str] = []
        for raw in raw_values or []:
            key = str(raw or "").strip()
            if key in allowed and key not in result:
                result.append(key)
        return result

    @classmethod
    def extract_from_prompt(cls, prompt: str | None, *, task_type: str | None = None) -> list[str]:
        if not prompt:
            return []
        found = [m.split(".")[0] for m in re.findall(r"\{([^}]+)\}", prompt)]
        return cls.normalize_list(found, task_type=task_type)

    def to_ui_dict(self, *, task_type: str | None = None) -> dict[str, object]:
        tt = ScenarioTaskType.normalize(task_type) if task_type else "social"
        return {
            "name": self.value,
            "label": self.label,
            "hint": self.hint,
            "group": self.group,
            "group_label": self.group_label,
            "auto_included": self.auto_included,
            "default_selected": tt in self.meta.default_for,
        }
