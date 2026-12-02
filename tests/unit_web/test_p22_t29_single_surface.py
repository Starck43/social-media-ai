"""P22-T29: one web address scheme, no legacy prefixes left in the tree."""

from __future__ import annotations

import pathlib

__source_only__ = True

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCANNED = ("app/web", "app/static/js", "app/static/css")
ALLOWED = ("/app/static", "legacy_app_prefix", "/app/*")


def _hits(needle: str) -> list[str]:
    found = []
    for folder in SCANNED:
        for path in (ROOT / folder).rglob("*"):
            if path.suffix not in {".py", ".html", ".js", ".css"} or not path.is_file():
                continue
            text = path.read_text(errors="ignore")
            for number, line in enumerate(text.splitlines(), start=1):
                if needle in line and not any(allowed in line for allowed in ALLOWED):
                    found.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()[:120]}")
    return found


def test_no_legacy_app_prefix_in_the_web_surface():
    assert _hits("/app/") == []


def test_no_task_hub_paths_left():
    assert _hits("/task-hub") == []


def test_task_creation_has_one_template_action():
    hits = _hits("'/web/tasks/new'")
    assert hits, "the canonical creation form must post to /web/tasks/new"
