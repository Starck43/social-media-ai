"""Aggregate SQLAdmin views grouped by application use case."""

from .analytics import AIAnalyticsAdmin
from .collection import CollectedItemAdmin
from .llm_catalog import LLMModelAdmin, LLMProviderAdmin
from .notifications import NotificationAdmin
from .operations import AgentTaskAdmin, BotActionAdmin, JobAdmin
from .plan_model_grants import PlanModelGrantAdmin
from .scenarios import AgentScenarioAdmin, ScenarioTemplateAdmin
from .sources import PlatformAdmin, SourceAdmin
from .users import PermissionAdmin, RoleAdmin, TenantAdmin, UserAdmin, UserCredentialAdmin

__all__ = [
    "UserAdmin",
    "RoleAdmin",
    "PermissionAdmin",
    "TenantAdmin",
    "UserCredentialAdmin",
    "PlatformAdmin",
    "SourceAdmin",
    "AgentScenarioAdmin",
    "ScenarioTemplateAdmin",
    "AIAnalyticsAdmin",
    "NotificationAdmin",
    "LLMProviderAdmin",
    "LLMModelAdmin",
    "PlanModelGrantAdmin",
    "CollectedItemAdmin",
    "BotActionAdmin",
    "AgentTaskAdmin",
    "JobAdmin",
]
