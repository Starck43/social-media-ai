"""Check the metadata-only surface without opening a database or a provider."""

import ast
from pathlib import Path

from app.core.access_catalog import RESOURCES
from app.models import Base, UserCredential
from app.models.planner.execution_plan import VKSearchConsentDraft

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def test_vk_search_consent_has_no_generic_resource():
    table = VKSearchConsentDraft.__table__
    assert table in Base.metadata.tables.values()
    assert not any(resource.table_name == table.name for resource in RESOURCES)
    assert VKSearchConsentDraft.objects is None
    assert table.primary_key.columns.keys() == ["decision_id"]
    credential = UserCredential.__table__.c.vk_search_epoch
    assert credential.nullable
    assert credential.default is None


def test_credential_admin_neither_shows_nor_edits_vk_search_epoch():
    node = next(
        node
        for node in ast.parse((ROOT / "app/admin/view_modules/users.py").read_text()).body
        if isinstance(node, ast.ClassDef) and node.name == "UserCredentialAdmin"
    )
    assignments = {
        stmt.targets[0].id: stmt.value
        for stmt in node.body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
    }
    assert "vk_search_epoch" in ast.literal_eval(assignments["column_details_exclude_list"])
    assert "vk_search_epoch" in ast.literal_eval(assignments["form_excluded_columns"].right)
    assert "vk_search_epoch" not in ast.literal_eval(assignments["column_list"])
    assert "vk_search_epoch" not in ast.literal_eval(assignments["inline_columns"])
    assert assignments["column_export_list"].id == "column_list"


def test_private_decision_has_no_execution_consumer():
    for path in (
        "app/integrations/task_resources.py",
        "app/services/task_execution_plans.py",
        "app/services/task_run_admission.py",
        "app/services/task_run_worker.py",
        "app/services/task_run_results.py",
        "app/services/task_run_social.py",
    ):
        src = (ROOT / path).read_text()
        assert not any(key in src for key in ("VKSearchConsentDraft", "vk_search_consents", "vk_search_epoch")), path
