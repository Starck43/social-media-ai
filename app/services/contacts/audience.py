"""Fail-closed workspace contact aggregate projection.

An existing provider-derived identity does not attest a workspace audience.
Historically unclassified aggregates stay private, including if the original
identity is deleted. Personal message admission is independent of this predicate.
"""

from sqlalchemy import exists, select

from app.models.contacts.core import Contact, ContactIdentity


def workspace_contact_predicate():
    """Do not expose a shared aggregate if an unreviewed provider identity is present."""
    bound = (
        select(ContactIdentity.id)
        .where(
            ContactIdentity.tenant_id == Contact.tenant_id,
            ContactIdentity.contact_id == Contact.id,
            ContactIdentity.connection_id.is_not(None),
        )
        .correlate(Contact)
    )
    return Contact.workspace_shared.is_(True) & ~exists(bound)


def contact_visible_predicate(tenant_id, actor_id):
    """Current audience proof: explicit manual aggregate only."""
    return (Contact.tenant_id == tenant_id) & workspace_contact_predicate()
