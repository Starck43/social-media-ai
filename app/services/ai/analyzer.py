import hashlib
import json
import logging
import re
from datetime import UTC, date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from app.core.analysis_constants import DEFAULT_ANALYSIS_PARAMS
from app.core.config import settings
from app.models import AgentScenario, AIAnalytics, LLMModel, Source
from app.services.ai.analysis_context import analysis_fingerprint
from app.services.ai.analysis_stats import AnalysisStatsMixin
from app.services.ai.cache_pricing import CACHE_RATE_FIELDS, cache_price_usd, model_pricing_token_unit
from app.services.ai.chain_resolver import _normalize, _token_set_ratio, resolve_chain_async
from app.services.ai.content_classifier import ContentClassifier
from app.services.ai.dedup import batch_hash, filter_by_context_receipts, hashes_hash, item_hash
from app.services.ai.json_schema_builder import build_pydantic_model, validate_with_pydantic
from app.services.ai.llm_client import LLMClientFactory
from app.services.ai.prompts import PromptBuilder
from app.services.ai.scenario_schema import ScenarioOutputContract, ScenarioSchemaError, compile_scenario_output
from app.services.ai.theme_matcher import ThemeMatcher
from app.types import PeriodType
from app.types.enums.llm_types import MediaType
from app.utils.content_attachments import canonical_attachment_type
from app.utils.date_parsing import universal_date_parser
from app.utils.enum_helpers import get_enum_value
from app.utils.translit import translit_slug

logger = logging.getLogger(__name__)
_RECEIPT_FINGERPRINT = re.compile(r"[0-9a-f]{64}")

# Bounded failover for the text stage: the scenario's model first, then at
# most this many other active capable models (owner decision 2026-10-19).
TEXT_MODEL_FALLBACK_LIMIT = 2
MEDIA_BATCH_SIZE = 3
MAX_MEDIA_SAMPLE_URLS = 6


def _audio_gap_hashes(content: list[dict[str, Any]]) -> set[str]:
    """Posts carrying audio, which no analyzer modality reads.

    Audio stays in the evidence so the card can play it, but certifying such a
    post as fully covered would retire it from the staged queue with its audio
    unread. Its hash therefore stays out of the coverage list.
    """
    gaps: set[str] = set()
    for item in content:
        attachments = item.get("attachments")
        if not isinstance(attachments, list):
            continue
        if any(
            isinstance(attachment, dict) and canonical_attachment_type(attachment.get("type")) == "audio"
            for attachment in attachments
        ):
            gaps.add(item_hash(item))
    return gaps


def _provider_cost_for_usage_entry(entry: dict[str, Any]) -> tuple[bool, Decimal | None]:
    """Resolve client-owned or legacy raw provider cost without reading projections."""
    from app.services.ai.attempt_journal import provider_cost_evidence

    if "accounting_cost_reported" in entry:
        if entry.get("accounting_cost_reported") is not True:
            return False, None
        amount = entry.get("accounting_cost_usd")
        if amount is not None:
            return provider_cost_evidence({"total_cost": amount})
        return True, None
    raw_response = entry.get("provider_response")
    if isinstance(raw_response, dict):
        return provider_cost_evidence(raw_response)
    return False, None


def _projection_token_count(value: Any) -> int:
    """Keep valid raw counts; malformed projection values contribute zero."""
    return value if type(value) is int and value >= 0 else 0


def _analysis_error_kind(error: Exception) -> str:
    """Allowlisted categories only; never format provider messages or tracebacks."""
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "connection_error"
    if isinstance(error, OSError):
        return "io_error"
    if isinstance(error, ValueError):
        return "value_error"
    if isinstance(error, RuntimeError):
        return "runtime_error"
    return "unexpected_error"


async def _resolve_usage_tariff(entry: dict[str, Any]):
    """The tariff row for one usage entry, or None when it is not knowable.

    `request.llm_model_id` is written before the HTTP attempt, so it names
    exactly the row whose rates priced that call. A legacy envelope without it
    falls back to the provider-reported model string: names are no longer unique
    across personal catalogs, so the lookup is scoped to the acting owner and an
    ambiguous name stays unknown instead of borrowing another owner's rates.
    """
    row_id = entry.get("llm_model_row_id")
    if isinstance(row_id, int) and not isinstance(row_id, bool) and row_id > 0:
        return await LLMModel.objects.select_related("provider").get(id=row_id)

    model_id = entry.get("model_id")
    if not model_id:
        return None
    try:
        from app.core.personal_catalog_context import current_catalog_owner_id

        owner_id = current_catalog_owner_id()
    except Exception:
        # Cost accounting can run outside a worker/actor scope. An unbound
        # catalog keeps the legacy unique-name rule; it never guesses a row.
        owner_id = None
    query = LLMModel.objects.filter(model_id=model_id, is_active=True)
    if owner_id is not None:
        query = query.filter(owner_user_id=owner_id)
    rows = await query
    return rows[0] if len(rows) == 1 else None


def _seam_module() -> Any:
    """The dispatch seam module, or None when this build does not carry it."""
    try:
        from app.services.ai import dispatch_seam

        return dispatch_seam
    except Exception:
        return None


def _dispatch_denial_type() -> Any:
    """The seam denial class, or None when the seam is not importable."""
    seam = _seam_module()
    return getattr(seam, "DispatchDenial", None) if seam is not None else None


def _require_fallback_compatibility(previous: Any, following: Any) -> None:
    """Refuse a candidate fallback that would switch the funding class or payer (§5).

    Resolved defensively: an unbound catalog or an unwired seam skips the check
    and keeps the legacy candidate walk, never turning it into a new error.
    """
    seam = _seam_module()
    if seam is None:
        return
    try:
        from app.core.personal_catalog_context import current_catalog_owner_id
        from app.core.tenant_context import current_tenant_id

        owner = current_catalog_owner_id()
        tenant_id = current_tenant_id()
    except Exception:
        return
    if type(owner) is not int or owner <= 0:
        return
    seam.require_same_funding_class(
        previous,
        following,
        catalog_owner_id=owner,
        payer=f"tenant:{tenant_id}" if tenant_id is not None else None,
    )


class AIAnalyzer(AnalysisStatsMixin):
    """
    AI Analyzer with multi-LLM support.

    This service handles:
    — Classification of content by media type (text, image, video)
    — Selection of appropriate LLM providers for each content type
    — Parallel analysis using multiple specialized LLMs
    — Unification of results into a single comprehensive summary
    — Full LLM tracing for debugging and monitoring
    """

    def __init__(self):
        self.theme_matcher = ThemeMatcher()
        # Rows skipped by the scenario's relevance_filter since this instance was
        # created — the job handler reads it off to report in the job result.
        self.filtered_skipped = 0
        # Cumulative diagnostics for this instance, independent of saved rows.
        # Callers may inspect a delta; no raw provider result is exposed here.
        self.reported_errors = 0
        # Per-call durable coverage, including receipt hits whose analytics row
        # was later deleted. Callers use this only to retire matching staged rows.
        self.completed_hashes: set[str] = set()
        self.current_fingerprint: str | None = None

    def _record_result_error(self, result: Any) -> bool:
        """Record explicit client failure envelopes, not unknown/empty results."""
        if not isinstance(result, dict):
            return False
        response = result.get("response")
        parsed = result.get("parsed")
        analysis = parsed.get("analysis") if isinstance(parsed, dict) else parsed
        response_failed = isinstance(response, dict) and bool(response.get("error"))
        error_stub = isinstance(analysis, str) and (analysis.startswith("Timeout") or analysis.startswith("Error"))
        if response_failed or error_stub:
            self.reported_errors += 1
            return True
        return False

    async def _journal_paid_attempts(
        self,
        analysis_results: dict[str, Any],
        unified_summary: Optional[dict[str, Any]],
        source: Source,
        analysis_date: Optional[date],
        task_payload: Optional[dict[str, Any]] = None,
        *,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> None:
        """Durably record provider attempts before any analytics write decision.

        The daily row, job and digest cost columns and the model counters are
        mutable projections; a paid attempt whose projection is skipped
        (partial run colliding with an existing daily row, relevance-filtered
        day, failed batch) must still leave evidence. Called before the skip
        decisions so journaling never depends on them. Never breaks the
        analysis flow.
        """
        try:
            from app.services.ai.attempt_journal import record_analysis_attempts

            # Prompt targets and queue identity have different sources.
            if billing_execution and billing_execution.get("job_id") is not None:
                task_payload = billing_execution
            # A local coverage marker is not an HTTP attempt. Unusable
            # candidate envelopes are journaled before the next candidate.
            if analysis_results.get("text_analysis") == {"parsed": {}, "_submitted_text_hashes": []}:
                analysis_results = {k: v for k, v in analysis_results.items() if k != "text_analysis"}
            await record_analysis_attempts(
                analysis_results,
                unified_summary,
                source=source,
                analysis_date=analysis_date,
                task_payload=task_payload,
            )
        except Exception:
            logger.warning(
                "attempt_journal_write_failed source_id=%s",
                getattr(source, "id", None),
            )

    @staticmethod
    def _validate_stage_result(result: Any, output_contract: ScenarioOutputContract | None) -> Any:
        """Reject invalid semantic output while retaining its usage/audit envelope."""
        if output_contract is None or not isinstance(result, dict):
            return result
        response = result.get("response")
        if isinstance(response, dict) and response.get("error"):
            return result  # Keep existing client error semantics and usage.
        parsed = result.get("parsed")
        try:
            if not isinstance(parsed, dict) or not parsed:
                raise ScenarioSchemaError("output_object_required")
            validated = validate_with_pydantic(parsed, output_contract.model, strict=True)
        except ValueError:
            return {
                **result,
                "parsed": {},
                "response": {
                    **(response if isinstance(response, dict) else {}),
                    "error": "analysis_output_validation_failed",
                },
            }
        return {**result, "parsed": validated}

    async def analyze_content(
        self,
        content: list[dict],
        source: Source,
        force_reanalyze: bool = False,
        agent_scenario=None,
        trigger_config=None,
        task_payload: Optional[dict[str, Any]] = None,
        billing_execution: Optional[dict[str, Any]] = None,
        retry_of: Optional[AIAnalytics] = None,
    ) -> list[AIAnalytics]:
        """
        Analyze content as theme clusters; report grouping is a read-path concern.

        Args:
                content: List of content items
                source: Source being analyzed
                force_reanalyze: Legacy compatibility input; durable receipts remain authoritative
                agent_scenario: Already-resolved scenario (task's own). When given,
                        the tenant-default lookup is skipped, so a task's scenario
                        actually shapes the analysis instead of being silently ignored.
                task_payload: Task-specific parameters (brands, competitors, etc.)
                retry_of: The record an explicit detail-page retry re-runs. The run
                        adopts that record's date, fingerprint and chain, so it
                        updates the record instead of adding a sibling to the chain.

        Returns:
                List of AIAnalytics records (one per theme cluster per source per run)
        """
        self.completed_hashes = set()
        self.current_fingerprint = None
        return await self._analyze_content_by_themes(
            content,
            source,
            force_reanalyze=force_reanalyze,
            agent_scenario=agent_scenario,
            trigger_config=trigger_config,
            task_payload=task_payload,
            billing_execution=billing_execution,
            **({"retry_of": retry_of} if retry_of is not None else {}),
        )

    async def base_analyze_content(
        self,
        content: list[dict],
        source: Source,
        topic_chain_id: Optional[str] = None,
        parent_analysis_id: Optional[int] = None,
        analysis_date: Optional[date] = None,
        force_reanalyze: bool = False,
        analyze_type: Optional[str] = None,
        agent_scenario: Optional["AgentScenario"] = None,
        trigger_config: Optional[dict[str, Any]] = None,
        task_payload: Optional[dict[str, Any]] = None,
        billing_execution: Optional[dict[str, Any]] = None,
        retry_of: Optional[AIAnalytics] = None,
    ) -> Optional[AIAnalytics]:
        """
        Comprehensive analysis of collected content using multiple LLM providers.

        `trigger_config` and `task_payload` are passed in rather than read off
        the scenario: they live on the task that runs this analysis, and the
        scenario is shared by tasks whose payloads differ.

        Args:
                content: List of normalized content items
                source: Source from which content was collected
                topic_chain_id: Optional chain ID for ongoing topics
                parent_analysis_id: Optional parent analysis ID for threaded analysis
                analysis_date: Optional date to use for this analysis (defaults to today)
                force_reanalyze: Legacy compatibility input; durable receipts remain authoritative.
                agent_scenario: Already-resolved scenario (a task's own). When
                        given, the tenant-default lookup is skipped — the caller
                        resolved the scenario, so this analysis must use it.
                task_payload: Task-specific TARGET parameters (brands,
                        competitors, hashtags); injected into the prompt
                        instruction, never into the response schema.
                retry_of: The record this run re-runs: its date and fingerprint
                        become this run's identity.

        Returns:
                AIAnalytics object with complete analysis results or None if failed
        """
        # This method is also a supported direct entry point. Keep per-call
        # outcome state isolated when callers reuse one analyzer across sources.
        self.completed_hashes = set()
        self.current_fingerprint = None
        if not content:
            logger.warning(f"No content to analyze for source {source.id}")
            return None

        billing_execution = {"source_id": source.id, **(billing_execution or {})}

        # Load the scenario: the source no longer carries one. A caller that
        # resolved a scenario (a task's own) passes it in; everything else
        # (push ingest, CLI collect, agent collect) falls back to the tenant
        # default.
        if agent_scenario is None:
            try:
                default_sc = await AgentScenario.objects.get_default_scenario(tenant_id=source.tenant_id)
                if default_sc:
                    agent_scenario = default_sc
                    logger.info(f"Using tenant default scenario '{agent_scenario.name}' for source {source.id}")
            except Exception as error:
                logger.warning(
                    "analysis_context_resolution_failed source_id=%s error_kind=%s",
                    source.id,
                    _analysis_error_kind(error),
                )
                self.reported_errors += 1
                return None

        if agent_scenario is not None and not agent_scenario.is_active:
            self.reported_errors += 1
            logger.warning("analysis_context_inactive source_id=%s", source.id)
            return None

        # One immutable output contract for every modality and the save boundary.
        # Unsupported stored schemas stop before model selection/provider calls;
        # deriving a schema does not mutate the shared ORM scenario object.
        try:
            output_contract = compile_scenario_output(agent_scenario)
        except ScenarioSchemaError as error:
            self.reported_errors += 1
            logger.warning("analysis_schema_rejected error_code=%s", error.code)
            return None

        context_fingerprint = analysis_fingerprint(
            agent_scenario,
            trigger_config=trigger_config,
            task_payload=task_payload,
            # A run without a scenario has no compiled contract: the built-in
            # defaults are the effective schema, not an attribute of `None`.
            output_schema=output_contract.schema if output_contract is not None else None,
        )
        if retry_of is not None and getattr(retry_of, "analysis_date", None) is not None:
            # A retry is the same analysis context as the record it re-runs: the
            # original's date and fingerprint make the save land on that record
            # and let its receipts count for the owning task's next run. A record
            # without a context fingerprint (pre-receipt rows) keeps the computed
            # one: receipts reject any other shape.
            analysis_date = retry_of.analysis_date
            if _RECEIPT_FINGERPRINT.fullmatch(str(retry_of.analysis_fingerprint or "")):
                context_fingerprint = retry_of.analysis_fingerprint
        self.current_fingerprint = context_fingerprint
        # Resolve the exact-context receipt before any provider call. A legacy
        # force flag cannot bypass durable protection.
        fresh_content, previously_covered = await filter_by_context_receipts(
            content,
            source.id,
            source.tenant_id,
            context_fingerprint,
            agent_scenario.id if agent_scenario is not None and not force_reanalyze else None,
        )
        self.completed_hashes = set(previously_covered)
        if not fresh_content:
            logger.info("analysis_receipt_hit source_id=%s covered=%s", source.id, len(previously_covered))
            return None
        content = fresh_content

        # Prepare metadata
        content_stats = self._calculate_content_stats(content, analysis_date)
        platform_name = await self._get_platform_name(source)

        # Classify content by media type
        classified = ContentClassifier.classify_content(content)

        try:
            errors_before = self.reported_errors
            # Analyze each content type with appropriate LLM
            analysis_results = {}
            media_coverage_gaps = self._uncovered_media_hashes(
                None, ContentClassifier.uncovered_attachment_items(content)
            )

            # Media modalities follow the scenario's configured models: a
            # modality without a configured model is deliberately ignored rather
            # than treated as a coverage gap (owner decision 2026-10-19) — a
            # text-only scenario analyzes text and retires its posts without
            # waiting for media that nobody is configured to process.
            allow_media = self._scenario_allows_media(agent_scenario)
            if not allow_media:
                media_coverage_gaps = set()

            # Text analysis
            if classified[MediaType.TEXT.db_value]:
                text_result = await self._analyze_text(
                    classified[MediaType.TEXT.db_value],
                    agent_scenario,
                    content_stats,
                    platform_name,
                    source,
                    trigger_config,
                    task_payload,
                    output_contract=output_contract,
                    billing_execution=billing_execution,
                )
                if self._record_result_error(text_result):
                    # Preserve request/response usage for existing accounting;
                    # provider failure text is not a semantic analysis result.
                    text_result = {**text_result, "parsed": {}}
                if not isinstance(text_result, dict) or not text_result:
                    # No text model, an exception, or an empty envelope: there is
                    # no text coverage to certify. The local empty marker means
                    # a successful image sibling can never retire the unanalysed
                    # text rows as complete.
                    text_result = {"parsed": {}, "_submitted_text_hashes": []}
                elif not isinstance(text_result.get("parsed"), dict) or not text_result.get("parsed"):
                    # Failed or empty parsed output keeps the usage envelope but
                    # still certifies no text rows; never trust a provider marker.
                    text_result = {**text_result, "parsed": {}, "_submitted_text_hashes": []}
                if text_result:
                    analysis_results["text_analysis"] = text_result

            # Image analysis
            if allow_media and classified[MediaType.IMAGE.db_value]:
                if await self._get_llm_model(agent_scenario, MediaType.IMAGE) is None:
                    # No image model configured: per the coverage decision above,
                    # the modality is skipped and keeps no posts unretired.
                    logger.info(
                        f"Image analysis ignored: no image model configured for source {source.id} "
                        f"({len(classified[MediaType.IMAGE.db_value])} image items in batch)"
                    )
                else:
                    image_result = await self._analyze_images(
                        classified[MediaType.IMAGE.db_value],
                        agent_scenario,
                        platform_name,
                        trigger_config,
                        task_payload,
                        output_contract=output_contract,
                        billing_execution=billing_execution,
                    )
                    if self._record_result_error(image_result):
                        # Preserve request/response usage for existing accounting;
                        # provider failure text is not a semantic analysis result.
                        image_result = {**image_result, "parsed": {}}
                    media_coverage_gaps.update(
                        self._uncovered_media_hashes(image_result, classified[MediaType.IMAGE.db_value])
                    )
                    if image_result:
                        analysis_results["image_analysis"] = image_result

            # Video analysis
            if allow_media and classified[MediaType.VIDEO.db_value]:
                if await self._get_llm_model(agent_scenario, MediaType.VIDEO) is None:
                    logger.info(
                        f"Video analysis ignored: no video model configured for source {source.id} "
                        f"({len(classified[MediaType.VIDEO.db_value])} video items in batch)"
                    )
                else:
                    video_result = await self._analyze_videos(
                        classified[MediaType.VIDEO.db_value],
                        agent_scenario,
                        platform_name,
                        trigger_config,
                        task_payload,
                        output_contract=output_contract,
                        billing_execution=billing_execution,
                    )
                    if self._record_result_error(video_result):
                        # Preserve request/response usage for existing accounting;
                        # provider failure text is not a semantic analysis result.
                        video_result = {**video_result, "parsed": {}}
                    media_coverage_gaps.update(
                        self._uncovered_media_hashes(video_result, classified[MediaType.VIDEO.db_value])
                    )
                    if video_result:
                        analysis_results["video_analysis"] = video_result

            # Failed envelopes retain tracing/usage above, but their parsed
            # stubs must not become conclusions or influence theme matching.
            has_results = any(result and result.get("parsed") for result in analysis_results.values())

            # A model may answer with a refusal instead of the scenario schema
            # («Недостаточно данных для анализа. Контент не предоставлен.»).
            # Saving that answer as an analysis poisons the theme grouping
            # («без темы», no title, no coverage truth) and, via stored
            # content_hashes, blocks the records from ever being retried. A
            # refusal is "no results": the batch stays staged, the attempt is
            # counted by the usual failed-batch path, and the next run — with a
            # content-carrying prompt or a working model — analyzes it.
            from app.services.ai.model_suitability import is_refusal_summary

            if has_results and is_refusal_summary(
                (analysis_results.get("text_analysis", {}).get("parsed", {}) or {}).get("summary")
            ):
                logger.warning(
                    "analyze_refusal_detected source_id=%s — the model refused to analyze; "
                    "keeping the batch staged for a retry instead of saving the refusal",
                    source.id,
                )
                has_results = False

            if not has_results:
                logger.warning(f"No meaningful analysis results for source {source.id}, skipping save")
                # Paid attempts still need evidence even when nothing is saved.
                await self._journal_paid_attempts(
                    analysis_results, None, source, date.today(), task_payload, billing_execution=billing_execution
                )
                return None

            # Create unified summary if multiple analyses
            unified_summary = await self._create_unified_summary(
                analysis_results, agent_scenario, billing_execution=billing_execution
            )
            if self._record_result_error(unified_summary):
                unified_summary = {**unified_summary, "parsed": {}}

            # Auto-generate topic_chain_id if not provided
            # Phase 1: use resolve_chain_async for proper lookup by topic_hint
            main_topics = (analysis_results.get("text_analysis", {}).get("parsed", {}) or {}).get("main_topics") or []
            # Extract topic_hint from LLM response (Phase 1: normalize + lookup existing)
            text_parsed = (analysis_results.get("text_analysis", {}) or {}).get("parsed") or {}
            topic_hint: str | None = text_parsed.get("topic_hint")
            if unified_summary:
                topic_hint = unified_summary.get("topic_hint") or topic_hint

            if retry_of is not None and getattr(retry_of, "topic_chain_id", None):
                # The retried record keeps its chain: a retry is not a new step.
                topic_chain_id = retry_of.topic_chain_id
                chain_label = getattr(retry_of, "chain_label", None) or topic_chain_id
                normalized_label = getattr(retry_of, "normalized_label", None) or _normalize(topic_chain_id)
            elif not topic_chain_id:
                if topic_hint:
                    # resolve_chain does normalization + lookup in ai_analytics by topic_hint
                    topic_chain_id, chain_label = await resolve_chain_async(source.tenant_id, source.id, topic_hint)
                    normalized_label = _normalize(topic_hint)
                    logger.info(f"Chain resolved: {topic_chain_id} for source {source.id} via hint={topic_hint!r}")
                else:
                    # Fallback to source+scenario-based ID (no topic_hint in LLM response)
                    topic_chain_id = await self._generate_topic_chain_id(source, main_topics, agent_scenario)
                    chain_label = self._resolve_chain_label(main_topics, analysis_results)
                    normalized_label = _normalize(chain_label) if chain_label else None
                    logger.info(f"Using topic chain: {topic_chain_id} for source {source.id}")
            else:
                chain_label = self._resolve_chain_label(main_topics, analysis_results)
                normalized_label = _normalize(chain_label) if chain_label else None

            # Text sampling is not full-batch coverage. This private envelope
            # field is produced by _analyze_text, not by provider parsed output.
            content_hashes = [item_hash(item) for item in content]
            coverage_limited = False
            text_coverage_limited = False
            text_result = analysis_results.get("text_analysis")
            if isinstance(text_result, dict) and "_submitted_text_hashes" in text_result:
                submitted = text_result["_submitted_text_hashes"]
                text_hashes = {item_hash(item) for item in classified[MediaType.TEXT.db_value]}
                valid = type(submitted) is list and all(
                    type(value) is str and value in text_hashes for value in submitted
                )
                omitted = text_hashes - (set(submitted) if valid else set())
                content_hashes = [value for value in content_hashes if value not in omitted]
                coverage_limited = bool(omitted)
                text_coverage_limited = bool(omitted)

            if media_coverage_gaps:
                # One missing attachment keeps its parent post unretired, even
                # when another modality produced useful output for that post.
                content_hashes = [value for value in content_hashes if value not in media_coverage_gaps]
                coverage_limited = True

            # Audio is displayed but never analysed: no modality reads an audio
            # body, so its parent post must not be certified as fully covered.
            audio_gaps = _audio_gap_hashes(content)
            if audio_gaps:
                content_hashes = [value for value in content_hashes if value not in audio_gaps]
                coverage_limited = True

            media_sampled = False
            media_urls_analyzed = 0
            media_urls_total = 0
            for key in ("image_analysis", "video_analysis"):
                mod_result = analysis_results.get(key)
                if isinstance(mod_result, dict) and mod_result.get("_media_sampled") is True:
                    media_sampled = True
                    analyzed_val = mod_result.get("_media_urls_analyzed")
                    total_val = mod_result.get("_media_urls_total")
                    if type(analyzed_val) is int and analyzed_val >= 0:
                        media_urls_analyzed += analyzed_val
                    if type(total_val) is int and total_val >= 0:
                        media_urls_total += total_val

            # Save comprehensive analysis
            analysis = await self._save_analysis(
                analysis_results,
                unified_summary,
                source,
                content_stats,
                platform_name,
                agent_scenario,
                topic_chain_id,
                chain_label,
                normalized_label=normalized_label,
                parent_analysis_id=parent_analysis_id,
                analysis_date=analysis_date,
                content_hash=(
                    (hashes_hash(content_hashes) if content_hashes else None)
                    if coverage_limited
                    else batch_hash(content)
                ),
                content_hashes=content_hashes,
                coverage_limited=coverage_limited,
                text_coverage_limited=text_coverage_limited,
                media_coverage_limited=bool(media_coverage_gaps),
                audio_coverage_limited=bool(audio_gaps),
                media_sampled=media_sampled,
                media_urls_analyzed=media_urls_analyzed,
                media_urls_total=media_urls_total,
                reported_partial=self.reported_errors > errors_before,
                task_payload=task_payload,
                trigger_config=trigger_config,
                output_contract=output_contract,
                analysis_fingerprint=context_fingerprint,
                replace_body_of=getattr(retry_of, "id", None),
                producer_job_id=billing_execution.get("job_id"),
                billing_execution=billing_execution,
            )
            if analysis is not None:
                persisted_hashes = (getattr(analysis, "summary_data", None) or {}).get("content_hashes") or []
                self.completed_hashes.update(value for value in persisted_hashes if type(value) is str)

            return analysis

        except Exception as e:
            from app.services.billing.errors import raise_personal_billing_block

            # A dispatch denial is not a failed analysis: it ends the stage as a denial.
            denial_type = _dispatch_denial_type()
            if denial_type is not None and isinstance(e, denial_type):
                raise
            raise_personal_billing_block(e)
            self.reported_errors += 1
            logger.error("analysis_failed stage=base error_kind=%s", _analysis_error_kind(e))
            return None

    async def _analyze_content_by_themes(
        self,
        content: list[dict],
        source: Source,
        force_reanalyze: bool = False,
        agent_scenario: "AgentScenario" = None,
        trigger_config: "dict | None" = None,
        task_payload: "dict | None" = None,
        billing_execution: Optional[dict[str, Any]] = None,
        retry_of: Optional[AIAnalytics] = None,
    ) -> list[AIAnalytics]:
        """
        Analyze content with automatic theme detection and linking.

        Args:
                content: List of content items
                source: Source being analyzed
                force_reanalyze: Legacy compatibility input; durable receipts remain authoritative
                task_payload: Task-specific parameters (brands, competitors, etc.)

        Returns:
                List of AIAnalytics records (typically one record with theme linking)
        """
        if not content:
            logger.warning(f"No content to analyze for source {source.id}")
            return []

        analysis = await self.base_analyze_content(
            content,
            source,
            force_reanalyze=force_reanalyze,
            agent_scenario=agent_scenario,
            trigger_config=trigger_config,
            task_payload=task_payload,
            billing_execution=billing_execution,
            **({"retry_of": retry_of} if retry_of is not None else {}),
        )
        if not analysis:
            return []

        if retry_of is None:
            # Apply theme linking; a retried record keeps its own chain.
            await self._auto_link_to_existing_theme(
                analysis,
                source,
                **(
                    {"producer_job_id": billing_execution["job_id"]}
                    if billing_execution and billing_execution.get("job_id")
                    else {}
                ),
            )

        return [analysis]

    async def _auto_link_to_existing_theme(
        self, analysis: AIAnalytics, source: Source, *, producer_job_id: int | None = None
    ):
        """
        Automatically link analysis to existing theme if topics match.

        Args:
                analysis: Newly created AIAnalytics record
                source: Source being analyzed
        """
        try:
            # Safely convert JSON field to dict
            summary_dict = analysis.summary_data or {}

            # Extract main_topics from analysis results
            main_topics = self._extract_main_topics(summary_dict)

            if not main_topics:
                logger.debug(f"No main_topics found for analysis {analysis.id}")
                return

            # Update analysis with main_topics for future matching
            await AIAnalytics.objects.update_by_id(
                analysis.id, main_topics=main_topics, _producer_job_id=producer_job_id
            )

            # Find similar existing analytics using pre-initialized matcher
            similar_analytics = await self.theme_matcher.find_similar_analytics(main_topics, source.id)

            if similar_analytics and similar_analytics.topic_chain_id:
                # Link to existing theme chain
                await AIAnalytics.objects.update_by_id(
                    analysis.id,
                    _producer_job_id=producer_job_id,
                    topic_chain_id=similar_analytics.topic_chain_id,
                    chain_label=similar_analytics.chain_label or similar_analytics.topic_chain_id,
                )
                logger.info(
                    f"Auto-linked analysis {analysis.id} to existing theme chain: "
                    f"{similar_analytics.topic_chain_id}"
                )

        except Exception as e:
            logger.error(f"Error in auto theme linking: {e}")

    def _extract_main_topics(self, summary_data: dict) -> list[str]:
        """
        Extract main_topics from analysis summary data.
        """
        try:
            # Try text analysis first
            text_analysis = summary_data.get("multi_llm_analysis", {}).get("text_analysis", {})
            if text_analysis and "main_topics" in text_analysis:
                return text_analysis["main_topics"]

            # Try unified summary
            unified_summary = summary_data.get("unified_summary", {})
            if unified_summary and "main_topics" in unified_summary:
                return unified_summary["main_topics"]

            # Fallback to empty list
            return []

        except Exception as e:
            logger.warning(f"Error extracting main_topics: {e}")
            return []

    async def _analyze_text(
        self,
        text_items: list[dict],
        agent_scenario: Optional[AgentScenario],
        content_stats: dict[str, Any],
        platform_name: str,
        source: Source,
        trigger_config: Optional[dict[str, Any]] = None,
        task_payload: Optional[dict[str, Any]] = None,
        *,
        output_contract: ScenarioOutputContract | None = None,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Analyze text content using text LLM provider."""
        try:
            if output_contract is None:
                output_contract = compile_scenario_output(agent_scenario)
            # Get LLM provider for text
            model = await self._get_llm_model(agent_scenario, MediaType.TEXT)
            if not model:
                logger.warning("No text LLM provider configured, skipping text analysis")
                return None

            # Prepare text content
            selected_text = ContentClassifier.select_text_content(text_items)
            if not selected_text:
                # No text can reach the prompt: do not pay for an empty sample.
                return {"parsed": {}, "_submitted_text_hashes": []}
            text_content = ContentClassifier.prepare_text_content(text_items)

            # Build prompt using new unified system
            source_type = getattr(source, "source_type", None)
            stype = get_enum_value(source_type) if source_type else ""

            prompt = PromptBuilder.get_prompt(
                MediaType.TEXT,
                scenario=agent_scenario,
                task_payload=task_payload,
                text=text_content,
                stats=content_stats,
                platform_name=platform_name,
                source_type=stype,
                trigger_config=trigger_config,
            )
            pydantic_model = output_contract.model if output_contract is not None else None
            if output_contract is not None:
                prompt += "\n\nОтвет должен соответствовать JSON Schema:\n" + json.dumps(
                    output_contract.schema, ensure_ascii=False
                )
            kwargs: dict[str, Any] = {}
            if agent_scenario and agent_scenario.max_tokens:
                kwargs["max_tokens"] = agent_scenario.max_tokens
            if (effort := getattr(agent_scenario, "thinking_effort", None)) is not None:
                kwargs["scenario_effort"] = effort
            if effort == "low":
                kwargs.setdefault("temperature", 0.1)
            if billing_execution is not None:
                kwargs["personal_billing_execution"] = billing_execution
                kwargs["personal_billing_stage"] = "text_analysis"

            # Create LLM client and analyze. Bounded failover: the scenario's
            # model first, then other active capable models — a transport
            # failure or an unusable answer on one model must not zero the
            # whole batch when a working replacement exists (owner-approved
            # behavior). Every attempt is journalled and priced separately.
            candidates = [model]
            try:
                from app.models.managers.llm_model_manager import LLMModelManager

                for extra in await LLMModelManager().capability_candidates(
                    "text", exclude_id=model.id, limit=TEXT_MODEL_FALLBACK_LIMIT
                ):
                    if all(extra.id != kept.id for kept in candidates):
                        candidates.append(extra)
            except Exception as fallback_error:  # noqa: BLE001 — failover is best-effort
                logger.warning("text_fallback_candidates_failed error_kind=%s", _analysis_error_kind(fallback_error))

            result = None
            last_error_kind = None
            previous_candidate = None
            for candidate in candidates:
                if previous_candidate is not None:
                    # A class/payer switch is a denial, not a fallback; it ends the stage.
                    _require_fallback_compatibility(previous_candidate, candidate)
                previous_candidate = candidate
                client = LLMClientFactory.create(candidate)
                try:
                    result = await client.analyze(prompt, pydantic_model=pydantic_model, **dict(kwargs))
                    result = self._validate_stage_result(result, output_contract)
                except Exception as e:
                    from app.services.billing.errors import raise_personal_billing_block

                    # A dispatch denial never becomes a fallback envelope or a next try.
                    denial_type = _dispatch_denial_type()
                    if denial_type is not None and isinstance(e, denial_type):
                        raise
                    raise_personal_billing_block(e)
                    self.reported_errors += 1
                    last_error_kind = _analysis_error_kind(e)
                    logger.warning(
                        "text_analysis_attempt_failed model_id=%s error_kind=%s", candidate.id, last_error_kind
                    )
                    result = None
                    continue
                response = result.get("response") if isinstance(result, dict) else None
                if (
                    isinstance(result, dict)
                    and isinstance(result.get("parsed"), dict)
                    and result.get("parsed")
                    and not (isinstance(response, dict) and response.get("error"))
                ):
                    logger.info(f"Text analysis completed using {candidate.name}")
                    break
                if (
                    isinstance(result, dict)
                    and isinstance(result.get("request"), dict)
                    and result["request"].get("dispatch_id")
                ):
                    await self._journal_paid_attempts(
                        {"text_analysis": result},
                        None,
                        source,
                        date.today(),
                        task_payload,
                        billing_execution=billing_execution,
                    )
                logger.warning(
                    "text_analysis_attempt_unusable model_id=%s (trying a fallback model)",
                    candidate.id,
                )
                result = None
            if result is None:
                if last_error_kind:
                    logger.error("analysis_failed stage=text error_kind=%s", last_error_kind)
                return None

            if isinstance(result, dict):
                # Keep this local coverage evidence outside parsed output, and
                # never trust a provider-supplied field with the same name.
                response = result.get("response")
                useful = bool(result.get("parsed")) and not (isinstance(response, dict) and response.get("error"))
                return {
                    **result,
                    "_submitted_text_hashes": [item_hash(item) for item in selected_text] if useful else [],
                }
            return result

        except Exception as e:
            from app.services.billing.errors import raise_personal_billing_block

            # A dispatch denial is not a failed analysis: it ends the stage as a denial.
            denial_type = _dispatch_denial_type()
            if denial_type is not None and isinstance(e, denial_type):
                raise
            raise_personal_billing_block(e)
            self.reported_errors += 1
            logger.error("analysis_failed stage=text error_kind=%s", _analysis_error_kind(e))
            return None

    @staticmethod
    def _uncovered_media_hashes(result: Any, media_items: list[dict]) -> set[str]:
        """Coverage gaps are not inferred provider failures or retry commands."""
        expected = {item_hash(item) for item in media_items}
        if not isinstance(result, dict) or not isinstance(result.get("parsed"), dict) or not result["parsed"]:
            return expected
        # Actual media methods supply private local evidence; retain the legacy
        # useful-envelope contract when older adapters have no such field.
        if "_unsubmitted_media_hashes" not in result:
            return set()
        omitted = result["_unsubmitted_media_hashes"]
        if type(omitted) is not list or any(type(value) is not str or value not in expected for value in omitted):
            return expected
        return set(omitted)

    @staticmethod
    def _select_media_sample_urls(
        media_items: list[dict], media_urls: list[str], limit: int = MAX_MEDIA_SAMPLE_URLS
    ) -> list[str]:
        """Deduplicate media URLs and spread a bounded sample across distinct posts."""
        unique_urls = list(dict.fromkeys(url for url in media_urls if isinstance(url, str) and url))
        if len(unique_urls) <= limit:
            return unique_urls
        selected: list[str] = []
        seen_urls: set[str] = set()
        seen_posts: set[str] = set()
        for item in media_items:
            url = item.get("media_url")
            if not isinstance(url, str) or not url or url in seen_urls or url not in unique_urls:
                continue
            post_key = item_hash(item)
            if post_key in seen_posts:
                continue
            seen_posts.add(post_key)
            seen_urls.add(url)
            selected.append(url)
            if len(selected) >= limit:
                return selected
        for url in unique_urls:
            if url not in seen_urls:
                seen_urls.add(url)
                selected.append(url)
                if len(selected) >= limit:
                    break
        return selected

    @staticmethod
    def _merge_media_batch_results(results: list[dict[str, Any]]) -> dict[str, Any]:
        """Combine bounded media batch responses without discarding usage or parsed fields."""
        if len(results) == 1:
            return results[0]
        merged_parsed: dict[str, Any] = {}
        summaries: list[str] = []
        total_prompt = 0
        total_completion = 0
        for res in results:
            parsed = res.get("parsed") if isinstance(res.get("parsed"), dict) else {}
            for key, value in parsed.items():
                if key in ("summary", "analysis_summary") and isinstance(value, str) and value.strip():
                    if value.strip() not in summaries:
                        summaries.append(value.strip())
                elif isinstance(value, list):
                    existing = merged_parsed.setdefault(key, [])
                    for entry in value:
                        if entry not in existing:
                            existing.append(entry)
                elif key not in merged_parsed and value not in (None, "", []):
                    merged_parsed[key] = value
            usage = (res.get("response") or {}).get("usage") if isinstance(res.get("response"), dict) else None
            if isinstance(usage, dict):
                if type(usage.get("prompt_tokens")) is int:
                    total_prompt += usage["prompt_tokens"]
                if type(usage.get("completion_tokens")) is int:
                    total_completion += usage["completion_tokens"]
        if summaries:
            merged_parsed["summary"] = " ".join(summaries)
        last = dict(results[-1])
        last["parsed"] = merged_parsed
        if total_prompt or total_completion:
            resp = dict(last.get("response") or {})
            resp["usage"] = {"prompt_tokens": total_prompt, "completion_tokens": total_completion}
            last["response"] = resp
        return last

    async def _analyze_media_modality(
        self,
        media_items: list[dict],
        media_type: MediaType,
        agent_scenario: Optional[AgentScenario],
        platform_name: str,
        trigger_config: Optional[dict[str, Any]] = None,
        task_payload: Optional[dict[str, Any]] = None,
        *,
        output_contract: ScenarioOutputContract | None = None,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Analyze image or video attachments with bounded batching and model fallback."""
        stage = str(get_enum_value(media_type) or getattr(media_type, "db_value", None) or media_type)
        billing_stage = f"{stage}_analysis"
        try:
            if output_contract is None:
                output_contract = compile_scenario_output(agent_scenario)
            provider = await self._get_llm_model(agent_scenario, media_type)
            if not provider:
                logger.warning("No %s LLM provider configured, skipping %s analysis", stage, stage)
                return None

            media_urls = ContentClassifier.get_media_urls(media_items)
            if not media_urls:
                return None

            unique_urls = list(dict.fromkeys(u for u in media_urls if isinstance(u, str) and u))
            sampled_urls = self._select_media_sample_urls(media_items, media_urls)
            sampled_set = set(sampled_urls)
            url_batches = [
                sampled_urls[i : i + MEDIA_BATCH_SIZE] for i in range(0, len(sampled_urls), MEDIA_BATCH_SIZE)
            ]

            candidates = [provider]
            try:
                from app.models.managers.llm_model_manager import LLMModelManager

                for extra in await LLMModelManager().capability_candidates(
                    stage, exclude_id=getattr(provider, "id", None), limit=TEXT_MODEL_FALLBACK_LIMIT
                ):
                    if all(getattr(extra, "id", None) != getattr(kept, "id", None) for kept in candidates):
                        candidates.append(extra)
            except Exception as fallback_error:  # noqa: BLE001 — failover is best-effort
                logger.warning(
                    "%s_fallback_candidates_failed error_kind=%s", stage, _analysis_error_kind(fallback_error)
                )

            pydantic_model = output_contract.model if output_contract is not None else None
            schema_suffix = (
                "\n\nОтвет должен соответствовать JSON Schema:\n"
                + json.dumps(output_contract.schema, ensure_ascii=False)
                if output_contract is not None
                else ""
            )

            batch_results: list[dict[str, Any]] = []
            succeeded_urls: set[str] = set()
            had_error = False
            last_failure_envelope: dict[str, Any] | None = None

            for batch_urls in url_batches:
                prompt = (
                    PromptBuilder.get_prompt(
                        media_type,
                        scenario=agent_scenario,
                        task_payload=task_payload,
                        count=len(batch_urls),
                        platform_name=platform_name,
                        trigger_config=trigger_config,
                    )
                    + schema_suffix
                )
                kwargs: dict[str, Any] = {"media_urls": batch_urls}
                if agent_scenario and agent_scenario.max_tokens:
                    kwargs["max_tokens"] = agent_scenario.max_tokens
                if (effort := getattr(agent_scenario, "thinking_effort", None)) is not None:
                    kwargs["scenario_effort"] = effort
                if effort == "low":
                    kwargs.setdefault("temperature", 0.1)
                if billing_execution is not None:
                    kwargs["personal_billing_execution"] = billing_execution
                    kwargs["personal_billing_stage"] = billing_stage

                batch_result = None
                previous_candidate = None
                for candidate in candidates:
                    if previous_candidate is not None:
                        _require_fallback_compatibility(previous_candidate, candidate)
                    previous_candidate = candidate
                    try:
                        client = LLMClientFactory.create(candidate)
                        res = await client.analyze(prompt, pydantic_model=pydantic_model, **dict(kwargs))
                        res = self._validate_stage_result(res, output_contract)
                    except Exception as e:
                        from app.services.billing.errors import raise_personal_billing_block

                        denial_type = _dispatch_denial_type()
                        if denial_type is not None and isinstance(e, denial_type):
                            raise
                        raise_personal_billing_block(e)
                        had_error = True
                        logger.warning(
                            "%s_attempt_failed model_id=%s error_kind=%s",
                            billing_stage,
                            getattr(candidate, "id", None),
                            _analysis_error_kind(e),
                        )
                        continue
                    response = res.get("response") if isinstance(res, dict) else None
                    if (
                        isinstance(res, dict)
                        and isinstance(res.get("parsed"), dict)
                        and res.get("parsed")
                        and not (isinstance(response, dict) and response.get("error"))
                    ):
                        batch_result = res
                        break
                    had_error = True
                    if isinstance(res, dict):
                        last_failure_envelope = res
                if batch_result is not None and isinstance(batch_result.get("parsed"), dict) and batch_result["parsed"]:
                    batch_results.append(batch_result)
                    succeeded_urls.update(batch_urls)

            if not batch_results:
                if last_failure_envelope is not None:
                    return {
                        **last_failure_envelope,
                        "_unsubmitted_media_hashes": [item_hash(item) for item in media_items],
                    }
                if had_error:
                    self.reported_errors += 1
                logger.error("analysis_failed stage=%s error_kind=no_usable_media_output", stage)
                return None

            merged = self._merge_media_batch_results(batch_results)
            logger.info(
                "%s analysis completed, analyzed %s/%s %ss",
                stage.capitalize(),
                len(succeeded_urls),
                len(media_urls),
                stage,
            )
            covered_post_hashes = {item_hash(item) for item in media_items if item.get("media_url") in succeeded_urls}
            failed_selected_post_hashes = {
                item_hash(item)
                for item in media_items
                if item.get("media_url") in sampled_set and item.get("media_url") not in succeeded_urls
            }
            missing_url_post_hashes = {item_hash(item) for item in media_items if not item.get("media_url")}
            unsubmitted = list(
                dict.fromkeys(
                    h
                    for item in media_items
                    for h in (item_hash(item),)
                    if h in missing_url_post_hashes or h in failed_selected_post_hashes or h not in covered_post_hashes
                )
            )
            return {
                **merged,
                "_unsubmitted_media_hashes": unsubmitted,
                "_media_sampled": bool(len(sampled_urls) < len(unique_urls) and succeeded_urls),
                "_media_urls_analyzed": len(succeeded_urls),
                "_media_urls_total": len(unique_urls),
            }

        except Exception as e:
            from app.services.billing.errors import raise_personal_billing_block

            denial_type = _dispatch_denial_type()
            if denial_type is not None and isinstance(e, denial_type):
                raise
            raise_personal_billing_block(e)
            self.reported_errors += 1
            logger.error("analysis_failed stage=%s error_kind=%s", stage, _analysis_error_kind(e))
            return None

    async def _analyze_images(
        self,
        image_items: list[dict],
        agent_scenario: Optional[AgentScenario],
        platform_name: str,
        trigger_config: Optional[dict[str, Any]] = None,
        task_payload: Optional[dict[str, Any]] = None,
        *,
        output_contract: ScenarioOutputContract | None = None,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Analyze images using image LLM provider."""
        return await self._analyze_media_modality(
            image_items,
            MediaType.IMAGE,
            agent_scenario,
            platform_name,
            trigger_config,
            task_payload,
            output_contract=output_contract,
            billing_execution=billing_execution,
        )

    async def _analyze_videos(
        self,
        video_items: list[dict],
        agent_scenario: Optional[AgentScenario],
        platform_name: str,
        trigger_config: Optional[dict[str, Any]] = None,
        task_payload: Optional[dict[str, Any]] = None,
        *,
        output_contract: ScenarioOutputContract | None = None,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Analyze videos using video LLM provider."""
        return await self._analyze_media_modality(
            video_items,
            MediaType.VIDEO,
            agent_scenario,
            platform_name,
            trigger_config,
            task_payload,
            output_contract=output_contract,
            billing_execution=billing_execution,
        )

    async def _create_unified_summary(
        self,
        analysis_results: dict[str, Any],
        agent_scenario: Optional[AgentScenario],
        *,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """
        Create unified summary from multiple analysis results.

        This combines insights from text, image, and video analyses into
        a single coherent summary with actionable insights.
        """
        if len(analysis_results) <= 1:
            # Only one type of analysis, no need to unify
            return None

        try:
            # Get default text provider for summary creation
            model = await self._get_llm_model(agent_scenario, MediaType.TEXT)
            if not model:
                logger.warning("No text LLM provider for unified summary")
                return None

            # Extract parsed results
            text_analysis = analysis_results.get("text_analysis", {}).get("parsed", {})
            image_analysis = analysis_results.get("image_analysis", {}).get("parsed", {})
            video_analysis = analysis_results.get("video_analysis", {}).get("parsed", {})

            # Build unification prompt using new unified system
            prompt = PromptBuilder.get_unified_summary_prompt(
                text_analysis, image_analysis, video_analysis, scenario=agent_scenario
            )

            # Create summary
            client = LLMClientFactory.create(model)
            kwargs: dict[str, Any] = {}
            if agent_scenario and agent_scenario.max_tokens:
                kwargs["max_tokens"] = agent_scenario.max_tokens
            if (effort := getattr(agent_scenario, "thinking_effort", None)) is not None:
                kwargs["scenario_effort"] = effort
            if effort == "low":
                kwargs.setdefault("temperature", 0.1)
            if billing_execution is not None:
                kwargs["personal_billing_execution"] = billing_execution
                kwargs["personal_billing_stage"] = "unified_summary"
            result = await client.analyze(prompt, **kwargs)

            logger.info("Unified summary created successfully")
            return result

        except Exception as e:
            from app.services.billing.errors import raise_personal_billing_block

            # A dispatch denial is not a failed analysis: it ends the stage as a denial.
            denial_type = _dispatch_denial_type()
            if denial_type is not None and isinstance(e, denial_type):
                raise
            raise_personal_billing_block(e)
            self.reported_errors += 1
            logger.error("analysis_failed stage=summary error_kind=%s", _analysis_error_kind(e))
            return None

    @staticmethod
    def _scenario_allows_media(agent_scenario: Optional[AgentScenario]) -> bool:
        """Return False only when the scenario explicitly restricts to text-only."""
        raw_types = getattr(agent_scenario, "content_types", None) if agent_scenario else None
        if not raw_types:
            return True
        from app.services.ai.scenario_builder import ScenarioBuilder

        media = set(ScenarioBuilder.media_types_for(list(raw_types)))
        return bool(media - {"text"})

    async def _get_llm_model(
        self, agent_scenario: Optional[AgentScenario], media_type: MediaType | str
    ) -> Optional[LLMModel]:
        """
        Get appropriate LLM model for media type.

        Priority:
        1. Get model by media type from scenario (or single text_llm_model_id when media-capable)
        2. Auto-resolve by llm_strategy (fallback)
        3. Fall back to default model for media type

        Priorities 2–3 (auto-picks) never return an analysis-incapable model —
        a classifier or a never-succeeded one would only burn a run and blame
        the operator with "модель не ответила". An explicitly configured
        scenario model still runs as chosen.
        Returns:
                LLMModel instance or None
        """

        from app.services.ai.model_suitability import analysis_capable

        # Convert string to MediaType if needed
        if isinstance(media_type, str):
            media_type = MediaType(media_type)

        from app.services.ai.catalog_reads import current_catalog_reads

        scope = current_catalog_reads()
        if scope is not None:
            capability = get_enum_value(media_type)
            selected_id = getattr(agent_scenario, f"{capability}_llm_model_id", None) if agent_scenario else None
            models = await scope.models(capabilities={capability}, model_id=selected_id)
            if selected_id is None and capability in {"image", "video"} and agent_scenario:
                single_id = getattr(agent_scenario, "text_llm_model_id", None)
                if single_id is not None:
                    matched = next(
                        (model for model in models if model.id == single_id and analysis_capable(model)), None
                    )
                    if matched is not None:
                        return matched
            return next((model for model in models if analysis_capable(model)), None)

        # Priority 1: Get model by media type from scenario, then provider from model
        if agent_scenario:
            model_id = None

            if media_type == MediaType.TEXT and agent_scenario.text_llm_model_id:
                model_id = agent_scenario.text_llm_model_id
            elif media_type == MediaType.IMAGE:
                model_id = agent_scenario.image_llm_model_id or agent_scenario.text_llm_model_id
            elif media_type == MediaType.VIDEO:
                model_id = agent_scenario.video_llm_model_id or agent_scenario.text_llm_model_id

            # Load model and get its provider
            if model_id:
                try:
                    # Load model with provider relationship to avoid session issues
                    from app.core.personal_catalog_context import current_catalog_owner_id
                    from app.services.ai.personal_catalog import eligible_owned_model

                    model = await LLMModel.objects.select_related("provider").get(id=model_id)
                    capability = get_enum_value(media_type)
                    if (
                        model
                        and model.is_active
                        and model.provider
                        and model.provider.is_active
                        and model.can_handle(capability)
                        # A pin survives a migration or a hand-edited scenario: it
                        # must still own its provider key, exactly like the
                        # fallback paths below.
                        and eligible_owned_model(model, user_id=current_catalog_owner_id(), capabilities={capability})
                    ):
                        logger.info(f"✅ Select model {model.name} (provider: {model.provider.name}) for {media_type}")
                        return model

                except Exception as e:
                    logger.warning(f"Failed to load model {model_id}: {e}, trying fallback")

        # Priority 2: Auto-resolve by llm_strategy (fallback)
        if agent_scenario and agent_scenario.llm_strategy:
            try:
                model = await self._auto_resolve_model(agent_scenario, media_type)
                if model and not analysis_capable(model):
                    logger.warning(
                        f"Auto-resolved model {model.name} is unfit for content analysis; skipping auto-fallback"
                    )
                    return None
                if model:
                    return model

            except Exception as e:
                logger.warning(f"Failed to auto-resolve model: {e}")

        # Priority 3: Fall back to default provider for media type
        try:
            # Use get_enum_value to ensure we pass a string, not tuple
            media_type_str = get_enum_value(media_type)
            model = await LLMModel.objects.get_model_for_capability(media_type_str)
            if model and not analysis_capable(model):
                logger.warning(f"Default model {model.name} is unfit for content analysis; refusing fallback")
                return None
            if model:
                logger.info(f"✅ Select default fallback model {model.name} for {media_type}")
                return model

        except Exception as e:
            logger.error(f"❌ No model found for {media_type}. {e}")

        return None

    async def _auto_resolve_model(self, agent_scenario: AgentScenario, media_type: MediaType) -> Optional[LLMModel]:
        """Resolve the requested media capability, preserving fleet defaults."""
        from app.services.ai.catalog_reads import current_catalog_reads

        scope = current_catalog_reads()
        if scope is not None:
            models = await scope.models(capabilities={get_enum_value(media_type)})
            return models[0] if models else None
        return await LLMModel.objects.resolve_default_model(
            get_enum_value(media_type), strategy=get_enum_value(agent_scenario.llm_strategy)
        )

    async def _get_platform_name(self, source: Source) -> str:
        """Get platform name safely."""
        try:
            plat = getattr(source, "platform", None)
            if plat and getattr(plat, "name", None):
                return plat.name
        except Exception:
            pass

        from app.models import Platform

        obj = await Platform.objects.get(id=source.platform_id)
        return obj.name

    #: Scale of AIAnalytics.estimated_cost (USD cents, 6 decimals = 1e-8 USD).
    COST_SCALE = Decimal("0.000001")

    async def _price_usage(self, usage_by_result: list[dict[str, Any]]) -> Decimal | None:
        """Use provider totals or known tariffs; unresolved included spend stays NULL.

        The tariff row is resolved by identity (`request.llm_model_id`), never by
        "first row with this name": model rows are user-owned, so a name match
        across catalogs would price this workspace with someone else's rates. A
        legacy envelope without the row id stays owner-scoped, and an ambiguous
        name is unknown cost rather than a guess.

        Tariff fallback does not account for cache categories or other pricing
        modifiers. Returns USD cents, quantised to the scale of the
        `estimated_cost` column. Decimal throughout: tariffs are USD per 1K with
        4+ decimals, so float would both drift and hide sub-cent calls that
        cheap models produce on nearly every run. Partial totals would misstate spend.
        """
        total_usd = Decimal(0)
        for entry in usage_by_result:
            report_claimed, reported_cost = _provider_cost_for_usage_entry(entry)
            if reported_cost is not None:
                total_usd += reported_cost
                continue
            if report_claimed:
                return None
            model_id = entry.get("model_id")
            req_tokens = entry.get("request_tokens", 0) or 0
            resp_tokens = entry.get("response_tokens", 0) or 0
            if not model_id or (req_tokens <= 0 and resp_tokens <= 0):
                continue
            try:
                model = await _resolve_usage_tariff(entry)
            except Exception as e:
                logger.warning(f"Cost lookup failed for model {model_id}: {e}")
                return None
            if not model:
                logger.warning(f"No llm_models row for {model_id}; cost contribution skipped")
                return None
            cache_usage = entry.get("accounting_cache_usage")
            if cache_usage is not None:
                cache_input = cache_price_usd(
                    cache_usage,
                    {
                        "input_cost_per_1k": model.input_cost_per_1k,
                        **{field: getattr(model, field, None) for field in CACHE_RATE_FIELDS},
                    },
                    prompt_tokens=req_tokens,
                    pricing_unit=model_pricing_token_unit(model),
                )
                output_rate = model.output_cost_per_1k
                if cache_input is None or output_rate is None:
                    return None
                if cache_input is not None and output_rate is not None:
                    unit = model_pricing_token_unit(model)
                    total_usd += cache_input + Decimal(resp_tokens) / unit * Decimal(str(output_rate))
                    continue
            unit = model_pricing_token_unit(model)
            total_usd += Decimal(req_tokens) / unit * Decimal(str(model.input_cost_per_1k or 0.0)) + Decimal(
                resp_tokens
            ) / unit * Decimal(str(model.output_cost_per_1k or 0.0))
        cents = total_usd * 100
        return cents.quantize(self.COST_SCALE, rounding=ROUND_HALF_UP) if cents > 0 else Decimal(0)

    @staticmethod
    def _all_provider_costs_resolved_zero(usage_by_result: list[dict[str, Any]]) -> bool:
        """Persist zero only when every included stage has an explicit provider zero."""
        return bool(usage_by_result) and all(
            (reported := _provider_cost_for_usage_entry(entry)[1]) is not None and reported == 0
            for entry in usage_by_result
        )

    def _build_trace_payload(self, analysis_results: dict[str, Any]) -> dict[str, Any]:
        """Build response_payload trace: full responses in DEBUG, metadata otherwise."""
        if settings.DEBUG:
            return {
                k: (v.get("response", {}) if isinstance(v, dict) else v) for k, v in (analysis_results or {}).items()
            }
        trace: dict[str, Any] = {}
        for analysis_type, result in (analysis_results or {}).items():
            if not isinstance(result, dict):
                continue
            response = result.get("response") if isinstance(result.get("response"), dict) else {}
            parsed = result.get("parsed", {})
            trace[analysis_type] = {
                "model": (result.get("request") or {}).get("model"),
                "usage": response.get("usage", {}),
                "parsed_keys": sorted(parsed.keys()) if isinstance(parsed, dict) else [],
            }
        return trace

    def _build_request_snapshot(
        self, analysis_results, source, scenario, task_payload=None, trigger_config=None, output_contract=None
    ):
        """Non-secret, detached configuration snapshot for reproducible analysis.

        The top-level hash identifies methodology, not changing post text.
        Per-stage hashes identify the exact rendered prompts without duplicating
        raw third-party content into the audit metadata.
        """
        config = {
            "base_prompt": getattr(scenario, "base_prompt", None),
            "media_overrides": getattr(scenario, "media_overrides", None),
            "summary_prompt": getattr(scenario, "summary_prompt", None),
            "output_schema": (
                output_contract.schema if output_contract is not None else getattr(scenario, "output_schema", None)
            ),
            "scope": getattr(scenario, "scope", None) or {},
            "analysis_types": getattr(scenario, "analysis_types", None) or [],
            "content_types": getattr(scenario, "content_types", None) or [],
            "llm_strategy": get_enum_value(getattr(scenario, "llm_strategy", None)),
            "max_tokens": getattr(scenario, "max_tokens", None),
        }
        canonical = json.dumps(self._make_json_serializable(config), sort_keys=True, ensure_ascii=False)
        payload_keys = {
            "cli_dates",
            "brands",
            "competitors",
            "hashtags",
            "influencer_names",
            "keywords_list",
            "topic_list",
            "force_refresh",
            "force_reanalyze",
            "analyze_inline",
            "agent_task_id",
            "job_id",
            "agent_scenario_id",
            "scenario_id",
        }
        prompts = {}
        for stage, result in (analysis_results or {}).items():
            if not isinstance(result, dict):
                continue
            request = result.get("request") or {}
            prompt = request.get("prompt")
            prompts[stage] = {
                "model": request.get("model"),
                "provider": request.get("provider"),
                "prompt_hash": hashlib.sha256(prompt.encode("utf-8")).hexdigest() if isinstance(prompt, str) else None,
            }
        snapshot = {
            "version": 1,
            "prompt_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "tenant_id": source.tenant_id,
            "source_id": source.id,
            "scenario_id": getattr(scenario, "id", None),
            "scope": config["scope"],
            "configuration": config,
            "task_payload": {k: v for k, v in (task_payload or {}).items() if k in payload_keys},
            "trigger_config": trigger_config or {},
            "prompts": prompts,
        }
        return json.loads(json.dumps(self._make_json_serializable(snapshot), ensure_ascii=False))

    async def _find_matching_topic_chain(
        self, source: Source, current_topics: list[str], lookback_days: int = 7
    ) -> Optional[str]:
        """
        Find existing topic chain that matches current analysis topics.

        This enables continuing topics detection across multiple analysis runs.
        Uses simple string matching to find topics that appear in recent analyses.

        Args:
                source: Source being analyzed
                current_topics: List of topics from current analysis
                lookback_days: How many days back to search for matching topics

        Returns:
                Existing topic_chain_id if match found, None otherwise
        """
        if not current_topics:
            return None

        # Get recent analyses for this source
        cutoff_date = date.today() - timedelta(days=lookback_days)
        recent_analyses = (
            await AIAnalytics.objects.filter(source_id=source.id, analysis_date__gte=cutoff_date)
            .order_by(AIAnalytics.analysis_date.desc())
            .limit(10)
        )

        if not recent_analyses:
            return None

        # Normalize current topics for comparison
        current_topics_normalized = [_normalize(t) for t in current_topics if t]
        current_topics_normalized = [t for t in current_topics_normalized if t]

        # Check each recent analysis for matching topics
        for analysis in recent_analyses:
            if not analysis.topic_chain_id or not analysis.summary_data:
                continue

            # Extract topics from previous analysis
            prev_topics = []
            multi_llm = analysis.summary_data.get("multi_llm_analysis", {})
            text_analysis = multi_llm.get("text_analysis", {})

            if "main_topics" in text_analysis:
                prev_topics.extend(text_analysis["main_topics"])

            # Also check unified summary
            unified = analysis.summary_data.get("unified_summary", {})
            if "main_themes" in unified:
                prev_topics.extend(unified["main_themes"])

            if not prev_topics:
                continue

            # Normalize previous topics
            prev_topics_normalized = [_normalize(t) for t in prev_topics if t]
            prev_topics_normalized = [t for t in prev_topics_normalized if t]

            # Check for exact normalized matches or similarity
            matches = 0
            for topic in current_topics_normalized:
                for prev in prev_topics_normalized:
                    if topic == prev or _token_set_ratio(topic, prev) >= 0.85:
                        matches += 1
                        break

            match_ratio = matches / len(current_topics_normalized) if current_topics_normalized else 0

            if match_ratio >= 0.5:
                logger.info(
                    "Found matching topic chain: %s (match ratio: %.2f, source: %s)",
                    analysis.topic_chain_id,
                    match_ratio,
                    source.id,
                )
                return analysis.topic_chain_id

        return None

    async def _find_matching_chain_by_topic(self, source: Source, top_topic: str) -> str | None:
        """Look for an existing chain whose topic_chain_id contains this topic slug.

        Returns the matching chain_id or None so the caller generates a new one.
        """
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.utils.translit import translit_slug

        slug = translit_slug(top_topic)
        if not slug:
            return None

        async with async_session_maker() as s:
            stmt = (
                select(AIAnalytics.topic_chain_id)
                .where(
                    AIAnalytics.source_id == source.id,
                    AIAnalytics.topic_chain_id.isnot(None),
                    AIAnalytics.topic_chain_id.like(f"%{slug}%"),
                )
                .limit(1)
            )
            result = await s.execute(stmt)
            return result.scalar_one_or_none()

    async def _generate_topic_chain_id(
        self, source: Source, main_topics: list[str], agent_scenario: AgentScenario = None
    ):
        """
        Generate or resolve topic chain ID for source.

        One source + one scenario = one chain (timeline by dates).
        All analyses for this source+scenario go into the same chain.

        The chain is anchored on the top topic (themes), so an
        evolving theme keeps one chain across runs.

        Args:
                source: Source being analysed
                main_topics: List of main topics from analysis
                agent_scenario: Bot scenario (optional)

        Returns:
                Chain ID string
        """
        top_topic = main_topics[0] if main_topics else "general"

        # Themes mode: try to find an existing chain with a matching topic,
        # so the chain stays stable even when the top topic shifts.
        chain_id = await self._find_matching_chain_by_topic(source, top_topic)
        if chain_id:
            return chain_id

        # No match — generate a stable, human-readable slug from the topic.
        slug = translit_slug(top_topic)
        if not slug:
            return f"src_{source.id}_general"

        scn = f"scn_{agent_scenario.id}" if agent_scenario and agent_scenario.id else ""
        base = f"src_{source.id}_{scn}_{slug}" if scn else f"src_{source.id}_{slug}"

        # Collision guard: if the base slug is already taken, append a counter.
        from sqlalchemy import select

        from app.core.database import async_session_maker

        async with async_session_maker() as s:
            stmt = select(AIAnalytics.topic_chain_id).where(AIAnalytics.topic_chain_id.like(f"{base}%"))
            result = await s.execute(stmt)
            existing = list(result.scalars().all())

        if base not in existing:
            return base

        counters = []
        for eid in existing:
            if eid == base:
                continue
            suffix = eid[len(base) + 1 :] if eid.startswith(base + "-") else ""
            if suffix.isdigit():
                counters.append(int(suffix))

        next_counter = max(counters, default=0) + 1
        return f"{base}-{next_counter}"

    @staticmethod
    def _resolve_chain_label(main_topics: list[str], analysis_results: dict[str, Any]) -> str:
        """Human-readable name for the topic chain.

        Prefers the top ``main_topics`` entry (the theme the chain follows),
        falls back to the text analysis ``analysis_title``, then to a generic
        label. Truncated so it fits the ``chain_label`` column.
        """
        if main_topics:
            label = str(main_topics[0]).strip()
        else:
            title = (analysis_results.get("text_analysis", {}).get("parsed", {}) or {}).get("analysis_title")
            label = str(title).strip() if title else "Общая тема"
        return label[:255]

    async def _save_analysis(
        self,
        analysis_results: dict[str, Any],
        unified_summary: Optional[dict[str, Any]],
        source: Source,
        content_stats: dict[str, Any],
        platform_name: str,
        agent_scenario: Optional["AgentScenario"] = None,
        topic_chain_id: Optional[str] = None,
        chain_label: Optional[str] = None,
        normalized_label: Optional[str] = None,
        parent_analysis_id: Optional[int] = None,
        analysis_date: Optional[date] = None,
        content_hash: Optional[str] = None,
        content_hashes: Optional[list[str]] = None,
        task_payload: Optional[dict[str, Any]] = None,
        trigger_config: Optional[dict[str, Any]] = None,
        reported_partial: bool = False,
        coverage_limited: bool = False,
        media_coverage_limited: bool = False,
        audio_coverage_limited: bool = False,
        media_sampled: bool = False,
        media_urls_analyzed: int = 0,
        media_urls_total: int = 0,
        output_contract: ScenarioOutputContract | None = None,
        text_coverage_limited: bool = False,
        analysis_fingerprint: str = "legacy",
        replace_body_of: Optional[int] = None,
        producer_job_id: Optional[int] = None,
        billing_execution: Optional[dict[str, Any]] = None,
    ) -> Any | None:
        """Save useful results without claiming new coverage after reported failures."""
        from datetime import date as date_class
        from datetime import datetime

        # A useful sibling is not proof the entire new batch was analyzed.
        # Existing successful hashes are still retained by the update union.
        # This narrows coverage only; it does not schedule or enable retries.
        if reported_partial is True:
            content_hash = None
            content_hashes = []

        # Use provided date or default to today
        if analysis_date is None:
            analysis_date = date_class.today()

        # Attempt-level accounting happens before every projection decision
        # below, including the partial-skip and the relevance filter.
        await self._journal_paid_attempts(
            analysis_results, unified_summary, source, analysis_date, task_payload, billing_execution=billing_execution
        )

        # Relevance filtering (Phase 3): when the scenario's scope asks for it,
        # drop rows the model itself flagged as noise (`is_meaningful == false`)
        # or too uncertain (`confidence < min_confidence`). Happens BEFORE any
        # write, so a filtered day leaves no row behind and stays unanalysed.
        if agent_scenario is not None:
            scope = agent_scenario.scope or {}
            if scope.get("relevance_filter"):
                text_parsed = (analysis_results.get("text_analysis") or {}).get("parsed", {}) or {}
                is_meaningful = text_parsed.get("is_meaningful", True)
                confidence = text_parsed.get("confidence", 1.0)
                try:
                    confidence = float(confidence)
                except (TypeError, ValueError):
                    confidence = 1.0
                min_confidence = float(scope.get("min_confidence", DEFAULT_ANALYSIS_PARAMS["min_confidence"]))
                if not is_meaningful or confidence < min_confidence:
                    logger.info(
                        f"Relevance filter skipped source {source.id}: "
                        f"is_meaningful={is_meaningful}, confidence={confidence:.2f} < {min_confidence:.2f}"
                    )
                    self.filtered_skipped += 1
                    return None

            # A model's own `is_relevant: false` keeps the post out exactly
            # like `is_meaningful == false` (owner decision 2026-10-21). No
            # relevance_filter gate: the field only exists where a scenario
            # declared it. Only a real boolean False filters — a missing
            # field, None, a string or a number (untrusted model output)
            # never does.
            is_relevant = ((analysis_results.get("text_analysis") or {}).get("parsed", {}) or {}).get("is_relevant")
            if type(is_relevant) is bool and not is_relevant:
                logger.info(f"Relevance filter skipped source {source.id}: is_relevant={is_relevant}")
                self.filtered_skipped += 1
                return None

        existing_analysis = None
        if replace_body_of is None and (
            reported_partial is True or media_coverage_limited is True or audio_coverage_limited is True
        ):
            existing_analysis = await AIAnalytics.objects.filter(
                source_id=source.id,
                analysis_date=analysis_date,
                period_type=PeriodType.DAY,
                analysis_fingerprint=analysis_fingerprint,
            ).first()
            if existing_analysis:
                # Do not replace A's useful body while retaining its hashes.
                # Guard before pricing/tracing/validation or related writes;
                # partial B cannot be represented separately in this daily row.
                # Silent media gaps must not overwrite A either; bounded text
                # sampling alone still follows its normal covered-subset path.
                # A fuller B (same fingerprint) must still move the queue: merge
                # its coverage into A's daily row so the staged records retire —
                # the text work for them is already paid for. B's own body is
                # not persisted; its per-item coverage lives in the hashes.
                previous_hashes = (existing_analysis.summary_data or {}).get("content_hashes") or []
                merged_hashes = list(
                    dict.fromkeys(
                        [
                            *(value for value in previous_hashes if type(value) is str),
                            *(value for value in content_hashes if type(value) is str),
                        ]
                    )
                )
                updated_summary = dict(existing_analysis.summary_data or {})
                updated_summary["content_hashes"] = merged_hashes
                await AIAnalytics.objects.update_by_id(
                    existing_analysis.id,
                    summary_data=updated_summary,
                    _producer_job_id=producer_job_id,
                )
                self.completed_hashes.update(value for value in merged_hashes if type(value) is str)
                logger.info(
                    "partial_analysis_update_skipped — merged %s coverage hashes into analysis %s",
                    len(merged_hashes),
                    existing_analysis.id,
                )
                return None

        if output_contract is None:
            output_contract = compile_scenario_output(agent_scenario)
        if output_contract is not None:
            validated_results = {}
            for name, result in (analysis_results or {}).items():
                if isinstance(result, dict) and result.get("parsed"):
                    parsed = validate_with_pydantic(result["parsed"], output_contract.model, strict=True)
                    result = {**result, "parsed": parsed}
                validated_results[name] = result
            if not any(isinstance(result, dict) and result.get("parsed") for result in validated_results.values()):
                raise ScenarioSchemaError("no_validated_output")
            analysis_results = validated_results  # Never mutate caller-owned parsed data.

        # Extract LLM tracing info from first available analysis
        llm_model = None
        prompt_text = None
        response_payload = {}
        # Per-result token usage with resolved model reference (model_id string + DB row)
        usage_by_result: list[dict[str, Any]] = []

        # Track cost metrics for aggregation
        total_request_tokens = 0
        total_response_tokens = 0
        providers_used = set()
        media_types_analyzed = set()

        for analysis_type, result in analysis_results.items():
            if result and isinstance(result, dict):
                llm_model = result.get("request", {}).get("model")
                prompt_text = result.get("request", {}).get("prompt")

                # Extract token usage from response
                response = result.get("response")
                response = response if isinstance(response, dict) else {}
                usage = response.get("usage")
                usage = usage if isinstance(usage, dict) else {}

                req_tokens = _projection_token_count(usage.get("prompt_tokens"))
                resp_tokens = _projection_token_count(usage.get("completion_tokens"))
                total_request_tokens += req_tokens
                total_response_tokens += resp_tokens
                usage_entry = {
                    "model_id": result.get("request", {}).get("model"),
                    # Allocated before the HTTP attempt; identifies the exact row
                    # whose rates priced this call, unlike a name shared by owners.
                    "llm_model_row_id": result.get("request", {}).get("llm_model_id"),
                    "request_tokens": req_tokens,
                    "response_tokens": resp_tokens,
                }
                if "accounting_cost_reported" in result:
                    usage_entry["accounting_cost_reported"] = result.get("accounting_cost_reported")
                    usage_entry["accounting_cost_usd"] = result.get("accounting_cost_usd")
                else:
                    usage_entry["provider_response"] = response
                if "accounting_cache_usage" in result:
                    usage_entry["accounting_cache_usage"] = result.get("accounting_cache_usage")
                usage_by_result.append(usage_entry)

                # Extract provider from request
                provider = result.get("request", {}).get("provider")
                if provider:
                    providers_used.add(provider)

                # Track media type
                if "text" in analysis_type:
                    media_types_analyzed.add("text")
                elif "image" in analysis_type:
                    media_types_analyzed.add("image")
                elif "video" in analysis_type:
                    media_types_analyzed.add("video")

        # Safe enum/string handling for source_type
        st = getattr(source, "source_type", None)
        st_val = get_enum_value(st) if st is not None else ""

        # Extract analysis_title and analysis_summary from AI responses (prefer unified, fallback to text)
        analysis_title = None
        analysis_summary = None

        if unified_summary and unified_summary.get("parsed", {}):
            parsed = unified_summary["parsed"]
            if parsed.get("analysis_title"):
                analysis_title = parsed["analysis_title"]
            if parsed.get("analysis_summary"):
                analysis_summary = parsed["analysis_summary"]

        # Fallback to text_analysis
        if not analysis_title or not analysis_summary:
            text_parsed = analysis_results.get("text_analysis", {}).get("parsed", {})
            if not analysis_title and text_parsed.get("analysis_title"):
                analysis_title = text_parsed["analysis_title"]
            if not analysis_summary and text_parsed.get("analysis_summary"):
                analysis_summary = text_parsed["analysis_summary"]

        # Fallback to image/video
        if not analysis_title:
            if analysis_results.get("image_analysis", {}).get("parsed", {}).get("analysis_title"):
                analysis_title = analysis_results["image_analysis"]["parsed"]["analysis_title"]
            elif analysis_results.get("video_analysis", {}).get("parsed", {}).get("analysis_title"):
                analysis_title = analysis_results["video_analysis"]["parsed"]["analysis_title"]

        # Post-process analysis_title: ensure it contains date for event-based analysis
        if analysis_date and analysis_title:
            # Format date in human-readable Russian format
            import locale

            try:
                # Try to set Russian locale for proper month names
                locale.setlocale(locale.LC_TIME, "ru_RU.UTF-8")
            except:
                pass  # Fallback to default if Russian locale not available

            date_str = analysis_date.strftime("%d %B %Y")  # e.g., "17 октября 2025"

            # Check if title already contains date in various formats
            has_date = any(
                [
                    str(analysis_date.year) in analysis_title,
                    str(analysis_date.day) in analysis_title,
                    date_str.lower() in analysis_title.lower(),
                    "за день" in analysis_title.lower() or "за дату" in analysis_title.lower(),
                ]
            )

            if not has_date:
                # Prepend or append date to title
                if "активность" in analysis_title.lower():
                    analysis_title = f"Активность за {date_str}"
                else:
                    analysis_title = f"{analysis_title} ({date_str})"
                logger.info(f"Enhanced analysis_title with date: {analysis_title}")

        # Build comprehensive data structure
        comprehensive_data = {
            "analysis_title": analysis_title,  # AI-generated title for dashboard display
            "analysis_summary": analysis_summary,  # AI-generated summary for details display
            "multi_llm_analysis": {
                "text_analysis": analysis_results.get("text_analysis", {}).get("parsed", {}),
                "image_analysis": analysis_results.get("image_analysis", {}).get("parsed", {}),
                "video_analysis": analysis_results.get("video_analysis", {}).get("parsed", {}),
            },
            "unified_summary": unified_summary.get("parsed", {}) if unified_summary else {},
            "content_statistics": self._make_json_serializable(content_stats),
            "source_metadata": {
                "source_type": st_val,
                "platform": platform_name,
                "source_name": getattr(source, "name", None),
                **({"source_id": source.id} if type(getattr(source, "id", None)) is int else {}),
                **({"tenant_id": source.tenant_id} if type(getattr(source, "tenant_id", None)) is int else {}),
            },
            "analysis_metadata": {
                "analysis_version": "3.0-multi-llm",
                "analysis_timestamp": datetime.now(UTC).isoformat(),
                "content_samples_analyzed": content_stats.get("total_posts", 0),
                "llm_providers_used": len([r for r in analysis_results.values() if r]),
            },
        }

        if reported_partial is True or coverage_limited is True:
            comprehensive_data["analysis_metadata"]["analysis_complete"] = False
            # Display-only reasons; the boolean above stays the coverage authority.
            coverage_limits = [
                code
                for code, flag in (
                    ("text_sampled", text_coverage_limited),
                    ("media_uncovered", media_coverage_limited),
                    ("audio_unanalysed", audio_coverage_limited),
                    ("stage_failed", reported_partial),
                )
                if flag is True
            ]
            if coverage_limits:
                comprehensive_data["analysis_metadata"]["coverage_limits"] = coverage_limits
        if media_sampled is True:
            comprehensive_data["analysis_metadata"]["media_sampled"] = True
            comprehensive_data["analysis_metadata"]["media_urls_analyzed"] = media_urls_analyzed
            comprehensive_data["analysis_metadata"]["media_urls_total"] = media_urls_total
        # Absence of this marker is not proof of complete media/content coverage.

        # Dedup ledger: hashes of the items this run analyzed (merged with the
        # previous set on the update branch below).
        if content_hashes is not None:
            comprehensive_data["content_hashes"] = content_hashes

        # Add scenario information if used
        if agent_scenario:
            comprehensive_data["scenario_metadata"] = {
                "scenario_id": agent_scenario.id,
                "scenario_name": agent_scenario.name,
                "analysis_types": agent_scenario.analysis_types,
                "content_types": agent_scenario.content_types,
            }

        # Cost from llm_models prices (input_cost_per_1k / output_cost_per_1k, USD).
        # Unified summary remains journaled but outside this analytics aggregate.
        # Unknown zero totals stay NULL; a fully resolved provider zero is stored.
        estimated_cost_cents = await self._price_usage(usage_by_result)
        persist_zero_cost = estimated_cost_cents == 0 and self._all_provider_costs_resolved_zero(usage_by_result)

        # Debug tracing only: full LLM responses go to response_payload when
        # DEBUG is on; in production keep metadata (usage + parsed keys) only,
        # so raw content is never persisted (vision.md invariant).
        response_payload = self._build_trace_payload(analysis_results)
        audit_results = dict(analysis_results)
        if unified_summary:
            audit_results["unified_summary"] = unified_summary
        response_payload["request"] = self._build_request_snapshot(
            audit_results,
            source,
            agent_scenario,
            task_payload,
            trigger_config,
            output_contract=output_contract,
        )

        # Primary provider (most used)
        primary_provider = list(providers_used)[0] if providers_used else None

        from app.core.database import new_session

        session = new_session()
        try:
            async with session.begin():
                identity = (
                    {"id": replace_body_of}
                    if replace_body_of is not None
                    else {"period_type": PeriodType.DAY, "analysis_fingerprint": analysis_fingerprint}
                )
                existing_analysis = await AIAnalytics.objects.filter(
                    source_id=source.id,
                    tenant_id=source.tenant_id,
                    analysis_date=analysis_date,
                    session=session,
                    **identity,
                ).first()
                if replace_body_of is not None and existing_analysis is None:
                    return None

                if existing_analysis:
                    existing_hashes = (existing_analysis.summary_data or {}).get("content_hashes") or []
                    merged_hashes = sorted(set(existing_hashes) | set(content_hashes or []))
                    if merged_hashes:
                        comprehensive_data["content_hashes"] = merged_hashes
                        content_hash = hashes_hash(merged_hashes)
                    elif content_hash is None:
                        content_hash = existing_analysis.content_hash
                    existing_stats = (existing_analysis.summary_data or {}).get("content_statistics")
                    current_stats = comprehensive_data.get("content_statistics")
                    if isinstance(existing_stats, dict) and isinstance(current_stats, dict):
                        prev_links = existing_stats.get("original_links") or []
                        curr_links = current_stats.get("original_links") or []
                        if prev_links or curr_links:
                            current_stats["original_links"] = list(
                                dict.fromkeys(
                                    [
                                        *(u for u in prev_links if type(u) is str),
                                        *(u for u in curr_links if type(u) is str),
                                    ]
                                )
                            )[:50]
                        prev_ev = existing_stats.get("post_evidence") or []
                        curr_ev = current_stats.get("post_evidence") or []
                        if prev_ev or curr_ev:
                            from app.services.ai.analysis_render import extract_post_evidence

                            merged_ev = extract_post_evidence({"post_evidence": [*prev_ev, *curr_ev]})
                            if merged_ev:
                                current_stats["post_evidence"] = merged_ev
                    analytics = await AIAnalytics.objects.update_by_id(
                        existing_analysis.id,
                        _producer_job_id=producer_job_id,
                        session=session,
                        summary_data=comprehensive_data,
                        content_hash=content_hash,
                        analysis_fingerprint=analysis_fingerprint,
                        llm_model=llm_model or "multi-llm",
                        prompt_text=prompt_text if settings.DEBUG else None,
                        response_payload=self._make_json_serializable(response_payload) if response_payload else None,
                        topic_chain_id=topic_chain_id or existing_analysis.topic_chain_id,
                        chain_label=chain_label or existing_analysis.chain_label,
                        normalized_label=normalized_label or existing_analysis.normalized_label,
                        parent_analysis_id=(
                            existing_analysis.parent_analysis_id if replace_body_of is not None else parent_analysis_id
                        ),
                        request_tokens=total_request_tokens if total_request_tokens > 0 else None,
                        response_tokens=total_response_tokens if total_response_tokens > 0 else None,
                        estimated_cost=(
                            estimated_cost_cents
                            if estimated_cost_cents is not None and (estimated_cost_cents > 0 or persist_zero_cost)
                            else None
                        ),
                        provider_type=primary_provider,
                        media_types=list(media_types_analyzed) if media_types_analyzed else None,
                    )
                else:
                    analytics = await AIAnalytics.objects.create(
                        _producer_job_id=producer_job_id,
                        session=session,
                        source_id=source.id,
                        summary_data=comprehensive_data,
                        content_hash=content_hash,
                        analysis_fingerprint=analysis_fingerprint,
                        llm_model=llm_model or "multi-llm",
                        prompt_text=prompt_text if settings.DEBUG else None,
                        response_payload=self._make_json_serializable(response_payload) if response_payload else None,
                        analysis_date=analysis_date,
                        period_type=PeriodType.DAY,
                        topic_chain_id=topic_chain_id,
                        chain_label=chain_label,
                        normalized_label=normalized_label,
                        parent_analysis_id=parent_analysis_id,
                        request_tokens=total_request_tokens if total_request_tokens > 0 else None,
                        response_tokens=total_response_tokens if total_response_tokens > 0 else None,
                        estimated_cost=(
                            estimated_cost_cents
                            if estimated_cost_cents is not None and (estimated_cost_cents > 0 or persist_zero_cost)
                            else None
                        ),
                        provider_type=primary_provider,
                        media_types=list(media_types_analyzed) if media_types_analyzed else None,
                    )
                if content_hashes:
                    from app.models import AnalyzedContentReceipt

                    await AnalyzedContentReceipt.objects.record_successes(
                        session,
                        tenant_id=source.tenant_id,
                        source_id=source.id,
                        analysis_fingerprint=analysis_fingerprint,
                        hashes=content_hashes,
                        scenario_id=agent_scenario.id if agent_scenario else None,
                        analytics_id=analytics.id,
                    )
            return analytics
        finally:
            await session.close()
