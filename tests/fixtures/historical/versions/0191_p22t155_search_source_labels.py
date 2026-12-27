"""Run the frozen label bridge in historical migration regression tests."""

from migrations.bridges.search_labels_0191 import downgrade, upgrade

revision = "0191"
down_revision = "0190"
__all__ = ["downgrade", "upgrade"]
