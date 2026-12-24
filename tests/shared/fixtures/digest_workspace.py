"""Disposable workspace for digest history, checkpoint and snapshot comparisons."""

from contextlib import asynccontextmanager
from uuid import uuid4

from app.core.config import settings
from app.models import Tenant


@asynccontextmanager
async def digest_workspace():
    seed = await Tenant.objects.get(slug=settings.DEFAULT_TENANT_SLUG)
    tenant = await Tenant.objects.create(
        slug=f"digest-{uuid4().hex}",
        name="Digest test",
        plan="business",
        plan_holder_user_id=seed.plan_holder_user_id,
    )
    try:
        yield tenant
    finally:
        await Tenant.objects.delete_by_id(tenant.id)
