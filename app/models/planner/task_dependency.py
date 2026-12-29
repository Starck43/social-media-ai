"""Inert prerequisites between specific canonical task occurrences."""

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin
from app.models.planner.task import S


class TaskDependency(Base, TenantScopedMixin):
    __tablename__ = "task_dependencies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "successor_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"
        ),
        # Keep the blocker even when erasure cascades through an ancestor of the predecessor.
        ForeignKeyConstraint(
            ["tenant_id", "predecessor_id"],
            [f"{S}.tasks.tenant_id", f"{S}.tasks.id"],
            ondelete="SET NULL (predecessor_id)",
        ),
        UniqueConstraint("tenant_id", "successor_id", "predecessor_id", name="uq_task_dependency_pair"),
        Index("ix_task_dependency_predecessor", "tenant_id", "predecessor_id"),
        CheckConstraint("successor_id <> predecessor_id", name="ck_task_dependency_distinct"),
        CheckConstraint(
            "(requires = 'success' AND decision_id IS NULL AND revision IS NULL) OR "
            "(requires IN ('accepted', 'rejected') AND (decision_id IS NULL OR decision_id > 0) AND revision IS NULL) OR "
            "(requires IN ('collected', 'analysis', 'digest') AND decision_id IS NULL)",
            name="ck_task_dependency_requirement",
        ),
        CheckConstraint(
            "(revision IS NULL AND run_id IS NULL AND artifact_id IS NULL) OR "
            "(revision IS NOT NULL AND run_id IS NOT NULL AND artifact_id IS NOT NULL "
            "AND revision > 0 AND run_id > 0 AND artifact_id > 0)",
            name="ck_task_dependency_pin",
        ),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    successor_id: Mapped[int]
    predecessor_id: Mapped[int | None]
    requires: Mapped[str] = mapped_column(String(16))
    # Historical identities survive result retention. Never follow a different run or proposal.
    decision_id: Mapped[int | None]
    revision: Mapped[int | None]
    run_id: Mapped[int | None]
    artifact_id: Mapped[int | None]
