# socialreaper

[![CI](https://github.com/ScriptSmith/socialreaper/actions/workflows/ci.yml/badge.svg)](https://github.com/ScriptSmith/socialreaper/actions/workflows/ci.yml)
[![Documentation](https://readthedocs.org/projects/socialreaper/badge/?version=latest)](https://socialreaper.readthedocs.io)
[![PyPI](https://img.shields.io/pypi/v/socialreaper)](https://pypi.org/project/socialreaper/)

socialreaper collects public data from social media platforms through their
official APIs: Bluesky, Facebook, GitHub, Hacker News, Kick, Mastodon,
Pinterest, Stack Exchange, Threads, Tumblr, Twitch, X, and YouTube.

![On the command line, socialreaper writes the comments on every video of a YouTube channel to a CSV file while a progress line counts them. It saves an X account's posts to a JSON Lines file with a checkpoint: it waits out the rate limit and stops at Ctrl-C, saving its progress, and the same command run again continues to the end. Then, in Python's asyncio REPL, it prints a Bluesky account's three newest posts, collects pins from Pinterest, livestreams on Kick, posts on a Mastodon hashtag and the top 30 Hacker News stories at the same time with asyncio.gather, and prints the top three stories](https://raw.githubusercontent.com/ScriptSmith/socialreaper/main/docs/demo.svg)

```python
from socialreaper import YouTube

youtube = YouTube.from_env()
for comment in youtube.channel("@BBCNews").videos(limit=10).comments(limit=100):
    print(comment["snippet"]["topLevelComment"]["snippet"]["textOriginal"])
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
and the [changelog](CHANGELOG.md).

## Install

```sh
pip install socialreaper
```

socialreaper needs Python 3.11 or later. For the command line, the `cli`
extra adds a progress display:

```sh
pip install "socialreaper[cli]"
```

To use the command line without installing anything, run it with
[uv](https://docs.astral.sh/uv/):

```sh
uvx "socialreaper[cli]" mastodon --instance-url https://mastodon.social hashtag python --limit 20
```

## Credentials

Most platforms need a key or token from a developer account; the
[platform pages](https://socialreaper.readthedocs.io/en/latest/platforms/index.html)
link to where to get one. Hacker News and Mastodon need none for public data. Pass credentials to the client, or put them in
environment variables or a `.env` file (copy [`.env.example`](.env.example))
and use `from_env()`:

```python
from socialreaper import Twitch

twitch = Twitch(client_id="...", client_secret="...")
twitch = Twitch.from_env()
```

## Examples

The biggest streams in the five most watched games on Twitch, saved to CSV:

```python
from socialreaper import Twitch
from socialreaper.tools import write_csv

twitch = Twitch.from_env()
write_csv(twitch.top_games(limit=5).streams(limit=20), "streams.csv")
```

Posts on a Mastodon hashtag and on Bluesky at the same time:

```python
import asyncio
from socialreaper import Bluesky, Mastodon


async def main():
    mastodon = Mastodon(instance_url="https://mastodon.social")
    bluesky = Bluesky()
    toots, skeets = await asyncio.gather(
        mastodon.hashtag("python").limit(100).acollect(),
        bluesky.profile("bsky.app").posts(limit=100).acollect(),
    )
    print(len(toots), len(skeets))


asyncio.run(main())
```

Every answer to the top Python questions on Stack Overflow. If the script
stops part way, running it again carries on from where it stopped:

```python
from socialreaper import StackExchange
from socialreaper.tools import write_jsonl

stackoverflow = StackExchange.from_env()
query = stackoverflow.questions(tagged="python", sort="votes", limit=100).answers()
write_jsonl(query.resumable("answers.progress"), "answers.jsonl")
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

## Development

```sh
uv sync
uv run pytest
```

See [development](https://socialreaper.readthedocs.io/en/latest/development/index.html)
for the checks CI runs and for recording tests against the real APIs.

## Licence

MIT
