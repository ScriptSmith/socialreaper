# YouTube

Collects public data from the YouTube Data API v3: channels, their uploaded
videos and playlists, video details and statistics, comment threads and their
replies, search results and the most-popular chart.

Not available with an API key, and not covered: the list of comments a
channel holds for review, caption text, members, anything selected as "mine",
and dislike counts (owner only since 2021). Community posts are in a pilot
limited to projects that YouTube has approved, with general availability
planned for 2027. Activities, subscriptions and `videos:batchGetStats` have no
friendly method but are reachable with `youtube.fetch()` and, where they have
pages, `youtube.paginate()`. [Live chat](#live-chat) is read with
`youtube.fetch()` only.

## Credentials

The module needs an API key, not OAuth. Google's
[authorization guide](https://developers.google.com/youtube/data/guides/authentication)
explains how to create one. The key's Google Cloud project must have the
YouTube Data API v3 enabled. A key is free and needs no review.

| Constructor argument | Environment variable |
| --- | --- |
| `api_key` | `SOCIALREAPER_YOUTUBE_API_KEY` |

```python
from socialreaper import YouTube

youtube = YouTube(api_key="...")
youtube = YouTube.from_env()
```

The key is sent in the `X-Goog-Api-Key` header, so it never appears in a URL,
a log line or an error message.

## Examples

A channel's 50 newest videos with their statistics:

```python
for video in youtube.channel("@BBCNews").videos(limit=50):
    print(
        video["snippet"]["publishedAt"], video["snippet"]["title"], video["statistics"]["viewCount"]
    )
```

The comments on those videos, with the video each thread belongs to:

```python
threads = youtube.channel("@BBCNews").videos(limit=50).comments(limit=100)
for thread in threads:
    top = thread["snippet"]["topLevelComment"]["snippet"]
    print(thread["snippet"]["videoId"], top["authorDisplayName"], top["textDisplay"])
```

Every comment thread on a channel in one stream, which costs far less quota
than going video by video:

```python
for thread in youtube.channel("@BBCNews").comments(text_format="plainText"):
    ...
```

All the replies to the most relevant threads of one video, saved to CSV:

```python
from socialreaper.tools import write_csv

replies = (
    youtube.video("https://www.youtube.com/watch?v=XffqnCQMxnk")
    .comments(sort="relevance", limit=20)
    .replies()
    .with_parent("thread_id")
)
write_csv(replies, "replies.csv")
```

Search results with full video details, asynchronously:

```python
results = youtube.search("solar eclipse", since="2026-08-01", region_code="US", limit=100)
async for video in results.videos():
    print(video["id"], video["contentDetails"]["duration"], video["statistics"].get("viewCount"))
```

Carrying on the next day after the quota ran out:

```python
from socialreaper import QuotaExceededError

query = youtube.channel("@BBCNews").videos().comments()
try:
    for thread in query:
        save(thread)
except QuotaExceededError as error:
    store(error.checkpoint)  # later: query.resume(checkpoint)
```

### Live chat

Each answer with messages of a live chat says in `pollingIntervalMillis` how long to
wait before the next request, and YouTube refuses one that comes sooner. Read the
chat with `fetch()` in a loop that waits. `paginate()` does not wait:

```python
import time

from socialreaper import ForbiddenError

video = youtube.video("https://www.youtube.com/live/VIDEO_ID", parts="liveStreamingDetails").one()
params = {
    "liveChatId": video["liveStreamingDetails"]["activeLiveChatId"],
    "part": "id,snippet,authorDetails",
}
while True:
    try:
        page = youtube.fetch("liveChat/messages", params=params)
    except ForbiddenError as error:
        if error.code == "liveChatEnded":
            break
        raise
    for message in page["items"]:
        print(message["snippet"]["publishedAt"], message["snippet"].get("displayMessage"))
    if "offlineAt" in page:
        break
    params["pageToken"] = page["nextPageToken"]
    time.sleep(page["pollingIntervalMillis"] / 1000)
```

The first answer has the newest messages, and each one after it has what was written
since. The loop ends when the broadcast does.

The id of the chat is in the video's `liveStreamingDetails`, as `activeLiveChatId`.
A video has it only while its chat is open, so the chat of a broadcast that is over
can't be read. YouTube answers its id with the error `liveChatEnded`.

A request costs five quota units and not one, so a day's 10,000 units are enough for
2,000 requests. At one every two seconds that is a little over an hour. Wait longer
than YouTube asks to make them last.

## Methods

| Starting point | Returns |
| --- | --- |
| `channel(channel)`, `channel(username=...)`, `channels(channels)`, `channels(usernames=...)` | channels |
| `video(video)`, `videos(videos)`, `popular(region_code="US", category_id=None)` | videos |
| `playlist(playlist)` | playlists |
| `comment_thread(thread)` | comment threads |
| `search(query, type="video", sort="relevance", ...)` | search results |

| From | Edges |
| --- | --- |
| channels | `videos(since=)`, `uploads(since=)`, `comments()`, `playlists()`, `search()` |
| videos | `comments()` |
| search results | `videos()`, `comments()` |
| comment threads | `replies()` |
| playlists | `items()`, `videos()` |

A channel can be given as its id (`UC...`), its handle with or without the
`@`, or a `youtube.com` URL of the form `/channel/<id>`, `/@handle` or
`/user/<name>`. A video or playlist can be given as its id or its URL, and a
comment thread as its id or the URL that YouTube gives for its first comment
(`watch?v=<id>&lc=<id>`). URLs count on YouTube's own sites only, so that a wrong
link is noticed: `youtube.com`, also with `www.`, `m.`, `music.` or `studio.`,
`youtu.be`, `youtube-nocookie.com`, `youtubekids.com` and `youtubeeducation.com`.
One on another site raises `ConfigurationError`.

`channel()` with an id, `video()`, `videos()`, `playlist()` and
`comment_thread()` skip the lookup request when only their edges are used
(a channel's `videos()` and `uploads()` still ask for the one part that holds
its uploads playlist id).

`channels()` looks up 50 ids in one request, and handles and usernames in one
each. The channels known by id come first, then those by handle, then those by
username. Every request costs one quota unit, so ids are the cheaper way to name
many channels.

`channel(...).videos()` reads the channel's uploads playlist and then looks
the videos up 50 at a time, so it returns full video resources. `uploads()`
returns the playlist items alone (titles and ids, no statistics), and
`search()` is the route socialreaper 1.x took: it can sort and filter by date
but draws on the much smaller search quota. The uploads playlist is newest
first, except that a broadcast that is live can come before videos published
after it.

`since` on `videos()` and `uploads()` reads the playlist from the newest video and
stops at the first older one, as [](../guide/queries.md#date-ranges) explains. That
costs far less than a search. A scheduled broadcast or premiere counts by when it was
set up, one that is live by when it began, and a broadcast that is over by when its
recording came out. Its date changes each time, so runs on two days can both have it.

`comments()` returns the API's comment threads. Each holds its top-level
comment at `snippet.topLevelComment` and its first five replies, oldest
first, at `replies.comments`. `replies()` returns every reply as a comment of
its own, oldest first; it uses the replies a thread already holds when those
are all there are, and asks the API otherwise.

`since` is inclusive. Both `search()` methods also take `until`, which is not. They
and `comments()` on videos and search results take `sort`, which the API calls
`order`. YouTube has no parameter for the direction.

`parts` chooses the parts of a channel, video or playlist to ask for. The
number of parts does not change what a request costs. Any other parameter of
the underlying API method goes in `params` by its own name, for example
`youtube.search("cats", params={"videoEmbeddable": "true"})`.

### Coming from socialreaper 1.x

| 1.x | 2.0 |
| --- | --- |
| `search(query)` | `search(query)` |
| `search_comments(query)` | `search(query).comments()` |
| `channel(channel_id)` | `channel(channel_id).videos()`, or `.search()` for the old behaviour |
| `channel_comments(channel)` | `channel(channel).comments()` |
| `video(video_id)` | `video(video_id)` |
| `video_comments(video_id)` | `video(video_id).comments()`, then `.replies()` for the replies |
| `thread_replies(thread_id)` | `comment_thread(thread_id).replies()` |

1.x yielded threads and replies in one mixed stream; 2.0 keeps them apart.

## Limits

- YouTube limits how much you ask per day, not how fast. A project gets
  10,000 units a day and every request this module makes costs one unit, so
  a page of 100 comment threads costs the same as a page of one. The client
  asks for full pages unless `limit` is smaller.
- Search is counted separately: 100 requests a day, 50 results each. A
  channel with thousands of videos cannot be listed through search in a day;
  `videos()` can.
- Quotas reset at midnight Pacific Time. The API never reports how much is
  left. When a quota runs out the client raises `QuotaExceededError` at once,
  without retrying; its `retry_after` is the time to the next reset and its
  `checkpoint` resumes the query.
- More quota needs a compliance audit by YouTube. Academic researchers can
  apply to the [YouTube Researcher Program](https://research.youtube.com/).
  YouTube may cut the quota of a project that has been inactive for 90 days.
- `comments()` skips a video whose comments are turned off, or that was
  removed after it was listed, and logs a warning. This applies to a single
  `video(...).comments()` too, which then returns nothing.
- The API's documentation does not say what it answers for the comments of a
  private or members-only video. If it is a refusal (`ForbiddenError`), it
  stops the query; add `.skip_errors()` to carry on past such videos.
- `channel(id).comments()` cannot tell a channel id that does not exist from
  a channel with comments turned off: the API answers `commentsDisabled` to
  both, so both return nothing and log a warning. A channel given by handle
  is looked up first and raises `NotFoundError` if it does not exist.
- `channel(...).comments()` can include threads that YouTube is holding for
  review. Their top-level comment has `moderationStatus: "heldForReview"`;
  comments that are published have no `moderationStatus` at all.
- A channel, video or playlist that does not exist raises `NotFoundError` for
  a single lookup and is left out of `channels([...])` and `videos([...])`.
- The uploads playlist may not reach back to a large channel's oldest
  videos. For one with 35,000 videos the API gives its size as 20,000.
- Counts are strings (`"viewCount": "15133"`), search result titles are
  HTML-escaped, and a channel's `subscriberCount` is rounded to three
  significant figures.
- Search results depend on the country the request comes from unless
  `region_code` is given.
- Replies fetched by `replies()` do not carry `snippet.videoId`; the thread
  does. `with_parent()` adds the thread's id to each reply.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.youtube.YouTube
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.Channels
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.Videos
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.SearchResults
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.CommentThreads
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.Comments
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.Playlists
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.PlaylistItems
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.youtube.CommentsDisabledError

.. autoclass:: socialreaper.platforms.youtube.ResourceNotFoundError
```
