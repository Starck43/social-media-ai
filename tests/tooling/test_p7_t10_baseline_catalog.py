"""Synthetic contracts for the read-only P7-T10 reference verifier."""

from copy import deepcopy

import pytest

from scripts.migrations import p7_t10_catalog as catalog


def fake_fixture(
    monkeypatch, *, kind="legacy", marker=None, parked=False, tables=None, change_seal=None, **overrides
):
    calls = []
    target = {
        "name": "p7t10_legacy" if kind == "legacy" else "p7t10_initial",
        "socket_only": True,
        "cluster": "p7t10_contract",
        "read_only": True,
        "repeatable": True,
        "catalog_search_path": True,
        "server_version": 160002,
    }
    target.update(overrides)

    def rows(connection, sql):
        calls.append(sql)
        if sql == catalog._TARGET:
            return [target]
        if sql.startswith("SELECT version_num"):
            default = catalog.LEGACY_REVISION if kind == "legacy" else catalog.INITIAL_REVISION
            return [{"version_num": value} for value in ([default] if marker is None else marker)]
        if "to_regnamespace" in sql:
            return [{"parked": parked}]
        if sql == catalog._SECURITY["named_constraints"]:
            seals = [
                {
                    "relation": table,
                    "name": name,
                    "kind": "c",
                    "validated": True,
                    "check_expression": expression,
                    "definition": f"CHECK ({expression})",
                }
                for (table, name), expression in catalog._REQUIRED_SEALS.items()
            ]
            if change_seal is not None:
                seals[0].update(change_seal)
            return seals
        assert sql in catalog._SECURITY.values()
        return [{"synthetic": True}]

    def inspect(connection, schema):
        assert schema == "public"
        calls.append("semantic catalog")
        return {
            "tables": dict.fromkeys(catalog._REQUIRED if tables is None else tables, "r"),
            "constraints": {"tasks": [{"kind": "c", "expression": "CHECK (true)"}]},
            "indexes": {},
        }

    monkeypatch.setattr(catalog, "_rows", rows)
    monkeypatch.setattr(catalog, "_catalog", inspect)
    return calls


def test_matching_reference_ignores_the_two_distinct_expected_revision_markers(monkeypatch):
    fake_fixture(monkeypatch)
    legacy = catalog.capture_fixture(object(), "legacy")
    fake_fixture(monkeypatch, kind="initial")
    initial = catalog.capture_fixture(object(), "initial")
    assert catalog.differing_categories(legacy, initial) == ()
    assert catalog._SECURITY.keys() <= legacy.contract.keys()


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("name", "social_manager"),
        ("socket_only", False),
        ("cluster", "shared"),
        ("read_only", False),
        ("repeatable", False),
        ("catalog_search_path", False),
    ],
)
def test_target_refusal_precedes_revision_or_catalog_access(monkeypatch, field, bad):
    calls = fake_fixture(monkeypatch, **{field: bad})
    with pytest.raises(ValueError, match="named private socket-only"):
        catalog.capture_fixture(object(), "legacy")
    assert calls == [catalog._TARGET]


@pytest.mark.parametrize("marker", [[], ["0190"], ["0192"], ["0191", "0192"]])
def test_wrong_marker_refused_before_any_schema_comparison(monkeypatch, marker):
    calls = fake_fixture(monkeypatch, marker=marker)
    with pytest.raises(ValueError, match="exactly revision 0191"):
        catalog.capture_fixture(object(), "legacy")
    assert len(calls) == 2


def test_parked_or_intact_legacy_storage_is_not_a_reference(monkeypatch):
    calls = fake_fixture(monkeypatch, parked=True)
    with pytest.raises(ValueError, match="Parked schedule storage"):
        catalog.capture_fixture(object(), "legacy")
    assert len(calls) == 3
    calls = fake_fixture(monkeypatch, tables=catalog._REQUIRED | {"agent_task_sources"})
    with pytest.raises(ValueError, match="physically retired"):
        catalog.capture_fixture(object(), "legacy")
    assert calls[-1] == "semantic catalog"


@pytest.mark.parametrize(
    "category",
    [
        "constraints",
        "named_constraints",
        "row_policies",
        "relation_access",
        "routine_access",
        "extensions",
        "column_access",
    ],
)
def test_detects_drift_without_returning_catalog_values(monkeypatch, category):
    fake_fixture(monkeypatch)
    source = catalog.capture_fixture(object(), "legacy")
    changed = deepcopy(source.contract)
    changed[category] = "different"
    target = catalog.FixtureCatalog("initial", source.server_version, changed)
    assert catalog.differing_categories(source, target) == (category,)


@pytest.mark.parametrize(
    "change",
    [{"name": "renamed_equivalent_check"}, {"validated": False}, {"check_expression": "(agent_task_id IS NOT NULL)"}],
)
@pytest.mark.parametrize("kind", ["legacy", "initial"])
def test_named_retirement_seal_is_required_independently_of_semantic_parity(monkeypatch, kind, change):
    fake_fixture(monkeypatch, kind=kind, change_seal=change)
    with pytest.raises(ValueError, match="named T101 schedule retirement check"):
        catalog.capture_fixture(object(), kind)


def test_comparison_rejects_different_postgresql_versions():
    source = catalog.FixtureCatalog("legacy", 160002, {})
    target = catalog.FixtureCatalog("initial", 150014, {})
    with pytest.raises(ValueError, match="same exact PostgreSQL"):
        catalog.differing_categories(source, target)


def test_missing_category_is_drift_even_when_the_record_is_null():
    source = catalog.FixtureCatalog("legacy", 160002, {"relation_access": None})
    target = catalog.FixtureCatalog("initial", 160002, {})
    assert catalog.differing_categories(source, target) == ("relation_access",)


def _predicate(operator, values, *, restored=False, field="status"):
    suffix = "::text" if restored else ""
    literals = ", ".join(f"'{value}'::character varying{suffix}" for value in values)
    array_cast = "" if restored else "::text[]"
    return f"{field}::text {operator} (ARRAY[{literals}]{array_cast})"


@pytest.mark.parametrize(("relation", "name", "values"), [(t, n, v) for (t, n), v in catalog._CHECK_ALL.items()])
def test_reviewed_not_in_pair_keeps_constraint_identity_and_other_terms(relation, name, values):
    def state(expression, *, validated=True):
        contract = {"constraints": {relation: [{"expression": expression}]}, "indexes": {}}
        named = [
            {
                "kind": "c",
                "name": name,
                "relation": relation,
                "validated": validated,
                "definition": expression,
                "check_expression": expression,
            }
        ]
        catalog._canonicalize_expressions(contract, named)
        return contract, named

    before = f"CHECK ({_predicate('<> ALL', values, field='state')} OR attempts = 1)"
    restored = f"CHECK ({_predicate('<> ALL', values, restored=True, field='state')} OR attempts = 1)"
    assert state(before) == state(restored)
    assert state(before) != state(restored.replace("<> ALL", "= ALL"))
    assert state(before) != state(restored.replace("attempts = 1", "attempts = 2"))
    assert state(before) != state(restored, validated=False)


@pytest.mark.parametrize(("relation", "name", "values"), [(t, n, v) for (t, n), v in catalog._INDEX_ANY.items()])
def test_only_reviewed_partial_index_cast_is_equivalent(relation, name, values):
    def state(predicate, *, index_name=name):
        contract = {
            "constraints": {},
            "indexes": {relation: [{"name": index_name, "predicate": predicate, "valid": True}]},
        }
        catalog._canonicalize_expressions(contract, [])
        return contract

    source = _predicate("= ANY", values)
    target = _predicate("= ANY", values, restored=True)
    assert state(source) == state(target)
    assert state(source) != state(target.replace("status::text", 'status::text COLLATE "C"'))
    assert state(source) != state(target.replace("status::text", "state::text"))
    assert state(source) != state(target.replace("character varying", "character varying(24)"))
    assert state(source) != state(target.replace(values[0], "other"))
    assert state(source, index_name="unknown") != state(target, index_name="unknown")
