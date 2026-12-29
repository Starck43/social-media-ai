"""Canonical work-task contracts for the v2 API, the CLI and the agent tools.

The DTOs deliberately reuse the service schemas (`CanonicalTaskOut`, `CreateTask`,
`UpdateTask`) instead of redeclaring fields: one source of truth keeps the three
surfaces from drifting away from the permission and version rules the services
enforce.
"""

from datetime import datetime
from typing import Literal

from pydantic import Field, StrictInt

from app.schemas.business import BusinessPage, BusinessSchema
from app.services.planner.canonical_tasks import CanonicalTaskOut, Completion, CreateTask, UpdateTask
from app.services.planner.contracts import DeletedOut, TaskVersion

WorkTaskCreate = CreateTask
WorkTaskUpdate = UpdateTask
WorkTaskCompletion = Completion
WorkTaskVersion = TaskVersion
WorkTaskDeleted = DeletedOut


TaskResourceDirection = Literal["read", "write"]
TaskDiscoveryReadiness = Literal[
    "ready",
    "missing_required_input",
    "reauth_required",
    "unsupported_operation",
    "read_only",
    "unavailable",
]
TaskDiscoveryNextAction = Literal[
    "none",
    "select_resource",
    "connect_account",
    "reconnect_account",
    "unsupported_operation",
    "read_only_operation",
    "check_access",
]


class TaskSourcePort(BusinessSchema):
    provider: str
    capability: str
    operation: str
    resource_kind: str
    direction: TaskResourceDirection


class TaskSourceBinding(BusinessSchema):
    resource_id: StrictInt
    capability: str
    path: str | None = None
    credential_pin: dict | None = None


class TaskSourceChoice(BusinessSchema):
    label: str
    provider: str
    resource_kind: str
    operations: list[str]
    binding: TaskSourceBinding
    direction: TaskResourceDirection | None = None
    binding_id: str | None = None
    selected: bool | None = None
    readiness: TaskDiscoveryReadiness | None = None
    disk_key: str | None = None
    disk_name: str | None = None


class TaskOperationInputPort(BusinessSchema):
    name: str
    resource_kind: str
    direction: TaskResourceDirection
    required: bool


class TaskOperationDiscovery(BusinessSchema):
    operation: str
    requires_connection: bool
    required_inputs: list[TaskOperationInputPort]
    optional_inputs: list[TaskOperationInputPort]
    permitted_directions: list[TaskResourceDirection]
    sources: list[TaskSourceChoice]
    destinations: list[TaskSourceChoice]
    selected: bool
    readiness: TaskDiscoveryReadiness
    next_action: TaskDiscoveryNextAction
    remedy: str | None = None


class PublicSearchChoice(BusinessSchema):
    label: str
    operation: Literal["web.search"]
    parameters: dict[str, Literal["global_web", "exa"]]
    available: bool
    state: Literal["ready", "disabled", "unconfigured"]


class WorkProviderAccountChoiceSchema(BusinessSchema):
    connection_id: StrictInt
    label: str = Field(min_length=1, max_length=160)
    availability: Literal["available", "unavailable", "reauth_required", "provider_disabled"]
    reason: str = Field(min_length=1, max_length=80)
    selectable: bool = False


class WorkProviderInventorySchema(BusinessSchema):
    provider_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    category: Literal["planner_calendar", "external_calendar", "external_work", "crm"]
    availability: Literal["available", "unavailable", "reauth_required", "provider_disabled"]
    reason: str = Field(min_length=1, max_length=80)
    selectable: bool = False
    read_only: bool = True
    fixture_only: bool = False
    accounts: list[WorkProviderAccountChoiceSchema] = Field(default_factory=list)


class TaskSourceList(BusinessSchema):
    public_search: PublicSearchChoice | None = None
    task_kind: str
    capabilities: list[TaskSourcePort]
    sources: list[TaskSourceChoice]
    destinations: list[TaskSourceChoice] = Field(default_factory=list)
    operations: list[TaskOperationDiscovery] = Field(default_factory=list)
    requires_connection: bool = False
    readiness: TaskDiscoveryReadiness = "ready"
    next_action: TaskDiscoveryNextAction = "none"
    remedy: str | None = None
    truncated: bool
    provider_inventory: list[WorkProviderInventorySchema] | None = None


class WorkTaskListItem(CanonicalTaskOut):
    """Canonical task plus optional server-computed filter/schedule annotations."""

    overdue: bool | None = None
    important: bool | None = None
    scheduled_at: datetime | None = None
    schedule_cron: str | None = Field(default=None, max_length=128)


class WorkTaskPage(BusinessPage[WorkTaskListItem]):
    """Authorized task page with optional predicate metadata."""

    scope: Literal["mine", "team"] | None = None
    filters: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    today: str | None = Field(default=None, max_length=16)


DecisionSource = Literal["local", "command", "document"]
ActionReference = Literal[
    "edit", "complete", "run", "delete", "close", "reopen", "schedule", "open_task_chat", "delegate_task"
]
ClosureOperation = Literal["close", "reopen"]


class WorkTaskAction(BusinessSchema):
    reference: ActionReference
    label: str = Field(min_length=1, max_length=80)
    revision: StrictInt | None = Field(default=None, gt=0)
    confirmation_required: bool | None = None
    enabled: bool | None = None
    conversation: str | None = Field(default=None, max_length=64)
    href: str | None = Field(default=None, max_length=500)
    scenario: str | None = Field(default=None, max_length=120)
    step: str | None = Field(default=None, max_length=32)


class LatestRun(BusinessSchema):
    run_id: StrictInt = Field(gt=0)
    status: str = Field(min_length=1, max_length=32)


class PendingDecision(BusinessSchema):
    reference: str = Field(min_length=3, max_length=96)
    source: DecisionSource
    label: str = Field(min_length=1, max_length=80)
    choices: list[Literal["accepted", "rejected"]] = Field(min_length=1, max_length=4)
    expires_at: datetime
    reason: str | None = Field(default=None, max_length=2000)
    target_revision: int | str | None = None
    href: str | None = Field(default=None, max_length=500)


class WorkTaskActions(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    version: StrictInt = Field(gt=0)
    work_status: str = Field(min_length=1, max_length=32)
    latest_run: LatestRun | None = None
    next_due_at: datetime | None = None
    actions: list[WorkTaskAction] = Field(max_length=8)
    pending_decisions: list[PendingDecision] = Field(max_length=20)


class RunReceipt(BusinessSchema):
    run_id: StrictInt = Field(gt=0)
    task_id: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    job_id: StrictInt | None = Field(default=None, gt=0)
    status: str = Field(min_length=1, max_length=32)
    result: dict | None = None
    replayed: bool = False


class RunReceiptPage(BusinessSchema):
    items: list[RunReceipt] = Field(max_length=100)
    limit: StrictInt = Field(ge=1, le=100)
    next_before_id: StrictInt | None = Field(default=None, gt=0)


class RunWindowItem(BusinessSchema):
    """One durable receipt inside the rolling window; unknown values stay null."""

    run_id: StrictInt = Field(gt=0)
    task_id: StrictInt = Field(gt=0)
    title: str = Field(min_length=1, max_length=500)
    href: str = Field(min_length=1, max_length=500)
    at: str = Field(min_length=10, max_length=64)
    origin: Literal["manual", "schedule"]
    origin_label: str = Field(min_length=1, max_length=32)
    source: str = Field(min_length=1, max_length=100)
    source_label: str = Field(min_length=1, max_length=100)
    revision: StrictInt = Field(gt=0)
    scenario: str | None = Field(default=None, max_length=500)
    job_id: StrictInt | None = Field(default=None, gt=0)
    status: str = Field(min_length=1, max_length=32)
    outcome: str = Field(min_length=1, max_length=32)
    outcome_label: str = Field(min_length=1, max_length=64)
    coverage: str | None = Field(default=None, max_length=32)
    code: str | None = Field(default=None, max_length=64)
    observed: StrictInt | None = Field(default=None, ge=0)
    counted_steps: StrictInt = Field(ge=0, le=64)
    steps: dict | None = None
    occurrence_at: str | None = Field(default=None, max_length=64)


class RunWindowCursor(BusinessSchema):
    before_at: str = Field(min_length=10, max_length=64)
    before_id: StrictInt = Field(gt=0)


class RunWindowPage(BusinessSchema):
    items: list[RunWindowItem] = Field(max_length=100)
    hours: StrictInt = Field(ge=1, le=168)
    from_at: str = Field(alias="from", min_length=10, max_length=64)
    to_at: str = Field(alias="to", min_length=10, max_length=64)
    limit: StrictInt = Field(ge=1, le=100)
    next_cursor: RunWindowCursor | None = None


class PlanDraft(BusinessSchema):
    """Full execution graph, or a selected VK social_plan alone for preview only."""

    plan: dict


class PlanPublication(PlanDraft):
    expected_version: StrictInt = Field(gt=0)
    launch_request_key: str | None = Field(default=None, min_length=1, max_length=128)


class PublishedPlan(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    run: RunReceipt | None = None


class EditorDraft(BusinessSchema):
    """Unfinished form fields for the same task; never a plan or a run."""

    expected_version: StrictInt = Field(gt=0)
    fields: dict


class EditorDraftSaved(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    version: StrictInt = Field(gt=0)
    saved: bool


class PlanPreview(BusinessSchema):
    execution_plan: dict | None = None
    task_id: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    operations: list[str] = Field(min_length=1, max_length=32)
    scheduled: bool
    dry_run: bool
    runnable: bool = False
    unavailable_operations: list[str] = Field(default_factory=list)
    unavailable_reasons: list[str] = Field(default_factory=list)
    bindings: list[dict] = Field(default_factory=list)
    payer_required: bool = False


class DeleteScope(BusinessSchema):
    scope: Literal["occurrence", "series"]


class DeleteConfirmation(DeleteScope):
    confirmation: str = Field(min_length=16, max_length=4096)


class DeleteEffects(BusinessSchema):
    scope: Literal["occurrence", "series"]
    occurrences: StrictInt = Field(ge=0)
    enabled_schedules: StrictInt = Field(ge=0)
    queued_jobs: StrictInt = Field(ge=0)
    running_jobs: StrictInt = Field(ge=0)
    retained_run_receipts: StrictInt = Field(ge=0)
    child_links_hidden: StrictInt = Field(ge=0)
    next_occurrence: str | None = None


class DeletePreview(BusinessSchema):
    effects: DeleteEffects
    confirmation: str = Field(min_length=16, max_length=4096)
    expires_in: StrictInt = Field(gt=0)


class DeleteOutcome(BusinessSchema):
    effects: DeleteEffects
    in_flight_uncertain: StrictInt = Field(ge=0)


class ReopenChoice(BusinessSchema):
    """The explicit schedule choice; closing never re-arms anything."""

    reactivate_schedule: bool = False


class ClosureConfirmation(BusinessSchema):
    confirmation: str = Field(min_length=16, max_length=4096)


class ReopenConfirmation(ClosureConfirmation):
    """The reopening token plus the schedule choice it was issued for."""

    reactivate_schedule: bool = False


class ClosureEffects(BusinessSchema):
    operation: ClosureOperation
    scope: Literal["occurrence"]
    task_id: StrictInt = Field(gt=0)
    version: StrictInt = Field(gt=0)
    status: str = Field(min_length=1, max_length=32)
    target_status: str = Field(min_length=1, max_length=32)
    series_id: StrictInt = Field(gt=0)
    creates_occurrence: bool
    successor_task_id: StrictInt | None = Field(default=None, gt=0)
    successor_due: str | None = None
    schedules: StrictInt = Field(ge=0)
    enabled_schedules: StrictInt = Field(ge=0)
    reactivates_schedule: bool
    admitted_run_id: StrictInt | None = Field(default=None, gt=0)
    admitted_run_status: str | None = Field(default=None, max_length=32)
    retained_run_receipts: StrictInt = Field(ge=0)
    next_due_at: datetime | None = None


class ClosurePreview(BusinessSchema):
    effects: ClosureEffects
    confirmation: str = Field(min_length=16, max_length=4096)
    expires_in: StrictInt = Field(gt=0)


class ClosureOutcome(BusinessSchema):
    effects: ClosureEffects
    replayed: bool


class ScheduleRequest(BusinessSchema):
    enabled: bool
    revision: StrictInt = Field(gt=0)
    expected_version: StrictInt = Field(gt=0)


class ScheduleOutcome(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    trigger_id: StrictInt | None = Field(default=None, gt=0)
    enabled: bool
    cron_expression: str | None = Field(default=None, max_length=100)
    timezone_name: str | None = Field(default=None, max_length=100)
    next_due_at: datetime | None = None


class DecisionRequest(BusinessSchema):
    reference: str = Field(min_length=3, max_length=96)
    outcome: Literal["accepted", "rejected"]


class DecisionPreview(DecisionRequest):
    confirmation: str = Field(min_length=16, max_length=4096)
    source: DecisionSource
    label: str = Field(min_length=1, max_length=80)
    target_revision: int | str | None = None


class DecisionConfirmation(BusinessSchema):
    confirmation: str = Field(min_length=16, max_length=4096)
    reason: str = Field(default="", max_length=2000)


class DecisionOutcome(BusinessSchema):
    reference: str
    outcome: str = Field(min_length=1, max_length=40)
    decided_at: datetime | None = None


class LegacyTarget(BusinessSchema):
    """Canonical target of an opaque legacy URL, resolved through its scoped mapping."""

    namespace: str = Field(min_length=1, max_length=64)
    legacy_id: StrictInt = Field(gt=0)
    task: CanonicalTaskOut


class TaskPlanOut(BusinessSchema):
    """Published execution plan inspection without encrypted blobs or secrets."""

    task_id: StrictInt = Field(gt=0)
    revision: StrictInt | None = Field(default=None, gt=0)
    published_at: str | None = Field(default=None, max_length=64)
    plan: dict | None = None
    scenarios: list[dict] = Field(default_factory=list)


class PlanHistory(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    revisions: list[dict] = Field(max_length=50)
    drift: dict | None


class PlanRollback(TaskVersion):
    target_revision: StrictInt = Field(gt=0)


class PlanRestored(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    rolled_back_from: StrictInt = Field(gt=0)


class InstructionTemplateSelection(BusinessSchema):
    scenario_id: StrictInt | None = Field(gt=0)


class InstructionTemplateApply(TaskVersion):
    scenario_id: StrictInt | None = Field(gt=0)
    expected_template_signature: str | None = Field(min_length=1, max_length=128)


class InstructionTemplatePreview(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    scenario_id: StrictInt | None = Field(gt=0)
    template_signature: str | None
    methodology: dict | None


class InstructionTemplateSaved(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    scenario_id: StrictInt | None = Field(gt=0)
    is_task_override: bool
    diff_tags: list[str]


class ScenarioSync(BusinessSchema):
    status: Literal["synced", "unchanged"]
    task_id: StrictInt = Field(gt=0)
    task_version: StrictInt = Field(gt=0)
    revision: StrictInt = Field(gt=0)
    scenario_id: StrictInt = Field(gt=0)
    title: str | None = None
    diff_tags: list[str]


class TaskResultsDataOut(BusinessSchema):
    """Bounded, permission-checked readable conclusions, post evidence, collected posts, and digests."""

    task_id: StrictInt = Field(gt=0)
    title: str = Field(default="", max_length=300)
    mode: str = Field(min_length=1, max_length=32)
    scenario_name: str = Field(default="", max_length=200)
    has_denied_artifacts: bool = False
    web_research: list[dict] = Field(default_factory=list)
    analyses: list[dict] = Field(default_factory=list)
    collected_posts: list[dict] = Field(default_factory=list)
    digests: list[dict] = Field(default_factory=list)
    total_analyses: StrictInt = Field(ge=0)
    total_posts: StrictInt = Field(ge=0)


class TaskPauseRequest(BusinessSchema):
    expected_version: StrictInt = Field(gt=0)
    comment: str = Field(min_length=1, max_length=2000)
    pause_schedule: bool = True


class TaskResultsDeleteRequest(BusinessSchema):
    kind: Literal["analysis", "collected", "all"]
    item_id: StrictInt | None = Field(default=None, gt=0)


class TaskResultsDeleteOutcome(BusinessSchema):
    removed: StrictInt = Field(ge=0)
    deleted: StrictInt = Field(ge=0)
    retained_shared: StrictInt = Field(ge=0)
