"""Manager for the personal (user-scoped) credential vault.

See `app/models/user_credential.py` for the security model: this table is NOT
tenant-scoped, so every method takes `user_id` (and where relevant `platform`)
explicitly. Nothing here should ever be called with a tenant id.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Optional

from .base_manager import BaseManager

if TYPE_CHECKING:
    from ..identity.user_credential import UserCredential


class UserCredentialManager(BaseManager["UserCredential"]):
    def __init__(self):
        from ..identity.user_credential import UserCredential

        super().__init__(UserCredential)

    async def store(
        self, *, user_id: int, platform: str, kind: str, secret: str, label: str | None = None
    ) -> "UserCredential":
        from app.utils.crypto import encrypt_secret

        return await self.create(
            user_id=user_id,
            platform=platform,
            kind=kind,
            label=label,
            secret_encrypted=encrypt_secret(secret),
        )

    async def active(self, *, user_id: int, platform: str) -> list["UserCredential"]:
        return await self.filter(user_id=user_id, platform=platform, is_active=True)

    async def newest(self, *, user_id: int, platform: str, kind: str) -> Optional["UserCredential"]:
        """Newest active row of one kind for a user, or None."""
        rows = await self.active(user_id=user_id, platform=platform)
        candidates = [row for row in rows if row.kind == kind]
        candidates.sort(key=lambda row: row.updated_at or row.created_at, reverse=True)
        return candidates[0] if candidates else None

    async def claim_vk_attempt(self, state):
        """Consume the verifier once, leaving a cancellable attempt during the exchange."""
        from datetime import datetime, timezone

        from sqlalchemy import select

        from ..identity.user_credential import UserCredential

        if not state:
            return None
        async with self._get_owned_session() as session:
            row = await session.scalar(
                select(UserCredential)
                .where(
                    UserCredential.platform == "vk",
                    UserCredential.kind == "oauth_pending",
                    UserCredential.label == state,
                    UserCredential.is_active.is_(True),
                )
                .with_for_update()
            )
            if row is None:
                return None
            if not row.expires_at or row.expires_at <= datetime.now(timezone.utc):
                await session.delete(row)
                return None
            verifier = row.reveal()
            row.label, row.secret_encrypted, row.is_active = None, "", False
            return row.user_id, verifier, row.id

    @asynccontextmanager
    async def locked_vk_owner(self, *, user_id: int):
        """Serialize credential replacement and disconnect even when the token is absent."""
        from sqlalchemy import select, text

        from ..identity.user import User

        if type(user_id) is not int or user_id <= 0:
            raise ValueError("A positive user ID is required")
        async with self._get_owned_session() as session:
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            owner = await session.scalar(
                select(User.id).where(User.id == user_id, User.is_active.is_(True)).with_for_update()
            )
            if owner is None:
                raise PermissionError("An active credential owner is required")
            yield session

    @asynccontextmanager
    async def locked_vk_token(self, *, user_id: int, credential_id: int | None = None):
        """Own a short transaction on a person's VK credential, across processes.

        Lock the stable user first, including when no credential exists, then
        lock the exact selected active row, or the newest on unpinned login. OAuth replacement
        and refresh claim/finalization must all use this order. Never hold this
        context across HTTP: commit a durable refresh claim before sending it.
        The caller must pass the yielded session to every manager write.
        """
        from sqlalchemy import func, select

        from ..identity.user_credential import UserCredential

        if credential_id is not None and (type(credential_id) is not int or credential_id <= 0):
            raise ValueError("A positive credential ID is required")
        async with self.locked_vk_owner(user_id=user_id) as session:
            query = select(UserCredential).where(
                UserCredential.user_id == user_id,
                UserCredential.platform == "vk",
                UserCredential.kind == "user_token",
                UserCredential.is_active.is_(True),
            )
            if credential_id is not None:
                query = query.where(UserCredential.id == credential_id)
            row = await session.scalar(
                query.order_by(
                    func.coalesce(UserCredential.updated_at, UserCredential.created_at).desc(),
                    UserCredential.id.desc(),
                )
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            yield session, row

    async def web_metadata_for_user(self, *, user_id: int) -> list[Any]:
        """Caller-owned UI metadata only; bounded history, never encrypted secret columns."""
        if type(user_id) is not int or user_id <= 0:
            return []
        from ..identity.user_credential import UserCredential

        return await (
            self.filter(user_id=user_id)
            .order_by(UserCredential.platform, UserCredential.kind, UserCredential.id.desc())
            .limit(100)
            .values(
                UserCredential.id,
                UserCredential.platform,
                UserCredential.kind,
                UserCredential.label,
                UserCredential.is_active,
            )
            .rows()
        )

    async def newest_status_metadata(self, *, user_id: int, platform: str, kind: str) -> Optional[Any]:
        """One caller-owned status row; never load/decrypt the encrypted secret."""
        from sqlalchemy import func

        from ..identity.user_credential import UserCredential

        return await (
            self.filter(user_id=user_id, platform=platform, kind=kind, is_active=True)
            .order_by(
                func.coalesce(UserCredential.updated_at, UserCredential.created_at).desc(), UserCredential.id.desc()
            )
            .values(
                UserCredential.expires_at, UserCredential.meta, UserCredential.created_at, UserCredential.updated_at
            )
            .first_row()
        )


user_credentials = UserCredentialManager()
