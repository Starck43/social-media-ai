"""
Scenario builder — the shared core for the web wizard and the admin form.

Everything the two UIs do with a scenario goes through this module, so the
web step-by-step wizard and the admin form produce the same scope template,
validate the same prompt variables and show the same final prompt. It has no
UI of its own: it returns plain data the views pass to their templates.

Pieces:
- `ScenarioDraft` — the wizard state, the same fields a scenario stores.
- `build_scope_template(analysis_types)` — the auto-generated scope JSON from
  `ANALYSIS_TYPE_DEFAULTS`, keyed by the selected analysis types.
- `available_variables(media_type)` / `unknown_variables(prompt)` — the prompt
  variable registry and its validation.
- `final_prompt(draft, media_type, sample)` — the prompt that actually goes to
  the LLM, built with the production `PromptBuilder` (custom + JSON instruction
  from `JSONSchemaBuilder`), variables substituted by the caller's sample.
- `preview_blocks(draft)` — the same prompt decomposed for a nice preview UI:
  base prompt, common fields, schema fields, sample variables.
- `draft_from_scenario(scenario)` / `apply_draft(scenario, draft)` — serialise
  between the model and the draft, so edit and create share the same shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from app.types import ContentType, MediaType
from app.types.enums.analysis_types import AnalysisType
from app.utils.enum_helpers import get_enum_value


@dataclass
class ScenarioDraft:
    """The wizard's state — every field a scenario can carry.

    Both the web wizard and the admin form build this, then `apply_draft`
    writes it. Missing analysis/content types default to empty, matching the
    model's columns.
    """

    name: str
    description: Optional[str] = None
    task_type: str = "social"
    thinking_effort: str = "medium"
    is_active: bool = True
    is_default: bool = False
    content_types: list[str] = field(default_factory=list)
    analysis_types: list[str] = field(default_factory=list)
    analyze_type: Optional[str] = None
    scope: dict[str, Any] = field(default_factory=dict)
    base_prompt: Optional[str] = None
    media_overrides: dict[str, str] = field(default_factory=dict)
    summary_prompt: Optional[str] = None
    llm_strategy: Optional[str] = None
    text_llm_model_id: Optional[int] = None
    image_llm_model_id: Optional[int] = None
    video_llm_model_id: Optional[int] = None
    max_tokens: Optional[int] = None

    @property
    def include_media(self) -> bool:
        """True when non-text media analysis is enabled on this draft."""
        media = set(ScenarioBuilder.media_types_for(self.content_types))
        return bool(media - {"text"})

    @property
    def llm_model_id(self) -> Optional[int]:
        """Single selected model ID across legacy per-modality columns."""
        return self.text_llm_model_id or self.image_llm_model_id or self.video_llm_model_id

    @property
    def prompt_variables(self) -> list[str]:
        """Selected typed `PromptVariable` keys (from scope, inline legacy prompt, or task-type defaults)."""
        from app.types import PromptVariable

        scope = self.scope or {}
        if isinstance(scope, dict) and "prompt_variables" in scope:
            return PromptVariable.normalize_list(scope.get("prompt_variables"), task_type=self.task_type)
        detected = PromptVariable.extract_from_prompt(self.base_prompt, task_type=self.task_type)
        if detected:
            return detected
        return PromptVariable.default_for_task_type(self.task_type)

    @property
    def focus_options(self) -> list[str]:
        """Selected non-social focus option keys stored in scope."""
        scope = self.scope or {}
        raw = scope.get("focus_options") if isinstance(scope, dict) else None
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw if item]

    @property
    def media_type(self) -> MediaType:
        """The primary media type, derived from the supported media when set.

        The wizard's one base prompt is the text analysis prompt unless the
        user narrows the scenario to a single visual medium. Stored rows may
        still carry the legacy `ContentType` vocabulary, so both spellings are
        accepted here.
        """
        media = set(ScenarioBuilder.media_types_for(self.content_types))
        if media and media <= {"video"}:
            return MediaType.VIDEO
        if media and media <= {"image"}:
            return MediaType.IMAGE
        return MediaType.TEXT

    def for_media(self, media: MediaType) -> dict[str, Any]:
        """The runtime context a preview needs for one media type."""
        media_value = get_enum_value(media)
        base = {
            "platform_name": "VK",
            "source_type": "группа",
            "stats": {
                "total_posts": 12,
                "total_reactions": 34,
                "total_comments": 8,
                "avg_reactions_per_post": 2.8,
                "avg_comments_per_post": 0.7,
                "date_range": {"first": "01.10.2026", "last": "04.10.2026"},
            },
        }
        if media_value == "text":
            base["text"] = (
                "Пример поста №1: «Наш новый продукт уже в продаже — успейте по акции!»\n"
                "Пример поста №2: «Где мой заказ? Третий день без ответа, поддержка молчит»\n"
                "Пример поста №3: «Коллеги, кто уже попробовал новую версию? Делитесь мнением»"
            )
        else:
            base["count"] = 4
        return base


class ScenarioBuilder:
    """Pure helpers shared by the web wizard and the admin form."""

    #: The prompt fields a scenario carries — the base prompt is what every
    #: media type falls back to, `media_overrides` replace it per media type,
    #: `summary_prompt` drives the unified summary.
    PROMPT_FIELDS: tuple[str, ...] = (
        "base_prompt",
        "media_overrides",
        "summary_prompt",
    )

    @classmethod
    def build_scope_template(cls, analysis_types: list[str]) -> dict[str, Any]:
        """Auto-generate the scope JSON from the selected analysis types.

        Each selected type gets its default config (from
        `ANALYSIS_TYPE_DEFAULTS`), so a user who only ticks checkboxes still
        gets a working scope. The result is what `apply_draft` stores — no
        manual JSON needed in the web UI.
        """
        from app.core.analysis_constants import get_analysis_defaults

        scope: dict[str, Any] = {}
        for at in analysis_types or []:
            if at not in scope:
                defaults = get_analysis_defaults(at) or {}
                if defaults:
                    scope[at] = dict(defaults)
        return scope

    @classmethod
    def available_variables(cls, media_type: MediaType) -> dict[str, str]:
        """Variable name → description for one media type's overrides.

        Delegates to `PromptVariables`, the single registry the substitution
        code reads, so the offered list cannot drift from what actually
        substitutes at runtime.
        """
        from app.services.ai.prompt_variables import PromptVariables

        return dict(PromptVariables.get_variables_for_media_type(media_type))

    @classmethod
    def base_variables(cls) -> dict[str, str]:
        """The full variable registry the *base* prompt may use.

        Unlike the per-media sets, the base prompt is media-agnostic, so the
        offered list is the whole `AVAILABLE_VARIABLES` — the documented set
        including `date_range`, `source_name`, `scenario_name` and the
        scope-derived names.
        """
        from app.services.ai.prompt_variables import PromptVariables

        return dict(PromptVariables.AVAILABLE_VARIABLES)

    @classmethod
    def unknown_variables(cls, prompt: str) -> list[str]:
        """Placeholders in `prompt` that no known variable will fill.

        Delegates to `PromptVariables.validate_prompt` over the documented
        `AVAILABLE_VARIABLES` set, so the wizard's base prompt and the admin's
        preview agree with the validation on save.
        """
        from app.services.ai.prompt_variables import PromptVariables

        return PromptVariables.validate_prompt(prompt)

    @classmethod
    def transient_scenario(cls, draft: ScenarioDraft):
        """An in-memory `AgentScenario` from the draft, no DB row.

        `PromptBuilder.get_prompt` reads `base_prompt`, `media_overrides`,
        `scope`, `analysis_types` and the model ids off the scenario, so a
        transient instance lets the preview reuse the exact production prompt
        path.
        """
        from app.models import AgentScenario

        scenario = AgentScenario(
            name=draft.name,
            description=draft.description,
            task_type=draft.task_type,
            thinking_effort=draft.thinking_effort,
            content_types=draft.content_types,
            analysis_types=draft.analysis_types,
            scope=draft.scope or {},
            base_prompt=draft.base_prompt,
            media_overrides=dict(draft.media_overrides or {}),
            summary_prompt=draft.summary_prompt,
            llm_strategy=draft.llm_strategy,
            text_llm_model_id=draft.text_llm_model_id,
            image_llm_model_id=draft.image_llm_model_id,
            video_llm_model_id=draft.video_llm_model_id,
            max_tokens=draft.max_tokens,
        )
        scenario.id = None
        return scenario

    @classmethod
    def sanitize_scope(cls, scope: dict[str, Any], analysis_types: list[str]) -> dict[str, Any]:
        """Drop per-type configs for analysis types no longer selected.

        The wizard auto-fills scope from the ticked checkboxes; when a user
        unticks one, its config would otherwise linger and describe output the
        scenario no longer asks for. Custom variables (not named after an
        `AnalysisType`) always stay.
        """
        selected = set(analysis_types or [])
        cleaned: dict[str, Any] = {}
        for key, value in (scope or {}).items():
            if key in AnalysisType.all_db_values() and key not in selected:
                continue
            cleaned[key] = value
        return cleaned

    @classmethod
    def final_prompt(cls, draft: ScenarioDraft, media_type: MediaType, sample: Optional[dict] = None) -> str:
        """The prompt that would actually go to the LLM for one media type.

        Built through `PromptBuilder`, the same entry point the analyzer calls,
        so the preview cannot drift from production: a custom prompt (with
        variables substituted) or the default one, plus the JSON instruction
        with COMMON_FIELDS and the schema for the draft's analysis types.
        """
        from app.services.ai.prompts import PromptBuilder

        scenario = cls.transient_scenario(draft)
        context = dict(sample or {})
        context.update(draft.for_media(media_type))
        return PromptBuilder.get_prompt(media_type, scenario=scenario, **context)

    @classmethod
    def preview_blocks(cls, draft: ScenarioDraft) -> dict[str, Any]:
        """The final prompt decomposed for the preview UI.

        Returns the full assembled prompt per media plus the pieces the
        instructions are made of — the common fields, the analysis-type fields
        and the sample variables — so a reader sees exactly what the system adds
        to their own prompt before it reaches the model.
        """
        from app.services.ai.json_schema_builder import JSONSchemaBuilder

        scenario = cls.transient_scenario(draft)
        schema = JSONSchemaBuilder.build_schema(draft.analysis_types or [], draft.scope or {})

        common = {k: v for k, v in schema.items() if k in JSONSchemaBuilder.COMMON_FIELDS}
        type_fields = {k: v for k, v in schema.items() if k not in JSONSchemaBuilder.COMMON_FIELDS}

        media_previews: dict[str, str] = {}
        for media in (MediaType.TEXT, MediaType.IMAGE, MediaType.VIDEO, MediaType.AUDIO):
            media_previews[get_enum_value(media)] = cls.final_prompt(draft, media)

        return {
            "common_fields": common,
            "type_fields": type_fields,
            "media_previews": media_previews,
            "custom_prompt": draft.base_prompt or None,
            "has_custom": bool(draft.base_prompt),
            "base_media": get_enum_value(draft.media_type),
            "media_overrides": dict(draft.media_overrides or {}),
            "summary_prompt": draft.summary_prompt or None,
        }

    @classmethod
    def draft_from_scenario(cls, scenario) -> ScenarioDraft:
        """Snapshot a stored scenario into a wizard draft (for edit mode)."""
        from app.types import ScenarioTaskType, ThinkingEffort

        raw_strategy = (
            scenario.llm_strategy
            if isinstance(scenario.llm_strategy, str)
            else (scenario.llm_strategy.value if scenario.llm_strategy else None)
        )
        raw_effort = getattr(scenario, "thinking_effort", None)
        effort = ThinkingEffort.normalize(raw_effort) if raw_effort else ThinkingEffort.from_llm_strategy(raw_strategy)
        return ScenarioDraft(
            name=scenario.name,
            description=scenario.description,
            task_type=ScenarioTaskType.normalize(getattr(scenario, "task_type", None)),
            thinking_effort=effort,
            is_active=scenario.is_active,
            is_default=scenario.is_default,
            content_types=list(scenario.content_types or []),
            analysis_types=list(scenario.analysis_types or []),
            scope=dict(scenario.scope or {}),
            base_prompt=scenario.base_prompt,
            media_overrides=dict(scenario.media_overrides or {}),
            summary_prompt=scenario.summary_prompt,
            llm_strategy=raw_strategy,
            text_llm_model_id=scenario.text_llm_model_id,
            image_llm_model_id=scenario.image_llm_model_id,
            video_llm_model_id=scenario.video_llm_model_id,
            max_tokens=scenario.max_tokens,
        )

    @classmethod
    def apply_draft(cls, scenario, draft: ScenarioDraft) -> None:
        """Write the draft onto a scenario row (create or edit)."""
        from app.types import ScenarioTaskType, ThinkingEffort

        scenario.name = draft.name
        scenario.description = draft.description
        scenario.task_type = ScenarioTaskType.normalize(draft.task_type)
        scenario.thinking_effort = ThinkingEffort.normalize(draft.thinking_effort)
        scenario.is_active = draft.is_active
        scenario.is_default = draft.is_default
        scenario.content_types = list(draft.content_types)
        scenario.analysis_types = list(draft.analysis_types)
        scenario.scope = dict(draft.scope or {})
        scenario.base_prompt = draft.base_prompt
        scenario.media_overrides = dict(draft.media_overrides or {})
        scenario.summary_prompt = draft.summary_prompt
        scenario.llm_strategy = draft.llm_strategy
        scenario.text_llm_model_id = draft.text_llm_model_id
        scenario.image_llm_model_id = draft.image_llm_model_id
        scenario.video_llm_model_id = draft.video_llm_model_id
        scenario.max_tokens = draft.max_tokens

    @classmethod
    def content_types_for_media(cls, include_media: bool) -> list[str]:
        """Canonical content_types backing the simplified media toggle."""
        return ["text", "image", "video"] if include_media else ["text"]

    @classmethod
    def media_types_for(cls, content_types: list[str]) -> list[str]:
        """Distinct media types the given values need (text/image/video/audio).

        Accepts both the current `MediaType` values and the legacy
        `ContentType` vocabulary stored by older scenarios. Unknown values are
        ignored; write paths validate with `normalize_media_types` instead.
        """
        from app.types import ContentType

        media: set[str] = set()
        for value in content_types or []:
            member = MediaType.get_by_value(value)
            if member is not None:
                media.add(member.db_value)
                continue
            legacy = ContentType.get_by_value(value)
            if legacy is not None:
                media.add(legacy.required_media_type)
        return sorted(media)

    @classmethod
    def normalize_media_types(cls, values: list[str]) -> list[str]:
        """Canonical `MediaType` values for a write path, or raise `ValueError`.

        Legacy `ContentType` values (`posts`, `comments`, `videos`, …) are
        folded into the media they need, so a row saved before the collection
        intent became task-owned keeps opening and saving without loss.
        """
        from app.types import ContentType

        normalized: list[str] = []
        for value in values or []:
            member = MediaType.get_by_value(value)
            if member is None:
                legacy = ContentType.get_by_value(value)
                if legacy is None:
                    raise ValueError(f"Неизвестный тип медиа: {value}")
                member = MediaType.get_by_value(legacy.required_media_type)
            if member is not None and member.db_value not in normalized:
                normalized.append(member.db_value)
        return normalized


scenario_builder = ScenarioBuilder()
