"""Behavior of the dry-run column in the registered read-only schedule list."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize(("dry_run", "display"), [(True, "Да"), (False, "Нет")])
async def test_registered_schedule_list_formats_dry_run(dry_run, display):
    from app.admin.setup import setup_admin

    admin = setup_admin(FastAPI())
    (view,) = (item for item in admin._views if getattr(item, "identity", None) == "agent-task")
    assert "dry_run" in view._list_prop_names
    assert view._column_labels["dry_run"] == "Тестовый прогон (dry-run)"

    row = SimpleNamespace(dry_run=dry_run)
    raw, formatted = await view.get_list_value(row, "dry_run")
    assert raw is dry_run
    assert formatted == display


def test_registration_does_not_bind_or_inspect_the_old_mapper(monkeypatch):
    from sqladmin import models

    from app.admin.authorization import AdminAuthorizationBackend
    from app.admin.setup import setup_admin
    from tests.shared.maintenance_storage import observed_schedule_imports

    inspect = models.inspect

    def reject_schedule(model, *args, **kwargs):
        assert getattr(model, "__tablename__", None) != "agent_tasks"
        return inspect(model, *args, **kwargs)

    monkeypatch.setattr(models, "inspect", reject_schedule)
    with observed_schedule_imports(managers=True) as imports:
        admin = setup_admin(FastAPI())
        backend = AdminAuthorizationBackend()
        backend.setup(admin)
        permissions, actions = backend._catalog(SimpleNamespace())
    assert imports == []
    (view,) = (item for item in admin._views if item.identity == "agent-task")
    assert view.model is None
    assert permissions[view.identity] == "agenttask"
    assert actions[view.identity] == view.action_permissions
    assert not view.can_create and not view.can_edit and not view.can_delete
