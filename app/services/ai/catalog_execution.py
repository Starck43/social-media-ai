"""Resolve personal credentials from durable job identity, not untrusted payload."""

from app.core.personal_catalog_context import catalog_execution_scope, without_catalog_access

# Scheduled memory/analysis jobs with no trusted payer must end as an
# intentional skip, not an opaque terminal PermissionError. Digest and
# collect keep their existing failure/bypass semantics.
_SKIPPABLE_JOB_TYPES = frozenset({"learn", "reflect", "analyze"})


async def run_with_job_catalog(job, handler, payload):
    if job.job_type not in {"collect", "analyze", "digest", "learn", "reflect"}:
        return await handler(payload)
    if job.job_type == "collect":
        # Pure collection has no model side effect. Existing explicit payer is
        # resolved when available; absent consent may not guess a catalog.
        from app.models import TaskBillingPayer

        consent = (
            await TaskBillingPayer.objects.filter(agent_task_id=job.agent_task_id, tenant_id=job.tenant_id).first()
            if job.agent_task_id is not None
            else None
        )
        if consent is None and job.initiated_by_user_id is None:
            with without_catalog_access():
                return await handler(payload)
    schedule_id = job.agent_task_id
    if (
        schedule_id is None
        and job.job_type in {"learn", "reflect"}
        and job.initiated_by_user_id is None
        and getattr(job, "id", None) is not None
    ):
        from app.tasks.maintenance import memory_payer_id

        owner_id = await memory_payer_id(job)
        if owner_id is None:
            return {"status": "skipped", "reason": "task_payer_unavailable"}
        with catalog_execution_scope(owner_id):
            return await handler(payload)
    try:
        if schedule_id is not None:
            from app.services.billing.payer import resolve_scheduled_task_payer

            account = await resolve_scheduled_task_payer(task_id=schedule_id, tenant_id=job.tenant_id)
            owner_id = account.user_id
        else:
            from app.models import User
            from app.models.managers.tenant_manager import tenant_users

            owner_id = job.initiated_by_user_id
            user = await User.objects.get(id=owner_id, is_active=True) if owner_id is not None else None
            members = await tenant_users.web_memberships(owner_id) if user else []
            if user is None or not any(m.tenant_id == job.tenant_id for m in members):
                raise PermissionError("Job has no active personal catalog owner")
    except PermissionError as error:
        if job.job_type not in _SKIPPABLE_JOB_TYPES:
            raise
        # Initiator-less scheduled memory/analysis jobs may fall back to the
        # workspace's primary active owner (owner mode only; the resolver
        # returns None under personal billing). An explicitly stored
        # initiator is never overridden, and digest is never rescued here.
        owner_id = None
        if schedule_id is not None and job.initiated_by_user_id is None:
            from app.models.managers.personal_billing_manager import PersonalBillingError

            # An invalid schedule cannot acquire another user's catalog.
            if isinstance(error, PersonalBillingError):
                return {"status": "skipped", "reason": "task_payer_unavailable"}
            try:
                from app.services.billing.payer import resolve_scheduled_workspace_owner

                fallback = await resolve_scheduled_workspace_owner(tenant_id=job.tenant_id)
                owner_id = fallback.user_id if fallback is not None else None
            except PermissionError:
                owner_id = None
        if owner_id is None:
            return {"status": "skipped", "reason": "task_payer_unavailable"}
    except Exception as error:
        # Personal-billing consent absence is PersonalBillingUnavailable (a
        # RuntimeError, not a PermissionError); other resolution errors are
        # infrastructure failures and must stay visible. Imported lazily so
        # isolated-source doubles for this module need not provide it unless
        # the payer branch is actually taken.
        from app.models.managers.personal_billing_manager import PersonalBillingUnavailable

        if job.job_type in _SKIPPABLE_JOB_TYPES and isinstance(error, PersonalBillingUnavailable):
            return {"status": "skipped", "reason": "task_payer_unavailable"}
        raise
    with catalog_execution_scope(owner_id):
        return await handler(payload)
