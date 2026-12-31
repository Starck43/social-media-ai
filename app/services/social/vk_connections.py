"""Authorized resolution and safe metadata for explicitly selected VK access.

Task selections are identifiers, never credentials or authority. Every call
reloads the interactive actor, active workspace and membership before reading
the exact actor-owned vault row or resolving the deployment's service token.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any, Mapping

from sqlalchemy import and_

from app.services.social.refresh_status import refresh_failure_blocks
from app.services.social.vk_access import (
    METHOD_MODES,
    VKAccessDecision,
    VKAccessSnapshot,
    VKSelection,
    VKSelectionError,
    decide_vk_access,
    parse_vk_selection,
)

_KNOWN_SCOPES = frozenset(
    {
        "vkid.personal_info",
        "email",
        "phone",
        "offline",
        "wall",
        "groups",
        "users",
        "photos",
    }
)


_read_only = ContextVar("vk_read_only", default=False)
_preview_renewable = ContextVar("vk_preview_renewable", default=False)


@contextmanager
def without_vk_renewal():
    """Directory reads and identity probes must never start an OAuth refresh."""
    token = _read_only.set(True)
    try:
        yield
    finally:
        _read_only.reset(token)


@contextmanager
def preview_renewable_vk_access():
    """Read-only action-display probe: treat auto-renewable expired VK tokens as runnable."""
    token = _preview_renewable.set(True)
    try:
        yield
    finally:
        _preview_renewable.reset(token)


@dataclass
class _RunRenewalProbe:
    # Metadata only. Never carry an ORM row, decrypted credential or transaction.
    pins: set[tuple[int, int, int]] = field(default_factory=set)
    expected: tuple | None = None
    busy: set[tuple[int, int, int]] = field(default_factory=set)
    authorized: frozenset[tuple[int, int, int]] | None = None
    attempted: frozenset[tuple[int, int, int]] = frozenset()


def run_vk_recheck_needed() -> bool:
    probe = _run_probe.get()
    return probe is not None and bool(probe.pins or probe.busy or probe.expected is not None)


class CanonicalVKRefreshPending(ValueError):
    """A peer owns a recent durable claim; not a reason for browser reauthorization."""

    def __init__(self, binding, candidates=()):
        super().__init__("vk_refresh_pending")
        self.binding = binding
        self.candidates = frozenset(candidates)


def _recent_pending(row) -> bool:
    meta = getattr(row, "meta", None)
    marker = meta.get("refresh_attempt") if isinstance(meta, Mapping) else None
    if not isinstance(marker, dict) or marker.get("state") != "pending" or not marker.get("id"):
        return False
    try:
        since = datetime.fromisoformat(marker["started_at"])
        age = datetime.now(timezone.utc) - since
    except (KeyError, ValueError, TypeError):
        return False
    # A time bound limits only deferral; it NEVER frees a spendable claim.
    return timedelta() <= age <= timedelta(minutes=2)


class _RestartAfterVKRefresh(Exception):
    def __init__(self, pins, binding):
        super().__init__("canonical_vk_refresh_required")
        self.pins = tuple(sorted(pins))
        self.candidates = frozenset(pins)
        self.binding = binding


_run_probe: ContextVar[_RunRenewalProbe | None] = ContextVar("canonical_run_vk_probe", default=None)


def fence_run_vk_renewal(binding: tuple, *, will_execute: bool = True, eligible: set | None = None) -> None:
    """Final barrier before creating work or using provider resources."""
    probe = _run_probe.get()
    if probe is None:
        return
    if probe.expected is not None and probe.expected != binding:
        raise VKConnectionDenied("vk_access_connection_changed")
    if eligible is not None and not (probe.busy | probe.pins) <= eligible:
        raise VKConnectionDenied("vk_access_connection_unavailable")
    if probe.busy:
        if will_execute:
            raise CanonicalVKRefreshPending(binding, probe.busy | probe.pins)
        raise VKConnectionDenied("vk_access_connection_unavailable")
    if probe.pins:
        # The first pass may look through expiry *only* to finish ALL other
        # authorization checks. It cannot write a receipt or dispatch anything.
        raise _RestartAfterVKRefresh(probe.pins if will_execute else (), binding)


async def with_run_vk_renewal(transaction, *, wait_for_peer: bool = True):
    """Recheck the whole binding around each bounded, exact refresh."""
    from app.services.social.vk_oauth import renew_pinned_access

    binding, authorized = None, None
    attempted = set()
    delays = iter((0.25, 0.5, 1.0, 2.0) if wait_for_peer else ())
    while True:
        token = _run_probe.set(
            _RunRenewalProbe(expected=binding, authorized=authorized, attempted=frozenset(attempted))
        )
        try:
            try:
                return await transaction()
            except (_RestartAfterVKRefresh, CanonicalVKRefreshPending) as error:
                outcome = error
        finally:
            _run_probe.reset(token)
        if binding is None:
            binding = outcome.binding
            authorized = outcome.candidates
        if isinstance(outcome, CanonicalVKRefreshPending):
            # Unclaimed siblings are not failures: the peer may be moving
            # through the same binding. No OAuth or due advance while it holds
            # a live claim. Genuine authorization denials never reach this branch.
            delay = next(delays, None)
            if delay is None:
                raise outcome
            await asyncio.sleep(delay)  # Never wait while holding DB locks.
        elif outcome.pins:
            # Renew just one then recheck authorization anew before the next.
            # The initial fence bounds the set; no second attempt or fallback.
            pin = outcome.pins[0]
            attempted.add(pin)
            _tenant, owner, credential = pin
            try:
                await renew_pinned_access(owner, credential)
            except Exception:
                # The next transaction sees either a usable row, a live
                # peer claim, or a genuine refusal. Never clear/reclaim a marker.
                pass
        else:
            # Dry/no-provider paths can do a final strict read, never refresh.
            authorized = frozenset()


_outbound = ContextVar("canonical_vk_outbound", default=None)


def vk_subject_digest(meta) -> str | None:
    """Identity shared by search admission and the exact credential read."""
    subject = str(meta.get("user_id")) if isinstance(meta, Mapping) else ""
    if not 0 < len(subject) <= 20 or not subject.isascii() or not subject.isdigit() or int(subject) <= 0:
        return None
    return sha256(subject.encode()).hexdigest()


@contextmanager
def canonical_collection_renewal(recheck, pins, *, search_sessions=None):
    """Only the already-authorized collect operation may retry credential resolution.

    No provider method has been called yet. Never re-run a dispatched step.
    """
    subjects = None
    if search_sessions is not None:
        subjects = {key: search_sessions.get(str(key[2]), {}).get("subject") for key in pins}
    token = _outbound.set((recheck, set(pins), subjects))
    try:
        yield
    finally:
        _outbound.reset(token)


class VKConnectionDenied(PermissionError):
    """Fixed safe error code for an unavailable or unauthorized selection."""


def _deny(code: str) -> VKConnectionDenied:
    return VKConnectionDenied(code)


async def _fresh_context(*, tenant_id: int, actor_id: int, canonical_read: bool = False) -> tuple[Any, Any, Any]:
    """Require the current interactive identity and reload active rights."""
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models import Tenant, User
    from app.models.managers.tenant_manager import tenant_users
    from app.types import ActionType

    actor = get_current_user()
    if (
        is_bypass()
        or type(tenant_id) is not int
        or tenant_id <= 0
        or type(actor_id) is not int
        or actor_id <= 0
        or current_tenant_id() != tenant_id
        or type(getattr(actor, "id", None)) is not int
        or actor.id != actor_id
    ):
        raise _deny("vk_access_actor_or_workspace_required")

    user = await User.objects.get(id=actor_id, is_active=True)
    tenant = await Tenant.objects.get(id=tenant_id, is_active=True)
    if user is None or tenant is None:
        raise _deny("vk_access_actor_or_workspace_inactive")
    from app.services.connections.visibility import hidden_for_user

    if "vk" in await hidden_for_user(user):
        raise _deny("vk_access_actor_or_workspace_inactive")
    memberships = await tenant_users.web_memberships(actor_id)
    membership = next((row for row in memberships if row.tenant_id == tenant_id and row.is_active), None)
    if membership is None:
        raise _deny("vk_access_membership_required")
    grants = await tenant_users.member_grants(membership)
    if canonical_read:
        if ("source", ActionType.VIEW) not in grants:
            raise _deny("vk_access_source_view_required")
        return user, tenant, membership
    if ("source", ActionType.ANALYZE) not in grants:
        raise _deny("vk_access_analysis_permission_required")
    if ("agenttask", ActionType.UPDATE) not in grants:
        raise _deny("vk_access_task_permission_required")
    return user, tenant, membership


def _safe_scopes(raw: object) -> frozenset[str]:
    """Parse only known grant names from persisted VK OAuth scope metadata."""
    if not isinstance(raw, str):
        return frozenset()
    values = raw.replace(",", " ").split()
    return frozenset(value for value in values if value in _KNOWN_SCOPES)


def _method_grants(raw: object) -> frozenset[str] | None:
    """Return explicitly configured known methods; unknown config fails closed."""
    if not isinstance(raw, (list, tuple)) or any(type(value) is not str for value in raw):
        return None
    if any(value not in METHOD_MODES for value in raw):
        return None
    return frozenset(raw)


def _method_scope_requirements(raw: object) -> dict[str, frozenset[str]]:
    """Validate a trusted method-to-scope declaration; malformed means unknown."""
    if not isinstance(raw, Mapping):
        return {}
    requirements: dict[str, frozenset[str]] = {}
    for method, scopes in raw.items():
        if (
            type(method) is not str
            or method not in METHOD_MODES
            or not isinstance(scopes, list)
            or any(type(scope) is not str or scope not in _KNOWN_SCOPES for scope in scopes)
        ):
            return {}
        requirements[method] = frozenset(scopes)
    return requirements


async def _snapshot(
    selection: VKSelection,
    *,
    tenant_id: int,
    actor_id: int,
    include_credential: bool = False,
    include_refresh_status: bool = False,
) -> tuple[VKAccessSnapshot | None, Any | None]:
    """Load exact connection metadata; second result is the exact vault row."""
    from app.core.config import settings

    if selection.mode == "api":
        configured = bool(settings.VK_SERVICE_KEY)
        if not configured:
            return None, None
        snapshot = VKAccessSnapshot(
            tenant_id=tenant_id,
            mode="api",
            active=True,
            granted_scopes=_safe_scopes(" ".join(settings.VK_SERVICE_GRANTED_SCOPES or [])),
            allowed_methods=_method_grants(settings.VK_SERVICE_METHOD_GRANTS),
            method_scopes=_method_scope_requirements(settings.VK_SERVICE_METHOD_SCOPES),
        )
        return snapshot, None

    from app.models.identity.user_credential import UserCredential
    from app.models.managers.user_credential_manager import user_credentials

    query = user_credentials.filter(
        id=selection.credential_id,
        user_id=actor_id,
        platform="vk",
        kind="user_token",
    )
    if include_credential:
        row = await query.first()
    else:
        columns = [
            UserCredential.id,
            UserCredential.user_id,
            UserCredential.is_active,
            UserCredential.expires_at,
            UserCredential.meta,
        ]
        if include_refresh_status:
            # Canonical run and action previews need only the presence flag, never ciphertext.
            columns.append(
                and_(
                    UserCredential.refresh_secret_encrypted.is_not(None), UserCredential.refresh_secret_encrypted != ""
                ).label("has_refresh_secret")
            )
        row = await query.values(*columns).first_row()
    if row is None:
        return None, None
    meta = row.meta if isinstance(row.meta, Mapping) else {}
    grants = _method_grants(meta.get("vk_method_grants")) if "vk_method_grants" in meta else None
    method_scopes = _method_scope_requirements(meta.get("vk_method_scopes"))
    return (
        VKAccessSnapshot(
            tenant_id=tenant_id,
            mode="user",
            credential_id=row.id,
            owner_user_id=row.user_id,
            active=row.is_active is True,
            expires_at=row.expires_at,
            granted_scopes=_safe_scopes(meta.get("scope")),
            allowed_methods=grants,
            method_scopes=method_scopes,
        ),
        row,
    )


async def _authorized_snapshot(
    selection: VKSelection,
    *,
    tenant_id: int,
    actor_id: int,
    include_credential: bool = False,
    canonical_read: bool = False,
) -> tuple[VKAccessSnapshot | None, Any | None, frozenset[int]]:
    try:
        await _fresh_context(tenant_id=tenant_id, actor_id=actor_id, canonical_read=canonical_read)
    except VKConnectionDenied:
        raise
    except Exception:
        raise _deny("vk_access_authority_unavailable") from None
    active_member_ids = frozenset({actor_id})
    try:
        snapshot, row = await _snapshot(
            selection,
            tenant_id=tenant_id,
            actor_id=actor_id,
            include_credential=include_credential,
            include_refresh_status=canonical_read
            and not _read_only.get()
            and (_run_probe.get() is not None or _preview_renewable.get()),
        )
    except Exception:
        raise _deny("vk_access_connection_unavailable") from None
    outbound = _outbound.get()
    if canonical_read and include_credential and selection.mode == "user" and outbound is not None:
        # A browser login can replace the account on the same numeric pin
        # after worker authorization. Check the very row reveal() will use,
        # including the fresh lookup after an intervening OAuth renewal.
        subjects = outbound[2]
        if subjects is not None:
            expected = subjects.get((tenant_id, actor_id, selection.credential_id))
            if not expected or row is None or vk_subject_digest(row.meta) != expected:
                raise _deny("vk_access_connection_changed")
    return snapshot, row, active_member_ids


async def _renew_if_expiring(user_id: int) -> str | None:
    """Renew a personal VK access token through its stored refresh token.

    A VK ID access token lives one hour while the refresh token lasts months, so
    a scheduled or preview request must never fail merely because the access
    token aged out between runs. Imported lazily to keep module loading cheap.
    """
    from app.services.social.vk_oauth import renew_if_expiring

    return await renew_if_expiring(user_id)


async def _renew_expired_selection(
    selection: VKSelection,
    *,
    tenant_id: int,
    actor_id: int,
    include_credential: bool,
    canonical_read: bool,
) -> tuple[VKAccessSnapshot | None, Any | None, frozenset[int]] | None:
    """One bounded renewal attempt for an expired personal token, else None."""
    if _read_only.get() or selection.mode != "user":
        return None
    try:
        renewed = await _renew_if_expiring(actor_id)
    except Exception:
        return None
    if not renewed:
        return None
    return await _authorized_snapshot(
        selection,
        tenant_id=tenant_id,
        actor_id=actor_id,
        include_credential=include_credential,
        canonical_read=canonical_read,
    )


async def check_selected_access(
    selection: VKSelection | Mapping[str, Any],
    *,
    tenant_id: int,
    actor_id: int,
    required_methods: frozenset[str],
    required_scopes: frozenset[str] = frozenset(),
) -> VKAccessDecision:
    """Authorize an explicit mode against fresh actor/workspace/credential facts."""
    try:
        parsed = selection if isinstance(selection, VKSelection) else parse_vk_selection(selection)
    except (VKSelectionError, TypeError, AttributeError) as exc:
        raise _deny("vk_access_selection_invalid") from None
    snapshot, _, members = await _authorized_snapshot(parsed, tenant_id=tenant_id, actor_id=actor_id)
    decision = decide_vk_access(
        parsed,
        snapshot,
        tenant_id=tenant_id,
        active_member_ids=members,
        required_methods=required_methods,
        required_scopes=required_scopes,
    )
    if not decision.allowed and decision.reason == "connection_expired":
        # A scheduled run must renew the hourly token instead of asking a person
        # to reconnect; a failed renewal keeps the honest reauth verdict.
        retried = await _renew_expired_selection(
            parsed, tenant_id=tenant_id, actor_id=actor_id, include_credential=False, canonical_read=False
        )
        if retried is not None:
            snapshot, _, members = retried
            decision = decide_vk_access(
                parsed,
                snapshot,
                tenant_id=tenant_id,
                active_member_ids=members,
                required_methods=required_methods,
                required_scopes=required_scopes,
            )
    return decision


def _canonical_read_snapshot(snapshot: VKAccessSnapshot | None) -> VKAccessSnapshot | None:
    """Apply mode-scoped read defaults for canonical tasks when explicit grant lists are unset.

    Explicitly configured ``VK_SERVICE_METHOD_GRANTS`` or ``meta["vk_method_grants"]``
    always remain authoritative. ``check_selected_access`` (non-canonical path) stays
    strictly fail-closed when grant metadata is absent.
    """
    if snapshot is None or snapshot.allowed_methods is not None:
        return snapshot
    default_methods = frozenset(method for method, modes in METHOD_MODES.items() if snapshot.mode in modes)
    default_scopes = snapshot.method_scopes or {method: frozenset() for method in default_methods}
    return VKAccessSnapshot(
        tenant_id=snapshot.tenant_id,
        mode=snapshot.mode,
        credential_id=snapshot.credential_id,
        owner_user_id=snapshot.owner_user_id,
        active=snapshot.active,
        expires_at=snapshot.expires_at,
        granted_scopes=snapshot.granted_scopes,
        allowed_methods=default_methods,
        live_verified_methods=snapshot.live_verified_methods,
        method_scopes=default_scopes,
    )


async def check_canonical_read_access(
    selection: VKSelection,
    *,
    tenant_id: int,
    actor_id: int,
    required_methods: frozenset[str],
    allow_expired: bool = False,
) -> VKAccessDecision:
    """Check pinned read metadata for canonical plans without legacy task-write grants."""
    snapshot, row, members = await _authorized_snapshot(
        selection,
        tenant_id=tenant_id,
        actor_id=actor_id,
        canonical_read=True,
    )
    decision = decide_vk_access(
        selection,
        _canonical_read_snapshot(snapshot),
        tenant_id=tenant_id,
        active_member_ids=members,
        required_methods=required_methods,
        allow_expired=allow_expired,
    )
    probe = _run_probe.get()
    if (
        not allow_expired
        and not _read_only.get()
        and _preview_renewable.get()
        and probe is None
        and selection.mode == "user"
        and decision.reason == "connection_expired"
    ):
        otherwise = decide_vk_access(
            selection,
            _canonical_read_snapshot(snapshot),
            tenant_id=tenant_id,
            active_member_ids=members,
            required_methods=required_methods,
            allow_expired=True,
        )
        if not otherwise.allowed:
            return otherwise
        meta = getattr(row, "meta", None)
        if (
            isinstance(meta, Mapping)
            and meta.get("refresh_available") is True
            and getattr(row, "has_refresh_secret", False) is True
            and not meta.get("refresh_attempt")
            and not refresh_failure_blocks(meta.get("refresh_failed_at"), now=datetime.now(timezone.utc))
        ):
            return otherwise
        return decision
    if (
        not allow_expired
        and not _read_only.get()
        and probe is not None
        and selection.mode == "user"
        and decision.reason == "connection_expired"
    ):
        otherwise = decide_vk_access(
            selection,
            _canonical_read_snapshot(snapshot),
            tenant_id=tenant_id,
            active_member_ids=members,
            required_methods=required_methods,
            allow_expired=True,
        )
        if not otherwise.allowed:
            return otherwise
        key = (tenant_id, actor_id, selection.credential_id)
        meta = getattr(row, "meta", None)
        if (
            (probe.authorized is None or key in probe.authorized)
            and isinstance(meta, Mapping)
            and meta.get("refresh_available") is True
            and getattr(row, "has_refresh_secret", False) is True
        ):
            if _recent_pending(row):
                probe.busy.add(key)
                return otherwise
            if key not in probe.attempted and not meta.get("refresh_attempt"):
                probe.pins.add(key)
                return otherwise
    return decision


async def resolve_selected_token(
    selection: VKSelection | Mapping[str, Any],
    *,
    tenant_id: int,
    actor_id: int,
    required_methods: frozenset[str],
    required_scopes: frozenset[str] = frozenset(),
    canonical_read: bool = False,
) -> str:
    """Reveal only the pinned credential after a fresh successful capability check."""
    try:
        parsed = selection if isinstance(selection, VKSelection) else parse_vk_selection(selection)
    except (VKSelectionError, TypeError, AttributeError):
        raise _deny("vk_access_selection_invalid") from None
    snapshot, row, members = await _authorized_snapshot(
        parsed, tenant_id=tenant_id, actor_id=actor_id, include_credential=True, canonical_read=canonical_read
    )
    effective_snapshot = _canonical_read_snapshot(snapshot) if canonical_read else snapshot
    decision = decide_vk_access(
        parsed,
        effective_snapshot,
        tenant_id=tenant_id,
        active_member_ids=members,
        required_methods=required_methods,
        required_scopes=required_scopes,
    )
    outbound = _outbound.get() if canonical_read and not _read_only.get() else None
    key = (tenant_id, actor_id, parsed.credential_id)
    if decision.reason == "connection_expired" and outbound is not None and key in outbound[1]:
        # An expiry between pages of a long collection is not an invitation to
        # replay the first page. Verify this very method/scope except for expiry,
        # then re-enter owned worker authorization before this pending request.
        otherwise = decide_vk_access(
            parsed,
            effective_snapshot,
            tenant_id=tenant_id,
            active_member_ids=members,
            required_methods=required_methods,
            required_scopes=required_scopes,
            allow_expired=True,
        )
        if otherwise.allowed:
            outbound[1].remove(key)
            await outbound[0]()
            snapshot, row, members = await _authorized_snapshot(
                parsed, tenant_id=tenant_id, actor_id=actor_id, include_credential=True, canonical_read=True
            )
            decision = decide_vk_access(
                parsed,
                _canonical_read_snapshot(snapshot),
                tenant_id=tenant_id,
                active_member_ids=members,
                required_methods=required_methods,
                required_scopes=required_scopes,
            )
        else:
            decision = otherwise
    if not canonical_read and not decision.allowed and decision.reason == "connection_expired":
        retried = await _renew_expired_selection(
            parsed,
            tenant_id=tenant_id,
            actor_id=actor_id,
            include_credential=True,
            canonical_read=canonical_read,
        )
        if retried is not None:
            snapshot, row, members = retried
            effective_snapshot = _canonical_read_snapshot(snapshot) if canonical_read else snapshot
            decision = decide_vk_access(
                parsed,
                effective_snapshot,
                tenant_id=tenant_id,
                active_member_ids=members,
                required_methods=required_methods,
                required_scopes=required_scopes,
            )
    if not decision.allowed:
        raise _deny(decision.reason)
    if parsed.mode == "api":
        from app.services.social.credentials import resolve_token

        try:
            token = await resolve_token("vk", kinds=("service_token",))
        except Exception:
            raise _deny("vk_access_credential_unavailable") from None
        if not token:
            raise _deny("vk_access_connection_missing")
        return token
    if row is None or row.is_active is not True:
        raise _deny("vk_access_connection_revoked")
    try:
        token = row.reveal()
    except Exception:
        raise _deny("vk_access_credential_unavailable") from None
    if not isinstance(token, str) or not token:
        raise _deny("vk_access_credential_unavailable")
    return token


def _account_id(meta: Mapping[str, Any]) -> int | None:
    value = meta.get("user_id")
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _expires_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def _expiry_fields(value: datetime | None) -> dict[str, Any]:
    """Expiry in UTC plus the workspace-local reading and a plain verdict.

    A bare UTC timestamp is routinely misread as local time, which turns a live
    credential into an "expired" one. The verdict is computed here so no caller
    has to subtract hours from an ISO string.
    """
    if value is None:
        return {"expires_at": None, "expires_at_local": None, "expires_in_seconds": None, "expired": False}
    # Imported here so the mocked adapter tests can load this module without the
    # application package; the settings read is the only reason for the import.
    from zoneinfo import ZoneInfo

    from app.core.config import settings

    moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    local_zone = ZoneInfo(settings.SCHEDULER_TIMEZONE)
    remaining = int((moment - datetime.now(timezone.utc)).total_seconds())
    return {
        "expires_at": moment.astimezone(timezone.utc).isoformat(),
        "expires_at_local": moment.astimezone(local_zone).strftime("%Y-%m-%d %H:%M %Z"),
        "expires_in_seconds": remaining,
        "expired": remaining <= 0,
    }


def _catalog_methods(raw: object) -> list[str] | None:
    methods = _method_grants(raw)
    return sorted(methods) if methods is not None else None


def _catalog_method_scopes(raw: object) -> dict[str, list[str]] | None:
    requirements = _method_scope_requirements(raw)
    if not requirements:
        return None
    return {method: sorted(scopes) for method, scopes in sorted(requirements.items())}


def _vault_state(row: Any) -> tuple[str, bool]:
    if row.is_active is not True:
        return "revoked", True
    meta = row.meta if isinstance(row.meta, Mapping) else {}
    attempt = meta.get("refresh_attempt")
    if isinstance(attempt, Mapping) and attempt.get("state") == "unreadable":
        return "credential_unavailable", False
    if refresh_failure_blocks(meta.get("refresh_failed_at"), now=datetime.now(timezone.utc)):
        return "reauthorization_required", True
    expiry = row.expires_at
    if expiry is None:
        return "connected", False
    moment = expiry if expiry.tzinfo else expiry.replace(tzinfo=timezone.utc)
    if moment > datetime.now(timezone.utc):
        return "connected", False
    if not attempt and meta.get("refresh_available") is True:
        return "renewal_unverified", False
    return "reauthorization_required", True


def _state_label(state: str) -> str:
    return {
        "connected": "Подключено",
        "revoked": "Отключено",
        "renewal_available": "Требуется продление",  # compatibility with older clients
        "renewal_unverified": "Продление не проверено",
        "credential_unavailable": "Секрет недоступен — обратитесь к администратору",
        "reauthorization_required": "Требуется повторная авторизация",
    }.get(state, "Статус недоступен")


async def connection_catalog(*, tenant_id: int, actor_id: int, canonical_read: bool = False) -> dict[str, Any]:
    """Return bounded caller-owned and deployment VK connection metadata only."""
    try:
        await _fresh_context(tenant_id=tenant_id, actor_id=actor_id, canonical_read=canonical_read)
    except VKConnectionDenied:
        raise
    except Exception:
        raise _deny("vk_access_authority_unavailable") from None
    from app.core.config import settings
    from app.models.identity.user_credential import UserCredential
    from app.models.managers.user_credential_manager import user_credentials

    try:
        rows = await (
            user_credentials.filter(user_id=actor_id, platform="vk", kind="user_token")
            .order_by(UserCredential.id.desc())
            .limit(50)
            .values(
                UserCredential.id,
                UserCredential.is_active,
                UserCredential.expires_at,
                UserCredential.meta,
            )
            .rows()
        )
    except Exception:
        raise _deny("vk_access_connection_unavailable") from None
    connections: list[dict[str, Any]] = []
    for row in rows:
        meta = row.meta if isinstance(row.meta, Mapping) else {}
        state, reauth = _vault_state(row)
        account_id = _account_id(meta)
        label = f"Личный аккаунт VK ID {account_id}"
        if account_id is None:
            label = f"Личное подключение #{row.id}"
        connections.append(
            {
                "selection": {"mode": "user", "credential_id": row.id},
                "label": label,
                "mode": "user",
                "credential_id": row.id,
                "state": state,
                "state_label": _state_label(state),
                "scopes": sorted(_safe_scopes(meta.get("scope"))),
                "allowed_methods": _catalog_methods(meta.get("vk_method_grants")),
                "method_scopes": _catalog_method_scopes(meta.get("vk_method_scopes")),
                **_expiry_fields(row.expires_at),
                "account_id": account_id,
                "reauthorization_required": reauth,
            }
        )
    service_configured = bool(settings.VK_SERVICE_KEY)
    if service_configured:
        methods = _method_grants(settings.VK_SERVICE_METHOD_GRANTS)
        connections.insert(
            0,
            {
                "selection": {"mode": "api"},
                "label": "Сервисный доступ VK",
                "mode": "api",
                "credential_id": None,
                "state": "connected",
                "state_label": _state_label("connected"),
                "scopes": sorted(_safe_scopes(" ".join(settings.VK_SERVICE_GRANTED_SCOPES or []))),
                "allowed_methods": sorted(methods) if methods is not None else None,
                "method_scopes": _catalog_method_scopes(settings.VK_SERVICE_METHOD_SCOPES),
                "expires_at": None,
                "expires_at_local": None,
                "expires_in_seconds": None,
                "expired": False,
                "account_id": None,
                "reauthorization_required": False,
            },
        )
    return {
        "connections": connections,
        "method_modes": {method: sorted(modes) for method, modes in METHOD_MODES.items()},
    }
