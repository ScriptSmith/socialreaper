# Moving from 1.x

socialreaper 2.0 is a rewrite. The platforms' APIs changed so much since 1.x
(2018) that most 1.x code could no longer work whatever the library did, so
2.0 takes the chance to fix the design as well. This page lists what changed
and how to update.

Two older versions are in use, and their names differ. 1.0.3 is what
`pip install socialreaper` gives until 2.0 is final. 0.3.0 is what the README
of 1.x asked for to run its examples. The tables say which of them a name is
from.

If you have used a beta of 2.0, only the last sections are for you:
[](#from-200b1) and [](#from-200b2).

## Staying on the old version

Once 2.0 is final, a plain `pip install socialreaper` installs it. To keep code
as it is, name the old version:

```sh
pip install "socialreaper<2"        # 1.0.3
pip install "socialreaper==0.3.0"
```

On Python 3.10 and later, `tools.flatten` fails with an `AttributeError` in
both, and so do `CSV` and `to_csv`, which use it. In 1.0.3 the methods that go
through several lists, such as `page_posts_comments()`, use it too and fail in the
same way. The old versions need Python 3.9 or earlier for these.

## In short

In both 0.3 and 1.x:

| 0.3 and 1.x | 2.0 |
| --- | --- |
| Python 3.6+ | Python 3.11+ |
| `requests` | `httpx2`, with an asynchronous API as well |
| The certificates of `certifi`, which came with `requests` | Those of the system, which a small container may lack; see [](guide/errors.md#exceptions) |
| One method per path, such as `page_posts_comments(...)` | Chained steps: `page(...).posts().comments()` |
| `published_after=`, `published_before=` on YouTube | `since=` and `until=` on every platform |
| `order=` on YouTube | `sort=`. `order=` is the direction, `"asc"` or `"desc"`, on the platforms that have one. |
| `log_function`, given to the client in 0.3 and set on `fbk.api` in 1.x | The standard `logging` module |
| `fbk.api.retry_rate`, `fbk.api.num_retries` | `retry=Retry(...)` and `max_wait=`; see [](guide/errors.md) |
| `ApiError`, `FatalApiError` | A hierarchy that says what went wrong, under `ApiError`; see [](guide/errors.md) |
| Clients for single requests in `socialreaper.apis`, such as `fbk.api` | `client.fetch(path)` and `client.paginate(path)`; see [](guide/any-endpoint.md) |
| `tools.to_csv(data, filename=...)` | `tools.write_csv(items, path)`; see [below](#saving-to-csv) |
| `tools.to_json(data, filename)` | `tools.write_json(items, path)` |
| `tools.save_file(filename, source)`, which saved in a folder called `Downloads` | `tools.download(url, path)`, which saves where `path` says: `download(url, "Downloads/cat.jpg")` |
| `tools.iter_print`, `tools.fill_gaps` | Removed. `write_csv` fills the gaps itself. |
| Keys in your code | `Client.from_env()` and a `.env` file |

Only in 0.3:

| 0.3 | 2.0 |
| --- | --- |
| `post_count=`, `comment_count=`, `video_count=`, `thread_count=` | `limit=` on each step |
| `channel_video_comments`, `search_video_comments` on YouTube, which are `channel_comments` and `search_comments` in 1.x | `channel(...).videos().comments()`, `search(...).comments()` |
| Errors that arrive as items | Errors are raised; see [](#errors) |
| `socialreaper.generators` | Removed. Import the clients from `socialreaper`. |

Only in 1.x:

| 1.x | 2.0 |
| --- | --- |
| `count=`, which counts the items of the last step for each parent | `limit=` on each step, `.limit(n)` for a total |
| `page_jump(count)` with `page_count` to resume | Checkpoints: `query.resume(error.checkpoint)`; see [](guide/resuming.md) |
| `include_parents=True` | `.with_parent()` |
| `skip_inner_errors=True` | `.skip_errors()` |
| `IterError`, with the state of the iterator in `vars` | `ApiError`, with a `checkpoint` |
| `get_headings()` | Removed. `write_csv` finds the columns itself. |
| `reverse_order=True` on Facebook | Removed. `order="desc"` on comments gives the newest first. |
| `before=` on Tumblr's `tag_posts` | `until=` |
| `tools.CSV(data, file_name=...)` | `tools.write_csv(items, path)`; see [below](#saving-to-csv) |
| `socialreaper.iterators` | Removed. Import the clients from `socialreaper`. |

## Platforms

| Before | 2.0 |
| --- | --- |
| `Facebook` | `Facebook`, on the current Graph API. Reading Pages you do not manage needs Meta's Page Public Content Access feature. Groups, events and public user data are no longer available from Meta. |
| `Twitter` | `X`, on API v2 with an app bearer token. API v1.1 and the four-part OAuth 1.0a credentials are gone. Reads are paid per item. |
| `Reddit` | Removed. Reddit stopped accepting new API applications in October 2026 and is closing public API access in 2027. |
| `YouTube` in 1.x, `Youtube` in 0.3 | `YouTube` |
| `Tumblr` (1.x) | `Tumblr`. Posts now come in the Neue Post Format by default (`npf=False` for the old one), and `blog(...).posts()` returns all post types, where `blog_posts` returned text posts unless told otherwise. |
| `Pinterest` (1.x) | `Pinterest`, on API v5. It can read only the token owner's own account: other people's boards and pins, which 1.x read through API v1, are no longer available from Pinterest. |
| `Instagram` (1.x) | Removed. Instagram has shut down the API that it used. |
| | New: `Bluesky`, `GitHub`, `HackerNews`, `Kick`, `Mastodon`, `StackExchange`, `Threads`, `Twitch`. |

## Examples

### Facebook

```python
# 0.3
fbk = Facebook("token")
comments = fbk.page_posts_comments("mcdonalds", post_count=100, comment_count=1000)

# 1.x, for every post of the page
fbk = Facebook("token")
comments = fbk.page_posts_comments("mcdonalds", count=1000)

# 2.0
facebook = Facebook(access_token="token")
comments = facebook.page("mcdonalds").posts(limit=100).comments(limit=1000)
```

### Twitter

```python
# 0.3 and 1.x
twt = Twitter(app_key, app_secret, oauth_token, oauth_token_secret)
tweets = twt.user("XDevelopers", count=500)

# 2.0
x = X(bearer_token="...")
posts = x.user("XDevelopers").posts(limit=500)
```

### YouTube

```python
# 0.3
ytb = Youtube("key")
channel_id = ytb.api.guess_channel_id("BBCNews")[0]["id"]
comments = ytb.channel_video_comments(channel_id, video_count=50, comment_count=100)

# 1.x
ytb = YouTube("key")
channel_id = ytb.api.guess_channel_id("BBCNews")[0]["id"]
comments = ytb.channel_comments(channel_id, count=100)

# 2.0
youtube = YouTube(api_key="key")
comments = youtube.channel("@BBCNews").videos(limit=50).comments(limit=100)
```

### Saving to CSV

```python
# 0.3
from socialreaper.tools import to_csv

to_csv(list(posts), filename="posts.csv")

# 1.x
from socialreaper.tools import CSV

CSV(list(posts), file_name="posts.csv")

# 2.0, which takes the query itself
from socialreaper.tools import write_csv

write_csv(posts, "posts.csv")
```

The options have these names now:

| `CSV` (1.x) | `to_csv` (0.3 and 1.x) | `write_csv` |
| --- | --- | --- |
| `file_name="data.csv"` | `filename="data.csv"` | `path`, which has no default |
| `field_names=[...]` | `field_names=[...]` | `fields=[...]`, each a path such as `"user.name"` |
| `write_headers=False` | `write_headers=False` | `headers=False` |
| `append=True` | `append=True` | `append=True`, which needs `fields` |
| `flat=False` | `flat=False` | `flat=False` |
| `encoding=` | | `encoding=` |
| `fill_gaps=` | | Always. A value that an item does not have is an empty cell. |
| `key_column="x"`, which adds a column `primary_key` | | `write_csv(posts.map(lambda post: {**post, "primary_key": "x"}), path)` |
| | `sort_fields=`, `primary_fields=` | The order of `fields`. Without them, columns come in the order they are first seen. The rows are not sorted. |
| | `overwrite=False` | Removed. The file is replaced unless `append=True` is given. |

## Errors

1.x printed errors and raised an `IterError`, and 0.3 printed them and gave
them as the last item. 2.0 raises them, and retries what is worth retrying
first. An error raised part way through a loop or a writer carries a checkpoint, from
which the query continues after the items you have; see [](guide/resuming.md).

## Behaviour that changed

- A limit no longer fetches one page more than it needs.
- `tools.flatten` works on Python 3.10 and later, and applies a custom
  separator at every level.
- A list goes into one CSV cell as JSON. The old versions gave each position a
  column of its own, which `tools.flatten` still does.
- Requests are no longer spaced out by a fixed number of seconds. Each client
  follows its platform's own rate-limit information instead.

## From 2.0.0b1

Steps no longer take the API's own parameters as extra keywords. Put them in
`params`, as `fetch()` and `paginate()` have it:

```python
# 2.0.0b1
twitch.streams(language="en", first=50)

# 2.0
twitch.streams(language="en", params={"first": 50})
```

The arguments that socialreaper names itself, such as `since`, `sort` and
`limit`, are still keywords. Any other keyword is a `TypeError`, where 2.0.0b1
sent it to the API. That goes for a misspelt argument, and for another platform's
word, such as `start_time` where the step has `since`. It also goes for names that
2.0.0b1 had and that have changed: `start_time` on X, `fromdate` on Stack Exchange
and `published_after` on YouTube are all `since` now. The
[changelog](changelog.md) lists the others.

On X, `params` takes the names that the API has. `poll_fields=["options"]` becomes
`params={"poll.fields": ["options"]}`, and `post_fields` becomes `post.fields`.

On the command line `-P first=50` works as before. `-P` with the name of one of the
step's options is no longer refused: it goes to the API under that name.

## From 2.0.0b2

These have other names or arguments now:

| 2.0.0b2 | 2.0 |
| --- | --- |
| `kick.categories("chess")` | `kick.search_categories("chess")` |
| `statuses(exclude_replies=True)` on Mastodon | `statuses(exclude="replies")` |
| `statuses(exclude_reblogs=True)` on Mastodon | `statuses(exclude="reposts")` |
| `posts(filter="posts_no_replies")` on Bluesky | `posts(exclude="replies")` |
| `posts(filter="posts_and_replies_only")` on Bluesky | `posts(exclude="reposts")` |
| `comments(direct=True)` on Hacker News | `replies()` |
| `x.paginate(path)`, and `x.call(...)` for a list | The same with `limit=` |

These have the same name and do something else:

- `tools.download()` raises an error where it returned `None`.
- After a failed `collect()`, `error.checkpoint` is where that `collect()` started.
- `take_while()` on the posts of several accounts goes on with the next account.

The [changelog](changelog.md) has the rest.
