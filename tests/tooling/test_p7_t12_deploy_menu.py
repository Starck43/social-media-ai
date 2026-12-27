"""Exercise prompts and command routing without touching Docker or a database."""

import json
from types import SimpleNamespace

import pytest

from scripts.ops import deploy_menu as menu


@pytest.fixture
def operator(monkeypatch):
    calls = []
    monkeypatch.setattr(menu.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def start(*answers, code=0, status="HISTORICAL_0191", schema="public"):
        replies = iter(answers)
        monkeypatch.setattr("builtins.input", lambda _: next(replies))

        def run(*args, **kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=code, stdout=json.dumps(dict(status=status, schema=schema)))

        monkeypatch.setattr(menu, "run", run)
        return menu.main(), calls

    return start


@pytest.mark.parametrize("choice", ["", "0", "x"])
def test_exit_without_commands(operator, choice):
    assert not operator(choice)[1]


@pytest.mark.parametrize("code,status", [(2, "HOLD_UNKNOWN_REVISION"), (1, "PROBE_FAILED"), (0, "REHEARSE_0191")])
def test_probe_never_chains_to_install_or_apply(operator, code, status):
    result, calls = operator("1", "partner", "example", "", "", "", code=code, status=status)
    assert result == code
    assert calls == [("preflight_db_upgrade", "--service=partner", "--database=example", "--schema=public")]


def test_nonpublic_is_not_an_upgrade_target(operator):
    assert operator("1", "partner", "example", "other", "", "", status="REHEARSE_0191", schema="other")[0] == 2


@pytest.mark.parametrize("choice,flag", [("2", "--rehearse"), ("3", "--interactive-apply")])
def test_existing_requires_confirmation(operator, choice, flag):
    assert operator(choice, "") == (0, [])
    assert operator(choice, "ДА") == (0, [("upgrade_existing", flag)])


@pytest.mark.parametrize("choice,confirmation", [("4", "СОЗДАТЬ"), ("5", "ПРОДОЛЖИТЬ")])
def test_plan_precedes_install(operator, choice, confirmation):
    code, calls = operator(choice, "https://test.example", "19090", "да", confirmation)
    base = ("install_test_vps", "--public-url=https://test.example", "--port=19090", "--rootless")
    assert code == 0
    assert calls == [(*base, "--dry-run"), (*base, "--resume") if choice == "5" else base]


@pytest.mark.parametrize("code", [0, 2])
def test_no_install_by_default_or_after_failure(operator, code):
    result, calls = operator("4", "https://test.example", "", "", "", code=code)
    assert result == code and len(calls) == 1 and calls[0][-1] == "--dry-run"
