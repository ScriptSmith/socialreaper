# Recipes

Examples for jobs that come up often. Change the accounts and the names of the
files, and follow the links to read how each part works.

## Names or ids from a file

Steps such as `profiles`, `users` and `videos` take
[several values](queries.md#several-accounts). If `names.txt` has one on each line,
this collects three posts from each account, in the shells of Linux and macOS:

```sh
socialreaper bluesky profiles $(cat names.txt) posts --limit 3 -o posts.jsonl
```

In PowerShell it takes two lines:

```powershell
$names = @(Get-Content names.txt)
socialreaper bluesky profiles @names posts --limit 3 -o posts.jsonl
```

These are for names that have no spaces and do not start with `-`, in a file without
blank lines. Python takes any file, also one that is longer than a command line, which
holds 32,767 characters on Windows and about a million on macOS:

```python
from socialreaper import Bluesky
from socialreaper.tools import write_jsonl

with open("names.txt", encoding="utf-8-sig") as file:
    names = [line.strip() for line in file if line.strip()]

write_jsonl(Bluesky().profiles(names).posts(limit=3), "posts.jsonl")
```

For a CSV, replace the `with` block. This reads the column `handle`:

```python
import csv

with open("accounts.csv", encoding="utf-8-sig", newline="") as file:
    names = [row["handle"] for row in csv.DictReader(file) if row["handle"]]
```

`utf-8-sig` is UTF-8, with or without the mark that Excel puts at the start of a file.

## A job that runs every day

Save this as `collect.sh` in a directory of its own, here `posts` in your home
directory:

```sh
#!/bin/sh
cd "$HOME/posts" || exit 1
for name in Mastodon MastodonEngineering; do
    start=$(( $(date +%s) - 3600 ))
    socialreaper mastodon --instance-url https://mastodon.social \
        account "$name" statuses --since "$(cat "$name.since")" \
        -o "$name.jsonl" --append -q &&
        echo "$start" > "$name.since"
done
```

Before the first run, write the day to start from into a file for each account, such as
`2026-12-01` into `Mastodon.since`. After that the script keeps a time there, in seconds
since 1970, which `--since` takes too.

- The time of an account changes only when its command succeeds. After a failure, or a day
  when the machine was off, the next run goes back to where the last good one began.
- It is an hour before the run began, because a post can show up in a list a little
  after its date. The posts of that hour come twice, and so can those that a failed run
  had written. [A database](#items-into-sqlite) keeps one of each.
- `--instance-url` is the server that the accounts are on. Another one can get their posts
  days late.
- A command succeeds all the same when `--skip-errors` or a step for several accounts, such
  as `accounts`, leaves an account out, and when a list ends at a cap of the platform. Do
  without the first two, and run the script often enough to stay below the cap.
- `--checkpoint` does not work here. Its file belongs to one query, and another
  `--since` makes another query.

Many steps take `--since`, and `--help` after a step says whether it does. For one that
does not, see [](#only-what-is-new-since-the-last-run).

This line in `crontab -e` runs the script at six every morning. Look into `errors.log` for
what went wrong:

```text
0 6 * * * sh "$HOME/posts/collect.sh" 2>> "$HOME/posts/errors.log"
```

- Cron looks for programs in a few directories only. In the script, replace
  `socialreaper` with the path that `command -v socialreaper` prints.
- Cron does not read your shell's profile. Put [credentials](cli.md#credentials) in a file
  called `.env` next to the script, and not on the command line, where other users of the
  machine can see them.
- In a crontab, `%` ends the command. Keep `date +%s` in the script.

## Items into SQLite

```python
import json
import sqlite3

from socialreaper import Mastodon

database = sqlite3.connect("mastodon.db")
database.execute("CREATE TABLE IF NOT EXISTS posts (list, id, item TEXT, PRIMARY KEY (list, id))")


def save(name, items):
    rows = [(name, item["id"], json.dumps(item)) for item in items]
    with database:
        database.executemany("INSERT OR REPLACE INTO posts VALUES (?, ?, ?)", rows)


mastodon = Mastodon("https://mastodon.social")
save("Mastodon", mastodon.account("Mastodon").statuses())
```

`name` says which list the items are from. An item that the list has already is replaced
with what the API says now, and one that is in two lists has a row for each. SQLite can
read the JSON, and `GROUP BY id` gives every item once:
`SELECT json_extract(item, '$.url') FROM posts GROUP BY id`.

Items of a Bluesky feed have their id in `item["post"]["uri"]`. Use a database for each
platform, and for each instance of Mastodon, since two of them can have the same id. In a
script for cron, `cd` to its directory first, as `collect.sh` does, or it makes a new
database somewhere else.

`save()` also takes the items of a file that the command line wrote. If one is in there
twice, the table gets the last. Give the file a name of its own, since it may not have all
of the account's posts:

```python
with open("Mastodon.jsonl", encoding="utf-8") as file:
    save("Mastodon.jsonl", map(json.loads, file))
```

## Only what is new since the last run

This works for any list that comes newest first, also if its step has no `since`. Put it
in place of the last line of the recipe for SQLite:

```python
from collections import deque


def save_new(name, query):
    rows = database.execute("SELECT id FROM posts WHERE list = ?", (name,))
    known = {id for (id,) in rows}
    latest = deque(maxlen=40)

    def goes_on(item):
        latest.append(item["id"] in known)
        return sum(latest) < 40

    save(name, query.take_while(goes_on))


for name in ["Mastodon", "MastodonEngineering"]:
    save_new(name, mastodon.account(name).statuses())
```

The first run reads each list to its end. A later one stops after 40 items in a row that
the list had before. One is not enough, because some lists have a pinned post at the top,
whatever its age, or a few items out of order. 40 is a page of Mastodon's statuses, so a
run with nothing new reads one page of each list.

`save()` writes nothing until the list has ended, so a run that stops partway leaves no
gap, and the next one reads the list from the top. If the first run takes hours, collect
the list with [`--checkpoint`](cli.md#long-collections) instead, which goes on where it
stopped. Once that has finished, load its file as above, but under the name of the list.

On a later run, a `limit`, a cap of the platform or several accounts in one query leave a
gap that is never filled. An old item that turns up below 40 known ones is not found
either, such as a post that the instance fetched late from another server.

## The number of posts on X before you pay for them

X charges for each post that a search returns, but a count of them is paid for by the
request. The page of X [has the code](../platforms/x.md#what-it-costs).
