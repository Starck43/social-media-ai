"""Contract tests for the shared UI style system, reusable Jinja components, and lazy-discovery docs."""

from __future__ import annotations

import re
from pathlib import Path

from bs4 import BeautifulSoup
from jinja2 import Environment, StrictUndefined

from app.web.deps import templates

__source_only__ = True  # Template, CSS and documentation contracts; no database I/O.

ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / "app" / "static" / "css"
TEMPLATES_DIR = ROOT / "app" / "web" / "templates"


def _jinja_env() -> Environment:
    return templates.env.overlay(undefined=StrictUndefined)


def test_theme_css_defines_canonical_tokens_and_legacy_aliases() -> None:
    theme_css = (CSS_DIR / "theme.css").read_text(encoding="utf-8")
    for token in (
        "--ui-radius-card: .75rem;",
        "--ui-radius-control: .5rem;",
        "--ui-radius-badge: .375rem;",
        "--ui-control-height: 38px;",
        "--ui-control-height-touch: 44px;",
        "--cn-radius: var(--ui-radius-card);",
        "--cn-radius-sm: var(--ui-radius-control);",
    ):
        assert token in theme_css, f"Missing token in theme.css: {token}"


def test_base_html_loads_shared_css_layers_in_strict_order() -> None:
    base_html = (TEMPLATES_DIR / "web" / "base.html").read_text(encoding="utf-8")
    layers = [
        "static_v('css/theme.css')",
        "static_v('css/ui.css')",
        "static_v('css/ui-connectors.css')",
        "static_v('css/shell.css')",
    ]
    positions = [base_html.index(layer) for layer in layers]
    assert positions == sorted(positions), f"CSS layers out of order in base.html: {positions}"
    assert "sources-dialog.css" not in base_html


def test_connector_styles_live_only_in_ui_connectors_css() -> None:
    connectors_css = (CSS_DIR / "ui-connectors.css").read_text(encoding="utf-8")
    ui_css = (CSS_DIR / "ui.css").read_text(encoding="utf-8")
    sources_dialog_css = (CSS_DIR / "sources-dialog.css").read_text(encoding="utf-8")

    for selector in (
        ".empty-services-layout",
        ".source-services",
        ".source-connector",
        ".source-service-state",
        "dialog.source-connect-dialog",
        ".source-connect-progress",
        ".source-connect-success",
    ):
        assert selector in connectors_css, f"{selector} missing from ui-connectors.css"
        assert selector not in ui_css, f"{selector} duplicated in ui.css"
        assert selector not in sources_dialog_css, f"{selector} duplicated in sources-dialog.css"


def test_page_css_removes_rogue_overrides_and_legacy_radius_vars() -> None:
    task_list_css = (CSS_DIR / "task-list.css").read_text(encoding="utf-8")
    assert 'body[data-shell-section="tasks"] .ui-button' not in task_list_css

    for css_file in sorted(CSS_DIR.glob("*.css")):
        if css_file.name.startswith("admin-") or css_file.name in ("theme.css", "custom.css"):
            continue
        content = css_file.read_text(encoding="utf-8")
        assert "var(--cn-radius" not in content, f"Legacy --cn-radius reference left in {css_file.name}"
        assert "var(--app-radius" not in content, f"Legacy --app-radius reference left in {css_file.name}"


def test_shared_ui_component_macros_render_safely_under_strict_undefined() -> None:
    env = _jinja_env()
    tpl = env.from_string(
        """
        {% from "web/_ui_components.html" import status_chip, disclosure, section_banner %}
        {{ status_chip("Доступно", tone="success", data_attrs={"data-chip": "ok", "data-flag": true}) }}
        {% call disclosure("Дополнительные параметры", data_attrs={"data-empty-secondary-options": true}) %}
            <p>Содержимое секции</p>
        {% endcall %}
        {{ section_banner("Заголовок", "Подзаголовок", badge_label="Сохранённые записи", badge_tone="accent") }}
        """
    )
    html = tpl.render()
    dom = BeautifulSoup(html, "html.parser")

    chip = dom.select_one("span.ui-status-chip.ui-status-chip--success")
    assert chip is not None
    assert chip.get("data-chip") == "ok"
    assert chip.has_attr("data-flag")
    assert "Доступно" in chip.get_text()

    details = dom.select_one("details.ui-disclosure[data-empty-secondary-options]")
    assert details is not None
    assert not details.has_attr("open")
    assert "Дополнительные параметры" in details.select_one("summary.ui-disclosure-summary").get_text()
    assert "Содержимое секции" in details.select_one(".ui-disclosure-body").get_text()

    banner = dom.select_one("section.ui-card .ui-section-banner-head")
    assert banner is not None
    assert "Заголовок" in banner.get_text()
    assert banner.select_one(".ui-status-chip--accent") is not None


def test_key_pages_reuse_ui_components_without_hardcoded_dark_only_badges() -> None:
    for rel in ("documents.html", "knowledge.html", "cases.html", "web_research.html"):
        src = (TEMPLATES_DIR / "web" / rel).read_text(encoding="utf-8")
        assert "web/_ui_components.html" in src, f"{rel} should import shared _ui_components.html"
        assert "bg-cyan-950/80" not in src, f"Hardcoded dark-only badge found in {rel}"
        assert "bg-emerald-950/80" not in src, f"Hardcoded dark-only badge found in {rel}"
        assert "bg-amber-950/90" not in src, f"Hardcoded dark-only badge found in {rel}"


def test_lazy_discovery_docs_index_and_style_guide_stay_in_sync() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    docs_index = (ROOT / "docs" / "DOCS_INDEX.md").read_text(encoding="utf-8")
    style_guide = (ROOT / "docs" / "product" / "UI_STYLE_GUIDE.md").read_text(encoding="utf-8")

    assert "docs/product/UI_STYLE_GUIDE.md#quick-router" in agents
    assert "product/UI_STYLE_GUIDE.md#quick-router" in docs_index
    assert "[UI_STYLE_GUIDE](product/UI_STYLE_GUIDE.md)" in docs_index

    for required_ref in (
        "## Quick Router",
        "## CSS Layers and Tokens",
        "## Shared Components",
        "## Page CSS Rules and Anti-Duplication",
        "app/static/css/theme.css",
        "app/static/css/ui.css",
        "app/static/css/ui-connectors.css",
        "app/static/css/shell.css",
        "web/_ui_components.html",
        "web/_macros.html",
        "web/_pickers.html",
        "web/_icons.html",
        "web/_empty_services_sidebar.html",
        "web/_source_availability.html",
        "web/_evidence_boundary_filter.html",
        "web/_model_picker.html",
        "web/_confirm.html",
    ):
        assert required_ref in style_guide, f"Missing reference in UI_STYLE_GUIDE.md: {required_ref}"

    # The router is an index, not just a list of expected keywords. Validate
    # its local destinations against the guide's actual (ASCII) headings.
    router = style_guide.split("## Quick Router\n", 1)[1].split("\n## ", 1)[0]
    headings = re.findall(r"^#{1,6} (.+)$", style_guide, re.MULTILINE)
    anchors = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headings}
    links = re.findall(r"\]\(#([^)]+)\)", router)
    assert links and set(links) <= anchors, set(links) - anchors
