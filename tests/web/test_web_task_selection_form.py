"""Check the current source form and template selection boundary.

Run with `.venv/bin/python -m pytest tests/web/test_web_task_selection_form.py -q --noconftest -o addopts=`.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app" / "web" / "templates" / "web"
WEB = ROOT / "app" / "web"


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _form_fields(path):
    """Имена Form-полей функции, включая `name: str = Form(...)` по позиции."""
    fields = set()
    for function in (n for n in ast.walk(_tree(path)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        args = function.args.args + function.args.kwonlyargs
        defaults = [None] * (len(function.args.args) - len(function.args.defaults)) + list(function.args.defaults)
        defaults += list(function.args.kw_defaults)
        for arg, default in zip(args, defaults):
            if isinstance(default, ast.Call) and ast.unparse(default.func).endswith("Form"):
                fields.add(arg.arg)
    return fields


def _text(path):
    return path.read_text(encoding="utf-8")


class TestSourcePagesLoseTheSetting:
    def test_source_endpoint_has_no_monitored_users_field(self):
        fields = _form_fields(WEB / "sources.py")
        assert "monitored_users" not in fields

    def test_source_module_does_not_mention_monitored_users(self):
        assert "monitored_users" not in _text(WEB / "sources.py")

    @pytest.mark.parametrize("name", ["sources.html", "source_detail.html", "_macros.html"])
    def test_source_templates_do_not_mention_monitored_users(self, name):
        assert "monitored_users" not in _text(TEMPLATES / name)
