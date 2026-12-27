"""Offline tests for the P7-T10 read-only local diagnostic; no psql server."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts.ops import preflight_db_upgrade as preflight

KNOWN = {"baseline_0118", "0176", "0188", "0189", "0190", "0191"}
LEGACY = {"sources": True, "agent_tasks": True, "agent_task_sources": True, "tasks": True}
RENAMED_LEGACY = (LEGACY | {"social_sources": True}) | {"sources": False}
RETIRED = {"social_sources": True, "tasks": True}
WITH_NOTES = RETIRED | {"task_notes": True}
ARGS = ["--service", "partner-test", "--database", "example", "--schema", "public"]


def fixture(revision="0191", *, tables=None, **updates):
    return {
        "target_matches": True,
        "pg_major": 16,
        "schema_exists": True,
        "marker_present": True,
        "marker_readable": True,
        "marker_rows": [revision],
        "other_marker_schema_count": 0,
        "tables": WITH_NOTES if tables is None else tables,
        "parked_storage": False,
        "contracted_fences": True,
        "legacy_rows": None,
        "active_legacy_rows": None,
        "legacy_links": None,
    } | updates


def route(result):
    return preflight.classify(result, schema="public", deployed_ref=None, known=KNOWN)


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (fixture(), "HISTORICAL_0191"),
        (fixture("0190"), "REHEARSE_0191"),
        (fixture("0189", tables=RETIRED), "REHEARSE_0190_0191"),
        (fixture("0188", tables=RETIRED), "HOLD_MIXED_CONTRACT"),
        (fixture(preflight.release_chain()[-1]), "INITIAL_PROFILE_ONLY"),
        (fixture(preflight.release_chain()[-1], pg_major=15), "INITIAL_PROFILE_ONLY"),
        (fixture("baseline_0191", pg_major=14), "HOLD_INITIAL_CONTRACT"),
        (fixture("0176", tables=LEGACY), "REHEARSE_TO_0188"),
        (fixture("0117", tables=LEGACY), "HOLD_PRE_Q14"),
        (fixture("0118", tables=LEGACY), "HOLD_PRE_Q14"),
        (fixture("unexpected_private_marker"), "HOLD_UNKNOWN_REVISION"),
        (fixture("0191", tables=RENAMED_LEGACY), "HOLD_LATE_UNCONTRACTED"),
        (fixture("0192", tables=RENAMED_LEGACY), "HOLD_LATE_UNCONTRACTED"),
        (fixture("0191", contracted_fences=False), "HOLD_LATE_UNCONTRACTED"),
        (fixture("0191", tables=RETIRED), "HOLD_MIXED_CONTRACT"),
        (fixture("0189", tables=RETIRED, parked_storage=True), "HOLD_MIXED_CONTRACT"),
        (fixture(pg_major=17), "HOLD_PG_MAJOR"),
        (fixture(marker_rows=["0189", "0191"]), "HOLD_MARKER_CARDINALITY"),
        (fixture(marker_rows=[]), "HOLD_MARKER_CARDINALITY"),
        (fixture(marker_present=False), "HOLD_MARKER_MISSING"),
        (fixture(marker_present=False, other_marker_schema_count=1), "HOLD_FOREIGN_MARKER"),
        (fixture(marker_readable=False), "HOLD_MARKER_UNSAFE"),
        (fixture(schema_exists=False), "HOLD_SCHEMA_MISSING"),
        ({"target_matches": False}, "HOLD_TARGET_MISMATCH"),
    ],
)
def test_exact_route(result, status):
    report = route(result)
    assert report["status"] == status
    assert report["hold"] is status.startswith("HOLD_")
    assert report["read_only"] is True


@pytest.mark.parametrize(
    ("rows", "active", "links", "status"),
    [
        (0, 0, False, "REHEARSE_T101_RETIREMENT"),
        (20, 0, False, "REHEARSE_T101_RETIREMENT"),
        (1, 0, False, "HOLD_UNREVIEWED_MAPPING"),
        (21, 0, False, "HOLD_UNREVIEWED_MAPPING"),
        (20, 1, False, "HOLD_UNREVIEWED_MAPPING"),
        (20, 0, True, "HOLD_UNREVIEWED_MAPPING"),
        (None, None, None, "HOLD_MAPPING_UNOBSERVED"),
    ],
)
def test_mapping_signals_do_not_equate_count_with_safe_retirement(rows, active, links, status):
    observed = fixture(
        "0188", tables=LEGACY, legacy_rows=rows, active_legacy_rows=active, legacy_links=links, contracted_fences=False
    )
    report = route(observed)
    assert report["status"] == status
    if status == "REHEARSE_T101_RETIREMENT":
        assert "unverified" in report["note"]


def test_no_unknown_marker_is_disclosed_and_other_schema_is_not_selected():
    report = route(fixture("unexpected_private_marker", other_marker_schema_count=1))
    assert report["revision"] is None
    assert "unexpected_private_marker" not in json.dumps(report)
    assert route(fixture(other_marker_schema_count=1))["status"] == "HISTORICAL_0191"


def test_special_probe_json_does_not_echo_payload():
    with pytest.raises(preflight.DiagnosticError, match="unrecognized_probe_result"):
        route(fixture(marker_rows=[{}, "irrelevant"]))


def make_service(tmp_path, host="/private/socket", extra="", dbname="example"):
    target = tmp_path / "pg_service.conf"
    target.write_text(
        f"[partner-test]\nhost={host}\nport=5432\ndbname={dbname}\nuser=reader\n{extra}", encoding="utf-8"
    )
    return target


@pytest.mark.parametrize(
    ("host", "extra", "dbname"),
    [
        ("/private/socket", "hostaddr=127.0.0.1\n", "example"),
        ("/private/socket", "service=other\n", "example"),
        ("/private/socket", "password=secret\n", "example"),
        ("/private/socket", "", "different"),
        ("test.internal,other.internal", "sslmode=verify-full\n", "example"),
        ("test.internal", "sslmode=require\n", "example"),
        ("test.internal", "sslmode=verify-ca\n", "example"),
        ("test.internal", "", "example"),
    ],
)
def test_refuses_implicit_redirected_or_unverified_transport(tmp_path, host, extra, dbname):
    path = make_service(tmp_path, host, extra, dbname)
    with pytest.raises(preflight.DiagnosticError) as exc:
        preflight._service_config("partner-test", path, "example")
    assert "secret" not in str(exc.value)


def test_target_settings_remove_shell_overrides(monkeypatch, tmp_path):
    path = make_service(tmp_path, "test.internal", "sslmode=verify-full\npassfile=/private/.pgpass\n")
    for key in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGDATABASE", "PGSERVICEFILE", "PGPASSWORD", "PGOPTIONS"):
        monkeypatch.setenv(key, "not-the-target")
    entry = preflight._service_config("partner-test", path, "example")
    env = preflight._psql_environment(entry)
    assert env["PGHOST"] == "test.internal"
    assert env["PGSSLMODE"] == "verify-full"
    assert env["PGGSSENCMODE"] == "disable"
    assert env["PGPASSFILE"] == "/private/.pgpass"
    assert all(
        env.get(key) != "not-the-target"
        for key in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGDATABASE", "PGSERVICEFILE", "PGPASSWORD", "PGOPTIONS")
    )


def test_subprocess_uses_read_only_metadata_query_and_masks_stderr(monkeypatch):
    def run(cmd, **kwargs):
        assert {"-X", "-w", "-qAt", "--set=ON_ERROR_STOP=1"} <= set(cmd)
        assert cmd[cmd.index("--dbname") + 1] == "example"
        assert "target_schema=public" in cmd and "expected_database=example" in cmd
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["timeout"] == 12
        sql = kwargs["input"]
        assert "REPEATABLE READ READ ONLY" in sql
        assert "statement_timeout" in sql and "lock_timeout" in sql and "ROLLBACK" in sql
        assert "ALTER TABLE" not in sql and "UPDATE " not in sql and "INSERT INTO" not in sql
        return SimpleNamespace(returncode=0, stdout=json.dumps(fixture()))

    monkeypatch.setattr(preflight.subprocess, "run", run)
    entry = {"host": "/private/socket", "port": "5432", "user": "reader"}
    assert preflight._inspect(entry, "example", "public")["pg_major"] == 16


def test_subprocess_failure_ignores_raw_process_payload(monkeypatch):
    monkeypatch.setattr(
        preflight.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="private payload")
    )
    entry = {"host": "/private/socket", "port": "5432", "user": "reader"}
    with pytest.raises(preflight.DiagnosticError, match="^connection_or_probe_failed$"):
        preflight._inspect(entry, "example", "public")


def test_packaged_history_is_inspected_without_importing_app():
    assert KNOWN <= preflight._lineage()


@pytest.mark.parametrize(("update", "code"), [({}, 0), ({"marker_rows": ["unexpected_private_payload_7f9c"]}, 2)])
def test_cli_status_does_not_publish_service_or_user(monkeypatch, capsys, tmp_path, update, code):
    path = make_service(tmp_path)
    monkeypatch.setattr(preflight, "_lineage", lambda: KNOWN)
    monkeypatch.setattr(preflight, "_inspect", lambda *_: fixture(**update))
    assert preflight.main([*ARGS, "--service-file", str(path)]) == code
    output = capsys.readouterr().out
    assert "reader" not in output and "partner-test" not in output
    assert "unexpected_private_payload_7f9c" not in output
    report = json.loads(output)
    assert report["read_only"] is True
    assert report["revision"] == ("0191" if code == 0 else None)


def test_invalid_dsn_is_never_echoed(capsys):
    with pytest.raises(SystemExit) as exc:
        preflight.main(
            ["--service", "partner-test", "--database", "postgresql://secret@other/db", "--schema", "public"]
        )
    assert exc.value.code == 2
    assert "secret" not in capsys.readouterr().err


def test_numbering_restarts_after_initial_without_aliasing_old_markers(tmp_path, monkeypatch):
    (tmp_path / "root.py").write_text("revision='baseline_0191'\ndown_revision=None")
    (tmp_path / "one.py").write_text("revision='0001'\ndown_revision='baseline_0191'")
    (tmp_path / "two.py").write_text("revision='0002'\ndown_revision='0001'")
    chain = preflight.release_chain(tmp_path)
    assert chain == ["baseline_0191", "0001", "0002"]
    monkeypatch.setattr(preflight, "release_chain", lambda: chain)
    assert route(fixture("baseline_0191"))["status"] == "REHEARSE_RELEASE"
    assert route(fixture("0001"))["status"] == "REHEARSE_RELEASE"
    assert route(fixture("0002"))["status"] == "INITIAL_PROFILE_ONLY"
    assert route(fixture("0001", tables=LEGACY))["hold"]
    assert route(fixture("0003"))["hold"]


@pytest.mark.parametrize("parent", ["missing", "0002", "baseline_0191"])
def test_disconnected_cyclic_and_branched_releases_stop(tmp_path, parent):
    (tmp_path / "root.py").write_text("revision='baseline_0191'\ndown_revision=None")
    (tmp_path / "one.py").write_text("revision='0001'\ndown_revision='baseline_0191'")
    (tmp_path / "two.py").write_text(f"revision='0002'\ndown_revision={parent!r}")
    with pytest.raises(preflight.DiagnosticError):
        preflight.release_chain(tmp_path)
