"""Provider-specific presentation over authorized task input discovery."""

from app.integrations.bitrix24.crm_read import resolve_gate
from app.integrations.catalog import PROVIDERS
from app.integrations.catalog.task_capabilities import TaskKind, operation_ports
from app.services.communications.history_intake import HistoryUnavailable, history_binding
from app.services.communications.vk_history import vk_history_grant
from app.services.task_source_eligibility import eligible_operation_resources

CRM_ENTITY_CAPABILITY = {
    "contact": "bitrix24.contacts.list",
    "deal": "bitrix24.deals.list",
    "external_task": "bitrix24.external_tasks.list",
}


def correspondence_description(row):
    """Show only the authorized scope, never a chat identifier or a grant."""
    provider = PROVIDERS.get(row.provider_id)
    if not provider or not provider.correspondence or row.state != "verified" or not row.is_active:
        return None
    try:
        grant = history_binding(row)
    except HistoryUnavailable:
        return None
    if grant and grant.folders:
        return "Заголовки IMAP · " + ", ".join(grant.folders)
    if grant and grant.chat_id is not None:
        return "Telegram · журнал разрешённого чата"
    if vk_history_grant(row):
        return "ВКонтакте · разрешённая история сообщений"
    if provider.platform == "email":
        return "Почта · только сохранённые метаданные писем"
    return f"{provider.label} · только сохранённые метаданные сообщений"


async def crm_choices():
    """Keep a separate set of admitted entity kinds per account, including on a truncated page."""
    gate = resolve_gate()
    discovery = await eligible_operation_resources("crm.read", task_kind=TaskKind.CRM)
    accounts = {}
    entities = {capability: entity for entity, capability in CRM_ENTITY_CAPABILITY.items()}
    for source in discovery["sources"]:
        binding = source["binding"]
        cid = binding["resource_id"]
        entity = entities.get(binding["capability"])
        if entity is None:
            continue
        account = accounts.setdefault(cid, {"id": cid, "label": source["label"], "ready": True, "entities": []})
        if entity not in account["entities"]:
            account["entities"].append(entity)
    return {
        "crm_connections": list(accounts.values()),
        "has_crm_connection": bool(accounts),
        "crm_limited": discovery["truncated"],
        "crm_fixture": gate.fixture_only,
        "crm_unavailable": not gate.permitted,
        "crm_setup_available": gate.permitted and PROVIDERS["bitrix24"].availability != "unavailable",
        "erp_unavailable": not any(cap.provider == "onec" for _, cap, _ in operation_ports("erp.read")),
    }
