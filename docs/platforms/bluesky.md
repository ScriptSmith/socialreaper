# Bluesky

Collects public data from Bluesky through the AT Protocol's XRPC API:
profiles, an account's posts and reposts, threads and replies, likes, reposts,
quotes, followers and follows, custom feeds, lists, and post and account
search.

Most of it needs no credentials. With a handle and an app password the client
can also read past the first page of a post search or of a long conversation,
the account's home timeline and the account's own likes. The likes of other
accounts [take another request](#the-likes-of-any-account).

## Credentials

None are needed for public data:

```python
from socialreaper import Bluesky

bluesky = Bluesky()
```

For the rest, make an app password at <https://bsky.app/settings/app-passwords>.
It is free and needs no review. It does not need access to direct messages:
nothing here reads them.

| Constructor argument | Environment variable |
| --- | --- |
| `identifier` (optional) | `SOCIALREAPER_BLUESKY_IDENTIFIER` |
| `app_password` (optional) | `SOCIALREAPER_BLUESKY_APP_PASSWORD` |
| `session` (optional) | `SOCIALREAPER_BLUESKY_SESSION` |

```python
bluesky = Bluesky(identifier="alice.bsky.social", app_password="xxxx-xxxx-xxxx-xxxx")
bluesky = Bluesky.from_env()
```

The client does not log in when it is created. It stays anonymous for
everything Bluesky answers anonymously and logs in the first time a call
needs the session. That matters because Bluesky allows an account about ten
logins a day. A script that is run more often than that should keep the
session between runs:

```python
import json, pathlib

store = pathlib.Path("bluesky-session.json")
saved = json.loads(store.read_text()) if store.exists() else None
bluesky = Bluesky.from_env(session=saved)
try:
    ...
finally:
    if bluesky.session:
        store.write_text(json.dumps(bluesky.session))
```

`bluesky.session` holds the session's tokens once the client has logged in.
Its access token lasts two hours and is renewed without a new login for 90
days. Each renewal also replaces the refresh token, which is why the session
is saved again at the end of every run, one that failed included. Whoever has
the session can act as the account, so store it like a password.

The command line makes a new client on every run, so each run that needs the
session logs in again, and it does not save the session it makes. That is
fine for a few runs a day. For more, give it a session saved from Python in
`SOCIALREAPER_BLUESKY_SESSION`:

```sh
SOCIALREAPER_BLUESKY_SESSION="$(cat bluesky-session.json)" socialreaper bluesky timeline --limit 100
```

A saved session does not last long this way. Once its access token has run
out, which takes two hours, each run renews it and does not save what it gets
back, and Bluesky honours the old refresh token for only two hours after its
first use. From then on a run logs in again if it also has the app password,
and fails without it. Save a new session from Python when that happens. A job
that runs often all day should be a Python script that keeps its session as
above.

The command line also accepts `--session`, but don't pass a session that way:
while a command runs, other users of the machine can read its arguments, and
the session lets whoever holds it act as the account. They can't read its
environment, so the variable is safe.

An account that Bluesky does not host logs in at its own server:
`Bluesky(identifier, app_password, service="https://pds.example.com")`.

## Examples

An account's 50 most recent posts, without its replies:

```python
for item in bluesky.profile("bsky.app").posts(exclude="replies", limit=50):
    post = item["post"]
    print(post["record"]["createdAt"], post["likeCount"], post["record"]["text"])
```

Items of a feed wrap the post, as the API returns them. `item["reason"]` is
there when the account reposted somebody else's post, and `item["reply"]`
when the post answers another.

What an account has posted and reposted since a day:

```python
for item in bluesky.profile("bsky.app").posts(since="2026-11-01"):
    print(item["post"]["uri"])
```

Who liked a post, saved to CSV:

```python
from socialreaper.tools import write_csv

likes = bluesky.post("https://bsky.app/profile/atproto.com/post/3n3uoteu65s2m").likes()
write_csv(likes, "likes.csv")
```

The replies to each of an account's recent posts, with the post each one
answers:

```python
replies = bluesky.profile("atproto.com").posts(limit=20).replies().with_parent("answers")
for reply in replies:
    print(reply["answers"], reply["post"]["author"]["handle"], reply["post"]["record"]["text"])
```

The replies in the thread of a post, at any depth, which for a busy post needs
credentials:

```python
post = bluesky.post("https://bsky.app/profile/bsky.app/post/3n4xmoj7k2c26")
for reply in post.conversation():
    print(reply["record"]["reply"]["parent"]["uri"], reply["record"]["text"])
```

A search, a month at a time, asynchronously:

```python
async for post in bluesky.search("atproto", language="en", since="2026-11-01", until="2026-12-01"):
    print(post["author"]["handle"], post["record"]["text"])
```

### The likes of any account

`likes()` on a profile is for your own account, and raises `NotFoundError` for
any other. Bluesky's app hides what other people like, but likes are public
records, and the server that hosts an account gives them to anyone. Look up the
account's DID and its server, then list the records:

```python
did = bluesky.profile("bsky.app").one()["did"]
document = bluesky.fetch(f"https://plc.directory/{did}")
server = next(s["serviceEndpoint"] for s in document["service"] if s["id"].endswith("#atproto_pds"))

likes = bluesky.paginate(
    f"{server}/xrpc/com.atproto.repo.listRecords",
    params={"repo": did, "collection": "app.bsky.feed.like"},
    limit=250,
)
uris = [like["value"]["subject"]["uri"] for like in likes]
posts = bluesky.posts(uri for uri in uris if "/app.bsky.feed.post/" in uri)
for post in posts:
    print(post["author"]["handle"], post["record"]["text"])
```

The newest like comes first. A record has only the address of what was liked and
the date, so `posts()` looks the posts up, 25 to a request. Custom feeds can be
liked too, and the example leaves those out.

`plc.directory` has the accounts whose DID starts with `did:plc:`, which is nearly
all of them. For one like `did:web:example.com`, fetch
`https://example.com/.well-known/did.json` in its place.

## Methods

| Starting point | Returns |
| --- | --- |
| `profile(actor)`, `profiles(actors)` | profiles |
| `search_profiles(query)` | profiles |
| `post(post)`, `posts(posts)` | posts |
| `search(query, sort=, since=, until=, author=, mentions=, language=, domain=, url=, tag=)` | posts |
| `timeline(since=)` (needs credentials) | posts, as feed items |
| `feed(feed)` | feeds |
| `list(list)` | lists |

| From | Edges |
| --- | --- |
| profiles | `posts(exclude=, filter=, include_pins=, since=)`, `followers()`, `following()`, `lists()`, `feeds()`, `likes()` (own account, needs credentials) |
| posts | `replies()`, `conversation()`, `thread()`, `likes()`, `reposts()`, `quotes()` |
| feeds | `posts()` |
| lists | `members()`, `posts(since=)` |

`since` is inclusive. `search()` also takes `until`, which is not. On `posts()` and
`timeline()` a query with `since` reads from the newest item and stops at the first
older one, as [](../guide/queries.md#date-ranges) explains. A repost counts by when
it was made, which is in `item["reason"]["indexedAt"]`. A post counts by its own
date, or by when Bluesky got it if that is earlier, so posts that were imported with
their old dates are old. With `include_pins=True` the pinned post comes whatever its
age.

`replies()` gives the direct replies to a post, and `conversation()` those at any
depth in its thread as one flat list, newest first. The items of `conversation()` are
bare posts, as those of a search are, and `reply["record"]["reply"]` has the
addresses of the post that each one answers and of the first post.

`conversation()` is for the first post of a thread. On a reply it raises
`NotFoundError`, which names the first post. An account's posts can include
replies, and `exclude="replies"` leaves in those that the account reposted, so
go past them with `skip_errors()`:

```python
posts = bluesky.profile("atproto.com").posts(exclude="replies", limit=20)
replies = posts.conversation().skip_errors()
```

An account is named by its handle (`bsky.app` or `@bsky.app`), its DID
(`did:plc:...`) or its bsky.app profile URL. A post, feed or list is named by
its bsky.app URL or its `at://` URI. Handles change and DIDs do not, so the
client turns a handle inside a URL or URI into the DID once and uses that.

Other apps for Bluesky, such as deer.social, have the same accounts and posts at
the same paths, so a URL on any site with those paths works. The client reads
only the path and sends nothing to that site. Where an account is expected, as in
`profile()` and in `search(author=...)`, the URL or URI of a post, a feed or a
list raises `ConfigurationError`.

`profile(...)`, `post(...)`, `feed(...)` and `list(...)` skip their own lookup
when only their edges are used. For that reason `with_parent()` on an edge of
`profile(...)` adds the account as it was given, which may be a handle; give
`profile()` the DID to have DIDs there.

Everything else in the API is reachable by method name:

```python
bluesky.fetch(
    "app.bsky.graph.getRelationships", params={"actor": "bsky.app", "others": ["atproto.com"]}
)
bluesky.paginate("app.bsky.graph.getActorStarterPacks", params={"actor": "bsky.app"})
bluesky.call("app.bsky.feed.getPostVersions", uri="at://...")
```

`operations()` lists what `call()` knows, from the description Bluesky
publishes at <https://endpoints.bsky.app>. A method that Bluesky refuses
without a session is sent again through the session when there are
credentials, and goes that way from then on. A full URL is sent to the host it
names, with the session's token only if that host is the account's service.

`Bluesky(base_url=...)`, for a proxy or a mock server, replaces the address of
the public API, `https://public.api.bsky.app/xrpc`. Post search always goes to
`https://api.bsky.app/xrpc`, because the public API refuses it, and what needs a
session goes to `service`.

## Limits

- **Search without credentials stops after one page.** Bluesky answers the
  first page of a post search anonymously, 100 posts at most, and refuses the
  next. The query then raises `AuthenticationError` after the posts it did
  get. With credentials the client logs in at that point and continues. Even
  then Bluesky does not promise that a search can be followed to its last
  result, so collect a long period one stretch at a time with `since` and
  `until`. `conversation()` is a search too, and stops after one page in the
  same way.
- **Replies are cut at about 200.** `replies()` and `thread()` read a post's
  thread in one response, and Bluesky shortens that response for busy posts
  without saying so. Compare with the post's `replyCount`, which counts direct
  replies. `conversation()` goes on past that, but it can lack some
  replies that the thread shows, and have some that the thread does not, so for
  a post with few replies use `replies()` or `thread()`. Its direct replies can
  also be far fewer than `replyCount`, as Bluesky finds some that it does not
  show.
- A reply that was deleted or is blocked appears in `replies()` as a stub with a
  `uri` and no `post`, and steps chained after it, such as `.replies()` or
  `.likes()`, pass over it. `conversation()` leaves such replies out.
- **Other lists come 100 to a page**: likes, reposts, quotes, followers,
  follows, feeds and list members. A page can be short or empty before the
  end; the client goes on until Bluesky stops handing out a cursor.
- **Rate limits.** The account's service allows 3,000 requests in five
  minutes and says so in its response headers, which the client reads and
  waits on. The public servers send no such headers; Bluesky calls their
  limits generous. The main one caches each answer for about 30 seconds, so
  a count can lag by that much.
- **About ten logins a day** per account, by Bluesky's response headers (its
  documentation says more). Running out raises
  `QuotaExceededError`; public data stays readable meanwhile.
- Posts can be edited. An edited post has `editedAt`.
- A profile, post, feed or list that does not exist raises `NotFoundError`
  for a single lookup and is left out of `profiles()` and `posts()`. So does
  an account that Bluesky has suspended or that its owner has deactivated.
  If that happens to the account the credentials belong to, its requests
  raise `AuthenticationError` instead, which `skip_errors()` never skips.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.bluesky.Bluesky
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.bluesky.Profiles
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.bluesky.Posts
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.bluesky.Feeds
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.bluesky.Lists
   :members:
   :member-order: bysource
```
