# Threads

Collects from Meta's Threads API: the token owner's profile, posts, replies,
mentions and insights, the replies and conversations under posts, keyword and
topic tag search, public profiles and their posts, and embed codes.

Read this before using the module:

- Without App Review a token reads little that is not its owner's. Review is
  per permission, and a personal app has none. Such a token reads:
  - its owner's profile, posts, replies and insights;
  - the replies and conversations under its owner's posts;
  - mentions of its owner, but only those made by the app's other testers;
  - search results from its owner's own posts only;
  - the profiles and posts of four Meta accounts: `meta`, `threads`,
    `instagram` and `facebook`;
  - a post by id only if one of the app's testers wrote it;
  - embed codes for any public post or profile (these need no token at all).
- Other people's public posts, public search and other public profiles need
  an app that has passed Meta's App Review for the permission concerned.
  Review needs a verified business, a published app with a privacy policy, and
  a written use case and screen recording for each permission.
- Some things are not in the API at all: follower lists, likes, another
  user's replies, like and repost counts on other people's posts, and looking
  a post up by its URL.
- This module has been checked against the live API only in part. The token
  available when it was written had expired, so only the embed endpoint and
  the error answers for bad tokens, missing resources and bad parameters were
  verified. The rest follows Meta's documentation, its sample app and its
  Postman collection, and the test recordings for it were written by hand.

## Credentials

Create an app with the Threads use case and get a user access token through
its OAuth flow, as Meta's
[Get started](https://developers.facebook.com/documentation/threads/get-started)
and [Get access tokens](https://developers.facebook.com/documentation/threads/get-started/get-access-tokens-and-permissions)
pages describe. It is free. Easy to miss:

- The app id and secret to use are the Threads ones from the use case's
  settings, not the app's main id and secret.
- The redirect URL must be HTTPS, and not `localhost`.
- Add yourself as a Threads tester in the use case's settings, then accept the
  invitation in the Threads app or website under Settings, Account, Website
  permissions.
- The token from the OAuth flow lasts an hour. Exchange it for a long-lived
  one, which lasts 60 days.

The permissions that reading uses are `threads_basic` (always),
`threads_read_replies`, `threads_manage_insights`, `threads_manage_mentions`,
`threads_keyword_search` and `threads_profile_discovery`.

| Constructor argument | Environment variable |
| --- | --- |
| `access_token` | `SOCIALREAPER_THREADS_ACCESS_TOKEN` |

```python
from socialreaper import Threads

threads = Threads(access_token="...")
threads = Threads.from_env()
```

The token is sent as an `Authorization: Bearer` header, and only to Meta's
Threads hosts. It is not renewed for you. `threads.refresh_token()` trades a
token that is at least a day old and not yet expired for one that lasts
another 60 days, returns the API's answer with the new token for you to
store, and switches the client to it. A token left for 60 days without a
refresh is dead, and you go through the OAuth flow again.

`Threads(access_token, api_version="v1.0", base_url="https://graph.threads.com")`
are the defaults. Meta serves the same API at `https://graph.threads.net`.

The client takes no app id or secret. They would add trending topics
(`trending_topics`, which wants an app token), inspecting a token
(`debug_token`) and the exchange for a long-lived token.

## Examples

Your 50 most recent posts with the conversation under each:

```python
replies = threads.me().posts(limit=50).conversation().with_parent("thread_id")
for reply in replies:
    print(reply["thread_id"], reply.get("username"), reply.get("text"))
```

Posts from November that mention you, saved to CSV:

```python
from socialreaper.tools import write_csv

mentions = threads.me().mentions(since="2026-11-01", until="2026-12-01")
write_csv(mentions, "mentions.csv")
```

A public profile and its latest posts:

```python
profile = threads.profile("meta").one()
print(profile["name"], profile["follower_count"])
for post in threads.profile("meta").posts(limit=20):
    print(post["timestamp"], post.get("text"))
```

Recent posts under a topic tag, asynchronously, with the direct replies to
each. `skip_errors()` carries on past a post whose replies the token may not
read:

```python
posts = threads.search("photography", mode="tag", type="recent", limit=100)
async for reply in posts.replies(limit=20).skip_errors():
    print(reply.get("username"), reply.get("text"))
```

Metrics for your account and for one post:

```python
for metric in threads.me().insights(since="2026-11-01", until="2026-12-01"):
    print(metric["name"], metric.get("total_value") or metric.get("values"))
for metric in threads.post("17890000000000001").insights():
    print(metric["name"], metric["values"][0]["value"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `me()` | users (the token owner) |
| `post(id)` | posts |
| `search(query, type="top", mode="keyword", media_type=, author=, since=, until=)` | posts |
| `profile(username)`, `profiles(usernames)` | profiles |
| `oembed(url, max_width=, theme=)` | one embed object |

| From | Edges |
| --- | --- |
| users | `posts()`, `replies()`, `mentions()`, `insights()` |
| posts | `replies(order="desc")`, `conversation(order="desc")`, `insights()` |
| profiles | `posts()` |

A profile is named by its username, with or without the `@`, or by its address,
`https://www.threads.com/@<username>`. A post is named by its id only.

`me()` and `profile(username)` skip their own request when only an edge is
used, and so does `post(id)`. For that reason `with_parent()` on an edge of
`me()` adds `"me"`, not the user's numeric id, which the API sends only when
the user is looked up: `threads.me().one()["id"]`.

`profiles(usernames)` looks up every profile first, one request each, and leaves
out those that are not found. These requests count towards the 1,000 lookups a
day, as those of `posts()` do.

The API returns only `id` unless fields are asked for, so each method asks
for a default set: `POST_FIELDS` for lists of posts, `POST_OR_REPLY_FIELDS`
for one post and for search, `REPLY_FIELDS` and `OWN_REPLY_FIELDS` for
replies, and `USER_FIELDS` for `me()`. Pass `fields=[...]` to ask for others, such as
`poll_attachment`, `owner`, `is_verified` or `text_attachment`. Which fields
an endpoint accepts differs from one to the next; Meta's
[reference](https://developers.facebook.com/documentation/threads/reference)
lists them. A field that does not apply to an item is left out of it, so
items in one list can have different keys. A reply by a private account has
no `username` or `permalink`.

`limit` is the most items to return. The API's page size, which it also calls
`limit`, is set from it, up to 100, and the client's `page_size` option can
lower it.

For anything else there are `threads.fetch(path)` and
`threads.paginate(path)`, for example
`threads.paginate("me/ghost_posts", params={"fields": "id,text,ghost_post_status"})`.
Paging links in what they return lose the access token, which the API can
put in them.

## Limits

- An app may make `4800 x impressions` calls for a user in any 24 hours,
  where impressions is how often that user's posts were shown in the same
  period, counted as at least 10. That is 48,000 calls at the least.
- Search allows 2,200 queries per user in any 24 hours, across every app the
  user has authorised. A search with no results is not counted. Profile
  lookups and profile posts share 1,000 requests per user in any 24 hours.
  When the API refuses one of these without saying how long to wait, the
  client raises `QuotaExceededError` and does not retry.
- Meta documents an `X-Business-Use-Case-Usage` header that says how long a
  throttled app has to wait. The client waits that long when it is there, and
  otherwise backs off and tries a few times. No throttled answer could be
  captured for this module, so this follows the documentation only.
- The HTTP status says little: nearly every failure is a 400. Errors are
  classified by Meta's error code instead. Code 190 is a bad or expired token
  (`AuthenticationError`), 10 and the 200s a missing permission or review
  (`ForbiddenError`), 24 and 100 with subcode 33 something that does not exist
  or that the token may not see (`NotFoundError`), other 100s a bad parameter.
  A mistyped path or version in `fetch()` is answered with code 190, "Invalid
  OAuth 2.0 Access Token", as if the token were at fault.
- Embed codes: 1,000 requests an hour.
- Posts are identified by a numeric media id. The shortcode in a post's
  address cannot be turned into one through the API.
- Times go to the API as Unix seconds. `since` cannot be earlier than
  2023-07-05, and insights do not go back past 2024-04-13.
- Media and profile picture addresses point at Meta's content servers and
  look like the signed, temporary kind. Download what you need to keep.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.threads.Threads
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.threads.Users
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.threads.Posts
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.threads.Profiles
   :members:
   :member-order: bysource

.. autodata:: socialreaper.platforms.threads.POST_FIELDS

.. autodata:: socialreaper.platforms.threads.POST_OR_REPLY_FIELDS

.. autodata:: socialreaper.platforms.threads.REPLY_FIELDS

.. autodata:: socialreaper.platforms.threads.OWN_REPLY_FIELDS

.. autodata:: socialreaper.platforms.threads.USER_FIELDS

.. autodata:: socialreaper.platforms.threads.POST_METRICS

.. autodata:: socialreaper.platforms.threads.USER_METRICS
```
