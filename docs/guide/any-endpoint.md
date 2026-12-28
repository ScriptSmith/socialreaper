# Calling any endpoint

The friendly methods cover what most collections need. APIs have many more
endpoints, and they change. Rather than mirror every endpoint as a method,
each client can call whatever its API offers, with the same credentials,
pacing, retries, pagination and checkpoints as the friendly methods.

## By path

`fetch` calls an endpoint once and returns its JSON. `paginate` returns a
query that follows a list endpoint page by page, the way that platform pages:

```python
twitch.fetch("chat/settings", params={"broadcaster_id": "141981764"})

for emote in twitch.paginate("chat/emotes/global"):
    ...

mastodon.paginate("api/v1/trends/tags", limit=20).collect()
```

Paths are relative to the API's base URL. A full URL works too, but credentials
are only sent to the API's own host and port, and not over plain HTTP unless the
base URL uses it, so a link found in an item is fetched without them. If a
parameter of a request to another host has a credential of the client in it, that
parameter is left out, and so is a field of its body. It can be there because an API
repeats your key in its links. A query string in the path or URL
is kept on every page, as in `twitch.paginate("streams?game_id=33214")`, and a
parameter in `params` replaces one of the same name there. Redirects are
followed, and the credentials go along only where a redirect stays on that host,
even if its address repeats the API key. Both take `headers=` for things like a
custom `Accept` media type. When a redirect or a link to the next page leads to
another scheme, host or port that may not receive the credentials, only `Accept`,
`Accept-Language`, `Content-Type` and `User-Agent` go along. The asynchronous
`afetch` matches `fetch`, and the query from `paginate` works with `async for`
like any other.

`limit` stops the query after that many items but does not change the page
size, and neither does the client's `page_size` option. Set the API's own
page-size parameter in `params` to fetch fewer items per request. X bills every item,
so there `paginate` needs a `limit`, and `limit=None` reads the whole list.

The client does not know a token that you put into `params=` or `headers=`, so it can
show in errors, logs and checkpoints. Give it to the client instead. For an API that
has no client here, that is an `auth`:

```python
from socialreaper import Client
from socialreaper.auth import BasicAuth

client = Client(BasicAuth("user", "password"), base_url="https://api.example.com")
client.fetch("reports")
```

{class}`~socialreaper.auth.BearerAuth`, {class}`~socialreaper.auth.HeaderAuth` and
{class}`~socialreaper.auth.QueryAuth` take a token or a key. A password in a URL is
refused.

## By operation, from the OpenAPI description

Many platforms publish an OpenAPI description: a machine-readable list of
every operation and its parameters. Where one exists, socialreaper reads it
and lets you call any read operation by its id:

```python
github.call("issues/list-for-repo", owner="python", repo="cpython", state="closed", limit=200)
x.call("searchPostsRecent", query="from:XDevelopers", max_results=10, limit=10)
```

- Arguments are checked against the description before anything is sent. A
  misspelt one is reported with the names the operation does take.
- Names are matched loosely, so `max_results`, `maxResults` and `post_fields`
  find `max_results`, `maxResults` and `post.fields`.
- The result is an ordinary query: it pages, takes `limit`, and resumes.
- Only operations that read are allowed.
- An operation parameter that clashes with `call`'s own keywords (`limit`,
  `params`) goes in `params`: `client.call("some/operation", params={"limit": 100})`.

To see what there is:

```python
for operation in github.operations("stargazers"):
    print(operation.id, operation.method, operation.path, operation.summary)
```

The description is downloaded from the platform the first time it is needed
and kept in your cache directory for a week, so it stays current without
socialreaper having to be released again. A download that fails is not tried
again. To use a description of your own, or to work offline, pass a file or a
parsed document:

```python
github = GitHub(spec="api.github.com.json")
```

Each platform's page says whether it has a description. For those that do
not, `fetch` and `paginate` reach everything by path.

## GraphQL

A GraphQL API lets you say exactly which fields you want in one request, so
there is nothing to wrap method by method. Write the query, and socialreaper
sends it and follows one connection's cursor to the end:

```python
query = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    discussions(first: 50, after: $cursor) {
      nodes { title url createdAt author { login } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

for discussion in github.graphql(
    query, {"owner": "python", "name": "cpython"}, path="repository.discussions", limit=500
):
    print(discussion["title"])
```

`path` names the connection to page through. The query must take the cursor
in a `$cursor` variable and select `pageInfo { hasNextPage endCursor }`
there. A `cursor` among the variables starts the connection after it.
Without `path` the query is sent once and its `data` is the only item.

If the query or the response lacks what the next page needs, the items so far
come first, and then a {class}`~socialreaper.ConfigurationError` or
{class}`~socialreaper.SchemaError` that says what is missing. A `limit` that
is reached before that needs no next page, so there is no error.

Items are the connection's `nodes`, or the `node` of each of its `edges`.
For fields that belong to the edge itself, such as when a repository was
starred, pass `edges=True` to get the edges whole.
