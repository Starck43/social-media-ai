"""Stale schedule references cannot authorize payer operations after contraction."""

import pytest

from app.core.tenant_context import tenant_scope
from app.models.managers.personal_billing_manager import PersonalBillingError, refuse_retired_payer_schedule

__source_only__ = True


@pytest.mark.parametrize(
    ("selected", "requested", "task", "explicit", "bypass", "reason"),
    [
        (3, 3, 42, False, False, "retired_schedule_reference"),
        (3, 3, 42, True, False, "retired_schedule_reference"),
        (None, 3, 42, True, False, "retired_schedule_reference"),
        (None, 3, 42, False, False, "Workspace task scope is required"),
        (4, 3, 42, True, False, "Workspace task scope is required"),
        (3, 3, 42, True, True, "Workspace task scope is required"),
        (3, 3, True, True, False, "Workspace task scope is required"),
        (3, 3, 2**31, True, False, "Workspace task scope is required"),
        (None, True, 42, True, False, "Workspace task scope is required"),
    ],
)
def test_scope_shape_remains_distinct_from_retired_reference(selected, requested, task, explicit, bypass, reason):
    with tenant_scope(selected, bypass=bypass), pytest.raises(PersonalBillingError, match=f"^{reason}$"):
        refuse_retired_payer_schedule(requested, task, explicit_worker=explicit)
