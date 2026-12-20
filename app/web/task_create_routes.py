"""Refuse stale form submissions without forwarding fields."""

from .task_shared import Form, RedirectResponse, Request, add_flash, ensure_csrf, guard_web, router


@router.post("")
async def retired_task_form(request: Request, token: str = Form("", alias="_csrf")):
    """Never replay an old form body against a card endpoint."""
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/web/tasks", status_code=303)
    denied = guard_web(request, "plannertask", "create", back="/web/tasks")
    if denied is not None:
        return denied
    add_flash(request, "error", "Старая форма больше не действует. Задача не создана. Введите данные в редакторе.")
    return RedirectResponse("/web/tasks/new", status_code=303)
