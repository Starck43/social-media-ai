"""Live workspace authority for CRM contact projections."""

from app.integrations.bitrix24.client import Bitrix24Error
from app.models.managers.contact_manager import require_contact_permission
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType


async def require_crm_contact_actor(session, tenant_id, actor_id):
    """Caller-supplied identifiers must match both the request and the current membership."""
    if type(tenant_id) is not int or type(actor_id) is not int:
        raise Bitrix24Error("connection_denied", status_code=403)
    try:
        require_contact_permission(ActionType.VIEW)
        tenant, actor, _ = await actor_identity(session, "contact")
    except PermissionError:
        raise Bitrix24Error("connection_denied", status_code=403) from None
    if tenant != tenant_id or actor != actor_id:
        raise Bitrix24Error("connection_denied", status_code=403)
