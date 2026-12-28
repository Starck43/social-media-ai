"""Exact plan units at the UI and admission boundary."""

import pytest

from app.services.ai.chat_reasoning import EFFORT_LABELS
from app.services.ai.plan_credits import EFFORT_RATES, effort_rate, format_credits, weighted_tokens


def test_all_efforts_have_explicit_rates():
    assert EFFORT_RATES.keys() == EFFORT_LABELS.keys()
    assert [effort_rate(level) for level in (None, "", "none", "instant", "minimal", "low")] == [1] * 6
    assert [effort_rate(level) for level in ("medium", "high", "xhigh", "max")] == [2, 3, 4, 5]
    with pytest.raises(ValueError):
        effort_rate("custom")


def test_small_calls_and_display_do_not_round_away_usage():
    assert format_credits(0) == "0"
    assert format_credits(weighted_tokens(1, effort_rate("high"))) == "0,003"
    assert format_credits(10_000_100) == "10\u202f000,1"
    assert format_credits(1_000_000) == "1\u202f000"
    assert format_credits(2**63 - 1) == "9\u202f223\u202f372\u202f036\u202f854\u202f775,807"


@pytest.mark.parametrize("tokens,rate", [(True, 1), (1, True), (-1, 1), (1, 0), (2**62, 2), (1.5, 2)])
def test_invalid_or_overflowing_amount_is_refused(tokens, rate):
    with pytest.raises(ValueError):
        weighted_tokens(tokens, rate)
