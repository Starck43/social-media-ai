"""Global connector visibility, independent of tenant grants and login methods."""

from sqlalchemy import String, true
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base


class ConnectorProvider(Base):
    __tablename__ = "connector_providers"
    __table_args__ = {"schema": settings.DB_SCHEMA}

    provider_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    superuser_only: Mapped[bool] = mapped_column(nullable=False, server_default=true())
