"""Public model facade and explicit manager registration."""

from __future__ import annotations

# Base must exist before domain modules that import it through this facade.
from .base import Base, TenantScopedMixin, TimestampMixin

# isort: split
from .actions import AgentAction, BotAction, BusinessCommand, BusinessCommandTarget
from .agent import AgentFeedback, AgentMemory, AgentMessage, AgentSession, TaskChatBinding
from .analysis.agent_scenario import AgentScenario
from .analysis.ai_analytics import AIAnalytics
from .analysis.analyzed_content_receipt import AnalyzedContentReceipt
from .analysis.scenario_template import ScenarioTemplate
from .audit import ActionAuditEvent, WorkspaceOffboardingEvent
from .billing import (
    PersonalBillingAccount,
    PersonalBillingCutover,
    PersonalLegacyAttribution,
    PersonalLegacyAttributionConsent,
    PersonalLLMBillingIncident,
    PersonalLLMBoundPolicy,
    PersonalLLMBudgetDay,
    PersonalLLMDispatch,
    PersonalLLMLedgerEntry,
    PersonalLLMReservation,
    PersonalLLMReservationState,
    TaskBillingPayer,
)
from .calendar import CalendarChoice, CalendarEvent, SourceObject
from .collection import (
    CollectedItem,
    CollectionCandidate,
    CollectionLaneRun,
    CollectionSeen,
    Platform,
    SocialSource,
    Source,
)
from .communications import (
    ContactChannelStat,
    MessageThread,
    OutboxMessage,
    OutboxReplyEvidence,
    OutboxTarget,
    ThreadTriageDecision,
    UnifiedMessage,
)
from .contacts import Contact, ContactConsent, ContactIdentity, ContactMergeJournal
from .contacts.decision import ContactMergeDecision
from .contacts.shared_profile import SharedContactProfile
from .crm import CrmEntity, GreetingHistory
from .file_workspace import FileCatalogObject, FileCatalogObservation, FileCatalogScan
from .file_workspace.private_insights import (
    FileInsightAttempt,
    FileInsightMount,
    FileInsightObjectState,
    FilePrivateInsight,
)
from .identity import LoginAttempt, ModelType, Permission, PlatformRole, Role, User, UserCredential
from .identity.social_auth import SocialAuthBinding
from .integrations import (
    ConnectorProvider,
    LocalConnector,
    LocalConnectorPairing,
    LocalConnectorRequest,
    PersonalConnectorAuthorization,
    TelegramLoginAttempt,
    TelegramLoginRequestKey,
    TrustedOutboundHost,
    TrustedOutboundHostEvent,
    WorkspaceAuthorizationGrant,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
    WorkspaceOutboundHost,
)
from .knowledge import DocumentApproval, DocumentRevision, KnowledgeDocument, KnowledgeSnippet
from .llm import (
    LLMAttempt,
    LLMBudgetDay,
    LLMBudgetReservation,
    LLMCatalog,
    LLMDispatchLease,
    LLMDispatchReceipt,
    LLMDispatchReservationEvent,
    LLMDispatchReservationState,
    LLMModel,
    LLMOutcomeEvent,
    LLMProvider,
    LLMRateBucket,
    LLMTokenAllowanceCycle,
    LLMTokenAllowanceReservation,
    PlanModelGrant,
)
from .notifications import DigestRun, Notification, NotificationDelivery, NotificationPreference, NotificationReceipt
from .notifications.digest_subscription import DigestSubscription, DigestSubscriptionBatch
from .notifications.morning_brief import MorningBriefOccurrence, MorningBriefSettings
from .onec import OneCQueryHistory
from .planner import (
    LegacyTaskId,
    PlannerEventRun,
    PlannerEventSettings,
    PlannerReminder,
    PlannerTask,
    Task,
    TaskBackfillRecord,
    TaskBackfillRun,
    TaskLink,
    TaskPlanRevision,
    TaskSourceLink,
)
from .scheduling import Job
from .scheduling.maintenance import MaintenanceConsent, MaintenanceSchedule
from .tenancy import (
    EntitlementUsage,
    ServicePlanBackfillResolution,
    ServicePlanPolicy,
    Tenant,
    TenantChannel,
    TenantInvite,
    TenantUser,
    UserServicePlan,
    WorkspaceRole,
)

__all__ = [
    "DigestSubscription",
    "DigestSubscriptionBatch",
    "LocalConnector",
    "LocalConnectorPairing",
    "LocalConnectorRequest",
    "Contact",
    "ContactIdentity",
    "ContactConsent",
    "ContactMergeJournal",
    "ContactMergeDecision",
    "SharedContactProfile",
    "MessageThread",
    "ThreadTriageDecision",
    "UnifiedMessage",
    "ContactChannelStat",
    "PlannerTask",
    "LegacyTaskId",
    "TaskLink",
    "TaskBackfillRun",
    "TaskBackfillRecord",
    "TaskSourceLink",
    "CalendarChoice",
    "CalendarEvent",
    "SourceObject",
    "PlannerEventRun",
    "PlannerEventSettings",
    "PlannerReminder",
    "NotificationDelivery",
    "OutboxMessage",
    "OutboxReplyEvidence",
    "OutboxTarget",
    "CrmEntity",
    "GreetingHistory",
    "FileCatalogObject",
    "FileCatalogObservation",
    "FileCatalogScan",
    "FileInsightMount",
    "FileInsightObjectState",
    "FileInsightAttempt",
    "FilePrivateInsight",
    "KnowledgeSnippet",
    "KnowledgeDocument",
    "DocumentRevision",
    "DocumentApproval",
    # Base classes
    "Base",
    "TimestampMixin",
    "TenantScopedMixin",
    # Core models
    "ModelType",
    "Permission",
    "Role",
    "PlatformRole",
    "WorkspaceRole",
    "User",
    "LoginAttempt",
    "SocialAuthBinding",
    # Multi-tenant
    "Tenant",
    "EntitlementUsage",
    "ServicePlanPolicy",
    "UserServicePlan",
    "ServicePlanBackfillResolution",
    "TenantUser",
    "TenantInvite",
    "TenantChannel",
    "UserCredential",
    "WorkspaceConnection",
    "ConnectorProvider",
    "WorkspaceConnectionSecret",
    "WorkspaceOutboundHost",
    "PersonalConnectorAuthorization",
    "TelegramLoginAttempt",
    "TelegramLoginRequestKey",
    "TrustedOutboundHost",
    "TrustedOutboundHostEvent",
    "WorkspaceAuthorizationGrant",
    "PersonalBillingAccount",
    "TaskBillingPayer",
    "PersonalLLMDispatch",
    "PersonalBillingCutover",
    "PersonalLLMBoundPolicy",
    "PersonalLLMBudgetDay",
    "PersonalLLMBillingIncident",
    "PersonalLLMReservation",
    "PersonalLLMReservationState",
    "PersonalLLMLedgerEntry",
    "PersonalLegacyAttributionConsent",
    "PersonalLegacyAttribution",
    # Social monitoring models
    "Platform",
    "SocialSource",
    "Source",
    "AgentScenario",
    "ScenarioTemplate",
    "BotAction",
    "AgentAction",
    "BusinessCommand",
    "BusinessCommandTarget",
    "ActionAuditEvent",
    "WorkspaceOffboardingEvent",
    # AI models
    "LLMProvider",
    "LLMModel",
    "LLMCatalog",
    "PlanModelGrant",
    # Analytics models
    "AIAnalytics",
    "AnalyzedContentReceipt",
    "LLMAttempt",
    "LLMBudgetDay",
    "LLMBudgetReservation",
    "LLMDispatchLease",
    "LLMDispatchReceipt",
    "LLMDispatchReservationState",
    "LLMDispatchReservationEvent",
    "LLMOutcomeEvent",
    "LLMRateBucket",
    "LLMTokenAllowanceCycle",
    "LLMTokenAllowanceReservation",
    # Task runner / jobs
    "MaintenanceConsent",
    "MaintenanceSchedule",
    "Job",
    "DigestRun",
    # Agent runtime
    "AgentSession",
    "Task",
    "TaskChatBinding",
    "TaskPlanRevision",
    "AgentMessage",
    "AgentMemory",
    "AgentFeedback",
    # Notification models
    "Notification",
    "NotificationPreference",
    "NotificationReceipt",
    "MorningBriefOccurrence",
    "MorningBriefSettings",
    # Raw collected content
    "CollectedItem",
    "CollectionSeen",
    "CollectionCandidate",
    "CollectionLaneRun",
]

# All canonical classes exist before any public model manager is bound.
import sys as _sys

from .bootstrap import bind_managers as _bind_managers

_bind_managers(_sys.modules[__name__])
