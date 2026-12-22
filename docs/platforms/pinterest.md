# Pinterest

Read this before using the module:

- It reads your own account only. Pinterest API v5 returns the profile,
  boards, board sections and pins of the account that owns the access token.
  Other accounts' boards and pins, public ones included, are answered with
  404 "Board not found" or "Pin not found" as if they did not exist, and there
  is no open search of public pins. socialreaper 1.x read other people's
  public boards and pins through API v1, which Pinterest has retired.
- Trending keywords are the exception: `trending_keywords()` reads what people
  search for on Pinterest as a whole, by region.
- Newer applications are restricted further. An application registered on
  or after 14 September 2026 gets 403 `PINNER_DATA_ACCESS_DENIED` when it reads
  the boards or pins of a personal account, the token owner's own included.
  Business accounts are not affected.

## Credentials

Pinterest's [Connect app](https://developers.pinterest.com/docs/getting-started/connect-app/)
guide explains how to register an application, which Pinterest reviews by
hand. Once it is approved, get an access token in one of two ways:

- A "production limited" test token, generated on the application's page as
  described under
  [Quickstart tools](https://developers.pinterest.com/docs/developer-tools/quickstart-tools/).
  Pinterest's documentation says it has the three scopes below and lasts 24
  hours.
- A token from the OAuth flow in
  [Set up authentication and authorization](https://developers.pinterest.com/docs/getting-started/set-up-authentication-and-authorization/).
  It lasts 30 days.

| Constructor argument | Environment variable |
| --- | --- |
| `access_token` | `SOCIALREAPER_PINTEREST_ACCESS_TOKEN` |

```python
from socialreaper import Pinterest

pinterest = Pinterest(access_token="pina_...")
pinterest = Pinterest.from_env()
```

The token needs these scopes:

| Scope | For |
| --- | --- |
| `user_accounts:read` | `me()`, `trending_keywords()` |
| `boards:read` | `boards()`, `board()`, `sections()` |
| `pins:read` | `pins()`, `pin()`, and the pins of boards and sections |

`boards:read_secret` and `pins:read_secret` are optional. They add secret
boards and their pins, and Pinterest's search of your own pins and boards
(`search/pins`, `search/boards`) needs them. Test tokens do not have them.
Pinterest does not refuse `boards(privacy="SECRET")` without them.

Easy to miss:

- Pinterest wants a business account (free; a personal account can be
  converted). For applications registered on or after 14 September 2026, a
  personal account cannot even read its own boards and pins.
- The client uses the token as it is and does not renew it. An expired token
  raises `AuthenticationError`, and Pinterest gives the same answer for an
  expired, a revoked and a mistyped token.
- The client talks to the production API. `Pinterest(access_token="...",
  sandbox=True)` talks to Pinterest's sandbox instead, which needs a sandbox
  token, generated on the same page, and only sees boards and pins created in
  the sandbox. The two kinds of token are not interchangeable: the sandbox
  answers a production token with "Authentication failed".

### Trial and Standard access

Trial access is the level Pinterest gives an application when it approves
it. Pinterest's documentation gives it no end date and charges no fee, so it
is not a trial period in the usual sense. It uses the real production API and
reads the same data as Standard access. The differences are that Trial access
is limited to 1,000 requests a day for the whole application, and that boards
and pins it creates are visible only to their creator. socialreaper creates
nothing, so only the daily limit matters.

Standard access is a second review, requested with the Upgrade button on the
application. Pinterest asks for a video of the application going through its
OAuth flow, and in return counts limits per minute for each user. It is meant
for applications that other people sign in to. It does not open up other
accounts' data either. See
[Understanding our access tiers](https://developers.pinterest.com/docs/key-concepts/access-tiers/).

## Examples

The account, and whether it is a business account:

```python
me = pinterest.me().one()
print(me["username"], me["account_type"], me["pin_count"])
```

Up to 100 pins from each public board:

```python
for pin in pinterest.boards(privacy="PUBLIC").pins(limit=100):
    print(pin["board_id"], pin["title"], pin["link"])
```

The sections of one board, and the pins in each:

```python
board = pinterest.board("549755885175")
for section in board.sections():
    print(section["id"], section["name"])
for pin in board.sections().pins():
    print(pin["board_section_id"], pin["title"])
```

Search terms that are growing in Great Britain and Ireland:

```python
for trend in pinterest.trending_keywords("GB+IE", "growing", limit=10):
    print(trend["keyword"], trend["pct_growth_wow"], trend["pct_growth_yoy"])
```

Every pin of the account with its 90-day and lifetime metrics, asynchronously:

```python
async for pin in pinterest.boards().pins(metrics=True):
    print(pin["id"], pin["pin_metrics"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `me()` | the account, as one item |
| `boards(privacy=None)`, `board(id)` | boards |
| `pins(filter=None, creative_types=None, include_protected=False, metrics=False)`, `pin(id, metrics=False)` | pins |
| `trending_keywords(region="US", trend_type="growing")` | trending keywords |

| From | Edges |
| --- | --- |
| boards | `pins(creative_types=None, metrics=False)`, `sections()` |
| sections | `pins()` |

Boards and pins are named by their numeric ids, as the API returns them. A pin
can also be given as its address, `https://www.pinterest.com/pin/<id>/`, on the
Pinterest of any country. A `pin.it` link and the address of a board have no id
in them and are refused; `boards()` returns the ids of boards. `board(id)` skips
the lookup request when only its edges are used.

Pinterest describes a section with an `id` and a `name` only. Each section
returned here also has a `board_id`, which the module adds because a
section's pins cannot be requested without it. Every other item is passed
through as the API returns it.

`pins()` can leave pins out: on 17 December 2026 it returned 6 of an
account's 7 pins, while `boards().pins()` returned all 7. To be sure of
getting every pin, go through the boards.

`pin_metrics` is null for pins that the account saved from someone else.

## The rest of the API

Everything else in v5 is reachable by operation id through Pinterest's
[OpenAPI description](https://github.com/pinterest/api-description), which the
client downloads on first use and caches:

```python
for group in pinterest.call("trends_featured_topics/list", region="US"):
    print(group["interest"], [topic["title"] for topic in group["trends"]])

# What there is to call
pinterest.operations("analytics")

# Any list endpoint, by path
pinterest.paginate("user_account/followers", limit=50)
pinterest.fetch(
    "user_account/analytics", params={"start_date": "2026-11-01", "end_date": "2026-11-30"}
)
```

The description also lists operations that most applications may not call.
`search_partner_pins`, the only search of public pins, is a restricted
feature that Pinterest grants on request, and raises `ForbiddenError` until
then.

The description says to join the values of `domains` with commas, yet marks
the parameter as one that is repeated. If a list does not work in `call()`,
pass one comma-separated string. `creative_types` works either way.

## Limits

- Pinterest documents Trial access as 1,000 requests a day for the whole
  application, and Standard access as per-minute limits for each user. Lists
  are requested 250 items at a time, the most v5 allows, unless `limit` is
  smaller.
- Each answer has rate-limit headers such as
  `x-ratelimit-limit: 100, 100;w=1;name="safety_net_app_id_user_id", 1000;w=60;name="org_read_app_id_user_id"`,
  `x-ratelimit-remaining: 99` and `x-ratelimit-reset: 1`. The client reads the
  remaining count and the seconds until the reset, and waits when a window
  is used up. On 17 December 2026, for an application with Trial access,
  these headers showed only per-second and per-minute windows (100 a second
  overall; 1,000 a minute for the account, boards and pins; 60 a minute for
  trends and analytics) and nothing about a daily allowance.
- A throttled request whose window resets more than an hour later is taken
  to be a used-up daily allowance, and raises `QuotaExceededError` without
  waiting.
- `PINNER_DATA_ACCESS_DENIED` raises `ForbiddenError` and is not retried.
  Pinterest's remedy is to convert the account to a business account, or to
  ask a Pinterest account manager for "Pinner data access".
- A missing scope or a restricted feature is a 401 with code 3, which
  raises `ForbiddenError`. The message names the missing scopes.
- A board or pin that does not exist, or that belongs to another account,
  raises `NotFoundError`. On a chain such as `boards().pins()`,
  `.skip_errors()` carries on with the next board.
- `code` on an error is Pinterest's own number, not the HTTP status: 1 for a
  bad parameter, 2 for a bad token, 3 for a missing scope or feature, 8 for a
  rate limit, 40 for a board that cannot be found and 50 for a pin. The
  request id that Pinterest's support asks for is in
  `error.response.headers["x-pinterest-rid"]`.
- A video pin's `media.video_url` is null unless Pinterest has granted the
  application access to video URLs.

## Checked against the live API

On 17 December 2026 the module was run against api.pinterest.com with a
"production limited" test token of an application with Trial access, for a
business account. That covers `me()`, `boards()`, `board()`, `pins()`,
`pin()`, the pins and sections of boards, `trending_keywords()`, `call` and
`paginate`, pagination with bookmarks, and the answers to a missing board or
pin, another account's public board and pin, a bad parameter, a missing
scope (`search/pins`, `search/boards`), the restricted public pin search, and
a production token sent to the sandbox. Account analytics, followers and
featured trend topics also answered.

The account had no board sections, so section pins were only checked against
an empty list. Not checked live: OAuth tokens, secret boards, video pins, a
personal account, an exhausted daily allowance and a throttled request.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.pinterest.Pinterest
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.pinterest.Boards
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.pinterest.Sections
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.pinterest.Pins
   :members:
   :member-order: bysource
```
