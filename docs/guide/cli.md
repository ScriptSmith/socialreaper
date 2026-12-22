# The command line

Installing socialreaper adds a `socialreaper` command that runs collections
from a shell, with no Python to write. Install it with the `cli` extra to get
a progress display:

```sh
pip install "socialreaper[cli]>=2.0.0b1"
uvx "socialreaper[cli]>=2.0.0b1" --help    # or run it without installing
```

```sh
socialreaper twitch user twitchdev videos --limit 20
```

The line reads like the Python API. After the platform come the steps of a
query, each followed by its arguments and options, chained one after another.
That line is `Twitch.from_env().user("twitchdev").videos(limit=20)`.

```sh
socialreaper twitch top-games --limit 5 streams --limit 10 --language en -o streams.csv
```

The command is generated from the Python API, so every starting point, edge
and option that a platform has in Python is there, under the same name with
dashes for underscores.

## Finding your way

```sh
socialreaper --help                          # the list of platforms, and the options that go anywhere
socialreaper twitch --help                   # credentials and starting points, with an example
socialreaper twitch user --help              # a step's arguments and options, and what can follow
socialreaper twitch user twitchdev --help    # the same, part way along a chain
```

Help needs no credentials and sends no requests. It is wrapped to the width of
the terminal, or to 79 columns when it goes to a file or a pipe. The options
that go anywhere on the line, such as `-o` and `--total`, are only in the
first of these.

`help` is a word too, at the start or right after the platform:
`socialreaper help`, `socialreaper help twitch user` and
`socialreaper twitch help`. Further along the line it would be a value, so use
`--help` there. `socialreaper platforms` prints the list of platforms alone.

`python -m socialreaper` is the same command, for when the program is not on
your `PATH`. Its help shows the commands in that form.

`--load MODULE` adds the platforms a module of your own defines, and the
`SOCIALREAPER_PLATFORMS` environment variable names modules to load on every
run. [](own-platforms.md) describes both.

## Completion in your shell

`socialreaper completion bash`, `zsh` or `fish` prints a script that has the
shell complete the command when you press Tab. For bash, add this line to
`~/.bashrc`:

```sh
eval "$(socialreaper completion bash)"
```

For zsh, add this one to `~/.zshrc`, below the line that runs `compinit`:

```sh
eval "$(socialreaper completion zsh)"
```

For fish, save the script once:

```sh
socialreaper completion fish > ~/.config/fish/completions/socialreaper.fish
```

Tab completes platforms and their settings, starting points and the steps that
can follow, the options of the step you are at, the options that go anywhere,
and the values of an option with a fixed set, such as `--sort`. After `-o`,
`--checkpoint` and `--env-file` it completes names of files. zsh and fish also
show what each step and option does.

The script asks the installed command each time, so it stays right when you
upgrade. That sends no request and needs no credentials. It does load the
modules that `--load` on the line and `SOCIALREAPER_PLATFORMS` name, as running
the line would, and completes the platforms in them. `python -m socialreaper` is
not completed.

## Credentials

Credentials come from environment variables named
`SOCIALREAPER_<PLATFORM>_<FIELD>`, or from a `.env` file in the current
directory (`--env-file` names another). `socialreaper PLATFORM --help` lists
the variables a platform uses. Settings can also be given after the platform
name, which is useful for ones that are not secret:

```sh
socialreaper stackexchange --site superuser questions --tagged windows-11 --limit 50
```

A yes-or-no setting is a flag, like a step's yes-or-no options:
`socialreaper pinterest --sandbox boards`.

Avoid putting secrets on the command line, where other users of the machine
and your shell history can see them.

## Output

Results go to standard output as JSON Lines, one item per line, ready for
tools such as `jq`:

```sh
socialreaper twitch top-games --limit 10 | jq -r .name
```

On a terminal each item is indented and coloured instead, which is easier to
read but is no longer one item per line. `--pretty` and `--color` change that
(`auto`, `always` or `never`), and setting the `NO_COLOR` environment variable
turns colour off. `always` applies to a file that `-o` names as well.

`-f` chooses another format, and `-o -` means standard output, as leaving `-o`
out does. CSV comes all at once when the run ends, since its columns depend on
every item:

```sh
socialreaper twitch top-games --limit 100 -f csv | gzip > games.csv.gz
```

On a terminal, control characters in the text of an item are shown as escapes,
so that they cannot do anything there: `\x9b` in a CSV, and `\u009b` in JSON,
which any JSON reader turns back into the character. An error message, which can
repeat what the API answered, has them as in a CSV. Files and pipes get the
text as it came, also with `--color always` or `--pretty always`. A terminal
that `-o` names, such as `/dev/tty`, is treated as one.

When the items go to a file or a pipe, or are CSV, a progress line on the
terminal shows how many have come and how fast, the requests sent, how many
requests the rate limit has left (where the platform says), and how long any
wait for a rate limit or a retry has to go. With `--total` it has a bar and an
estimate of the time left. It needs the `cli` extra, and a line says so when that is missing.
`--progress never` turns both off.

```text
⠼ Mastodon → posts.jsonl ━━━━━━━━━━━━╺━━━  800/1000 52/s 0:00:04 21 requests, 279 left
```

Without a progress line, as in cron or when the items go to the terminal, each
wait of five seconds or more for a rate limit prints a line on standard error:

```text
github: rate limit reached; waiting 12m 40s (Ctrl-C to stop, --max-wait to limit)
```

| Option | Meaning |
| --- | --- |
| `-o FILE`, `--output FILE` | Write to a file. `-` is standard output. |
| `-f FORMAT`, `--format FORMAT` | `jsonl`, `json` or `csv`. Defaults to the file's extension, else `jsonl`. |
| `--append` | Add to the file that `-o` names instead of replacing it. |
| `--flatten` | Flatten nested items into one level, lists included: `user.name`, `tags.0`. For JSON and JSON Lines; CSV is the same with it or without. |
| `--with-parent KEY` | Add the id of the item each result came from, under `KEY`. See [](queries.md). |
| `--common` | Give posts, comments and the like the same six keys on every platform. |
| `--select PATHS` | Keep only these values of each item: paths separated by commas, each `PATH` or `NAME=PATH`. Can be given more than once, which adds up. |
| `--total N` | Stop after N items in total, whatever the steps' own limits. |
| `--pretty WHEN` | Indent JSON: `auto` (on a terminal), `always` or `never`. |
| `--color WHEN` | Colour JSON: `auto` (on a terminal), `always` or `never`. |
| `--progress WHEN` | Show progress: `auto` (on a terminal, when the items go elsewhere), `always` or `never`. |

These options can go anywhere on the line.

A name that ends in the extension of another format, such as `.tsv`, `.xlsx` or
`.gz`, is refused, since the command cannot write it. With `-f`, any name is
used as it is. A named pipe or a device such as `/dev/null` takes every format.

Before the first request, the command checks that it can write to the files that
`-o` and `--checkpoint` name, without changing or making them. If it cannot, or
if writing fails later, as when the disk is full, it says so and exits with
status 2. A CSV that it is to add rows to must be in UTF-8, and it checks that
too. If a CSV cannot be written at the end, its rows go to a JSON Lines file
in the temporary directory, which the message names. With `--checkpoint` the next
run collects them again. JSON and JSON Lines are written as the items come, so
the file has those from before the failure, each of them whole. An array lacks
its `]` if there is no room for that either. See
[](#when-writing-fails).

A run that fails, or is stopped, before its first item leaves the file that
`-o` names as it was, and says so. One that fails after some items writes
those, and one that ends without any items leaves the file empty (`[]` in
JSON).

In CSV, each value of a nested object has a column, such as `user.name`, and
a list goes into one cell as JSON. See [](saving.md).

`--select` keeps only some values of each item, which suits CSV. Each entry
is a path, keys joined by dots, which also names the value, or `NAME=PATH`
to name it yourself:

```sh
socialreaper youtube channel @BBCNews videos --limit 10 comments \
  --select id,video=snippet.videoId,text=snippet.topLevelComment.snippet.textOriginal \
  -o comments.csv
```

A path that an item does not have gives `null`, or an empty cell in CSV.
In CSV each value has one column, in the order given, and a list or an
object goes into its cell as JSON. A number in a path is a position in a
list, so `--select id,tags.0` keeps the first tag only. With `--with-parent`,
the key it adds is kept as well. [](queries.md) has more on paths.

If no item of the run had a path, a line on standard error says so when the
run ends, with the keys that the last item did have:

```text
no item written had anything at titel; check the path. The last one had: id, title
```

`--common` gives posts, comments and the like the same keys on every platform:
`platform`, `id`, `url`, `author`, `created_at` and `text`, which are also the
columns of a CSV, in that order. So the posts of two platforms fit into one file:

```sh
socialreaper bluesky search "solar eclipse" --limit 100 --common -o eclipse.csv
socialreaper hackernews search "solar eclipse" --limit 100 --common -o eclipse.csv --append
```

It comes before `--select`, wherever the two are on the line, so
`--common --select platform,text` keeps two of the six. The key of
`--with-parent` is kept after them. A step whose items have no such values, such
as one that gives users, is refused before the first request, and the message
names the steps that have them. [](queries.md#the-same-values-on-every-platform)
says what each value is on each platform.

## Long collections

```sh
socialreaper youtube channel @BBCNews videos --limit 200 comments \
    -o comments.jsonl --checkpoint comments.state
```

With `--checkpoint FILE`, a checkpoint is saved in the file as the collection
runs. If the run stops, because of an error, a quota, Ctrl-C, `kill`, a closed
terminal or a crash, run the same command again: it continues from where it
stopped and adds to the output. When the collection has finished, running it
again does nothing. Output is added to only once an earlier run has written
some: if they all stopped before their first item, the file is replaced as
usual.

- JSON Lines output, to a file or to standard output, gets the items a page
  at a time, just before the next request, and the checkpoint is saved right
  after. A run that is stopped while it writes a page, which in practice
  takes `kill -9`, running out of memory, a crash or a power cut, can leave
  part of that page in the output without recording it, and the run that
  continues writes those items again. If they matter, drop the lines that came
  before with `awk '!seen[$0]++' comments.jsonl`. An item that changed between
  the two runs, such as one with more likes, is another line. To drop that too,
  go by what identifies the items of that platform, which is not always `id`:
  posts on Bluesky have a `uri`. Nothing is ever cut from the file but an item
  that was not written to its end, and a line on standard error says so. In
  output with `--pretty always` or `--color always`, which is not JSON Lines,
  that stays too. Several commands can add to one file with `--append`, each with
  its own checkpoint.
- CSV is written when the run ends, so after a run that crashes outright, or
  that cannot write it, the next one starts again from the last run that ended.
  Closing the terminal or losing an ssh connection ends a run like Ctrl-C, so the
  CSV is written. Under `nohup` the run goes on.
  While the file is written, Ctrl-C and `kill` are ignored, so a second one does
  not lose it. From 1,000 rows on, a line on standard error says that the file
  is being written. On standard output each run prints a CSV of its own, with a
  header row.
- A JSON array in a file cannot be added to, so `--checkpoint` refuses `-o` with
  JSON. On standard output each run prints an array of its own.
- The file belongs to one command, and any other command refuses it. What
  counts is the platform, the steps and their arguments, however they are
  written: `--limit 12` is `--limit=12`, and options can come in another order.
  Settings after the platform name, credentials among them, are not stored in
  the file and can change between runs, and so can options such as `-o`,
  `--total` and `-v`. A setting that says where the data comes from, such as
  the instance of Mastodon, has to stay the same.
- `--select` and `--common` can change between runs too, but what is written
  already stays as it is. A JSON Lines file then has items of both shapes, and
  a CSV has the columns of both, with blanks where a row lacks one.
- The number given to a step's `--limit` can change between runs. A higher one
  continues from where the step stopped. It is refused for a later step, such
  as `comments` above, once the run has gone past a video that had more
  comments than the old limit, since the rest of them would stay missing. Go on
  with the old limit, or delete the file to start again. Giving a step a
  `--limit` that it did not have, or taking one away, makes another command.
- A `--total` counts the items of every run together. A run that stopped at
  its `--total` can be continued with a higher one, or with none. The `--limit`
  of `paginate` and `call` works the same way.
- The value of a parameter or option with a credential's name, such as
  `access_token=...` after `paginate`, is not stored, nor is a password in a URL,
  and the command continues after it has changed. A line on standard error then
  names the parameter, because `key` or `token` can be something other than a
  credential. Commands that differ only in such a value need a file each.
- A checkpoint file made by another version of socialreaper may be refused;
  delete it to start again. The files of `resumable()` in Python are of another
  kind, and neither can continue the other's.

| Option | Meaning |
| --- | --- |
| `--checkpoint FILE` | Save a checkpoint in the file, and continue from it if the file exists. |
| `--skip-errors` | When one item or its children cannot be read (deleted, private), carry on with the next. |
| `--max-wait SECONDS` | Longest rate-limit wait to sit out. `0` never waits, `-1` waits as long as it takes. The default is 15 minutes. |
| `--page-size N` | Ask for at most N items in each request. The default is as many as the API allows, or as few as a step's `--limit` needs. Not for `paginate` and `call`. |
| `-v`, `-vv` | Log waits and retries, or every request, to standard error. |
| `-q`, `--quiet` | Say nothing on standard error when all is well. |

The last line on standard error says how many items were written to the file, and
what may be missing from it:

```text
wrote 1,000 items to repos.jsonl; GitHub may have more than it gives
wrote 412 items to comments.jsonl; skipped 3 items with errors; there may be more past --limit
```

- "GitHub may have more than it gives" means that a list ended at a cap of the
  platform, such as the first 1,000 results of a search, or that a search ran out of
  time. A line before it says which, and names the request. Not every platform says
  that it has more: see [](resuming.md#why-a-run-stopped).
- "there may be more past --limit" means that a limit stopped the run or one of its
  lists. If `--total` stopped it, the line names that instead. It is not there when
  the API has said that there is nothing more.
- "skipped 3 items with errors" counts the items whose children are missing or
  incomplete because of an error. `--skip-errors` skips those, and some steps go past
  an error that is normal for them without it, such as `comments` on a video that has
  them turned off. In a run that continues from a checkpoint, the line has the number
  for all the runs as well.

Without `-o` the line comes only if something was skipped or the platform may have
more.

The file of `--checkpoint` has the same for all the runs together, as JSON. `ended`
is `complete`, `limit`, `cap`, `error` or `stopped`, or `null` while a run goes on.
`skipped` is a number, and `first_skipped` has the step, the id and the error of the
first 100.

If `--skip-errors` skipped something, and neither this run nor an earlier one with
the same checkpoint wrote any items, the run has failed. It leaves the output file
as it was, and its checkpoint does not move on, so the same command tries what was
skipped again.

`-q` is for cron, which sends a mail for whatever a job prints:

```sh
0 6 * * * socialreaper twitch top-games --limit 100 -o ~/games.csv -q
```

It turns off the lines that ask nothing of you: how many items were written, that
a run goes on from a checkpoint or had finished before, waits for a rate limit,
and requests that were sent again. On a terminal it turns off the progress line. A
run that fails still says why, how many items it wrote and how to go on. Skipped
errors, a platform that may have more than it gives, paths of `--select` that no item
had and parameters of `-P` that look misspelt are still named. What you ask for by
name shows as well: the log with `-v`, and the progress line with
`--progress always`.

## Exit status

Scripts can depend on these:

| Status | Meaning |
| --- | --- |
| 0 | The run finished. |
| 1 | It failed and would fail again: something does not exist or is not allowed, the API refused the request, or `--skip-errors` skipped something and there was nothing to write. |
| 2 | The command line is wrong, an argument or a setting has a value it cannot have, or the output or the checkpoint cannot be written. |
| 3 | It stopped, and the same command can go on later: a quota or a spending cap is used up, a rate limit lasts longer than `--max-wait`, the network failed, or the API answered with a 5xx error after every retry. |
| 4 | Credentials are missing, or the API did not accept them. |
| 130 | Interrupted, by Ctrl-C, `kill` or a closed terminal. |
| 141 | Whatever read the output stopped early, as `head` does. Nothing is printed, and with `--checkpoint` the items written before it are recorded. The rows of a CSV come all at once, so none of them are. |

This continues a long collection every hour until it is finished, and stops at
any failure that waiting would not help:

```sh
until socialreaper youtube channel @BBCNews videos comments \
    -o comments.jsonl --checkpoint comments.state
do
    code=$?
    [ $code -eq 3 ] || exit $code
    sleep 3600
done
```

## Arguments

- A step's required arguments are positional: `user twitchdev`.
- A step that takes several values, such as ids, takes every word up to the
  next step, and its help shows it as `IDS ...`:
  `socialreaper hackernews items 8863 121003 comments` gives the comments on
  two items, and
  `socialreaper github repos python/cpython pallets/flask commits --limit 5` five
  commits of each repository. Any other step refuses a word too many.
- A positional value that starts with `-` goes after `--`, which makes the
  next word a value whatever it looks like:
  `socialreaper youtube video -- -kJQP7kiw5Fk comments`.
- A word that names a step that can follow starts that step, unless the step
  before it still needs a required value (one is enough for `IDS ...`). So
  `socialreaper stackexchange questions answers` gives the answers to every
  question.
- A search whose words are optional refuses such a word when nothing comes
  before it, as in `socialreaper hackernews search comments`, since it could
  mean either. `search -- comments` searches for "comments", and
  `search --query '' comments` gives the comments on everything. After an
  option of the search the word is the step:
  `search --author pg comments`.
- Its options are `--name value` or `--name=value`. A value that would
  read as another option, such as `--limit`, needs the second form. Yes-or-no
  options are `--name` and `--no-name`.
- An option that takes several values, such as the languages of Twitch's
  `streams`, can be given more than once: `--language en --language de`. One
  that takes a single value, such as `--limit`, can be given only once, and so
  can the options that go anywhere on the line, such as `-o` and `--total`.
  `--select` and `--load` can be given again, and add up.
- A positional argument that has a name in Python can be written as an option
  too, as in `twitch user --login twitchdev`, but not both ways in one step.
  Words fill the arguments in order, those given as options included, so
  `bluesky search --query cats dogs` is refused. What `youtube video VIDEO` and
  `hackernews items IDS ...` start from has no name, and is always given as
  words. A step's help says which arguments have an option.
- An argument that is a dictionary in Python, such as the variables of GitHub's
  `graphql`, is a JSON object: `--variables '{"owner": "cli", "name": "cli"}'`.
- An option with fixed values refuses any other: `--state opne` on GitHub's
  `issues` is an error that lists them, and so does the step's help. Upper and
  lower case count.
- `--limit` and `--total` take 0 or more. Without them you get every item. A step
  that has to be given a limit, as those of X have because X charges for each
  item, takes `--limit none` for that.
- `-P name=value` passes any other parameter straight to the API:
  `-P first=50`. A name the step has an option for, such as `limit`, is
  refused: use the option. If the option has fixed values, `-P` gives it one
  that is not among them, such as `-P sort=random`, for when the API knows more
  than socialreaper does. Any other name goes to the API as it is. If it looks
  like a mistake, a line on standard error says so:
  `search sends sorted to the API as it is; did you mean --sort?`

## Any endpoint

```sh
socialreaper twitch fetch chat/settings broadcaster_id=141981764
socialreaper twitch paginate chat/emotes/global -o emotes.csv
socialreaper github operations stargazers
socialreaper github call issues/list-for-repo owner=python repo=cpython state=closed --total 200
```

Each `name=value` is a parameter of the API. A word that starts with `-` is an
option of the command, such as `--limit`, and one it does not have is refused:
write `state=closed`, not `--state=closed`. Put `--` before a path that starts
with `-`.

`paginate` and `call` stop after N items with `--limit N`. It can be given
only once, as after a step, and it works like `--total`: with both, the run
stops at the smaller.

`fetch` prints one response as JSON, or writes it to the file `-o` names. Of the
other output options it takes `--pretty`, `--color` and `-f json` or `-f jsonl`,
which come to the same. `paginate` and `call` follow pages and take all of them but
`--common`, since only a platform's own steps say what their items are.
`operations` takes none. Options that would change nothing are not refused:
`--progress` and `--skip-errors` for `fetch`, and those two, `--pretty` and
`--color` for `operations`. None of the four commands takes `--page-size`, since
each API has a name of its own for it: write `per_page=20` for GitHub. See
[](any-endpoint.md).
