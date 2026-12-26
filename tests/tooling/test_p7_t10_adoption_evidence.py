"""Mock-only tests for the non-mutating P7-T10 adoption evidence helper."""

from dataclasses import replace

import pytest

from scripts.migrations import p7_t10_adoption_evidence as evidence
from scripts.migrations.p7_t10_catalog import INITIAL_REVISION, LEGACY_REVISION, FixtureCatalog


def fake_fixture(monkeypatch, *, revision=LEGACY_REVISION, alone=True, row_security_off=True, n=2, **overrides):
    calls = []
    target = {
        "name": "p7t10_legacy",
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
        if sql == evidence._TARGET:
            return [target]
        if sql == evidence._CLEAR_STATS:
            return [{}]
        if sql == evidence._GUARD_SQL:
            return [{"alone": alone, "row_security_off": row_security_off}]
        if sql == evidence._REVISION_SQL:
            return [{"version_num": revision}]
        if sql == evidence._RELATIONS_SQL:
            return [
                {"name": "alembic_version", "kind": "r"},
                {"name": "task_notes", "kind": "r"},
                {"name": "tasks_id_seq", "kind": "S"},
            ]
        if 'FROM public."tasks_id_seq"' in sql:
            return [{"last_value": 4, "is_called": True}]
        assert 'FROM ONLY public."task_notes"' in sql
        assert "string_agg" in sql
        return [{"n": n, "digest": "synthetic"}]

    monkeypatch.setattr(evidence, "_rows", rows)
    return calls


def test_positive_mock_preflight_uses_exact_pair_and_read_only_evidence(monkeypatch):
    calls = fake_fixture(monkeypatch)
    kinds = []

    def catalog(connection, kind):
        kinds.append(kind)
        return FixtureCatalog(kind, 160002, {"synthetic": True})

    monkeypatch.setattr(evidence, "capture_fixture", catalog)
    state = evidence.preflight_fixture_adoption(object(), object())
    assert kinds == ["legacy", "initial"]
    assert state.tables == (("task_notes", 2, "synthetic"),)
    assert state.sequences == (("tasks_id_seq", 4, True),)
    assert all(sql.strip().startswith("SELECT") for sql in calls)
    assert calls[-1] == evidence._GUARD_SQL


def test_catalog_drift_does_not_capture_table_evidence(monkeypatch):
    calls = fake_fixture(monkeypatch)
    monkeypatch.setattr(
        evidence,
        "capture_fixture",
        lambda connection, kind: FixtureCatalog(kind, 160002, {"row_policies": kind}),
    )
    with pytest.raises(ValueError, match="catalog differs: row_policies"):
        evidence.preflight_fixture_adoption(object(), object())
    assert calls == [evidence._TARGET, evidence._CLEAR_STATS, evidence._GUARD_SQL]


@pytest.mark.parametrize("change", [{"name": "social_manager"}, {"socket_only": False}, {"read_only": False}])
def test_wrong_target_refused_before_reading_rows(monkeypatch, change):
    calls = fake_fixture(monkeypatch, **change)
    with pytest.raises(ValueError, match="private socket-only"):
        evidence.capture_retained_state(object(), revision=LEGACY_REVISION)
    assert calls == [evidence._TARGET]


@pytest.mark.parametrize("change", [{"alone": False}, {"row_security_off": False}])
def test_fixture_must_have_no_other_clients_and_no_silent_rls_filter(monkeypatch, change):
    calls = fake_fixture(monkeypatch, **change)
    with pytest.raises(ValueError, match="offline fixture"):
        evidence.capture_retained_state(object(), revision=LEGACY_REVISION)
    assert calls == [evidence._TARGET, evidence._CLEAR_STATS, evidence._GUARD_SQL]


def test_0190_cannot_produce_adoption_evidence(monkeypatch):
    calls = fake_fixture(monkeypatch, revision="0190")
    with pytest.raises(ValueError, match="revision does not match"):
        evidence.capture_retained_state(object(), revision=LEGACY_REVISION)
    assert calls[-1] == evidence._REVISION_SQL


def test_oversized_fixture_refused(monkeypatch):
    fake_fixture(monkeypatch, n=evidence._MAX_FIXTURE_ROWS + 1)
    with pytest.raises(ValueError, match="bounded synthetic fixture"):
        evidence.capture_retained_state(object(), revision=LEGACY_REVISION)


def test_records_sequence_and_row_changes_independently(monkeypatch):
    fake_fixture(monkeypatch)
    before = evidence.capture_retained_state(object(), revision=LEGACY_REVISION)
    fake_fixture(monkeypatch, revision=INITIAL_REVISION)
    after = evidence.capture_retained_state(object(), revision=INITIAL_REVISION)
    assert evidence.changed_sections(before, after) == ()
    assert evidence.changed_sections(before, replace(after, tables=())) == ("tables",)
    assert evidence.changed_sections(before, replace(after, sequences=())) == ("sequences",)
    assert "synthetic" not in repr(before)
    with pytest.raises(ValueError, match="same fixture"):
        evidence.changed_sections(before, replace(after, cluster="different"))
