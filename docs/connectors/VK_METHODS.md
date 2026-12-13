# VK API methods used by the project

A reference of the VK API methods this repository actually calls, the token each
one needs and the parameters the client sends. **The code is the source of
truth**; this page mirrors it. When they disagree, code wins — fix the page in
the same change that touches a method, a parameter or `METHOD_MODES`.

Every request adds `access_token` and `v` (see the [provider catalog](../../app/integrations/catalog/__init__.py)). Parameters below are listed without those two.

## Allowlist and token mode

`app/services/social/vk_access.py` (`METHOD_MODES`) is the execution allowlist
for explicit task connections: a method that is not listed there is refused with
`method_unsupported` even when VK would allow it. `api` means the deployment
service key, `user` means a personal OAuth user token.

| Method | `api` (service key) | `user` (personal token) |
| --- | --- | --- |
| `wall.get` | yes | yes |
| `wall.getComments` | yes | yes |
| `likes.getList` | yes | yes |
| `wall.getReposts` | yes | yes |
| `users.get` | yes | yes |
| `groups.getById` | yes | yes |
| `utils.resolveScreenName` | yes | yes |
| `newsfeed.search` | yes | yes |
| `groups.search` | no | yes |
| `users.search` | no | yes |
| `database.getCities` | yes | yes |

For canonical tasks the mode is not chosen per method by hand: the required
methods are derived from the step's collection intent
(`intent_required_methods`), and only `users.search`/`groups.search` force the
personal (`user`) mode. A discovery plan pinned to `api` is refused with
`population_auth_required` at preview, publish and run admission.

## Collection methods

Built in `app/services/social/vk_client.py` (`_build_params`) and
`app/services/collection/adapters/vk.py`.

| Method | Parameters sent | Notes |
| --- | --- | --- |
| `wall.get` | `owner_id`, `count` (default 50), `offset`, `extended` (default 1), `filter` (`all`/`owner`/`others`/`suggests`), `start_time`/`end_time` when a window is set | VK ignores the date bounds; the client filters after each page |
| `wall.getComments` | `owner_id`, `post_id`, `count`, `offset`, `extended=1`, `fields=screen_name,city,verified,followers_count` | dependent lane on a post |
| `likes.getList` | `type=post`, `owner_id`, `item_id`, `count`, `offset`, `extended=1`, `fields=screen_name,city,verified,followers_count` | yields people candidates, not text |
| `wall.getReposts` | `owner_id`, `post_id`, `count`, `offset`, `extended=1`, `fields=screen_name,city,verified,followers_count` | yields people candidates, not text |
| `users.get` | `user_ids`; `fields=screen_name` for identity resolution, `fields=photo_max,city,verified,followers_count` for a source | empty list means "not found" |
| `groups.getById` | `group_id`; `fields=description,members_count,activity,verified` for a source | accepts a numeric id or a screen name |
| `utils.resolveScreenName` | `screen_name` | last resort only: answers `1051` for this app profile, so `users.get`/`groups.getById` are tried first |
| `database.getCities` | `q`, `country_id` (default 1), `count` (capped at 1000) | service key first; a user token answers `1051` |

## Search methods

Q-5 owns the live availability evidence; see the
[Q-5 audit](../audit/q/q-5.md). Search is capped at the first 1000 results by
`offset` (`_SEARCH_CEILING`), the same ceiling VK applies.

| Method | Parameters sent | Notes |
| --- | --- | --- |
| `newsfeed.search` | `q`, `count`, `offset`, `extended=1`, `fields=screen_name,is_closed,type,members_count`, `start_time`/`end_time` when a window is set | global post search; `Source.params["owner_ids"]` is filtered client-side because the method has no owner parameter |
| `groups.search` | `q`, `sort` (default 0), `offset`, `count` (capped at 1000), `type` (`group`/`page`/`event`), `city_id` or `country_id` | personal token only |
| `users.search` | `q`, `offset`, `count` (capped at 1000), `fields=screen_name,city,verified,followers_count,occupation`, `city` or `country` | personal token only |
| `video.search` | `q`, `count`, `offset`, `extended=1` | category `video`, status `mocked` |
| `apps.getCatalog` | `q`, `count`, `offset`, `extended=1`, `platform=web` | category `apps`, status `mocked`; VK limit is 60 requests/minute |
| `market.search` | `q`, `count`, `offset`, `owner_id` (negative community id), `extended=1` | category `market`, status `mocked`; owner is required |

## Search-result categories

`app/services/collection/search_categories.py` (`VK_SEARCH_CATEGORIES`) decides
what a user may run. Only `enabled` categories execute; the rest return a
bounded reason.

| Category | Method | Status | Reason |
| --- | --- | --- | --- |
| `people` | `users.search` | `enabled` | Q-5 live probe (2026-11-17) |
| `video` | `video.search` | `mocked` | `vk_method_profile_unverified` (code 15) |
| `apps` | `apps.getCatalog` | `mocked` | `vk_method_profile_unverified` |
| `market` | `market.search` | `mocked` | `vk_method_profile_unverified` (not granted) |
| `music` | — | `unsupported` | `no_promised_public_search_method` |
| `clips` | — | `unsupported` | `no_promised_public_search_method` |
| `channels` | — | `unsupported` | `partially_represented_by_communities` |

## How availability is decided

The allowlist says what the client can route; it is not a grant. Before every
selected request the policy compares the requested methods with the facts of the
chosen connection (`app/services/social/vk_connections.py`):

- personal token: `user_credentials.meta["vk_method_grants"]` (known method
  names) and `meta["scope"]`;
- service key: `VK_SERVICE_METHOD_GRANTS`, `VK_SERVICE_GRANTED_SCOPES`,
  `VK_SERVICE_METHOD_SCOPES`.

Missing or malformed grants fail closed (`method_grants_unknown`,
`method_not_granted`). OAuth scopes are user-data permissions
(`vkid.personal_info`, `email`, `phone` and the extended set), never API-method
grants — VK binds method access to the application at authorization time, so a
token issued before a grant keeps the old result and the connection must be
re-authorized.

## Not covered here

- The social allowlist excludes private correspondence. The legacy VK collector refuses CHAT and BROADCAST sources and all `messages.*` methods.
- `market.get` and `photos.get` are still built by the
  legacy source collector (`_build_params` for `MARKET`/`ALBUM` sources)
  but are absent from `METHOD_MODES`, so an explicit task connection cannot
  select them.
- `audio.search` exists only as a token-free contract fixture: VK disabled the
  public audio API in 2016 and the category is `unsupported`.

## Checking message history access

In Settings → Connections → ВКонтакте, sign in with VK ID. Expand
«Переписка ВКонтакте» and choose «Проверить и подключить переписку».
Consent is per account and workspace. It permits metadata reads by correspondence
tasks, including all-connected reads. No messages are sent. Disable history here
to stop reads without disconnecting social collection.

The [private reader](../../app/services/communications/vk_transport.py) uses a
single actor-owned VK ID credential. No service key, pasted token without a
verified account identity or fallback to another credential. An explicit social
method restriction blocks this path. All requests use HTTPS POST with credentials
in form data. VK can return content along with metadata. The reader discards
text, attachments and provider error descriptions.

| Method | During consent | During a worker read |
| --- | --- | --- |
| `users.get` | Check token owner, no user IDs supplied | Same |
| `messages.getHistory` | Own dialog only, `peer_id` from verified identity and `count=1` | `peer_id` from each eligible conversation, `count=200`, `rev=0` |
| `messages.getConversations` | Only after the self check passes, `filter=all`, `count=1` | Before history, `filter=all`, `count=200` |

If VK denies access, check both message methods in the app developer cabinet
under «Доступы». Ask VK about eligibility if unavailable. After approval, sign
in again and explicitly reconnect history in each workspace. The
[VK method schema](https://github.com/VKCOM/vk-api-schema/blob/master/messages/methods.json)
lists user and group tokens. This implementation supports personal VK ID only.
A local social `method_unsupported` never contacts VK. A provider denial
such as code 15 does not establish which app setting or account rule caused it.

Activation requires the VK channel constraints from migration 0174. The
[consent service](../../app/services/communications/vk_personal.py) binds the
workspace grant to the actor, account, personal credential and OAuth session.
Hourly renewal preserves the session. A new login, disabling history or
disconnecting the credential invalidates access to prior metadata. A new
grant does not expose records saved under a previous grant.

A run supports up to 200 dialogs, 22 eligible peers, one latest page of 200
messages per peer and 1,000 in-window messages in total. A full page must
reach strictly before the inclusive start or cover the entire history.
A changed head, short page, exceeded bound, lost permission or provider
failure makes the account unavailable. No partial page is ingested. Narrowing
the time window can reduce the peer and history requirements. It cannot
circumvent the dialog limit.

## Live check

`scripts/check_vk_search_capabilities.py` calls the gated methods once
(`count=1`, read-only) with a personal token and prints one bounded verdict per
method:

```bash
VK_ACCESS_TOKEN=... python scripts/check_vk_search_capabilities.py
```

Runtime catalogs show the grants of a concrete connection:
`GET /api/v1/tasks/vk-connections`, `cli task vk-connections`,
`/admin/agent-task/vk-connections`.
