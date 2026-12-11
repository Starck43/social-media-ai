from .auth import AdminAuthBackend
from .setup import setup_admin
from .views import (
    AgentScenarioAdmin,
    AIAnalyticsAdmin,
    BotActionAdmin,
    LLMModelAdmin,
    LLMProviderAdmin,
    NotificationAdmin,
    PermissionAdmin,
    PlatformAdmin,
    RoleAdmin,
    ScenarioTemplateAdmin,
    SourceAdmin,
    UserAdmin,
)

__all__ = [
    "setup_admin",
    "AdminAuthBackend",
    # Admin views
    "UserAdmin",
    "RoleAdmin",
    "PermissionAdmin",
    "PlatformAdmin",
    "SourceAdmin",
    "AgentScenarioAdmin",
    "BotActionAdmin",
    "AIAnalyticsAdmin",
    "NotificationAdmin",
    "LLMProviderAdmin",
    "LLMModelAdmin",
]
