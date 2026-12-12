from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import JSON, Boolean, Column, Index, Integer, String, Text
from sqlalchemy.orm import Mapped

from ...core.config import settings
from ...core.decorators import app_label
from ..base import Base, TimestampMixin


@app_label("analysis")
class ScenarioTemplate(Base, TimestampMixin):
    """Global shared scenario templates managed exclusively by superusers in `/admin`.

    Intentionally NOT tenant-scoped: every workspace can read active templates and
    create their own `AgentScenario` copies from them, while only superusers can
    create, edit or deactivate templates in the admin console.
    """

    __tablename__ = "scenario_templates"
    __table_args__ = (
        Index("ix_scenario_templates_task_type_active", "task_type", "is_active", "sort_order"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = Column(Integer, primary_key=True)
    slug: Mapped[str] = Column(String(64), nullable=False, unique=True, index=True)
    name: Mapped[str] = Column(String(255), nullable=False)
    description: Mapped[str | None] = Column(Text, nullable=True)
    task_type: Mapped[str] = Column(
        String(32),
        nullable=False,
        default="social",
        server_default="social",
        comment="Task type group: social, mail, documents, general",
    )
    thinking_effort: Mapped[str] = Column(
        String(16),
        nullable=False,
        default="medium",
        server_default="medium",
        comment="Default reasoning depth: low, medium, high",
    )
    include_media: Mapped[bool] = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
        comment="Whether media analysis is enabled by default",
    )
    content_types: Mapped[list[str]] = Column(JSON, nullable=True, default=list)
    analysis_types: Mapped[list[str]] = Column(JSON, nullable=True, default=list)
    prompt_variables: Mapped[list[str]] = Column(
        JSON,
        nullable=True,
        default=list,
        comment="Selected PromptVariable keys injected alongside clean text prompt",
    )
    scope: Mapped[dict[str, Any]] = Column(JSON, nullable=True, default=dict)
    base_prompt: Mapped[str | None] = Column(
        Text,
        nullable=True,
        comment="Clean text instruction for the agent (without mandatory {text} boilerplate)",
    )
    is_active: Mapped[bool] = Column(Boolean, nullable=False, default=True, server_default="true")
    sort_order: Mapped[int] = Column(Integer, nullable=False, default=100, server_default="100")

    if TYPE_CHECKING:
        from ..managers.base_manager import BaseManager

        objects: ClassVar[BaseManager]
    else:
        objects: ClassVar = None

    def __str__(self) -> str:
        return f"{self.name} [{self.task_type}]"
