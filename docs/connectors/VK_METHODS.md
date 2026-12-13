# VK API methods used by the project

A reference of the VK API methods this repository actually calls, the token each
one needs and the parameters the client sends. **The code is the source of
truth**; this page mirrors it. When they disagree, code wins — fix the page in
the same change that touches a method, a parameter or `METHOD_MODES`.

Every request adds `access_token` and `v` (from `Platform.params.api_version`,
default `5.199`). Parameters below are listed without those two.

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

- The full VK API surface. Only the methods above are implemented.
- `market.get`, `photos.get` and `messages.getHistory` are still built by the
  legacy source collector (`_build_params` for `MARKET`/`ALBUM`/`CHAT` sources)
  but are absent from `METHOD_MODES`, so an explicit task connection cannot
  select them.
- `audio.search` exists only as a token-free contract fixture: VK disabled the
  public audio API in 2016 and the category is `unsupported`.

## Checking message history access

Check the application's access to `messages.getHistory` in the VK developer
cabinet before reconnecting the intended account. If the method is unavailable,
ask VK whether that application and account type are eligible. The
[VK method schema](https://github.com/VKCOM/vk-api-schema/blob/master/messages/methods.json)
lists user and group tokens. This alone cannot establish access for a specific app.

A local `method_unsupported` result stops before contacting VK. It provides no
provider verdict. The workspace metadata reader in
[`vk_history.py`](../../app/services/communications/vk_history.py) requires a verified
`history_metadata` connection, a fresh grant and an installed reader.
There is no default live history transport. Never manufacture a grant from a
profile scope or a successful self lookup.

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
