# socialreaper

socialreaper collects public data from social media platforms through their
official APIs, for research, archiving and analysis.

![On the command line, socialreaper writes the comments on every video of a YouTube channel to a CSV file while a progress line counts them. It saves an X account's posts to a JSON Lines file with a checkpoint: it waits out the rate limit and stops at Ctrl-C, saving its progress, and the same command run again continues to the end. Then, in Python's asyncio REPL, it prints a Bluesky account's three newest posts, collects pins from Pinterest, livestreams on Kick, posts on a Mastodon hashtag and the top 30 Hacker News stories at the same time with asyncio.gather, and prints the top three stories](demo.svg)

```python
from socialreaper import YouTube

youtube = YouTube.from_env()
for thread in youtube.channel("@BBCNews").videos(limit=10).comments(limit=100):
    comment = thread["snippet"]["topLevelComment"]["snippet"]
    print(comment["authorDisplayName"], comment["textOriginal"])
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
