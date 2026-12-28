# Getting started

## Install

socialreaper needs Python 3.11 or later. Version 2.0 is a release
candidate, so name the version. Without one you get 1.0.3 until 2.0 is final.

```sh
pip install "socialreaper>=2.0.0rc1"
```

or, in a project managed with [uv](https://docs.astral.sh/uv/):

```sh
uv add "socialreaper>=2.0.0rc1"
```

For the [command line](guide/cli.md), install `socialreaper[cli]>=2.0.0rc1`
instead, which adds a progress display.

## Collect something

Hacker News needs no account, so this runs as it is:

```python
from socialreaper import HackerNews

hackernews = HackerNews()

for story in hackernews.search("chess", limit=10):
    print(story["points"], story["title"])
```

A client's methods name a starting point, here a search. Each returns a lazy
query. Nothing is requested until you loop over it, and then pages are fetched
as you go. Items are the API's own JSON objects, as dictionaries.

## Go from one thing to another

Methods on what a query returns follow edges from there, so a collection reads
like a path through the platform. Bluesky answers most public reads without an
account too:

```python
from socialreaper import Bluesky

bluesky = Bluesky()

# The 20 newest posts of an account, and up to 5 replies to each.
for reply in bluesky.profile("bsky.app").posts(limit=20).replies(limit=5):
    print(reply["post"]["author"]["handle"], reply["post"]["record"]["text"])
```

`limit` is the most items for that step, for each parent: 5 replies to every
post, not 5 in all. For a total, end the query with `.limit(5)`.

## Give it credentials

Hacker News takes no credentials. Bluesky, GitHub, Mastodon and Stack Exchange
work without them and give more with them. The other platforms want a key or a
token, usually from a developer account. Each platform's page under
[](platforms/index.md) says how to get one, what it can read and what it costs.

Pass credentials to the client, or keep them out of your code in environment
variables named `SOCIALREAPER_<PLATFORM>_<FIELD>` and let `from_env()` find
them. YouTube has one, a free API key:

```python
from socialreaper import YouTube

youtube = YouTube(api_key="...")

# Read SOCIALREAPER_YOUTUBE_API_KEY from the environment, and from ./.env if there is one
youtube = YouTube.from_env()

# Read another file instead of ./.env
youtube = YouTube.from_env(env_file="~/secrets/youtube.env")
```

A `.env` file is a list of `NAME=value` lines. Copy
[`.env.example`](https://github.com/ScriptSmith/socialreaper/blob/main/.env.example)
from the repository to start one, and keep it out of version control. Variables
set in the environment win over the file's, unless they are empty.

## Save it

```python
from socialreaper.tools import write_csv, write_jsonl

videos = youtube.channel("@BBCNews").videos(limit=10)

write_csv(videos, "videos.csv")
write_jsonl(videos.comments(limit=100), "comments.jsonl")
```

CSV flattens nested objects into columns such as `snippet.title`, and puts a
list into one cell as JSON. JSON Lines keeps each item exactly as the API
returned it. See [](guide/saving.md).

A long collection can be stopped and continued. See [](guide/resuming.md).

## Use it asynchronously

The same queries work with `async for`, and `acollect()` gives a list, so
collections from several platforms can run at once without threads:

```python
import asyncio
from socialreaper import HackerNews, Mastodon


async def main():
    async with HackerNews() as hackernews, Mastodon("https://mastodon.social") as mastodon:
        stories, statuses = await asyncio.gather(
            hackernews.search("chess", limit=50).acollect(),
            mastodon.hashtag("chess", limit=50).acollect(),
        )
    print(len(stories), len(statuses))


asyncio.run(main())
```

## Or skip Python

The `socialreaper` command runs the same chains from a shell:

```sh
socialreaper hackernews top --limit 20 -o top.csv
```

See [](guide/cli.md).
