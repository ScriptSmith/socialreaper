# GitHub

Collects public data from GitHub: users and organisations, repositories,
issues and pull requests with their comments, commits, releases, weekly star
counts, forks, contributors, public events, and search over repositories,
issues, users, commits and code. Discussions come from GitHub's GraphQL API.

The friendly methods cover what a collection usually needs. Everything else
in the REST API (review comments, reactions, timelines, gists and several
hundred more operations) is reachable by its operation id with `call`, and any
GraphQL query can be run and paged with `graphql`.

## Credentials

A token is optional. Without one GitHub allows 60 requests an hour per IP
address and refuses stargazer lists, code search and GraphQL, so
`stargazers()`, `search_code()`, `discussions()` and `graphql()` raise
`AuthenticationError` before sending anything.

A personal access token is free and needs no review: see GitHub's
[Managing your personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).
The module only reads public data, so the token needs no permissions or
scopes beyond the read access to public repositories that every token has.
Either kind works. GitHub deletes tokens that have not been used for a year.

| Constructor argument | Environment variable |
| --- | --- |
| `token` (optional) | `SOCIALREAPER_GITHUB_TOKEN` |

```python
from socialreaper import GitHub

github = GitHub(token="...")
github = GitHub.from_env()
github = GitHub()  # no token
```

Two more keywords: `api_version` picks the REST API version (the default is
`2026-03-10`; `None` sends none), and `base_url="https://HOSTNAME/api/v3"`
points the client at a GitHub Enterprise Server. With the address of a proxy as
`base_url`, GitHub's links to `https://api.github.com`, such as those to the
next page, are followed through the proxy.

## Examples

The comments on a repository's 50 most recently opened issues and pull requests:

```python
for comment in github.repo("cli/cli").issues(state="all", limit=50).comments():
    print(comment["user"]["login"], comment["created_at"], comment["body"][:80])
```

The comments on all issues and pull requests of a repository since a date, saved to
CSV. This takes one request per 100 comments, where the chain above takes at least
one per issue. Comments on lines of code in a pull request are in another list, which
`call("pulls/list-review-comments-for-repo")` gives, as in the last example here:

```python
from socialreaper.tools import write_csv

comments = github.repo("cli/cli").issue_comments(since="2026-11-01")
write_csv(comments, "cli-comments.csv")
```

The top contributors of the most starred repositories on a topic:

```python
repos = github.search_repos("topic:fediverse", sort="stars", limit=20)
for person in repos.contributors(limit=10).with_parent("repo"):
    print(person["repo"], person["login"], person["contributions"])
```

How many stars a repository was given each week, asynchronously:

```python
from datetime import UTC, datetime

async for week in github.repo("octocat/Hello-World").star_history(limit=52):
    print(datetime.fromtimestamp(week["week"], UTC).date(), week["total"])
```

A repository's discussions, and then a GraphQL query of your own for the
comments of one of them:

```python
for discussion in github.repo("community/community").discussions(limit=100):
    print(discussion["number"], discussion["title"], discussion["comments"]["totalCount"])

query = """
  query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
    repository(owner: $owner, name: $name) {
      discussion(number: $number) {
        comments(first: 100, after: $cursor) {
          nodes { author { login } createdAt body }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
  }
"""
variables = {"owner": "community", "name": "community", "number": 1}
comments = github.graphql(query, variables, path="repository.discussion.comments")
```

Any other REST operation, by the id it has in GitHub's documentation and
OpenAPI description:

```python
for operation in github.operations("review-comments"):
    print(operation.id, operation.path)

comments = github.call("pulls/list-review-comments-for-repo", owner="cli", repo="cli", limit=200)
```

## Methods

| Starting point | Returns |
| --- | --- |
| `user(login)`, `users(logins)`, `search_users(query, sort=, order=)` | users |
| `org(login)`, `orgs(logins)` | organisations |
| `repo("owner/name")`, `repos(names)`, `search_repos(query, sort=, order=)` | repositories |
| `search_issues(query, sort=, order=)` | issues and pull requests |
| `search_commits(query, sort=, order=)` | commits |
| `search_code(query)` (token) | files |
| `events()` | public events |
| `graphql(query, variables, path=)` (token) | whatever the query selects |

| From | Edges |
| --- | --- |
| users | `repos()`, `followers()`, `following()`, `starred()`, `orgs()`, `events()` |
| organisations | `repos()`, `members()` |
| repositories | `issues()`, `pulls()`, `issue_comments()`, `commits()`, `releases()`, `star_history()`, `stargazers()` (token, your own repositories), `forks()`, `contributors()`, `discussions()` (token) |
| issues and pull requests | `comments()` |

An account can also be given with an `@` in front or as the address of its
page, and a repository as its address:
`github.repo("https://github.com/cli/cli")`. The address of a tab such as `/issues`,
of one issue or of a file is refused. A client for a GitHub Enterprise Server, or
for a company's `NAME.ghe.com`, takes the addresses of that site and refuses those
of github.com.

`user()`, `org()` and `repo()` do not look their item up when only an edge is
used: `github.repo("cli/cli").releases()` is one request. `users()`, `orgs()` and
`repos()` do, one request for each, and leave out those that do not exist:
`github.repos(["cli/cli", "pallets/flask"]).releases()` is four requests.

`repos()`, `starred()`, `issues()`, `pulls()` and `issue_comments()` take
`sort` and `order`, as the searches do. For these lists the API's own name for
the second is `direction`.

Search queries use GitHub's own syntax, the same as the search box on
github.com: `"repo:cli/cli is:issue label:bug state:closed"`.

`graphql` pages through one connection: give its dotted `path`, declare
`$cursor: String` in the query, pass it as the connection's `after`, and
select `pageInfo { hasNextPage endCursor }`.

`call` and `operations` read GitHub's OpenAPI description. It is downloaded
once (about 15 MB) from
[github/rest-api-description](https://github.com/github/rest-api-description)
and kept as a small index for a week. Pass `spec=` to use another description,
such as the one for your Enterprise Server version.

## Limits

- Each kind of request has its own allowance: 5,000 requests an hour with a
  token and 60 without; 30 searches a minute with a token and 10 without; 10
  code searches a minute; 5,000 GraphQL points an hour, where a page of 100
  items costs one point. The client reads GitHub's rate-limit headers for each
  kind separately and waits when one runs out.
- A used-up hourly allowance can mean a wait of up to an hour. Waits longer
  than `max_wait` (15 minutes by default) raise `RateLimitError` with a
  checkpoint to resume from. Pass `max_wait=None` to wait however long it takes.
- GitHub also has undisclosed "secondary" limits against bursts. The client
  sends one request at a time and waits as long as GitHub asks when it meets
  one. Running several clients on one token at once makes them more likely.
  Any 403 or 429 with a `Retry-After` header counts as one, and so does a
  message about "abuse detection", the name these limits had until 2021. When
  GitHub does not say how long to wait, the client waits a minute.
- A search returns 1,000 results at most. If more match, the query ends there with a
  warning in the log that says how many, and its iterator has `ended` at a
  `"cap"` (see [](../guide/resuming.md#why-a-run-stopped)). To collect more, split
  the search, for example into ranges of dates such as
  `created:2026-01-01..2026-01-31`, which includes both days. Give each range as one term.
  GitHub joins two terms for the same date with OR, so
  `created:>=2026-01-01 created:<2026-02-01` matches every date.
- GitHub stops a search that takes too long, and gives the results that it had found by
  then, with `incomplete_results` set to `true`. They may be all there are or only a
  part. The query reads every page of them, logs one warning, and its iterator has
  `ended` at a `"cap"` too. A narrower search is less likely to run out of time.
- GitHub gives only the first 30,000 items of some lists. `issue_comments()` is one of
  them. It starts with the oldest comments, so the newest ones of a busy repository are
  missing. To get those, give a later `since` or `order="desc"`. The events of all issues
  of a repository end at 30,000 too, the repositories that a user has `starred()` at
  40,000, and `releases()` at the newest 10,000. The query ends there with a warning in
  the log, and its iterator has `ended` at a `"cap"`. A list with exactly that many items
  can look the same, so the warning says only that there may be more.
- Most lists have numbered pages, so a query that is resumed after something
  was deleted can miss an item or two. See [](../guide/resuming.md).
- Event feeds hold 300 events from the past 30 days and lag real time by up to
  a few hours.
- Some lists that only `paginate()` and `call()` read end early too, and there the query
  has no warning and counts as complete: 1,000 workflow runs if they are filtered, as by
  `branch`, 3,000 public gists, and 250 commits and 3,000 files of one pull request.
- Since July 2026 GitHub lists a repository's stargazers only to its admins
  and collaborators. For other repositories `stargazers()` raises
  `NotFoundError` and GraphQL's `stargazers` connection comes back empty.
  `star_history()` counts the stars any public repository was given each
  week and day, without names, and needs no token.
- GitHub links only the first 500 email addresses of a repository's authors to users.
  `contributors()` leaves out the authors with other addresses, so in a large repository
  it is not everyone. With `params={"anon": 1}` they are in the list too, as items with a
  `name` and an `email` and without a `login`.
- GitHub lists pull requests among issues. `issues(pull_requests=False)` drops
  them after fetching, since the API cannot leave them out.
- Items in lists are summaries: a user in a list of followers has no `name` or
  `followers` count. `since` on issues and comments compares the time of the
  last update, not of creation.
- A repository that is private looks the same as one that does not exist: both
  raise `NotFoundError`. A renamed repository is followed to its new name.
- A repository with no commits yet has none to list. GitHub answers HTTP 409
  for its commits, which `commits()`, `paginate()` and `call()` read as an empty
  list.
- A GraphQL page that comes back with errors and without the connection the
  query follows raises `ResponseError` with a checkpoint, instead of passing
  for the end of the list.
- A GraphQL answer with `"data": null` and errors that give no `type` means
  the query failed while it ran, as one that times out does, so it is tried
  again like a server error. One without `data` at all, such as a query that
  names an unknown field, raises `BadRequestError` at once.
- The default API version, `2026-03-10`, no longer returns some old fields,
  among them `merge_commit_sha` on pull requests and the singular `assignee`.

## Reference

```{eval-rst}
.. autoclass:: socialreaper.platforms.github.GitHub
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.github.Users
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.github.Orgs
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.github.Repos
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.github.Issues
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.github.Comments
   :members:
   :member-order: bysource

.. autoclass:: socialreaper.platforms.github.Discussions
   :members:
   :member-order: bysource
```
