# Stack Exchange

Collects public data from Stack Overflow and the other Stack Exchange sites
through version 2.3 of the Stack Exchange API: questions, answers, comments,
revisions, users with their posts, badges and tags, the tags of a site, search
and the list of sites.

Anything that needs a logged-in user (inboxes, private reputation history,
voting, posting) is not covered, and neither is the closed beta of version 3 of
the API.

## Credentials

None are needed. Without a key the API allows 300 requests a day for each IP
address and stops every query at its 25th page.

A key raises the allowance to 10,000 requests a day and lifts the page limit.
Register an application on Stack Apps and create a key for it, as Stack
Exchange's [API Authentication](https://stackapps.com/help/api-authentication)
page describes. It is free, and OAuth does not need to be enabled.

| Constructor argument | Environment variable |
| --- | --- |
| `key` (optional) | `SOCIALREAPER_STACKEXCHANGE_KEY` |

```python
from socialreaper import StackExchange

se = StackExchange(key="...", site="stackoverflow")
se = StackExchange.from_env(site="superuser")
se = StackExchange()  # no key
```

`site` is the site every call asks unless it says otherwise: an API name such
as `stackoverflow`, `superuser`, `math` or `meta.stackexchange`, or a domain
such as `askubuntu.com`. `se.sites()` lists them all.

The key is sent as the `key` query parameter. Stack Exchange has announced
that keys will move to an `Authorization` header, with no date set. In
December 2026 a key sent that way raised the quota but left the limit of 25
pages in place, so the query parameter is used until that changes. The client
logs a warning if a response shows that the key was ignored.

## Examples

The answers to the most upvoted Python questions:

```python
for answer in se.questions(tagged="python", sort="votes", limit=20).answers():
    print(answer["question_id"], answer["score"], answer["owner"]["display_name"])
```

One question with its answers and the comments on them:

```python
question = se.question(231767)
for comment in question.answers(sort="votes", limit=5).comments():
    print(comment["post_id"], comment["body"])
```

Everything asked about a tag in one month, saved to CSV:

```python
from socialreaper.tools import write_csv

questions = se.questions(
    tagged="pandas", sort="creation", order="asc", since="2026-11-01", until="2026-12-01"
)
write_csv(questions, "pandas-november.csv")
```

A search on another site, asynchronously:

```python
async for question in se.search("sourdough starter", site="cooking", accepted=True, limit=50):
    print(question["title"], question["link"])
```

What a user has posted:

```python
user = se.user(1)
print(user.one()["reputation"])
for answer in user.answers(sort="votes", limit=10):
    print(answer["score"], answer["question_id"])
```

## Methods

| Starting point | Returns |
| --- | --- |
| `questions(tagged=, sort=, order=, since=, until=, min=, max=)` | questions |
| `questions(ids)`, `question(id)` | questions |
| `featured()`, `unanswered()`, `no_answers()` | questions |
| `search(query, tagged=, nottagged=, title=, body=, user=, accepted=, answers=, closed=, views=)` | questions |
| `similar(title, tagged=, nottagged=, since=, until=)` | questions |
| `answers(sort=, ...)`, `answers(ids)`, `answer(id)` | answers |
| `users(inname=, sort=, ...)`, `users(ids)`, `user(id)` | users |
| `tags(inname=, sort=, ...)` | tags |
| `sites()` | sites |

| From | Edges |
| --- | --- |
| questions | `answers()`, `comments()`, `revisions()` |
| answers | `comments()`, `revisions()` |
| users | `questions()`, `answers()`, `comments()`, `badges()`, `tags()` |

Questions, answers and users are named by their ids or their addresses, such as
`se.question("https://stackoverflow.com/q/11227809")`. An id belongs to one
site, so an address on another site than the one asked raises
`ConfigurationError`. Give `site="math.stackexchange.com"` too for a question on that
site.

Every starting point except `sites()` takes `site=` to ask a site other than
the client's, and edges ask the site their parents came from. Times
(`since`, `until`, and `min` and `max` when `sort` is `activity`,
`creation` or `modified`) are a `datetime`, a `date`, an ISO 8601 string or
seconds since 1970. On a user's `tags()`, `since` and `until` go by when a question
or an answer was posted, and later edits do not count.

`since` is included and `until` is left out. Stack Exchange's
[documentation](https://api.stackoverflowteams.com/docs/min-max) says that both are
included, but on 22 December 2026 a question posted in the very second of `until`
was left out of the three lists that were tried: `questions()`, and a user's
`questions()` and `tags()`. Those `tags()` also showed that `since` is included. The
other lists were not tried. To include what was posted in the second of `until`,
give a time one second later.

`question(id)`, `answer(id)` and `user(id)`, and the lookups by `ids`, skip
their own request when only their edges are used. A lookup by `ids` with
`since`, `until`, `min` or `max` does not: its edges follow the items
that pass.

An edge without a `limit` fetches the children of up to 100 parents in one
request. The API returns them as a single list sorted across all the parents,
and each child names its parent (`question_id` on answers, `post_id` on
comments and revisions, `owner` or `user` on a user's items).
On such an edge `with_parent()` raises `ConfigurationError`. An edge with a
`limit` asks for each parent separately, because the limit is per parent, and
`with_parent()` works there.

Other methods of the API are reachable with `se.paginate(path)` and
`se.fetch(path)`, which add the client's `site` and `filter` where the path
takes them: `se.paginate("questions/1/linked")`, `se.paginate("posts/1;475")`,
`se.paginate("search/excerpts", params={"q": "oauth"})`, `se.fetch("info")`.
Parameters can also be written into the path, as in
`se.paginate("questions?tagged=python&sort=votes")`.

## Filters

The API decides which fields come back through a *filter*. Its own default
leaves out every body, including the text of comments, so this client asks for
the built-in `withbody` filter instead: the default fields plus `body` (HTML)
on questions, answers and comments.

Pass `filter="default"` to the client to drop the bodies from every answer, or
`params={"filter": "default"}` to any method for one call.

Fields that neither built-in filter has, such as `body_markdown`, vote counts,
`comment_count` or an answer's `link`, need a custom filter. Create it once
and keep its id:

```python
created = se.fetch(
    "filters/create",
    params={
        "base": "default",
        "include": "question.body;question.body_markdown;answer.body;answer.body_markdown;"
        "answer.link;comment.body;comment.body_markdown",
    },
)
se = StackExchange(key="...", filter=created["items"][0]["filter"])
```

The documentation calls filter ids permanent, and they can be kept in code.
All existing ids did stop working once, in February 2025, and were restored.
Check what a custom filter returns before relying on it: in December 2026,
adding certain question fields made the API leave `content_license` out of
questions.

Text other than bodies, such as titles and display names, comes HTML-encoded
(`&quot;` for a quotation mark) under the built-in filters. A filter created
with `"unsafe": "true"` returns it raw.

## Limits

- The daily allowance and what is left of it come back with every response.
  After a request they are in `se.quota_max` and `se.quota_remaining`; the
  second lags by a few requests. When the allowance is used up the client
  raises `QuotaExceededError`. It goes by the wait the API names: a wait of
  an hour or more means the allowance is used up, and a shorter one is sat
  out, even after a response that showed none left, because the allowance
  renews each day.
- The API cuts off an IP address that makes more than 30 requests a second.
  The client stays under 25.
- A response can carry a `backoff`: a number of seconds to leave that method
  alone. The client waits that long, plus a second, before it calls the same
  method again. A throttled request is retried after a wait.
- Lists have numbered pages, so a query that is resumed after something was
  deleted can miss an item or two. See [](../guide/resuming.md).
- Without a key, a query stops at page 25 with `ForbiddenError`.
- Responses are cached. The documentation asks not to repeat an identical
  request within a minute, since it would return the same data.
- Every error from the API arrives as HTTP 400. The exception's `code` is the
  API's own `error_id`, and its class follows from that.
- A question, answer or user that does not exist is left out of lookups by
  `ids` and raises `NotFoundError` for a single lookup. A lookup by `ids`
  asks for 100 of them in one request, or for the client's `page_size` if
  that is smaller.
- A deleted user's posts keep an `owner` with `user_type` set to
  `does_not_exist` and no `user_id`.

## Checked against the live API

On 17 December 2026 the module was run against the live API. That covers
questions by tag, search and id, answers and comments, users and what follows
from them, tags, sites, `similar()`, and resuming. On 22 December 2026 the ends of
a date range were tried on three lists, as [Methods](#methods) says.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.stackexchange.StackExchange
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.stackexchange.Questions
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.stackexchange.Answers
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.stackexchange.Comments
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.stackexchange.Users
   :members:
   :member-order: bysource
```
