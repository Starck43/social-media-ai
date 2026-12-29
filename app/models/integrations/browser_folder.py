"""Private scan progress. No file metadata, generic CRUD or provider credentials."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, ForeignKeyConstraint, Integer, String, Table, Uuid

from app.core.config import settings
from app.models.base import Base

S = settings.DB_SCHEMA

browser_folder_runs = Table(
    "browser_folder_runs",
    Base.metadata,
    Column("tenant_id", Integer, ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", Integer, ForeignKey(f"{S}.users.id", ondelete="CASCADE"), primary_key=True),
    Column("folder_id", Uuid, primary_key=True),
    Column("task_id", Integer),
    Column("state", String(8), nullable=False),
    Column("processed", Integer, nullable=False),
    Column("incident_id", Uuid, nullable=False),
    Column("lease_hash", String(64)),
    Column("expires_at", DateTime(timezone=True)),
    ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
    CheckConstraint("processed >= 0", name="ck_browser_folder_count"),
    CheckConstraint(
        "(state = 'running' AND expires_at IS NOT NULL AND lease_hash IS NOT NULL) OR "
        "(state IN ('paused', 'complete') AND expires_at IS NULL AND lease_hash IS NULL)",
        name="ck_browser_folder_state",
    ),
    schema=S,
)
