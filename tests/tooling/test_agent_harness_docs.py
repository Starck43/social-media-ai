"""Offline guard for agent harness documentation, lazy-discovery routers, and post-T101 readiness.

Stdlib only: imports no application modules, settings, or database drivers.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


def _gfm_heading_slugs(path: Path) -> set[str]:
    slugs: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("#"):
            continue
        heading = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line.lstrip("# ").strip())
        slug = re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
        slugs.add(slug)
    return slugs


def test_unrelated_external_skills_are_not_checked_in() -> None:
    assert not (ROOT / ".agents/skills/build-in-zo").exists()
    assert not (ROOT / "skills-lock.json").exists()


def test_lazy_discovery_routers_and_anchors_resolve() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    docs_index = (ROOT / "docs/DOCS_INDEX.md").read_text(encoding="utf-8")
    collab = (ROOT / "docs/process/COLLABORATION.md").read_text(encoding="utf-8")

    assert "docs/process/COLLABORATION.md#quick-router" in agents
    assert "docs/product/TASK_AUTOMATION.md#target-storage" in agents
    assert "docs/product/UI_STYLE_GUIDE.md#quick-router" in agents

    assert "## Quick Router" in collab
    for required_index_ref in (
        "product/TASK_AUTOMATION.md#target-storage",
        "archive/p22-t101-storage.md#post-t101-documentation-retirement",
        "product/UI_STYLE_GUIDE.md#quick-router",
        "process/COLLABORATION.md#quick-router",
        "process/ENGINEERING.md",
        "agent/AGENT_TASKS_QUEUE.md",
        "platform/LLM_DISPATCH_CONTRACT.md",
        "platform/CREDENTIAL_BOUNDARY.md",
        "connectors/CONNECTOR_CONFIGURATION.md",
    ):
        assert required_index_ref in docs_index, f"Missing from DOCS_INDEX.md: {required_index_ref}"

    for doc in (
        ROOT / "AGENTS.md",
        ROOT / "docs/DOCS_INDEX.md",
        ROOT / "docs/process/COLLABORATION.md",
        ROOT / "docs/product/UI_STYLE_GUIDE.md",
        ROOT / "docs/product/TASK_AUTOMATION.md",
    ):
        text_no_code = re.sub(r"```.*?```", "", doc.read_text(encoding="utf-8"), flags=re.S)
        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text_no_code):
            url = urlsplit(target.strip())
            if url.scheme:
                continue
            dest = doc if target.startswith("#") else (doc.parent / unquote(url.path)).resolve()
            assert dest.exists(), (doc.relative_to(ROOT), target)
            if url.fragment and dest.is_file() and dest.suffix == ".md":
                assert unquote(url.fragment) in _gfm_heading_slugs(dest), (doc.relative_to(ROOT), target)


def test_active_docs_describe_only_current_task_storage() -> None:
    retired = re.compile(r"\b(?:agent_tasks|agent_task_sources)\b", re.IGNORECASE)
    for section in ("agent", "business", "connectors", "platform", "product"):
        for doc in (ROOT / "docs" / section).rglob("*.md"):
            match = retired.search(doc.read_text(encoding="utf-8"))
            assert not match, (doc.relative_to(ROOT), match.group())
