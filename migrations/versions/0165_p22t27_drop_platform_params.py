"""Drop deprecated Platform.params column after moving provider constants to app.integrations.catalog.

Revision ID: 0165
Revises: 0164

Existing rows are classified before the column is dropped:
- `reproduced_from_catalog`: provider constants matched by `app.integrations.catalog`
- `deployment_config`: `redirect_uri` owned by `app.core.config.settings.VK_REDIRECT_URI`
- `dropped_dead_keys`: `capabilities`, `write_capabilities`, `rate_limit_per_hour`
- `dropped_custom_keys`: any non-default key or value that diverged from catalog constants
- `malformed_params`: non-dict values discarded without silent omission
"""

from __future__ import annotations

import logging
from typing import Any

import sqlalchemy as sa
from alembic import op

from app.core.config import settings
from app.services.social.platform_config import bootstrap_params

revision = "0165"
down_revision = "0164"
branch_labels = None
depends_on = None

SCHEMA = settings.DB_SCHEMA
logger = logging.getLogger(__name__)

CATALOG_KEYS = frozenset(
    {
        "api_base_url",
        "api_version",
        "oauth_base_url",
        "oauth_token_url",
        "auth_type",
        "category",
        "data_boundary",
    }
)
DEPLOYMENT_KEYS = frozenset({"redirect_uri"})
DEAD_KEYS = frozenset({"capabilities", "write_capabilities", "rate_limit_per_hour"})


def classify_platform_params(
    platform_type: str,
    params: dict[str, Any] | None,
    catalog_defaults: dict[str, dict[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Classify persisted Platform.params keys into catalog-reproduced vs dropped."""
    defaults_map = catalog_defaults if catalog_defaults is not None else bootstrap_params()
    expected = defaults_map.get(str(platform_type).lower(), {})
    reproduced: list[str] = []
    deployment: list[str] = []
    dropped_dead: list[str] = []
    dropped_custom: list[str] = []
    malformed: list[str] = []

    if not isinstance(params, dict):
        malformed.append(type(params).__name__)
        return {
            "reproduced_from_catalog": reproduced,
            "deployment_config": deployment,
            "dropped_dead_keys": dropped_dead,
            "dropped_custom_keys": dropped_custom,
            "malformed_params": malformed,
        }

    for key in sorted(params):
        if key in DEAD_KEYS:
            dropped_dead.append(key)
        elif key in DEPLOYMENT_KEYS:
            deployment.append(key)
        elif key in CATALOG_KEYS and params.get(key) == expected.get(key):
            reproduced.append(key)
        else:
            dropped_custom.append(key)

    return {
        "reproduced_from_catalog": reproduced,
        "deployment_config": deployment,
        "dropped_dead_keys": dropped_dead,
        "dropped_custom_keys": dropped_custom,
        "malformed_params": malformed,
    }


def _emit_drop_report(platform_type: str, report: dict[str, list[str]]) -> bool:
    """Emit a visible WARNING log under alembic.ini root level when keys or values are dropped."""
    if not (
        report.get("dropped_dead_keys")
        or report.get("dropped_custom_keys")
        or report.get("malformed_params")
    ):
        return False
    logger.warning(
        "p22t27_platform_params_dropped platform=%s dead_dropped=%s custom_dropped=%s malformed=%s",
        platform_type,
        report.get("dropped_dead_keys", []),
        report.get("dropped_custom_keys", []),
        report.get("malformed_params", []),
    )
    return True


def upgrade() -> None:
    bind = op.get_bind()
    defaults = bootstrap_params()
    if bind is not None:
        platforms = sa.Table(
            "platforms",
            sa.MetaData(),
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("platform_type", sa.String),
            sa.Column("params", sa.JSON),
            schema=SCHEMA,
        )
        rows = bind.execute(sa.select(platforms.c.id, platforms.c.platform_type, platforms.c.params)).mappings().all()
        for row in rows:
            platform_name = str(row["platform_type"])
            report = classify_platform_params(platform_name, row["params"], defaults)
            _emit_drop_report(platform_name, report)
    op.drop_column("platforms", "params", schema=SCHEMA)


def downgrade() -> None:
    op.add_column(
        "platforms",
        sa.Column("params", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        schema=SCHEMA,
    )
    bind = op.get_bind()
    if bind is not None:
        defaults = bootstrap_params()
        platforms = sa.Table(
            "platforms",
            sa.MetaData(),
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("platform_type", sa.String),
            sa.Column("params", sa.JSON),
            schema=SCHEMA,
        )
        rows = bind.execute(sa.select(platforms.c.id, platforms.c.platform_type)).mappings().all()
        for row in rows:
            kind = str(row["platform_type"]).lower()
            bind.execute(platforms.update().where(platforms.c.id == row["id"]).values(params=defaults.get(kind, {})))
