"""Global account sign-in bindings; unrelated to connector authorizations or contacts."""

from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base


class SocialAuthBinding(Base):
    __tablename__ = "social_auth_bindings"
    __table_args__ = (
        UniqueConstraint("provider_id", "provider_subject", name="uq_social_auth_subject"),
        UniqueConstraint("user_id", "provider_id", name="uq_social_auth_user_provider"),
        CheckConstraint("provider_id IN ('google', 'yandex')", name="ck_social_auth_provider"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="CASCADE"), nullable=False
    )
    provider_id: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_subject: Mapped[str] = mapped_column(String(255), nullable=False)
