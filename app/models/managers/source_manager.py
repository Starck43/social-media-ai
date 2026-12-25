from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import with_db_session
from app.core.permissions import require_permission
from app.types import ActionType
from app.utils.enum_helpers import get_enum_value

from .base_manager import BaseManager

if TYPE_CHECKING:
    from app.types import SourceType

    from ..collection.source import SocialSource


def _protect_telegram_binding(source, changes):
    """Generic CRUD may preserve a binding, never add/retarget/remove one.

    This protects explicit consent through API/web/agent/CLI manager consumers.
    Clearing and reselection must use the picker, including before target edits.
    The reserved key is rejected regardless of platform to prevent retargeting.
    """
    previous = source.params if type(source.params) is dict else {}
    incoming = changes.get("params", previous)
    if type(incoming) is not dict:
        raise PermissionError("telegram_source_picker_required")
    has_binding = "telegram_authorization" in previous
    if not has_binding and "telegram_authorization" in incoming:
        raise PermissionError("telegram_source_picker_required")
    if not has_binding:
        return
    for key in ("tenant_id", "platform_id", "external_id", "owner_user_id"):
        if key in changes and changes[key] != getattr(source, key):
            raise PermissionError("telegram_source_picker_required")
    for key in ("telegram_authorization", "token_owner", "mode"):
        # JSON type fidelity: true and 1 are not the same consent pin.
        if json.dumps(previous.get(key), sort_keys=True) != json.dumps(incoming.get(key), sort_keys=True):
            raise PermissionError("telegram_source_picker_required")


class SourceManager(BaseManager["SocialSource"]):
    """
    Manager for SocialSource model with specialized methods for social media monitoring.

    Provides methods for:
    — Finding sources by a platform, type, activity status
    — Monitoring queue management
    — Bulk operations
    — Search and filtering

    User-facing writes are gated by the caller's platform role
    (`source.create/update/delete`). Collector bookkeeping
    (`update_last_checked`) stays unchecked: ingest/collector run without a
    user context.
    """

    def __init__(self):
        from ..collection.source import SocialSource

        super().__init__(SocialSource)

    # --- permission-gated writes (user surfaces: web, agent tools, CLI) ----

    @require_permission("source", ActionType.CREATE)
    async def create(self, *args: Any, session: AsyncSession | None = None, **kwargs: Any) -> "SocialSource":
        if {"owner_card_id", "lane_private", "tenant"}.intersection(kwargs):
            raise PermissionError("source_lane_ownership_reserved")
        if type(kwargs.get("params")) is dict and "telegram_authorization" in kwargs["params"]:
            raise PermissionError("telegram_source_picker_required")
        if kwargs.get("owner_task_id") is not None:
            from app.services.collection.schedule_sources import lock_source_owner

            async with self._get_owned_session(session) as db:
                owner = await lock_source_owner(db, kwargs["owner_task_id"], tenant_id=kwargs.get("tenant_id"))
                if owner is None:
                    raise ValueError("Source owner is unavailable in this workspace")
                return await self._create_row(*args, session=db, **kwargs)
        if session is not None:
            return await super().create(*args, session=session, **kwargs)
        return await super().create(*args, **kwargs)

    @require_permission("source", ActionType.UPDATE)
    @with_db_session
    async def update_by_id(
        self, instance_id: int, *args: Any, session: AsyncSession | None = None, **kwargs: Any
    ) -> Optional["SocialSource"]:
        if {"owner_card_id", "lane_private", "tenant"}.intersection(kwargs):
            raise PermissionError("source_lane_ownership_reserved")
        owner = None
        if kwargs.get("owner_task_id") is not None:
            from app.services.collection.schedule_sources import lock_source_owner

            # Follow admission lock order: workspace, task, then source.
            owner = await lock_source_owner(session, kwargs["owner_task_id"], tenant_id=kwargs.get("tenant_id"))
            if owner is None:
                raise ValueError("Source owner is unavailable in this workspace")
        # Lock the fresh scoped row, not a form's stale JSON copy. The dedicated
        # picker writes in its own stronger account/grant/source transaction.
        row = (
            await session.execute(
                select(self.model)
                .where(self.model.id == instance_id, *self._tenant_criterion())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        if owner is not None and owner.tenant_id != row.tenant_id:
            raise ValueError("Source owner is unavailable in this workspace")
        if row.lane_private:
            if owner is not None and owner.id != row.owner_task_id:
                raise ValueError("A private source cannot be reassigned")
            if kwargs.get("owner_task_id", row.owner_task_id) is None:
                # Match the database guard in the instance returned to the caller.
                kwargs["is_active"] = False
        _protect_telegram_binding(row, kwargs)
        if "owner_task_id" in kwargs:
            return await self._update_row(instance_id, *args, session=session, **kwargs)
        return await super().update_by_id(instance_id, *args, session=session, **kwargs)

    @require_permission("source", ActionType.DELETE)
    async def delete_by_id(self, instance_id: int, *args: Any, session: AsyncSession | None = None) -> bool:
        if session is not None:
            return await super().delete_by_id(instance_id, *args, session=session)
        return await super().delete_by_id(instance_id, *args)

    async def get_source_with_platform(
        self,
        source_id: Optional[int] = None,
        external_id: Optional[str] = None,
    ) -> tuple["SocialSource", dict[str, Any]]:
        """
        Get source with its platform data in a single query using the ORM.

        Args:
            source_id: ID of the source to fetch
            external_id: External ID of the source (requires platform_id)

        Returns:
            A tuple of (Source instance, platform_data_dict)
        """
        if not source_id and not external_id:
            raise ValueError("Either source_id or external_id must be provided")

        # Build the base query
        query = self.filter(is_active=True)

        if source_id:
            query = query.filter(id=source_id)
        elif external_id:
            query = query.filter(external_id=external_id)

        # Execute the query with platform eager loading
        source = await query.select_related("platform").first()

        if not source:
            identifier = f"ID {source_id}" if source_id else f"external_id '{external_id}'"
            raise ValueError(f"Active source with {identifier} not found")

        # Extract platform data - only include fields that exist on Platform model
        platform = source.platform
        platform_data: dict[str, Any] = {
            "id": platform.id,
            "name": platform.name,
            "platform_type": get_enum_value(platform.platform_type),
            "is_active": platform.is_active,
        }

        return source, platform_data

    async def get_active_sources(
        self, platform_id: Optional[int] = None, source_type: Optional["SourceType"] = None
    ) -> list["SocialSource"]:
        """
        Get all active sources with optional filters.

        Args:
                platform_id: Optional platform ID filter
                source_type: Optional source type filter

        Returns:
                List of active Source objects
        """
        qs = self.filter(is_active=True)

        if platform_id:
            qs = qs.filter(platform_id=platform_id)

        if source_type:
            qs = qs.filter(source_type=source_type)

        return list(await qs)

    async def get_sources_for_monitoring(
        self, hours_since_check: int = 24, platform_id: Optional[int] = None
    ) -> list["SocialSource"]:
        """
        Get sources that need monitoring (not checked recently or never checked).

        Args:
                hours_since_check: Hours since last check to consider stale
                platform_id: Optional platform filter

        Returns:
                List of Source objects needing monitoring
        """
        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours_since_check)

        qs = self.filter(is_active=True)

        if platform_id:
            qs = qs.filter(platform_id=platform_id)

        # Get sources that were never checked or checked before cutoff
        sources = await qs

        return [s for s in sources if s.last_checked is None or cast(datetime, s.last_checked) <= cutoff_time]

    async def get_source_by_platform(self, platform_id: int, external_id: str) -> Optional["SocialSource"]:
        """
        Get source by a platform and external ID.

        Args:
                platform_id: Platform ID
                external_id: External ID in the social platform

        Returns:
                Source object or None
        """
        return await self.filter(platform_id=platform_id, external_id=external_id).first()

    @require_permission("source", ActionType.CREATE)
    async def create_source(
        self,
        platform_id: int,
        source_type: "SourceType",
        external_id: str,
        name: Optional[str] = None,
        params: Optional[dict] = None,
        is_active: bool = True,
        owner_user_id: Optional[int] = None,
    ) -> "SocialSource":
        """
        Create a new source with validation.

        Args:
                platform_id: ID of the platform
                source_type: Type of source (USER, GROUP, CHANNEL, CHAT)
                external_id: External ID in the social platform
                name: Optional display name
                params: Optional parameters for collection
                is_active: Whether the source is active
                owner_user_id: The member whose personal credential it collects
                    with; None means service credential only

        Returns:
                Created Source object

        Raises:
                ValueError: If source already exists
        """
        # Check if source already exists
        existing = await self.get_source_by_platform(platform_id, external_id)
        if existing:
            raise ValueError(f"Source with platform_id={platform_id} and external_id='{external_id}' already exists")

        return await self.create(
            platform_id=platform_id,
            source_type=source_type,
            external_id=external_id,
            name=name or f"Source {external_id}",
            params=params or {},
            is_active=is_active,
            owner_user_id=owner_user_id,
        )

    async def search_sources(
        self, query: str, platform_id: Optional[int] = None, source_type: Optional["SourceType"] = None
    ) -> list["SocialSource"]:
        """
        Search sources by name or external ID with filters.

        Args:
                query: Search query string
                platform_id: Optional platform filter
                source_type: Optional source type filter

        Returns:
                List of matching Source objects
        """

        # Start with basic filter
        qs = self.filter(is_active=True)

        # Apply text search
        if query:
            sources = list(await qs)
            # Filter in memory for now (can be optimized with database LIKE)
            sources = [
                s
                for s in sources
                if query.lower() in (s.name or "").lower() or query.lower() in (s.external_id or "").lower()
            ]
        else:
            sources = list(await qs)

        # Apply filters
        if platform_id:
            sources = [s for s in sources if s.platform_id == platform_id]

        if source_type:
            sources = [s for s in sources if s.source_type == source_type]

        return sources

    async def get_by_type(
        self,
        source_type: "SourceType",
        platform_id: Optional[int] = None,
    ) -> list["SocialSource"]:
        """
        Get sources by type with optional filters.

        Args:
                source_type: Type of sources to get
                platform_id: Optional platform filter

        Returns:
                List of Source objects
        """
        qs = self.filter(source_type=source_type, is_active=True)

        if platform_id:
            qs = qs.filter(platform_id=platform_id)

        return list(await qs)

    async def update_last_checked(
        self, source_id: int, timestamp: Optional[datetime] = None
    ) -> Optional["SocialSource"]:
        """Update last_checked timestamp for a source.

        Collector/ingest bookkeeping: bypasses the permission gate (runs
        without a user context). User-facing toggles go through the gated
        `update_by_id` instead.

        Args:
                source_id: ID of the source to update
                timestamp: An optional timestamp (defaults to now UTC)

        Returns:
                Updated Source object or None if not found
        """
        from .base_manager import BaseManager

        if timestamp is None:
            # Ensure timezone-aware datetime
            timestamp = datetime.now(timezone.utc)
        elif timestamp.tzinfo is None:
            # Add UTC timezone if naive
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        return await BaseManager.update_by_id(self, source_id, last_checked=timestamp)

    @staticmethod
    def collection_cursor_identity(source: SocialSource) -> str:
        """Compare the observed binding with the locked source, excluding mutable coverage."""
        params = source.params or {}
        return json.dumps(
            [
                source.tenant_id,
                source.platform_id,
                str(source.source_type),
                source.external_id,
                getattr(source, "owner_user_id", None),
                params.get("query"),
                params.get("mode"),
                params.get("token_owner"),
                params.get("telegram_authorization"),
            ],
            sort_keys=True,
            separators=(",", ":"),
        )

    @with_db_session
    async def update_collection_cursor(
        self,
        source_id: int,
        feed_key: str,
        *,
        covered_from: datetime,
        covered_to: datetime,
        expected_identity: str | None = None,
        max_entries: int = 100,
        session: AsyncSession = None,  # type: ignore[assignment]
    ) -> None:
        """Record a bounded contiguous `[covered_from, covered_to]` cursor on a source.

        Collector bookkeeping in a short standalone `FOR UPDATE` transaction so
        concurrent derived feeds never clobber each other or unrelated params.
        """
        from app.utils.date_parsing import universal_date_parser

        if not isinstance(feed_key, str) or not feed_key or len(feed_key) > 64:
            raise ValueError("invalid_collection_feed_key")
        norm_from = (
            covered_from.replace(tzinfo=timezone.utc)
            if covered_from.tzinfo is None
            else covered_from.astimezone(timezone.utc)
        )
        norm_to = (
            covered_to.replace(tzinfo=timezone.utc)
            if covered_to.tzinfo is None
            else covered_to.astimezone(timezone.utc)
        )
        if norm_from > norm_to:
            return

        locked = await session.scalar(
            select(self.model)
            .where(
                self.model.id == source_id,
                *self._tenant_criterion(),
                self.model.is_active.is_(True),
                self.model.lane_private.is_(False),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None or (
            expected_identity is not None and self.collection_cursor_identity(locked) != expected_identity
        ):
            return
        params = dict(locked.params) if isinstance(locked.params, dict) else {}
        existing = params.get("_collection_cursors")
        cursors = dict(existing) if isinstance(existing, dict) else {}

        prev = cursors.get(feed_key)
        if isinstance(prev, dict):
            prev_from = universal_date_parser(prev.get("covered_from"))
            prev_to = universal_date_parser(prev.get("covered_to"))
            if (
                prev_from is not None
                and prev_to is not None
                and prev_from <= prev_to
                and prev_from <= norm_to
                and norm_from <= prev_to
            ):
                norm_from = min(prev_from, norm_from)
                norm_to = max(prev_to, norm_to)

        cursors[feed_key] = {
            "covered_from": norm_from.isoformat(),
            "covered_to": norm_to.isoformat(),
        }
        if len(cursors) > max_entries:
            ranked = sorted(
                cursors.items(),
                key=lambda item: (
                    universal_date_parser(item[1].get("covered_to")) if isinstance(item[1], dict) else None
                )
                or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )
            cursors = dict(ranked[:max_entries])

        params["_collection_cursors"] = cursors
        locked.params = params
        await session.flush()

    async def get_stats(self) -> dict:
        """
        Get statistics about sources.

        Returns:
                Dict with source statistics
        """
        all_sources = await self.filter()

        stats: dict[str, Any] = {
            "total": len(all_sources),
            "active": len([s for s in all_sources if s.is_active]),
            "inactive": len([s for s in all_sources if not s.is_active]),
            "by_type": {},
            "by_platform": {},
            "never_checked": len([s for s in all_sources if s.last_checked is None]),
        }

        for source in all_sources:
            type_name = get_enum_value(source.source_type)
            stats["by_type"][type_name] = stats["by_type"].get(type_name, 0) + 1
            stats["by_platform"][source.platform_id] = stats["by_platform"].get(source.platform_id, 0) + 1

        return stats
