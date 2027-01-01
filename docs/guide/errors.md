# Errors, retries and rate limits

## What the client handles for you

Before raising anything, a client:

- **retries** network failures and 5xx responses, waiting about 1, 2, 4 and 8
  seconds between attempts;
- **paces itself** using the rate-limit information the platform sends, and
  waits before a request that would be throttled. Where a platform keeps
  separate limits for different requests, such as GitHub's for search and
  for everything else, a used-up limit holds back only the requests it
  counts;
- **sits out throttling**: when the platform answers "too many requests", it
  waits as long as the platform says and tries again. When the platform
  names no wait, the client waits 5 seconds, then 10, doubling each time. A
  request that is throttled again after the wait that the platform named waits
  at least that long too: 10 seconds the second time, then 20;
- **renews** credentials that expire, where the platform issues short-lived
  tokens. When the service that issues them is down or busy, that request
  is retried like any other.

All of this is logged under the `socialreaper` logger: retries after a failure and
waits of a minute or more at `WARNING`, shorter waits for rate limits and
throttling at `INFO`, and every request at `DEBUG`. A parent that a query skips, a list that ends at a cap of the
platform and a search that ran out of time are warnings too, and the query's iterator
says the same afterwards (see [](resuming.md#why-a-run-stopped)). Python prints
warnings to standard error even when logging is not set up. To see the rest:

```python
import logging

logging.basicConfig()
logging.getLogger("socialreaper").setLevel(logging.INFO)
```

Setting the level of the `socialreaper` logger alone keeps out the HTTP
library's own log, which lists every URL. Neither log shows the credentials that
you give to a client. The logs of other libraries are out of socialreaper's reach.

For a progress display of your own, `client.stats` counts the requests and
retries so far and says what the client is waiting for, and until when:

```python
from rich.progress import track

for post in track(mastodon.hashtag("python").limit(1000), total=1000):
    save(post)
print(mastodon.stats.requests, "requests,", mastodon.stats.waited, "seconds waiting")
```

## Tuning it

Every client accepts these keyword arguments:

| Argument | Default | Meaning |
| --- | --- | --- |
| `retry` | `Retry()` | When to try a failed request again, and how long to wait first. See below. |
| `max_wait` | 900 | Longest single wait, in seconds, that the client sits out when the API asks it to wait: throttling, a used-up rate-limit window, or a `Retry-After` on a server error. A longer wait raises the error instead. The spacing between requests (`min_interval`) does not count. `None` waits as long as it takes; `0` never waits for the API. |
| `min_interval` | per platform | Least seconds between the starts of any two requests the client sends, from all of its queries together. |
| `page_size` | none | Most items to ask for in one request. By default a request asks for as many as the endpoint allows, or as few as the limit needs. Lower it if an API answers that a request asks for too much data. |
| `timeout` | 30 | Seconds to wait for each response. |
| `user_agent` | `socialreaper/<version>` | The `User-Agent` header. |
| `proxy` | none | A proxy URL for all requests. |

```python
from socialreaper import Retry

twitch = Twitch.from_env(max_wait=None, retry=Retry(attempts=8, max_backoff=300))
```

## Retry policies

A client asks its retry policy about every failed request: network failures,
server errors, throttling, and anything else the API refused. The policy
returns the seconds to wait before trying again, or `None` to give up and
raise. {class}`~socialreaper.Retry` is the default policy, and its fields
cover the usual choices:

| Field | Default | Meaning |
| --- | --- | --- |
| `attempts` | 4 | Retries after a failure of a type in `on`. `0` never retries. |
| `backoff` | 1 | Seconds before the first retry. |
| `factor` | 2 | How much longer each wait is than the one before. `1` waits the same each time. |
| `max_backoff` | 60 | Longest wait between retries. |
| `jitter` | `True` | Wait a random amount between half and all of each wait, so that many clients do not retry in step. |
| `throttles` | 4 | Times to wait out throttling on one request before raising `RateLimitError`. `0` raises at once. |
| `on` | `(NetworkError, ServerError)` | The errors worth retrying. |

A wait the API asks for with `Retry-After` is never cut short. When it is
longer than `max_wait`, the error is raised instead, for a server error as
for throttling. Exhausted quotas are never retried, since waiting does not
refill them.

Any function that takes the error and the number of times this request has
failed (1 the first time) can be the policy instead. It is asked about
throttling too, with a {class}`~socialreaper.RateLimitError`, and a `None`
for that raises the error at once instead of waiting. The client's later
requests still wait for the throttle to pass, or raise at once if it lasts
longer than `max_wait`. So hand the errors the function does not decide
itself to a `Retry`:

```python
from socialreaper import NetworkError, Retry, ServerError

usual = Retry()


def patient(error, attempt):
    if isinstance(error, (NetworkError, ServerError)):
        return 30 * attempt if attempt <= 10 else None
    return usual(error, attempt)


youtube = YouTube.from_env(retry=patient)
```

Whatever the policy returns, for throttling or any other failure, the client
waits at least as long as the API asked.

What happens when a retried request still fails is a separate choice, made
on the query: by default the error stops it with a checkpoint to continue
from (see [](resuming.md)), and {meth}`~socialreaper.Query.skip_errors` moves
on to the next parent instead, or ends the query without items if what it
starts from is missing. See [](queries.md).

## Exceptions

Everything socialreaper raises derives from
{class}`~socialreaper.SocialReaperError`. Failed requests raise
{class}`~socialreaper.ApiError` or a subclass:

| Exception | Meaning | Worth retrying later? |
| --- | --- | --- |
| {class}`~socialreaper.NetworkError` | No response: connection failure or timeout, after retries. | Yes |
| {class}`~socialreaper.ServerError` | The API failed (5xx), after retries, or asked for a wait longer than `max_wait`. | Yes |
| {class}`~socialreaper.RateLimitError` | Throttled, and the client has waited as long as its settings allow: the next wait is longer than `max_wait`, or the request was throttled more often than the retry policy waits out (`throttles` in `Retry`). `retry_after` says how long to wait. | Yes, after `retry_after` |
| {class}`~socialreaper.QuotaExceededError` | A daily or monthly quota or a spending cap is used up. A kind of `RateLimitError`. | When the quota resets |
| {class}`~socialreaper.AuthenticationError` | Credentials are missing, wrong or expired. | No |
| {class}`~socialreaper.ForbiddenError` | Credentials are fine but may not do this. | No |
| {class}`~socialreaper.NotFoundError` | The thing asked for does not exist or is hidden. | No |
| {class}`~socialreaper.BadRequestError` | The API rejected a parameter. | No |
| {class}`~socialreaper.BlockedError` | The service refuses the client as a whole, for example its network address, and would refuse any other request too. | No |
| {class}`~socialreaper.ResponseError` | The API answered with something unreadable. | Maybe |
| {class}`~socialreaper.SchemaError` | An answer lacks something the client depends on, such as the cursor of the next page, or a list leads back to pages that it has given. The API has changed, or a GraphQL query does not ask for what is needed. A kind of `ResponseError`. | No, look for a newer version of socialreaper or correct the query |

The rows from `AuthenticationError` to `BlockedError` share the base class
{class}`~socialreaper.FatalApiError`. A mistake in the arguments or the
settings, such as a missing credential, raises
{class}`~socialreaper.ConfigurationError`, which is no `ApiError`. Nearly all
are found before any request. A few show only while a query runs, such as a
function given to `where` that returns something to await.
The command line has an exit status for each kind, listed in [](cli.md).

A client trusts the certificates that the system trusts. In a container that has none,
every request ends in a `NetworkError` with `CERTIFICATE_VERIFY_FAILED` in it. Install
the system's package of certificates there, which is usually called `ca-certificates`,
or set `SSL_CERT_FILE` to the path of a file that has them.

An `ApiError` carries what you need to act on it:

```python
from socialreaper import ApiError, RateLimitError

try:
    items = query.collect()
except RateLimitError as error:
    print("try again in", error.retry_after, "seconds")
except ApiError as error:
    print(error.platform, error.status, error.code, error.message)
    if error.request is not None:
        print(error.request.describe())  # the request, without credentials
```

`error.request` and `error.response` are `None` where there was none, as in the
`NotFoundError` of `one()` on a query without items.

Error messages and logs never contain the credentials that you gave to the client,
and neither does the log of httpx2. They have `REDACTED` in their place, also where the
API repeats a credential in its answer or in its link to the next page.
`error.response` holds the answer as it came.

The client goes by the values that it holds. A token that you put into `params=`,
`headers=` or `json=` yourself is like any other value to it, and can show in errors,
logs and checkpoints. Give it to the client if you can. The plain `Client` takes an
`auth`, such as {class}`~socialreaper.auth.BearerAuth`, for an API that has no client
here.

A URL with a user name or a password in it, as in `https://user:password@host`,
raises `ConfigurationError`, and the message shows no part of it. Give them to the
client instead: `Client(BasicAuth("user", "password"), base_url="https://host")`. If
an API gives such a URL as the next page or in a redirect, the query stops with a
`ResponseError` or a `NetworkError`. The address of a `proxy` can have a password. In
it, `/` is written `%2F`, `?` is `%3F` and `#` is `%23`.

Credentials lose any whitespace around them, such as the line break at the
end of a token read from a file. One with a line break or another control
character inside, or one sent in a header with a character outside ASCII
(such as the "…" of a shortened copy), raises `ConfigurationError` before
anything is sent, without showing the value. If the HTTP library still
refuses to send a request, the `NetworkError` says so without showing the
value, and the request is not retried.

An error raised while iterating a query also carries `error.checkpoint`, from
which the query can continue. `collect()` gives you nothing when it fails, so the
checkpoint of its error is where it started. See [](resuming.md).
