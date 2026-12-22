# Changelog

## 2.0.0b2 (unreleased)

Fixes and stricter checks since 2.0.0b1, and some names that change before 2.0
is final. The old names are gone without aliases.

### Before you upgrade

- The checkpoint files of `.resumable()` and `--checkpoint` from 2.0.0b1 are
  refused, also those of finished queries. Finish a collection on 2.0.0b1, or
  delete the file to start it again. Most checkpoints that you saved yourself
  for `.resume()` are refused too, and those that are not continue correctly.
- `replies()` on Mastodon gives the direct replies only, where it gave every
  reply under a status. Nothing warns about that. Use `conversation()` for all
  of them.
- Code and commands that name a date range, sort a list, read a list from CSV
  columns such as `tags.0`, set `version` on Facebook or Threads, or use a
  renamed step of Bluesky, Hacker News or Threads have to change. So does code
  that calls `save_progress()` or gives `CsvWriter` a `progress`. See the next
  two sections.

### Added

- `one()` and `aone()` return the only item of a query, such as a lookup of one
  user. They raise `NotFoundError` where `first()` returns `None`, so that
  `x.user("NASA").one()["id"]` passes a type checker, and `ConfigurationError`
  if the query has more than one item.
- `common()` gives posts, comments and the like as dictionaries with the same keys
  on every platform: `platform`, `id`, `url`, `author`, `created_at` and `text`.
  A value that the item does not have is `None`. A platform of your own gives them
  with `_common` on its query class. On the command line it is `--common`, so that
  the posts of two platforms fit into one CSV with `--append`.
- `take_while()` stops a query at the first item that a function does not accept.
  On a list that is sorted newest first and has no date filter, such as an
  account's posts on Mastodon or Bluesky, it saves the requests for everything
  older, which `where()` reads.
- A query's iterator says why its run stopped. `iterator.ended` is `"complete"`,
  `"limit"`, `"cap"`, `"error"` or `"stopped"`, where the end of a loop looked the
  same for each of the first three. `iterator.skipped` counts the parents that were
  skipped, and `iterator.first_skipped` has the ids and errors of the first 100. The
  files of `.resumable()` and `--checkpoint` hold the same, for all of their runs
  together, and the last line of the command says if a limit or a cap ended the run.
- A search on GitHub, or by relevance on Hacker News, that ends at the platform's cap
  of 1,000 logs a warning with the number of results if there are more. It used to
  end without a word. `Page(items, capped="...")` does the same on a platform of your
  own.
- A search on GitHub that ran out of time and may have missed results logs a warning
  and has `ended` at a `"cap"`, where it looked complete. All of its pages are still
  read. `Page(items, following, partial="...")` does the same on a platform of your own.
- `-q` or `--quiet` turns off what the command says when all is well, such as
  "wrote 5 items", so that a cron job sends no mail. Errors, skipped items and
  paths of `--select` that no item had still show.
- `python -m socialreaper` runs the command.
- `socialreaper completion bash`, `zsh` or `fish` prints a script that completes
  platforms, settings, steps, options, their values and names of files when you
  press Tab. `socialreaper completion --help` says how to install it.
- `socialreaper help`, `help twitch` and `twitch help` do what `--help` does, and
  the general help names `socialreaper platforms`.
- Addresses and `@name` work wherever GitHub, Hacker News, Kick, Pinterest,
  Stack Exchange, Threads, Twitch and X take an account, a post, a repository or
  a question, as in `x.post("https://x.com/jack/status/20")`. They did already on
  Bluesky, Mastodon, Tumblr and YouTube. An address on another site, or of
  something else on the same one, raises `ConfigurationError`.
- Several accounts can start a query on every platform that can start from one:
  `channels()` on YouTube, `accounts()` on Mastodon, `users()`, `orgs()` and
  `repos()` on GitHub, `users()` on Hacker News, `blogs()` on Tumblr, `profiles()`
  on Threads and `pages()` on Facebook join those that the other platforms had. They
  take what the methods for one account take, leave out accounts that do not exist,
  and work on the command line too:
  `socialreaper github repos python/cpython pallets/flask commits --limit 5`.
- Stack Exchange `similar()` and `users().tags()` take `since` and `until`. The
  tags are then counted over the questions and answers posted in that time.

### Changed: library

- The ends of a date range are `since` and `until` on every platform. They
  replace `fromdate` and `todate` on Stack Exchange, `start_time` and
  `end_time` on X, `started_at` and `ended_at` on Twitch, `published_after` and
  `published_before` on YouTube, and `after` and `before` on Tumblr. Which of
  them are inclusive has not changed, and the documentation now says so for
  each platform. On Stack Exchange `until` leaves out the second that it names,
  though Stack Exchange's own documentation says that it is included. A date
  argument under a name that the method does not have gives a warning.
- Date arguments take the same values on every platform: a `datetime`, a `date`,
  a string with either, or seconds since 1970 as a number or a string. Eight
  digits in a string, such as `"20260101"`, are a date, where some platforms read
  them as a time in 1970. Eight digits that are no date, a year alone, a time in
  milliseconds and a value of another type raise `ConfigurationError`.
- `sort` is what a list is sorted by and `order` is the direction, `"asc"` or
  `"desc"`, on every platform. `sort` replaces `order` on YouTube and in
  Mastodon's `directory()`, and `sort_order` on X. `order` replaces `direction`
  on GitHub, `sort` on Tumblr and `newest_first` on Threads. On Facebook `order`
  takes `"asc"` and `"desc"` as well as `"chronological"` and
  `"reverse_chronological"`. The API's own name with the API's own value, such as
  `direction="asc"` on GitHub, still works. `newest_first` is no API's own name,
  so it only gives a warning, and so does another platform's name, such as
  `order="asc"` in a Bluesky search.
- YouTube takes addresses on its own sites only, as other platforms do.
  `youtube.video("https://example.com/watch?v=...")` raises `ConfigurationError`,
  where the id was read from an address on any site. `comment_thread()` takes the
  address of a comment as well as an id.
- `profile()`, `profiles()` and `search(author=..., mentions=...)` on Bluesky raise
  `ConfigurationError` for the address or `at://` URI of a post, a feed or a list.
  They used to take the account that made it.
- What a query keeps to continue from is called a checkpoint everywhere, and
  progress is only what is shown while it runs. `save_progress()` on an iterator
  is `save_checkpoint()`, `CsvWriter` takes the iterator as `iterator` and not as
  `progress`, and the errors and the documentation speak of checkpoint files.
- `resume()` raises `ConfigurationError` at once for a string or a path, and says
  that `resumable()` takes the path of a file. It used to fail at the first item
  with an error about the steps of the query.
- `replies()` is the direct replies and `conversation()` is every reply at any
  depth, as one flat list, on every platform that has them. Mastodon gets
  `conversation()`, and its `replies()` loses `direct`. `thread()` on Hacker News
  is now `conversation()`.
- On Bluesky `search_users()` is now `search_profiles()`, `follows()` is
  `following()`, and `search(lang=...)` is `search(language=...)`.
- On Threads `threads()` is now `posts()`, `thread(id)` is `post(id)`, and the
  constant `THREAD_FIELDS` is `POST_OR_REPLY_FIELDS`.
- The argument of `insights()` on Facebook is `metrics` in place of `metric`, as
  on Threads.
- `version` is `api_version` on `Facebook` and `Threads`, as on `GitHub`.
- What a method starts from, such as the id in `youtube.video(id)` or the names
  in `github.repo("python/cpython")`, can only be given by position, as every
  example does. `youtube.video(video="...")` raises `TypeError`. Arguments with
  an alternative, such as `twitch.user(login=None, *, id=None)`, still have
  names, and so has the `query` of a search.
- Arguments with a fixed set of values, such as `state` on GitHub's `issues()`,
  have those values as their type, so that an editor offers them and a type
  checker reports `state="opne"`. It also reports a variable that is only known
  to be a `str`. Nothing changes when the code runs, so a value that the library
  does not know yet still goes to the API.
- A list goes into one CSV cell as JSON. It used to get a column for each
  position, so the columns depended on the items. `fields=["tags.0"]` or
  `--select tags.0` still reads one position. `tools.flatten` takes
  `lists=False` to leave lists whole.
- The writers replace a file at the first item, or when the query ends without
  any. A run that fails before that leaves the earlier file as it was.
- `Query.continuing` is false until an earlier run has given an item or
  finished. It used to be true as soon as there was a checkpoint file.
- Appending to a CSV file written with `headers=False` needs `fields`.
- `tools.download` raises `NetworkError` when the file does not arrive whole,
  where it raised httpx's own exceptions.
- `clips(until=...)` on Twitch raises `ConfigurationError` without `since`,
  since Twitch ignores an end that has no start.
- `timeline()` and `hashtag()` on Mastodon raise `ConfigurationError` for `local`
  and `remote` together, since Mastodon then ignores both.
- A GraphQL query that does not select both `hasNextPage` and `endCursor`
  raises `ConfigurationError`, and a page that promises another without a
  cursor raises `SchemaError`. Both used to end the collection quietly. The
  items of the page come before the error, and a query that has reached its
  limit by then does not raise it.
- A GraphQL query that has more than one page and does not use `$cursor` raises
  `ConfigurationError` after the first. One that declares it and does not pass
  it to the connection raises `SchemaError`. Both used to give the first page
  twice and end as if they were complete.
- A list whose pages lead round in a circle raises `SchemaError` after the items
  of the page that closes it, and so does one that gives the same items on four
  pages in a row, as from an API that ignores the page number. Both used to go on
  for ever, at the cost of a request a page. An API that ignores the cursor and
  answers with the first page again raises it too, where the query ended as if it
  were complete. Pages have the same items if the ids are the same and more than
  half of the items have not changed.
- `with_parent()` and `--with-parent` raise `ConfigurationError` on a query with
  no parents to name, such as `posts().with_parent("post_id").comments()`, where
  they did nothing. They also raise it when an item already has something else
  under the key, which they used to replace. On Tumblr, `post_id` is such a key
  for the notes of a post, since a reblog has a `post_id` of its own.
- A step after `with_parent()`, such as `authors()` in
  `posts().comments().with_parent("post").authors()`, raises
  `ConfigurationError`. The key went on the comments, and the authors came back
  without it.
- `skip_errors()` and `--skip-errors` cover the account or other item that a query
  starts from, on every platform. A missing one gives no items and a warning. It
  used to do that on some platforms and raise `NotFoundError` on others, and on
  Kick, Mastodon, Twitch, X and YouTube it depended on whether the account was
  given by id or by name. A list or a search that a query starts from still
  raises its errors.
- `skip_errors()` counts for the steps after it too. In
  `posts().skip_errors().comments()` it did nothing.
- `skip_errors()` and every `limit` check what they are given at once and raise
  `ConfigurationError`. `skip_errors(404)` used to fail when the first error came,
  and `skip_errors(ValueError)` never skipped anything. `limit="3"` failed after
  the first request, and `limit=2.5` gave three items. A negative limit gave
  nothing and is refused too: `limit=None` is no limit. `skip_errors()` takes
  classes of `ApiError`, so `skip_errors(Exception)` is refused too.
- An OpenAPI description that cannot be read raises `ConfigurationError` or
  `ResponseError`, and a web page sent in its place is no longer cached.
- `client.stats.retries` counts requests sent again after a throttle.

### Changed: command line

- Steps and options have the new names of the section above, as in
  `socialreaper threads post ID` and `bluesky search-profiles`.
- The exit status is 3 when a run stopped at something temporary, such as a
  quota, a long rate limit or a network failure, so that a script knows to run
  the same command later. It is 4 when credentials are missing or refused. Both
  used to be 1, or 2 for most missing credentials. The
  [guide](https://socialreaper.readthedocs.io/en/latest/guide/cli.html#exit-status)
  lists them all.
- The last line says how many items were skipped because of an error. A run with
  `--skip-errors` that skipped some and wrote nothing exits with 1, where it used to
  exit with 0, and its checkpoint does not count as finished.
- A step that takes several ids or names takes them as words, as in
  `socialreaper hackernews items 1 2 comments`.
- A run that fails or is stopped before its first item leaves the output file
  as it was, and says so.
- `-f csv` without `-o` prints CSV to standard output, where it used to be
  refused. `-o -` is standard output too. It used to write a file called `-`.
- An `-o` name that ends in the extension of a format that the command cannot
  write, such as `.tsv`, `.xlsx` or `.gz`, is refused unless `-f` is given. Such
  a file used to get JSON Lines.
- An output or checkpoint file that cannot be written is an error before the
  first request. A CSV used to be lost at the end of the run. When writing fails
  later, as on a full disk, the command prints one line and exits with status 2,
  where it used to end in a traceback.
- `--api-version` replaces `--version` as a setting of Facebook and Threads.
  `--version` prints the program's version wherever it is on the line.
- `socialreaper hackernews search comments` is refused, since `comments` could
  be the word to search for or the next step. It used to be the step, on every
  item of the site. Write `search -- comments` or `search --query '' comments`.
  The same goes for the searches of Stack Exchange and YouTube.
- `paginate`, `fetch`, `call` and `operations` refuse an option they do not
  have. `paginate posts --state=closed` used to send the API a parameter called
  `--state`. Their options can also come before the path, and `--` goes before a
  path that starts with `-`.
- An option that takes one value is refused when it is given twice, also one
  that goes anywhere on the line, such as `-o` or `--total`. The last one used to
  count.
- `--select` can be given more than once, and the paths add up. The last one used
  to replace the others.
- A line on standard error names each path of `--select` that no item had, and
  the keys that the last item did have. A misspelt path used to give `null` for
  every item and say nothing.
- What a step starts from is always given as words, as in `youtube video ID`,
  unless it has an alternative. `--video ID` and `--ids 1 --ids 2` are refused.
- An option with fixed values, such as `--state` of GitHub's `issues`, refuses
  any other and lists them. `-P state=VALUE` sends one that is not listed. Help
  names the values of every such option, also where it used to say nothing, as
  for the comments on a Facebook photo.
- An argument given both as a word and as an option is refused with a message
  that names the two. It used to be Python's own error.
- Errors name the platform, step or option that a misspelt one is close to, and
  say where an option goes that is in the wrong place, such as a setting after a
  step. `--limt` used to be answered with a hint to send `limt` to the API.
- Errors for a value that is missing, a missing token, a rate limit that lasts
  too long and the like are worded for the command line, where some spoke of
  Python arguments.
- A parameter given with `-P` that looks like a misspelt option gives one line in
  the words of the command. It used to be Python's own warning, with a path and a
  line of code.
- JSON on a terminal shows every control character in the text of an item as an
  escape. Those from U+007F to U+009F went through as they were, and some
  terminals act on them.
- Error messages, warnings, the log of `-v`, the line about paths of `--select`
  and the list of `operations` show control characters as escapes on a terminal
  too. The text of an API could change the colours there or write over what was on
  the screen.
- `-o /dev/tty` writes as to a terminal: JSON is indented and coloured, and
  control characters are escapes, also in a CSV.
- Errors no longer repeat a credential from the line, such as the value in
  `--token=...` before the platform.
- A run that fails after some items names `--skip-errors`, if that would have
  gone past the error, and `--checkpoint`, if none was given.
- An option that is missing its value is refused. It used to take the next
  option as its value.
- Whole-number options refuse fractions, `nan` and `inf`. `--limit 1.5` used to
  collect two items.
- `--limit -1` and `--total -1` are refused. They used to collect nothing and exit
  with status 0. `--max-wait -1` still waits as long as it takes.
- `--append` without `-o` is refused, where it did nothing.
- A run that stops with `--checkpoint` says "checkpoint saved to FILE", where it
  said "progress saved to FILE".
- `--no-NAME` works only for yes-or-no options. `--no-limit` used to collect
  nothing and exit with status 0.
- `--append`, `--skip-errors` and `--flatten` take `=true` or `=false`.
- `fetch` writes to the file that `-o` names, and its JSON is compact in a pipe
  or a file unless `--pretty always` is given. It used to ignore `-o` and
  always indent.
- `fetch` and `operations` refuse the output options they have no use for, but
  not `--progress` or `--skip-errors`, nor `--color` and `--pretty` for
  `operations`.
- `--page-size` is refused on `fetch`, `paginate` and `call`, where it had no
  effect. Give the API's own parameter instead, such as `per_page=20` for GitHub.
- `--limit` on `paginate` and `call` works next to `--total`, and the run stops
  at the smaller. It can be raised when a run continues from a checkpoint, and
  is refused when it is given twice, as after a step.
- `--checkpoint` goes by what a command collects and no longer by its words.
  `--limit 12` and `--limit=12`, options in another order, and `--exact` and
  `--exact=true` continue the same file, where each was refused as another
  command.
- The number of a step's `--limit` can change between runs with `--checkpoint`,
  as it can with `.resumable()`. Any change used to be refused.
- `--checkpoint` refuses the file that `-o` names. It also says so when a file
  holds the checkpoint of `.resumable()`, which it used to show as a garbled
  command.
- `--load` says so when it is given a path or an empty name.
- `socialreaper platforms WORD` is an error with status 2. The word used to be
  ignored.
- Only `socialreaper --help` lists the options that go anywhere. The help of a
  step says what each step that can follow gives, and the help of a platform has
  an example and a link to its page in the documentation.
- Every argument of a step has a description, in `--help` and in the API
  reference. 154 had none, such as those for the comments on a Facebook photo.
- Help fits the width of the terminal, or 79 columns where there is none. Its
  tables used to run past the edge. Square brackets in it are no longer read as
  markup.

### Fixed: resuming

- Items are no longer lost or repeated when a list gains or loses some between
  two runs. A checkpoint now names the items given from a page, where it used
  to count them. Lists with numbered pages or offsets, such as most of GitHub's
  and all of Stack Exchange's, can still shift. The
  [guide](https://socialreaper.readthedocs.io/en/latest/guide/resuming.html)
  says which.
- Lookups of several ids in one request, such as YouTube's `videos()` and
  Twitch's `team().users()`, continue with the ids still to come when the list,
  a limit or the page size has changed. Some lost items and others started
  their batch again.
- A query that stopped part way through one item's children continues there
  when newer items come first.
- The checkpoint is saved while no items come, so a query with a rare `where()` or a
  mostly empty edge finishes under a daily quota.
- A step of your own can no longer forget how many items it gave in earlier
  runs, because only `Limited` counts them.
- `paginate()` and `call()` queries are known by the arguments given to them,
  as the other steps are, and no longer by how the client fetches them.
- A query continues after a credential in its `params`, headers, URL or the
  arguments of a step has been renewed, or one in the body of a request of your
  own. Its checkpoint file used to be refused as that of a different query. A
  warning names a parameter such as `key` or `token` whose value has changed,
  since not every one of them is a credential. With `--checkpoint` it is a line
  on standard error, where the command used to continue without a word.
- With `--checkpoint`, the word after a yes-or-no option called `--secret` or
  `--token`, on a platform of your own, counts. `--secret cats` and
  `--secret dogs` used to continue each other's file.
- Changing the arguments of a step inherited from a mixin makes a different
  query, which refuses the checkpoint file of the old one.
- A higher limit on a later step, as in `videos().comments(limit=50)` after a run
  with 20, is refused once a video has been left with comments that the lower
  one cut off. It used to go on with the videos after that and then say that
  the query was finished. `.limit()`, the first step's limit and `--total` can
  still go up. The command line has the same rule.
- A query that continues with a higher limit asks for pages of the size that it
  needs. After a trial with `limit=5` it used to ask for 5 items at a time, which
  on YouTube used up the daily quota. Lists with numbered pages keep the size of
  the first run, and so do Pinterest and Tumblr. The guide says how to try a query
  on those.
- Pinterest `trending_keywords()` and Hacker News `comments(limit=0)` continue
  when a later run has a higher limit.
- Closing an old iterator no longer overwrites a newer checkpoint.
- A list whose page cursor is a parameter called `token` or `key` continues where it
  stopped, where it started again and gave items twice.

### Fixed: missing and repeated items

- A second Ctrl-C or `kill` no longer loses the CSV file that the command writes
  after the first. From 1,000 rows on, it says that it is writing.
- Mastodon status search no longer repeats statuses after a page with some left
  out.
- Mastodon searches always ask for 40 results. Without a token, a small
  `page_size` cut the whole search short, and a saved search with a `limit` gave
  nothing more when the limit was raised. With a token, a small `limit` could
  find nothing when the first statuses were from muted accounts.
- `paginate()` leaves out repeats on Tumblr tags and Hacker News searches by
  date, and ends at the depth limit of long Facebook lists. It used to raise
  there and lose what it had collected.
- When a list fails part way through, items that are looked up from it several to
  a request, such as the authors of posts, are given for all of the list that
  arrived, and then the error is raised. Those from the last few entries used to
  wait for the rest of their group, and never came if the list failed in every
  run.
- When a CSV file cannot be written at the end, for example because the disk is
  full, its rows go to a JSON Lines file in the temporary directory, and the
  error names it. They used to be lost. The same goes for the items of
  `write_json`. A resumable query and `--checkpoint` collect them again.
- New rows that can only be added to a CSV file in part are taken off it again.
  The next run of a resumable query used to add them a second time.
- When the temporary directory runs full, where the rows of a CSV wait, the error
  names it and the rows so far are written. It used to name the output file, and
  the rows were lost.
- `-f json` writes each item to its file as it comes, so a run that is killed or
  finds the disk full leaves all the items before that. The last few used to be
  missing.
- Appending to a headerless CSV file no longer drops its first row.
- A GraphQL connection starts after the `cursor` given in the variables.
- Bluesky pages with an empty list next to their items no longer come back
  empty.

### Fixed: credentials

- `Authorization`, `Cookie` and API key headers passed to `fetch`, `paginate`
  or `send` are dropped when a redirect leaves the platform's own hosts.
- An API key sent as a parameter no longer goes to another host, or over plain
  HTTP, when a redirect or the link to the next page repeats it in its address. Nor
  does any other credential that the client holds, in the parameters or the body of a
  request, also if you put it there yourself. A key of your own that the client does
  not hold goes where you send it.
- `Authorization` and similar headers passed to GitHub's `paginate` are dropped
  when the link to the next page leads to another host.
- With a base URL that names a port, credentials go only to that port.
- A base URL with a user name and password in it raises `ConfigurationError` at
  the first request that has an `Authorization` header, such as one with a
  token. They used to replace the header, and the API then refused the request.
- Passwords in URLs and the value of any `QueryAuth` parameter are hidden in
  logs and error messages.
- A credential that the API repeats in its answer is hidden in error messages,
  error codes and logs. `error.response` still holds the answer as it came.
- The `repr` of a `Response` has the size of the content and no longer the content,
  which can be the answer to a login. Credentials in the headers, such as
  `Set-Cookie`, are hidden.
- The `repr` of a `Request`, which some tracebacks show, hides credentials in
  its URL, parameters, headers and body.
- `refresh_token`, `password`, `app_password`, `id_token` and `secret` are
  hidden in checkpoints and cassettes, and so are credentials given as step
  options. Delete older checkpoint files that may hold one.
- A `--checkpoint` file no longer keeps the password of a base URL, or a
  credential in the word after `--`.
- A checkpoint no longer keeps a credential that you put in the body of a request
  of your own.
- More names count as those of credentials, and are hidden in checkpoints, logs,
  errors and cassettes: `auth_token`, `oauth_token`, `session_token` and any name
  that ends like one of a credential, such as `my_api_key`, with `-` or `_` and in
  any case. So do the headers `X-RapidAPI-Key`, `Ocp-Apim-Subscription-Key`,
  `X-Access-Key`, `X-Auth` and `X-Token`. `page_token` and the like still show.
- A password in a URL that you give to `paginate()` is no longer in the checkpoint.
  A query continues after it has been renewed, and a warning says that it has
  changed.
- The parameter of a `QueryAuth` is hidden in errors and is not in checkpoints
  when the API repeats it in the link to the next page. An auth of your own names
  the parameters that it adds in `credential_params()`.
- Cassettes no longer keep the URL-encoded form of a credential or a password in a
  URL.
- Hiding passwords in URLs no longer takes seconds for a long text with many dots
  in an error or a log line.
- The `httpx` log hides all of a credential that has a quote in it, in a URL given
  to `download()` or returned by an API.
- A URL with a `/`, `?` or `#` in its password that is not percent-encoded is
  refused with a message that says so and does not show the URL. The start of the
  password was in the message as an invalid port, and the URL was in it as given.
  A `base_url` or `proxy` like that raises `ConfigurationError` at once.
- A credential in the body of a request or in a URL is hidden in the error if the
  API repeats it, as one in the parameters or headers was.
- Threads responses that are a bare list no longer keep the access token in
  their paging links.
- A Twitch or Kick token, or a cookie session, is kept when the request that
  was refused did not carry it.
- Queries that share a Bluesky client renew an expired session once. A refusal of
  the old token that came late used to throw away the new one. A search that
  moves to the session no longer renews a token that still works.

### Fixed: waiting and retries

- The command says so when it waits five seconds or more for a rate limit and
  shows no progress line. Such a wait can last 15 minutes and looked like a
  hang. It also says when the progress line is missing because rich is not
  installed.
- `-v`, or logging at `INFO`, has one line for a throttle, with the time that the
  client really waits. It had two for a wait of five seconds or more.
- No retry is sent before the time in `Retry-After`, whatever the retry policy
  returns.
- After a throttle that is not retried, later requests on the same client wait
  for it too.
- Queries that share a client no longer send requests they had queued into a
  window that closed while they waited, and `max_wait` applies to them.
- Repeated throttles that name a wait of one second back off.
- A request that is refused without credentials, such as a `fetch` of an address
  on another host, is sent once. With credentials that can be renewed, such as
  those of Twitch or Bluesky, it used to be sent twice.
- When Bluesky throttles a search that has moved to the account's service, only
  requests to that service wait. The client used to hold back those to the public
  host instead.
- GitHub GraphQL rate limits of every kind raise `RateLimitError` with the wait
  GitHub asks for.
- A 429 from GitHub that does not say how long to wait is waited out for a
  minute, as GitHub asks, where the client tried again after five seconds.
- Full URLs to X's full-archive search are held to one request a second when
  the client has a base URL with a path.

### Fixed: files

- Closing the terminal, or losing an ssh connection, no longer loses the CSV
  file of a run that is still going. The command ends as after Ctrl-C, with its
  output and checkpoint saved. Under `nohup` it goes on as before.
- A run goes on when nothing reads its messages any more, as when the `tee` after
  `2>&1` has ended. It used to stop at the next message.
- `write_csv`, `write_json` and `CsvWriter` check that they can write to the path
  before any request is sent, as the JSON Lines writers did. A file that is
  read-only is now an error for all of them.
- Appending to a CSV file that is not in the `encoding` given, which is UTF-8 for
  the command, raises `ConfigurationError` before any request is sent. It used to
  end in a `UnicodeDecodeError` after everything had been collected. If the first
  letter that is not UTF-8 came further down in the file, nothing failed, and rows
  in UTF-8 were added to a file in Latin-1, which left it unreadable in either.
- CSV and JSON can go to a named pipe, `/dev/stdout` or another device. They used
  to fail or to put a file in its place.
- A new CSV file gets the permissions that the umask gives, as the other files
  do. Only its owner could read it.
- A file that is replaced keeps its permissions. A JSON file that you had made
  private could be read by others after it was written again, and a CSV file
  that gained a column could no longer be read by anyone else. This goes for
  downloads, cassettes and checkpoint files too.
- When the path of a CSV or JSON file is a symbolic link, the file that it
  points to is written. The link used to become a file of its own.
- A file that you can write is written over in a directory where you cannot
  make a new one. Replacing it used to be an error.
- Items added to a CSV or JSON Lines file whose last line has no newline, as
  after saving it by hand, start a line of their own. The first of them used to
  end up in that last line.
- When an item can only be written to a JSON Lines file in part, for example
  because the disk is full, that part is taken off again. It used to stay, or the
  rest of the item followed when the file was closed, so that the next run wrote
  the item a second time. The command now saves its checkpoint after such a
  failure, and the next run goes on with the item that failed.
- Adding to a JSON Lines file that ends in the middle of an item, as after
  `kill -9` or a crash, drops that part and logs a warning. It used to become a
  line of its own among the others, where whatever read the file failed. A file
  whose last line is something else that is not JSON raises `ConfigurationError`
  before any request is sent.
- Items added to a CSV or JSON Lines file with `encoding="utf-16"` or `"utf-32"`
  are in the byte order of the file. Those added to a big-endian file, as some
  editors save one, could not be read on most computers.

### Fixed: other

- The progress line shows the name of the output file as it is. `a[b].jsonl` was
  shown as `a.jsonl`, and `-o 'a[/x].jsonl'` ended in a traceback. Lines of the log
  above it no longer have an emoji in place of a part such as the `:key:` of
  `did:key:z6Mk`.
- The help of a step describes its required arguments, such as the search
  syntax for `socialreaper github search-issues`. It used to leave them out.
- `--variables` of `socialreaper github graphql` takes a JSON object. Any value
  used to end in a traceback.
- Ids and names with `/` or `..` in them are quoted in the paths of GitHub, X
  and Stack Exchange edges. `github.user("../orgs/acme").repos()` used to read
  another endpoint.
- An id or a name that is empty, `.` or `..` raises `ConfigurationError` on every
  platform. An unset variable in `socialreaper stackexchange question "$ID"` or
  `x.user(id="..").posts()` used to ask another endpoint. The same goes for the
  path parameters of `call()`, so read the root folder of a repository with
  `github.paginate("repos/cli/cli/contents")`.
- So does an empty id or name in a parameter, alone or among several, as in
  `twitch.users(["twitchdev", ""])`. `hackernews.search(author="")` used to
  search the posts of everybody.
- An empty `since` or `until` raises `ConfigurationError` on every platform.
  `--since "$START"` with an unset variable used to send an empty date, which
  some APIs refuse and others take for no filter at all.
- X takes `exclude="reposts,replies"` as one string.
- Ids, account names, language codes and tags can be one string with commas
  between them wherever a method takes several, as in
  `socialreaper twitch streams --language en,de`. Twitch, Kick, Stack Exchange
  and others looked for one value with a comma in it, and most found nothing.
  Stack Exchange also takes semicolons.
- Stack Exchange takes floats, such as `time.time()`, for `min` and `max` when
  sorting by date.
- `since` and `until` take `time.time()` and the times in Hacker News items on
  Bluesky, GitHub, Twitch, X and YouTube, where any number raised
  `AttributeError`. So did a `float` on Facebook and Threads.
- A `datetime` or `date` as `since` or `until` of `edge()`, `tagged()`, `photos()`
  and `videos()` on Facebook is sent in seconds, as in `posts()`. It used to be
  sent as text, such as `2026-01-01 00:00:00`, which leaves the time zone open.
- Facebook lists paged by time keep the client's base URL and the headers
  given.
- With a proxy as GitHub's `base_url`, later pages and the comments of issues go
  through it too. They went to api.github.com without the token.
- A URL whose scheme is in capitals, as in `fetch("HTTPS://api.github.com/user")`, is
  taken for a URL. It used to be added to the base URL like a path.
- YouTube `replies(text_format="html")` uses the replies it already has.
- Concurrent signed-out Bluesky searches all move to the session after a
  refusal.
- `insights(metric="views")` on Threads, by the API's own name, does not warn that
  `metrics` was meant.
- `paginate()` and `call()` on the commits of an empty GitHub repository end
  without items, as `commits()` does. They used to raise an error for HTTP 409.
- With `--select`, `--flatten` no longer empties the columns of a CSV file.
- `--pretty always` and `--color always` apply to files.
- `main()` restores the level of the `socialreaper` logger.
- A download that fails leaves the earlier file as it was.
- Cassettes with half of an emoji in them are saved.
- A malformed address, such as `https://[half/`, raises `NetworkError` when it
  comes from a redirect or is given to `fetch` or `paginate`, and
  `ConfigurationError` as `base_url` or `service` and where a method takes the
  address of an account, a post or a video. It used to end in a bare
  `ValueError`, without a checkpoint to go on from.
- On Windows, `resumable()` continues a query built from nodes of your own. It
  took each run for a different query, since Windows writes the address of a
  function in capitals.
- On Windows, `-f csv` on standard output keeps the line breaks inside a cell as
  they are, and the command ends quietly when what reads its output stops early,
  as with `| more`. It used to report an invalid argument.
- `error.response.json()` works after an error has been pickled, as between two
  processes. It used to return a bare `object`.

### For platforms of your own

- `_page_size_param` on a client class says what the API calls the number of items
  for a page. A query that continues then asks for pages as large as the new run
  needs.
- `Client._fail` is now `Client._failure`. It makes an error and returns it, so
  `self._fail(response, NotFoundError)` without `raise` did nothing, though it
  read as if it raised.
- The items that a query's steps can use without looking them up are an argument
  of the query class, `Users(self, node, known=Fixed([{"id": id}]))`, where they
  were assigned to `query._known`.
- Only `Limited` takes a limit. `Paged(request, parse, limit)` and
  `Custom(run, limit)` are now `Limited(Paged(request, parse), limit)` and
  `Limited(Custom(run), limit)`.
- New steps: `Lookup` gets objects by id, several to a request, with
  `Query._look_up` for edges, and `Ending` ends a list at an error that means it
  is over. `Page.carry` hands data from one page to the next. A step can yield
  a `Place` to record that it got further without an item.
- `Page.problem` is an error that stands in the way of the next page. It is
  raised after the items of the page, and only if another page is needed.
- `Query._key` raises `SchemaError` for an item without an `id`, before a
  request is sent. Query classes whose items keep their id elsewhere have to
  override it.
- On Python 3.14 and later, a method can name the class it is in, or one further
  down, as its return type without quotes. Creating the class used to raise
  `NameError`.
- On Python 3.14 and later, the command and `from_env()` work for a client with
  an argument whose type is only imported under `if TYPE_CHECKING:`, without
  quotes. They used to raise `NameError`.
- Steps inherited from a plain mixin count as part of a query, as those in the
  class's own body do.
- `util.takes_dates` marks a method that has no argument for its endpoint's date
  filter.
- The names of the options that go anywhere on the command line, such as
  `version` and `format`, are read as those options wherever they are. Call a
  setting or a step's argument something else.
- The guide names each class, method and argument that stays the same until 3.0.
  It used to say so of everything in `socialreaper.query` and
  `socialreaper.http`. `Client._operation_request`, the nodes behind `where()` and
  `map()`, `advance`, `run_sync`, `run_async` and what checkpoints contain are not
  among them.
- `RateLimit`, which `Client._rate_limit` returns, can be imported from
  `socialreaper`.
- `Response.credentials_sent` says whether the client added its credentials to
  the request.
- A response with a status of 400 or more is an error also when `Client._error`
  returns `None` for it. An override that only knew a 404 used to turn a 500
  into an empty list. `Ending` is for a list that the API ends with an error.
- A `RateLimit` that names no `bucket` holds back the requests that share the
  bucket of the one it came for. It used to hold back every request of the
  client. `bucket=""` still does.
- A client whose `name` has anything but letters a to z, digits and `_`, or whose
  `env` is a string, raises `TypeError` when the class is created. `dev-to`
  asked for a variable that no shell can set, and `env = ("api_key")`, which
  lacks a comma, for one variable for each letter.
- The command finds a platform whose `name` has capitals, such as `DevTo`, in any
  case. It used to say that there was no such platform. Loading two platforms
  whose names differ only in case is an error.
- The command reads the types of a platform's arguments as Python does, where it
  went by their text. In a module without `from __future__ import annotations`,
  `loud: bool` without a default was no yes-or-no option, and `n: Optional[int]`
  refused `--n none`. `Union`, `Annotated` and type aliases such as
  `Size = int | None` work too. `20260101` for an argument of type `When` is a
  date there as well, and no longer a time in 1970.
- A platform of your own that is called `platforms` can be used. The command
  printed its list of platforms in place of what the line asked for.
- The command says which methods of a platform of your own are not offered as
  steps because they have no return annotation: with `--help`, and when a line
  names one.
- `Auth.invalidate()` is called only when the refused request carried
  credentials. A request refused without them is sent again only if
  `Client._recover` returns `True`, where it used to be sent again as it was.
- `Client._bucket` is asked each time a request is about to be sent, since
  `_recover` can change where it goes. It used to be asked once.
- `Client._error` should only describe the response. What has to change on the
  client goes in `_recover`.
- `Client._credential_hosts()` includes the base URL's port by default when it
  is not the usual one.
- `Auth.credential_params()` names the query parameters that an auth of your own
  adds. The client hides them in text and keeps them out of checkpoints, whatever
  they are called. `QueryAuth` names its own.

## 2.0.0b1 (2026-12-19)

A rewrite for the APIs as they are today. See the
[migration guide](https://socialreaper.readthedocs.io/en/latest/migrating.html)
for how to update 1.x code.

### Added

- Clients for Bluesky, GitHub, Hacker News, Kick, Mastodon, Stack Exchange and
  Threads, and a complete Twitch client.
- Chained, lazy queries that work with both `for` and `async for`.
- Checkpoints: any query can continue from where an error or interruption
  stopped it, and `query.resumable(path)` does so by itself when a script is
  run again. A run with a higher limit continues where a lower one stopped.
  A checkpoint part way through one item's children names that item, so if it
  is gone when the query continues, its place is not given to the next one.
- Calls to any endpoint by path (`fetch`, `paginate`), by OpenAPI operation id
  (`call`, `operations`) and with GraphQL (`graphql`).
- The `socialreaper` command, with indented and coloured output on a
  terminal, and a progress display with the `cli` extra.
- `client.stats`: requests sent, retries, and what the client is waiting for.
- A `page_size` option on every client, and `--page-size` on the command line,
  for how many items each request asks for.
- `from_env()` on every client, reading `SOCIALREAPER_<PLATFORM>_<FIELD>`
  variables from the environment and from `./.env`.
- Credentials go only to the platform's own host and only over HTTPS, also
  when a request is redirected, and logs, error messages and checkpoints
  hide them.
- `tools.write_csv`, `write_jsonl`, `write_json`, `CsvWriter` and `JsonlWriter`.
  `CsvWriter(progress=iterator)` saves a resumable query's progress only once
  its rows are written. `fields` picks CSV columns by path.
- `query.select(...)`, `query.map(fn)` and `query.where(fn)`, which pick
  values, change items and keep some of them, and give back a query that can
  still be resumed and written. `--select` does the same on the command line,
  and `tools.get(item, "snippet.title")` reads one value by its path.
- `socialreaper.testing`, with mock, recording and replaying transports, and
  an anonymiser for recordings.
- Retry policies: `Retry(...)` or any function, through the `retry` option.
- A warning when a keyword sent to the API looks like a misspelling of one of
  the method's own arguments, or is `limit` on a method without one.
- Platforms of your own: a `Client` subclass in your own code gets queries,
  checkpoints, `from_env()` and the command line, through `--load MODULE`,
  the `SOCIALREAPER_PLATFORMS` variable or `main(platforms=...)`. The
  hooks it may override and the helpers it may call are listed in the guide
  and kept stable within a major version. It cannot override the methods
  that keep credentials to their hosts, or take a built-in platform's name.
- `CookieAuth`, for services that keep a session in cookies, and
  `Auth.observe(sent, response)`, which sees the responses to requests an auth
  added credentials to. `Client._follow(request, ensure=False)` lets an auth
  start a session from `acquire`.
- `Client._recover(error)`, for putting right what caused an error, such as an
  identifier the service changed, before the request is sent again.
- `Client._new_transport()` and `_new_async_transport()`, and a written
  contract for transports.
- `BlockedError` and `SchemaError`, which `skip_errors()` never skips, and
  `Response.need(path)`, which raises `SchemaError` when a value the client
  depends on is missing.
- The `Call` effect, for work that blocks, which the asynchronous driver runs
  in a worker thread, and the `Effect` type for annotating generators.
- `Headers.get_all()` and `Headers.without()`; `json_response` takes header
  pairs.

### Changed

- Requires Python 3.11 or later.
- Uses httpx instead of requests.
- Facebook uses Graph API v27.0. Its methods are written out instead of
  generated at import time, with `.edge(name)` for anything else.
- Twitter is now `X`, on API v2 with a bearer token, and `Youtube` is
  `YouTube`.
- YouTube lists a channel's videos from its uploads playlist instead of
  search, which costs far less quota.
- Tumblr returns posts in the Neue Post Format by default, and of every type.
- Pinterest uses API v5, which reads only the token owner's account.
- Errors are raised, not printed or returned as items, and say what went
  wrong: `AuthenticationError`, `NotFoundError`, `RateLimitError`,
  `QuotaExceededError` and others.
- Requests follow each platform's rate-limit information instead of a fixed
  delay.
- `tools.save_file(filename, source, folder)` is now `tools.download(url, path)`.

### Removed

- Reddit. Reddit no longer gives API access to new applications and is
  closing its public API in 2027.
- `page_jump`, replaced by checkpoints.
- `IterError`; catch `ApiError`.
- `tools.CSV`, `to_csv` and `to_json`, replaced by `write_csv` and
  `write_json`; `tools.fill_gaps` and `tools.iter_print`.

### Fixed

- A limit that ended on a page boundary fetched one page too many.
- `tools.flatten` failed on Python 3.10 and later.

## 1.0.3 and earlier

See the [release history on PyPI](https://pypi.org/project/socialreaper/#history).
