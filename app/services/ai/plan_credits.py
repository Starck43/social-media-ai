"""Managed-plan accounting. One counter unit is one thousandth of an AI credit."""

from types import MappingProxyType

CREDIT_SCALE = 1_000
EFFORT_RATES = MappingProxyType(
    {"none": 1, "instant": 1, "minimal": 1, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}
)
_MAX_COUNTER = (1 << 63) - 1


def effort_rate(effort: str | None) -> int:
    if effort is None or effort == "":
        return 1
    if not isinstance(effort, str) or effort not in EFFORT_RATES:
        raise ValueError("Unknown reasoning effort")
    return EFFORT_RATES[effort]


def weighted_tokens(tokens: int, rate: int) -> int:
    """Use the admission snapshot, even if the model's current rate has changed."""
    if type(rate) is not int or rate < 1 or type(tokens) is not int or not 0 <= tokens <= _MAX_COUNTER // rate:
        raise ValueError("Invalid plan credit amount")
    return tokens * rate


def format_credits(milli: int) -> str:
    if type(milli) is not int or milli < 0:
        raise ValueError("Invalid plan credit balance")
    whole, fraction = divmod(milli, CREDIT_SCALE)
    label = f"{whole:,}".replace(",", "\u202f")
    return label + (f",{fraction:03d}".rstrip("0") if fraction else "")
