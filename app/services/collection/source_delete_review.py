"""Interactive source removal. Only a signed digest and aggregate impact leave the service."""

from __future__ import annotations

import hashlib
import json
from dataclasses import astuple, dataclass

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select

from app.core.config import settings
from app.services.collection.source_deletion import SourceDeleteBlocked, _admit, _Candidate, _inspect_source, _remove


def _signer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="collection-source-delete-v1")


def _payload(token: str | None):
    if not isinstance(token, str) or not token or len(token) > 2048:
        return None
    try:
        data = _signer().loads(token, max_age=600)
        return data if isinstance(data, dict) else None
    except (BadData, ValueError, UnicodeError):
        return None


def same_review(previous: str | None, fresh: str) -> bool:
    data = _payload(previous)
    return data is not None and data == _payload(fresh)


def review_message(token: str) -> str:
    return (_payload(token) or {}).get("message", "")


@dataclass(frozen=True)
class Review:
    tenant: int
    actor: int
    source_id: int
    state: str
    links: tuple
    bindings: tuple
    analytics: tuple[int, str]
    coverage: tuple[tuple[int, str], ...] = ()

    def message(self):
        return (
            f"Связанных приостановленных задач: {len({task for task, _ in self.links})}. "
            f"В старых версиях плана освободятся ссылки: {len(self.bindings)}. "
            f"Будут удалены записи аналитики: {self.analytics[0]}, отметки обработки: {sum(n for n, _ in self.coverage)}. "
            "Чтобы только остановить сбор, отключите источник."
        )

    def _data(self):
        raw = json.dumps(astuple(self), separators=(",", ":"), sort_keys=True, default=str)
        return {"digest": hashlib.sha256(raw.encode()).hexdigest(), "message": self.message()}

    def sign(self):
        return _signer().dumps(self._data())

    def matches(self, token: str):
        return _payload(token) == self._data()


def blocked_message(blocked: SourceDeleteBlocked) -> str:
    if blocked.in_task_plan:
        return f"Зависимых задач: {blocked.plan_count}. Сначала измените настройки задач."
    if blocked.blocking_tasks:
        return (
            f"Активных задач: {len(blocked.active_tasks)}. "
            f"Без источников останутся: {len(blocked.last_source_tasks)}. Сначала измените настройки задач."
        )
    return {
        "source_quarantined": "Не подтверждено владение приватным источником. Удаление недоступно.",
        "source_in_job": "Дождитесь завершения сбора или анализа.",
        "source_retained_evidence": "Источник нужен для истории, запуска или отчёта. Вместо удаления отключите сбор.",
        "source_delete_review_required": "Проверьте связи и подтвердите удаление заново.",
    }.get(blocked.reason, "Не удалось проверить связи источника.")


async def _snapshot(session, candidate, actor, role):
    from app.models import AIAnalytics
    from app.models.analysis.analyzed_content_receipt import AnalyzedContentReceipt
    from app.models.collection.collection_seen import CollectionSeen
    from app.models.planner import TaskPlanBinding

    source = candidate.source
    binding = TaskPlanBinding
    bindings = await session.execute(
        select(binding.task_id, binding.revision, binding.name)
        .where(binding.tenant_id == source.tenant_id, binding.source_id == source.id)
        .order_by(binding.task_id, binding.revision, binding.name)
        .with_for_update()
    )

    async def ids(model):
        # Histories can contain millions of processing markers. Keep only a
        # count and a digest of their ordered IDs, not an in-memory copy.
        rows = await session.stream_scalars(
            select(model.id)
            .where(model.tenant_id == source.tenant_id, model.source_id == source.id)
            .order_by(model.id)
            .with_for_update()
            .execution_options(yield_per=1024)
        )
        digest = hashlib.sha256()
        count = 0
        async for row_id in rows:
            digest.update(f"{row_id};".encode("ascii"))
            count += 1
        return count, digest.hexdigest()

    state = json.dumps(
        [
            role,
            source.platform_id,
            source.external_id,
            source.name,
            source.source_type,
            source.params,
            candidate.owner,
            source.owner_user_id,
            source.lane_private,
            source.created_at,
            source.updated_at,
            source.is_active,
        ],
        sort_keys=True,
        default=str,
    )
    return Review(
        source.tenant_id,
        actor,
        source.id,
        state,
        candidate.links,
        tuple(map(tuple, bindings)),
        await ids(AIAnalytics),
        (await ids(AnalyzedContentReceipt), await ids(CollectionSeen)),
    )


async def reviewed_source_delete(session, *, source_id: int, tenant_id: int, confirmation: str | None = None):
    """None previews; even an empty string on submission is a failed confirmation."""
    from app.core.permissions import get_current_user, has_permission
    from app.services.workspace.task_surface import actor_identity
    from app.types import ActionType

    if not all(has_permission(get_current_user(), "source", right) for right in (ActionType.VIEW, ActionType.DELETE)):
        raise PermissionError("source_denied")
    await _admit(session, source_id, tenant_id)
    tenant, actor, role = await actor_identity(session, "source", ActionType.DELETE)
    if tenant != tenant_id:
        raise PermissionError("source_denied")
    candidate = await _inspect_source(session, source_id=source_id, tenant_id=tenant)
    if not isinstance(candidate, _Candidate):
        return candidate
    review = await _snapshot(session, candidate, actor, role)
    if confirmation is None:
        return review
    if not review.matches(confirmation):
        return SourceDeleteBlocked(source_id, candidate.source.name, hold="source_delete_review_required")
    return await _remove(session, candidate)
