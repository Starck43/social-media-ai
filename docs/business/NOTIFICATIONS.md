# Notification delivery boundaries

## Personal inbox contract (P4-T02 / P10-T27; PR #246)

A notification belongs to a **global User**, not to their active workspace or
TenantUser membership. `notifications.tenant_id` records event origin only.
`notification_receipts(notification_id, user_id)` owns personal `read_at`,
`dismissed_at` and optional `snoozed_until`. There is no workspace-wide read action
in the user interface, API or admin. The legacy `Notification.is_read` is archive
compatibility only; historical flags are never copied into invented receipts.

### Current web bell and display policy

- Bell and `/app/notifications/inbox` combine only the caller's addressed events
  across active own/invited memberships. Current workspace selection never limits
  ownership. Operators have no cross-user override on personal routes.
- Fresh reads and opening links recheck account, receipt owner, expiry, origin
  workspace/membership and linked-resource rights/existence. Unknown, deleted,
  inaccessible or foreign-origin targets are excluded; revocation hides access
  without reassigning receipts to another user. Platform authority is not a
  substitute for a web membership.
- `NotificationService.create(recipient_user_ids=[...])` accepts **User IDs**.
  Without that argument it derives only an active initiating actor in the event's
  origin workspace. `[]` means archive-only. Job outcomes use the trusted persisted
  `Job.initiated_by_user_id`, never a payload's claimed identity. Analyze proposals
  notify only that trusted initiator. Successful jobs without an initiator
  produce no report. Unaddressed errors stay in the technical archive.
  No automatic broadcast targets members, owners, invitees or other spaces.
- Events and receipts publish in one transaction. A non-null `dedup_key` is unique
  per origin workspace, across statuses; key reuse with different content or
  recipients is rejected. Producers supply a logical outcome/attempt key (or an
  explicit time-window key for recurring errors). `severity` is info/warning/
  action_required. The lifecycle below also applies to pre-upgrade events.
- GET/poll creates no rows, probes no providers and changes no read receipt.
  Read/read-all are actor-owned CSRF POSTs (bearer authentication in the API).
  Read-all covers the permitted candidate window, at most 100 events; it never
  changes another receipt. Delete/cleanup affects only the caller's receipt,
  leaving shared events and other recipients to their own lifecycle.
- Bell scans at most 100 receipts across memberships and displays up to 30 entries,
  plus only the user's own connection metadata. Raw workspace failed-task signals
  no longer become personal notifications. Failure is shown as unavailable, not
  as healthy empty state. Display settings and quiet hours are still per-user;
  personal persisted messages cannot be hidden by the obsolete `tasks` signal
  preference key (retained for stored-data/API compatibility).

### Personal retention and recovery (P22-T173)

The first applicable deadline hides a receipt at the boundary. Reads are
side-effect free. Dismissal hides it immediately. Physical deletion happens
on the next eligible sweep. Times use UTC.

| Event or receipt | Deadline |
|---|---|
| Personal read | 24 hours after first acknowledgement |
| Information or an error | Seven days from publication or last occurrence |
| Successful ordinary job or canonical run report | Three days from publication |
| Quota threshold | The holder's actual reset, even for cycles longer than seven days |
| Reconnection request | Until recovery, including after acknowledgement |

An explicit earlier expiry still applies to ordinary messages. Quota notices
also honor read and dismissal. Reconnection requests ignore historical generic
expiry and can be dismissed. OAuth uses the origin connection's active reauth
state. A later incident supersedes the previous one. Personal source access
recovers after a successful collection confirms connected access for that
owner and platform. Metadata failure leaves the request open.

A new, identical source or task error for the same origin, entity, severity
and recipient set updates one open incident. Its message shows the total
occurrence count, the latest attempt supplies the destination, and remaining
non-dismissed receipts become unread. A healthy collection or job resolves
the associated resource errors. Job and task history remain independent.

Replay evidence keeps the origin, immutable producer key, event ID and a
digest of the original content and recipients. It survives receipt and event
removal for the workspace lifetime because producer retries have no global
time bound. Storage grows by one small row per unique keyed outcome. A
replay cannot restore a removed receipt, send a messenger copy or increase
the count. A pruned replay returns `None`. Reusable personal access keys
belong to the open incident and are released on recovery. The quota check
also searches markers across workspaces for that holder and cycle.

The application scheduler checks a durable completion time independent of
job pruning. `NOTIFICATION_CLEANUP_INTERVAL_HOURS` is a positive integer,
default 24. A PostgreSQL transaction advisory lock excludes concurrent
workers. Each poll removes at most 500 receipts and 500 orphan events.
A full batch leaves the pass due for the next poll. Failed transactions
roll back both deletion and progress. Locked rows can wait for a later pass.
Pending, sending and unknown deliveries retain their receipt. Linked planner
reminders and commitment reminders retain their records. No GET, worker
restart or migration runs a manual purge.

Upgrade to revision 0008 before starting the new scheduler. To roll back,
stop the new scheduler and restore the prior application version. Empty
lifecycle tables and untouched incident state permit schema downgrade.
After activation the downgrade refuses to discard evidence. Recover deleted
data only from a separately verified backup.

### Opening a destination in its workspace

The bell/inbox button POSTs `/app/notifications/open/{id}` with CSRF. The server
chooses a whitelisted destination from the owned event, rechecks membership and
entity permission, sets the browser's active workspace and redirects (303).
Neither posted workspace IDs nor posted redirect URLs are trusted.

The API response's `destination` is a signed personal deep link. Its `intent`
binds the global user and notification, expires after seven days, and permits
one-click navigation/context switching only after all the same fresh checks.
Another user's signature, modified/expired intent or revoked access fails closed.
A plain unsigned GET renders a CSRF-protected open button, without switching.
GET never marks read and never approves/executes an action. Do not log full signed
links; responses are no-store and signed redirects suppress the Referrer header.
Inbox membership is not a messenger binding: automatic per-user transport routing
is not invented from a workspace's shared chat address.

Current schema/application/acceptance evidence is in PR #246; definitions and
migration validation do not mean these revisions were applied to the owner's DB.
Historical transport evidence remains in [notification history](../audit/history/notifications-history.md).

## Historical transport scope and status

The source-pinned history for this bounded delivery change is retained in the
[notification audit record](../audit/history/notifications-history.md).

## Three distinct paths

### Workspace-origin events in the technical archive

`NotificationService.create()` remains DB-first and returns the created row.
Writing a row does not mean it was delivered to a messenger. The personal inbox contract above supersedes the earlier shared workspace bell.

Collection failures create a notification in the source's own workspace, with
an actionable generic message instead of the raw exception. A trusted operator
can collect without ambient workspace scope, but that does not stamp its source
notification into bootstrap. Ordinary callers cannot use a foreign source's
workspace for notification creation. A source without an owner is not silently
assigned to bootstrap. The caller's context is restored after the DB write.

A failed DB notification does not prevent the independent fixed operator alert,
and a failed operator alert does not mask the original collection exception.

### Explicit workspace messenger delivery

`MessengerService.send_notification(...)` requires:

1. An explicit `recipient_id` (exact bound chat ID, with surrounding whitespace
   removed; no numeric-ID/username alias resolution).
2. One existing active workspace. A normal caller must have that workspace in
   context and cannot override it with a foreign `tenant_id`.
3. An active binding whose `tenant_id` is that workspace and whose transport
   matches the requested transport.

A trusted operator can pass `tenant_id` explicitly. An unscoped operator has no
implicit bootstrap workspace or global recipient. An env admin/digest address
never substitutes for a missing workspace recipient. `is_digest_target` is not
required for notifications; it remains a separate digest delivery flag.

```python
from app.core.tenant_context import tenant_scope
from app.services.notifications.messenger import messenger_service
from app.types import NotificationType

with tenant_scope(workspace_id):
    result = await messenger_service.send_notification(
        title="Report ready",
        message="Open the report in your workspace.",
        notification_type=NotificationType.REPORT_READY,
        messenger="telegram",
        recipient_id=owned_chat_id,
    )
```

The legacy envelope is retained: `{"telegram": result_or_none, "vk": result_or_none}`.
Rejected routes produce `success=False` before any HTTP send. Unsupported
transport names raise `ValueError`. Telegram is implemented; VK remains a failed
placeholder, and MAX notifications are not introduced here. The default `all`
can produce mixed Telegram/VK results; it is not an all-or-nothing delivery.

`send_report_ready` and `send_trend_alert` accept keyword-only `recipient_id`
and optional `tenant_id`. Calling them without a recipient now fails closed.
`NotificationService.create(..., send_to_messenger=True, recipient_id=...)`
pins delivery to the created row's workspace, not an operator default. It does
not claim delivery in logs when the transport returns failure.

Titles/messages are escaped as literal text before Telegram HTML rendering.
Messages exceeding the conservative escaped-length budget fail without HTTP
rather than implicitly splitting/retrying.
Bot API HTTP 200 alone is not success: `ok` must be true. This service's results
and logs do not echo API response bodies, exception details or token-bearing
request URLs. This does not claim that every logging integration in the process
has been audited or that Telegram stores no customer text.

### Fixed operator alerts

`send_operator_alert(event_code)` is the **only** notification path using
`TELEGRAM_ADMIN_CHAT_ID`. Its content comes from a code-owned catalog, not from
caller-provided source names, report content, URLs or exceptions.

| Code | Signal |
|---|---|
| `collection_failed` | A collection operation failed |
| `api_error` | An integration operation failed |
| `connection_error` | An integration connection failed |
| `backup_failed` | A backup operation failed |
| `backup_completed` | A backup operation completed; restore checks remain separate |

Unknown codes fail without sending. No free-form message/details/recipient
parameters exist. Missing admin chat or bot token is a failed send, not
fallback to a workspace. The collector explicitly calls `collection_failed`;
it never passes its source name or exception to this method. The other codes
are available to trusted internal callers, not automatically wired to services
that do not yet call them.

```python
await messenger_service.send_operator_alert("collection_failed")
```

`send_critical_alert(title, message, error_details)` is retained only as a legacy
shim. It discards **all three** free-form values and emits the generic `api_error`
operator template. It preserves the old Telegram/VK result envelope but not the
old free-form forwarding behavior. New callers should use catalog codes.

The configured admin chat is deployment-trusted. Configure an operator-only
chat; a client must not be able to edit that environment setting. Fixed content
prevents report/source/exception forwarding, but it does not prevent event spam:
operator-alert rate limits and durable delivery progress are future work.

## Admin action and setup impact

The SQLAdmin notification action uses the notification row's `tenant_id` and
an explicit `recipient_id` query parameter. A missing recipient, ownerless row,
foreign/inactive binding or inactive workspace cannot send. Existing SQLAdmin
session/role authorization remains in place; the sender's binding guard is
additional, not a replacement for it.

The old one-click button is hidden from list/detail until a recipient-selection
and result-feedback form is implemented. Its authorized action endpoint remains
available for explicitly addressed operator use; there is no new public client
send endpoint or automatic first-channel choice. Action-body regressions and
existing ASGI admin authorization tests are run separately.

No new messenger secrets or transport settings are required. Keep `TELEGRAM_BOT_TOKEN` as an
application secret, personal integration credentials in their encrypted vault,
workspace chat bindings in the database and optional `TELEGRAM_ADMIN_CHAT_ID`
for fixed operator templates only. No automatic binding/data migration occurs.

## Verification

Historical test scopes, counts and integration results are in the
[notification audit record](../audit/history/notifications-history.md#verification).
They are not current checkout or release evidence.

## Deliberate remaining work

Open notification work and ownership are tracked in [ROADMAP](../../ROADMAP.md).
This document records the delivered subsystem contract, not a second task queue.

## Account quota warnings

The personal limits category receives committed search counts and managed
AI credit consumption at 80%, 95% and 100% of a finite quota. Crossing
several thresholds in one operation emits only the highest. A holder,
counter and reset instant identify one progression across workspaces.
A per-task scan cap is separate from the plan-wide daily counters.
Reservations can block a new operation but do not generate a spent alert.
Pre-upgrade search totals can include pending holds, so the first UTC
day only newly confirmed counts contribute to warnings.

Only the holder receives the event. The inbox rechecks active membership
and ownership before opening the affected search or the account tariff.
Workspace archives and shared messenger destinations cannot carry these
private notices. The dashboard respects the limits display preference.
Notification publication runs after the accounting transaction. If delivery
fails, the next confirmed usage can re-evaluate the threshold. There is no
guaranteed retry in the absence of another event.

Search resets at midnight UTC. The [AI cycle](../platform/SERVICE_PLANS.md#managed-model-usage)
uses the holder's own expiry. Reaching a threshold cannot start a new paid
operation. Search continuation still requires its existing policy, explicit
automatic opt-in or manual confirmation, and a valid cursor. Provider rate
limiting, personal USD caps and connection failures are separate conditions.
