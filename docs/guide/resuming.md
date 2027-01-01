# Resuming a collection

Long collections get interrupted: a quota runs out, a connection drops, a
laptop goes to sleep. Every query keeps a checkpoint as it goes, and can
start again from one instead of from the beginning.

A checkpoint is a small dictionary of plain data that says where the query
had got to: which page of which step, for which parent, and the ids of the
items it gave from that page. It can be stored as JSON.

The credentials that you give to the client are not in a checkpoint, not even where
an API repeats one in its link to the next page. A credential shorter than eight
characters is the exception: a value that has it in it is kept, unless it is the
parameter that the client adds. A token that you put into `params=`, `headers=` or
an argument of a step is saved like anything else there. Give it to the client if
you can, or keep the checkpoints as safe as the token.

## Starting the same script again

The simplest way is to give the query a checkpoint file with
{meth}`~socialreaper.Query.resumable`:

```python
from socialreaper.tools import write_jsonl

query = youtube.channel("@BBCNews").videos().comments()
write_jsonl(query.resumable("comments.checkpoint"), "comments.jsonl")
```

The first run starts from the beginning and keeps its place in
`comments.checkpoint` as it goes. If it stops for any reason, an error, a
quota, Ctrl-C or a crash, run the script again: it continues from where it
stopped, and adds to `comments.jsonl` instead of replacing it. Once the query has
finished, running the script again collects nothing; delete the checkpoint file to
start over. To collect what has come since, see
[the recipe for that](recipes.md#only-what-is-new-since-the-last-run).

The checkpoint moves on even while no items come, as in a query whose `where` keeps
one comment in a thousand, or an edge that is empty for most items. A quota
that runs out before the next item does not make the next run repeat those
requests.

A run that stops before its first item leaves `comments.jsonl` as it was. If
that is a file from some earlier collection, the next run does not add to it:
it replaces the file once it has an item, or ends without any.

The same works for a loop of your own:

```python
for comment in query.resumable("comments.checkpoint"):
    save(comment)
```

The file is written every ten seconds (`every=` changes that), when the query
stops with an error, when it finishes, and when the loop stops early, whether
by `break`, an exception or Ctrl-C. It only ever records items that the loop
has asked past, so nothing is skipped: the item the loop was on when it
stopped comes again, and after a hard crash so may the items of the last few
seconds. The writers of socialreaper take those off their files again (see
[below](#the-output-of-several-runs)).

That holds as long as `save` has stored each item by the time the loop asks
for the next. `collect()` gives you the items only at the end, so a run of it that
fails counts for nothing, and the next one starts where that one did.

`resumable()` goes after the last step of the query. Another step after it raises
`ConfigurationError`.

(the-output-of-several-runs)=
### The output of several runs

A writer that has the iterator of the query notes in the checkpoint file how long
its own file is. `write_jsonl`, `write_csv` and `write_json` do that by themselves
when they are given the query. In a loop of your own, give the iterator to the
writer:

```python
from socialreaper.tools import JsonlWriter

iterator = iter(query.resumable("comments.checkpoint"))
with JsonlWriter("comments.jsonl", iterator=iterator) as out:
    for comment in iterator:
        out.write(comment)
```

The next run then compares the file with what was noted:

- If the length is the same, it adds to the file.
- If the last run was killed and had written more by then, it takes that off and
  collects those items again. A warning in the `socialreaper` log says how many
  bytes it took off.
- If there is no file, or you give another path where there is none, it starts a new
  one with the items that are still to come.
- Anything else is a `ConfigurationError` before the first request, and the file
  stays as it is. That includes a file that you have changed since, even in a
  spreadsheet, and one that something else wrote.

A CSV or a JSON array cannot be added to a page at a time. So the items of all runs
are kept as JSON Lines in a file beside the checkpoint file, here
`comments.checkpoint.rows.jsonl`, and the whole output is made from it again at the
end of each run. Delete the two files together. A run that is killed leaves the
output as the run before it did, and the next one has its items.

Do not give `append=True` with a checkpoint file. On the first run it raises a
`ConfigurationError`, since the output has to belong to the query. Two queries with
a checkpoint file each need an output each.

A writer that is given something else around the query, such as a generator
expression or a progress bar, cannot tell that the query continues, and replaces its
file. Put the progress bar around the iterator in a loop like the one above. To
change the items, use {meth}`~socialreaper.Query.select`,
{meth}`~socialreaper.Query.map` or {meth}`~socialreaper.Query.where`, which return a
query (see [](queries.md)):

```python
query = youtube.channel("@BBCNews").videos().comments().resumable("comments.checkpoint")
write_csv(query.select("id", text="snippet.topLevelComment.snippet.textOriginal"), "comments.csv")
```

A writer of your own can ask {attr}`~socialreaper.Query.continuing` whether to add
to its output. It is true once earlier runs have given any items, or one has
finished. It counts the items that the loop has asked past, whether it wrote them or
not, so leave items out with `where` instead of in the loop.

### Which query a checkpoint belongs to

Use one checkpoint file per query. If a second iterator starts on the same file in
one process, the first one stops saving to it. The file records which query it belongs to,
and a different query refuses it with a `ConfigurationError`. A query is known
by its platform and its steps, with the arguments given to each, so changing
an argument of any step, adding or removing a `.limit()`, or giving a step a
`limit` it did not have or taking one away, makes a different query. The
numbers given as limits can change between runs, and so can the client's
`page_size`, the functions given to `map`, `where` and `take_while`, and the paths
given to `select`.

So can what is skipped. If every run stops at the same item, because it was deleted or
made private, add {meth}`~socialreaper.Query.skip_errors` to the query, or
`--skip-errors` to the command. The checkpoint file still belongs to it, and the
run goes on after that item.

The credentials of the client can change too, so a collection continues after you
have renewed a token. One that is typed into the query, in `params=`, in `headers=`
or as an argument of a step, is a part of the query like any other value, and a new
one makes a different query.

A limit counts items over all the runs together. A query that stopped at its
limit collects nothing more with the same limit, and a higher one continues
from where it stopped. That goes for `.limit()`, for the limit of the first
step, and for `x.user("NASA").posts(limit=500)`, which has one user.

A run asks for pages as large as its own limits and the client's `page_size`
allow. After a trial with `limit=5`, the same query with `limit=1000` asks for
the page it stopped in again as it was, if there was anything left on it, and
for full pages after that. It does not do so where another page size would mean
another place in the list, or could: on GitHub, Pinterest, Stack Exchange and
Tumblr, and in searches on Hacker News. There it goes on with pages of 5, which
takes many more requests. For a trial on one of these, put `.limit(5)` at the end
of the query, or `--total 5` on the command line. That does not change the size of
the pages, and the number can go up later.

A limit on a later step counts for each parent, as in
`channel.videos().comments(limit=20)`. A query does not go back to a video it
has finished with, so a higher limit could not get the rest of that video's
comments. Once a query has gone past a video that had more than 20, a higher
limit raises a `ConfigurationError` that names the step and both limits. Go on
with the old limit, or delete the checkpoint file to start again. As long as no
video has been cut short, the limit can go up. It can always be lowered, which
counts for the videos still to come.

A checkpoint file written by another version of socialreaper may be refused
too; delete it to start again. 2.0.0b2 refuses the files of 2.0.0b1.

The command line follows the same rules with `--checkpoint FILE`, and keeps the same
kind of file. A query in Python can continue it if it has the same steps and ends
with a `.limit()`, which `--total` stands for. See [](cli.md).

## After an error

An {class}`~socialreaper.ApiError` raised while iterating has the checkpoint
on it. Pass it to {meth}`~socialreaper.Query.resume` on a query built the
same way:

```python
import json
from socialreaper import ApiError

query = youtube.channel("@BBCNews").videos().comments()

try:
    for comment in query:
        save(comment)
except ApiError as error:
    with open("checkpoint.json", "w") as file:
        json.dump(error.checkpoint, file)
    raise
```

and later, perhaps the next day in a new process:

```python
with open("checkpoint.json") as file:
    checkpoint = json.load(file)

for comment in query.resume(checkpoint):
    save(comment)
```

This needs a loop that keeps each item as it comes. If `collect()` fails, you get none of
the items, and the checkpoint of its error is where that `collect()` started, which is
`None` for the beginning. `resume(None)` starts there.

A query from `resume()` gives only the items that are still to come. The writers in
`socialreaper.tools` refuse to replace a file that has something in it with those. Give
them `append=True` to add the rest to what the first run wrote, or use `resumable()`,
which does that by itself:

```python
write_jsonl(query.resume(checkpoint), "comments.jsonl", append=True)
```

`write_csv` needs `fields` for that, and `write_json` cannot add to a file.

`resume()` takes the checkpoint and `resumable()` the path of a file that it
keeps by itself. The file of `resumable()` holds more than the checkpoint, and a
query cannot have both.

The resumed query continues with the item after the last one you received.
It fetches the page it stopped on again and leaves out the items it has
given, going by their ids. If the list has not changed since, you get every item
once. [](#when-a-list-changes-between-runs) says what happens if it has.

## In the same process

The iterator itself stays usable after an error. Calling `next()` again
retries from the last checkpoint, so a loop can wait and carry on:

```python
import time
from socialreaper import QuotaExceededError, RateLimitError

iterator = iter(query)
while True:
    try:
        item = next(iterator)
    except StopIteration:
        break
    except QuotaExceededError:
        raise
    except RateLimitError as error:
        time.sleep(error.retry_after or 60)
        continue
    save(item)
```

A {class}`~socialreaper.QuotaExceededError` is a `RateLimitError` too, but it lasts
until a daily or monthly quota resets, or until you buy more credits on X. A loop that
waited a minute for it would not end.

## Saving checkpoints yourself

To keep checkpoints somewhere other than a file, keep the iterator and store
its `checkpoint` from time to time:

```python
iterator = iter(query)
for count, item in enumerate(iterator, start=1):
    save(item)
    if count % 500 == 0:
        store(iterator.checkpoint)
```

Asynchronous iterators have the same `checkpoint`:

```python
iterator = aiter(query)
async for item in iterator:
    await save(item)
    store(iterator.checkpoint)
```

`iterator.checkpoint` is always the place to continue from after the last
item returned. When the iterator stops with an error while it looks for the
next item, the checkpoint is as far as it got. It is `{"done": True}` once
the query has finished. When a limit stopped the query it is where the query
stopped instead, from which a query with a higher limit continues. When the
limit of a later step left items out on the way, it says that, so that a higher
one is refused.

## Why a run stopped

A loop over a query ends in the same way whether the query gave everything or
stopped at a limit. The iterator says which it was:

```python
iterator = iter(youtube.channel("@BBCNews").videos(limit=50).comments())
for comment in iterator:
    save(comment)

print(iterator.ended)  # "limit"
print(iterator.skipped, "videos skipped")
for skip in iterator.first_skipped:
    print(skip.step, skip.parent, skip.error)
```

`iterator.ended` is one of these, or `None` while the run goes on:

| `ended` | Meaning |
| --- | --- |
| `"complete"` | The query gave everything that the API has for it, or came to the end that `take_while` or a step's `since` sets. |
| `"limit"` | A limit stopped the query, or one of its lists, and there may be more. |
| `"cap"` | The platform did not give all of a list: the list ended at a cap, or a search ran out of time and may have missed some. |
| `"error"` | An error was raised. The query can continue from the checkpoint. |
| `"stopped"` | You closed the iterator, or Ctrl-C or the end of its task interrupted it. |

- A list with exactly as many items as its limit counts as complete if the answer
  with the last of them said that there are no more. If it did not, the query does
  not send a request to find out, and `ended` is `"limit"`.
- A cap goes before a limit. The rest of a list that ended at a cap is missing
  whatever the limit is, and a higher limit does not get it. A warning in the
  `socialreaper` log names the request. For a search it also says how many items match.
- A search on GitHub can run out of time. It then gives the results that it had found,
  and may have missed others. The query still reads all of its pages, logs one warning
  for the search and has `ended` at a `"cap"`. If a limit stops it before the page that
  says so, `ended` is `"limit"`.
- Only some platforms say that they have more than they give: GitHub in its
  searches and long lists, Hacker News in searches by relevance, and Facebook in
  long lists. A list that ends at another cap, such as the 1,000 clips of a query on
  Twitch, looks like any other that has ended, and counts as complete. The page of
  each platform lists the caps that are known.
- After a `break` out of a loop, `ended` is `None` until you call `close()`, since
  the iterator can still go on.

`iterator.skipped` counts the parents that the query went past because of an
error, as {meth}`~socialreaper.Query.skip_errors` and some edges do. A parent
that failed after some of its items counts too, and so does each one of a request
for several. `iterator.first_skipped` has the first 100 of them, each with the name
of the step, the id of the parent and the text of the error. If the query starts from
one thing, that has `None` as its id, and one of several has the name or id that it was
asked for by.

The files of `resumable()` and `--checkpoint` hold the same under the names
`ended`, `skipped` and `first_skipped`. There `ended` is `null` while the query
runs, and stays so if the process is killed. A run that continues from the file
goes on counting from what it says, and a cap that an earlier run came to still
counts. A query that is given a checkpoint with `resume()` starts at zero.

## When a list changes between runs

Posts are added and deleted while a collection waits for its next run. Most
lists are paged with a cursor, which points to a place among the items. On
those, a resumed query gives every item that is still there once, whatever
was added or deleted in the meantime:

- Items that are new on the page it stopped in are given too. Those that are
  new on earlier pages are not, since it does not go back to them.
- When it stopped part way through one item's children, such as a post's
  comments, it continues them when it comes to that post again, even if newer
  posts come first now. If the post is gone, so are the rest of its comments.
- Videos, users and other things that are looked up by id, up to 100 in a
  request, continue with the ids it had still to ask for.

Some lists have numbered pages, or count how many items to pass over. There a
deletion moves every later item up. If two posts from pages 1 to 3 are
deleted before a query continues on page 4, it does not get the first two
posts that page 4 used to have. New posts at the top do the opposite, and as
many items come again. A run that is never interrupted has the same problem
with changes made while it reads the list. These lists are:

- most lists on GitHub, and all of them on Stack Exchange;
- searches on Hacker News, except those sorted by date once they pass 1,000
  hits;
- searches, trends and the directory on Mastodon.

Where the API can sort such a list oldest first, new items go to the end and
move nothing. To leave out repeats, compare the ids of the items.

## What to keep in mind

- A checkpoint belongs to the query that made it. Resume it on a query built
  with the same steps and arguments. A checkpoint that one of the query's
  steps could not have made is refused with a `ConfigurationError`.
- Platforms decide how long a page cursor stays valid. Most last for hours or
  days; a very old checkpoint may be refused, and the query then has to start
  again.
- A checkpoint holds the ids given from one page. On Hacker News that can be
  1,000 of them, which makes a checkpoint of about 10 kilobytes.
- socialreaper 1.x resumed with `page_jump(count)`, which fetched and threw
  away pages to get back to its place. Checkpoints replace it.
