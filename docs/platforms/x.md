# X

Collects public data from X (formerly Twitter) through API v2: users, the
posts on a user's timeline, single posts, and search over the last 7 days or
the full archive.

Likes, bookmarks, home timelines and direct messages are not available: X
only gives them to a token that the account's owner has granted. Mentions,
quotes, reposts, followers, lists, Spaces and trends have no method of their
own and are reached with `call()`, as shown under [Other endpoints](#other-endpoints).

socialreaper 1.x called this class `Twitter` and used API v1.1 with four
OAuth 1.0a values. X deprecated the v1.1 search endpoint in 2023 and no
longer gives OAuth 1.0a keys to new apps.

## Credentials

Create an app in the X Developer Console, as X's
[Getting Access](https://docs.x.com/x-api/getting-started/getting-access)
guide describes. This module needs only the app's bearer token, which the
console shows once.

| Constructor argument | Environment variable |
| --- | --- |
| `bearer_token` | `SOCIALREAPER_X_BEARER_TOKEN` |

```python
from socialreaper import X

x = X(bearer_token="...")
x = X.from_env()
```

The token does not expire. It is sent as it is, percent signs included.

## What it costs

X has no free tier for reading. Credits are bought in the console and every
object a response contains takes some of them, including those that an expansion
adds. These are the prices on [X's list](https://developer.x.com/#pricing), which X
can change:

| Returned | Price |
| --- | --- |
| a post | $0.005 |
| a user | $0.010 |
| a picture, a video or another media object | $0.005 |
| a poll | $0.005 |
| a place | $0.005 |

An object is [charged once per UTC
day](https://docs.x.com/x-api/getting-started/pricing#deduplication) however often it
is fetched, and a request that fails costs nothing. An account can read 3 million posts
a month.

Three things in this module follow from that:

- `limit` has no default on `search()`, `.posts()` and `paginate()`, and `call()` needs
  it for an operation that has pages. Give a number, or `None` to say that you want
  everything.
- Pages are made as small as the limit allows, but X sells posts in pages of
  at least 5 from a timeline and at least 10 from a search. `limit=3` on a
  search pays for 10 posts. X often returns a few posts fewer than a page
  asked for, so each page after the first asks only for what the limit still
  needs. A `max_results` that you pass yourself is used for every page.
  Only the `limit` of `search()` and `.posts()` sizes pages. `.limit(n)` on
  the query, and `--total` on the command line, stop after `n` posts but
  leave the pages at full size, so `x.search(..., limit=None).limit(10)`
  pays for a page of 100.
- No expansions are asked for unless you name them. They can cost more than the
  posts: a post with four pictures costs $0.005, and with
  `expansions="attachments.media_keys"` it costs $0.025.

A search can be counted before it is paid for:

```python
query = "(#python OR #rust) lang:en -is:retweet"
count = x.fetch("tweets/counts/recent", params={"query": query})
print(count["meta"]["total_tweet_count"])
```

This counts the last 7 days and costs $0.005 a request, whatever the number.
`tweets/counts/all` counts in the archive for $0.010 a request. It covers only the last
30 days unless `params` has an earlier `start_time`. One response holds 31 days at most,
so for a longer time follow the pages and add up their items:

```python
days = x.paginate(
    "tweets/counts/all",
    params={"query": query, "start_time": "2026-01-01T00:00:00Z", "granularity": "day"},
    limit=None,
)
print(sum(day["tweet_count"] for day in days))
```

A count can differ a little from what a search returns, because X filters the results
of a search further.

A query that continues from a checkpoint, or from a checkpoint file of
`resumable()` or `--checkpoint`, asks again for the page it stopped in and
skips the posts it already gave. X bills that page again, unless both runs
fall on the same UTC day. `users()` and `posts()` ask only for the ids and
names that are still to come.

`x.fetch("usage/credits")` returns the balance in dollars and
`x.fetch("usage/tweets")` the number of posts read in the billing month.
Neither is on X's price list. A spending limit set in the console is the only
hard stop.

## Examples

A user's 200 most recent posts, without reposts:

```python
for post in x.user("XDevelopers").posts(limit=200, exclude="reposts"):
    print(post["created_at"], post["public_metrics"]["like_count"], post["text"])
```

A search of the last 7 days, saved to CSV:

```python
from socialreaper.tools import write_csv

posts = x.search("(#python OR #rust) lang:en -is:retweet", limit=500)
write_csv(posts, "posts.csv")
```

The replies to one post, with each author's profile. X charges for the authors as
users, each of them once a day. 100 replies cost $0.50, and their authors add up to
$1.00 if all of them are different people. Recent search only sees the last 7 days; add
`archive=True` for an older post:

```python
replies = x.search(
    "conversation_id:2019881223666233717",
    limit=100,
    expansions="author_id",
    user_fields=["username", "public_metrics"],
)
for reply in replies:
    users = {user["id"]: user for user in reply["includes"]["users"]}
    print(users[reply["author_id"]]["username"], reply["text"])
```

Everything two accounts posted in one month, from the full archive,
asynchronously:

```python
query = x.search(
    "from:XDevelopers OR from:API",
    archive=True,
    since="2026-02-01",
    until="2026-03-01",
    limit=None,
)
async for post in query:
    print(post["id"], post["text"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `user(username)`, `user(id=...)`, `users(usernames, ids=...)` | users |
| `post(id)`, `posts(ids)` | posts |
| `search(query, limit=..., archive=False, since=, until=, since_id=, until_id=, sort=)` | posts |

| From | Edges |
| --- | --- |
| users | `posts(limit=..., exclude=, since=, until=, since_id=, until_id=)` |

A user is named by the username, with or without the `@`, or by the address of
the profile on x.com or twitter.com. `x.user(12)` is refused, because 12 could
be the id of one user and the username of another: write `id=12` or `"12"`.
`user(id=...)` skips the lookup request when only `.posts()` is used, which
saves the price of a user.

A post is named by its id or its address: `x.post("20")` and
`x.post("https://x.com/jack/status/20")` are the same post.

`since` and `until` are times, of which `since` is inclusive and `until` is
not. `since_id` and `until_id` are posts, and neither post is included.

### Fields and expansions

X returns three fields of a post unless asked for more. The client asks for a
fuller set on every post (`created_at`, `author_id`, `conversation_id`,
`in_reply_to_user_id`, `referenced_tweets`, `public_metrics`, `lang`,
`entities`, `attachments`, `note_tweet`) and a similar set on every user.
More fields on an object cost nothing.

| Argument | Sent as | On |
| --- | --- | --- |
| `fields` | `tweet.fields` | `post()`, `posts()`, `search()`, `.posts()` |
| `fields` | `user.fields` | `user()`, `users()` |
| `user_fields` | `user.fields` | methods that return posts |
| `media_fields` | `media.fields` | methods that return posts |
| `expansions` | `expansions` | every method |

Each takes a list or a comma-separated string. Any other parameter goes in
`params` under X's own name, and takes a list as well:
`params={"poll.fields": ["options"]}`.

The text of a post longer than 280 characters is cut short in `text` and
complete in `note_tweet.text`. A repost's `text` is the `RT @user: ...` form;
the original is the post named in `referenced_tweets`.

X sends the objects that an expansion asks for once per page, beside the
items. The client gives each item the ones it refers to, under an `includes`
key with the same layout: `post["includes"]["users"]`,
`post["includes"]["tweets"]`, `post["includes"]["media"]`. These also hold
the author and media of a post that the item quotes or replies to, when
expansions such as `referenced_tweets.id.author_id` ask for them. An item
that refers to nothing has no `includes` key.

### Two sets of names

X answers in the vocabulary of the request. This module asks with
`tweet.fields`, and posts come back with the names in X's guides and data
dictionary. X's OpenAPI description and its own SDKs ask with `post.fields`,
and then some keys and values change:

| With `tweet.fields` | With `post.fields` |
| --- | --- |
| `edit_history_tweet_ids` | `edit_history_post_ids` |
| `referenced_tweets`, type `retweeted` | `referenced_posts`, type `reposted` |
| `public_metrics.retweet_count` | `public_metrics.repost_count` |
| `includes.tweets` | `includes.posts` |
| a user's `public_metrics.tweet_count` | `public_metrics.post_count` |

Passing `params={"post.fields": [...]}` to a method switches that query to the
second set, and the client then leaves its own `tweet.fields` out.

### Other endpoints

`fetch()` and `paginate()` take any path of the API, and `call()` takes an
operation id from X's OpenAPI description, which the client downloads on
first use (1.7 MB, cached for a week):

```python
x.fetch("usage/credits")
x.paginate("users/2244994945/tweets", params={"max_results": 5}, limit=5)
x.call("getUsersPosts", id="2244994945", max_results=5, post_fields=["created_at"], limit=5)
x.call("getPostsQuotedPosts", id="2019881223666233717", max_results=10, limit=10)
x.operations("lists")
```

`call()` checks its arguments against the description, so it wants
`post_fields` where the methods above take `fields`, and its results use the
second set of names. Everything read this way is billed in the same way, so lists
need a `limit` here too. It does not change the size of a page: give the API's
`max_results` for that.

X's streams, such as `streamPosts`, are not supported. A stream has no end, and
socialreaper reads a whole response before it returns any of it. `operations()` lists
those in X's description, and asking for any stream raises `ConfigurationError`.
To follow the posts that match a query, run `search()` again with `since_id` set to
the newest post you have.

## Limits

- Rate limits are per endpoint and per app, in windows of 15 minutes: 450
  recent searches, 300 user lookups, 10,000 timeline requests. The client
  reads X's rate-limit headers for each endpoint, waits when a window is
  used up, and sends full-archive searches no faster than one a second,
  counting every query on the same client.
- Running out of credits (HTTP 402) and reaching the monthly cap (HTTP 429,
  `usage-capped`) raise `QuotaExceededError` at once. Waiting does not help
  with either.
- A user or post that does not exist is left out of batch lookups and raises
  `NotFoundError` for a single lookup. X answers both with HTTP 200.
- A timeline goes back 3,200 posts, or 800 when replies are excluded. Recent
  search covers 7 days. Full-archive search looks at the last 30 days unless
  given `since`.
- With `exclude`, X removes reposts and replies after choosing a page, and a
  small page can end the list early. Pass a larger `max_results` in `params` if a
  query comes back short.
- A search page can be empty and still be followed by more. The client keeps
  going until X stops giving a next page.
- In search queries `OR` binds tighter than a space.
  `cat OR dog -is:retweet` means `(cat OR dog) -is:retweet`. Put parentheses
  around every group. A query may be 512 characters long, or 1,024 for the
  full archive.
- A search by keyword returns no reposts, but a search by account, with `from:`, does.
  Add `-is:retweet` to leave them out.
- `min_likes:`, `min_replies:` and `min_reposts:` in a query, as in
  `#python min_likes:100`, leave out the posts that have fewer. X refuses the names
  that its website has for them, `min_faves:` and `min_retweets:`.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.x.X
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.x.Users
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.x.Posts
   :members:
   :member-order: bysource
```
