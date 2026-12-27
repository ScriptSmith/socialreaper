# socialreaper

[![CI](https://github.com/ScriptSmith/socialreaper/actions/workflows/ci.yml/badge.svg)](https://github.com/ScriptSmith/socialreaper/actions/workflows/ci.yml)
[![Documentation](https://readthedocs.org/projects/socialreaper/badge/?version=latest)](https://socialreaper.readthedocs.io)
[![PyPI](https://img.shields.io/pypi/v/socialreaper)](https://pypi.org/project/socialreaper/)

socialreaper collects public data from social media platforms through their
official APIs: Bluesky, Facebook, GitHub, Hacker News, Kick, Mastodon,
Pinterest, Stack Exchange, Threads, Tumblr, Twitch, X, and YouTube.

![On the command line, socialreaper writes the comments on every video of a YouTube channel to a CSV file while a progress line counts them. It saves an X account's posts to a JSON Lines file with a checkpoint: it waits out the rate limit and stops at Ctrl-C, saving its progress, and the same command run again continues to the end. Then, in Python's asyncio REPL, it prints a Bluesky account's three newest posts, collects pins from Pinterest, livestreams on Kick, posts on a Mastodon hashtag and the top 30 Hacker News stories at the same time with asyncio.gather, and prints the top three stories](https://raw.githubusercontent.com/ScriptSmith/socialreaper/main/docs/demo.svg)

```python
from socialreaper import Bluesky, HackerNews, Mastodon
from socialreaper.tools import write_csv, write_jsonl

hackernews = HackerNews()
bluesky = Bluesky()
mastodon = Mastodon("https://mastodon.social")

queries = {
    "hackernews": hackernews.search("chess", limit=5).comments(limit=20),
    "bluesky": bluesky.profile("bsky.app").posts(limit=100),
    "mastodon": mastodon.hashtag("chess", limit=100),
}
for platform, query in queries.items():
    write_jsonl(query, f"{platform}.jsonl")

stories = hackernews.search("chess", limit=500)
popular = stories.where(lambda story: story["points"] > 100)
write_csv(popular.select("title", "points", "url"), "popular.csv")
```

These three need no account, so this runs as it is. With a key from each of the
others, the same loop collects from them too:

```python
from socialreaper import Pinterest, Twitch, X, YouTube

youtube = YouTube.from_env()
x = X.from_env()
twitch = Twitch.from_env()
pinterest = Pinterest.from_env()

queries = {
    "youtube": youtube.search("chess", limit=10).comments(limit=100),
    "x": x.search("#chess", limit=100),  # X bills every post it returns
    "twitch": twitch.game("Chess").clips(limit=100),
    "pinterest": pinterest.trending_keywords(params={"include_keywords": "chess"}),
}
```

From the command line:

```sh
socialreaper hackernews search chess --limit 5 comments --limit 20 -o hackernews.jsonl
socialreaper bluesky profile bsky.app posts --limit 100 -o bluesky.jsonl
socialreaper mastodon --instance-url https://mastodon.social hashtag chess --limit 100 -o mastodon.jsonl
socialreaper youtube search chess --limit 10 comments --limit 100 -o youtube.jsonl
socialreaper twitch game Chess clips --limit 100 --select title,view_count,url -o clips.csv
```

- Start from an account, a post or a search, and chain to what is connected
  to it. The same shape works on every platform.
- Every query works with `for` and with `async for`.
- Rate limits are waited out and failures retried. An interrupted collection
  continues from a checkpoint instead of starting again.
- Any endpoint is reachable by path, by OpenAPI operation id, or with
  GraphQL, with the same paging and retries.
- A command line that mirrors the Python API.
- Platforms it does not include can be written in your own code, with the
  same queries, checkpoints and command line.

See the [documentation](https://socialreaper.readthedocs.io), the
[guide to migrating from 1.x](https://socialreaper.readthedocs.io/en/latest/migrating.html)
and the [changelog](https://github.com/ScriptSmith/socialreaper/blob/main/CHANGELOG.md).

## Install

```sh
pip install "socialreaper>=2.0.0b2"
```

Version 2.0 is in beta. Without a version, `pip install socialreaper` gives
1.0.3, which has none of what is described here, until 2.0 is final.

socialreaper needs Python 3.11 or later. For the command line, the `cli`
extra adds a progress display:

```sh
pip install "socialreaper[cli]>=2.0.0b2"
```

To use the command line without installing anything, run it with
[uv](https://docs.astral.sh/uv/):

```sh
uvx "socialreaper[cli]>=2.0.0b2" mastodon --instance-url https://mastodon.social hashtag python --limit 20
```

## Credentials

Most platforms need a key or token from a developer account; the
[platform pages](https://socialreaper.readthedocs.io/en/latest/platforms/index.html)
link to where to get one. Bluesky, GitHub, Hacker News, Mastodon and Stack
Exchange need none for public data. X charges for what it returns. Pass
credentials to the client, or put them in environment variables or a `.env`
file (copy [`.env.example`](https://github.com/ScriptSmith/socialreaper/blob/main/.env.example))
and use `from_env()`:

```python
from socialreaper import Twitch

twitch = Twitch(client_id="...", client_secret="...")
twitch = Twitch.from_env()
```

## Examples

The games and categories that match "chess" on Twitch and on Kick, mixed
into one list with the platform each came from, then saved as JSON and as
CSV:

```python
from socialreaper import Kick, Twitch
from socialreaper.tools import write_csv, write_json

twitch = Twitch.from_env()
kick = Kick.from_env()

categories = [
    *twitch.search_categories("chess", limit=20).map(lambda game: {"platform": "twitch", **game}),
    *kick.categories("chess", limit=20).map(lambda category: {"platform": "kick", **category}),
]
write_json(categories, "categories.json")
write_csv(categories, "categories.csv")
```

Comments on a channel's most discussed videos, cut down to four values each:

```python
from socialreaper import YouTube
from socialreaper.tools import get, write_csv

youtube = YouTube.from_env()
videos = youtube.channel("@BBCNews").videos(limit=50)
discussed = videos.where(lambda video: int(get(video, "statistics.commentCount", 0)) > 500)

comments = (
    discussed.comments(limit=100)
    .map(lambda thread: thread["snippet"]["topLevelComment"])
    .select(
        "id",
        video="snippet.videoId",
        author="snippet.authorDisplayName",
        text="snippet.textOriginal",
    )
)
write_csv(comments, "comments.csv")
```

Posts with a hashtag on X, Bluesky, Threads and Mastodon at the same time,
then one person's posts on each:

```python
import asyncio
from socialreaper import Bluesky, Mastodon, Threads, X


async def main():
    x = X.from_env()
    bluesky = Bluesky()
    threads = Threads.from_env()
    mastodon = Mastodon(instance_url="https://mastodon.social")

    tagged = await asyncio.gather(
        x.search("#python", limit=100).acollect(),
        bluesky.search("#python", limit=100).acollect(),
        threads.search("python", mode="tag", limit=100).acollect(),
        mastodon.hashtag("python", limit=100).acollect(),
    )
    alice = await asyncio.gather(
        x.user("alice_example").posts(limit=100).acollect(),
        bluesky.profile("alice.example.com").posts(limit=100).acollect(),
        threads.profile("alice_example").posts(limit=100).acollect(),
        mastodon.account("alice@example.com").statuses(limit=100).acollect(),
    )
    print([len(posts) for posts in tagged], [len(posts) for posts in alice])


asyncio.run(main())
```

Every answer to the top Python questions on Stack Overflow. If the script
stops part way, running it again carries on from where it stopped:

```python
from socialreaper import StackExchange
from socialreaper.tools import write_jsonl

stackoverflow = StackExchange.from_env()
query = stackoverflow.questions(tagged="python", sort="votes", limit=100).answers()
write_jsonl(query.resumable("answers.checkpoint"), "answers.jsonl")
```

Any GitHub REST operation, by its id in GitHub's OpenAPI description:

```python
from socialreaper import GitHub

github = GitHub.from_env()
for issue in github.call(
    "issues/list-for-repo", owner="python", repo="cpython", state="closed", limit=200
):
    print(issue["number"], issue["title"])
```

## Command line

```sh
socialreaper twitch user twitchdev videos --limit 20 -o videos.csv
socialreaper youtube channel @BBCNews videos --limit 200 comments -o comments.jsonl --checkpoint comments.state
socialreaper --help
```

`--select` keeps the values you name, as `select()` does in Python. Each is a
path, which also names the column, or `NAME=PATH`:

```sh
socialreaper youtube channel @BBCNews videos --limit 50 comments --limit 100 \
  --select id,video=snippet.videoId,text=snippet.topLevelComment.snippet.textOriginal \
  -o comments.csv
```

## Development

```sh
uv sync
uv run pytest
```

See [development](https://socialreaper.readthedocs.io/en/latest/development/index.html)
for the checks CI runs and for recording tests against the real APIs.

## Licence

MIT
