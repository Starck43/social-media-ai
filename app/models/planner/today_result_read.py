"""Private UI state: a marker is not a grant, result, task state or delivery receipt."""

from sqlalchemy import Column, DateTime, ForeignKey, ForeignKeyConstraint, Integer, Table, func

from app.models.base import Base
from app.models.planner.task import S

today_result_reads = Table(
    "today_result_reads",
    Base.metadata,
    Column("tenant_id", Integer, primary_key=True),
    Column("user_id", Integer, ForeignKey(f"{S}.users.id", ondelete="CASCADE"), primary_key=True),
    Column("run_id", Integer, primary_key=True),
    Column("seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["tenant_id", "run_id"], [f"{S}.task_runs.tenant_id", f"{S}.task_runs.id"], ondelete="CASCADE"
    ),
    schema=S,
)
