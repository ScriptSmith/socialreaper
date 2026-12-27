# Kick

Collects public data from Kick's public API: channels, users, categories, and
the livestreams that are on air.

That is all the public API has to read. Chat messages are only delivered to
webhooks, and there are no past broadcasts, clips, followers or follower
counts, and no search for channels. Kick has said that the endpoints its own
website uses (`kick.com/api/...`) are internal and not for other applications,
so this module does not touch them.

## Credentials

Create an app, as Kick's
[App Setup](https://docs.kick.com/getting-started/kick-apps-setup) guide
describes. It is free and needs no review, but the account must have
two-factor authentication turned on. Any redirect URL will do, for example
`http://localhost`. The app's client id and client secret go here:

| Constructor argument | Environment variable |
| --- | --- |
| `client_id` | `SOCIALREAPER_KICK_CLIENT_ID` |
| `client_secret` | `SOCIALREAPER_KICK_CLIENT_SECRET` |
| `access_token` (optional) | `SOCIALREAPER_KICK_ACCESS_TOKEN` |

```python
from socialreaper import Kick

kick = Kick(client_id="...", client_secret="...")
kick = Kick.from_env()
```

The client trades the id and secret for an app access token on first use. The
token lasts 60 days, and the client gets a new one when it expires or is
rejected. To use a token you already have, pass `access_token` on its own; it
is used as it is and not renewed. A user token reads nothing more about other
people's channels. It adds the token owner's own email address, stream key,
channel rewards and KICKs leaderboard, which have no methods here but can be
read with `fetch()`.

## Examples

Whether a channel is on air, and what it is streaming:

```python
channel = kick.channel("kick").one()
print(channel["stream"]["is_live"], channel["stream_title"], channel["category"]["name"])
```

The livestreams in every category whose name starts with "chess", with the
category each one came from:

```python
streams = kick.categories("chess").livestreams(limit=20).with_parent("category_id")
for stream in streams:
    print(stream["category"]["name"], stream["channel"]["slug"], stream["viewer_count"])
```

Every English-language livestream in one category, saved to CSV:

```python
from socialreaper.tools import write_csv

write_csv(kick.livestreams(category_id=15, language="en"), "just-chatting.csv")
```

The channels behind some livestreams, with their subscriber counts,
asynchronously. Fifty channels are looked up per request:

```python
async for channel in kick.livestreams(language="de", limit=200).channels():
    print(channel["slug"], channel["active_subscribers_count"])
```

Everything on air, most watched first. Kick lists livestreams in the order
they started, so this reads the whole list (one request per 1,000 livestreams)
and sorts it afterwards:

```python
ranked = sorted(kick.livestreams(), key=lambda stream: stream["viewer_count"], reverse=True)
```

## Methods

| Starting point | Returns |
| --- | --- |
| `channel(slug)`, `channel(id=...)`, `channels(slugs, ids=...)` | channels |
| `user(id)`, `users(ids)` | users |
| `category(id)`, `categories(name, ids=...)` | categories |
| `livestreams(category_id=, language=, broadcaster_user_id=)` | livestreams |
| `livestream_stats()` | one item, `{"total_count": ...}` |

| From | Edges |
| --- | --- |
| channels | `users()`, `livestreams()`, `categories()` |
| users | `channels()`, `livestreams()` |
| livestreams | `channels()`, `users()`, `categories()` |
| categories | `livestreams(language=)` |

A channel is named by its slug, with or without an `@`, or by its address,
`https://kick.com/<slug>`. Users and categories are named by their ids, which
are not in any address. `categories(name)` finds the id of a category.

A channel and its user are two views of one account: a channel's
`broadcaster_user_id` is its user's `user_id`. Ids are user ids throughout;
`channel(id=...)` and `channels(ids=...)` take the broadcaster's. Users cannot
be looked up by name, so to get from a name to a user start from the channel:
`kick.channel("kick").users()`.

`channel(id=...)`, `user(id)` and `category(id)` skip their own lookup request
when only their edges are used. Edges from several items look them up
together: 50 channels or users, 100 livestreams or 25 categories per request.

`categories()` and `livestreams()` take `limit`, the most items to return.
Each request asks for as many as `limit` needs, up to 1,000. The client's
`page_size` option sets a lower cap.

### Other endpoints

`fetch()` and `paginate()` take paths as Kick's documentation writes them, and
`call()` takes an operation from Kick's
[Swagger description](https://api.kick.com/swagger/doc.json). The description
has no operation ids, so operations are named by method and path:

```python
kick.fetch("/public/v1/livestreams", params={"sort": "viewer_count", "limit": 100})
kick.paginate("/public/v2/categories", params={"name": "chess", "limit": 100})
kick.call("GET /public/v2/livestreams", category_id=[15, 68], limit=500)
kick.operations("livestreams")
```

The first line is the deprecated version 1 list of livestreams. It returns at
most 100 and has no pages, but it is the only endpoint that sorts by viewers.
`/public/v1/categories/{id}`, also deprecated, is the only one that returns a
category's `viewer_count`. Kick has not said when either will be removed.

The description declares some list parameters as comma-separated, which the
server rejects. `call()` sends lists as repeated parameters instead. The
`limit` argument of `call()` is the most items to return; requests made
through it use Kick's default page size.

`paginate()` follows Kick's cursors. The deprecated version 1 category search
(`/public/v1/categories?q=...`) numbers its pages instead, so ask for each
`page` yourself with `fetch()`.

## Limits

- Kick does not publish its rate limits and its responses do not report them.
  The client leaves one second between requests by default; pass
  `min_interval` to change that. If Kick answers 429 the client waits for the
  time in `Retry-After` when there is one, and otherwise 5 seconds, then 10,
  doubling each time.
- Livestreams are listed longest-running first, and there is no other order.
  Streams that end while the list is being read drop out and new ones are
  added at the end. Viewer counts are as of the request that returned them.
- One request filters livestreams by at most 25 categories. Given more,
  `livestreams(category_id=...)` asks for them 25 at a time, and each group's
  livestreams come after the group before's, so the list as a whole is not
  longest-running first. With a `limit`, the later groups may never be asked
  for.
- `categories(name)` matches the start of a name, ignoring case: `"chess"`
  finds "Chess Arena" but `"chatting"` does not find "Just Chatting". Kick also
  has a `tag` filter, which can be passed as
  `categories(params={"tag": "..."})`. What it matches is not documented, and when
  tried it returned categories that do not list the tag.
- A channel, user or category that does not exist is left out of lookups of
  several and raises `NotFoundError` for a single lookup. Kick returns lookups
  in its own order, not the order asked for.
- A channel that is off air has placeholders, not nulls: a `stream.start_time`
  of `0001-01-01T00:00:00Z`, a category with id `0`, and empty strings.
- With an app token, `stream.url`, `stream.key` and a user's `email` are empty.
  Kick answers an app token with 401 on the endpoints that need a user token
  (KICKs, channel rewards, ads); the client raises `ForbiddenError` for those.

## Checked against the live API

On 17 December 2026 the module was run against the live API with an app's id
and secret. That covers channels and users by name and id, categories,
livestreams and what follows from them, the statistics, and the answers for a
channel, a user and a category that do not exist.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.kick.Kick
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.kick.Channels
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.kick.Users
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.kick.Livestreams
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.kick.Categories
   :members:
   :member-order: bysource
```
