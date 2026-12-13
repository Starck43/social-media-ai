"""Explicit external actions in the existing Tasks window. No automatic chat ingestion."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer

from app.core.config import settings
from app.core.permissions import get_current_user, has_permission
from app.integrations.external_tasks.contract import ExternalTaskError, ProviderConflict
from app.integrations.external_tasks.slack import SlackContext
from app.integrations.external_tasks.transitions import parse_target_ref
from app.services.commands.ledger import CommandError, CommandTimeoutUnknown
from app.services.workspace.tracker_tasks import (
    WorkspaceGateway,
    installations,
    jira_window,
    linked_messages,
    save_context,
)
from app.types import ActionType
from app.web.deps import add_flash, render


def _transport(request):
    return getattr(request.app.state, "task_provider_transport", None)


def _signer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="jira-slack-task-preview-v1")


async def list_context(request, status):
    transport = _transport(request)
    context = {}
    if transport is None:
        return context
    try:
        installed = await installations(transport)
        if not installed:
            return {"error": True} if request.query_params.get("jira") else context
        context["jira"] = [i for i in installed.values() if i.provider == "jira_cloud"]
        context["slack"] = [i for i in installed.values() if i.provider == "slack"]
        context["can_link"] = has_permission(get_current_user(), "plannertask", ActionType.UPDATE)
        selection = request.query_params.get("jira")
        if selection:
            gateway = WorkspaceGateway(transport)
            window = await jira_window(gateway, installed, int(selection))
            i = window.adapter.installation
            context["selected"] = i
            issue = request.query_params.get("jira_issue")
            if issue:
                ref = parse_target_ref(issue)
                context["issue"], context["options"] = await window.open(ref)
                context["messages"] = await linked_messages(gateway, installed, ref)
            else:
                context["page"] = await window.adapter.list_tasks(
                    i.connection_id,
                    cursor=request.query_params.get("jira_cursor"),
                    open_only=status == "open",
                )
    except (PermissionError, ValueError, ExternalTaskError):
        return {"error": True}
    return context


async def action(request, form):
    transport = _transport(request)
    if transport is None:
        raise HTTPException(404, "Provider unavailable")
    try:
        installed = await installations(transport)
        gateway = WorkspaceGateway(transport)
        confirmation = form.get("confirmation")
        if confirmation:
            data = _signer().loads(confirmation, max_age=900)
        else:
            data = {"operation": form["operation"], "target": form.get("target", "")}
        operation = data["operation"]
        target = data["target"]
        issue = None
        if target:
            ref = parse_target_ref(target)
            window = await jira_window(gateway, installed, ref.connection_id)
            i = window.adapter.installation
            identity = [i.tenant_id, i.actor_id, i.namespace, i.subject, i.hostname]
            if confirmation and data["jira_actor"] != identity:
                raise PermissionError
            data["jira_actor"] = identity
            back = "/web/tasks?" + urlencode({"jira": i.connection_id, "jira_issue": ref.key})
        else:
            back = "/web/tasks"
        if operation == "transition" and target:
            if confirmation:
                await window.submit(ref, data["command"], data["hash"])
                add_flash(request, "success", "Jira подтвердила переход. Статус обновлён.")
                return RedirectResponse(back, status_code=303)
            preview = await window.preview(ref, form["transition"], form["seen_token"])
            data.update(command=preview["id"], hash=preview["hash"])
            detail = preview["summary"]
            source = f"{i.hostname} · {detail.ref.external_id} · {detail.title}"
            effect = (
                f"Изменить статус в Jira: {detail.status} → {preview['option'].to_status} ({preview['option'].label})."
            )
        elif operation in ("followup", "link") and bool(target) == (operation == "link"):
            if not confirmation:
                data.update(slack=int(form["slack"]), url=form["url"].strip(), title=form.get("title", "").strip())
            account = installed[data["slack"]]
            slack = SlackContext(gateway, account)
            message = await slack.resolve(data["url"])
            actor = [account.tenant_id, account.actor_id, account.namespace, account.subject, message.ref.key]
            if target:
                detail, _ = await window.open(ref)
                issue = (i, ref)
                actor.append(i.subject)
                effect = f"Связать с {i.hostname} · {ref.external_id} · {detail.title}. Изменения только в этом пространстве."
            else:
                if not 0 < len(data["title"]) <= 500 or "\x00" in data["title"]:
                    raise ValueError
                effect = f"Создать личную задачу «{data['title']}» или открыть уже связанную."
            if confirmation:
                if actor != data["actor"]:
                    raise PermissionError
                task_id = await save_context(gateway, slack, message, issue=issue, title=data["title"])
                if task_id:
                    return RedirectResponse(f"/web/tasks/{task_id}", status_code=303)
                add_flash(request, "success", "Ссылка сохранена. Сообщения в Slack не отправлялись.")
                return RedirectResponse(back, status_code=303)
            data["actor"] = actor
            source = f"{account.hostname} · {message.ref.channel} · {message.ref.ts}"
            effect += " В Slack ничего не отправится."
        else:
            raise ValueError
        response = render(
            request,
            "web/task_tracker_confirm.html",
            section="tasks",
            source=source,
            effect=effect,
            excerpt=message.text if operation != "transition" else None,
            confirmation=_signer().dumps(data),
            back=back,
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except CommandTimeoutUnknown:
        add_flash(
            request, "error", "Jira не подтвердила операцию. Сначала сверьте статус, не отправляйте запрос повторно."
        )
    except ProviderConflict:
        add_flash(request, "error", "Статус изменился. Откройте задачу в Jira и обновите предпросмотр.")
    except (CommandError, ExternalTaskError, BadData, PermissionError, KeyError, ValueError, TypeError, AttributeError):
        add_flash(request, "error", "Действие не подтверждено. Проверьте доступ и актуальное состояние источника.")
    return RedirectResponse("/web/tasks", status_code=303)
