"""Passive Bitrix24 read operation definitions shared by catalog and runtime."""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class ReadOperation:
    kind: str  # entity kind: contact | deal | external_task
    method: str  # Bitrix24 REST method
    one: bool  # get (single) vs list
    select: tuple[str, ...] = ()
    watermark_filter: str | None = None
    watermark_field: str | None = None
    search_filter: str | None = None


_CONTACT = ("ID", "NAME", "SECOND_NAME", "LAST_NAME", "BIRTHDATE", "PHONE", "EMAIL", "DATE_MODIFY")
_DEAL = ("ID", "TITLE", "STAGE_ID", "CONTACT_ID", "OPPORTUNITY", "CURRENCY_ID", "DATE_MODIFY")
_TASK = ("ID", "TITLE", "STATUS", "RESPONSIBLE_ID", "DEADLINE", "CHANGED_DATE")

READ_OPERATIONS = MappingProxyType(
    {
        "contacts.list": ReadOperation("contact", "crm.contact.list", False, _CONTACT, ">DATE_MODIFY", "DATE_MODIFY"),
        "contacts.search": ReadOperation(
            "contact", "crm.contact.list", False, _CONTACT, ">DATE_MODIFY", "DATE_MODIFY", "%LAST_NAME"
        ),
        "contacts.get": ReadOperation("contact", "crm.contact.get", True, _CONTACT, watermark_field="DATE_MODIFY"),
        "deals.list": ReadOperation("deal", "crm.deal.list", False, _DEAL, ">DATE_MODIFY", "DATE_MODIFY"),
        "deals.get": ReadOperation("deal", "crm.deal.get", True, _DEAL, watermark_field="DATE_MODIFY"),
        "external_tasks.list": ReadOperation(
            "external_task", "tasks.task.list", False, _TASK, ">CHANGED_DATE", "CHANGED_DATE"
        ),
        "external_tasks.get": ReadOperation(
            "external_task", "tasks.task.get", True, _TASK, watermark_field="CHANGED_DATE"
        ),
    }
)
