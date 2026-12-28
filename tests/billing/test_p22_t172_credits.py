"""Delegated, weighted admissions and late evidence on a disposable PostgreSQL cluster."""

import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import (
    LLMBudgetDay,
    LLMDispatchReservationState,
    LLMTokenAllowanceCycle,
    LLMTokenAllowanceReservation,
)
from app.services.ai.atomic_admission import PERSONAL_TOKEN_POOL, TOKEN_ALLOWANCE_POOL
from app.services.ai.cache_pricing import normalize_cache_usage
from app.services.ai.dispatch_seam import DispatchAdmission, DispatchDenial
from app.services.ai.settlement import LLMSettlementService
from tests.billing.test_p22_t164_owner_charges import accounts, launch, reserve
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _delegated(monkeypatch, *, personal=False, token_limit=192):
    require_isolated_schema()
    if os.getenv("P22_T164_DISPOSABLE") != "1":
        pytest.skip("Immutable ledger requires disposable PostgreSQL")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", personal)
    methods = ["wall.get", "groups.getById", "users.get", "newsfeed.search"]
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic")
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})
    case = (await accounts(personal, token_limit=token_limit))[0]
    await launch(case, False)
    return case


async def _balance(session, admission):
    reservation = await session.scalar(
        select(LLMTokenAllowanceReservation).filter_by(dispatch_id=admission.dispatch_id)
    )
    state = await session.scalar(select(LLMDispatchReservationState).filter_by(dispatch_id=admission.dispatch_id))
    cycle = await session.get(LLMTokenAllowanceCycle, reservation.cycle_id)
    return reservation, state, cycle


async def test_concurrent_weighted_hold_moves_once_on_late_evidence_across_rollover(monkeypatch):
    case = await _delegated(monkeypatch)
    results = await asyncio.gather(*(reserve(case, effort="high") for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(item, DispatchAdmission) for item in results) == 1, results
    (admitted,) = [item for item in results if isinstance(item, DispatchAdmission)]
    (denied,) = [item for item in results if isinstance(item, DispatchDenial)]
    assert denied.code == "token_allowance_exhausted"
    service = LLMSettlementService()
    with tenant_scope(case.tenant.id):
        await service.settle(admitted, outcome="unknown")
        async with async_session_maker() as db, db.begin():
            reservation, state, cycle = await _balance(db, admitted)
            assert (reservation.actor_user_id, reservation.plan_holder_user_id) == (case.maria.id, case.owner.id)
            assert (reservation.reserved_tokens, reservation.credit_rate) == (64, 3)
            assert state.actual_tokens is None
            assert (cycle.reserved_tokens, cycle.consumed_tokens) == (192, 0)
            assert cycle.cycle_ends_at - cycle.cycle_started_at == timedelta(days=30)
            day = await db.scalar(select(LLMBudgetDay).filter_by(tenant_id=case.tenant.id))
            assert day.reserved_usd == Decimal("0.0128")
            cycle.cycle_started_at -= timedelta(days=31)
            cycle.cycle_ends_at -= timedelta(days=31)

        next_attempt = await reserve(case, effort="medium")
        # A stale caller cannot replace the immutable multiplier in the database.
        stale = replace(admitted, request=replace(admitted.request, reasoning_effort="low"))
        evidence = {
            "accounting_usage": {"prompt_tokens": 11, "completion_tokens": 1, "total_tokens": 12},
            "accounting_cache_usage": normalize_cache_usage(
                {"usage": {"prompt_tokens_details": {"cached_tokens": 5}}}, "openai"
            ),
            "accounting_cost_reported": True,
            "accounting_cost_usd": "0.001",
        }
        await asyncio.gather(*(service.settle(stale, outcome="succeeded", evidence=evidence) for _ in range(2)))
        async with async_session_maker() as db:
            _, state, old = await _balance(db, admitted)
            _, _, current = await _balance(db, next_attempt)
            assert (state.actual_tokens, state.actual_usd) == (12, Decimal("0.001"))
            assert old.id != current.id
            assert (old.reserved_tokens, old.consumed_tokens) == (0, 36)
            assert (current.reserved_tokens, current.consumed_tokens) == (128, 0)
        await service.settle(next_attempt, outcome="not_dispatched")
        async with async_session_maker() as db:
            _, state, current = await _balance(db, next_attempt)
            assert (current.reserved_tokens, current.consumed_tokens, state.actual_tokens) == (0, 0, 0)
            day = await db.scalar(select(LLMBudgetDay).filter_by(tenant_id=case.tenant.id))
            assert (day.reserved_usd, day.settled_usd) == (0, Decimal("0.001"))


async def test_personal_provider_uses_own_ledger_even_with_zero_managed_allowance(monkeypatch):
    case = await _delegated(monkeypatch, personal=True, token_limit=0)
    admitted = await reserve(case, effort="max")
    with tenant_scope(case.tenant.id):
        await LLMSettlementService().settle(
            admitted,
            outcome="succeeded",
            evidence={
                "accounting_usage": {"prompt_tokens": 7, "completion_tokens": 1},
                "accounting_cost_reported": True,
                "accounting_cost_usd": "0.001",
            },
        )
        async with async_session_maker() as db:
            reservation, state, cycle = await _balance(db, admitted)
            assert reservation.credit_rate == 1
            assert (state.actual_tokens, state.actual_usd) == (8, Decimal("0.001"))
            assert (cycle.allowance_pool, cycle.consumed_tokens, cycle.token_limit) == (PERSONAL_TOKEN_POOL, 8, None)
            assert not await db.scalar(
                select(LLMTokenAllowanceCycle.id).filter_by(
                    plan_holder_user_id=case.owner.id, allowance_pool=TOKEN_ALLOWANCE_POOL
                )
            )
