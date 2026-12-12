"""
Active default parameters for AI analysis contracts (`JSONSchemaBuilder` + `relevance_filter`).

Trimmed in P22-T68: decorative/unused keys removed so every default here maps to a real
runtime contract field or UI visual control.
"""

from app.types import SentimentLabel

# Active scenario-level defaults (read by `AIAnalyzer` relevance gate).
DEFAULT_ANALYSIS_PARAMS = {
    "min_confidence": 0.6,
}

# Practical Russian business topic presets shown in visual topic picker.
BUSINESS_TOPIC_PRESETS: tuple[str, ...] = (
    "Продукт",
    "Сервис и поддержка",
    "Цены и акции",
    "Конкуренты",
    "События и мероприятия",
    "Технологии",
    "Репутация",
    "Обратная связь",
)

SENTIMENT_DEFAULTS = {
    "categories": [label.display_name for label in SentimentLabel],
}

TRENDS_DEFAULTS = {
    "momentum_levels": ["Восходящий", "Стабильный", "Нисходящий"],
}

ENGAGEMENT_DEFAULTS = {
    "levels": ["Высокий", "Средний", "Низкий"],
}

KEYWORDS_DEFAULTS = {
    "max_keywords": 15,
    "entity_types": ["person", "organization", "product", "location"],
}

TOPICS_DEFAULTS = {
    "categories": list(BUSINESS_TOPIC_PRESETS),
    "max_topics": 5,
}

TOXICITY_DEFAULTS = {
    "categories": ["Чистый", "Слегка токсичный", "Умеренно токсичный", "Очень токсичный"],
}

DEMOGRAPHICS_DEFAULTS = {
    "max_locations": 5,
}

VIRAL_DETECTION_DEFAULTS = {
    "potential_levels": ["Высокий", "Средний", "Низкий"],
}

INFLUENCER_ACTIVITY_DEFAULTS: dict = {}

COMPETITOR_TRACKING_DEFAULTS = {
    "threat_levels": ["Низкий", "Средний", "Высокий"],
}

CUSTOMER_INTENT_DEFAULTS = {
    "intent_types": ["Покупка", "Вопрос", "Жалоба", "Отзыв", "Рекомендация"],
}

BRAND_MENTIONS_DEFAULTS: dict = {}

HASHTAG_ANALYSIS_DEFAULTS = {
    "max_hashtags": 10,
}

_DEFAULTS_SECTION_MAP = {
    "sentiment": "SENTIMENT_DEFAULTS",
    "trends": "TRENDS_DEFAULTS",
    "engagement": "ENGAGEMENT_DEFAULTS",
    "keywords": "KEYWORDS_DEFAULTS",
    "topics": "TOPICS_DEFAULTS",
    "toxicity": "TOXICITY_DEFAULTS",
    "demographics": "DEMOGRAPHICS_DEFAULTS",
    "viral_detection": "VIRAL_DETECTION_DEFAULTS",
    "influencer": "INFLUENCER_ACTIVITY_DEFAULTS",
    "competitor": "COMPETITOR_TRACKING_DEFAULTS",
    "intent": "CUSTOMER_INTENT_DEFAULTS",
    "brand_mentions": "BRAND_MENTIONS_DEFAULTS",
    "hashtag_analysis": "HASHTAG_ANALYSIS_DEFAULTS",
}


def _build_analysis_type_defaults() -> dict[str, dict]:
    """Auto-generate from AnalysisType enum + _DEFAULTS_SECTION_MAP."""
    from app.types.enums.analysis_types import AnalysisType

    defaults: dict[str, dict] = {}
    for at in AnalysisType:
        section_name = _DEFAULTS_SECTION_MAP.get(at.db_value)
        if section_name:
            defaults[at.db_value] = globals()[section_name]
    return defaults


ANALYSIS_TYPE_DEFAULTS = _build_analysis_type_defaults()


def get_analysis_defaults(analysis_type: str) -> dict:
    """Get active default contract parameters for one analysis type."""
    return ANALYSIS_TYPE_DEFAULTS.get(analysis_type, {})


def merge_with_defaults(analysis_types: list[str], scope: dict) -> dict:
    """Merge scenario scope parameters with active defaults for selected analysis types."""
    config = {**DEFAULT_ANALYSIS_PARAMS}

    for analysis_type in analysis_types:
        defaults = get_analysis_defaults(analysis_type)
        user_config = scope.get(analysis_type, scope.get(f"{analysis_type}_config", {}))
        if isinstance(user_config, dict):
            config[analysis_type] = {**defaults, **user_config}
        else:
            config[analysis_type] = dict(defaults)

    for key, value in scope.items():
        is_analysis_config = key in analysis_types or key.endswith("_config")
        if not is_analysis_config:
            config[key] = value

    return config
