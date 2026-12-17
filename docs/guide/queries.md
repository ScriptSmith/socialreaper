# Queries

Every method that collects something returns a {class}`~socialreaper.Query`:
a description of what to fetch. Building one costs nothing. Requests happen
when you iterate it, one page at a time, as you consume items.

## Chaining

A client's methods are starting points: one item, a list, or a search. The
query they return has methods of its own for the things connected to that
kind of item, and each of those returns another query:

```python
# One channel
youtube.channel("@BBCNews")

# Its videos
youtube.channel("@BBCNews").videos()

# Their comments
youtube.channel("@BBCNews").videos().comments()
```

Each platform's page lists its starting points and edges. Your editor will
offer them too, because every step is an ordinary typed method.

socialreaper 1.x had one method per path, such as `page_posts_comments`. In
2.0 the steps are separate and combine freely, so there is no list of
combinations to learn.

## Limits

`limit` on a step is the most items that step yields. On a starting point
that is a total. On an edge it applies to each parent separately:

```python
# Up to 100 comments from each of the channel's 20 most recent videos.
youtube.channel("@BBCNews").videos(limit=20).comments(limit=100)
```

To cap the whole result whatever the steps, use
{meth}`~socialreaper.Query.limit`:

```python
query = youtube.channel("@BBCNews").videos().comments().limit(500)
```

`.limit()` caps what comes before it in the chain. In the middle of a chain
it caps that part, and the steps after it run for each of those items:

```python
# 50 videos in all, and up to 100 comments on each.
youtube.channel("@BBCNews").videos().limit(50).comments(limit=100)
```

A limit stops the requests as well as the results: no page is fetched that
the limit does not need.

Without a limit a step yields everything the API has, which can be a great
many requests. Platforms that charge per item make `limit` mandatory.

## Getting the results

```python
# One at a time, fetching as it goes
for item in query:
    ...

# Everything, as a list
items = query.collect()

# The first item, or None
item = query.first()
```

A query can be iterated more than once. Each time starts from the beginning
and makes its requests again.

## Asynchronous use

The same query object works in asynchronous code:

```python
async for item in query:
    ...

items = await query.acollect()
item = await query.afirst()
```

Clients are the same class either way. Use `async with` (or call
`await client.aclose()`) to close the connections that asynchronous calls
opened, and `with` (or `client.close()`) for synchronous ones.

Requests within one query run one after another, which is what rate limits
generally want. To do several things at once, run several queries:

```python
toots, posts = await asyncio.gather(
    mastodon.hashtag("python").limit(200).acollect(),
    bluesky.profile("bsky.app").posts(limit=200).acollect(),
)
```

Queries made from the same client share its rate limits: two queries on one
`Mastodon` client are paced together, as if they were one. Queries on
different clients, including two clients for the same platform, know nothing
of each other.

If one query fails, `gather` raises its error and the other's results are
lost. Pass `return_exceptions=True` to get every result, errors included.

## Extra API parameters

Friendly keyword arguments cover the common options. Any other keyword is
passed to the API as it is, so nothing the API accepts is out of reach:

```python
twitch.streams(language="en", first=50)  # `first` is Twitch's own page-size parameter
```

- If a keyword is the API's own name for something a friendly argument also
  sets, the keyword wins.
- `limit` always means the most items to return. Where an API has its own
  parameter called `limit`, it is the page size, which the client's
  `page_size` option sets.
- Paging parameters, such as cursors and offsets, set where the first page
  starts; the query takes care of the pages after it.
- A keyword that looks like a misspelling of one of the method's arguments,
  such as `exclude_replys`, is still sent but gives a warning, and so does
  `limit` on a method that has none. To stop after a number of items there,
  use `.limit(n)`.

## Keeping track of parents

Items come back as the API returns them, and a child does not always say
which parent it came from. {meth}`~socialreaper.Query.with_parent` adds the
parent's id to each result:

```python
for comment in youtube.search("eclipse", limit=10).comments(limit=20).with_parent("video_id"):
    print(comment["video_id"], comment["id"])
```

## When one parent fails

In a chain, one parent can fail where the rest are fine: a deleted post, a
private account, a video with comments turned off. By default the error
stops the query, with a checkpoint to resume from (see [](resuming.md)).
{meth}`~socialreaper.Query.skip_errors` carries on with the next parent
instead and logs a warning:

```python
query = facebook.page("YourPage").posts(limit=200).comments().skip_errors()
```

Without arguments it skips {class}`~socialreaper.NotFoundError` and
{class}`~socialreaper.ForbiddenError`. Pass other error classes to choose, or
a function that takes the error and returns whether to skip it, which can also
keep a note of what it skipped:

```python
skipped = []


def note(error):
    skipped.append(error.request.describe())
    return True


query = facebook.page("YourPage").posts(limit=200).comments().skip_errors(note)
```

Errors that affect everything are never skipped: bad credentials, throttling
and quotas, and network failures.

Some edges skip a failure that is normal for them without being asked, such
as YouTube's `comments()` on a video with comments turned off; their
documentation says so. {meth}`~socialreaper.Query.raise_errors` turns that
off, so the first error stops the query.

`with_parent()` works on steps that fetch each parent's items separately.
Steps that look up many parents in one request raise
{class}`~socialreaper.ConfigurationError` instead, because their results
cannot be matched to a parent; such items usually name their parent already.
