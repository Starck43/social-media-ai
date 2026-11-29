# Creating and automating a task

Both the task hub and social collection editor create the existing canonical [Task](../../app/models/planner/canonical_task.py) in `tasks`. Saving requires a title. Scheduling and running are separate commands. Migrate callers of [AgentTask](../../app/models/scheduling/agent_task.py) to task, plan and trigger commands, then retire `agent_tasks` under T12. A direct table rename would collide with `tasks`. Add no parallel writers or new legacy payload fields.

## Resources and execution

A task may bind several workspace-authorized resources, including mailboxes from different accounts. Keep [Source](../../app/models/collection/source.py) specific to social collection. Proposed final name: SocialSource (`social_sources`), after inventorying foreign keys and callers. Derive its display label from platform, resource kind and external ID or slug. The adapter selects collection mode. Resolve credentials from the authorized connection at execution; the form needs no token-owner field.

The selected operation determines required parameters. Keep maintenance, pruning and digest delivery job types internal. The user can attach a scenario and choose an agent after saving. Read through an admitted provider API or a registered connector/gateway capability. If neither is available, show the missing capability. For mail triage, read each selected mailbox, group by sender, classify importance using the scenario, validate the structured result and store it in the chosen destination. Moving mail requires a separately authorized write operation. Scenario instructions express analysis goals, tracked authors and conditions; execution still enforces rights and approvals. A digest is an optional output step.

## Social search editor

Show platform selection only for social search. Ask once for “Что искать”, phrase matching and an optional collection period. Offer a free-text location where supported; the adapter resolves the provider identifier and reports ambiguity. Keep automatic launch time and timezone separate from the period searched.

VK searches people and communities automatically within available permissions. Select authorized user access (L2) when connected and permitted public access (L1) otherwise. Surface unavailable coverage. Search posts, reposts and post comments wherever the adapter supports them. Automatically process matches without candidate confirmation. Omit candidate caps, duplicate mention queries, object type switches, connection mode, goal, source-scope and rolling-window controls from the editor.

Define one social request page-size setting in [core configuration](../../app/core/config.py), clamped to provider maxima. Continue in background from a durable cursor until the period is exhausted or a provider, budget or permission boundary intervenes. Deduplicate on retry and report partial coverage. The setting controls each request, independently of the total result count.
