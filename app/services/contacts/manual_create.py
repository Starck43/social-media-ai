"""Atomic creation of a workspace contact with manually supplied, unverified identifiers."""

from sqlalchemy.exc import IntegrityError

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.pii import PIIError
from app.models import Contact
from app.services.contacts.identity import normalized_identity
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType


class ManualContactInvalid(ValueError):
    """The submitted fields are not valid contact values."""


class ManualContactConflict(ValueError):
    """An unbound identity is already reserved in the active workspace."""


class ManualContactUnavailable(RuntimeError):
    """The contact could not be stored; never expose driver parameters."""


def _optional_details(email: str, phone: str) -> tuple[tuple[str, str], ...]:
    try:
        return tuple(
            (kind, normalized_identity(kind, value.strip()))
            for kind, value in (("email", email), ("phone", phone))
            if value.strip()
        )
    except PIIError:
        raise ManualContactInvalid("Invalid contact details") from None


def _unbound_identity_collision(error: IntegrityError) -> bool:
    original = error.orig
    diagnostic = getattr(original, "diag", None)
    cause = getattr(original, "__cause__", None)
    return "uq_contact_identity_unbound" in {
        getattr(diagnostic, "constraint_name", None),
        getattr(cause, "constraint_name", None),
        getattr(original, "constraint_name", None),
    }


async def create_manual_contact(*, workspace_id: int, name: str, email: str = "", phone: str = "") -> int:
    name = name.strip()
    if not name or len(name) > 255 or any(ord(ch) < 32 for ch in name):
        raise ManualContactInvalid("Invalid contact name")
    details = _optional_details(email, phone)

    # The create and all identity inserts share one transaction. A duplicate
    # in the second field must not leave the contact or first identity behind.
    try:
        async with async_session_maker() as session, session.begin():
            actual_workspace, _, role = await actor_identity(session, "contact", ActionType.CREATE, write_lock=True)
            required = {("contact", ActionType.VIEW)}
            if details:
                required.add(("contact", ActionType.UPDATE))
            if actual_workspace != workspace_id or not required.issubset(workspace_grants(role)):
                raise PermissionError("Contact creation unavailable")
            contact = await Contact.objects.create(session=session, display_name=name)
            for kind, value in details:
                await Contact.objects.attach_identity(
                    contact.id, kind, value, session=session, connection_id=None, verified=False
                )
            return contact.id
    except IntegrityError as error:
        if _unbound_identity_collision(error):
            raise ManualContactConflict("A contact detail is already present") from None
        raise ManualContactUnavailable("Contact creation unavailable") from None
    except PIIError:
        raise ManualContactUnavailable("Contact creation unavailable") from None
