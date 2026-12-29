"""Fail-closed workspace contact aggregate projection.

An existing provider-derived identity does not attest a workspace audience.
Historically unclassified aggregates stay private, including if the original
identity is deleted. Personal message admission is independent of this predicate.
"""

from sqlalchemy import exists, or_, select

from app.models.contacts.core import Contact, ContactIdentity
from app.models.crm.entity import CrmEntity


def workspace_contact_predicate():
    """Do not expose a shared aggregate if an unreviewed provider identity is present."""
    unreviewed_identity = (
        select(ContactIdentity.id)
        .where(
            ContactIdentity.tenant_id == Contact.tenant_id,
            ContactIdentity.contact_id == Contact.id,
            or_(
                ContactIdentity.connection_id.is_not(None),
                ContactIdentity.source_native_id_encrypted.is_not(None),
                ContactIdentity.verified.is_(True),
                ContactIdentity.kind.not_in(("email", "phone")),
            ),
        )
        .correlate(Contact)
    )
    crm_link = (
        select(CrmEntity.id)
        .where(CrmEntity.tenant_id == Contact.tenant_id, CrmEntity.contact_id == Contact.id)
        .correlate(Contact)
    )
    return Contact.workspace_shared.is_(True) & ~exists(unreviewed_identity) & ~exists(crm_link)


def contact_visible_predicate(tenant_id, actor_id):
    """Current audience proof: explicit manual aggregate only."""
    return (Contact.tenant_id == tenant_id) & workspace_contact_predicate()
