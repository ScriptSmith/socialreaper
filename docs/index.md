# socialreaper

socialreaper collects public data from social media platforms through their
official APIs, for research, archiving and analysis.

![On the command line, socialreaper writes the comments on every video of a YouTube channel to a CSV file while a progress line counts them. It saves an X account's posts to a JSON Lines file with a checkpoint: it waits out the rate limit and stops at Ctrl-C, saving its progress, and the same command run again continues to the end. Then, in Python's asyncio REPL, it prints a Bluesky account's three newest posts, collects pins from Pinterest, livestreams on Kick, posts on a Mastodon hashtag and the top 30 Hacker News stories at the same time with asyncio.gather, and prints the top three stories](demo.svg)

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
