"""No-HTTP effort propagation and denial at the actual client/seam boundary."""

from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.ai.atomic_admission import MAX_BIGINT, AtomicLLMAdmissionService, _attempt_limits
from app.services.ai.dispatch_seam import DispatchContext, DispatchDenial, DispatchRequest
from app.services.ai.llm_client import _seam_dispatch_attempt
from app.services.ai.plan_credits import weighted_tokens

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,scenario,rate",
    [
        ({}, None, 1),
        ({"reasoning_effort": "high"}, None, 3),
        ({"reasoning": {"effort": "xhigh"}}, None, 4),
        ({}, "medium", 2),
        ({}, "high", 3),
    ],
)
async def test_client_attempt_carries_effective_effort_without_inventing_provider_parameters(
    monkeypatch, payload, scenario, rate
):
    monkeypatch.setattr(settings, "LLM_DISPATCH_SEAM_ENABLED", False)
    model = SimpleNamespace(context_window_tokens=100, max_output_tokens=10)
    sent = dict(payload, max_tokens=8)
    attempt = await _seam_dispatch_attempt(
        SimpleNamespace(model=model), purpose="agent_chat", stage="chat", payload=sent, scenario_effort=scenario
    )
    assert not attempt.reserved
    assert sent == dict(payload, max_tokens=8)
    assert _attempt_limits(attempt.request, DispatchContext()) == (100, rate, 100 * rate)


@pytest.mark.asyncio
async def test_invalid_or_overflowing_attempt_is_refused_before_storage():
    service = AtomicLLMAdmissionService()
    context = DispatchContext(
        tenant_id=1,
        plan_holder_user_id=1,
        workspace_plan=SimpleNamespace(
            policy=SimpleNamespace(token_policy=SimpleNamespace(unit="token", token_limit=99))
        ),
    )
    for size, effort, code in [
        (32, "future", "allowance_unavailable"),
        (MAX_BIGINT, "medium", "allowance_unavailable"),
        (50, "medium", "token_allowance_exhausted"),
    ]:
        model = SimpleNamespace(context_window_tokens=size, max_output_tokens=1)
        request = DispatchRequest(model=model, purpose="chat", stage="chat", reasoning_effort=effort)
        with pytest.raises(DispatchDenial, match=code):
            await service.check_allowance(request, context)
    with pytest.raises(ValueError):
        weighted_tokens(MAX_BIGINT // 5 + 1, 5)
