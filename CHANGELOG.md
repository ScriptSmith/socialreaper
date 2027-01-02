# Changelog

## 2.0.0 (2027-01-02)

socialreaper 2.0 is a rewrite for the platforms' APIs as they are today, and code written
for 1.x needs changes to run on it. This section lists what is different from 1.0.3. The
[migration guide](https://socialreaper.readthedocs.io/en/latest/migrating.html) has the
old and the new names side by side, with examples.

What the documentation describes [stays the same until
3.0](https://socialreaper.readthedocs.io/en/latest/reference.html#what-stays-the-same).

### What breaks

#### Python and packages

- Python 3.11 or later is needed.
- socialreaper uses [httpx2](https://pypi.org/project/httpx2/), and no longer installs
  requests and requests-oauthlib.
- Certificates are checked against those that the system trusts, and not those of
  certifi. A container without any needs its package `ca-certificates`, or
  `SSL_CERT_FILE` set to a file of certificates.
- The modules `socialreaper.apis`, `socialreaper.iterators` and `socialreaper.builders`
  are gone. Import the clients from `socialreaper`. A request that had a method in
  `apis`, such as `fbk.api.node_edge()`, is `client.fetch(path)`.

#### Platforms

- `Reddit` is gone. Reddit stopped accepting new API applications in October 2026 and is
  closing its public API in 2027.
- `Instagram` is gone. Instagram has shut down the API that it used.
- `Twitter` is now `X`. It uses version 2 of the API with a bearer token, in place of
  version 1.1 with four keys. X bills every item that is read, so `search()` and
  `posts()` need a `limit`.
- Posts on X have the JSON of version 2, with `text` where tweets had `full_text`. A post
  of more than 280 characters is cut short there, and is whole in `note_tweet.text`.
- An account's posts on X include its reposts. 1.x left them out unless it was given
  `include_retweets=True`. `posts(exclude="reposts")` leaves them out.
- `Facebook` uses version 27.0 of the Graph API, in place of 2.9. Reading a Page that you
  do not manage needs Meta's Page Public Content Access. Most of what your own Page has
  is only given to the Page's token, which `as_page()` gets. Groups, events and the data
  of users are no longer available from Meta.
- The generated methods of `Facebook`, such as `page_posts_comments()`, are gone. There
  were more than 18,000, one for each path through the API. Write
  `page(...).posts().comments()`, and `edge(name)` for an edge without a step of its own.
  `Facebook.test()` is gone too. `facebook.me().first()` shows whether a token works.
- On YouTube, `channel("@BBCNews")` takes the handle, the id or the address of a channel,
  and replaces `api.guess_channel_id()`. Its `videos()` come from the channel's uploads,
  newest first. 1.x got them from a search, which has a much smaller quota.
- On YouTube, `since`, `until` and `sort` replace `published_after`, `published_before`
  and `order`.
- On Tumblr, `blog(...).posts()` gives posts of every type, where `blog_posts()` gave text
  posts unless told otherwise. They come in the Neue Post Format, and in the old one with
  `npf=False`. `tagged()` replaces `tag_posts()`, and its `until` replaces `before`.
- `Pinterest` uses version 5 of the API, which reads only the account that the token
  belongs to. `me()`, `boards()` and `pins()` replace `user()`, `user_boards()` and
  `user_pins()`.

#### Queries

- A method for a whole path, such as `search_comments()` on YouTube, is a chain of steps:
  `search(...).comments()`.
- `limit` on each step replaces `count`, which only the last step of a path had.
  `.limit(n)` at the end caps the total.
- Parameters of the API that a method has no argument for go into `params={...}`. They
  were extra keywords on some methods. Any other keyword is a `TypeError`.
- `.with_parent()` replaces `include_parents=True`. It also adds the id as `parent_id`,
  or under another key that you give.
- `.skip_errors()` replaces `skip_inner_errors=True`. It skips what is missing or
  forbidden, and other errors only if you name them. 1.x skipped every error.
- Checkpoints replace `page_jump()` and `page_count`.
- `reverse_order=True` on Facebook is gone. `comments(order="desc")` gives the newest
  first.
- `get_headings()` is gone. The writers find the columns themselves.

#### Errors and waiting

- Errors are raised and no longer printed. `IterError` is gone, and with it the state of
  the iterator in `vars`. What is raised is an `ApiError`, which has the `message`, the
  `status`, the `code` and a `checkpoint`.
- The class of an error says what went wrong: `AuthenticationError`, `ForbiddenError`,
  `NotFoundError`, `BadRequestError`, `RateLimitError`, `QuotaExceededError`,
  `ServerError`, `NetworkError` and others. `FatalApiError` is the base of those where
  the same request would fail again. In 1.x it meant two failures in a row.
- Only network failures, server errors and throttling are tried again. 1.x sent every
  failed request five times over 50 seconds, also one for something that does not exist.
- `retry=Retry(...)` replaces `api.retry_rate` and `api.num_retries`.
- The `logging` module replaces `log_function`.
- Requests are no longer spaced out by a number of seconds set for each platform. The
  client goes by the rate limits that the platform sends.
- A wrong argument or a missing credential is a `ConfigurationError`, which most often
  comes before any request.

#### Saving results

- `tools.write_csv(items, path)` replaces `CSV` and `to_csv`. Its `fields` and `headers`
  replace `field_names` and `write_headers`. `key_column`, `fill_gaps`, `sort_fields`,
  `primary_fields` and `overwrite` are gone.
- A list goes into one cell of a CSV as JSON. Each position had a column of its own.
- `append=True` for a CSV needs `fields`, and the file has to start with the same header.
  `CSV` rewrote the whole file when the columns were different.
- `tools.write_json(items, path)` replaces `to_json`, and indents by 2 in place of 4.
- `tools.download(url, path)` replaces `save_file(filename, source, folder)`, and saves
  where `path` says. It raises an error if the server does not send the file, where
  `save_file` did nothing.
- `tools.fill_gaps` and `tools.iter_print` are gone.

### Added

#### Platforms

- `Bluesky`: accounts with their posts, followers, follows, lists, feeds and likes, posts
  with their replies, likes, reposts and quotes, feeds, lists, searches, and your home
  timeline. Most of it needs no account.
- `GitHub`: repositories with their issues, pull requests, comments, commits, releases,
  stargazers, star history, forks, contributors and discussions, users, organisations,
  events, and five searches. It needs no token for most public data.
- `HackerNews`: the lists of stories, items with their comments, users with their
  submissions, and searches by relevance or date. It needs no account.
- `Kick`: channels, users, categories and livestreams.
- `Mastodon`, for any server: accounts with their statuses, followers and follows,
  statuses with their replies, boosts and favourites, hashtags, the public timeline,
  searches, trends and the directory.
- `StackExchange`, for Stack Overflow and every other site of the network: questions,
  answers, comments, revisions, users with their badges and tags, tags, and searches.
- `Threads`: the posts, replies, mentions and insights of your account, the replies to a
  post, public profiles with their posts, a search, and embed codes. Most of what is not
  your own needs Meta's App Review.
- `Twitch`: users, streams, videos, clips, games, teams, schedules, emotes and searches.
- On Facebook: `search_pages()`, and `app_secret` for apps that require a proof of it
  with each request.
- On Pinterest: the sections of boards, and trending keywords.
- On Tumblr: single posts, notes, a blog's likes, and date ranges.
- On X: lookups of posts and users by id, the full archive with `search(archive=True)`,
  date ranges, and expansions, which are put into the posts that they belong to.
- On YouTube: every comment thread of a channel as one list, replies to comments,
  playlists, popular videos, and a search within a channel.

#### Queries

- Every query works with `for` and with `async for`.
- `collect()` gives a query as a list, `first()` its first item, and `one()` its only one.
  The asynchronous forms are `acollect()`, `afirst()` and `aone()`.
- Several accounts can start a query, as in
  `youtube.channels(["@BBCNews", "@NASA"]).videos(limit=10)`.
- Accounts, posts and the like can be given by the address of their web page.
- The same words mean the same on every platform: `since` and `until` for dates, `sort`
  and `order`, `replies()` for direct replies and `conversation()` for all of them.
- `select()` picks values out of each item by their path, `map()` changes items,
  `where()` keeps some of them, and `take_while()` ends a list at the first item that it
  does not accept.
- `common()` gives posts and comments the same six keys on every platform: `platform`,
  `id`, `url`, `author`, `created_at` and `text`.
- Any endpoint can be read by its path with `fetch()` and `paginate()`. On Bluesky,
  GitHub, Kick, Pinterest and X, `call()` reads one by its name in the platform's OpenAPI
  description, and `operations()` lists them. GitHub has `graphql()`.
- The iterator of a query says why it ended, in `ended`, and counts what it skipped.
- The package has type annotations.

#### Checkpoints

- `query.resumable("items.checkpoint")` keeps its place in a file. A script that was
  interrupted, or ran out of quota, continues where it stopped when it is run again.
- An error has the checkpoint of where it happened, and `query.resume(error.checkpoint)`
  continues from there.
- The writers add to what the earlier runs wrote, and neither lose an item nor write one
  twice, also when a run was killed. Lists with numbered pages, such as most of GitHub's,
  can still shift between two runs. The
  [guide](https://socialreaper.readthedocs.io/en/latest/guide/resuming.html) says which.
- A finished query continues if its limit is raised.

#### Requests and credentials

- The client waits out rate limits, for up to 15 minutes at a time unless `max_wait` says
  otherwise. A daily quota that is used up raises `QuotaExceededError` at once.
- `Client.from_env()` reads the credentials from environment variables such as
  `SOCIALREAPER_YOUTUBE_API_KEY`, and from a file called `.env`.
- Tokens that the client gets itself are renewed when they expire, on Bluesky, Kick and
  Twitch.
- Credentials are sent only to the platform's own host and only over HTTPS, and are
  hidden in logs, error messages and checkpoints.
- Every client takes `retry`, `max_wait`, `min_interval`, `page_size`, `timeout`,
  `user_agent` and `proxy`, and counts its requests and waits in `client.stats`.

#### Saving results

- `tools.write_jsonl`, for one JSON object on each line.
- The writers take a query, and do not hold its items in memory. `CsvWriter` and
  `JsonlWriter` take one item at a time, for a loop of your own.
- A CSV or JSON file is replaced only once the new one is complete.
- The `fields` of a CSV are paths, such as `"user.name"` or `"tags.0"`.
- `tools.get(item, "snippet.title")` reads one value by its path, and
  `tools.flatten(item, lists=False)` leaves lists whole.

#### The command line

- The command `socialreaper` has the same steps as the Python API, as in
  `socialreaper youtube channel @BBCNews videos --limit 20 comments -o comments.csv`.
- It writes JSON Lines, JSON or CSV, to a file or to standard output. `--select`,
  `--common`, `--flatten` and `--with-parent` shape the items, and `--append` adds to a
  file.
- `--checkpoint FILE` continues a run that was interrupted, and `--skip-errors` goes past
  what cannot be read.
- `fetch`, `paginate`, `call` and `operations` reach any endpoint.
- The exit status says whether a run failed, can continue later, or lacks credentials.
- `socialreaper completion` prints a script that completes commands in bash, zsh or fish.
- With the extra `cli`, as in `pip install "socialreaper[cli]"`, it shows its progress.

#### Platforms of your own and tests

- A subclass of `Client` gets the same queries, checkpoints, retries and command line. The
  [guide](https://socialreaper.readthedocs.io/en/latest/guide/own-platforms.html) has an
  example.
- `socialreaper.auth` has classes for tokens, keys, passwords, client credentials and
  sessions in cookies.
- `socialreaper.testing` has transports that answer requests without a network, and that
  record and replay them.

### Fixed

- A limit that ended on a page boundary fetched one page too many.
- `tools.flatten` failed on Python 3.10 and later, and so did everything that used it,
  such as `CSV` and `to_csv`. It also joined the keys inside a list with `.` whatever the
  separator was.
- On YouTube, `channel_comments()` searched for the id of the channel as if it were words,
  and gave the comments on the videos that it found. `channel(...).videos().comments()`
  reads the channel's own.
- On Facebook, a list was empty if the answer had no `paging` in it.
- On Tumblr, `tag_posts()` went to the wrong place for its next page on tags that Tumblr
  features.

## 2.0.0rc2 (2027-01-01)

A second release candidate. 2.0.0 will be the same unless a problem turns up that has to
be fixed first. The next section has what to change in code written for 2.0.0rc1.

### What breaks

- socialreaper uses [httpx2](https://pypi.org/project/httpx2/), a fork of httpx, and no
  longer installs httpx. `HttpxTransport` takes an `httpx2.Client`, and
  `AsyncHttpxTransport` an `httpx2.AsyncClient`. A client of httpx is refused with a
  `ConfigurationError`, since the keys in its URLs would show in the log.
- Certificates are checked against those that the system trusts. The ones of certifi are
  not installed any more, so a container without any certificates cannot connect, and
  every request there ends in a `NetworkError` with `CERTIFICATE_VERIFY_FAILED` in it.
  Install its package `ca-certificates`, or set `SSL_CERT_FILE` to a file of certificates.
- The logger that lists the URL of every request is called `httpx2`. If you set the level
  of `httpx`, set that of `httpx2` instead. Keys are hidden there as they were.

### Other changes

- [What stays the same in
  2.x](https://socialreaper.readthedocs.io/en/latest/reference.html#what-stays-the-same)
  covers Facebook and Threads too.
- On Threads, `replies()` raises `ForbiddenError` for a post whose replies the token may
  not read, and so does `post()` for a post that an unpublished app may not read.
  `skip_errors()` skips both, as the documentation said. They were a
  `ResponseError` and a `BadRequestError`, which ended the query.
- On Facebook, reading a Page's posts with a user token raises an error that says the
  Page's own token is needed and names `as_page()`. It said that the token was invalid.
- On Facebook, `photos()` does not take `type="tagged"` any more, since the API refuses it.
- On X and Mastodon, asking for a stream, as in `x.call("streamPosts")` or
  `mastodon.fetch("api/v1/streaming/public")`, raises `ConfigurationError`. Streams have no
  end and are not supported, and the call never returned.
- [The page of X](https://socialreaper.readthedocs.io/en/latest/platforms/x.html#what-it-costs)
  has the prices of what an expansion adds to a response, and says how to count the
  posts that a search would find before you pay for it.
- `tools.download()` unpacks a compressed file in pieces of at most 1 MB. It unpacked all
  that one read from the network gave, which could take more than 150 MB of memory.
- `tools.download()` raises `ConfigurationError` for a URL without a host. It was a
  `NetworkError`.
- The [Bluesky page](https://socialreaper.readthedocs.io/en/latest/platforms/bluesky.html#the-likes-of-any-account)
  shows how to read the likes of any account. It said that nobody else's likes are
  available.
- On Bluesky, `conversation()` gives the replies in the thread of a post, at any depth, as
  one flat list, newest first. It goes on past the 200 or so where `replies()` stops, but
  can lack some that the thread shows. It needs credentials after the first page, and
  raises `NotFoundError` for a post that is a reply itself.
- On GitHub, a list that ends at a cap has a warning in the log, and its iterator has
  `ended` at a `"cap"`. GitHub gives the first 30,000 comments of a repository, oldest
  first, and `issue_comments()` said that it was complete without the newest. Give a later
  `since` or `order="desc"` to get those.
- On GitHub, `releases()` ends at a cap in the same way for a repository with more than
  10,000 releases. It raised a `BadRequestError` after them.
- On GitHub, the advice to split a search by date gives the form of a range,
  `created:2026-01-01..2026-01-31`. Two terms such as
  `created:>=2026-01-01 created:<2026-02-01` match every date, since GitHub joins them
  with OR.
- The GitHub page says what two lists leave out: `issue_comments()` the comments on lines
  of code in pull requests, and `contributors()` the authors that GitHub does not link to
  a user.
- On Facebook, the warning for a long list that the API pages no further into names the
  request, so it says which post or Page the list belongs to.
- The [YouTube page](https://socialreaper.readthedocs.io/en/latest/platforms/youtube.html#live-chat)
  shows how to read a live chat with `fetch()`. It said that `paginate()` can read one too,
  but that does not wait between requests as YouTube asks.
- `posts()` of profiles and lists and `timeline()` on Bluesky, `statuses()` of accounts on
  Mastodon, `videos()` and `uploads()` on YouTube and `videos()` of users on Twitch take
  `since`, and `--since` on the command line. The query
  [stops at the first older item](https://socialreaper.readthedocs.io/en/latest/guide/queries.html#date-ranges),
  or on Mastodon at the first that is more than a day older.
- A page of [recipes](https://socialreaper.readthedocs.io/en/latest/guide/recipes.html)
  shows how to read names from a file, run a job every day, keep items in SQLite and
  collect only what is new since the last run.

## 2.0.0rc1 (2026-12-28)

A release candidate. 2.0.0 will be the same unless a problem turns up that has to be
fixed first. The next section has what to change in code and commands written for
2.0.0b2.

### What breaks

- The writers raise `ConfigurationError` for a query from `resume()` if the file has
  something in it. They replaced it with only the items after the checkpoint, and those
  of the first run were lost. Give `append=True`, or use `resumable()`. A query with both
  `resume()` and `resumable()` is an error, since it did the same.
- When `collect()` fails, `error.checkpoint` is where that call started, and `None` for
  the beginning. It was after the last item collected, so a query that resumed from it left
  out everything that `collect()` had dropped. The same goes for `acollect()`, `one()` and
  `aone()`.
- `tools.download()` raises an `ApiError` if the server answers with anything but 200, such
  as `NotFoundError` for a 404. It returned `None`, which was easy to miss.
- On X, `paginate()` needs a `limit`, as `search()` does, and so does `call()` for an
  operation that has pages. `limit=None` reads everything, and `--limit none` on the command
  line. X bills every item, and these read a list to its end if nothing was said.
- A name or id that is not found among several, as in `x.users(["NASA", "typo"])`, is
  left out with a warning on every platform. `iterator.skipped` counts it, and
  `raise_errors()` makes it a `NotFoundError`. Lookups of many in one request, as on X,
  Twitch, Kick, YouTube, Bluesky and Stack Exchange, said nothing.
- `take_while()` after a step with several parents, such as the posts of several accounts,
  ends the list of one parent and goes on with the next. It ended the whole query at the
  first old post of the first account. `limit()` goes after it there, and before it is an
  error.
- `-q` no longer hides that a run collected nothing because its checkpoint is of a finished
  run, or has reached `--total` already. A daily job with such a checkpoint did nothing from
  then on, and nobody was told.
- A wait of a minute or more for a rate limit is logged as a warning, which Python prints
  to standard error unless logging is set up otherwise. It can last 15 minutes, and a
  script that waited looked as if it hung.
- On Kick, `search_categories(query)` finds categories by name, as on Twitch.
  `categories()` takes no name any more, and lists them all or looks up `ids`.
- An account's posts without its replies or its reposts are `exclude="replies"` and
  `exclude="reposts"` on X, Mastodon and Bluesky. On Mastodon it replaces
  `exclude_replies=True` and `exclude_reblogs=True`, and on Bluesky the filters
  `posts_no_replies` and `posts_and_replies_only`. Another word in it is an error.
- On Hacker News, `replies()` gives the direct replies to an item, as on the other
  platforms. It replaces `comments(direct=True)`.
- The reference says [what stays the same in
  2.x](https://socialreaper.readthedocs.io/en/latest/reference.html#what-stays-the-same).
  The hooks for platforms of your own are not part of that any more: they can change in a
  minor release.

## 2.0.0b2 (2026-12-27)

Many names and rules change before 2.0 is final, so that every platform uses the same
words. The old names are gone without aliases. The next section has what to change in
code and commands written for 2.0.0b1.

### What breaks

#### Arguments and steps

- The API's own parameters go into `params={...}`, as in
  `twitch.streams(params={"first": 50})`, where they were extra keywords. Any other
  argument that a method does not have, such as a misspelt one, is a `TypeError`. That
  includes the names of 2.0.0b1 that change below. On the command line it is still
  `-P first=50`.
- On X, `params` and `-P` take the API's own names: `poll_fields=["options"]` is now
  `params={"poll.fields": ["options"]}`.
- The ends of a date range are `since` and `until` on every platform. They replace
  `fromdate` and `todate` on Stack Exchange, `start_time` and `end_time` on X,
  `started_at` and `ended_at` on Twitch, `published_after` and `published_before` on
  YouTube, and `after` and `before` on Tumblr. The documentation says for each
  platform whether an end is included, which has not changed.
- `sort` is what a list is sorted by and `order` is the direction, `"asc"` or
  `"desc"`. `sort` replaces `order` on YouTube and in Mastodon's `directory()`, and
  `sort_order` on X. `order` replaces `direction` on GitHub, `sort` on Tumblr and
  `newest_first` on Threads.
- `replies()` gives the direct replies and `conversation()` every reply at any depth.
  Mastodon's `replies()` gave all of them, and nothing warns about the change.
  `thread()` on Hacker News is now `conversation()`.
- On Bluesky `search_users()` is now `search_profiles()`, `follows()` is
  `following()`, and `search(lang=...)` is `search(language=...)`.
- On Threads `threads()` is now `posts()`, `thread(id)` is `post(id)`, and the
  constant `THREAD_FIELDS` is `POST_OR_REPLY_FIELDS`. The argument of `insights()` on
  Facebook is `metrics` in place of `metric`, as on Threads.
- `version` is `api_version` on `Facebook` and `Threads`, as on `GitHub`.
- What a method starts from, such as the id in `youtube.video(id)`, can only be given
  by position.
- Every limit has to be a whole number of 0 or more, or `None`. `limit="3"`,
  `limit=2.5` and a negative limit raise `ConfigurationError`. So does a class given
  to `skip_errors()` that is not an `ApiError`.
- An id or a name that is empty, `.` or `..` raises `ConfigurationError`, and so does
  an empty `since` or `until`.
- `with_parent()` raises `ConfigurationError` where it did nothing or replaced a
  value: on a query without parents, before a further step, and for a key that the
  item has already.
- `clips(until=...)` on Twitch without `since`, and `local` together with `remote` on
  Mastodon, raise `ConfigurationError`, since the API ignores them.
- `resume()` raises `ConfigurationError` for a path. `resumable()` takes one. A step
  after either of them, as in `posts().resumable("posts.checkpoint").comments()`, is an
  error. The checkpoint was dropped without a word.

#### Addresses of web pages

- Bluesky, Mastodon, Tumblr and YouTube, which took addresses already, take only those
  of what a method asks for, on their own sites.
  `youtube.video("https://example.com/watch?v=...")` raises `ConfigurationError`, and
  so does the address of a Bluesky post where an account is wanted.
- The address of a tab of a profile or of a page of a blog is refused, such as
  `https://bsky.app/profile/bsky.app/lists`, `https://mastodon.social/@Gargron/media`
  and `https://staff.tumblr.com/archive`. YouTube still takes the tabs of a channel.

#### Checkpoints and output files

- The checkpoint files of `.resumable()` and `--checkpoint` from 2.0.0b1 are refused,
  also those of finished queries. Finish a collection on 2.0.0b1, or delete the file
  to start it again. Most checkpoints that you saved yourself for `.resume()` are
  refused too, and the others continue correctly.
- `save_progress()` on an iterator is `save_checkpoint()`, and `CsvWriter` takes the
  iterator as `iterator` in place of `progress`. `JsonlWriter` takes it as well.
- The output of a query with a checkpoint file belongs to that query. The next run
  adds to it only if it is as the last run left it, and otherwise raises
  `ConfigurationError` before the first request. `append=True`, or `--append`, is
  refused together with a checkpoint file.
- `append=True` and `--append` add in UTF-8 only. For a CSV the columns have to be
  given, with `fields`, `--select` or `--common`, and the file has to start with the
  same header. Rows with new columns no longer rewrite the file.
- A list goes into one CSV cell as JSON. It used to get a column for each position, so
  the columns depended on the items. `fields=["tags.0"]` or `--select tags.0` still
  reads one position, and `tools.flatten` takes `lists=False` to leave lists whole.
- `tools.download` raises `NetworkError` when the file does not arrive whole, where it
  raised httpx's own exceptions.

#### Credentials

- A URL with a user name or a password in it raises `ConfigurationError`, as
  `base_url`, as the `token_url` of `ClientCredentialsAuth`, and in `fetch()`,
  `paginate()` and `download()`. Give them to the client with the new
  `BasicAuth(user, password)`. The address of a proxy can still have a password, and
  has to begin with its scheme, such as `http://`.
- Errors, logs and checkpoints hide the credentials that the client holds. A token
  that you put into `params=` or `headers=` yourself is no longer hidden by its name,
  and it is part of what a query is known by. Give it to the client instead.
- At a redirect to another host, only the headers `Accept`, `Accept-Language`,
  `Content-Type` and `User-Agent` go along.

#### Command line

- Steps and options have the new names, as in `socialreaper threads post ID` and
  `bluesky search-profiles`. `--api-version` replaces `--version` as a setting of
  Facebook and Threads.
- The exit status is 3 when a run stopped at something temporary, such as a quota, a
  long rate limit or a network failure, and 4 when credentials are missing or refused.
  Both used to be 1, or 2 for most missing credentials. A step or an option that
  does not exist is found before missing credentials are, and gives 2. The
  [guide](https://socialreaper.readthedocs.io/en/latest/guide/cli.html#exit-status)
  lists them all.
- What a step starts from is always given as words, as in `youtube video ID`, unless
  it has an alternative. `--video ID` and `--ids 1 --ids 2` are refused.
- An option with fixed values, such as `--state` of GitHub's `issues`, refuses any
  other and lists them. An option that takes one value is refused when it is given
  twice, and so is one without its value. Numbers that make no sense, such as
  `--limit 1.5` and `--total -1`, are refused.
- `paginate`, `fetch`, `call` and `operations` refuse an option they do not have.
  `paginate posts --state=closed` used to send the API a parameter called `--state`.
- `socialreaper hackernews search comments` is refused, since `comments` could be the
  word to search for or the next step. Write `search -- comments` or
  `search --query '' comments`. The same goes for Stack Exchange and YouTube.
- An `-o` name with another extension than `.jsonl`, `.json` or `.csv`, such as `.xlsx`
  or `.txt`, is refused unless `-f` is given. It used to get JSON Lines. `-o -` is
  standard output, where it was a file called `-`. `--append` needs `-o`.
- `fetch` writes to the file that `-o` names, and its JSON is compact in a pipe or a
  file unless `--pretty always` is given.
- A run with `--skip-errors` that skipped some and wrote nothing exits with 1.

#### Platforms of your own and tests

- `Client._fail` is now `Client._failure`. It returns the error, so write
  `raise self._failure(...)` outside of `_error`.
- Only `Limited` takes a limit. `Paged(request, parse, limit)` and
  `Custom(run, limit)` are now `Limited(Paged(request, parse), limit)` and
  `Limited(Custom(run), limit)`.
- What a query's steps can use without looking it up is an argument of the query
  class, `Users(self, node, known=Fixed([{"id": id}]))`, in place of `query._known`.
- `Query._key` raises `SchemaError` for an item without an `id`. Query classes whose
  items keep their id elsewhere have to override it.
- An auth of your own returns every credential that it holds from `secrets()`, since
  names such as `api_key` hide nothing any more. One that adds a parameter names it in
  the new `credential_params()`.
- Give the wait for a rate limit as the API states it. The client decides how long to
  wait, so a wait of 0 no longer has to be rounded up.
- `Client._error` should only describe the response. What has to change on the client
  goes into `_recover`. `Auth.invalidate()` is called only when the refused request
  carried credentials.
- A client whose `name` has anything but letters a to z, digits and `_`, or whose
  `env` is a string, raises `TypeError` when the class is created.
- A checkpoint cannot be continued from if the cursor in it had a value from `secrets()`
  as a part of it, such as a cookie with the id of the account. Resuming then raises
  `ConfigurationError`. Leave out of `secrets()` what is no credential.
- `Anonymiser`, `Rule` and the argument `anonymised` of `Cassette` are gone from
  `socialreaper.testing`.

### Added

- `one()` and `aone()` return the only item of a query, such as a lookup of one user.
  They raise `NotFoundError` where `first()` returns `None`.
- `common()`, or `--common`, gives posts, comments and the like with the same keys on
  every platform: `platform`, `id`, `url`, `author`, `created_at` and `text`. The
  posts of two platforms then fit into one CSV with `--append`. A platform of your own
  gives them with `_common` on its query class.
- `take_while()` stops a query at the first item that a function does not accept. On a
  list that is sorted newest first it saves the requests for everything older, which
  `where()` reads.
- `iterator.ended` says why a run stopped: `"complete"`, `"limit"`, `"cap"`, `"error"`
  or `"stopped"`. `iterator.skipped` counts the parents that were skipped, and
  `iterator.first_skipped` has the ids and errors of the first 100. Checkpoint files
  hold the same for all of their runs together.
- A search on GitHub or Hacker News that ends at the platform's cap of 1,000 results
  logs a warning if there are more, and so does a search on GitHub that ran out of
  time. `Page` takes `capped` and `partial` for the same on a platform of your own.
- Several accounts can start a query on every platform that can start from one, as in
  `github.repos(["python/cpython", "pallets/flask"]).commits(limit=5)`. `channels()`
  on YouTube, `accounts()` on Mastodon, `users()`, `orgs()` and `repos()` on GitHub,
  `users()` on Hacker News, `blogs()` on Tumblr, `profiles()` on Threads and `pages()`
  on Facebook are new. Accounts that do not exist are left out.
- Addresses and `@name` work where GitHub, Hacker News, Kick, Pinterest, Stack
  Exchange, Threads, Twitch and X take an account, a post, a repository or a question,
  as in `x.post("https://x.com/jack/status/20")`.
- Arguments with a fixed set of values have those as their type, so that an editor
  offers them. Any value still goes to the API.
- `similar()` and `users().tags()` on Stack Exchange take `since` and `until`.
- `BasicAuth`, for servers that ask for a user name and a password.
- A checkpoint file made by `.resumable()` can be continued with `--checkpoint`, and the
  other way round.
- `python -m socialreaper` runs the command, and `socialreaper help` shows its help.
- `socialreaper completion bash`, `zsh` or `fish` prints a script that completes
  platforms, steps, options and their values. `socialreaper completion --help` says
  how to install it.
- `-q` or `--quiet` turns off what the command says when all is well.
- `-f csv` works without `-o`, and prints CSV to standard output.
- A step that takes several ids or names takes them as words, as in
  `socialreaper hackernews items 1 2 comments`.
- For platforms of your own there are the nodes `Lookup` and `Ending`, `Page.carry`,
  `Page.problem`, the effect `Place`, `_page_size_param` and
  `Response.credentials_sent`, and `RateLimit` can be imported from `socialreaper`.
  The guide names each class, method and argument that stays the same until 3.0.

### Changed

- Date arguments take the same values on every platform: a `datetime`, a `date`, a
  string with either, or seconds since 1970. Eight digits in a string, such as
  `"20260101"`, are a date. A year alone and a time in milliseconds raise
  `ConfigurationError`.
- `skip_errors()` covers the account or other item that a query starts from on every
  platform, and the steps after it too. A list or a search that a query starts from
  still raises its errors.
- A list whose pages lead round in a circle raises `SchemaError`, as does one that
  gives the same items on four pages in a row. Both used to go on for ever.
- A GraphQL query that lacks what the next page needs raises `ConfigurationError` or
  `SchemaError` after the items that arrived. It used to end as if it were complete.
- A request that is throttled again after the wait that the API named waits at least
  10 seconds, then 20, doubling up to 5 minutes. A 429 from GitHub that names no wait
  is waited out for a minute, as GitHub asks.
- The writers replace a file at the first item, or when the query ends without any, so
  a run that fails before that leaves the earlier file as it was. They check that they
  can write before the first request.
- `write_json` no longer holds the items in memory. If a CSV or JSON file cannot be
  written at the end, the error names the file that has its items. With a checkpoint
  the next run writes it from them without a request.
- The limit of any step can go up between two runs, and so can `--limit` with
  `--checkpoint`, unless a lower one has cut off what is no longer read.
  `--checkpoint` goes by what a command collects, so its options can be written in
  another order.
- `-P` with the name of one of the step's options sends it to the API under that name.
  It was refused.
- The last line of the command says how many items were skipped, and whether a limit
  or a cap ended the run. A line names each path of `--select` that no item had. The
  command says when it waits five seconds or more for a rate limit.
- Errors of the command name what a misspelt word is close to, and say where an option
  goes that is in the wrong place. Help fits the width of the terminal, and describes
  every argument.
- JSON on a terminal, error messages and logs show control characters as escapes, as
  the text of an API could change the colours or write over the screen.
- The `repr` of a request names its headers without their values, and that of a
  response has the size of the content.

### Fixed

- Items are no longer lost or repeated when a list gains or loses some between two
  runs. Lists with numbered pages or offsets, such as most of GitHub's and all of
  Stack Exchange's, can still shift. The
  [guide](https://socialreaper.readthedocs.io/en/latest/guide/resuming.html) says
  which.
- Lookups of several ids in one request, such as YouTube's `videos()`, continue with
  the ids still to come when the list, a limit or the page size has changed.
- With a checkpoint file, a run that is killed outright neither loses an item nor
  writes it twice, also into a CSV.
- `collect()` on a resumable query no longer loses the items of a run that fails. The
  next run gives them again.
- The checkpoint is saved while no items come, so a query with a rare `where()`
  finishes under a daily quota. Closing an old iterator no longer overwrites a newer
  checkpoint.
- A query that continues with a higher limit asks for pages of the size that it needs.
  After a trial with `limit=5` it asked for 5 items at a time, which used up YouTube's
  daily quota. Lists with numbered pages, and those of Pinterest and Tumblr, keep the
  size of the first run.
- A list whose cursor is a parameter called `token` or `key` continues where it
  stopped.
- When a list fails part way through, items that are looked up from it several to a
  request are given for all of the list that arrived.
- Closing the terminal, losing an ssh connection or a second Ctrl-C no longer loses
  the CSV of a run. A file that cannot be written in part has that part taken off
  again.
- Files keep their permissions and symbolic links when they are replaced, a file can
  be written over in a directory where you cannot make a new one, and CSV and JSON can
  go to a named pipe or `/dev/stdout`.
- Mastodon status search no longer repeats statuses or cuts a search short with a
  small `page_size`. `paginate()` leaves out repeats on Tumblr tags and Hacker News
  searches by date.
- An API key that is sent as a parameter no longer goes to another host, or over plain
  HTTP, when a redirect or the link to the next page repeats it. With a base URL that
  names a port, credentials go only to that port.
- A Twitch or Kick token, or a cookie session, is kept when the request that was
  refused did not carry it. Queries that share a Bluesky client renew an expired
  session once.
- No retry is sent before the time in `Retry-After`, and after a throttle all requests
  on the same client wait for it, also those that were queued.
- Ids and names with `/` or `..` in them are quoted in the paths of GitHub, X and
  Stack Exchange. `github.user("../orgs/acme").repos()` used to read another endpoint.
- Several ids, names, languages or tags can be one string with commas between them
  wherever a method takes several. Some platforms looked for one value with a comma in
  it.
- With a proxy as GitHub's `base_url`, later pages and the comments of issues go
  through it too. They went to api.github.com without the token.
- `likes(since=...)` on Tumblr stops at that time, also together with `until`. It went
  on to the first like of the blog.
- Tumblr's client trusts the same certificates as the others. It used those of the
  system, which some Python builds do not find.
- `KEY= # a comment` in a `.env` file is an empty value.
- `since` and `until` take `time.time()` on every platform, where any number raised
  `AttributeError` on some.
- `--variables` of `socialreaper github graphql` takes a JSON object. `--select` works
  together with `--flatten`, and `--pretty always` and `--color always` apply to
  files.
- A step of a platform of your own can return a query class that its module imports
  under another name. The command did not offer such a step.
- Python 3.14 and later: a client can be made whose methods name the class they are
  in, and the command works for one whose types are only imported under
  `if TYPE_CHECKING:`.
- On Windows, `resumable()` continues a query built from nodes of your own, and CSV on
  standard output keeps the line breaks inside a cell.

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
