# Writing a platform module

This page is about adding a platform to socialreaper itself. For a platform
in your own code, start with [](../guide/own-platforms.md), which lists the
hooks that code outside the package can use.

A platform is one module in `socialreaper/platforms/` holding a subclass of
`Client` and the query classes its methods return, a test module, a directory
of recorded cassettes and a page of documentation. `twitch.py` and
`tests/test_twitch.py` are the reference: read both before starting.

## How the pieces fit

Platform code never performs I/O. It builds `Request` objects and describes
how to read `Response` objects, and the core does the rest for both the
synchronous and the asynchronous API:

- `Client._exchange(request)` sends one request through authentication,
  pacing, retries and error mapping.
- A query is a tree of nodes (`socialreaper/query.py`). `Paged` follows pages,
  `Nested` runs a child node for each parent item (or each batch of them),
  `Lookup` gets objects by id, several to a request, `Fixed` yields items that
  are already known, `Concat` chains nodes, `Skippable` marks a lookup that
  `skip_errors()` can pass over, and `Custom` wraps a hand-written generator for
  anything unusual.
- Every item a node emits carries a checkpoint, so every query can be resumed.
  All of these give exact checkpoints but `Custom`, which resumes by running
  again and dropping what was already delivered, so prefer the others where
  they fit. `tests/test_resuming.py` stops queries after every item, changes
  the list or a limit, and compares what two runs give with one. A node of
  your own belongs in its `OWN` table.

## The client class

```python
class Example(Client):
    name = "example"  # environment variables, CLI, cassette directory
    title = "Example"
    base_url = "https://api.example.com/v1"
    env = ("api_key",)  # constructor arguments read by from_env()
    min_interval = 0.0  # default seconds between requests
    openapi_url = None  # set it if the platform publishes OpenAPI

    def __init__(self, api_key: str, **options: Unpack[ClientOptions]) -> None:
        super().__init__(HeaderAuth("X-Api-Key", api_key), **options)
```

Credentials arrive through the constructor and are named so that `from_env()`
finds them as `SOCIALREAPER_<NAME>_<ARGUMENT>`. An argument with a default is
optional in the environment too.

**Requests never contain credentials.** Hand them to an `Auth`
(`socialreaper/auth.py`), which adds them just before sending. Requests end up
in logs, error messages, checkpoints and cassettes. If the API returns
ready-made "next page" URLs that embed a token, build the next request with
`Request.from_url(url, drop=["access_token"])`. Any `Request` moves a query
string in its URL into `params` when it is made, so `request.url` never has
one and adding a parameter later cannot lose it. A credential that goes in a
header of the module's own `Auth` should pass through
`clean_credential(value, what, header=True)`, which refuses a line break or a
character outside ASCII without showing the value.

Override these hooks as the API needs:

| Hook | Purpose |
| --- | --- |
| `_page(response)` | Split a list response into `Page(items, next_request)`. It also serves `client.paginate()` and `client.call()`, so make it cope with any list endpoint of the API. |
| `_paged(request, limit)` | Return the node that `client.paginate()` and `client.call()` follow a list with. The default is `Limited(Paged(request, self._page), limit)`. Override it when the friendly method for an endpoint uses a node of its own, such as one that leaves out items repeated across pages, so that `paginate()` on that path does the same. |
| `_error(response)` | Return the right `ApiError` subclass, or `None` for success, and change nothing on the client. Classify by the API's own error codes where the HTTP status is not enough, and build errors with `self._failure(response, SomeError, message=..., code=...)`. Throttling must become `RateLimitError`, exhausted quotas `QuotaExceededError`, bad credentials `AuthenticationError`. `None` for a status of 400 or more gets the error that `Client._error` makes of the response, so a list that ends with a 404 needs an `Ending` node. |
| `_rate_limit(response)` | Return `RateLimit(remaining, reset_after)` from the response headers so the client waits before it is throttled. `self._until(value)` converts epoch seconds or ISO 8601 times to seconds from now. For an API that asks for a pause without counting requests, return `RateLimit(pause=seconds)`, which leaves `client.stats.remaining` alone. Either holds back the requests of the bucket that `_bucket` names for the request. `bucket=` names another one, and `bucket=""` holds back every request. |
| `_bucket(request)` | Name the rate limit a request counts against, if the API has several. Asked each time the request is about to be sent. To space out the requests of one bucket only, call `self._limiter.space(bucket, seconds)` in the constructor: each request reserves its slot, so queries running together share the pace. |
| `_prepare(request)` | Add default parameters or headers that every request needs (call `super()._prepare` first). |
| `_credential_hosts()` | The hosts that may receive credentials. Defaults to the base URL's host, named with its port when the base URL gives one other than the usual; a request to any other host is sent without them. Override when the API spans several hosts. Credentials go to these hosts over HTTPS (plain HTTP only to `localhost`), on the usual port unless a host is named with its port, or to exactly the scheme, host and port of the base URL. The same check applies at each redirect. |
| `_operation_request(spec, operation, arguments)` | How `call()` turns an OpenAPI operation into a request, for APIs whose description encodes parameters differently from what the server accepts. |
| `_recover(error)` | Put right what caused an error that `_error` returned, such as an identifier the service changed, and return `True` to send the request again, at most once per request. The client renews rejected credentials by itself, but sends a request that was refused without credentials again only if this returns `True`. |
| `_new_transport()`, `_new_async_transport()` | Make the transports, for a platform that sends requests other than with httpx2. See `socialreaper/transport.py` for what a transport must do. |

Class attributes worth knowing: `min_interval` (default seconds between
requests), `openapi_url` (enables `call()` and `operations()`), and
`tls_session_tickets = False` for servers that drop connections from OpenSSL
3.0 when it offers TLS session tickets (Tumblr's does).

How many items a request asks for is up to the client, not the method.
`self._page_size(limit, maximum)` gives the endpoint's `maximum`, cut to the
client's `page_size` option and then to `limit`; pass `minimum=` for an
endpoint that refuses small pages. Methods have no `page_size` keyword of
their own. Several APIs call their page-size parameter `limit`, which would
clash with socialreaper's own `limit` anyway.

`_page_size_param` on the class names that parameter. A query that continues with
a higher limit then asks for larger pages after its place, where it would keep
those of the first run. Set it only for an API whose cursors point to an item.
Leave it out if any list of the API has numbered pages of a size that a request
can set, since page 4 is another place in another size.

## Friendly methods and queries

Methods on the client name a starting point or a search and return a typed
query. Methods on a query class are the edges from that kind of item and
return another typed query, so that steps chain:

```python
twitch.top_games(limit=5).streams(limit=20).users()
```

- Parameters are snake_case keywords with sensible defaults. `limit` is the
  most items for that step: in total for a starting point, per parent for an
  edge.
- Every step ends with `params: Mapping[str, Any] = {}`, by keyword only, for any
  other parameter of the API. It goes to the API unchanged and wins over what the
  step sets itself, as in `{**options, **params}`. `note_steps()` in
  `socialreaper/util.py` gives the step a copy of the caller's dictionary. Do not
  change that copy, since it is noted as an argument of the step.
- What a step starts from, such as the id of a post, can only be given by
  position: `def post(self, id: str, /)`. Its name can then change. Leave the `/`
  out where the caller chooses between names, as in Twitch's
  `user(login=None, *, id=None)`, and for the `query` of a search.
- The ends of a date range are `since` and `until`, whatever the API calls
  them. The docstring says whether each is inclusive: "at or after" or
  "after", "at or before" or "before". Give the two the type `When` from
  `socialreaper/util.py`, and convert them with its `rfc3339()` or `epoch()`, so
  that they take the same values on every platform. For a list that comes newest
  first from an API with no filter for dates, give the step `since` alone, and end
  the list with `TakeWhile` and the function that `at_or_after()` makes. Check first
  which date the list is sorted by, and what comes out of order.
- `sort` is what a list is sorted by, in the API's own words, and `order` is the
  direction, always `"asc"` or `"desc"`, whatever the API calls them. If the API
  has other words for the direction, convert the two and refuse any other value
  with `ConfigurationError`.
- An argument with a fixed set of values has them as its type, such as
  `sort: Literal["created", "updated"] = "created"`, and its docstring names
  each of them. Give a set that several methods share a name at the top of the
  module, and take `Order` for the direction from `socialreaper/util.py`. The
  types are for editors and type checkers: any value still goes to the API.
  Keep `str` for a set that is open or changes often, such as languages and
  metrics, and for text that can hold several values.
- `exclude=` leaves `replies` or `reposts` out of an account's posts, whatever the API
  calls them. Read it with `excluded()` from `socialreaper/util.py`.
- `replies()` gives the direct replies to each item, and `conversation()` every
  reply at any depth, as one flat list.
- Set the API's page-size parameter with `client._page_size(limit, maximum)`,
  so that a small limit does not fetch a large page and the client's
  `page_size` option applies.
- Items are the API's own JSON objects. Do not rename or reshape fields.
- A query class whose items are posts, comments or the like has a table named
  `_common` that says where `common()` finds its values. `author` is the name that
  is unique on the platform, if the item has it, and `text` is left as the API
  gives it. Return a class with a table of its own from a step whose items are of
  another shape, also if nothing follows from them. Add examples to
  `tests/test_common.py`, which fails for a class that has neither a table nor a
  place in its list of the others, and a row to the table in
  [](../guide/queries.md).
- Give every public method a return annotation and a docstring with a
  `:param name:` line per parameter. The reference documentation and the
  command-line help are both generated from them.
- Query classes override `_key(item)` when the id that edges need is not
  `item["id"]`, or differs between the item shapes the class can hold.
  Without it, a step that asks for the key of an item with no `id` raises
  `SchemaError` before it sends a request. An override that returns `None`
  has to be handled by the edges, since a request leaves out parameters that
  are `None`.
- Put an id or a name into a path with `segment(value)` from
  `socialreaper/util.py`, as in `f"boards/{segment(id)}/pins"`. It quotes the
  value and refuses an empty one, `.` and `..`, which would make the path that
  of another endpoint.
- Refuse an empty id or name in a parameter too: `filled(id)` for one that is
  required, `filled_list(names)` for one or several, and
  `refuse_empty(author=author)` for one that can be left out. An unset variable
  in a shell gives empty text, which many APIs take for a filter that was not
  given. `handle(name)` does the same for the name of an account and drops the
  `@` in front of it.
- Use `split_list(ids)` for ids, account names, codes and tags of which there
  can be several. It takes `"a,b"` as well as a list. Titles can have commas in
  them, so use `filled_list` for those.
- Take the address of a page wherever a method takes what the page is about. The
  module has a table, `_ADDRESSES`, with the patterns of the addresses that are
  taken for each kind of thing, such as `"/{username}"` for a user and
  `"/{username}/status/{id:d}"` for a post. `named(value, "post", _ADDRESSES,
  "x.com")` returns the id in an address, and a value that is no address as it is.
  `address()` returns everything that a pattern names, or `None`. Both refuse an
  address that no pattern fits, and the first pattern is the example in the error.
- Keep the table short. A pattern must not fit the address of another kind of
  thing: with `"/{username}/*"` for a user, the address of a post would give its
  author. Leave out the tabs of a profile, such as `/NASA/media`, unless they can be
  nothing else, as after the `@` on YouTube. Don't list the site's own pages to
  refuse them: `x.com/explore` asks X for a user called `explore`.
- Take an address on the platform's own sites only, so that a wrong link is
  noticed. There are two exceptions. On an open network, other apps show the same
  accounts and posts at the same paths, as those for Bluesky do, and an address
  on any site counts. Where the site is part of the name, as for an account of
  another Mastodon instance or a Tumblr blog on a domain of its own, it goes into
  the name, and the host is in braces in the pattern, as in `"{host}/@{name}"`. A
  client never sends anything to the site in an address, whichever rule applies: it
  reads an id or a name from the address, or gives the address to the API, as
  Mastodon's search needs it. The rule is about surprising results and not about
  safety.
- Take a URL that somebody typed apart with `split_url(url)`, which raises
  `ConfigurationError` for a malformed one. `urlsplit` alone is for the URLs of
  requests, which the client has checked.
- Edges are built with `self._each(child, QueryClass)`. Use
  `skip=(SomeError,)` for failures that are normal for that edge (comments
  turned off, an optional resource that is absent).
- An edge that leads from each item to one object at most, such as a video to
  its channel, is built with `self._look_up(fetch, QueryClass, size=N)` if the
  API takes several ids in one request. `wants` reads the id from the item
  and `has` from the object, where they are not the key and the `id`. An
  object without the id that `has` looks for comes again when a query resumes.
- Give each kind of account that has a starting point for one a starting point for
  several, which takes a list and leaves out those that are not found, with a warning.
  `socialreaper/platforms/_several.py` has `together(names, fetch, size)` for an API
  that takes several in one request, and `several(names, lookup)` for one that does not.
  Do not pass `known`, so that the edges start from the accounts that were found.
- For an edge that gives many items for each parent, but takes several
  parents in one request, use `self._each(child, QueryClass, batch=N)`.
- When the caller already gives the id an edge needs, pass `known=Fixed([{"id":
  ...}])` to the query class, so that the edge skips the lookup request. The
  items in it need only what the class's `_key` reads.
- A lookup that finds nothing should raise `NotFoundError` for a single item
  and leave the item out of a batch, even where the API answers 200.
- The request for a single item that a query starts from goes in a `Skippable`,
  so that `skip_errors()` treats a missing account the same on every platform.
  `tests/test_skip_errors.py` checks each method whose docstring says that it
  raises `NotFoundError`. Lists and searches do not go in one.

Keep the friendly surface to what most people need. `client.fetch()`,
`client.paginate()` and, with an OpenAPI description, `client.call()` reach
everything else.

## Tests

Each platform has `tests/test_<name>.py` with two kinds of test.

**Recorded tests** use the `make_client` fixture and run twice, once through
the synchronous API and once through the asynchronous one, against the same
cassette in `tests/cassettes/<name>/<test name>.json`:

```python
@pytest.fixture
def example(make_client) -> Example:
    return make_client(Example, api_key="test-key")


def test_user_posts(example, collect):
    posts = collect(example.user("official").posts(limit=5))
    assert len(posts) == 5
```

`uv run pytest tests/test_<name>.py --record` calls the real API with the
credentials in `.env` and rewrites the cassettes of the tests that ran.
`--live` calls the real API without writing anything. Assert on structure and
counts, not on values that change when a cassette is recorded again.

Recordings are never committed: they stay on the machine that made them. A test
without one replays the cassette of its name in `tests/handwritten/<name>/`, and
is skipped if there is none, as most are in CI. So each public method also needs
a hand-written test that checks its request and its items. Recording scrubs
credentials: sensitive parameter, header and JSON key names, the
credential values themselves, also URL-encoded, and `access_token=...` pairs and
passwords in URLs inside any text.

Record from the platform's own official or brand accounts and keep limits
small (2 to 5 items per page). Responses still name members of the public
(comments, replies, followers, search results), so each test module defines
an `Anonymiser`, from `tests/anonymiser.py`, and passes it to `make_client`. Its
rules describe the platform's accounts and posts, and a new recording goes
through it before it is saved:

```python
from .anonymiser import Anonymiser, Rule

ANONYMISE = Anonymiser(
    Rule(
        lambda item: "acct" in item and "username" in item,  # an account
        ids=["id"],
        handles=["username", "acct"],
        names=["display_name"],
        text=["note"],
        urls=["url", "avatar"],
        clear=["fields"],
    ),
    Rule(
        lambda item: "content" in item and "account" in item,  # a post
        owner="account",
        ids=["id"],
        text=["content"],
        urls=["url"],
    ),
    keep=[OFFICIAL_ACCOUNT_ID],
)


@pytest.fixture
def example(make_client) -> Example:
    return make_client(Example, anonymise=ANONYMISE, api_key="test-key")
```

Ids are swapped for stand-ins of the same form everywhere in the cassette,
requests and `Link` headers included, so replay still matches. Stand-ins come
from a hash of the real value, so recording again gives the same ones. Whatever
the test asked for by id or name is kept, along with the posts of kept
accounts; `keep` adds accounts the test reaches without naming them. Assert on
structure and on the kept accounts, never on a stand-in.
`uv run pytest --anonymise` applies a module's anonymiser to cassettes recorded
before it had one, without calling the API.

**Hand-written tests** use `MockTransport` with invented items. An error body
can have the wording, the codes and the shape of a real one, since the client
has to recognise them. Replace the rest: ids of requests such as `fbtrace_id`,
times, names, and whatever tells about the account or the token that got the
error. They are the tests that run everywhere, so they should cover the
module's own logic. Cover at least: how credentials are sent, bad credentials,
a missing resource, a bad parameter, throttling (and that the client waits the
right time), quota exhaustion if the API has quotas, and any pagination quirk
the module handles. `MockTransport` receives each `Request` as data and never
builds a URL. To check what goes over the wire, put an `httpx2.MockTransport`
behind `HttpxTransport` instead.

If an endpoint cannot be recorded (no working credential, a paid call, an
empty quota), write the cassette by hand from the documented response shape, in
the same JSON format, and put it in `tests/handwritten/<name>/<test name>.json`.
That folder is in git, so its files follow these rules:

- Invent every id, name, text, date, cursor and link, and make it look
  invented: `Made-up post 1`, `108412345678901`, `https://example.com/pictures/4.jpg`.
- Copy nothing from a real answer, even one that was anonymised or edited. A
  cassette with any such part belongs in `tests/cassettes`.
- Start the top-level `"note"` with "Written by hand", and say when, from which
  documentation and why.

`tests/test_package.py` refuses a file without that note, one marked as
anonymised, and one with stand-ins or with links to other hosts than the API's
own and example.com. It cannot tell a real name from an invented one, so read
the whole file before you commit it. `--record` and `--anonymise` never write
to this folder: a recording goes to `tests/cassettes` and is used first.

## Documentation

Add `docs/platforms/<name>.md` following `docs/platforms/twitch.md`: what the
module collects; a link to the platform's own instructions for getting
credentials (not a copy of them, which would go out of date), the environment
variables that hold them, and the scopes or access level the module needs; a
few examples; the methods and edges; the platform's limits; and the generated
reference.

## Checks

```sh
uv run pytest tests/test_<name>.py
uv run ruff check socialreaper/platforms/<name>.py tests/test_<name>.py
uv run ruff format socialreaper/platforms/<name>.py tests/test_<name>.py
uv run ty check socialreaper/platforms/<name>.py
```
