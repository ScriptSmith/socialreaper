# Hacker News

Collects public data from Hacker News: the stories on the front page and the
"new", "best", Ask HN, Show HN and jobs pages, any item by id, comment
threads, user profiles with everything each user has posted, and full-text
search with filters by kind, author, date, points and comment count.

Hacker News has two public read APIs, and the client uses both:

- The [official API](https://github.com/HackerNews/API), served by Firebase,
  has every item and profile and the lists behind the site's pages. It
  returns one item per request and cannot search.
- The [search API](https://hn.algolia.com/api) that Algolia runs adds search,
  filters and whole comment threads in one request. It lags the site by a
  little, and leaves out dead and deleted items.

Everything on Hacker News is an *item* with a numeric id: stories, comments,
jobs, polls and poll options. Voting, favourites, flags and anything else that
needs a login are not available.

## Credentials

None are needed, and there are no environment variables to set.

```python
from socialreaper import HackerNews

hn = HackerNews()
```

## Examples

The front page:

```python
for story in hn.top(limit=30):
    print(story["score"], story.get("descendants", 0), story["title"])
```

Every comment on a story in the order the site shows them, saved to CSV:

```python
from socialreaper.tools import write_csv

write_csv(hn.item(8863).comments(), "dropbox-comments.csv")
```

The job posts in December 2026's "Who is hiring?" thread, which are its
top-level comments, without the deleted ones:

```python
for post in hn.item(50716606).comments(direct=True):
    if not post.get("deleted") and not post.get("dead"):
        print(post["by"], post["text"][:80])
```

Every story with "rust" in it from one month, newest first, with at least 50
points:

```python
stories = hn.search(
    "rust", tags="story", sort="date", since="2026-11-01", until="2026-12-01", min_points=50
)
for hit in stories:
    print(hit["objectID"], hit["points"], hit["title"])
```

What a user has posted since a day, up to the first older item:

```python
from datetime import UTC, datetime

start = datetime(2026, 11, 1, tzinfo=UTC).timestamp()
for item in hn.user("jl").submissions().take_while(lambda item: item["time"] >= start):
    print(item["type"], item["id"])
```

A user's ten latest posts, and the comments on each, asynchronously:

```python
async for comment in hn.user("jl").submissions(limit=10).comments(limit=20):
    print(comment["parent"], comment.get("by"))
```

## Methods

| Starting point | Returns |
| --- | --- |
| `top()`, `new()`, `best()`, `ask()`, `show()`, `jobs()` | items |
| `item(id)`, `items(ids)` | items |
| `search(query, sort=, tags=, author=, story=, since=, until=, min_points=, min_comments=, numeric_filters=)` | items (search results) |
| `user(name)`, `users(names)` | users |

| From | Edges |
| --- | --- |
| items | `comments(direct=)`, `conversation()`, `authors()` |
| users | `submissions()` |

The lists, `search()` and the edges other than `authors()` take `limit`. The
lists, `items()`, `submissions()` and `comments()` cost one request per item,
and stop making requests when the limit is reached. `users()` costs one for each
user. `items()` and the lists leave out ids that have no item, and `users()` names
that have no user. `item(id)` and `user(name)` raise `NotFoundError` for one
that does not exist; usernames are case-sensitive.

An item and a user can also be given as an address on news.ycombinator.com, such
as `hn.item("https://news.ycombinator.com/item?id=8863")`.

Items from the official API have the fields its documentation lists: `id`,
`type`, `by`, `time` (seconds since 1970), `text` and `title` (HTML), `url`,
`score`, `kids` (the ids of the replies), `parent`, `descendants` (the number
of comments) and, for polls, `parts`. Search results have the search API's
own fields instead: `objectID` (the id, as text), `author`, `created_at_i`,
`points`, `num_comments`, `story_text` or `comment_text`, and `_tags`. The
edges work from either kind.

A dead or deleted item comes as the official API returns it: `dead` or
`deleted` is set to true, and a deleted item has no `by` or `text`. Nothing
leaves them out, so filter on those fields if you need to.

Paths given to `fetch()` and `paginate()` go to the search API when they
start with `search`, `search_by_date`, `items` or `users`, and to the
official API otherwise, which gets `.json` added: `hn.fetch("maxitem")` is the
newest item's id, and `hn.fetch("updates")` lists the items and profiles that
changed lately. A query string in the path is kept, and `.json` goes before
it: `hn.paginate("search?query=rust&tags=story")`.

## Comments

There are two ways to get the comments under an item.

`comments()` reads them from the official API, one request each, depth first
in the order the site shows them: a comment, the replies under it, then the
next comment. It includes dead and deleted comments, and the replies under a
deleted one. `direct=True` stops at the replies to the item itself. A thread
of a thousand comments takes a thousand requests, which the official API
allows, but it takes a while. A checkpoint holds the ids still to visit, so a
collection that stops can resume without repeating any request.

`conversation()` gets the whole thread from the search API in one request. It
leaves out dead and deleted comments, orders replies oldest first rather than
as the site ranks them, and has the search API's fields: `author`, `text`,
`created_at_i`, `parent_id` and `story_id`. Each comment's `children` are the
ids of its replies, which follow as comments of their own. An item the search
API does not have, such as a dead story, has no comments here.

Use `comments()` when the order or the removed comments matter, and
`conversation()` for speed on long threads.

## Search

`search()` asks the search API. `sort="relevance"` (the default) puts the
best matches first, then the items with most points and comments;
`sort="date"` puts the newest first.

- `tags` are `story`, `comment`, `poll`, `pollopt`, `job`, `ask_hn`, `show_hn`
  and `front_page`. A list means all of them; a string is passed as it is, so
  `"(story,poll)"` means either.
- `author` and `story` add the tags for one user's items and for the comments
  on one story.
- `since` and `until` take a `datetime`, a `date`, an ISO 8601 string or
  seconds since 1970. `since` is inclusive and `until` is not.
- `min_points` and `min_comments` set lower bounds, and `numeric_filters`
  takes any other condition on `created_at_i`, `points` or `num_comments`,
  such as `"points<10"`.
- A request asks for `limit` hits or 1,000, whichever is smaller. The
  client's `page_size` option lowers that.

Other parameters of the [Algolia search API](https://www.algolia.com/doc/api-reference/search-api-parameters/)
go in `params` unchanged, such as
`params={"restrictSearchableAttributes": "url"}`. A `numericFilters` given that
way replaces the conditions that the arguments make.

One search returns 1,000 hits at most, whatever the page size. A search
sorted by date carries on past that by itself: when it reaches the 1,000th
hit it starts a new search for what is older, and so on, so it can collect
everything in a period of any length. The next search starts at the second
of the last hit, and the hits from that second that were already given are
left out, so each hit comes once. `paginate("search_by_date", ...)` does the
same. A search by relevance stops at 1,000 hits. If more match, a warning in the
log says how many, and the query's iterator has `ended` at a `"cap"` (see
[](../guide/resuming.md#why-a-run-stopped)). To get more, sort by date, or run the
search over one period after another with `since` and `until`.

## Limits

- The official API has no rate limit. Requests to it are not spaced out.
- The search API allows 10,000 requests an hour from one IP address and sends
  no headers about it. The client starts search requests at least 0.36
  seconds apart, also when several queries run at once, which keeps one
  client under the limit. `HackerNews(search_interval=...)` changes that.
  Several clients on one address share the limit, and when the API throttles
  (HTTP 429) the client waits a minute before it tries again.
- The search API stops each search at 1,000 hits, as described above.
- Searches have numbered pages. With a `page_size` below 1,000, a query that
  is resumed after a hit was deleted can miss another one. See
  [](../guide/resuming.md).
- The official API answers `null` with HTTP 200 for an item or user that does
  not exist, and `401 Permission denied` for a path outside the ones it
  publishes. The client raises `NotFoundError` for both.
- The search API answers HTTP 500 for `users/<name>` when it has no such user,
  so `user()` reads profiles from the official API, which also has `created`
  and `submitted`.
- Only users who have posted something have a profile.

## Checked against the live API

On 17 December 2026 the module was run against the official API and Algolia's
search API. That covers the story lists, items and users that exist and that do
not, deleted items, comments and whole threads, searches by relevance and by
date, `fetch()`, `paginate()` and resuming.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.hackernews.HackerNews
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.hackernews.Items
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.hackernews.Users
   :members:
   :member-order: bysource
```
