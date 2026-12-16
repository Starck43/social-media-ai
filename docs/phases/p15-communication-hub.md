# P15 — Unified communication hub (TZ module 2)

[Product direction](../product/PRODUCT_PLAN.md#business-modules) · [Adapted specification and review](../product/BUSINESS_MODULES.md) · [ROADMAP](../../ROADMAP.md#p15)

**Phase status: IN_PROGRESS** (P15-T06 accepted 2026-11-07; remaining work is governed by ROADMAP).
Owner estimate (TZ): 5–6 weeks — not a repository commitment.

**Goal:** Combine conversations from Telegram, MAX and email into one inbox per contact, reconcile identities, recommend the right channel and send approved, scheduled, multi-channel messages with delivery tracking.

## Current baseline

The [inbox stack](../audit/p15/p15-stack.md#acceptance--9fe76fe3-2026-11-05)
landed IMAP incremental sync, message storage, identity reconciliation and the
inbox. Existing Telegram/MAX ingestion seams are not proof of authorized history
coverage. Keep the approved reply/outbox separate from read-only task intake.

Follow [P22-T89](../audit/p22/p22-t89.md) for missing source intake and
[P22-T90](../audit/p22/p22-t90.md) for the combined contact timeline and task context.
Do not start a parallel rebuild of P15-T01–T04; live personal VK remains under
[P22-T84](../tasks/p22-t84.md).

## Adapted requirements

TZ 2.1–2.5, adapted:

- **Identity reconciliation:** by email/phone/username through blind indexes; suggestions with reasons; manual merge/unmerge with journal; conflict resolution (P15-T03, [../audit/p15-stack.md](../audit/p15/p15-stack.md)).
- **Unified inbox:** thread view, filters (channel, date, read state), search (metadata always; content per D3), chronological order, read/archive, local delete, reply (P15-T04, [../audit/p15-stack.md](../audit/p15/p15-stack.md); T08).
- **Channel recommendation:** frequency, last active channel, manual preference, optional AI hint, confidence score ([P15-T07 audit](../audit/p15/p15-t07.md)).
- **Outbox & scheduling:** drafts with approval, scheduled sending, one text → several channels, delivery tracking, retry only on definite transient failure, cancel (P15-T05, [../audit/p15-t05-0141.md](../audit/p15/p15-t05-0141.md)/T06).
- **Storage strategy:** metadata in `unified_messages`, optional content cache, originals stay in source systems, periodic sync, deleted originals → `unavailable` (P15-T02, [../audit/p15-stack.md](../audit/p15/p15-stack.md)).

## Data model (adapted)

`unified_contacts` → contact core ([CONTACTS](../business/CONTACTS.md); [P13-T07 audit](../audit/p13/p13-t07.md)); `unified_messages` (unique `(tenant_id, connection_id, channel, original_id)`, R-09); `message_threads`; `message_content_cache` (D3, TTL); `contact_channel_stats`; `scheduled_messages` → `outbox_messages` + `outbox_targets`.

Conventions: integer keys, `TenantScopedMixin`, `settings.DB_SCHEMA`, Alembic revision = next free after rebasing on `dev` (R-01, R-20).

## API (adapted)

As in TZ under `/api/v1/communication/…`: `contacts`, `contacts/{id}`, `contacts/merge|unmerge`, `inbox`, `inbox/threads/{id}`, `inbox/mark-read|archive`, `contacts/{id}/recommend-channel`, `outbox/draft|schedule`, `outbox/scheduled`, `outbox/scheduled/{id}`, `threads/{id}/reply`.

## Acceptance

TZ criteria: contacts merged by email/phone (T03); chronological per-contact view (T04); recommendation with confidence (T07); manual merge/unmerge (T03); scheduled sending on time (T05); multi-channel sending (T05/T06); full-text search (T04, per D3); thread grouping (T02/T04); reply to the right channel (T08); delivery status (T05).

## Plan

1. P15-T01 — IMAP incremental read sync; [accepted in the inbox stack](../audit/p15/p15-stack.md).
2. P15-T02 — Unified message store and ingestion; [accepted in the inbox stack](../audit/p15/p15-stack.md). This does not certify every live channel.
3. P15-T03 — Identity reconciliation and manual merge/unmerge; [accepted in the inbox stack](../audit/p15/p15-stack.md).
4. P15-T04 — Unified inbox, filters and read state; [accepted in the inbox stack](../audit/p15/p15-stack.md). Cross-account contact pagination remains T90 work.
5. [P15-T06 accepted](../audit/p15/p15-t06.md) — **DONE 2026-11-07**, source `b9eb76d5f0a3c12a6349ec6d2a94de756f413ef5`: default-off customer SMTP and private bot senders, honest outcomes and guarded package validation.
6. P15-T05 — Persistent outbox, scheduling and delivery tracking — **accepted 2026-11-06** ([audit](../audit/p15/p15-t05-0141.md), revision `0141`) · `P3` · `C4`
7. ~~P15-T07 — Channel recommendation with confidence score~~ **DONE 2026-11-08**, accepted source `8afafd93`, PR #438 — [audit](../audit/p15/p15-t07.md)
8. [P15-T08 accepted](../audit/p15/p15-t08.md) — Reply from the unified interface with provenance and separate outbox authorization.
9. [P15-T09 accepted](../audit/p16/p16-t01-p15-t09.md) — D14 outbox permission catalog and presets.

10. P15-T11 — Restore the red channels test suite · `P2` · `C2` — **DONE 2026-11-07**, PR #429 (`57de19ea`); two FloodWait reds stay by owner decision and move to P15-T12

11. P15-T12 — Restore Telegram FloodWait deferral in the guarded runtime · `P2` · `C3` — **DONE 2026-11-07**, PR #432 (`f3d28601`)

12. [P15-T13](../audit/p15/p15-t13.md) — Preserve the personal Telegram source owner · **DONE 2026-11-07**, PR #437 (`2e1bdeb5`).

13. [P15-T14 accepted](../audit/p15/p15-t14.md) — **DONE 2026-11-10**, merge `f47e0815` (source `31d27da8`), PR #451: attachment delivery at the outbox seam — transient spool references bound into the approval hash (D9a), migration `0150`, fail-closed stitch/dispatch refusals.

## Dependencies and gates

Email connector is the TZ's "future module" and is delivered here (T01/T06). Personal Telegram ingestion waits for P12-T14. Mock TG/MAX APIs and test mailboxes only.
