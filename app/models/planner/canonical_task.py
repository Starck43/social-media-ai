"""Local Task identity and participation."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    Uuid,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin, TimestampMixin
from app.models.planner.task import S, TaskColumns, task_constraints
from app.models.types.encrypted import EncryptedText


class Task(TaskColumns, Base, TenantScopedMixin, TimestampMixin):
    __tablename__ = "tasks"
    __table_args__ = (
        *task_constraints(__tablename__, "task"),
        CheckConstraint("visibility IN ('private','shared','workspace')", name="ck_task_visibility"),
        Index("ix_task_owner", "tenant_id", "owner_user_id", "id"),
        Index("ix_task_assignee", "tenant_id", "assignee_id", "id"),
        {"schema": S},
    )

    visibility: Mapped[str] = mapped_column(String(16), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_by_user_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="SET NULL"))
    pause_comment_encrypted: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)


class TaskParticipant(Base, TenantScopedMixin):
    __tablename__ = "task_participants"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
        CheckConstraint("role IN ('collaborator','watcher')", name="ck_task_participant_role"),
        {"schema": S},
    )

    tenant_id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(16), primary_key=True)
    can_run: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    can_edit_queries: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())


# Internal encrypted content has no generic manager, CRUD grants or resource registration.
task_notes = Table(
    "task_notes",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Integer, nullable=False),
    Column("task_id", Integer, nullable=False),
    Column("author_id", Integer, ForeignKey(f"{S}.users.id", ondelete="CASCADE"), nullable=False),
    Column("team", Boolean, nullable=False),
    Column("body_encrypted", EncryptedText(), nullable=False),
    Column(
        "reply_to_id",
        Uuid,
        ForeignKey(f"{S}.task_notes.id", name="fk_task_notes_reply_to", ondelete="SET NULL"),
        nullable=True,
    ),
    Column("updated_at", DateTime(timezone=True), nullable=True),
    Index("ix_task_notes_reply_to_id", "reply_to_id"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()),
    ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
    Index("ix_task_notes_history", "tenant_id", "task_id", "created_at", "id"),
    schema=S,
)

task_note_attachments = Table(
    "task_note_attachments",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Integer, nullable=False),
    Column("task_id", Integer, nullable=False),
    Column(
        "note_id",
        Uuid,
        ForeignKey(f"{S}.task_notes.id", name="fk_task_note_attachments_note", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("filename_encrypted", EncryptedText(), nullable=False),
    Column("content_type", String(128), nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()),
    ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
    CheckConstraint("size_bytes > 0 AND size_bytes <= 5242880", name="ck_task_note_attachments_size"),
    CheckConstraint("char_length(sha256) = 64", name="ck_task_note_attachments_sha256"),
    Index("ix_task_note_attachments_note", "tenant_id", "task_id", "note_id", "created_at", "id"),
    schema=S,
)
