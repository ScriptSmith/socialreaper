# Changelog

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
