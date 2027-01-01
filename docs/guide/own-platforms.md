# Platforms of your own

A platform that socialreaper does not include can live in your own code as a
subclass of {class}`~socialreaper.Client`. It gets everything the built-in
platforms get: chained queries that work with `for` and `async for`,
checkpoints and `resumable()`, pacing, retries, `from_env()`, the writers and
the command line.

This page covers what such a client can override and call, and the parts of
socialreaper written for services that work differently from a typical API:
sessions kept in cookies, identifiers that the service changes from time to
time, work that needs another program, and transports other than httpx2.
[](../development/platforms.md) describes the hooks in more detail, as they
are used by the platforms in the package.

## A minimal client

```python
from typing import Unpack

from socialreaper import Client, ClientOptions, Item, Query, Request, Response
from socialreaper.auth import HeaderAuth
from socialreaper.query import Fixed, Limited, Page, Paged


class Posts(Query[Item]):
    def comments(self, *, limit: int | None = None) -> Query[Item]:
        """Each post's comments.

        :param limit: Most comments for each post.
        """
        client = self._client
        return self._each(
            lambda post: Limited(
                Paged(Request.get(f"posts/{post['id']}/comments"), client._page), limit
            ),
            Query,
        )


class Forum(Client):
    """A forum's API."""

    name = "forum"  # SOCIALREAPER_FORUM_API_KEY, and `socialreaper forum ...`
    title = "Forum"
    base_url = "https://forum.example/api"
    env = ("api_key",)

    def __init__(self, api_key: str, **options: Unpack[ClientOptions]) -> None:
        super().__init__(HeaderAuth("X-Api-Key", api_key), **options)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        cursor = body.get("next")
        following = response.request.with_params(cursor=cursor) if cursor else None
        return Page(body["items"], following)

    def posts(self, *, limit: int | None = None) -> Posts:
        """The newest posts.

        :param limit: Most posts.
        """
        return Posts(self, Limited(Paged(Request.get("posts"), self._page), limit))
```

`Forum.from_env().posts(limit=50).comments().resumable("comments.checkpoint")`
then works like any built-in platform.

A client's `name` cannot be one of the built-in platforms' names, in any
case, since the name chooses the environment variables credentials are read
from. A subclass of a built-in client, such as one that adds a method to
`YouTube`, keeps the built-in name and its variables. As a shell has to be able
to set those variables, a name has only the letters a to z, digits and `_`:
`dev_to`, not `dev-to`. A class with any other name, or with a string as its
`env`, raises `TypeError` when it is created.

## What you can override and call

These are the extension points. They can change in a minor release, such as 2.1, but
not in a patch release, and the changelog lists any change to them under its own
heading. [](../reference.md) describes each of them, and says
[what stays the same](#what-stays-the-same) in 2.x.

Set on the class: `name`, `title`, `base_url`, `env`, `min_interval` (the least
seconds between requests), `openapi_url` (where the API publishes an OpenAPI
description, for `call()` and `operations()`), `tls_session_tickets`
(`False` for a server that drops connections offering them) and
`_page_size_param` (what the API calls the number of items for a page, such as
`"limit"`). With the last one, a query that continues with a higher limit asks
for larger pages than the run before. Set it only if a cursor points to an item,
as an id, a time or a number of items does. With numbered pages, page 4 is
another place in another size.

Override on the client:

| Hook | What it does |
| --- | --- |
| `_page(response)` | Splits a list response into its items and the request for the next page. |
| `_error(response)` | Returns the error a response amounts to, or `None`. See below. |
| `_rate_limit(response)` | Reads rate-limit headers. See below. |
| `_bucket(request)` | Names the rate limit a request counts against. |
| `_prepare(request)` | Adds defaults every request needs, without credentials. See below. |
| `_credential_hosts()` | The hosts that may receive credentials. |
| `_recover(error)` | Puts right what caused an error, so the request is sent again. See below. |
| `_source()` | Says where the client gets its data, which tells resumable queries apart. See below. |
| `_new_transport()`, `_new_async_transport()` | Make the transports. See below. |

Override on a query class: `_key(item)`, which reads the id that the next step
needs from an item. By default it is `item["id"]`. Set `_common` on a class of
posts, comments or the like for `common()` to work on it. See below.

Call on the client:

| Method | What it does |
| --- | --- |
| `_exchange(request)` | Sends one request through the whole pipeline. For steps of your own. |
| `_follow(request, ...)` | Sends one from an auth. See below. |
| `_failure(response, ...)` | Makes the error for a response, for you to return or raise. See below. |
| `_page_size(limit, maximum)` | How many items to ask for in one request. |
| `_until(moment)` | Seconds until a time given as Unix seconds or in ISO 8601. |
| `_limiter.space(bucket, seconds)` | Spaces out the requests of one bucket. |

Call on a query: `_each(child, QueryClass)`, which runs a step for each item, and
`_look_up(fetch, QueryClass, size=N)`, which gets the one object that each item
leads to, several to a request. A query class takes the client, a step and, as
`known=`, stand-ins for the items. See below.

From the modules:

- `RateLimit`, `Request` and `Response`, from `socialreaper` itself;
- everything in {mod}`socialreaper.auth` and {mod}`socialreaper.testing`;
- `Paged`, `Page`, `Fixed`, `Nested`, `Lookup`, `Concat`, `Limited`, `Ending`,
  `Skippable`, `Custom` and `Common` from {mod}`socialreaper.query`, and for steps
  of your own `Node`, `Emit`, `Place`, `DONE`, `State` and `Flow`;
- `Call` and `Effect` from {mod}`socialreaper.http`;
- what a transport has to do, and `TransportError`. See below.

Apart from these and what the other pages of this guide describe, anything can
change in any release, whether its name starts with an underscore or not. That
includes `_paged` and `_operation_request` on the client, `Filtered`, `Mapped`,
`TakeWhile`, `SkipRule`, `advance`, `run_sync` and `run_async` in
`socialreaper.query`, the `rewrite` method of steps, and what is in the
checkpoints of the steps listed here. Keep a checkpoint as it is, and do not read
it or make one, other than for a `Node` of your own.

### Parameters of the API

The steps of the built-in platforms take any other parameter of the API in
`params`. Give a step of yours the same argument, by keyword only:

```python
def posts(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Posts:
    request = Request("GET", "posts", {"sort": "new", **params})
    return Posts(self, Limited(Paged(request, self._page), limit))
```

The step gets a copy of the caller's dictionary, or an empty one for `None`. A
`resumable()` query is known by what is in it, in any order. On the command line
`-P name=value` fills it. A step that takes `**params` instead works in Python, but
has no `-P`.

### An address for each client

`base_url` on the class is for a service with one address. For software that
many sites run, take the address in the constructor and pass it on as the option
of that name. Relative requests go there, and credentials to that host only:

```python
class Forum(Client):
    name = "forum"

    def __init__(self, host: str, **options: Unpack[ClientOptions]) -> None:
        options.setdefault("base_url", f"https://{host}/api")
        super().__init__(**options)
```

### Defaults for every request

`_prepare` gets the request as a step made it and returns the one to send. Call
`super()._prepare` first, which completes a relative URL. Leave alone what the
request has already, since it can come from the caller, as in
`forum.fetch("posts", params={"board": "news"})`:

```python
def _prepare(self, request):
    request = super()._prepare(request)
    return request.replace(params={"board": self.board, **request.params})
```

What `_prepare` adds is not in checkpoints, so a default that has changed by the
next run is used from there on.

### Settings that choose the data

A `resumable()` query continues a file only if the file is from the same query.
It knows the steps and their arguments, and what `_source` returns, which is the
base URL. If a setting of the client chooses the data too, such as `board`
above, add it. Otherwise a run for one board goes on where a run for another
stopped, and nothing is said:

```python
def _source(self):
    return f"{super()._source()}?board={self.board}"
```

Leave credentials out of it, and settings that only change how much of each item
comes back.

### Rate limits

`_rate_limit` returns a {class}`~socialreaper.RateLimit`, or `None` if the
response says nothing. With no requests `remaining`, the next one waits for
`reset_after` seconds:

```python
from socialreaper import RateLimit


def _rate_limit(self, response):
    left = response.headers.get("x-ratelimit-remaining")
    if left is None:
        return None
    reset = self._until(response.headers.get("x-ratelimit-reset"))
    return RateLimit(remaining=int(left), reset_after=reset)
```

An API that asks for a pause without counting requests is `RateLimit(pause=5)`.
If an API has several limits, `_bucket` names the one that a request counts
against, and other requests go on while it is used up. The limit in a response is
taken for the bucket of its request, unless `bucket` says otherwise. `_bucket` is
asked each time a request is about to be sent and gets it as the step made it. If
each host has a limit of its own, name the bucket after the URL that
`self._prepare(request)` gives.

### Items that are known already

When the caller gives the id that the next step needs, the lookup can be left
out. Give the query class stand-ins for its items as `known=`. They need only
what `_key` and the class's own steps read:

```python
def user(self, id: str, /) -> Users:
    """One user, by id."""
    request = Request.get(f"users/{id}")
    node = Skippable(Paged(request, lambda response: Page([response.json()])))
    return Users(self, node, known=Fixed([{"id": id}]))
```

`forum.user("7").posts()` then sends the request for the posts and no other, and
`forum.user("7")` on its own still gets the user.

### The same values as other platforms

{meth}`~socialreaper.Query.common` gives an item's id, address, author, time and
text under the names they have for every platform. It works on a query class
that says where they are:

```python
from socialreaper.query import Common


class Posts(Query[Item]):
    _common = Common(
        id="id",
        url=lambda post: f"https://forum.example/posts/{post['id']}",
        author=["user.login", "user.name"],
        created_at="created",
        title="title",
        text="body",
    )
```

Each value is a path as `select()` takes it, a function that takes the item, or a
list of these of which the first that has a value counts. Give `None` for what
the items never have. The client makes the id text, brings the time into one
form whatever the API's is, and puts the title before the text. An item that a
path or a function cannot read has `None` there.

### Errors

A response with a status of 400 or more is always an error. If `_error` returns
`None` for one, such as a 500 in an override that only looks for a 404, the
client raises the error that `Client._error` makes of it: a `ServerError` for a
500, with the message found in the response. So a step never takes a failed
request for an empty page. An API that answers 404 for a list with nothing in
it needs an {class}`~socialreaper.query.Ending` around the step.

`_error` only describes the response. If the client has to change something
before the request can succeed, do that in `_recover`, which gets the error and
says whether to send the request again. See [](#identifiers-the-service-changes).

`_failure(response, SomeError, message=..., code=...)` makes an error and returns
it, so write `return` in `_error` and `raise` elsewhere. Without a class it
chooses one by the status. When a response throttles the client, `retry_after`
is how many seconds the API says to wait. It is read from the `Retry-After` header
unless you give it, which an API that says so in the body needs:

```python
def _error(self, response):
    body = response.json_or_none()
    if isinstance(body, dict) and body.get("code") == "slow_down":
        return self._failure(response, RateLimitError, retry_after=body["seconds"])
    return super()._error(response)
```

Give the wait as the API states it, or `None` if it states none, and do not round it
or add to it. The client decides how long to wait:

- The first time a request is throttled, it waits as long as the API states, and at
  least a second. If the API states nothing, it waits 5 seconds.
- When the same request is throttled again, it waits 10 seconds, then 20, doubling
  up to 5 minutes, or as long as the API states if that is longer.

So a wait of 0 is not the same as `None`. It says that the request can be sent
again now, and so does a reset time that has passed, for which `_until` gives 0. The
client believes it once. If the response states no wait but the API's documentation
does, such as GitHub's "at least one minute", give that one. If an API has several
limits, a reset time counts only when the limit that it belongs to is used up. With
requests left, something else throttled the client, and the wait is `None`.

An API can repeat a credential in the text of an error. `_failure` hides it, and so
does the client for any error that `_error` returns or an auth's `acquire`
raises. Use `_failure` for an error that `_page` or a step of your own raises, or
that a `Page` holds as its `problem`, if its message has text from the response.

`_follow`, `_credentials_for`, `_onward`, `_without_secrets`,
`_ensure_credentials`, `_outgoing` and `_redactor` cannot be overridden: a class that defines one, or inherits one
from a class other than `Client`, is refused when it is created. Together
they fetch credentials, keep them to the hosts allowed to receive them and
keep them out of messages.

## What is hidden

The client knows its credentials by the values that
{meth}`~socialreaper.auth.Auth.secrets` of the auth returns. It finds them as they are,
URL-encoded and as in a `repr`, inside longer text too, and does this with them:

- In error messages, in logs and in the text of requests it writes `REDACTED` in their
  place.
- It leaves a parameter, a header or a field of the body out of a checkpoint if it has
  one of at least eight characters in it.
- It leaves a parameter or a field of the body out of a request to a host that may not
  receive credentials.

An auth of your own returns every credential it holds, and those that it has
replaced. If it adds a parameter to requests, it also gives the name of that in
{meth}`~socialreaper.auth.Auth.credential_params`:

```python
class Signed(Auth):
    def apply(self, request):
        return request.with_params(app=self.app, proof=self.proof)

    def secrets(self):
        return (self.proof,)

    def credential_params(self):
        return ("proof",)
```

APIs often repeat such a parameter in the link to the next page. A checkpoint leaves
it out by its name, so one that was saved before the credential was renewed has no old
value in it.

If a cursor, or a field of the body that has the cursor in it, also has a credential in
it, the checkpoint has no place to continue from, and resuming raises
`ConfigurationError`. This happens with a cookie that holds the id of the account. Such
an id is no credential, so leave it out of what `secrets()` returns.

A parameter or a header that a caller adds is not known as a credential, whatever its
name is. The `repr` of a request names its headers without their values, and that of a
response has the size of the content.

A checkpoint keeps these as they are, so take a credential out of them yourself:

- the path of a URL, as in a link that has a token between its slashes;
- what a {class}`~socialreaper.query.Custom` step puts into its own checkpoints;
- the `carry` of a page.

## Sessions kept in cookies

{class}`~socialreaper.auth.CookieAuth` sends cookies and keeps the ones that
responses set. Cookies go only to the client's credential hosts. A cookie a
response sets goes back to the host that set it, or to every host under its
`Domain`; cookies given to the constructor go to all credential hosts. A
`Domain` that many sites share, such as `co.uk`, is refused. The values it
holds are secret, and so are the last hundred it let go, so a cookie the
service replaced is still hidden in logs and error messages. The responses
that `_page`, `_error` and errors see have no `Set-Cookie` headers.

An auth that starts its own session sends requests from
{meth}`~socialreaper.auth.Auth.acquire` with `client._follow(request,
ensure=False)`. That sends the cookies held so far, follows redirects, and
passes each response to {meth}`~socialreaper.auth.Auth.observe`, where
`CookieAuth` keeps the cookies:

```python
from socialreaper.auth import CookieAuth


class Session(CookieAuth):
    refreshable = True  # start again when the service rejects the session

    def ready(self, now):
        return "csrftoken" in self

    def acquire(self, client):
        yield from client._follow(Request.get("https://forum.example/"), ensure=False)

    def apply(self, request):
        request = super().apply(request)
        return request.with_headers(**{"X-CSRFToken": self.get("csrftoken") or ""})

    def invalidate(self):
        self.clear()
```

`client._follow(request, credentials=False)` sends a request with no
credentials at all, such as for a script on another host. Inside `acquire`,
do not use `client._exchange` for a request that needs credentials: it waits
for `acquire` to finish.

Any {class}`~socialreaper.auth.Auth` can override `observe` to read what
responses give back. It is called only for responses to requests that the
auth added credentials to.

## Identifiers the service changes

Some services name their operations with identifiers that change when the
service ships a new version. Keep such values out of requests: checkpoints
store requests, and a checkpoint can outlive the identifier. Build the
request with a stable name and fill in the current identifier in
{meth}`~socialreaper.auth.Auth.apply`, which may change the URL or body as
long as the request still goes to a credential host:

```python
class Operations(Auth):
    def apply(self, request):
        head, _, name = request.url.rpartition("/")
        if name in self.ids:  # "graphql/UserPosts" is what checkpoints keep
            request = request.replace(url=f"{head}/{self.ids[name]}/{name}")
        return request
```

When the service rejects an identifier, have `_error` return an error class of
your own and `_recover` mark the identifiers as out of date:

```python
class StaleOperation(FatalApiError):
    pass


class Forum(Client):
    def _error(self, response):
        if response.status == 404 and response.request.url.startswith("graphql/"):
            return self._failure(response, StaleOperation, message="the operation id changed")
        return super()._error(response)

    def _recover(self, error):
        if isinstance(error, StaleOperation):
            self._auth.ids = {}  # ready() is now False, so acquire() reads them again
            return True
        return False
```

`_recover` is asked about each error from `_error`, before the retry policy.
When it returns `True` the request is sent again, and the auth's `ready()` and
`acquire()` fetch whatever was marked out of date. That happens once for each
request, and a later error of the same request goes to the retry policy.

Credentials that the service rejects need no `_recover`. At the first
`AuthenticationError` in answer to a request that had them, the client calls the
auth's `invalidate()`, if the auth is `refreshable`, and sends the request again
with new ones. A request that was refused without credentials is not sent again by
itself, since the same request would get the same answer. If it should go
elsewhere, or with credentials the next time, change what `_prepare` or the
auth's `needs()` goes by in `_recover`, and return `True`.
`error.response.credentials_sent` says which of the two it was.

## Steps of your own

A query is a chain of steps from {mod}`socialreaper.query`:
{class}`~socialreaper.query.Paged` follows a list one page after another,
{class}`~socialreaper.query.Fixed` gives items that are already known, and
`Query._each` runs a step for each item of the query before it.
{class}`~socialreaper.query.Lookup` gets objects by id, several to a request.
{class}`~socialreaper.query.Custom` runs any generator, but it resumes by
running the generator again and dropping the items it gave before.
A `Paged` step whose pages cannot be read on their own, such as a list that
repeats items of the page before, can hand data from each page to the next
with `carry`.

When a page has items but no way to get the next one, such as a response that
says there are more and gives no cursor, return the error with the items:
`Page(items, problem=error)`. `Paged` gives the items and then raises the
error, and a query whose limit is reached by then never sees it. An error
raised while the page is read loses the items.

When a platform stops giving a list before its end and the response shows it, such
as a search that finds 5,892 and stops at 1,000, say so with the last page:
`Page(items, capped="a search ends at its first 1,000 results, and 5,892 match")`.
The text goes to the log as a warning, with the name of the platform and the
request, and the query's iterator says that it `ended` at a `"cap"`. Leave it out
where the platform may have no more, since a warning that can be wrong is worse
than none. If the platform reports the cap as an error, give the text to `Ending`
as its `warning`.

When a platform may have left items out of a list that goes on, as a search does that
ran out of time, say so with `partial`:
`Page(items, following, partial="a search ran out of time, so some may be missing")`.
The query reads the pages after it as usual, and it has `ended` at a `"cap"` too. If
several pages of a list say it, the log has the text of the first. A page can have
both, `partial` for what it may lack and `capped` for what comes after it.

A page whose next request is the one that got it ends the list, since some APIs
give the last cursor again when there is no more. A list that goes round in
circles raises `SchemaError` after the items of the page: when it leads back to
an earlier request, when it gives the same items again and the same cursor with
them, or when four pages in a row have the same items, as from an API that
ignores the page number. Two pages count as having the same items if they have the
same ids and more than half of the items are unchanged. Rows that share an id,
such as one for each day, are not taken for one another, and a few view counts can
change between two requests. Pages with an item that has no id are not compared.

{class}`~socialreaper.query.Limited` stops another step after a number of
items, and {class}`~socialreaper.query.Ending` ends one at an error that means
the list is over.

A method that starts from one thing that may be missing, such as a user, puts
its request in a {class}`~socialreaper.query.Skippable`, so that `skip_errors()`
covers it:

```python
class Forum(Client):
    def user(self, name: str, /) -> Users:
        """One user, by name."""
        request = Request.get(f"users/{name}")
        return Users(self, Skippable(Paged(request, lambda response: Page([response.json()]))))
```

A list whose pages each link to several more, such as a comment tree with a
"more replies" link under each thread, needs a step of its own: a subclass
of {class}`~socialreaper.query.Node`. Its `flow(client, state)` is a
generator. It gets responses with `yield from client._exchange(request)`,
yields an {class}`~socialreaper.query.Emit` for each item with the
checkpoint to continue after that item, and returns `None` at its end. A
checkpoint is a dict of JSON values, and {data}`~socialreaper.query.DONE`
says that nothing is left. This one keeps the pages still to read, and how
many items of the first of them it has given:

```python
from dataclasses import dataclass

from socialreaper import ConfigurationError
from socialreaper.query import DONE, Emit, Flow, Limited, Node, State


@dataclass(frozen=True)
class Thread(Node[Item]):
    post: str

    def flow(self, client, state: State | None) -> Flow[Item]:
        if state is not None and state.get("done"):
            return None
        if state is not None and set(state) != {"pages", "given"}:
            raise ConfigurationError("the checkpoint is not one of Thread's")
        pages = list(state["pages"]) if state else [f"posts/{self.post}/comments"]
        given = state["given"] if state else 0
        while pages:
            response = yield from client._exchange(Request.get(pages[0]))
            comments = response.need("comments")
            later = pages[1:] + response.need("more")  # links to more replies
            for index in range(given, len(comments)):
                if index + 1 < len(comments):
                    after = {"pages": pages, "given": index + 1}
                else:
                    after = {"pages": later, "given": 0} if later else DONE
                yield Emit(comments[index], after)
            pages, given = later, 0
        return None
```

`Posts.comments` would then return
`self._each(lambda post: Limited(Thread(post["id"]), limit), Comments)`.

A step that sends many requests without finding an item can yield a
{class}`~socialreaper.query.Place` with a checkpoint, so that a query that is
stopped there does not repeat them.

Two rules keep a step right when a query is resumed:

- It does not count towards a limit. `Limited` does, over all the runs
  together, and keeps its count in the checkpoint around the step's own.
- It never changes a checkpoint it has given to `Emit`. A step that keeps a
  list in its checkpoints passes a copy of it each time.

Checkpoints are written to files, so keep credentials out of them: let the
auth add them in `apply`, and keep only what identifies the next request.

## Work that is not an HTTP request

An auth or a {class}`~socialreaper.query.Custom` flow that needs to run
something that blocks, such as another program or a browser, yields a
{class}`~socialreaper.http.Call` effect. The synchronous driver calls the
function in place. The asynchronous one runs it in a worker thread, so that
other queries go on in the meantime. Its return value comes back from the
`yield`, and an exception it raises is raised there, with a `StopIteration`
turned into a `RuntimeError` as a generator would turn it:

```python
from socialreaper.http import Call


class BrowserSession(CookieAuth):
    def acquire(self, client):
        cookies = yield Call(read_cookies_with_a_browser, "starting a session")
        for name, value, domain in cookies:
            self.set(name, value, domain=domain)
```

Annotate generators that yield effects as `Generator[Effect, Any, ...]`, with
{data}`~socialreaper.http.Effect` from {mod}`socialreaper.http`.

## Errors that affect every request

Two error classes are for failures that skipping one item cannot help:

- {class}`~socialreaper.BlockedError`: the service refused the client as a
  whole, such as by asking for a check the client cannot pass. It is not
  retried.
- {class}`~socialreaper.SchemaError`: a response lacks something the client
  depends on, so the API has changed.

{meth}`~socialreaper.Query.skip_errors` never skips either, whatever classes
it is given. Subclass them for the service's own cases.

{meth}`Response.need(path) <socialreaper.Response.need>` reads a value the
client cannot do without and raises `SchemaError` when it is missing, naming
what was missing. Use it for cursors and the lists that hold items, where
`.get()` would end the results early without saying so:

```python
def _page(self, response):
    timeline = response.need("data.user.timeline")
    cursor = response.need("data.user.timeline.cursor")  # null on the last page
    ...
```

Read values that a service leaves out to mean "no more", such as a cursor
missing from the last page, with `.get()`.

## Transports

A client makes its transports with `_new_transport()` and, once for each
event loop, `_new_async_transport()`. Override them to send requests some
other way; read `self.timeout` and `self.proxy` for the client's settings.
A `transport=` given to the constructor still wins.

```python
class Forum(Client):
    def _new_transport(self):
        return MyTransport(timeout=self.timeout, proxy=self.proxy)

    def _new_async_transport(self):
        return MyAsyncTransport(timeout=self.timeout, proxy=self.proxy)
```

A transport has `send(request)` and `close()`, or `asend(request)` and
`aclose()`, and returns a {class}`~socialreaper.Response`. To keep the
client's guarantees it must:

- send the request as given and add no credentials or cookies of its own;
- return redirects without following them, so that the client decides at
  each step whether credentials go along;
- keep no cookies that responses set, since the client's auth sees them;
- keep each value of a repeated header such as `Set-Cookie` as a separate
  pair in the response's headers;
- not retry, and raise {class}`~socialreaper.transport.TransportError` when no
  response arrives, with `retryable` saying whether sending again could work.

A transport that keeps a session of its own, such as one that sends requests
from a browser, holds cookies and may follow redirects itself. Those
credentials never pass through the client, which can neither keep them to the
credential hosts nor hide them. Such a transport must send its session only
to the hosts it belongs to, and its client's auth should add nothing that may
not go wherever the transport sends a request.

The client adds its `User-Agent` to every request that has none
(`socialreaper/<version>` unless `user_agent=` says otherwise).

## The command line

`--load` adds the platforms that a module defines to the `socialreaper`
command. The module is imported as `python -m` would import it: from the
current directory or from the installed packages. Give its name, such as
`mytool.forum` for `mytool/forum.py`, rather than a path.

```sh
socialreaper --load mytool.forum forum posts --limit 10 comments -o comments.jsonl
socialreaper --load mytool.forum:Forum forum --help    # one class only
socialreaper --load mytool platforms                   # every client mytool imports
```

`--load` adds every subclass of `Client` with a `name` that the module
defines or imports, apart from the built-in platforms. It can be given more
than once, anywhere on the line. To load modules on every run, list them in
the `SOCIALREAPER_PLATFORMS` environment variable, separated by spaces or
commas. socialreaper reads that variable from the environment only, never
from a `.env` file, because loading a module runs its code. For the same
reason the modules it names are imported from the installed packages only,
not from the current directory, so that a file in whatever directory the
command runs in cannot take their place.

The command finds a platform by its name in any case: `DevTo`, `devto` and
`DEVTO` are the same one, and continue the same checkpoint. Loading two
platforms whose names differ only in case is an error, as it is when they have
the same name. A platform called `help`, `platforms` or `completion` comes
before the word of the command, and the general help still lists every platform.

The command line reads the client's constructor arguments, methods and
docstrings as it does for the built-in platforms, `--help` included.

A method is a step if its return annotation is a query class, such as
`-> Query[Item]`. One without a return annotation is not offered. `--help` names
those that seem to return a query, and when a line is refused and has the name
of such a method, the command says why.

A method that has the name of one that every client or query has, such as
`first`, `one`, `limit` or `call`, is not offered either, and nothing says so.
Give it another name.

A step's last positional argument takes every word up to the next step if it is
`*args` or its annotation has a type for several values, such as
`str | Iterable[str]`, and one word if not. Call the words to search for
`query`: when they are optional, a step name right after a search is refused,
since it could be either. An argument whose type is a `Literal`, such as
`sort: Literal["new", "top"] = "new"`, takes only those values on the command
line, and its help lists the ones that the docstring does not name.

An argument that takes only `bool` is an option without a value, `--loud` and
`--no-loud`, also when it has no default. One that can be `None` takes the word
`none` for it, or only `None` if it takes text too. It makes no difference
whether you write `int | None` or `Optional[int]`, use a type alias or
`Annotated`, or import `annotations` from `__future__`.

A word is read as `str`, `int`, `float`, `bool`, a value of a `Literal`, `None`, or
several of those, and a mapping is a JSON object on the line. A date stays
text, and so does the word for an argument with any other type, or with one that
only a type checker imports.

Help prints the first paragraph of the class docstring, and as an example the
first indented line in it that starts with `socialreaper`:

```python
class Forum(Client):
    """Client for the forum's API.

    On the command line::

        socialreaper forum posts --limit 20

    :param api_key: A key from the forum's settings page.
    """
```

In the docstring of a step, ``` :meth:`posts` ``` and ``` ``.posts()`` ``` are
shown as the name the step has on the command line. The text of an argument is
printed as it is, so words such as "only posts with this tag" suit both places
better than "pass `tag="x"`".

The names of the options that go anywhere on the line, such as `--format`,
`--load`, `--select` and `--version`, are taken. On the command line, a
constructor argument or a step's argument with one of those names can be read
as the option for the whole run, so call it something else, such as
`api_version`.

A script of your own can call `socialreaper.cli.main` with the platforms to
offer, in place of the built-in ones:

```python
from socialreaper.cli import main
from socialreaper.platforms import all_platforms

from .forum import Forum

if __name__ == "__main__":
    raise SystemExit(main(platforms={**all_platforms(), "forum": Forum}))
```

## Testing

{class}`~socialreaper.testing.MockTransport` answers requests from a function,
with no network:

```python
from socialreaper.testing import MockTransport, instant, json_response


def site(request):
    assert request.headers["X-Api-Key"] == "key"
    return json_response({"items": [{"id": "p1"}]})


def test_posts():
    forum = Forum(api_key="key", transport=MockTransport(site))
    instant(forum)  # waits return at once
    assert forum.posts().collect() == [{"id": "p1"}]
```

{func}`~socialreaper.testing.json_response` takes header pairs for a header
that repeats, such as a page that starts a session:
`json_response(text="", headers=[("Set-Cookie", "csrftoken=abc"), ("Set-Cookie", "sid=s1")])`.
