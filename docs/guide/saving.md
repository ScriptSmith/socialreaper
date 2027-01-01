# Saving results

Items are dictionaries, so anything that stores dictionaries will do.
`socialreaper.tools` has writers for the three formats people ask for most. There is
a recipe for [a SQLite database](recipes.md#items-into-sqlite).

## One call

Each function takes any iterable of items, a query included, and returns how
many it wrote. `write_jsonl` writes each item as it comes. `write_csv` and
`write_json` keep the items in a temporary file and write theirs at the end. None
of them holds the results in memory.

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
write_csv(more, "items.csv", fields=["id", "user.name", "text", "tags.0"], append=True)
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

(adding-to-a-file)=
With `append=True`, `write_csv` needs `fields`, and the file has to start with the
header that they give. Otherwise it raises
{class}`~socialreaper.ConfigurationError` before any request is sent. The other
rows are not looked at. With `headers=False` nothing is. `write_jsonl` looks at
nothing either, and starts a new line if the file does not end with one. Both add
in UTF-8 only.

Take care when opening a CSV of other people's text in a spreadsheet. Text
from an API goes into the cells as it is, and a spreadsheet treats a cell that
starts with `=`, `+`, `-` or `@` as a formula. A comment or a user name can
then run a formula when the file is opened, such as one that sends the
sheet's contents to a website. Import the file with every column as text, or
check such cells first.

**JSON** and CSV are written to a new file that takes the place of the old one
once it is complete, so the file is never left half written. Rows that
`append=True` adds to a CSV go at its end, and are taken off again if writing them
fails.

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
### When the file cannot be written

`write_jsonl` writes each item as it comes. If one cannot be written whole, for
example because the disk is full, the part of it is taken off again, and the file
has every item before it.

A CSV or JSON file is written when everything has been collected. If that fails,
a file already at the path stays as it was, and the error says where the items
are:

```text
OSError: [Errno 28] No space left on device (the rows are in
/tmp/socialreaper-k3x9qa2b.jsonl): 'items.csv'
```

That is the file in which they waited. It has the items as the API returned them,
as JSON Lines. Only you can read it, and nothing deletes it but you or your system.

If there is no room for an item in that file, the error names the file, and the
items before it are written to the CSV or JSON file as after any other failure.
The environment variable `TMPDIR` names another directory for it.

A [resumable query](resuming.md) keeps its items beside the checkpoint file
instead, and the next run needs no request to write the CSV or JSON file from
them.

## One item at a time

The writer classes take items as you have them, which is what an `async for`
loop or a loop that also does other work needs:

```python
from socialreaper.tools import CsvWriter, JsonlWriter

with JsonlWriter("items.jsonl") as out:
    async for item in query:
        out.write(item)
```

`JsonlWriter` writes each item as it arrives. `CsvWriter` cannot know its columns
until it has seen every item, so it keeps the items in a temporary file and writes
the CSV when it is closed.

An exception that leaves the `with` block before the first item leaves the
file as it was. `close()` cannot tell a failure from an end without items, so
a loop that calls it instead of using `with` replaces the file either way.

With a {meth}`~socialreaper.Query.resumable` query, give the writer the query's
iterator as `iterator`. The writer then saves the checkpoint whenever its own file
is up to date, so a run that is killed neither repeats an item nor loses one:

```python
iterator = aiter(query.resumable("items.checkpoint"))
with CsvWriter("items.csv", iterator=iterator) as out:
    async for item in iterator:
        out.write(item)
```

`write_csv`, `write_jsonl` and `write_json` do this by themselves.
[](resuming.md#the-output-of-several-runs) says what happens to the output from
one run to the next.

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

It returns the path, and raises an {class}`~socialreaper.ApiError` if the server answers
with anything but 200, of the same class as for any other request. Images and videos
are deleted over time, so a loop over many of them should go past those that are gone:

```python
from socialreaper import NotFoundError

for video in videos:
    try:
        download(video["thumbnail_url"], f"thumbnails/{video['id']}.jpg")
    except NotFoundError as error:
        print(error)
```

The file appears at the path only once all of it has arrived. A download that fails
part way raises {class}`~socialreaper.NetworkError` and leaves a file already
at the path as it was. No client sends the request, so a failed download is
not retried.
