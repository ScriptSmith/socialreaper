# Facebook

Collects from Facebook's Graph API: Pages and their posts, comments and
replies, reactions, photos, albums, videos and insights. Any other object or
edge of the graph is reachable by name with `node()` and `edge()`.

What a token reads depends on its permissions and on what Meta has approved
its app for. There are three levels, below. For the third this module follows
Meta's documentation and has not been run against the live API.

## What a token can read

### A basic user token

Any Facebook user can make one with any app. Without further permissions it
has only `public_profile`, and it reads:

- its own user, with `me()`: `id` and `name` by default, and `first_name`,
  `last_name`, `short_name`, `name_format` and `picture` when asked for.
  Fields that need a permission the token lacks, such as `email` or
  `birthday`, are left out of the answer without an error;
- the permissions it has, with `facebook.paginate("me/permissions")`;
- the profile picture of any Page, with
  `facebook.page("facebook").edge("picture")`, which needs no token at all.

Nothing else. `page()` raises `ForbiddenError` for every Page, by username or
by id, and so do its edges, such as `posts()`. The message says what is
missing: "This endpoint requires the 'pages_read_engagement' permission or
the 'Page Public Content Access' feature or the 'Page Public Metadata Access'
feature". `search_pages()` raises `ForbiddenError` with "Authorization Error".
`my_pages()` and the token's own posts (`me().edge("posts")`) come back as
empty lists, not errors.

### A Page you manage

Someone who manages a Page can read it, given the permissions
`pages_show_list`, `pages_read_engagement` and `pages_read_user_content`. This
needs no review by Meta: a new app works for the people who have a role on it
and for the Pages those people can do tasks on.

Most of it takes the Page's own token, which `as_page()` gets with the user
token (see [Credentials](#credentials)). It reads:

- the Page's details, its posts and feed, and public posts that tag it;
- the comments and replies on those posts, with the names of who wrote them, and
  their reactions;
- the Page's photos, albums and videos;
- the Page's insights, with `read_insights`.

The user token itself reads the list of Pages, their details, albums and videos.
It is refused the posts and what is under them with an `AuthenticationError`, and
gets an empty list of uploaded photos, without an error.

### Page Public Content Access

Pages you do not manage are refused, however public they are, unless Meta
has approved your app for the
[Page Public Content Access](https://developers.facebook.com/documentation/development/features-reference/page-public-content-access)
feature. That takes a verified business, App Review and a yearly
recertification. An approved app reads other Pages' details, posts and
comments, and `search_pages()`, but gets comments without their ids and
without their authors.
[Page Public Metadata Access](https://developers.facebook.com/documentation/development/features-reference/page-public-metadata-access)
is a smaller feature: Page details and `search_pages()`, without posts.

### Closed to ordinary apps

Groups (removed in April 2024), events, other people's profiles and posts,
and keyword search over posts. Who reacted to a post is only shown to the
Page's own token; everyone else gets counts. Meta's route for researchers is
the Meta Content Library, whose data stays inside Meta's own analysis
environment, so this module cannot reach it.

## Credentials

Tokens come from a Meta app, which is free; see Meta's
[guide to creating an app](https://developers.facebook.com/documentation/development/create-an-app).
To read a Page you manage, give the app the
[Pages use case](https://developers.facebook.com/documentation/development/create-an-app/pages-use-case)
with the permissions `pages_show_list`, `pages_read_engagement`,
`pages_read_user_content` and, for insights, `read_insights` (Meta's
[permissions reference](https://developers.facebook.com/documentation/development/permissions)
describes each). Meta's
[access token guide](https://developers.facebook.com/documentation/facebook-login/guides/access-tokens)
says how to get a user token, for example from the Graph API Explorer, and
how to trade it for a
[long-lived one](https://developers.facebook.com/documentation/facebook-login/guides/access-tokens/get-long-lived).

| Constructor argument | Environment variable |
| --- | --- |
| `access_token` | `SOCIALREAPER_FACEBOOK_ACCESS_TOKEN` |
| `api_version` (optional, `"v27.0"`) | |
| `app_secret` (optional) | `SOCIALREAPER_FACEBOOK_APP_SECRET` |

```python
from socialreaper import Facebook

facebook = Facebook(access_token="...")
facebook = Facebook.from_env()
```

Tokens do not last:

- A long-lived user token expires 60 days after it was made, and the app's
  access to the user's data lapses after 90. There is no refresh token: log in
  again for a new one. Meta's
  [Access Token Debugger](https://developers.facebook.com/tools/debug/accesstoken/)
  shows when a token expires. Asking the API's `debug_token` instead puts the
  token in the address of the request, where it would travel with any error
  the request raises.
- A token can stop working before then. Meta invalidates it when the user
  changes their password or "for security reasons" (error code 190, subcode
  460), and cancels every token of an app that has gone 90 days without a
  login or a call.
- A Page token made from a long-lived user token has no expiry date, and a
  system user token, created in a business portfolio's settings, can be made
  without one.

The token is sent in an `Authorization` header. Pass `app_secret` if the app
has "Require App Secret" switched on; each request then carries the
`appsecret_proof` that setting asks for.

A Page's posts and most of what else it has are only given to the Page's own
token. `facebook.as_page(page_id)` asks the API for that token and returns a
second client that uses it (`await facebook.aas_page(page_id)` in asynchronous
code). You can also pass a Page token as `access_token` directly. The command
line has no `as_page()`: put the Page's token, which
`socialreaper facebook fetch PAGE_ID fields=access_token` prints, in
`SOCIALREAPER_FACEBOOK_ACCESS_TOKEN`.

`facebook.me().first()` is the quickest check that a token works, and
`facebook.paginate("me/permissions")` lists what it has been granted.

## Examples

The Pages you manage:

```python
for page in facebook.my_pages():
    print(page["id"], page["name"], page["tasks"])
```

A Page's posts since the start of the year, with their counts:

```python
fields = [
    "id",
    "created_time",
    "message",
    "permalink_url",
    "shares",
    "reactions.summary(total_count)",
    "comments.summary(true)",
]
page = facebook.as_page("1234567890")
for post in page.page("1234567890").posts(fields=fields, since="2026-01-01"):
    print(post["created_time"], post["reactions"]["summary"]["total_count"], post.get("message"))
```

Every comment and reply on the 50 newest posts, with authors, saved to CSV:

```python
from socialreaper.tools import write_csv

page = facebook.as_page("1234567890")
comments = (
    page.page("1234567890")
    .posts(limit=50)
    .comments(filter="stream", fields=["id", "created_time", "from", "message", "parent"])
    .with_parent("post_id")
)
write_csv(comments, "comments.csv")
```

A week of Page insights:

```python
metrics = page.page("1234567890").insights(
    ["page_follows", "page_media_view"], period="day", since="2026-11-01", until="2026-11-08"
)
for metric in metrics:
    print(metric["name"], [value["value"] for value in metric["values"]])
```

Edges that have no method of their own, asynchronously:

```python
page = await facebook.aas_page("1234567890")
async for attachment in page.page("1234567890").posts(limit=20).edge("attachments"):
    print(attachment["type"], attachment.get("url"))
```

## Methods

| Starting point | Returns |
| --- | --- |
| `page(id)`, `pages(ids)`, `my_pages()`, `search_pages(query)` | Pages |
| `post(id)` | posts |
| `comment(id)` | comments |
| `photo(id)`, `video(id)`, `album(id)` | photos, videos, albums |
| `me()`, `node(id)` | objects of any kind |
| `as_page(page_id)` | a client that uses the Page's token |

| From | Edges |
| --- | --- |
| Pages | `posts()`, `feed()`, `tagged()`, `photos()`, `albums()`, `videos()`, `insights(metrics)` |
| posts | `comments()`, `reactions()`, `insights(metrics)` |
| comments | `replies()`, `reactions()` |
| photos, videos | `comments()` |
| albums | `photos()`, `comments()` |
| anything | `edge(name)` |

`page()` takes a Page's numeric id or its username, the name in its
`facebook.com` address. A starting point that names one object does not fetch
it when only its edges are used: `facebook.page(id).posts()` is one request.
For that reason `with_parent()` on such an edge adds the id or username as it
was given, and `"me"` on an edge of `me()`. Name a Page by its numeric id to
have ids there.

`pages()` fetches every Page first, one request each, and leaves out those that do
not exist. One that the token may not read stops the query with `ForbiddenError`,
unless `skip_errors()` is there to leave it out too.

The methods take `fields`, a list of the fields to return (`insights()` takes
metric names instead). Without it the API returns a few defaults, such as `id`, `created_time` and `message` for a
post. A field can be a nested request in the API's own syntax, as in
`"comments.limit(5){message,from}"`. Meta's
[Graph API reference](https://developers.facebook.com/docs/graph-api/reference)
lists the fields and edges of each kind of object.

A nested list such as `comments.summary(true)` holds only its first page,
with `paging` links to the rest. The API puts the access token, and the
`appsecret_proof`, in those links; the client takes both out, there and in
what `fetch()` returns, so that they are not saved with the items. Use the
edge, such as `.comments()`, to collect a whole list.

`posts()` and `feed()` take `since` and `until`. `comments()` takes `order`
(`asc` for oldest first or `desc` for newest first) and `filter` (`toplevel`,
the default, or `stream` for comments and replies in one list). `photos()`
returns uploaded photos unless `type` says `profile`.
`search_pages()` only works for apps with Page Public Content Access or Page
Public Metadata Access.

For everything else there are `facebook.fetch(path)` for one request and
`facebook.paginate(path)` for a list, both with paths as Meta's reference
writes them, such as `"me/permissions"`.

## Limits

- Usage is counted in percentages of an allowance: per app and per user over
  a rolling hour for user tokens, and per Page over 24 hours for Page and
  system user tokens (4,800 calls times the number of people who engaged with
  the Page). The client reads the usage headers. When they reach 100 percent,
  or when the API throttles a request, it waits as long as the API says, or
  five minutes if the API gives no time. A wait longer than `max_wait` raises
  `RateLimitError`.
- A Page's `posts()` and `feed()` return about 600 posts for each year of its
  history at most, and at most 100 per request. Set the client's `page_size`
  lower if the API answers that a request asks for too much data.
- Lists with tens of thousands of items, long comment threads above all, stop
  paging at a depth the API does not document. The query ends there and logs
  a warning, and its iterator has `ended` at a `"cap"` (see
  [](../guide/resuming.md#why-a-run-stopped)).
- `insights()` makes one request per Page or post and does not page. One
  request covers 90 days at most, and the API keeps two years. Meta says that
  Pages with fewer than 100 likes have no insights; such a Page can get zeros.
  Meta removes metrics often.
- Each release of socialreaper pins a Graph API version (`v27.0` here). Meta
  retires a version about two years after the next one appears and then
  answers with the oldest version still alive. The client logs a warning when
  that happens; pass `api_version=` to choose another.
- A Page the token may not read raises `ForbiddenError`, and a username or
  id that matches nothing raises `NotFoundError`. For other objects, such as
  posts and comments, the API words a missing object and a hidden one the
  same way ("does not exist, cannot be loaded due to missing permissions"),
  so both raise `NotFoundError`, or `ForbiddenError` where the API's code is the
  one for a permission. On a long chain, `query.skip_errors()`
  carries on past them.
- The API uses error code 100, meant for a bad parameter, for most refusals
  too. The client tells them apart by the message, so a refusal raises
  `ForbiddenError` and an unknown field `BadRequestError`.
- Errors are sorted by the API's own error code, which is on the exception as
  `code`. The subcode, where there is one, is in
  `error.response.json()["error"]["error_subcode"]`: with code 190, subcode
  463 is an expired token and 460 a changed password.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.facebook.Facebook
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Nodes
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Pages
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Posts
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Comments
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Photos
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Videos
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.facebook.Albums
   :members:
   :member-order: bysource
```
