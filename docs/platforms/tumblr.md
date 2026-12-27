# Tumblr

Collects public data from version 2 of the Tumblr API: a blog's information
and its posts, single posts, the notes on a post (likes, reblogs and
replies), posts from all of Tumblr by tag, and the likes of blogs that share
them.

Followers, the blogs a blog follows, queues, drafts and the dashboard are not
available: Tumblr only gives them to a user who has logged in through OAuth,
which this module does not do. Tumblr documents no search endpoint.

## Credentials

Register an application, as the
[Tumblr API documentation](https://www.tumblr.com/docs/en/api/v2#what-you-need)
describes. It is free. The application's OAuth consumer key is the API key;
the consumer secret is not needed.

| Constructor argument | Environment variable |
| --- | --- |
| `api_key` | `SOCIALREAPER_TUMBLR_API_KEY` |

```python
from socialreaper import Tumblr

tumblr = Tumblr(api_key="...")
tumblr = Tumblr.from_env()
```

Tumblr takes the key as a query parameter. The client adds it as each request
is sent, so it does not appear in errors, logs or checkpoints.

## Examples

A blog's 100 most recent posts:

```python
for post in tumblr.blog("staff").posts(limit=100):
    print(post["date"], post["post_url"], post["summary"])
```

Posts arrive in Tumblr's Neue Post Format, where the content is a list of
blocks. The text of a post:

```python
text = "\n".join(block["text"] for block in post["content"] if block["type"] == "text")
```

A blog's photo posts from 2025, oldest first, saved to CSV:

```python
from socialreaper.tools import write_csv

photos = tumblr.blog("staff").posts(
    type="photo", since="2025-01-01", until="2026-01-01", order="asc"
)
write_csv(photos, "staff-photos-2025.csv")
```

The replies to one post, and the reblogs that added a comment:

```python
for note in tumblr.post("staff", 818408523445731328).notes(mode="conversation"):
    print(note["type"], note["blog_name"], note.get("reply_text") or note.get("added_text"))
```

Every note on a blog's 20 most recent posts, each with the id of its post:

```python
notes = tumblr.blog("engineering").posts(limit=20).notes().with_parent("parent_post_id")
```

A reblog already has a `post_id`, which is the id of the reblog, so the key
has to be another one.

Posts with a tag, asynchronously:

```python
async for post in tumblr.tagged("landscape photography", limit=200):
    print(post["blog_name"], post["post_url"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `blog(name, fields=None)`, `blogs(names, fields=None)` | blogs |
| `post(blog, id)` | posts |
| `tagged(tag, until=None)` | posts |

| From | Edges |
| --- | --- |
| blogs | `posts(type=, tag=, since=, until=, order=)`, `likes(since=, until=)` |
| posts | `notes(mode="all")` |

A blog can be given as its name (`staff`), its hostname (`staff.tumblr.com`
or a custom domain), its `t:...` UUID from a `uuid` field, or its URL. `post()`
takes the blog and then the id of the post, which can be given as the post's URL:
`tumblr.post("staff", "https://www.tumblr.com/staff/<id>")`. The URL of a post or
of a page such as `/archive` is refused for a blog.

`blog(...)` and `post(...)` skip their own request when only their edges are
used: `tumblr.blog("staff").posts()` asks for the posts and nothing else.
`blogs(...)` asks for each blog first, one request each, and leaves out those that
do not exist.

`posts()`, `post()`, `likes()` and `tagged()` return posts in the Neue Post
Format unless `npf=False` is passed. In that format every post has `type:
"blocks"`, its content under `content` and `layout`, the posts it reblogs
under `trail`, and the kind of post it was under `original_type`. With
`npf=False` Tumblr returns its older format: HTML in fields that depend on the
type (`body` for text, `caption` and `photos` for photos, and so on), which
`filter="text"` turns into plain text. Tumblr converts newer posts to that
format as well as it can and labels nearly all of them `text`.

`posts(type=...)` filters by the kind of post: `text`, `photo`, `quote`,
`link`, `chat`, `audio`, `video` or `answer`. `tag` takes one tag, or up to
four that a post must all have. `since` and `until` take a `datetime`, a
`date`, a date or time as text, or Unix seconds. Neither is inclusive: posts
come from after `since` and before `until`.

`limit` is the most items to return. A request asks for as many posts as
`limit` needs, up to Tumblr's cap of 20. The client's `page_size` option sets
a lower cap.

`notes()` returns likes, reblogs and replies in one list, newest first, and
`mode` narrows it: `likes`, `conversation` (replies and reblogs with a
comment), `rollup` (likes and reblogs) or `reblogs_with_tags`. Tumblr decides
how many notes a request returns, usually 30 to 50.

Other endpoints are reachable by their path with `fetch()` and `paginate()`,
which follows Tumblr's next links wherever a response has one:

```python
tumblr.fetch("stats")["response"]["tumblelog_count"]
tumblr.paginate("blog/staff/posts", params={"tag": "tumblr tuesday", "npf": True}, limit=40)
```

`paginate()` finds the list in an answer under the names Tumblr's
documentation uses, such as `posts`, `liked_posts`, `notes`, `users` and
`blogs`. An answer with none of them is one item: the `blog` it holds, if it
holds one, or else the whole answer.

### Coming from socialreaper 1.x

| 1.x | 2.0 |
| --- | --- |
| `blog_info(blog)` | `blog(blog)` |
| `blog_posts(blog)` | `blog(blog).posts()` |
| `tag_posts(tag)` | `tagged(tag)` |

Three defaults changed:

- 1.x asked for text posts only unless `type` was given. 2.0 returns every
  type of post. Pass `type="text"` for the old behaviour.
- 1.x returned Tumblr's older post format as plain text. 2.0 returns the Neue
  Post Format. Pass `npf=False, filter="text"` for the old shape.
- 1.x asked for `notes_info` and `reblog_info` on every post. 2.0 leaves both
  out. Pass them as `True`, or use `.notes()`, which returns all of a post's
  notes where `notes_info` stops at about 50.

So the 1.x call `blog_posts("staff")` is
`blog("staff").posts(type="text", npf=False, filter="text", notes_info=True, reblog_info=True)`
in 2.0. `count=` is now `limit=`.

1.x paged `tag_posts` by each post's `timestamp`, which went wrong on tags
that Tumblr features. 2.0 uses `featured_timestamp` where a post has one.

## Limits

- A key gets 1,000 requests an hour and 5,000 a day, and Tumblr also allows
  300 requests a minute from one address. A request returns 20 posts at most,
  which comes to 100,000 posts a day. Every request counts, including those
  that fail.
- The client reads both allowances from Tumblr's headers. When the hour's is
  used up it waits for it to refill if that is within `max_wait` (15 minutes
  unless you change it) and raises `RateLimitError` otherwise. When the day's
  is used up it raises `QuotaExceededError` without sending anything more.
  Both errors carry `retry_after`, the seconds until the allowance is back.
- Tumblr pages posts by publish time, to the second. A post published in the
  same second as the last post of a page can be skipped.
- `tagged()` returns only part of what Tumblr's own tag pages show, not always
  in order. A post that comes too early is sent again on a later page, and the
  client leaves the repeat out, also in `paginate("tagged", ...)`. A tag that
  Tumblr features, such as `gif`, returns the featured posts, which can be
  years old.
- `likes()` works for blogs that share their likes (`share_likes` in the
  blog's information) and raises `ForbiddenError` for the rest.
- A blog or post that does not exist raises `NotFoundError`. An endpoint that
  needs a logged-in user raises `ForbiddenError`.
- Tumblr's error bodies mostly hold a joke picked at random ("Tumblr went
  thud. Try again."). Errors carry the status text instead, and Tumblr's
  detail where it gives a real one.
- Post ids are 64-bit integers. `id_string` holds the same id as text for
  tools that cannot hold a number that large.
- Tumblr asks every application to send one consistent `User-Agent`. The
  client sends `socialreaper/<version>`; pass `user_agent=` to name your own
  application.

## Checked against the live API

On 17 December 2026 the module was run against the live API with an API key.
That covers blogs by name, hostname and UUID, posts by type, tag, date and
format, notes, `tagged()`, and the answers for a blog and a post that do not
exist. None of the blogs that were asked shares its likes, so the test of
`likes()` uses made-up posts.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.tumblr.Tumblr
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.tumblr.Blogs
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.tumblr.Posts
   :members:
   :member-order: bysource
```
