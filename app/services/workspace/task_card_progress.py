"""Truthful card infographic for one measured phase of a current task run."""


def counted_phase_progress(receipt):
    """Do not combine differently sized phases or infer completion from task state."""
    if not isinstance(receipt, dict) or receipt.get("status") != "running":
        return None
    phases = receipt.get("phases")
    if not isinstance(phases, list):
        return None
    for phase in phases:
        if not isinstance(phase, dict) or phase.get("state") != "running":
            continue
        processed, total, percent = phase.get("processed"), phase.get("total"), phase.get("percent")
        if (
            type(processed) is not int
            or type(total) is not int
            # The canonical producer marks unmeasured and dry-run phases with None.
            or type(percent) is not int
            or not 0 <= percent <= 100
            or not 0 <= processed <= total <= 1_000_000_000
            or total == 0
        ):
            continue
        label = phase.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        return {
            "label": "Ход запуска · " + label,
            "state": "running",
            "processed": processed,
            "total": total,
            # Calculate from the actual counts, not the producer's rounding policy.
            "percent": processed * 100 // total,
        }
    return None
