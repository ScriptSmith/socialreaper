# Saving results

Items are dictionaries, so anything that stores dictionaries will do.
`socialreaper.tools` has writers for the three formats people ask for most.

## One call

Each function takes any iterable of items, a query included, and returns how
many it wrote. `write_jsonl` and `write_csv` collect the query as they write
it, so results are not held in memory first. `write_json` holds them all in
memory and writes the array at the end, so for a long collection use one of
the others.

```python
from socialreaper.tools import write_csv, write_json, write_jsonl

# One JSON object per line
write_jsonl(query, "items.jsonl")

# One row per item
write_csv(query, "items.csv")

# One JSON array
write_json(query, "items.json")
```

**JSON Lines** keeps each item exactly as the API returned it, is written
item by item, and can be added to later with `append=True`. It is the best
choice for long collections and for anything you will process with code.

**CSV** suits spreadsheets. Nested objects are flattened into columns named
by their path, and a list goes into one cell as JSON, whatever it holds:
`{"user": {"name": "ada"}, "tags": ["a", "b"]}` becomes the columns
`user.name`, which holds `ada`, and `tags`, which holds `["a", "b"]`. Items do
not all have the same keys, so the columns are the union of every key seen,
in the order first seen, with blanks where an item lacks one.

```python
# Only these columns, the last one being the first of the tags
write_csv(query, "items.csv", fields=["id", "user.name", "text", "tags.0"])

# Columns with names of your own
write_csv(query.select("id", author="user.name", text="text"), "items.csv")

# Add rows later
write_csv(more, "items.csv", append=True)
```

Each of `fields` is a path into the item, the same paths that
{meth}`~socialreaper.Query.select` and {func}`~socialreaper.tools.get` take.
A path that ends at a list or a dictionary gives one column, which holds it
as JSON: `fields=["user"]` gives `{"name": "ada"}`, where flattening gives the
column `user.name`. A field that is a key of the item, such as a name that
`select` gave, is used as it is. A path that no item has leaves its column
blank, and the writer logs a warning about it, since that is usually a typo.

A dictionary that `select` keeps is flattened, as in any item. To keep it in
one column, give the names as `fields` too:
`write_csv(selected, "items.csv", fields=["id", "user"])`.

Appending rows that bring new columns rewrites the file with the earlier
rows padded. A file written with `headers=False` has no column names to go
by, so appending to one needs `fields`, in the same order as before.

New rows are added in UTF-8, or in the `encoding` that you give. A file that is
in another one, such as a CSV saved by an older spreadsheet, raises
{class}`~socialreaper.ConfigurationError` before any request is sent. The whole
file is read to find that out, which takes up to a second or so for 200 MB.

socialreaper 2.0.0b1 and earlier gave each position of a list a column of its
own. Rows added to a file from one of them have their lists in new columns,
such as `tags` after `tags.0` and `tags.1`, and the earlier rows stay as they
were.

Take care when opening a CSV of other people's text in a spreadsheet. Text
from an API goes into the cells as it is, and a spreadsheet treats a cell that
starts with `=`, `+`, `-` or `@` as a formula. A comment or a user name can
then run a formula when the file is opened, such as one that sends the
sheet's contents to a website. Import the file with every column as text, or
check such cells first.

**JSON** is written to a temporary file that takes the place of the old one
once it is complete, so the file is never left half written. The same goes for
a CSV file, unless the new rows can be added at its end. If adding them fails,
they are taken off again.

A file that is replaced keeps its permissions, and a new one gets those that
your umask gives. If the path is a symbolic link, the file that it points to is
written and the link stays. In a directory where you can write the file but
make no new one, the file is written over in place, and a failure can leave it
half written.

Some APIs cut text off in the middle of an emoji and send half of it, which
no file can hold as it is. The writers keep it as the API sent it: JSON Lines
and JSON hold the JSON escape `\ud83d`, and a CSV cell holds the same six
characters.

## When a run fails

These rules are the same for all three formats:

- A query that fails before its first item, for example because a token has
  expired, leaves the file as an earlier run wrote it. If there was no file,
  none is made.
- A query that fails after some items replaces the file with those items. A
  [resumable query](resuming.md) then adds the rest when it is run again.
- A query that ends without any items replaces the file with an empty one,
  which is `[]` in JSON.

With `append=True`, what the file already holds is kept in every case.

A path that cannot be written, such as a directory or a file that is read-only,
is an error before any request is sent. The writer classes below check it when
they are made.

(when-writing-fails)=
### When the file cannot be written at the end

A CSV or JSON file is written when everything has been collected, and that can
fail too, for example because the disk is full. A file already at the path then
stays as it was, and what was collected goes to a JSON Lines file in the
temporary directory. The error names it:

```text
OSError: [Errno 28] No space left on device (the rows collected are in
/tmp/socialreaper-k3x9qa2b.jsonl): 'items.csv'
```

- Only you can read that file, and nothing deletes it but you or your system.
- The rows of a CSV are in it as the CSV would have had them: flattened, or cut
  down to `fields`, and with each list as text. The items of `write_json` are
  as the API returned them, without those that earlier runs put in the array.
- A [resumable query](resuming.md) does not count these items as collected. The
  next run collects them again and its output is complete, so you need the file
  only if you do not want to run the query again.
- If the temporary directory has no room either, which is likely when it is on
  the same disk, the items are lost and the error says so. The environment
  variable `TMPDIR` names another directory.

`write_jsonl` writes each item as it comes, so its file has every item up to
the one that failed. If a part of that one was written, it is taken off again.

After a crash or `kill -9`, the last item can still be there in part. The next
run that adds to the file drops that part before its first item, and logs a
warning with the number of bytes. A last line that is something else and not
JSON, as in a file of notes, raises {class}`~socialreaper.ConfigurationError`
before any request is sent, and the file stays as it is.

The rows of a CSV wait in the temporary directory while the query runs. If it
fills up before the end, the error names that directory, and the rows so far
are written to the CSV as after any other failure.

## One item at a time

The writer classes take items as you have them, which is what an `async for`
loop or a loop that also does other work needs:

```python
from socialreaper.tools import CsvWriter, JsonlWriter

with JsonlWriter("items.jsonl") as out:
    async for item in query:
        out.write(item)
```

`JsonlWriter` writes and flushes each item as it arrives. `CsvWriter` cannot
know its columns until it has seen every item, so it keeps rows in a
temporary file and writes the CSV when it is closed; memory use stays flat
however many items there are.

An exception that leaves the `with` block before the first item leaves the
file as it was. `close()` cannot tell a failure from an end without items, so
a loop that calls it instead of using `with` replaces the file either way.

With a {meth}`~socialreaper.Query.resumable` query, give `CsvWriter` the
query's iterator as `iterator`. Otherwise the query saves its checkpoint while
the rows are still in the temporary file, and if the process is killed the
next run skips items that the CSV never got. With `iterator`, the checkpoint
is saved once the CSV is written:

```python
query = query.resumable("items.checkpoint")
iterator = aiter(query)
with CsvWriter("items.csv", append=query.continuing, iterator=iterator) as out:
    async for item in iterator:
        out.write(item)
```

{attr}`~socialreaper.Query.continuing` is false on the first run, which
replaces a file already there, and true once an earlier run has given items
for the next to add to. `JsonlWriter` needs `append=query.continuing` as well,
but no `iterator`. `write_csv` and `write_jsonl` do all this by themselves.

## Flattening yourself

```python
from socialreaper.tools import flatten

flatten({"snippet": {"title": "Hi", "tags": ["a", "b"]}})
# {'snippet.title': 'Hi', 'snippet.tags.0': 'a', 'snippet.tags.1': 'b'}

flatten({"snippet": {"title": "Hi", "tags": ["a", "b"]}}, lists=False)
# {'snippet.title': 'Hi', 'snippet.tags': ['a', 'b']}
```

This is handy for sorting or filtering on a nested value, or for loading
items into pandas:

```python
import pandas

frame = pandas.DataFrame(flatten(item) for item in query)
```

## Downloading media

Items usually link to images and videos and do not contain them.
`download` saves one link to a file:

```python
from socialreaper.tools import download

download(video["thumbnail_url"], "thumbnails/video.jpg")
```

It returns `None` if the server answers with anything but 200. The file
appears at the path only once all of it has arrived. A download that fails
part way raises {class}`~socialreaper.NetworkError` and leaves a file already
at the path as it was. No client sends the request, so a failed download is
not retried.
