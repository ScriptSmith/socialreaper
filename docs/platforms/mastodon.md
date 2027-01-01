# Mastodon

Collects public data from a Mastodon server: accounts with their statuses,
followers and following; a status with its thread and the accounts that
boosted or favourited it; hashtag timelines and the public timeline; search;
trending hashtags, statuses and links; and the profile directory.

Mastodon is a network of independent servers, called instances. Each one is
its own API host with its own data, settings and rate limits, so a client is
made for one instance and reads what that instance has.

## Credentials

Most public data needs none. The address of the instance is enough.

| Constructor argument | Environment variable |
| --- | --- |
| `instance_url` | `SOCIALREAPER_MASTODON_INSTANCE_URL` |
| `access_token` (optional) | `SOCIALREAPER_MASTODON_ACCESS_TOKEN` |

```python
from socialreaper import Mastodon

masto = Mastodon("https://mastodon.social")
masto = Mastodon("https://mastodon.social", access_token="...")
masto = Mastodon.from_env()
```

A token is free. Create an application in the Development section of your
account's preferences on the instance, or see Mastodon's guide to
[obtaining client app access](https://docs.joinmastodon.org/client/token/).
The module needs only the `read` scope. The token acts as your account on that
instance.

Each request asks for the most its endpoint allows, 40 statuses or 80
accounts, or as few as `limit` needs. The client's `page_size` option sets a
lower cap. Searches always ask for 40, since only the first page can be had
without a token.

A token adds:

- full-text search of statuses (`search_statuses`), on instances that have it
  set up;
- more than the first 40 results of a search;
- looking up statuses and accounts on other servers that the instance has not
  seen (`status(url)`, `search_accounts(..., resolve=True)`);
- reply threads of up to 4,096 statuses, where visitors get 60 replies and 40
  ancestors.

It also gives a separate rate limit for the token, apart from the one shared
by everyone at your IP address.

## Examples

The 200 most recent posts of an account, without replies and boosts:

```python
statuses = masto.account("Mastodon").statuses(exclude=["replies", "reposts"], limit=200)
for status in statuses:
    print(status["created_at"], status["url"], status["favourites_count"])
```

Every reply under a status, from the address of its page:

```python
status = masto.status("https://mastodon.social/@Mastodon/117762358651459689")
for reply in status.conversation():
    print(reply["account"]["acct"], reply["content"])
```

A hashtag timeline saved to CSV, only posts that also carry `#django`:

```python
from socialreaper.tools import write_csv

write_csv(masto.hashtag("python", all=["django"], limit=500), "python-django.csv")
```

Trending hashtags and the newest posts in each, with the hashtag each post
came from:

```python
posts = masto.trending_tags(limit=5).statuses(limit=20).with_parent("hashtag")
for post in posts:
    print(post["hashtag"], post["url"])
```

The accounts that boosted an account's recent posts, asynchronously:

```python
boosters = masto.account("Mastodon").statuses(exclude="reposts", limit=10).reblogged_by()
async for account in boosters:
    print(account["acct"])
```

An account's statuses since a day:

```python
for status in masto.account("Mastodon").statuses(since="2026-11-01"):
    print(status["created_at"], status["url"])
```

Statuses that match a search, which needs a token:

```python
masto = Mastodon("https://mastodon.social", access_token="...")
for status in masto.search_statuses("fediverse has:media after:2026-01-01", limit=100):
    print(status["url"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `account(name)`, `account(id=...)` | accounts (one) |
| `accounts(names)`, `accounts(ids=...)` | accounts |
| `search_accounts(query, resolve=False)`, `directory(local=False, sort="active")` | accounts |
| `status(id_or_url)` | statuses (one) |
| `hashtag(tag, local=, remote=, only_media=, any=, all=, none=)` | statuses |
| `timeline(local=, remote=, only_media=)` | statuses |
| `search_statuses(query, account_id=)`, `trending_statuses()` | statuses |
| `search_hashtags(query, exclude_unreviewed=False)`, `trending_tags()` | hashtags |
| `trending_links()` | links |

| From | Edges |
| --- | --- |
| accounts | `statuses(exclude=, only_media=, pinned=, tagged=, since=)`, `followers()`, `following()` |
| statuses | `replies()`, `conversation()`, `ancestors()`, `reblogged_by()`, `favourited_by()` |
| hashtags | `statuses(...)`, with the parameters of `hashtag()` |
| links | `statuses()` |

An account name is `user` for an account of the instance and `user@host` for
one on another server. A leading `@` and the address of a profile page work
too, and `status()` takes the address of a status. A tab of a profile, such as
`/@user/media`, is refused.

Ids belong to the instance: the same account or status has a different id on
every server, so an id from one instance means nothing to another.
`accounts()` leaves out those that the instance does not know. It takes a request
for each name and one for every 40 ids. Looking up ids that way needs Mastodon 4.3
or newer.
`account(id=...)` skips the lookup request when only its edges are used.
`status(...)` does not, because an id can be that of a boost.

`since` on an account's statuses is inclusive, and a boost counts by when it was
made. The query reads from the newest status back, as
[](../guide/queries.md#date-ranges) explains. It reads up to a day further than
`since` and leaves out what is older, because an instance can get a status from
another server late and then lists it among newer ones. A status that came later than
that still ends the query early. The account's own instance has them all in the order
of their dates. Hashtags and the public timeline have no `since`. They hold statuses
from many servers, so late ones are common, and a day further can take a great many
requests.

Every list of statuses passes `since_id` and `max_id` through, to collect
only statuses newer or older than one you already have. `min_id` gives a
single page, the statuses right after that id.

`replies()` returns the direct replies to a status and `conversation()` every
reply under it, at any depth, as one flat list. `in_reply_to_id` on each names
the status it answers.

For a boost, the edges of a status follow the status that was boosted, since
that is the one with the replies and favourites.

Anything else the API has is reachable with `masto.fetch(path)` and
`masto.paginate(path)`, for example `masto.fetch("api/v2/instance")` or
`masto.paginate("api/v1/accounts/13179/featured_tags")`.

## Limits

- An instance answers from what it has stored. For an account on another
  server, its statuses and followers are the ones that reached this instance,
  which can be a small part of them, while the counts on the account come
  from its own server. Ask the account's own instance for the full lists.
- An empty result does not always mean there is nothing. An account can hide
  its followers and following, and an instance can close its public timeline
  to visitors or to everyone but its moderators. mastodon.social does:
  `timeline()` fails there with `AuthenticationError` without a token and
  returns nothing with one. The setting is at
  `masto.fetch("api/v2/instance")["configuration"]["timelines_access"]`.
  Trends and the directory can be switched off as well.
- Search without a token covers accounts and hashtags, 40 results of each.
  Searching statuses needs a token and an instance with full-text search, and
  finds public posts only of accounts that opted in to being searched.
- A reply thread comes in one response, capped at 60 replies and 20 levels
  for visitors and at 4,096 replies with a token. The cap counts replies at
  every depth, in thread order. `replies()` picks the direct ones out of the
  same response, so it can miss those that come after a long discussion.
- An instance allows 300 requests in 5 minutes for each IP address or token,
  and 300 follow-up pages in 15 minutes. The client sends one request a
  second by default (`min_interval`), reads the rate-limit headers and waits
  when the allowance runs out. A page holds 40 statuses or 80 accounts, so a
  long crawl moves at about 12,000 statuses or 24,000 followers per 15
  minutes.
- Trends and the directory are ordered by activity and change while you page
  through them, so a long crawl can see an item twice or miss one.
- The directory and searches with a token are paged by counting results, and
  only an empty page ends them, which costs one request at the end. A shorter
  page is not taken as the last: a server can allow fewer results than asked
  for, and Mastodon's status search leaves out, after cutting a page, the
  statuses of accounts the token's user blocks or mutes. For that reason a
  status search moves on by the number of statuses it asked for, which is 40,
  rather than the number that came back, which relies on the server allowing
  that many, as Mastodon does. A page whose statuses were all left out ends
  the search early, since nothing else in the answer tells it apart from the
  end.
- A revoked token makes every request fail, including the ones that work
  without a token. A token the instance has never seen is ignored on public
  endpoints, so a mistyped one only shows where a token is needed.
- The streaming API, at `api/v1/streaming`, is not supported. A stream has no end, and
  socialreaper reads a whole response before it returns any of it. Asking for one raises
  `ConfigurationError`. To follow an account, a hashtag or the public timeline, read its
  list again with `since_id` set to the newest status you have.
- Written for Mastodon 4.3 and later. Other servers that copy the API
  (Glitch, Hometown, Pleroma, Akkoma, GoToSocial) should work for the common
  endpoints but are not tested. GoToSocial needs a token for nearly
  everything.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.mastodon.Mastodon
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.mastodon.Accounts
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.mastodon.Statuses
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.mastodon.Tags
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.mastodon.Links
   :members:
   :member-order: bysource
```
