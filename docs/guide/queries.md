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
the limit does not need. A negative limit raises `ConfigurationError`.

Without a limit a step yields everything the API has, which can be a great
many requests. Platforms that charge per item make `limit` mandatory.

## Several values

An argument that takes several values takes a list. Ids, account names,
language codes and tags can also be one string with commas in it:

```python
twitch.streams(language=["en", "de"])
twitch.streams(language="en,de")
```

The names of games and categories cannot, since some have a comma of their own,
such as "Warhammer 40,000".

## Several accounts

Next to the starting point for one account, every platform but Pinterest has one
for several: `channels()` on YouTube and Kick, `users()` on GitHub, Hacker News,
Stack Exchange, Twitch and X, `profiles()` on Bluesky and Threads, `accounts()` on
Mastodon, `blogs()` on Tumblr and `pages()` on Facebook. GitHub also has `orgs()`
and `repos()`. They return the same kind of query, so the same steps follow. This
puts the latest 50 videos of three channels in one CSV file:

```python
from socialreaper.tools import write_csv

videos = youtube.channels(["@BBCNews", "@NASA", "@veritasium"]).videos(limit=50)
columns = ["snippet.channelTitle", "snippet.title", "statistics.viewCount"]
write_csv(videos, "videos.csv", fields=columns)
```

The limit of a step counts for each account, and a name that is given twice counts
once. Where items do not say whose they are, `with_parent()` adds it (see
[](#keeping-track-of-parents)).

An account that does not exist is left out. A warning in the log says which,
`iterator.skipped` counts it (see [](#when-one-parent-fails)), and
{meth}`~socialreaper.Query.raise_errors` makes it an error. The same goes for
several posts, videos or other things given by id. The exception is a step after ids on
Stack Exchange, such as `users([1, 2]).questions()`: it asks for the questions without
looking the users up, and says nothing of ids that do not exist. Other errors stop the query as they
do for one account, also in the middle of the list, and
[resuming](resuming.md) continues at that account.

Some platforms look up many accounts in one request. The others, which are
Facebook, GitHub, Hacker News, Threads, Tumblr and in part Mastodon and YouTube,
take a request for each account before those of the steps that follow.

## Date ranges

Steps that can be narrowed to a stretch of time take `since`, `until` or
both, on every platform:

```python
stackexchange.questions(tagged="pandas", since="2026-11-01", until="2026-12-01")
github.repo("cli/cli").commits(since=datetime(2026, 11, 1, tzinfo=UTC))
```

They take a `datetime`, a `date`, a string such as `"2026-11-01"` or
`"20261101"`, or seconds since 1970 as `time.time()` gives them, also as a
string. A `datetime` without a time zone is taken as UTC, and a `date` as its
midnight in UTC. An `int` or `float` is always seconds, however many digits it
has.

Fractions of a second in a `datetime` or a number are dropped, at both ends, so
two ranges still meet where one's `until` is the other's `since`.

A string that is none of these goes to the API as it is. On Hacker News, in the steps
listed below and as the `since` of `likes()` on Tumblr it raises `ConfigurationError`.
Facebook and Threads read words such as `"yesterday"` themselves, and dates such as
`"2026-11-01"` too. An empty string, eight digits that are no date, a year alone such
as `"2026"` and a time in milliseconds raise `ConfigurationError` everywhere.

The APIs differ on whether something from exactly that time is included, and
socialreaper does not shift the times to make them agree. Most include
`since` and leave out `until`. GitHub includes both, and Tumblr leaves out both.
Each argument's description says which it is, except on `insights()` of Facebook
and Threads, where it is not known.

Some lists come newest first from an API that has no filter for dates:

| Platform | Steps |
| --- | --- |
| Bluesky | `posts()` of profiles and lists, `timeline()` |
| Mastodon | `statuses()` of accounts |
| Twitch | `videos()` of users |
| YouTube | `videos()` and `uploads()` of channels |

These take `since`, which includes the time itself. The query reads from the newest
item, stops at the first older one and requests nothing after it. On Mastodon it stops
at the first that is more than a day older, and leaves out the older ones before it,
since [a status can arrive late](../platforms/mastodon.md#methods). There is no
`until`, because the query would have to read everything newer before the first item
it gives. Each account's list ends on its own. An item whose date cannot be read is
given too, and does not end the list. A `.resumable()` query that `since` has ended
is finished, and a later run collects nothing. `likes()` on Tumblr stops in the same
way, but leaves out the time itself.

```python
bluesky.profiles(["bsky.app", "atproto.com"]).posts(since="2026-11-01")
```

The [recipes](recipes.md) have a job that runs every day with `--since`, and a way to
collect only what is new from a list whose step has no `since`.

## Sorting

Where the API gives a choice, `sort` is what a step sorts by and `order` is the
direction, `"asc"` or `"desc"`:

```python
stackexchange.questions(tagged="pandas", sort="votes", order="desc")
youtube.search("solar eclipse", sort="viewCount")
tumblr.blog("staff").posts(order="asc")  # oldest first
```

Many steps have only one of the two. The values of `sort` are the API's own, and
each step's description lists them.

## Getting the results

```python
# One at a time, fetching as it goes
for item in query:
    ...

# Everything, as a list
items = query.collect()

# The first item, or None
item = query.first()

# The only item
user = x.user("NASA").one()
```

{meth}`~socialreaper.Query.one` is for a query that has one item, such as a
single user or post. It raises {class}`~socialreaper.NotFoundError` where
`first()` returns `None`, so its result can be used without a check:
`x.user("NASA").one()["id"]`. If the query has more than one item it raises
{class}`~socialreaper.ConfigurationError`.

A query can be iterated more than once. Each time starts from the beginning
and makes its requests again.

## Asynchronous use

The same query object works in asynchronous code:

```python
async for item in query:
    ...

items = await query.acollect()
item = await query.afirst()
user = await x.user("NASA").aone()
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

The arguments of a step cover the common options. Any other parameter of the
API goes in the dictionary `params`:

```python
twitch.streams(language="en", params={"first": 50})  # `first` is Twitch's own page size
```

- A parameter is sent under the name you give it, and nothing checks that the
  API knows that name. An argument that the step does not have, such as
  `excludes` or another platform's `start_time`, is a `TypeError`.
- If `params` has the API's own name for something that an argument also sets,
  the one in `params` wins. Its value is not converted: Stack Exchange's own
  `{"fromdate": 1767225600}` works, but a `datetime` has to be given as `since`.
- The argument `limit` is always the most items to return. Where an API has a
  parameter of its own called `limit`, that is the page size, which the client's
  `page_size` option sets.
- Paging parameters, such as cursors and offsets, set where the first page
  starts; the query takes care of the pages after it.
- Some steps have no `limit`. To stop after a number of items there, use
  `.limit(n)`.

## Keeping track of parents

Items come back as the API returns them, and a child does not always say
which parent it came from. {meth}`~socialreaper.Query.with_parent` adds the
parent's id to each result:

```python
for comment in youtube.search("eclipse", limit=10).comments(limit=20).with_parent("video_id"):
    print(comment["video_id"], comment["id"])
```

It goes after the last step, whose results get the key. A further step after it
raises {class}`~socialreaper.ConfigurationError`, because the results of that
step would not have the key. So does `with_parent()` itself on a query whose
items come from no other items, such as `youtube.search("eclipse")`.

Choose a key that the items do not have yet. An item that already has
something else under the key, such as its own id under `id`, stops the query
with a `ConfigurationError` instead of losing it.

## Choosing values and items

Some APIs nest the values you want deep inside each item. A YouTube comment
thread holds the comment, which holds its own `snippet`:

```python
thread["snippet"]["topLevelComment"]["snippet"]["textOriginal"]
```

{meth}`~socialreaper.Query.select` cuts each item down to the values you
name. A path is keys joined by dots. Given by position, a path is also the
value's name; given as a keyword, the value gets the keyword's name:

```python
threads = youtube.channel("@BBCNews").videos(limit=10).comments(limit=100)
comments = threads.select(
    "id",
    text="snippet.topLevelComment.snippet.textOriginal",
    likes="snippet.topLevelComment.snippet.likeCount",
)
for comment in comments:
    print(comment["likes"], comment["text"])
```

A number in a path is a position in a list, counted from 0, so
`"snippet.tags.0"` is the first tag. A path that an item does not have gives
`None`, so every result has the same keys. Keep an id among the values. A
resumed collection can give an item again, after a crash or where a list with
numbered pages has changed, and the id is how to tell. See [](resuming.md).

To read one value in code of your own, {func}`socialreaper.tools.get` takes
the same paths, and returns `None`, or a default you give, where there is
nothing:

```python
from socialreaper.tools import get

get(thread, "snippet.topLevelComment.snippet.textOriginal")
get(video, "statistics.commentCount", 0)
```

{meth}`~socialreaper.Query.map` passes each item through a function, for
anything a path cannot say:

```python
threads = youtube.channel("@BBCNews").videos(limit=10).comments()
comments = threads.map(lambda thread: thread["snippet"]["topLevelComment"])
```

{meth}`~socialreaper.Query.where` keeps the items that a function accepts.
The steps after it run only for those items, which saves their requests:

```python
videos = youtube.channel("@BBCNews").videos(limit=50)
busy = videos.where(lambda video: int(video["statistics"].get("commentCount", 0)) > 100)
for thread in busy.comments(limit=20):
    ...
```

A step's own `limit` counts the items before `where` tests them, and a
`.limit()` after `where` counts the items it keeps.

`where` reads the list to its end, because an item to keep can come after any
number of others. {meth}`~socialreaper.Query.take_while` ends a list at the first item
that its function does not accept and requests nothing after it. Use it on a
list that is sorted and that the step itself cannot end, such as a user's
submissions on Hacker News, which come newest first and have no `since`:

```python
start = datetime(2026, 11, 1, tzinfo=UTC).timestamp()
for item in hackernews.user("jl").submissions().take_while(lambda item: item["time"] >= start):
    ...
```

- An item that is out of order ends the list too. On some lists that is a pinned
  post, which comes first however old it is, and nothing after it is read. Let
  the function accept pinned posts, or leave them out of the list. On Bluesky
  they are left out unless you ask for them with `include_pins=True`. The
  `reason` of one then has a `$type` that ends in `reasonPin`.
- On the posts of several accounts it ends the list of one account at its first old
  post, and goes on with the next account. After two steps, as in
  `.posts().comments()`, the comments of each post are a list.
- On Stack Exchange, the parents of a step without a `limit` share a request, whose
  items are one list. Give the step a `limit` for a list each.
- Call it before a step that gives one item for each parent, such as `.authors()` on
  Hacker News. Those items are in no order of their own, so it can end early or never.
- `.limit()` goes after it if there are several accounts or other parents.
- A `.resumable()` query whose lists it has ended is finished, and a later run
  collects nothing, also if the function would accept more by then.

The result of each is still a query, which a generator expression around the
query is not. It works with `async for`, `.limit()` and `.resumable()`, and
the writers in `socialreaper.tools` add to their file when it continues an
earlier run (see [](resuming.md)).

- `where` and `take_while` keep the query's steps. `map` and `select` return a plain
  {class}`~socialreaper.Query`, because steps such as `.comments()` read
  items as the API returned them, so those steps go first.
  `with_parent()` goes before them too, since their results need not keep
  the key it adds; after them it raises
  {class}`~socialreaper.ConfigurationError`.
- The functions given to `map`, `where` and `take_while` run as each item arrives,
  in `for` and in `async for` alike, so they must be ordinary functions, not
  `async def`. If one raises, the query stops at that item, and resuming
  comes back to the same item. Let the function cope with missing data
  itself, as `select` does.

## The same values on every platform

Every platform has its own names for things: a post's author is
`author.handle` on Bluesky and `snippet.channelTitle` on a YouTube video.
{meth}`~socialreaper.Query.common` turns posts, comments and the like into
dictionaries with the same six keys, so that those of several platforms fit
into one table:

```python
import itertools

posts = bluesky.search("solar eclipse", limit=100).common()
stories = hackernews.search("solar eclipse", limit=100).common()
write_csv(itertools.chain(posts, stories), "eclipse.csv")
```

| Key | Value |
| --- | --- |
| `platform` | The name of the platform, such as `bluesky`. |
| `id` | The item's id, as text also where the API has a number. |
| `url` | The address of its page. |
| `author` | Who posted it: the name that the platform tells accounts apart by, or the name that is shown where the item has no other. |
| `created_at` | When it was posted, in UTC and to the second: `2026-01-31T09:30:00Z`. |
| `text` | What it says. If it has a title, that comes first, then an empty line and the text under it. An item with only a title has that as its text. |

A value that an item does not have is `None`. Nothing more is requested for
it, so ask for the fields you need in the step before. The text is the API's
own, and the table says where that is HTML.

| Platform | Items | What to know |
| --- | --- | --- |
| Bluesky | posts | A repost in a feed is given as the original post. |
| Facebook | posts, comments, photos, videos | Only the fields that were asked for are there. `author` needs `from`, `created_at` needs `created_time`, and `url` needs `permalink_url`, or `link` for a photo. |
| GitHub | issues, pull requests, comments on them, discussions | The text is Markdown. |
| Hacker News | stories, comments and the rest | `url` is the page on Hacker News. What a story links to is not among the values. The text is HTML. |
| Mastodon | statuses | A boost is given as the status that was boosted. The text is HTML, without the content warning. |
| Pinterest | pins | `url` is the pin's own page. `author` is the owner of the board. |
| Stack Exchange | questions, answers, comments | `author` is the display name, which several users can share. Bodies are HTML, and characters such as `&` are encoded in titles and names too. `url` of a comment needs a [filter](../platforms/stackexchange.md#filters) with `comment.link`. |
| Threads | posts, replies | `author` is the username. |
| Tumblr | posts | A reblog is a post of its own, and its text is what the blog added. With `npf=False` the text is HTML. |
| Twitch | videos, clips | `author` of a clip is the display name of who made it. |
| X | posts | `author` is the username with `expansions="author_id"`, which can cost more, and otherwise the id. `&`, `<` and `>` are encoded in the text. A repost is a post of its own. |
| YouTube | videos, search results, uploads, items of playlists, comments, replies | `author` is the name of the channel. An item of a playlist is given as the video. What `replies()` gives does not name the video, so `url` is `None`. |

```python
fields = ["id", "from", "created_time", "message", "permalink_url"]
posts = facebook.page("YourPage").posts(limit=100, fields=fields).common()
```

- Other items, such as users, tags and live streams, raise
  {class}`~socialreaper.ConfigurationError` before anything is requested. The
  message names the steps that give items with these values. Kick has none.
- As with `select`, the result is a plain {class}`~socialreaper.Query`, so
  other steps go before `common()`, and so does `with_parent()`. Its key is
  kept next to the six. `common()` itself goes before `map` and `select`.
- A `.resumable()` query can be continued with `common()` or without it.

## When one parent fails

In a chain, one parent can fail where the rest are fine: a deleted post, a
private account, a video with comments turned off. By default the error
stops the query, with a checkpoint to resume from (see [](resuming.md)).
{meth}`~socialreaper.Query.skip_errors` carries on with the next parent
instead and logs a warning:

```python
query = facebook.page("YourPage").posts(limit=200).comments().skip_errors()
```

It covers the whole chain wherever it stands, so
`posts().skip_errors().comments()` is the same as
`posts().comments().skip_errors()`. That includes the account, post or other
item that the query starts from. If that is missing there is nothing to carry on
with, and the query ends without items:

```python
mastodon.account("nobody").statuses().skip_errors().collect()  # [], and a warning
```

A list or a search that the query starts from is not covered. If one of its
pages fails, the error stops the query, because everything after that page
would be missing.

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

The query's iterator counts the parents that were skipped, and has the ids and
errors of the first 100. See [](resuming.md#why-a-run-stopped).

Some edges skip a failure that is normal for them without being asked, such
as YouTube's `comments()` on a video with comments turned off; their
documentation says so. {meth}`~socialreaper.Query.raise_errors` turns that
off, so the first error stops the query. It counts for the steps before it, so
call it last.

`with_parent()` works on steps that fetch each parent's items separately.
Steps that look up many parents in one request raise
{class}`~socialreaper.ConfigurationError` instead, because their results
cannot be matched to a parent; such items usually name their parent already.
