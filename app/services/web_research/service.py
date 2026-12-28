"""Web research orchestration service: search -> fetch -> evidence-linked summary (P20-T12)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

from app.core.outbound import Resolver, StaticPolicy, default_dns_resolver
from app.core.tenant_context import current_tenant_id
from app.services.web_research.contracts import (
    RESEARCH_PRESETS,
    STUB_SEARCH_MARKER,
    UNTRUSTED_PAGE_MARKER,
    CitationItemOut,
    PageSnapshotOut,
    ProviderCapabilityConfig,
    SearchHitOut,
    SearchProviderKind,
    TenantBudgetTracker,
    WebFetchRequest,
    WebResearchBudget,
    WebResearchRefusal,
    WebResearchRunOut,
    WebResearchStatusOut,
    WebSearchRequest,
    resolve_search_capability,
)
from app.services.web_research.fetcher import (
    ChromiumUnderHoodEngine,
    HttpTransport,
    build_stub_search_hits,
    fetch_public_page,
    sanitize_and_extract_page,
    validate_public_url,
)
from app.services.web_research.policy import YANDEX_ACCOUNT_KEY, allowed_limit
from app.services.web_research.yandex import YandexRunner, YandexSettings
from app.services.web_research_bounds import DEFAULT_TIMEOUT_SECONDS

YandexSearchRunner = Callable[[str, int], Awaitable[list[dict[str, str]]]]


def _check_research_account(account_key: str) -> None:
    """Only a Yandex dispatch may admit a request to the reserved provider bucket."""
    if (account_key or "").strip() == YANDEX_ACCOUNT_KEY:
        raise WebResearchRefusal("permission_denied")


def _resolve_tenant_id(explicit_tenant_id: int | None = None) -> int:
    tid = explicit_tenant_id if explicit_tenant_id is not None else current_tenant_id()
    if type(tid) is not int or tid <= 0:
        raise WebResearchRefusal("permission_denied")
    return tid


async def _authorize_actor_in_db(
    session: Any,
    tenant_id: int,
    *,
    require_create: bool = False,
    lock: bool = True,
) -> tuple[int, int, str, tuple[str, ...]]:
    """Re-verify active user, active workspace, active membership, and source grants in PostgreSQL."""
    if session is None:
        raise WebResearchRefusal("permission_denied")
    try:
        from sqlalchemy import select

        from app.core.access_catalog import RESOURCES, workspace_grants
        from app.core.permissions import get_current_user, has_permission
        from app.core.tenant_context import is_bypass
        from app.models import Tenant, TenantUser, User, WorkspaceRole
        from app.types import ActionType
    except Exception:
        raise WebResearchRefusal("permission_denied") from None

    ctx_tenant = current_tenant_id()
    actor = get_current_user()
    if (
        is_bypass()
        or type(tenant_id) is not int
        or tenant_id <= 0
        or (ctx_tenant is not None and ctx_tenant != tenant_id)
        or actor is None
        or not getattr(actor, "is_active", False)
    ):
        raise WebResearchRefusal("permission_denied")

    def authorization_query(statement):
        return statement.with_for_update(read=True) if lock else statement

    required_action = ActionType.CREATE if require_create else ActionType.VIEW
    try:
        user_id = await session.scalar(
            authorization_query(select(User.id).where(User.id == actor.id, User.is_active.is_(True)))
        )
        workspace_id = await session.scalar(
            authorization_query(select(Tenant.id).where(Tenant.id == tenant_id, Tenant.is_active.is_(True)))
        )
        member = await session.scalar(
            authorization_query(
                select(TenantUser)
                .where(
                    TenantUser.tenant_id == tenant_id,
                    TenantUser.user_id == actor.id,
                    TenantUser.is_active.is_(True),
                )
                .execution_options(populate_existing=True)
            )
        )
        role = (
            None
            if member is None
            else await session.scalar(
                authorization_query(select(WorkspaceRole.codename).where(WorkspaceRole.id == member.role_id))
            )
        )
    except Exception:
        raise WebResearchRefusal("permission_denied") from None

    grants = workspace_grants(role)
    if (
        user_id is None
        or workspace_id is None
        or ("source", ActionType.VIEW) not in grants
        or ("source", required_action) not in grants
        or not has_permission(actor, "source", ActionType.VIEW)
        or not has_permission(actor, "source", required_action)
    ):
        raise WebResearchRefusal("permission_denied")

    scopes = tuple(
        f"{r.key}.{a.db_value}"
        for r in RESOURCES
        if r.workspace
        for a in r.actions
        if (r.model_name, a) in grants and has_permission(actor, r.model_name, a)
    )
    return tenant_id, int(user_id), str(role), (*scopes, "public")


def _build_recommended_actions(
    preset: str,
    query: str,
    citations: list[CitationItemOut],
    *,
    is_stub: bool,
) -> list[dict[str, str]]:
    """Build convenient workflow handoff links across the web app (/chat, /documents, /knowledge, /tasks)."""
    actions: list[dict[str, str]] = []
    first_snippet_id = next((c.saved_snippet_id for c in citations if c.saved_snippet_id is not None), None)
    if first_snippet_id is not None and not is_stub:
        chat_href = "/chat?" + urlencode(
            {"context_type": "knowledge", "context_id": str(first_snippet_id), "boundary": "cloud"}
        )
    else:
        chat_href = "/chat"

    actions.append(
        {
            "key": "open_chat",
            "label": "Обсудить в чате с агентом",
            "href": chat_href,
            "surface": "chat",
        }
    )
    actions.append(
        {
            "key": "draft_document",
            "label": "Подготовить черновик документа (P19-T02)",
            "href": "/documents",
            "surface": "documents",
        }
    )
    actions.append(
        {
            "key": "open_knowledge",
            "label": "Открыть сохранённые фрагменты в Базе знаний",
            "href": "/knowledge?" + urlencode({"q": query[:80], "boundary": "cloud"}),
            "surface": "knowledge",
        }
    )
    actions.append(
        {
            "key": "delegate_task",
            "label": "Поручения агенту и задачи",
            "href": "/tasks",
            "surface": "tasks",
        }
    )
    if preset in RESEARCH_PRESETS:
        target_surface = RESEARCH_PRESETS[preset]["target_surface"]
        actions.sort(key=lambda item: 0 if item["href"].startswith(target_surface) else 1)
    return actions


class WebResearchService:
    """Permission- and tenant-scoped service for web search, public page fetching, and evidence snapshots."""

    def __init__(
        self,
        *,
        capability_config: ProviderCapabilityConfig | None = None,
        budget_tracker: TenantBudgetTracker | None = None,
        chromium_engine: ChromiumUnderHoodEngine | None = None,
        yandex_runner: YandexSearchRunner | None = None,
    ) -> None:
        self.capability_config = capability_config or ProviderCapabilityConfig()
        self.budget_tracker = budget_tracker or TenantBudgetTracker()
        self.chromium_engine = chromium_engine or ChromiumUnderHoodEngine()
        self.yandex_runner = yandex_runner
        self._tenant_snapshots: dict[int, list[dict[str, Any]]] = {}
        self._next_local_id: int = 1

    deployment: YandexSettings | None = None

    async def preferred_search(self, session, tenant_id, actor_id):
        if self.deployment is None or (
            self.yandex_runner is not None and not isinstance(self.yandex_runner, YandexRunner)
        ):
            return self.task_search_provider()
        if await allowed_limit(session, tenant_id, actor_id, self.deployment):
            return "yandex_search_api"
        return "exa"

    async def check_plan_access(self, session, identity, plan):
        if any(step.operation == "web.search" and step.parameters.get("source") == "global_web" for step in plan.steps):
            from app.services.execution_plan_contracts import ExecutionPlanError

            try:
                if await self.preferred_search(session, *identity[:2]) != "yandex_search_api":
                    raise ExecutionPlanError("provider_disabled")
            except WebResearchRefusal as exc:
                raise ExecutionPlanError(exc.code) from None

    def _resolved_capability(self, yandex_runner: YandexSearchRunner | None = None):
        runner = yandex_runner if yandex_runner is not None else self.yandex_runner
        if self.deployment is not None and isinstance(runner, YandexRunner) and yandex_runner is not None:
            return resolve_search_capability(
                ProviderCapabilityConfig(
                    yandex_api_key=runner.settings.api_key.get_secret_value(),
                    yandex_folder_id=runner.settings.folder_id,
                    yandex_live_enabled=True,
                ),
                has_yandex_runner=True,
            )
        if isinstance(runner, YandexRunner) and runner.settings.tenant_id != current_tenant_id():
            return resolve_search_capability(ProviderCapabilityConfig(allow_stub_fallback=False))
        return resolve_search_capability(
            self.capability_config,
            has_yandex_runner=callable(runner),
            has_chromium_runner=False,
        )

    def task_search_provider(self) -> SearchProviderKind:
        """Resolve public discovery now; never upgrade an unavailable task to a stub or browser."""
        capability = self._resolved_capability()
        if not capability.is_live_capable or capability.preferred_provider != "yandex_search_api":
            raise WebResearchRefusal(f"provider_{capability.yandex_state}")
        return capability.preferred_provider

    async def _authorize_and_consume_durable(
        self,
        tenant_id: int,
        account_key: str,
        *,
        cost: int,
        budget: WebResearchBudget | None,
        require_create: bool,
    ) -> dict[str, int | float]:
        """Commit one authorization and quota admission before any external I/O."""
        try:
            from app.core.database import async_session_maker

            async with async_session_maker() as session:
                async with session.begin():
                    _, actor_id, *_ = await _authorize_actor_in_db(session, tenant_id, require_create=require_create)
                    if account_key == YANDEX_ACCOUNT_KEY and self.deployment is not None:
                        limit = await allowed_limit(session, tenant_id, actor_id, self.deployment)
                        if not limit:
                            raise WebResearchRefusal("permission_denied")
                        budget = WebResearchBudget(daily_quota=limit)
                    return await self.budget_tracker.consume_durable(
                        session, tenant_id, account_key, cost=cost, budget=budget
                    )
        except WebResearchRefusal:
            raise
        except Exception:
            raise WebResearchRefusal("quota_state_unavailable") from None

    def status(
        self,
        *,
        tenant_id: int | None = None,
        account_key: str = "default",
        budget: WebResearchBudget | None = None,
    ) -> WebResearchStatusOut:
        _check_research_account(account_key)
        tid = _resolve_tenant_id(tenant_id)
        cap = self._resolved_capability()
        budget_snap = self.budget_tracker.snapshot(tid, account_key, budget=budget)
        return WebResearchStatusOut(
            preferred_provider=cap.preferred_provider,
            default_under_hood=cap.default_under_hood,
            yandex_configured=cap.yandex_configured,
            yandex_state=cap.yandex_state,
            yandex_live_enabled=cap.yandex_live_enabled,
            chromium_default_active=cap.chromium_default_active,
            is_live_capable=cap.is_live_capable,
            label=cap.label,
            note=cap.note,
            budget=budget_snap,
            presets=list(RESEARCH_PRESETS.values()),
        )

    async def status_async(
        self,
        *,
        tenant_id: int | None = None,
        account_key: str = "default",
        budget: WebResearchBudget | None = None,
        session: Any | None = None,
        require_durable: bool = False,
    ) -> WebResearchStatusOut:
        _check_research_account(account_key)
        tid = _resolve_tenant_id(tenant_id)
        cap = self._resolved_capability()
        if session is None and require_durable:
            try:
                from app.core.database import async_session_maker

                async with async_session_maker() as managed_session, managed_session.begin():
                    return await self.status_async(
                        tenant_id=tid,
                        account_key=account_key,
                        budget=budget,
                        session=managed_session,
                        require_durable=True,
                    )
            except WebResearchRefusal:
                raise
            except Exception:
                raise WebResearchRefusal("quota_state_unavailable") from None

        if session is not None:
            _, actor_id, *_ = await _authorize_actor_in_db(session, tid, require_create=False)
            if self.deployment is not None and (
                self.yandex_runner is None or isinstance(self.yandex_runner, YandexRunner)
            ):
                from dataclasses import replace

                provider = await self.preferred_search(session, tid, actor_id)
                paid = provider == "yandex_search_api"
                cap = replace(
                    cap,
                    preferred_provider=provider,
                    default_under_hood=provider,
                    is_live_capable=True,
                    yandex_live_enabled=paid,
                    yandex_state="ready" if paid else "disabled",
                    yandex_configured=paid,
                    label="Yandex Search API" if paid else "Exa",
                    note="Запрос передаётся поисковому сервису.",
                )
            budget_snap = await self.budget_tracker.snapshot_durable(session, tid, account_key, budget=budget)
        else:
            budget_snap = self.budget_tracker.snapshot(tid, account_key, budget=budget)

        return WebResearchStatusOut(
            preferred_provider=cap.preferred_provider,
            default_under_hood=cap.default_under_hood,
            yandex_configured=cap.yandex_configured,
            yandex_state=cap.yandex_state,
            yandex_live_enabled=cap.yandex_live_enabled,
            chromium_default_active=cap.chromium_default_active,
            is_live_capable=cap.is_live_capable,
            label=cap.label,
            note=cap.note,
            budget=budget_snap,
            presets=list(RESEARCH_PRESETS.values()),
        )

    def list_saved_snapshots(self, *, tenant_id: int | None = None) -> list[dict[str, Any]]:
        """Return in-memory evidence snapshots for DB-exempt unit tests."""
        tid = _resolve_tenant_id(tenant_id)
        rows = self._tenant_snapshots.get(tid, [])
        return [dict(item) for item in rows]

    async def list_saved_snapshots_async(
        self,
        *,
        tenant_id: int | None = None,
        boundary: str = "cloud",
        limit: int = 20,
        session: Any | None = None,
        require_durable: bool = False,
    ) -> list[dict[str, Any]]:
        """Return durable `KnowledgeSnippet` rows from PostgreSQL with fresh tenant/actor authorization."""
        tid = _resolve_tenant_id(tenant_id)
        if boundary not in {"local_only", "company", "cloud"}:
            raise ValueError("invalid_boundary")

        if session is None and require_durable:
            try:
                from app.core.database import async_session_maker

                async with async_session_maker() as managed_session, managed_session.begin():
                    return await self.list_saved_snapshots_async(
                        tenant_id=tid,
                        boundary=boundary,
                        limit=limit,
                        session=managed_session,
                        require_durable=True,
                    )
            except WebResearchRefusal:
                raise
            except Exception:
                raise WebResearchRefusal("provider_unavailable") from None

        if session is None:
            return self.list_saved_snapshots(tenant_id=tid)

        _, _, _, allowed_scopes = await _authorize_actor_in_db(session, tid, require_create=False)
        from sqlalchemy import select

        from app.models import KnowledgeSnippet
        from app.models.managers.knowledge_manager import BOUNDARIES

        rows = (
            await session.scalars(
                select(KnowledgeSnippet)
                .where(
                    KnowledgeSnippet.tenant_id == tid,
                    KnowledgeSnippet.context_type == "knowledge",
                    KnowledgeSnippet.acl_scope.in_(allowed_scopes),
                    KnowledgeSnippet.data_boundary.in_(BOUNDARIES[boundary]),
                )
                .order_by(KnowledgeSnippet.id.desc())
                .limit(max(1, min(limit, 100)))
            )
        ).all()
        return [
            {
                "id": int(row.id),
                "tenant_id": int(row.tenant_id),
                "context_type": row.context_type,
                "title": row.title,
                "source_ref": row.source_ref,
                "citation_anchor": row.citation_anchor,
                "revision_hash": row.revision_hash,
                "excerpt": row.excerpt,
                "data_boundary": row.data_boundary,
                "extraction_limit_note": row.extraction_limit_note,
                "fetched_at": row.created_at.isoformat() if getattr(row, "created_at", None) else "",
                "prompt_injection_detected": "prompt-injection" in (row.extraction_limit_note or "").lower(),
            }
            for row in rows
        ]

    async def save_snapshot_as_evidence(
        self,
        snapshot: PageSnapshotOut,
        *,
        tenant_id: int | None = None,
        boundary: str = "cloud",
        session: Any | None = None,
        require_durable: bool = False,
    ) -> dict[str, Any]:
        """Persist a verified live page snapshot as tenant-scoped `KnowledgeSnippet`; block stub snapshots."""
        tid = _resolve_tenant_id(tenant_id)
        if snapshot.is_stub or STUB_SEARCH_MARKER in snapshot.title or STUB_SEARCH_MARKER in snapshot.excerpt:
            raise WebResearchRefusal("stub_cannot_be_live_evidence")
        if boundary not in {"local_only", "company", "cloud"}:
            raise ValueError("invalid_boundary")

        if session is None and require_durable:
            try:
                from app.core.database import async_session_maker

                async with async_session_maker() as managed_session, managed_session.begin():
                    return await self.save_snapshot_as_evidence(
                        snapshot,
                        tenant_id=tid,
                        boundary=boundary,
                        session=managed_session,
                        require_durable=True,
                    )
            except WebResearchRefusal:
                raise
            except Exception:
                raise WebResearchRefusal("provider_unavailable") from None

        if session is not None:
            await _authorize_actor_in_db(session, tid, require_create=True)
            from app.models import KnowledgeSnippet

            record = KnowledgeSnippet(
                tenant_id=tid,
                context_type="knowledge",
                title=snapshot.title[:500],
                source_ref=snapshot.canonical_url,
                citation_anchor=snapshot.citation_anchor or snapshot.canonical_url,
                data_boundary=boundary,
                acl_scope="collection.source.view",
                revision_hash=snapshot.content_hash,
                excerpt=snapshot.excerpt[:2000],
                extraction_limit_note=snapshot.extraction_limit_note,
            )
            session.add(record)
            await session.flush()
            snippet_id = getattr(record, "id", None)
            if type(snippet_id) is not int or snippet_id <= 0:
                raise WebResearchRefusal("provider_unavailable")
        else:
            snippet_id = self._next_local_id
            self._next_local_id += 1

        entry = {
            "id": int(snippet_id),
            "tenant_id": tid,
            "context_type": "knowledge",
            "title": snapshot.title,
            "source_ref": snapshot.canonical_url,
            "citation_anchor": snapshot.citation_anchor or snapshot.canonical_url,
            "revision_hash": snapshot.content_hash,
            "excerpt": snapshot.excerpt,
            "data_boundary": boundary,
            "fetched_at": snapshot.fetched_at.isoformat(),
            "prompt_injection_detected": snapshot.prompt_injection_detected,
        }
        self._tenant_snapshots.setdefault(tid, []).insert(0, entry)
        snapshot.saved_snippet_id = int(snippet_id)
        return entry

    async def _consume_budget(
        self,
        tid: int,
        account_key: str,
        *,
        cost: int = 1,
        budget: WebResearchBudget | None = None,
        session: Any | None = None,
    ) -> dict[str, int | float]:
        if session is not None:
            return await self.budget_tracker.consume_durable(session, tid, account_key, cost=cost, budget=budget)
        return self.budget_tracker.consume(tid, account_key, cost=cost, budget=budget)

    async def fetch_page(
        self,
        data: WebFetchRequest | dict[str, Any],
        *,
        tenant_id: int | None = None,
        account_key: str = "default",
        budget: WebResearchBudget | None = None,
        policy: StaticPolicy = StaticPolicy(),
        resolver: Resolver = default_dns_resolver,
        transport: HttpTransport | None = None,
        chromium_engine: ChromiumUnderHoodEngine | None = None,
        robots_override: str | None = None,
        session: Any | None = None,
        require_durable: bool = False,
    ) -> PageSnapshotOut:
        _check_research_account(account_key)
        tid = _resolve_tenant_id(tenant_id)
        req = data if isinstance(data, WebFetchRequest) else WebFetchRequest.model_validate(data)
        # Reject syntactically unsafe/private targets before charging a durable
        # quota or opening a DB transaction. The actual fetch resolves again and
        # pins the socket to that request's newly validated answer.
        validate_public_url(req.url, policy=policy, resolver=resolver)

        if require_durable and session is not None:
            # A caller-owned transaction cannot be committed by this service,
            # and must never retain locks while a page is fetched.
            raise WebResearchRefusal("quota_state_unavailable")
        if require_durable:
            await self._authorize_and_consume_durable(
                tid,
                account_key,
                cost=1,
                budget=budget,
                require_create=bool(req.save_evidence),
            )
        elif session is not None:
            await _authorize_actor_in_db(session, tid, require_create=bool(req.save_evidence))
            await self._consume_budget(tid, account_key, cost=1, budget=budget, session=session)
        else:
            await self._consume_budget(tid, account_key, cost=1, budget=budget)

        engine = chromium_engine or self.chromium_engine
        effective_mode = "http_plain" if req.fetch_mode in {"auto", "http_plain"} else "chromium_read_only"

        snapshot = await fetch_public_page(
            req.url,
            fetch_mode=effective_mode,
            max_bytes=req.max_bytes,
            timeout_seconds=req.timeout_seconds,
            policy=policy,
            resolver=resolver,
            transport=transport,
            chromium_engine=engine,
            robots_override=robots_override,
        )
        if req.save_evidence:
            await self.save_snapshot_as_evidence(
                snapshot,
                tenant_id=tid,
                boundary=req.data_boundary,
                session=session,
                require_durable=require_durable,
            )
        return snapshot

    async def _execute_search(
        self,
        req: WebSearchRequest,
        *,
        policy: StaticPolicy,
        resolver: Resolver,
        yandex_runner: YandexSearchRunner | None,
        durable_tenant: int | None = None,
    ) -> tuple[SearchProviderKind, list[SearchHitOut], int]:
        """Return provider, discovery candidates and the number discarded, never page evidence."""
        provider = "yandex_search_api"
        if req.provider == "exa":
            if not durable_tenant:
                raise WebResearchRefusal("permission_denied")
            from .exa import search

            provider = "exa"
            runner = search
        else:
            cap = self._resolved_capability(yandex_runner)
            if req.provider == "stub" or (
                req.provider == "auto" and not cap.is_live_capable and self.capability_config.allow_stub_fallback
            ):
                return "stub", build_stub_search_hits(req.query, max_results=req.max_results), 0
            if req.provider == "chromium_headless":
                raise WebResearchRefusal("provider_disabled")
            if not cap.yandex_live_enabled or yandex_runner is None:
                raise WebResearchRefusal(f"provider_{cap.yandex_state}")

            if isinstance(yandex_runner, YandexRunner):
                settings = yandex_runner.settings
                if not durable_tenant or settings.tenant_id != durable_tenant or current_tenant_id() != durable_tenant:
                    raise WebResearchRefusal("permission_denied")
                # Fixed workspace bucket shared by chat, API and workers. A failed attempt still counts.
                await self._authorize_and_consume_durable(
                    durable_tenant,
                    YANDEX_ACCOUNT_KEY,
                    cost=1,
                    budget=WebResearchBudget(daily_quota=settings.daily_limit),
                    require_create=False,
                )

            runner = yandex_runner
        # The runner takes only query + bound. Credentials, provider errors and
        # payloads must not cross this boundary into tool or API diagnostics.
        try:
            async with asyncio.timeout(DEFAULT_TIMEOUT_SECONDS):
                rows = await runner(req.query, req.max_results)
        except WebResearchRefusal as exc:
            code = (
                exc.code
                if exc.code in {"rate_limited", "budget_exhausted", "permission_denied"}
                else "provider_unavailable"
            )
            raise WebResearchRefusal(code) from None
        except Exception:
            raise WebResearchRefusal("provider_unavailable") from None
        if not isinstance(rows, list):
            raise WebResearchRefusal("provider_unavailable")

        hits = []
        seen = set()
        discarded = 0
        for row in rows[: req.max_results]:
            if (
                not isinstance(row, dict)
                or row.get("is_stub")
                or row.get("stub_badge")
                or row.get("provider", provider) != provider
                or any(
                    not isinstance(row.get(k, ""), str) or STUB_SEARCH_MARKER in row.get(k, "")
                    for k in ("title", "snippet", "url")
                )
            ):
                discarded += 1
                continue
            try:
                url, _ = validate_public_url(row.get("url", ""), policy=policy, resolver=resolver)
                parts = urlsplit(url)
                port = parts.port or (443 if parts.scheme == "https" else 80)
                key = (parts.scheme, parts.hostname, port, parts.path, parts.query)
                if key in seen:
                    continue
                title = sanitize_and_extract_page(row.get("title", "")[:240], content_type="text/plain")["excerpt"]
                snippet = sanitize_and_extract_page(row.get("snippet", "")[:400], content_type="text/plain")["excerpt"]
            except (WebResearchRefusal, ValueError):
                discarded += 1
                continue
            seen.add(key)
            hits.append(
                SearchHitOut(
                    rank=len(hits) + 1,
                    title=(title or url)[:240],
                    url=url,
                    snippet=f"{UNTRUSTED_PAGE_MARKER} {snippet}"[:400],
                    provider=provider,
                )
            )
        return provider, hits, discarded

    async def research(
        self,
        data: WebSearchRequest | dict[str, Any],
        *,
        tenant_id: int | None = None,
        account_key: str = "default",
        budget: WebResearchBudget | None = None,
        policy: StaticPolicy = StaticPolicy(),
        resolver: Resolver = default_dns_resolver,
        transport: HttpTransport | None = None,
        chromium_engine: ChromiumUnderHoodEngine | None = None,
        yandex_runner: YandexSearchRunner | None = None,
        robots_override: str | None = None,
        session: Any | None = None,
        require_durable: bool = False,
    ) -> WebResearchRunOut:
        """Execute search -> public page fetch -> evidence-linked summary."""
        _check_research_account(account_key)
        tid = _resolve_tenant_id(tenant_id)
        req = data if isinstance(data, WebSearchRequest) else WebSearchRequest.model_validate(data)
        cfg_budget = budget or self.budget_tracker.default_budget

        if cfg_budget.max_searches_per_run < 1:
            raise WebResearchRefusal("budget_exhausted")
        if require_durable and session is not None:
            raise WebResearchRefusal("quota_state_unavailable")
        if require_durable:
            budget_state = await self._authorize_and_consume_durable(
                tid,
                account_key,
                cost=1,
                budget=cfg_budget,
                require_create=bool(req.save_evidence),
            )
        elif session is not None:
            await _authorize_actor_in_db(session, tid, require_create=bool(req.save_evidence))
            budget_state = await self._consume_budget(tid, account_key, cost=1, budget=cfg_budget, session=session)
        else:
            budget_state = await self._consume_budget(tid, account_key, cost=1, budget=cfg_budget)
        if (
            self.deployment is not None
            and req.provider in {"auto", "yandex_search_api"}
            and (self.yandex_runner is None or isinstance(self.yandex_runner, YandexRunner))
        ):
            if not require_durable:
                raise WebResearchRefusal("permission_denied")
            from app.core.database import async_session_maker
            from app.core.permissions import get_current_user

            async with async_session_maker() as policy_session:
                selected = await self.preferred_search(policy_session, tid, get_current_user().id)
            if req.provider == "yandex_search_api" and selected != "yandex_search_api":
                raise WebResearchRefusal("permission_denied")
            req = req.model_copy(update={"provider": selected})
            if selected == "yandex_search_api":
                yandex_runner = YandexRunner(self.deployment.model_copy(update={"enabled": True, "tenant_id": tid}))
        engine = chromium_engine or self.chromium_engine
        provider_used, hits, discarded = await self._execute_search(
            req,
            policy=policy,
            resolver=resolver,
            yandex_runner=yandex_runner if yandex_runner is not None else self.yandex_runner,
            durable_tenant=tid if require_durable else None,
        )
        search_is_stub = provider_used == "stub"

        fetch_limit = max(0, cfg_budget.max_fetches_per_run)
        urls_to_fetch = req.target_urls[:fetch_limit]
        if not urls_to_fetch and not search_is_stub and req.fetch_top_n > 0:
            urls_to_fetch = [hit.url for hit in hits[: min(req.fetch_top_n, fetch_limit)]]

        pages: list[PageSnapshotOut] = []
        refusals: list[dict[str, str]] = []

        for target_url in urls_to_fetch:
            try:
                if require_durable:
                    budget_state = await self._authorize_and_consume_durable(
                        tid,
                        account_key,
                        cost=1,
                        budget=cfg_budget,
                        require_create=bool(req.save_evidence),
                    )
                elif session is not None:
                    budget_state = await self._consume_budget(
                        tid, account_key, cost=1, budget=cfg_budget, session=session
                    )
                else:
                    budget_state = await self._consume_budget(tid, account_key, cost=1, budget=cfg_budget)
                page = await fetch_public_page(
                    target_url,
                    fetch_mode="http_plain",
                    policy=policy,
                    resolver=resolver,
                    transport=transport,
                    chromium_engine=engine,
                    robots_override=robots_override,
                )
                if req.save_evidence and not page.is_stub:
                    await self.save_snapshot_as_evidence(
                        page,
                        tenant_id=tid,
                        boundary=req.data_boundary,
                        session=session,
                        require_durable=require_durable,
                    )
                pages.append(page)
            except WebResearchRefusal as exc:
                refusals.append(
                    {
                        "url": target_url,
                        "code": exc.code,
                        "message": exc.user_message,
                    }
                )
                if exc.code in {"budget_exhausted", "rate_limited", "quota_state_unavailable", "permission_denied"}:
                    if exc.code in {"quota_state_unavailable", "permission_denied"}:
                        raise
                    break

        overall_is_stub = search_is_stub and len(pages) == 0
        if req.save_evidence and overall_is_stub:
            raise WebResearchRefusal("stub_cannot_be_live_evidence")

        citations: list[CitationItemOut] = []
        for idx, page in enumerate(pages, start=1):
            citations.append(
                CitationItemOut(
                    index=idx,
                    title=page.title,
                    url=page.canonical_url,
                    content_hash=page.content_hash,
                    fetched_at=page.fetched_at,
                    citation_anchor=page.citation_anchor,
                    saved_snippet_id=page.saved_snippet_id,
                )
            )

        preset_meta = RESEARCH_PRESETS.get(req.preset, RESEARCH_PRESETS["general_search"])
        summary_lines: list[str] = [f"### {preset_meta['title']}: «{req.query}»"]

        if overall_is_stub:
            stub_warning = (
                f"{STUB_SEARCH_MARKER} Поиск выполнен в режиме заглушки O-5 "
                "(живой поиск и браузер P20-T05 не активированы). "
                "Результаты помечены как демонстрационные и не могут использоваться как живые доказательства."
            )
            summary_lines.append(stub_warning)
            for hit in hits:
                summary_lines.append(f"- {hit.stub_badge} **{hit.title}** ({hit.url}) — {hit.snippet}")
            citation_coverage = 0.0
        else:
            stub_warning = ""
            cited_count = 0
            for idx, page in enumerate(pages, start=1):
                inj_note = (
                    " ⚠️ [Эвристические маркеры prompt injection — контент остаётся недоверенным]"
                    if page.prompt_injection_detected
                    else ""
                )
                summary_lines.append(
                    f"- **[{idx}] {page.title}** ({page.canonical_url}, `{page.content_hash[:19]}…`){inj_note}: "
                    f"{page.excerpt[:280]}"
                )
                cited_count += 1
            citation_coverage = round(cited_count / len(pages), 4) if pages else 0.0

        if discarded:
            summary_lines.append(f"Часть поисковых результатов отклонена: {discarded}.")
        if not search_is_stub and not pages:
            summary_lines.append(
                "Найденные ссылки не подтверждены чтением страниц." if hits else "Нет доступных результатов поиска."
            )
        if refusals:
            summary_lines.append(
                "Отклонённые адреса: " + "; ".join(f"{r['url']} ({r['code']}: {r['message']})" for r in refusals)
            )

        recommended_actions = _build_recommended_actions(
            req.preset,
            req.query,
            citations,
            is_stub=overall_is_stub,
        )

        return WebResearchRunOut(
            query=req.query,
            preset=req.preset,
            preset_title=preset_meta["title"],
            provider_used=provider_used,
            default_under_hood=provider_used if not search_is_stub else "chromium_headless",
            chromium_used_under_hood=False,
            discovery_state=(
                "stub" if search_is_stub else "partial" if refusals or discarded else "complete" if hits else "empty"
            ),
            discarded_hits=discarded,
            is_stub=overall_is_stub,
            stub_warning=stub_warning,
            search_hits=hits,
            pages=pages,
            refusals=refusals,
            summary_text="\n".join(summary_lines),
            citations=citations,
            citation_coverage=citation_coverage,
            budget=budget_state,
            recommended_actions=recommended_actions,
        )

    async def run_research_task_step(
        self,
        payload: dict[str, Any],
        *,
        tenant_id: int | None = None,
        expected_actor_id: int | None = None,
        account_key: str = "default",
        transport: HttpTransport | None = None,
        resolver: Resolver = default_dns_resolver,
        chromium_engine: ChromiumUnderHoodEngine | None = None,
        session: Any | None = None,
        require_durable: bool = True,
    ) -> dict[str, Any]:
        """Execute a web-research step inside an AgentTask workflow and return structured evidence metadata."""
        tid = _resolve_tenant_id(tenant_id)
        if expected_actor_id is not None:
            from app.core.permissions import get_current_user

            current_actor = get_current_user()
            if type(expected_actor_id) is not int or current_actor is None or current_actor.id != expected_actor_id:
                raise WebResearchRefusal("permission_denied")
        query = str(payload.get("query") or payload.get("goal") or "").strip()
        target_urls = list(payload.get("target_urls") or [])
        public_urls_only = bool(payload.get("public_urls_only", False))
        save_evidence = bool(payload.get("save_evidence", False))
        if public_urls_only:
            # Delegated v2 has no search-provider discovery: accept only an explicit,
            # small URL list. DNS validation happens in the fetcher after DB admission.
            if not target_urls or len(target_urls) > 2 or save_evidence:
                raise WebResearchRefusal("invalid_url")
        run_out = await self.research(
            {
                "query": query,
                "preset": "task_delegation",
                "provider": "stub" if public_urls_only else "auto",
                "max_results": 1,
                "fetch_top_n": 0 if public_urls_only else 2,
                "target_urls": target_urls,
                "save_evidence": save_evidence,
            },
            tenant_id=tid,
            account_key=account_key,
            transport=transport,
            resolver=resolver,
            chromium_engine=chromium_engine,
            session=session,
            require_durable=require_durable,
        )
        return {
            "status": "completed",
            "query": run_out.query,
            "provider_used": run_out.provider_used,
            "chromium_used_under_hood": run_out.chromium_used_under_hood,
            "is_stub": run_out.is_stub,
            "page_count": len(run_out.pages),
            "citation_coverage": run_out.citation_coverage,
            "citations": [c.model_dump(mode="json") for c in run_out.citations],
            "refusals": run_out.refusals,
            "summary_text": run_out.summary_text,
        }


def configured_service(settings: YandexSettings) -> WebResearchService:
    if not settings.enabled:
        return WebResearchService()
    config = ProviderCapabilityConfig(
        yandex_live_enabled=True,
        yandex_folder_id=settings.folder_id,
        yandex_api_key=settings.api_key.get_secret_value(),
        allow_stub_fallback=False,
    )
    runner = YandexRunner(settings) if settings.tenant_id and settings.daily_limit else None
    return WebResearchService(capability_config=config, yandex_runner=runner)


deployment_settings = YandexSettings()
web_research_service = configured_service(deployment_settings)
web_research_service.deployment = deployment_settings
