# Moving from 1.x

socialreaper 2.0 is a rewrite. The platforms' APIs changed so much since 1.x
(2019) that most 1.x code could no longer work whatever the library did, so
2.0 takes the chance to fix the design as well. This page lists what changed
and how to update.

## In short

| 1.x | 2.0 |
| --- | --- |
| Python 3.6+ | Python 3.11+ |
| `requests` | `httpx`, with an asynchronous API as well |
| One method per path: `page_posts_comments(...)`, `channel_video_comments(...)` | Chained steps: `page(...).posts().comments()` |
| `count=`, `post_count=`, `comment_count=` | `limit=` on each step, `.limit(n)` for a total |
| `fbk.api.retry_rate`, `num_retries`, `log_function` | `retry=Retry(...)`, `max_wait=` and the standard `logging` module |
| `published_after=`, `published_before=`, and `before=` on Tumblr tags | `since=` and `until=` on every platform |
| `order=` on YouTube | `sort=`. `order=` is the direction, `"asc"` or `"desc"`, on the platforms that have one. |
| `page_jump(count)` to resume | Checkpoints: `query.resume(error.checkpoint)` |
| `IterIter(..., include_parents=True)` | `.with_parent()` |
| `skip_inner_errors=True` | `.skip_errors()` |
| `ApiError`, `FatalApiError`, `IterError` | A hierarchy that says what went wrong, under `ApiError`; see [](guide/errors.md) |
| `tools.CSV(data, file_name=...)`, `to_csv` | `tools.write_csv(items, path)` |
| `tools.to_json(data, filename)` | `tools.write_json(items, path)` |
| `tools.save_file(filename, source, folder)` | `tools.download(url, path)` |
| `tools.iter_print`, `tools.fill_gaps` | Removed |
| Keys in your code | `Client.from_env()` and a `.env` file |

## Platforms

| 1.x | 2.0 |
| --- | --- |
| `Facebook` | `Facebook`, on the current Graph API. Reading Pages you do not manage needs Meta's Page Public Content Access feature. Groups, events and public user data are no longer available from Meta. |
| `Twitter` | `X`, on API v2 with an app bearer token. API v1.1 and the four-part OAuth 1.0a credentials are gone. Reads are paid per item. |
| `Reddit` | Removed. Reddit stopped accepting new API applications in October 2026 and is closing public API access in 2027. |
| `Youtube` | `YouTube`, with a capital T. |
| `Tumblr` | `Tumblr`. Posts now come in the Neue Post Format by default (`npf=False` for the old one), and `blog_posts` returns all post types, not only text posts. |
| `Pinterest` | `Pinterest`, on API v5. It can read only the token owner's own account: other people's boards and pins, which 1.x read through API v1, are no longer available from Pinterest. |
| (partial `Twitch` class) | `Twitch`, complete. |
| | New: `Bluesky`, `GitHub`, `HackerNews`, `Kick`, `Mastodon`, `StackExchange`, `Threads`. |

## Examples

### Facebook

```python
# 1.x
fbk = Facebook("token")
comments = fbk.page_posts_comments("mcdonalds", post_count=100, comment_count=1000)

# 2.0
facebook = Facebook(access_token="token")
comments = facebook.page("mcdonalds").posts(limit=100).comments(limit=1000)
```

### Twitter

```python
# 1.x
twt = Twitter(app_key, app_secret, oauth_token, oauth_token_secret)
tweets = twt.user("XDevelopers", count=500)

# 2.0
x = X(bearer_token="...")
posts = x.user("XDevelopers").posts(limit=500)
```

### YouTube

```python
# 1.x
ytb = Youtube("key")
channel_id = ytb.api.guess_channel_id("BBCNews")[0]["id"]
comments = ytb.channel_video_comments(channel_id, video_count=50, comment_count=100)

# 2.0
youtube = YouTube(api_key="key")
comments = youtube.channel("@BBCNews").videos(limit=50).comments(limit=100)
```

### Saving to CSV

```python
# 1.x
from socialreaper.tools import CSV

CSV(list(posts), file_name="posts.csv")

# 2.0
from socialreaper.tools import write_csv

write_csv(posts, "posts.csv")
```

## Errors

1.x printed errors and sometimes yielded them as items. 2.0 raises them, and
retries what is worth retrying first. An error raised part way through a
collection carries a checkpoint, so nothing already collected is lost; see
[](guide/resuming.md).

## Behaviour that changed

- A limit no longer fetches one page more than it needs.
- `tools.flatten` works on Python 3.10 and later, and applies a custom
  separator at every level.
- A list goes into one CSV cell as JSON. 1.x gave each position a column of
  its own, which `tools.flatten` still does.
- Requests are no longer spaced out by a fixed number of seconds. Each client
  follows its platform's own rate-limit information instead.
