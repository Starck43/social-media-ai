"""Read-only CRM capabilities over the Bitrix24 client (P22-T75 R1).

Capabilities: ``contacts.list/search/get``, ``deals.list/get``, ``external_tasks.list/get``. No write method is
reachable from here. Fail-closed: nothing runs until the deployment releases the read (``CRM_READ_RELEASED``);
``CRM_READ_FIXTURE_ONLY`` only labels the evidence. Paging is cursor-based, a changed-since watermark narrows a list,
and every connection spends from its own request budget on top of the portal rate gate of the client.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Mapping

DEFAULT_PAGE_SIZE = 50  # Bitrix24 returns 50 rows per call
DEFAULT_REQUEST_BUDGET = 100
_TRUE = frozenset({"1", "true", "yes", "on"})


class CrmReadError(RuntimeError):
    """A fixed refusal code; never provider text."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CrmReadGate:
    released: bool = False
    fixture_only: bool = False

    @property
    def permitted(self) -> bool:
        return self.released

    @property
    def evidence(self) -> str:
        return "fixture" if self.fixture_only else "live"


def resolve_gate(environ: Mapping[str, str] | None = None) -> CrmReadGate:
    """Deployment-set gate; any missing or malformed value keeps the read closed."""
    try:
        env = os.environ if environ is None else environ
        flag = lambda name: str(env.get(name, "")).strip().lower() in _TRUE  # noqa: E731
        return CrmReadGate(released=flag("CRM_READ_RELEASED"), fixture_only=flag("CRM_READ_FIXTURE_ONLY"))
    except Exception:  # noqa: BLE001 - fail closed
        return CrmReadGate()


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


@dataclass
class RequestBudget:
    """Per-connection request allowance for one run; exhausted means stop, never retry."""

    limit: int = DEFAULT_REQUEST_BUDGET
    spent: dict[int, int] = field(default_factory=dict)

    def spend(self, connection_id: int) -> None:
        used = self.spent.get(connection_id, 0)
        if used >= self.limit:
            raise CrmReadError("request_budget_exhausted")
        self.spent[connection_id] = used + 1


@dataclass(frozen=True)
class CrmPage:
    connection_id: int  # results stay grouped per connection; equal external ids never merge
    items: tuple[dict[str, Any], ...]
    next_cursor: str | None
    seen: str | None  # running newest stamp; pass as ``carry`` to the next page, never as ``since`` mid-series
    watermark: str | None  # set only on the last page of a series (``next_cursor is None``); feed back as ``since``
    evidence: str


def _decode_cursor(cursor: str | None) -> int:
    if cursor is None or cursor == "":
        return 0
    if not isinstance(cursor, str) or not cursor.isdigit() or len(cursor) > 9:
        raise CrmReadError("invalid_cursor")
    return int(cursor)


def _stamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _field_value(item: Mapping[str, Any], field_name: str | None) -> Any:
    if not field_name:
        return None
    if field_name in item:
        return item[field_name]
    target = field_name.upper()
    for key, value in item.items():
        if str(key).upper() == target:
            return value
    return None


def _newest(items, stamp_field: str | None, current: str | None) -> str | None:
    best, best_raw = _stamp(current), current
    for item in items:
        raw = _field_value(item, stamp_field)
        parsed = _stamp(raw) if raw else None
        if parsed is not None and (best is None or parsed > best):
            best, best_raw = parsed, str(raw)
    return best_raw


def _flat_list_params(filters: Mapping[str, Any], select: tuple[str, ...], start: int) -> dict[str, Any]:
    """Flat Bitrix24 form keys: ``Bitrix24Service`` str()s every value, so nested dicts would be ignored upstream."""
    params: dict[str, Any] = {"order[ID]": "ASC", "start": start}
    for index, name in enumerate(select):
        params[f"select[{index}]"] = name
    for key, value in filters.items():
        params[f"filter[{key}]"] = ("1" if value else "0") if isinstance(value, bool) else value
    return params


def _restrict(item: dict[str, Any], select: tuple[str, ...]) -> dict[str, Any]:
    if not select:
        return item
    allowed = {name.upper() for name in select}
    return {k: v for k, v in item.items() if str(k).upper() in allowed}


class CrmReader:
    """Runs one read capability for one actor over ``Bitrix24Service.call_method``."""

    def __init__(
        self, service, *, gate: CrmReadGate | None = None, budget: RequestBudget | None = None, live: bool = False
    ) -> None:
        # ``live`` is claimed only by the real adapter wiring; anything else is labelled fixture.
        self._live = live
        self._service = service
        self._gate = gate if gate is not None else resolve_gate()
        self._budget = budget if budget is not None else RequestBudget()

    async def read(
        self,
        operation: str,
        *,
        tenant_id: int,
        actor_id: int,
        connection_id: int,
        entity_id: int | str | None = None,
        query: str | None = None,
        since: str | None = None,
        cursor: str | None = None,
        flt: Mapping[str, Any] | None = None,
        carry: str | None = None,
        session=None,
    ) -> CrmPage:
        spec = READ_OPERATIONS.get(operation)
        if spec is None:
            raise CrmReadError("unsupported_operation")
        if not self._gate.permitted:
            raise CrmReadError("crm_read_not_released")
        if carry is not None and carry != "" and _stamp(carry) is None:
            raise CrmReadError("invalid_watermark")
        params: dict[str, Any]
        if spec.one:
            if entity_id is None or not str(entity_id).strip().isdigit():
                raise CrmReadError("invalid_entity_id")
            params = {"taskId": int(entity_id)} if spec.kind == "external_task" else {"id": int(entity_id)}
        else:
            filters = dict(flt or {})
            if spec.search_filter:
                if not isinstance(query, str) or not query.strip():
                    raise CrmReadError("query_required")
                filters[spec.search_filter] = query.strip()
            if since:
                if _stamp(since) is None:
                    raise CrmReadError("invalid_watermark")
                filters[spec.watermark_filter] = since
            params = _flat_list_params(filters, spec.select, _decode_cursor(cursor))
        self._budget.spend(connection_id)
        body = await self._service.call_method(
            tenant_id=tenant_id,
            actor_id=actor_id,
            connection_id=connection_id,
            method_name=spec.method,
            params=params,
            session=session,
        )
        result = body.get("result") if isinstance(body, dict) else None
        if spec.kind == "external_task":
            key = "task" if spec.one else "tasks"
            result = result.get(key) if isinstance(result, dict) else None
        rows = [result] if spec.one and isinstance(result, dict) else result
        if not isinstance(rows, list):
            raise CrmReadError("unexpected_response")
        items = tuple(_restrict(row, spec.select) for row in rows if isinstance(row, dict))
        nxt = body.get("next") if not spec.one else None
        next_cursor = str(nxt) if isinstance(nxt, int) and not isinstance(nxt, bool) and nxt > 0 else None
        stamp_field = spec.watermark_field
        if stamp_field is None and spec.one:
            stamp_field = "CHANGED_DATE" if spec.kind == "external_task" else "DATE_MODIFY"
        seen = _newest(items, stamp_field, carry or since)
        return CrmPage(
            connection_id=connection_id,
            items=items,
            next_cursor=next_cursor,
            seen=seen,
            watermark=seen if next_cursor is None else None,
            evidence="live" if self._live and not self._gate.fixture_only else "fixture",
        )
