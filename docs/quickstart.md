# Getting started

## Install

socialreaper needs Python 3.11 or later. Version 2.0 is in beta, so name the
version. Without one you get 1.0.3 until 2.0 is final.

```sh
pip install "socialreaper>=2.0.0b1"
```

or, in a project managed with [uv](https://docs.astral.sh/uv/):

```sh
uv add "socialreaper>=2.0.0b1"
```

For the [command line](guide/cli.md), install `socialreaper[cli]>=2.0.0b1`
instead, which adds a progress display.

## Get credentials

Every platform wants you to identify yourself, usually with a key or token
from a developer account. Each platform's page under [](platforms/index.md)
says how to get one and what it can read.

Pass credentials to the client, or keep them out of your code in environment
variables named `SOCIALREAPER_<PLATFORM>_<FIELD>` and let `from_env()` find
them:

```python
from socialreaper import Twitch

twitch = Twitch(client_id="...", client_secret="...")

# Read the environment, and ./.env if there is one
twitch = Twitch.from_env()

# Read another file instead of ./.env
twitch = Twitch.from_env(env_file="~/secrets/twitch.env")
```

A `.env` file is a list of `NAME=value` lines. Copy `.env.example` from the
repository to start one, and keep it out of version control. Variables set in
the environment win over the file's, unless they are empty.

## Collect something

A client's methods name a starting point. Methods on what they return follow
edges from there, so a collection reads like a path through the platform:

```python
from socialreaper import Twitch

twitch = Twitch.from_env()

for video in twitch.user("twitchdev").videos(limit=20):
    print(video["created_at"], video["title"])
```

Each step returns a lazy query. Nothing is requested until you loop over it,
and then pages are fetched as you go. Items are the API's own JSON objects, as
dictionaries.

Chain further to go from one kind of item to another. `limit` is the most
items for that step, per parent:

```python
# The 10 most watched games, and the 5 biggest streams in each.
for stream in twitch.top_games(limit=10).streams(limit=5):
    print(stream["game_name"], stream["user_name"], stream["viewer_count"])
```

## Save it

```python
from socialreaper.tools import write_csv, write_jsonl

write_csv(twitch.user("twitchdev").videos(limit=100), "videos.csv")
write_jsonl(twitch.top_games(limit=10).streams(limit=5), "streams.jsonl")
```

CSV flattens nested objects into columns such as `user.name`, and puts a list
into one cell as JSON. JSON Lines keeps each item exactly as the API returned
it. See [](guide/saving.md).

## Use it asynchronously

The same queries work with `async for`, so collections from several accounts
or platforms can run at once without threads:

```python
import asyncio
from socialreaper import Twitch


async def main():
    async with Twitch.from_env() as twitch:
        videos, clips = await asyncio.gather(
            twitch.user("twitchdev").videos(limit=50).acollect(),
            twitch.user("twitchdev").clips(limit=50).acollect(),
        )
    print(len(videos), len(clips))


asyncio.run(main())
```

## Or skip Python

The `socialreaper` command runs the same chains from a shell:

```sh
socialreaper twitch user twitchdev videos --limit 20 -o videos.csv
```

See [](guide/cli.md).
