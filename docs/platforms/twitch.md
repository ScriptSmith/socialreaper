# Twitch

Collects public data from the Twitch Helix API: users and channels, live
streams, videos, clips, games and categories, teams, and channel and category
search.

Follower lists, subscribers and chat messages are not available: Twitch only
gives them to a token that the broadcaster has granted. A channel's follower
count is readable with `twitch.fetch("channels/followers", params={"broadcaster_id": ...})["total"]`.

## Credentials

Register an application, as Twitch's
[Register Your App](https://dev.twitch.tv/docs/authentication/register-app/)
guide describes. It is free and needs no review, but the Twitch account must
have two-factor authentication turned on. Any redirect URL will do, for
example `http://localhost:3000`. The application's client id and a client
secret go here:

| Constructor argument | Environment variable |
| --- | --- |
| `client_id` | `SOCIALREAPER_TWITCH_CLIENT_ID` |
| `client_secret` | `SOCIALREAPER_TWITCH_CLIENT_SECRET` |
| `access_token` (optional) | `SOCIALREAPER_TWITCH_ACCESS_TOKEN` |

```python
from socialreaper import Twitch

twitch = Twitch(client_id="...", client_secret="...")
twitch = Twitch.from_env()
```

The client trades the id and secret for an app access token on first use and
gets a new one when it expires or is rejected. To use a token you already
have, pass `access_token` with the `client_id` it belongs to; it is used as it
is and not renewed.

## Examples

A channel's 50 most recent uploads:

```python
for video in twitch.user("twitchdev").videos(type="upload", limit=50):
    print(video["created_at"], video["title"], video["view_count"])
```

The most watched games right now and the top streams in each, with the game
each stream came from:

```python
streams = twitch.top_games(limit=5).streams(limit=20).with_parent("game")
for stream in streams:
    print(stream["game_name"], stream["user_name"], stream["viewer_count"])
```

Clips of a game from one month, saved to CSV:

```python
from socialreaper.tools import write_csv

clips = twitch.game("Chess").clips(since="2026-11-01", until="2026-12-01", limit=500)
write_csv(clips, "chess-clips.csv")
```

Live English-language channels that match a search, asynchronously:

```python
async for channel in twitch.search_channels("speedrun", live_only=True, limit=100):
    print(channel["display_name"], channel["game_name"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `user(login)`, `user(id=...)`, `users(logins, ids=...)` | users |
| `search_channels(query, live_only=False)` | users (channel search results) |
| `game(name)`, `game(id=...)`, `games(names, ids=...)`, `top_games()`, `search_categories(query)` | games |
| `streams(game_id=, user_id=, user_login=, language=, type=)` | streams |
| `video(id)`, `videos(ids)` | videos |
| `clip(id)`, `clips(ids)` | clips |
| `team(name)`, `team(id=...)` | teams |

| From | Edges |
| --- | --- |
| users | `videos(since=)`, `clips()`, `streams()`, `channels()`, `schedule()`, `teams()`, `emotes()` |
| games | `streams()`, `videos()`, `clips()` |
| streams | `users()`, `games()` |
| videos | `users()` |
| clips | `broadcasters()`, `creators()`, `games()` |
| teams | `users()` |

A positional string is a login or an exact game name; ids are passed by
keyword. A user can also be given as `@login` or as the address of the channel,
and a video, a clip and a team as their addresses:
`twitch.clip("https://clips.twitch.tv/<id>")`. The address of a game does not
have its exact name in it, so it finds nothing. `user(id=...)` and `game(id=...)` skip
the lookup request when only their edges are used.

`clips()` on users and games takes `since`, which is inclusive, and `until`,
which is not. `since` alone covers one week, and `until` needs `since`.

`videos()` on users takes `since` alone, which is inclusive too and goes by
`published_at`. The query reads from the newest video and stops at the first older
one, as [](../guide/queries.md#date-ranges) explains. It needs the default
`sort="time"`, as the other two do not sort by date. The videos of a game have no
`since`. Twitch gives 500 of them at most, and a busy game can have that many in an
hour.

## Limits

- An application gets 800 requests a minute. The client reads Twitch's
  rate-limit headers and waits when the allowance runs out. Some endpoints
  also throttle for reasons of their own while requests are left, and then
  the client waits 5 seconds, then 10, doubling each time.
- One clips query returns about 1,000 clips at most, and videos of a game stop
  at 500. Twitch does not say when there are more, so nothing warns about it. To
  collect more clips, query one stretch of time after another with
  `since` and `until`.
- The list of live streams follows viewer counts as they change, so a long
  crawl can see a stream twice or miss one.
- A user, video or clip that does not exist is left out of batch lookups and
  raises `NotFoundError` for a single lookup.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.twitch.Twitch
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.twitch.Users
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.twitch.Games
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.twitch.Streams
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.twitch.Videos
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.twitch.Clips
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.twitch.Teams
   :members:
   :member-order: bysource
```
