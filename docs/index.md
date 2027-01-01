# socialreaper

socialreaper collects public data from social media platforms through their
official APIs, for research, archiving and analysis.

![On the command line, socialreaper writes the comments on every video of a YouTube channel to a CSV file while a progress line counts them, and head prints the first of them. It saves an X account's posts to a JSON Lines file with a checkpoint: it waits out the rate limit and stops at Ctrl-C, saving its progress, and the same command run again continues to the end. jq prints the time, text and likes of the last post. Then, in Python's asyncio REPL, it prints a Bluesky account's three newest posts, collects pins from Pinterest, livestreams on Kick, posts on a Mastodon hashtag and the top 30 Hacker News stories at the same time with asyncio.gather, and prints the platform, author and time of the first pin, Mastodon post and story](demo.svg)

```python
from socialreaper import Bluesky, Facebook, Pinterest, Twitch, X, YouTube
from socialreaper.tools import write_csv, write_jsonl

youtube = YouTube.from_env()
x = X.from_env()
bluesky = Bluesky()
facebook = Facebook.from_env()
twitch = Twitch.from_env()
pinterest = Pinterest.from_env()

queries = {
    "youtube": youtube.search("chess", limit=10).comments(limit=100),
    "x": x.search("#chess", limit=100),
    "bluesky": bluesky.search("#chess", limit=100),
    "facebook": facebook.page("chess").posts(limit=10).comments(limit=100),
    "twitch": twitch.game("Chess").clips(limit=100),
    "pinterest": pinterest.trending_keywords(params={"include_keywords": "chess"}),
}
for platform, query in queries.items():
    write_jsonl(query, f"{platform}.jsonl")

videos = twitch.game("Chess").videos(limit=500)
popular = videos.where(lambda video: video["view_count"] > 1_000)
write_csv(popular.select("title", "view_count", "url"), "popular.csv")
```

From the command line:

```sh
socialreaper youtube search chess --limit 10 comments --limit 100 -o youtube.jsonl
socialreaper x search "#chess" --limit 100 -o x.jsonl
socialreaper bluesky search "#chess" --limit 100 -o bluesky.jsonl
socialreaper kick search-categories chess livestreams --limit 50 -o kick.jsonl
socialreaper twitch game Chess clips --limit 100 --select title,view_count,url -o clips.csv
```

- **One way of working across platforms.** Start from an account, a post or
  a search, and chain to what is connected to it.
- **Synchronous or asynchronous.** Every query works with `for` and with
  `async for`.
- **Long collections survive interruptions.** Rate limits are waited out,
  failures retried, and an interrupted collection continues from a
  checkpoint.
- **Nothing out of reach.** Any endpoint can be called by path, by its
  OpenAPI operation id, or with GraphQL, with the same paging and retries.
- **A command line** that mirrors the Python API, writing JSON Lines, JSON or
  CSV.
- **Platforms of your own.** A platform socialreaper does not include can be
  written in your own code and gets the same queries, checkpoints and
  command line.

```{toctree}
:maxdepth: 2
:caption: Using socialreaper

quickstart
guide/queries
guide/saving
guide/errors
guide/resuming
guide/any-endpoint
guide/cli
guide/recipes
guide/own-platforms
migrating
```

```{toctree}
:maxdepth: 2
:caption: Platforms

platforms/index
```

```{toctree}
:maxdepth: 2
:caption: Reference

reference
development/index
changelog
```
