"""GitHub.

The first part replays recordings of the real API, made without a token
(``pytest tests/test_github.py --record -k anonymous`` makes them again). The
second part replays recordings made with the token in ``.env``. People who
are not GitHub's own accounts or the owners of the repositories the tests
read are replaced with stand-ins by ``ANONYMISE`` before a recording is
saved. The last part uses hand-written responses for errors, limits and
pagination quirks that cannot be recorded on demand.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlencode

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    Query,
    RateLimitError,
    ResponseError,
    ServerError,
)
from socialreaper.platforms.github import GitHub, Issues, Orgs, Repos, Users
from socialreaper.testing import MockTransport, instant, json_response

from .anonymiser import Anonymiser, Rule

DESCRIPTION = "github/rest-api-description"

#: GitHub's own accounts, and the owners of the repositories the tests read.
OFFICIAL = [
    "github",
    "githubnext",
    "octocat",
    "hubot",
    "web-flow",
    "ghost",
    "github-actions[bot]",
    "dependabot[bot]",
    "github-openapi-bot",
    "cli",
    "community",
    "jquery",
]

ANONYMISE = Anonymiser(
    # An account, in REST (people, bots, organisations) or GraphQL (``author { login }``).
    # Logins are swapped everywhere, so the URLs built from them still match on replay.
    Rule(
        lambda item: isinstance(item.get("login"), str),
        ids=["login", "display_login", "id", "node_id"],
        handles=["twitter_username"],
        names=["name"],
        text=["bio", "description"],
        urls=[
            "url",
            "html_url",
            "avatar_url",
            "avatarUrl",
            "followers_url",
            "following_url",
            "gists_url",
            "starred_url",
            "subscriptions_url",
            "organizations_url",
            "repos_url",
            "events_url",
            "received_events_url",
            "hooks_url",
            "issues_url",
            "members_url",
            "public_members_url",
        ],
        clear=["email", "company", "location", "blog", "gravatar_id", "notification_email"],
    ),
    # A contributor listed without an account (``contributors(anon=1)``).
    Rule(lambda item: item.get("type") == "Anonymous", handles=["email"], names=["name"]),
    Rule(
        lambda item: "full_name" in item and "owner" in item,
        owner="owner",
        ids=["id", "node_id", "full_name"],
        text=["description"],
        clear=["homepage"],
    ),
    Rule(
        lambda item: "sha" in item and isinstance(item.get("commit"), dict),
        owner="author",
        names=["commit.author.name", "commit.committer.name"],
        handles=["commit.author.email", "commit.committer.email"],
        text=["commit.message"],
        clear=["commit.verification.payload", "commit.verification.signature"],
    ),
    # The event's repository name is replaced where it stands, not swapped
    # everywhere: it may be a repository the test asked for by name.
    Rule(
        lambda item: "actor" in item and "payload" in item,
        owner="actor",
        ids=["id", "repo.id", "payload.repository_id", "payload.head", "payload.before"],
        names=["repo.name"],
        text=["payload.description"],
        urls=["repo.url"],
    ),
    # Issues and pull requests.
    Rule(
        lambda item: "number" in item and "title" in item and "user" in item,
        owner="user",
        ids=["id", "node_id"],
        text=["title", "body"],
    ),
    # Comments on issues, pull request diffs and commits.
    Rule(
        lambda item: "body" in item and "user" in item and "number" not in item,
        owner="user",
        ids=["id", "node_id", "pull_request_review_id"],
        text=["body"],
        urls=["html_url", "_links.html.href"],
    ),
    # GraphQL discussions, issues and pull requests.
    Rule(
        lambda item: "author" in item and "number" in item,
        owner="author",
        ids=["id"],
        text=["title", "body", "bodyText"],
        clear=["bodyHTML"],
    ),
    # GraphQL comments and replies. Releases have an author and a body too.
    Rule(
        lambda item: (
            "author" in item and ("body" in item or "bodyText" in item) and "tag_name" not in item
        ),
        owner="author",
        ids=["id"],
        text=["body", "bodyText"],
        urls=["url"],
        clear=["bodyHTML"],
    ),
    keep=OFFICIAL,
)

#: A cut-down OpenAPI description, so that ``call`` does not download the real one.
SPEC = {
    "openapi": "3.0.3",
    "info": {"title": "GitHub v3 REST API", "version": "1.1.4"},
    "servers": [{"url": "https://api.github.com"}],
    "paths": {
        "/repos/{owner}/{repo}/releases": {
            "get": {
                "operationId": "repos/list-releases",
                "summary": "List releases",
                "parameters": [
                    {"name": "owner", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "repo", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "per_page", "in": "query", "schema": {"type": "integer"}},
                    {"name": "page", "in": "query", "schema": {"type": "integer"}},
                ],
            }
        }
    },
}


@pytest.fixture
def anonymous(make_client) -> GitHub:
    """A client without a token, when replaying and when recording."""
    return make_client(GitHub, fixed={"token": None, "spec": SPEC}, anonymise=ANONYMISE)


@pytest.fixture
def github(make_client) -> GitHub:
    return make_client(GitHub, anonymise=ANONYMISE, token="test-token")


def recorded(client: GitHub) -> list[dict]:
    """The requests in the cassette a client is replaying or recording."""
    return [interaction["request"] for interaction in client._transport.cassette.interactions]


def paths(client: GitHub) -> list[str]:
    return [request["url"].removeprefix("https://api.github.com/") for request in recorded(client)]


# -- recorded without a token --------------------------------------------------


def test_anonymous_user(anonymous, first):
    user = first(anonymous.user("octocat"))
    assert user["login"] == "octocat"
    assert user["type"] == "User"
    assert {"id", "name", "followers", "public_repos", "created_at"} <= user.keys()


def test_anonymous_user_repos_follow_pages(anonymous, collect):
    repos = collect(
        anonymous.user("octocat").repos(sort="created", limit=3, params={"per_page": 2})
    )
    assert len(repos) == 3
    assert len({repo["id"] for repo in repos}) == 3
    assert all(repo["owner"]["login"] == "octocat" for repo in repos)
    assert {"full_name", "stargazers_count", "forks_count", "pushed_at"} <= repos[0].keys()
    # The user is not looked up first, and the second page is GitHub's own URL for it.
    requests = recorded(anonymous)
    assert [request["url"].rsplit("/", 1)[-1] for request in requests] == ["repos", "repos"]
    assert requests[0]["url"] == "https://api.github.com/users/octocat/repos"
    assert requests[1]["url"] != requests[0]["url"]
    assert requests[1]["params"]["page"] == "2"


def test_anonymous_user_followers_following_starred_and_events(anonymous, collect):
    user = anonymous.user("octocat")
    followers = collect(user.followers(limit=2))
    assert len(followers) == 2
    assert all({"login", "id", "type"} <= follower.keys() for follower in followers)
    following = collect(user.following(limit=2))
    assert len(following) == 2
    starred = collect(user.starred(limit=2, timestamps=True))
    assert 0 < len(starred) <= 2
    assert all({"starred_at", "repo"} == star.keys() for star in starred)
    events = collect(anonymous.user("github-openapi-bot").events(limit=2))
    assert len(events) <= 2
    assert all(
        {"type", "actor", "repo", "payload", "created_at"} <= event.keys() for event in events
    )


def test_anonymous_org_repos_and_members(anonymous, first, collect):
    org = first(anonymous.org("github"))
    assert org["login"] == "github"
    assert org["type"] == "Organization"
    repos = collect(anonymous.org("github").repos(limit=2))
    assert len(repos) == 2
    assert all(repo["owner"]["login"] == "github" for repo in repos)
    # Two steps: a public member of the organisation, then that member's organisations.
    orgs = collect(anonymous.org("github").members(limit=1).orgs())
    assert "github" in [org["login"] for org in orgs]


def test_anonymous_repo(anonymous, first):
    repo = first(anonymous.repo(DESCRIPTION))
    assert repo["full_name"] == DESCRIPTION
    assert repo["owner"]["login"] == "github"
    assert {"stargazers_count", "subscribers_count", "open_issues_count", "topics"} <= repo.keys()
    # The 2026-03-10 version of the API no longer returns this.
    assert "has_downloads" not in repo


def test_anonymous_repo_issues_without_pull_requests(anonymous, collect):
    # The six oldest items in cli/cli are four pull requests and two issues.
    query = anonymous.repo("cli/cli").issues(
        state="all",
        sort="created",
        order="asc",
        limit=2,
        pull_requests=False,
        params={"per_page": 6},
    )
    issues = collect(query)
    assert [issue["number"] for issue in issues] == [2, 4]
    assert all("pull_request" not in issue for issue in issues)
    assert {"title", "state", "user", "comments", "created_at", "comments_url"} <= issues[0].keys()
    assert len(recorded(anonymous)) == 1


def test_anonymous_issues_chain_to_their_comments(anonymous, collect):
    query = anonymous.repo("github/roadmap").issues(
        state="all", sort="comments", order="desc", limit=2
    )
    comments = collect(query.comments(limit=2).with_parent("issue"))
    assert 0 < len(comments) <= 4
    assert all(
        {"body", "user", "created_at", "issue_url"} <= comment.keys() for comment in comments
    )
    assert len({comment["issue"] for comment in comments}) <= 2
    assert paths(anonymous)[0] == "repos/github/roadmap/issues"
    assert all(path.endswith("/comments") for path in paths(anonymous)[1:])


def test_anonymous_repo_pulls_and_issue_comments(anonymous, collect):
    repo = anonymous.repo("cli/cli")
    pulls = collect(repo.pulls(state="closed", sort="created", order="asc", limit=1))
    assert len(pulls) == 1
    assert all(
        {"number", "head", "base", "merged_at", "comments_url"} <= pull.keys() for pull in pulls
    )
    comments = collect(repo.issue_comments(order="asc", limit=2))
    assert len(comments) == 2
    assert all("/repos/cli/cli/issues/" in comment["issue_url"] for comment in comments)


def test_anonymous_repo_commits(anonymous, collect):
    commits = collect(anonymous.repo("octocat/Hello-World").commits(limit=1))
    assert len(commits) == 1
    assert {"sha", "commit", "author", "parents"} <= commits[0].keys()
    assert {"message", "author", "committer", "comment_count"} <= commits[0]["commit"].keys()


def test_anonymous_repo_releases_forks_and_contributors(anonymous, collect):
    repo = anonymous.repo(DESCRIPTION)
    releases = collect(repo.releases(limit=2))
    assert len(releases) == 2
    assert all({"tag_name", "published_at", "assets"} <= release.keys() for release in releases)
    forks = collect(repo.forks(sort="oldest", limit=1))
    assert len(forks) == 1
    assert all(fork["fork"] for fork in forks)
    contributors = collect(repo.contributors(limit=2))
    assert len(contributors) == 2
    assert all({"login", "contributions"} <= contributor.keys() for contributor in contributors)


def test_anonymous_search(anonymous, collect):
    repos = collect(anonymous.search_repos("stars:>10000", sort="stars", limit=2))
    assert len(repos) == 2
    assert repos[0]["stargazers_count"] >= repos[1]["stargazers_count"] > 10000
    users = collect(anonymous.search_users("github type:org", limit=2))
    assert len(users) == 2
    assert all(user["type"] == "Organization" for user in users)
    issues = collect(
        anonymous.search_issues(
            "repo:cli/cli is:issue label:bug state:closed", sort="created", order="asc", limit=2
        )
    )
    assert len(issues) == 2
    assert all(issue["state"] == "closed" and "pull_request" not in issue for issue in issues)
    commits = collect(anonymous.search_commits("repo:octocat/Hello-World merge", limit=2))
    assert 0 < len(commits) <= 2
    assert commits[0]["repository"]["full_name"] == "octocat/Hello-World"
    # ``order`` is only sent along with ``sort``.
    orders = [request["params"].get("order") for request in recorded(anonymous)]
    assert orders == ["desc", None, "asc", None]


def test_anonymous_star_history(anonymous, collect):
    weeks = collect(
        anonymous.repo("octocat/Hello-World").star_history(limit=3, params={"per_page": 2})
    )
    assert len(weeks) == 3
    assert all({"week", "total", "days"} == week.keys() for week in weeks)
    assert all(len(week["days"]) == 7 and sum(week["days"]) == week["total"] for week in weeks)
    # Newest week first, each starting a week before the last.
    starts = [week["week"] for week in weeks]
    assert starts[0] - starts[1] == starts[1] - starts[2] == 7 * 86400
    assert paths(anonymous) == [
        "repos/octocat/Hello-World/stargazers/history",
        "repositories/1296269/stargazers/history",
    ]


def test_anonymous_events(anonymous, collect):
    events = collect(anonymous.events(limit=2))
    assert len(events) == 2
    assert all(
        {"id", "type", "actor", "repo", "payload", "created_at"} <= event.keys() for event in events
    )


def test_anonymous_missing_repo(anonymous, first):
    with pytest.raises(NotFoundError, match="Not Found") as caught:
        first(anonymous.repo("octocat/this-repo-does-not-exist-socialreaper"))
    assert caught.value.status == 404


def test_anonymous_resume_part_way_through(anonymous):
    query = anonymous.user("octocat").repos(sort="created", limit=3, params={"per_page": 2})
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(2)]
    rest = [repo["id"] for repo in query.resume(iterator.checkpoint)]
    assert len(rest) == 1
    assert len({*taken, *rest}) == 3
    # Resuming asked for the second page only.
    assert [request["params"].get("page") for request in recorded(anonymous)][-1] == "2"


def test_anonymous_generic_calls(anonymous, fetch, collect):
    limits = fetch(anonymous, "rate_limit")
    assert {"core", "search", "graphql"} <= limits["resources"].keys()
    tags = collect(anonymous.paginate(f"repos/{DESCRIPTION}/tags", params={"per_page": 2}, limit=2))
    assert len(tags) == 2
    assert all({"name", "commit"} <= tag.keys() for tag in tags)
    releases = collect(
        anonymous.call(
            "repos/list-releases", owner="github", repo="rest-api-description", per_page=1, limit=1
        )
    )
    assert len(releases) == 1
    assert "tag_name" in releases[0]


# -- recorded with a token -----------------------------------------------------


def test_stargazers_are_for_collaborators_only(github, collect):
    # Since July 2026 GitHub lists stargazers only to a repository's admins
    # and collaborators. Anyone else gets a 404, token or not.
    query = github.repo("octocat/Hello-World").stargazers(limit=2, timestamps=True)
    with pytest.raises(NotFoundError, match="admins and collaborators") as caught:
        collect(query)
    assert caught.value.status == 404
    assert (
        recorded(github)[0]["url"] == "https://api.github.com/repos/octocat/Hello-World/stargazers"
    )


def test_search_code(github, collect):
    files = collect(github.search_code("addClass repo:jquery/jquery", limit=2))
    assert 0 < len(files) <= 2
    assert all(file["repository"]["full_name"] == "jquery/jquery" for file in files)
    assert all({"name", "path", "sha", "html_url"} <= file.keys() for file in files)


def test_repo_discussions(github, collect):
    discussions = collect(github.repo("community/community").discussions(limit=2, answered=True))
    assert len(discussions) == 2
    assert all(discussion["isAnswered"] for discussion in discussions)
    assert all(
        {"number", "title", "url", "createdAt", "author", "comments"} <= discussion.keys()
        for discussion in discussions
    )
    (request,) = recorded(github)
    assert request["url"] == "https://api.github.com/graphql"
    assert request["json"]["variables"] == {
        "owner": "community",
        "name": "community",
        "first": 2,
        "answered": True,
        "cursor": None,
    }


RELEASES = """\
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    releases(first: 1, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { tagName publishedAt }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""
RATE_LIMIT = "query { rateLimit { limit cost remaining } }"
BAD_FIELD = 'query { repository(owner: "github", name: "rest-api-description") { starCount } }'


def test_graphql_follows_a_connection(github, collect, first):
    variables = {"owner": "github", "name": "rest-api-description"}
    releases = collect(github.graphql(RELEASES, variables, path="repository.releases", limit=2))
    assert len(releases) == 2
    assert all({"tagName", "publishedAt"} == release.keys() for release in releases)
    assert releases[0]["publishedAt"] > releases[1]["publishedAt"]
    # The second request carries the cursor that came with the first page.
    cursors = [request["json"]["variables"]["cursor"] for request in recorded(github)[:2]]
    assert cursors[0] is None
    assert isinstance(cursors[1], str)
    # Without a path the query is sent once and its data is the only item.
    data = first(github.graphql(RATE_LIMIT))
    assert {"limit", "cost", "remaining"} == data["rateLimit"].keys()


def test_graphql_errors(github, collect, first):
    missing = github.repo("octocat/this-repo-does-not-exist-socialreaper").discussions(limit=1)
    with pytest.raises(NotFoundError, match="Could not resolve to a Repository") as caught:
        collect(missing)
    assert caught.value.code == "NOT_FOUND"
    # A query that does not fit the schema comes back as a 200 with no data.
    with pytest.raises(BadRequestError, match="doesn't exist on type 'Repository'"):
        first(github.graphql(BAD_FIELD))


# -- hand-written responses ----------------------------------------------------

API = "https://api.github.com"

BAD_CREDENTIALS = {
    "message": "Bad credentials",
    "documentation_url": "https://docs.github.com/rest",
    "status": "401",
}
REQUIRES_AUTHENTICATION = {
    "message": "Requires authentication",
    "documentation_url": "https://docs.github.com/rest/activity/starring#list-stargazers",
    "status": "401",
}
NOT_FOUND = {
    "message": "Not Found",
    "documentation_url": "https://docs.github.com/rest/repos/repos#get-a-repository",
    "status": "404",
}
VALIDATION_FAILED = {
    "message": "Validation Failed",
    "errors": [{"resource": "Search", "field": "q", "code": "missing"}],
    "documentation_url": "https://docs.github.com/v3/search",
    "status": "422",
}
BAD_VERSION = {
    "message": "Bad Request",
    "errors": 'The version you specified in the "X-GitHub-API-Version" request header, '
    '"2021-01-01", is not a supported version. The following versions are currently '
    'supported: "2026-03-10" (most recent) and "2022-11-28".',
    "documentation_url": "https://docs.github.com/rest",
    "status": "400",
}
# What the API really sends when a window is used up; the address is a placeholder.
RATE_LIMIT_EXCEEDED = {
    "message": "API rate limit exceeded for 203.0.113.5. (But here's the good news: "
    "Authenticated requests get a higher rate limit. Check out the documentation for "
    "more details.)",
    "documentation_url": "https://docs.github.com/rest/overview/resources-in-the-rest-api#rate-limiting",
}
# The secondary limit could not be provoked safely, so this is the documented wording.
SECONDARY_LIMIT = {
    "message": "You have exceeded a secondary rate limit. Please wait a few minutes "
    "before you try again.",
    "documentation_url": "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api"
    "#about-secondary-rate-limits",
}
NOT_ACCESSIBLE = {
    "message": "Resource not accessible by personal access token",
    "documentation_url": "https://docs.github.com/rest/repos/repos#get-a-repository",
    "status": "403",
}
EMPTY_SEARCH = {"total_count": 0, "incomplete_results": False, "items": []}


def offline(*responses, token: str | None = "the-token", **options) -> tuple[GitHub, MockTransport]:
    transport = MockTransport(list(responses))
    client = GitHub(token, transport=transport, **options)
    instant(client)
    return client, transport


def sleeps(client: GitHub) -> list[float]:
    return client._sleep.__self__.sleeps


def limit_headers(client: GitHub, remaining: int, resets_in: int, resource: str = "core") -> dict:
    return {
        "x-ratelimit-limit": "5000",
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-used": str(5000 - remaining),
        "x-ratelimit-reset": str(int(client._clock()) + resets_in),
        "x-ratelimit-resource": resource,
    }


def test_requests_carry_the_token_the_media_type_and_the_api_version():
    client, transport = offline(json_response({"login": "octocat"}))
    assert client.user("octocat").collect() == [{"login": "octocat"}]
    (request,) = transport.requests
    assert request.url == f"{API}/users/octocat"
    assert request.headers["Authorization"] == "Bearer the-token"
    assert request.headers["Accept"] == "application/vnd.github+json"
    assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
    assert request.headers["User-Agent"].startswith("socialreaper/")


def test_without_a_token_nothing_is_sent_as_credentials():
    client, transport = offline(json_response({"login": "octocat"}), token=None)
    client.user("octocat").collect()
    assert "Authorization" not in transport.requests[0].headers


def test_the_api_version_can_be_changed_or_left_out():
    client, transport = offline(json_response([]), api_version="2022-11-28")
    client.events().collect()
    assert transport.requests[0].headers["X-GitHub-Api-Version"] == "2022-11-28"
    client, transport = offline(json_response([]), api_version=None)
    client.events().collect()
    assert "X-GitHub-Api-Version" not in transport.requests[0].headers


def test_the_token_is_not_sent_to_other_hosts():
    client, transport = offline(json_response({}), json_response({}))
    client.fetch("https://example.com/somewhere")
    client.fetch(f"{API}/zen")
    assert "Authorization" not in transport.requests[0].headers
    assert transport.requests[1].headers["Authorization"] == "Bearer the-token"


def test_methods_that_need_a_token_say_so_before_sending_anything():
    client, transport = offline(token=None)
    repo = client.repo("octocat/Hello-World")
    with pytest.raises(AuthenticationError, match="stargazers needs a token"):
        repo.stargazers()
    with pytest.raises(AuthenticationError, match="Discussions needs a token"):
        repo.discussions()
    with pytest.raises(AuthenticationError, match="Code search needs a token"):
        client.search_code("addClass")
    with pytest.raises(AuthenticationError, match="SOCIALREAPER_GITHUB_TOKEN"):
        client.graphql("query { viewer { login } }")
    assert transport.requests == []


def test_bad_credentials_are_not_retried():
    client, transport = offline(json_response(BAD_CREDENTIALS, 401))
    with pytest.raises(AuthenticationError, match="Bad credentials") as caught:
        client.user("octocat").collect()
    assert caught.value.status == 401
    assert "the-token" not in str(caught.value)
    # Repeated bad logins get the account locked out for a while.
    assert len(transport.requests) == 1


def test_an_endpoint_that_wants_a_token_and_gets_none():
    client, _ = offline(json_response(REQUIRES_AUTHENTICATION, 401), token=None)
    with pytest.raises(
        AuthenticationError, match=r"Requires authentication \(no token was given\)"
    ):
        client.fetch("repos/octocat/Hello-World/stargazers")


def test_a_missing_resource():
    client, _ = offline(json_response(NOT_FOUND, 404))
    with pytest.raises(NotFoundError, match="Not Found"):
        client.repo("octocat/nothing-here").collect()


def test_a_bad_parameter():
    client, _ = offline(json_response(VALIDATION_FAILED, 422))
    with pytest.raises(BadRequestError, match=r"Validation Failed: Search\.q missing") as caught:
        client.search_issues("").collect()
    assert caught.value.code == "missing"
    assert caught.value.status == 422


def test_errors_given_as_a_string():
    client, _ = offline(json_response(BAD_VERSION, 400), api_version="2021-01-01")
    with pytest.raises(BadRequestError, match="Bad Request: The version you specified"):
        client.events().collect()


def test_a_used_up_window_waits_until_it_resets():
    client, transport = offline()
    transport._queue.extend(
        [
            json_response(RATE_LIMIT_EXCEEDED, 403, limit_headers(client, 0, 30)),
            json_response([{"id": "1"}]),
        ]
    )
    assert client.events().collect() == [{"id": "1"}]
    assert sleeps(client) == [30.0]


def test_a_window_that_the_local_clock_puts_in_the_past_backs_off():
    client, transport = offline()
    spent = json_response(RATE_LIMIT_EXCEEDED, 403, limit_headers(client, 0, -30))
    transport._queue.extend([spent, spent, json_response([{"id": "1"}])])
    assert client.events().collect() == [{"id": "1"}]
    assert sleeps(client) == [1.0, 10.0]


def test_a_window_that_resets_too_far_off_raises_instead():
    client, transport = offline()
    transport._queue.append(json_response(RATE_LIMIT_EXCEEDED, 429, limit_headers(client, 0, 3000)))
    with pytest.raises(RateLimitError, match="API rate limit exceeded") as caught:
        client.events().collect()
    assert caught.value.retry_after == 3000.0
    assert sleeps(client) == []
    assert len(transport.requests) == 1


def test_a_secondary_limit_waits_as_long_as_retry_after_says():
    client, transport = offline()
    headers = {**limit_headers(client, 4990, 3000), "retry-after": "7"}
    transport._queue.extend([json_response(SECONDARY_LIMIT, 403, headers), json_response([])])
    assert client.events().collect() == []
    assert sleeps(client) == [7.0]


def test_a_secondary_limit_without_retry_after_waits_a_minute():
    client, transport = offline()
    transport._queue.extend(
        [json_response(SECONDARY_LIMIT, 429, limit_headers(client, 4990, 3000)), json_response([])]
    )
    assert client.events().collect() == []
    assert sleeps(client) == [60.0]


def test_a_limit_that_does_not_say_for_how_long_is_waited_out_for_a_minute():
    # GitHub's rule where there is neither a Retry-After nor a used-up window with a reset.
    refused = {"message": "Too many requests"}
    client, transport = offline()
    transport._queue.extend(
        [
            json_response(refused, 429, limit_headers(client, 4000, 3000)),
            json_response(refused, 429),
            json_response(refused, 403, {"x-ratelimit-remaining": "0"}),
            json_response([]),
        ]
    )
    assert client.events().collect() == []
    assert sleeps(client) == [60.0, 60.0, 60.0]


def test_the_older_wording_of_a_secondary_limit_is_waited_out():
    # What GitHub called these limits before 2021, and what older servers may still say.
    abuse = {
        "message": "You have triggered an abuse detection mechanism. Please wait a few "
        "minutes before you try again.",
        "documentation_url": "https://docs.github.com/rest/overview/resources-in-the-rest-api"
        "#abuse-rate-limits",
    }
    client, transport = offline()
    headers = {**limit_headers(client, 4990, 3000), "retry-after": "30"}
    transport._queue.extend(
        [
            json_response(abuse, 403, headers),
            json_response(abuse, 403, limit_headers(client, 4990, 3000)),
            json_response([]),
        ]
    )
    assert client.events().collect() == []
    assert sleeps(client) == [30.0, 60.0]


def test_a_refusal_that_says_when_to_try_again_is_a_rate_limit():
    # GitHub's rule: a 403 or 429 with Retry-After is not to be retried before then.
    client, transport = offline()
    transport._queue.extend(
        [json_response({"message": "Forbidden"}, 403, {"retry-after": "12"}), json_response([])]
    )
    assert client.events().collect() == []
    assert sleeps(client) == [12.0]


def test_forbidden_is_not_mistaken_for_a_rate_limit():
    client, transport = offline()
    transport._queue.append(json_response(NOT_ACCESSIBLE, 403, limit_headers(client, 4990, 3000)))
    with pytest.raises(ForbiddenError, match="Resource not accessible"):
        client.repo("octocat/private").collect()
    assert sleeps(client) == []
    assert len(transport.requests) == 1


def test_a_request_that_went_without_the_token_says_so():
    refusals = [
        json_response(REQUIRES_AUTHENTICATION, 401),
        json_response(
            RATE_LIMIT_EXCEEDED, 403, {"x-ratelimit-limit": "0", "x-ratelimit-remaining": "0"}
        ),
    ]
    client, transport = offline(*refusals, base_url="https://proxy.example.com")
    for _ in refusals:
        with pytest.raises(
            AuthenticationError, match=r"the token goes only to https://proxy\.example\.com"
        ):
            client.fetch(f"{API}/repos/octocat/Hello-World/stargazers")
        assert "Authorization" not in transport.requests[-1].headers


def test_a_limit_of_zero_means_a_token_is_needed():
    # GraphQL without a token answers like a used-up window whose size is zero.
    client, transport = offline(token=None)
    headers = {**limit_headers(client, 0, 3600, "graphql"), "x-ratelimit-limit": "0"}
    transport._queue.extend([json_response(RATE_LIMIT_EXCEEDED, 403, headers)] * 2)
    for _ in range(2):
        with pytest.raises(AuthenticationError, match="needs a token"):
            client.fetch("graphql", method="POST", json={"query": "query { viewer { login } }"})
    # It neither waits for the window nor holds later requests back.
    assert sleeps(client) == []
    assert len(transport.requests) == 2

    # With a token, a limit of zero is not for want of one.
    client, transport = offline()
    headers = {**limit_headers(client, 0, 3600, "graphql"), "x-ratelimit-limit": "0"}
    transport._queue.append(json_response(RATE_LIMIT_EXCEEDED, 403, headers))
    with pytest.raises(AuthenticationError) as caught:
        client.fetch("graphql", method="POST", json={"query": "query { viewer { login } }"})
    assert "needs a token" not in str(caught.value)
    assert "API rate limit exceeded" in str(caught.value)
    assert "none of these requests" in str(caught.value)
    assert sleeps(client) == []


def test_an_empty_window_holds_back_only_its_own_kind_of_request():
    client, transport = offline()
    transport._queue.extend(
        [
            json_response(EMPTY_SEARCH, headers=limit_headers(client, 0, 20, "search")),
            json_response({"login": "octocat"}, headers=limit_headers(client, 4000, 3000)),
            json_response(EMPTY_SEARCH, headers=limit_headers(client, 29, 60, "search")),
        ]
    )
    client.search_repos("anything").collect()
    client.user("octocat").collect()
    assert sleeps(client) == []
    client.search_users("anyone").collect()
    assert sleeps(client) == [20.0]


def test_pages_follow_the_link_header_as_given():
    # Real headers: the path is rewritten to its id form, the cursor is opaque,
    # there is no "last", and "first" can be a URI template.
    first_link = (
        f"<{API}/repositories/1296269/stargazers?per_page=2&after=Y3Vyc29yOnYyOpLP%3D&page=2>; "
        f'rel="next", <{API}/repositories/1296269/stargazers{{?per_page}}>; rel="first"'
    )
    client, transport = offline(
        json_response(
            [{"starred_at": "2011-01-27T19:30:43Z", "user": {"login": "a"}}] * 2,
            headers={"link": first_link},
        ),
        json_response([{"starred_at": "2011-01-28T10:00:00Z", "user": {"login": "b"}}]),
    )
    stars = client.repo("octocat/Hello-World").stargazers(timestamps=True).collect()
    assert len(stars) == 3
    following = transport.requests[1]
    assert following.url == f"{API}/repositories/1296269/stargazers"
    assert following.params == {"per_page": "2", "after": "Y3Vyc29yOnYyOpLP=", "page": "2"}
    # The media type asked for stays on every page.
    assert following.headers["Accept"] == "application/vnd.github.star+json"
    assert transport.requests[0].params == {"per_page": "100"}


PROXY = "https://proxy.example.com/github"


def test_links_to_githubs_own_address_go_through_a_proxy():
    # A proxy passes GitHub's answers on, and those name api.github.com.
    issue = {"id": 1, "comments": 2, "comments_url": f"{API}/repos/o/r/issues/1/comments"}
    link = f'<{API}/repositories/7/issues?per_page=100&page=2>; rel="next"'
    client, transport = offline(
        json_response([issue], headers={"link": link}),
        json_response([{"id": 10}]),
        json_response([]),
        base_url=PROXY,
    )
    assert client.repo("o/r").issues().comments().collect() == [{"id": 10}]
    assert [request.url for request in transport.requests] == [
        f"{PROXY}/repos/o/r/issues",
        f"{PROXY}/repos/o/r/issues/1/comments",
        f"{PROXY}/repositories/7/issues",
    ]
    assert {r.headers["Authorization"] for r in transport.requests} == {"Bearer the-token"}
    assert transport.requests[2].params == {"per_page": "100", "page": "2"}


def test_the_search_cap_holds_through_a_proxy():
    link = f'<{API}/search/repositories?q=a&per_page=100&page=11>; rel="next"'
    page = {"total_count": 5892, "items": [{"id": 1}]}
    client, transport = offline(json_response(page, headers={"link": link}), base_url=PROXY)
    assert client.search_repos("a", params={"page": 10}).collect() == [{"id": 1}]
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    ("base", "start"),
    [
        ("https://github.example.com/api/v3", "https://github.example.com/api/v3/orgs/x/repos"),
        # Asked for by its full address, GitHub itself is followed there.
        (PROXY, f"{API}/orgs/x/repos"),
    ],
)
def test_links_that_stay_on_the_server_that_gave_them_are_followed_as_given(base, start):
    following = start.replace("orgs/x", "organizations/1")
    link = {"link": f'<{following}?page=2>; rel="next"'}
    client, transport = offline(
        json_response([{"id": 1}], headers=link), json_response([{"id": 2}]), base_url=base
    )
    own = {"Authorization": "Bearer my-own"}
    assert len(client.paginate(start, headers=own).collect()) == 2
    assert transport.requests[1].url == following
    assert "Authorization" in transport.requests[1].headers


def test_a_link_to_another_host_does_not_get_the_callers_credentials():
    link = {"link": '<https://other.example.com/repos?page=2>; rel="next"'}
    client, transport = offline(
        json_response([{"id": 1}], headers=link), json_response([]), token=None
    )
    headers = {"Authorization": "Bearer my-own", "X-Api-Key": "k", "Accept": "a/b"}
    client.paginate("orgs/x/repos", headers=headers).collect()
    first, second = transport.requests
    assert first.headers["Authorization"] == "Bearer my-own"
    assert second.url == "https://other.example.com/repos"
    assert not {"Authorization", "X-Api-Key"} & second.headers.keys()
    assert second.headers["Accept"] == "a/b"


def test_a_malformed_link_is_an_error_after_the_items_of_its_page():
    client, _ = offline(json_response([{"id": 1}], headers={"link": '<https://[bad>; rel="next"'}))
    items = iter(client.paginate("orgs/x/repos"))
    assert next(items) == {"id": 1}
    with pytest.raises(ResponseError, match="the URL of the next page is malformed"):
        next(items)


def test_a_search_ends_with_a_warning_at_the_first_thousand_results(caplog):
    link = f'<{API}/search/repositories?q=stars%3A%3E1&per_page=100&page=11>; rel="next"'
    page = {"total_count": 5892, "incomplete_results": False}
    client, transport = offline(
        *[
            json_response(
                {**page, "items": [{"id": 100 * n + place} for place in range(100)]},
                headers={"link": link.replace("page=11", f"page={n}")},
            )
            for n in range(2, 12)
        ]
    )
    iterator = iter(client.search_repos("stars:>1"))
    assert len(list(iterator)) == 1000
    # An eleventh request would have been a 422.
    assert len(transport.requests) == 10
    assert iterator.ended == "cap"
    assert caplog.messages == [
        "github: a search ends at its first 1,000 results, and 5,892 match; split it, for example "
        "into date ranges such as 2026-01-01..2026-01-31, to get the rest "
        f"[GET {API}/search/repositories?q=stars%3A%3E1&per_page=100&page=10]"
    ]
    # Other lists have no such cap, even in a repository that is called "search".
    link = f'<{API}/repos/octocat/search/issues?per_page=100&page=11>; rel="next"'
    client, transport = offline(
        json_response([{"id": 1}], headers={"link": link}), json_response([])
    )
    client.paginate("repos/octocat/search/issues", params={"per_page": 100, "page": 10}).collect()
    assert transport.requests[1].params["page"] == "11"


@pytest.mark.parametrize(
    ("path", "params", "found", "ended"),
    [
        ("search/issues", {"per_page": 100, "page": 10}, 1001, "cap"),
        ("search/code", {"per_page": 100, "page": 10}, 1001, "cap"),
        # The last page of 30 starts at the 991st.
        ("search/users", {"page": 34}, 1001, "cap"),
        ("search/users", {"per_page": 30, "page": 34}, 1000, "complete"),
        # GitHub's count can be more than it lists before the cap, which says nothing certain.
        ("search/users", {"page": 33}, 1001, "complete"),
        # A page is never longer than 100, whatever is asked for.
        ("search/users", {"per_page": 1000}, 1001, "complete"),
        ("repos/o/r/actions/runs", {"per_page": 100, "page": 10}, 5000, "complete"),
    ],
)
def test_only_a_search_that_reaches_the_cap_has_a_warning(caplog, path, params, found, ended):
    # GitHub gives no link after the last page that it has.
    client, _ = offline(json_response({"total_count": found, "items": [{"id": 1}]}))
    iterator = iter(client.paginate(path, params=params))
    assert list(iterator) == [{"id": 1}]
    assert iterator.ended == ended
    assert len(caplog.messages) == (ended == "cap")


TIMED_OUT = (
    "github: a search ran out of time, so some of what matches may be missing; split it, for "
    "example into date ranges such as 2026-01-01..2026-01-31, to get the rest [GET {}]"
)


@pytest.mark.parametrize(
    ("search", "address"),
    [
        (lambda client: client.search_issues("a"), "search/issues?per_page=100&q=a"),
        (lambda client: client.search_code("a"), "search/code?per_page=100&q=a"),
        (lambda client: client.paginate("search/users?q=a"), "search/users?q=a"),
        (lambda client: client.call("search/topics", q="a"), f"{API}/search/topics?q=a"),
    ],
)
def test_a_search_that_ran_out_of_time_goes_on_with_one_warning(caplog, search, address):
    page = {"total_count": 5, "incomplete_results": True}
    link = f'<{API}/search/any?q=a&page={{}}>; rel="next"'
    operation = {
        "operationId": "search/topics",
        "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
    }
    client, transport = offline(
        json_response({**page, "items": [{"id": 1}]}, headers={"link": link.format(2)}),
        json_response({**page, "items": [{"id": 2}]}, headers={"link": link.format(3)}),
        json_response({**page, "incomplete_results": False, "items": [{"id": 3}]}),
        spec={"openapi": "3.0.3", "paths": {"/search/topics": {"get": operation}}},
    )
    iterator = iter(search(client))
    assert [item["id"] for item in iterator] == [1, 2, 3]
    assert len(transport.requests) == 3
    assert iterator.ended == "cap"
    assert caplog.messages == [TIMED_OUT.format(address)]


def test_a_search_that_ran_out_of_time_and_has_too_many_results_says_both(caplog):
    page = {"total_count": 5892, "incomplete_results": True, "items": [{"id": 1}]}
    client, _ = offline(json_response(page))
    iterator = iter(client.search_repos("a", params={"page": 10}))
    assert (len(list(iterator)), iterator.ended) == (1, "cap")
    timed_out, capped = caplog.messages
    assert timed_out == TIMED_OUT.format("search/repositories?per_page=100&q=a&page=10")
    assert "5,892 match" in capped


def test_a_search_that_asks_for_too_long_a_page_goes_on():
    link = f'<{API}/search/users?q=a&per_page=1000&page=2>; rel="next"'
    client, _ = offline(
        json_response({"total_count": 101, "items": [{"id": 1}]}, headers={"link": link}),
        json_response({"total_count": 101, "items": [{"id": 2}]}),
    )
    assert len(client.search_users("a", params={"per_page": 1000}).collect()) == 2


@pytest.fixture
def run(mode):
    """Read a query to its end, synchronously or asynchronously, for its items and its iterator."""

    async def through(iterator):
        return [item async for item in iterator]

    def run(query):
        iterator = iter(query) if mode == "sync" else aiter(query)
        return list(iterator) if mode == "sync" else asyncio.run(through(iterator)), iterator

    return run


PAST_LIST_CAP = {
    "message": "In order to keep the API fast for everyone, pagination is limited for this "
    "resource.",
    "documentation_url": "https://docs.github.com/v3/#pagination",
    "status": "422",
}
GET_OTHERS = "to get others, give a later since or the opposite order if the list takes them"


def numbered(total: int, cap: int = 10**9) -> GitHub:
    """A client for a list of ``total`` items, with numbered pages, that GitHub ends at ``cap``."""

    def answer(request):
        page = int(request.params.get("page", 1))
        size = min(100, int(request.params.get("per_page", 30)))
        if page * size > cap:
            return json_response(PAST_LIST_CAP, 422)
        items = [{"id": n} for n in range((page - 1) * size, min(page * size, total))]
        following = f"{request.url}?{urlencode({**request.params, 'page': page + 1})}"
        more = page * size < min(total, cap)
        return json_response(items, headers={"link": f'<{following}>; rel="next"'} if more else {})

    parameters = [{"name": name, "in": "path", "required": True} for name in ("owner", "repo")]
    parameters += [{"name": name, "in": "query"} for name in ("per_page", "page")]
    operation = {"operationId": "issues/list-comments-for-repo", "parameters": parameters}
    path = "/repos/{owner}/{repo}/issues/comments"
    spec = {"openapi": "3.0.3", "paths": {path: {"get": operation}}}
    client = GitHub(transport=MockTransport(answer), spec=spec)
    instant(client)
    return client


def comments(client: GitHub, limit: int | None = None, **params) -> Query:
    return client.repo("o/r").issue_comments(limit=limit, params=params)


@pytest.mark.parametrize(
    ("query", "cap", "count"),
    [
        (lambda client: comments(client, page=299), 30_000, 200),
        (lambda client: comments(client, page=599, per_page=50), 30_000, 100),
        # The cap goes before a limit that stops the query at the same item.
        (lambda client: comments(client, page=300, limit=100), 30_000, 100),
        # A page has 30 items if nothing else is asked for, and never more than 100.
        (lambda client: client.paginate("repos/o/r/issues/events?page=1000"), 30_000, 30),
        (
            lambda client: client.paginate("repos/o/r/issues/events?page=300&per_page=500"),
            30_000,
            100,
        ),
        (
            lambda client: client.call(
                "issues/list-comments-for-repo", owner="o", repo="r", page=300, per_page=100
            ),
            30_000,
            100,
        ),
        (lambda client: client.user("o").starred(params={"page": 400}), 40_000, 100),
    ],
)
def test_a_numbered_list_ends_with_a_warning_at_its_cap(caplog, run, query, cap, count):
    client = numbered(95_000, cap)
    items, iterator = run(query(client))
    assert [item["id"] for item in items] == list(range(cap - count, cap))
    assert iterator.ended == "cap"
    (message,) = caplog.messages
    assert message.startswith(
        f"github: a list ends at its first {cap:,} items, and there may be more; {GET_OTHERS} [GET "
    )


@pytest.mark.parametrize(
    ("total", "query", "count", "ended"),
    [
        (29_999, lambda client: comments(client, page=300), 99, "complete"),
        (29_900, lambda client: comments(client, page=299), 100, "complete"),
        # Most lists go on.
        (30_020, lambda client: comments(client, page=300), 120, "complete"),
        (40_020, lambda client: client.user("o").followers(params={"page": 400}), 120, "complete"),
        (95_000, lambda client: comments(client, page=300, limit=99), 99, "limit"),
        # A list that is paged with a cursor numbers its pages too.
        (
            30_000,
            lambda client: client.paginate("repos/o/r/issues?after=Y3&page=300&per_page=100"),
            100,
            "complete",
        ),
    ],
)
def test_other_ends_of_a_numbered_list_have_no_warning(caplog, run, total, query, count, ended):
    items, iterator = run(query(numbered(total)))
    assert (len(items), iterator.ended) == (count, ended)
    assert caplog.messages == []


def test_a_page_size_that_does_not_divide_the_cap_ends_there_too(caplog, run):
    # GitHub links to a page that it refuses.
    client = numbered(95_000, 30_000)
    items, iterator = run(comments(client, page=428, per_page=70))
    assert [item["id"] for item in items] == list(range(29_890, 29_960))
    assert [int(request.params["page"]) for request in client._transport.requests] == [428, 429]
    assert iterator.ended == "cap"
    assert caplog.messages == [
        f"github: a list ends before its next page; {GET_OTHERS}: {PAST_LIST_CAP['message']} "
        f"[GET {API}/repos/o/r/issues/comments?per_page=70&sort=created&page=429]"
    ]


def test_releases_past_the_first_ten_thousand_are_left_out_with_a_warning(caplog, run):
    refused = {"message": "Only the first 10000 results are available.", "status": "422"}
    link = f'<{API}/repositories/7/releases?per_page=100&page=101>; rel="next"'
    client, _ = offline(
        json_response([{"id": 1}], headers={"link": link}), json_response(refused, 422)
    )
    items, iterator = run(client.repo("o/r").releases(params={"page": 100}))
    assert (items, iterator.ended) == ([{"id": 1}], "cap")
    assert caplog.messages == [
        f"github: a list ends before its next page; {GET_OTHERS}: {refused['message']} "
        f"[GET {API}/repositories/7/releases?per_page=100&page=101]"
    ]
    # A search says it in other words, and a page past its end is an error.
    refused = {"message": "Only the first 1000 search results are available", "status": "422"}
    client, _ = offline(json_response(refused, 422))
    with pytest.raises(BadRequestError, match="Only the first 1000"):
        client.search_repos("a", params={"page": 11}).collect()


@pytest.mark.parametrize("size", [100, 70])
def test_a_run_that_continues_in_the_last_page_before_the_cap_has_the_warning(caplog, run, size):
    client = numbered(95_000, 30_000)
    query = comments(client, page=30_000 // size, per_page=size)
    some = iter(query)
    given = [next(some) for _ in range(30)]
    rest, iterator = run(query.resume(some.checkpoint))
    assert len({item["id"] for item in given + rest}) == len(given + rest) == size
    assert iterator.ended == "cap"
    assert len(caplog.messages) == 1


def test_any_list_shape_can_be_paginated():
    client, _ = offline(
        json_response({"total_count": 2, "workflow_runs": [{"id": 1}, {"id": 2}]}),
        json_response(status=204, text=""),
        json_response({"names": ["api", "openapi"]}),
    )
    assert client.paginate("repos/o/r/actions/runs").collect() == [{"id": 1}, {"id": 2}]
    # An empty repository's contributors come back as 204 with no body.
    assert client.repo("o/r").contributors().collect() == []
    # Anything else is one object, lists inside it and all.
    assert client.paginate("repos/o/r/topics").collect() == [{"names": ["api", "openapi"]}]


def test_dropping_pull_requests_asks_for_bigger_pages_and_keeps_the_limit():
    issue = {"number": 1, "comments": 0}
    pull = {"number": 2, "pull_request": {}}
    link = f'<{API}/repositories/1/issues?per_page=4&page=2>; rel="next"'
    client, transport = offline(
        json_response([pull, issue, pull, pull], headers={"link": link}),
        json_response([issue, issue, pull, issue], headers={"link": link.replace("=2>", "=3>")}),
    )
    issues = client.repo("o/r").issues(limit=2, pull_requests=False).collect()
    assert issues == [issue, issue]
    assert transport.requests[0].params["per_page"] == "4"
    assert len(transport.requests) == 2


def test_the_page_size_follows_the_client():
    client, transport = offline(*[json_response([]) for _ in range(5)], page_size=10)
    client.repo("o/r").commits().collect()
    client.repo("o/r").commits(limit=3).collect()
    client.repo("o/r").issues(limit=4, pull_requests=False).collect()
    client.repo("o/r").issues(pull_requests=False).collect()
    client.page_size = 50
    client.repo("o/r").star_history().collect()
    sizes = [request.params["per_page"] for request in transport.requests]
    assert sizes == ["10", "3", "8", "10", "30"]


def test_issues_without_comments_cost_no_request():
    quiet = {"number": 1, "comments": 0, "comments_url": f"{API}/repos/o/r/issues/1/comments"}
    busy = {"number": 2, "comments": 3, "comments_url": f"{API}/repos/o/r/issues/2/comments"}
    client, transport = offline(json_response([quiet, busy]), json_response([{"id": 9}]))
    comments = client.repo("o/r").issues().comments(limit=5, since="2026-01-01").collect()
    assert comments == [{"id": 9}]
    assert [request.url for request in transport.requests] == [
        f"{API}/repos/o/r/issues",
        f"{API}/repos/o/r/issues/2/comments",
    ]
    assert transport.requests[1].params == {"per_page": "5", "since": "2026-01-01T00:00:00Z"}


def test_friendly_parameters_and_overrides():
    client, transport = offline(json_response([]), json_response([]))
    client.repo("o/r").issues(labels=["bug", "windows"], since="2026-02-01", state="all").collect()
    assert transport.requests[0].params == {
        "per_page": "100",
        "state": "all",
        "labels": "bug,windows",
        "since": "2026-02-01T00:00:00Z",
        "sort": "created",
        "direction": "desc",
    }
    # Extra parameters go through as they are and win over the friendly ones.
    client.repo("o/r").issues(
        limit=5, sort="updated", params={"per_page": 50, "assignee": "none"}
    ).collect()
    assert transport.requests[1].params == {
        "per_page": "50",
        "state": "open",
        "sort": "updated",
        "direction": "desc",
        "assignee": "none",
    }


def test_events_of_a_user_and_releases_of_a_repository():
    event = {"id": "1", "type": "WatchEvent", "repo": {"name": "someone/something"}}
    release = {"id": 2, "tag_name": "v1.0.0", "assets": []}
    client, transport = offline(json_response([event]), json_response([release]))
    assert client.user("someone").events(limit=5).collect() == [event]
    assert client.repo("someone/something").releases(limit=1).collect() == [release]
    events, releases = transport.requests
    assert events.url == f"{API}/users/someone/events/public"
    assert events.params == {"per_page": "5"}
    assert releases.url == f"{API}/repos/someone/something/releases"
    assert releases.params == {"per_page": "1"}


def test_commits_are_searched_with_their_own_sorts():
    commit = {"sha": "abc123", "commit": {"message": "Fix a made-up bug"}}
    found = {"total_count": 1, "incomplete_results": False, "items": [commit]}
    client, transport = offline(json_response(found))
    query = client.search_commits("fix author:someone", limit=5, sort="author-date", order="asc")
    assert query.collect() == [commit]
    (request,) = transport.requests
    assert request.url == f"{API}/search/commits"
    assert request.params == {
        "q": "fix author:someone",
        "sort": "author-date",
        "order": "asc",
        "per_page": "5",
    }


def test_order_is_called_direction_by_the_api_except_in_searches():
    client, transport = offline(*[json_response([]) for _ in range(12)])
    user, repo = client.user("octocat"), client.repo("o/r")
    lists = (user.repos, user.starred, client.org("github").repos)
    for step in (*lists, repo.issues, repo.pulls, repo.issue_comments):
        step(order="asc").collect()
        step(params={"direction": "asc"}).collect()
    assert {request.params["direction"] for request in transport.requests} == {"asc"}
    assert all("order" not in request.params for request in transport.requests)


def test_account_names_are_escaped_and_accounts_without_one_are_skipped():
    client, transport = offline(json_response([]))
    client.user("dependabot[bot]").repos().collect()
    assert transport.requests[0].url == f"{API}/users/dependabot%5Bbot%5D/repos"
    # Contributors listed with anon=1 include people who have no account.
    anonymous = {"type": "Anonymous", "name": "Someone", "contributions": 2}
    client, transport = offline(json_response([anonymous]))
    assert client.repo("o/r").contributors(params={"anon": 1}).followers().collect() == []
    assert len(transport.requests) == 1


def test_names_stay_one_segment_of_the_path_on_their_edges_too():
    client, transport = offline(*[json_response({"login": "x"}) for _ in range(5)])
    typed = "../orgs/acme"
    client.user(typed).collect()
    client.user(typed).repos().collect()
    client.org(typed).collect()
    client.org(typed).members().collect()
    client.repo("o/r#x").forks().collect()
    paths = [request.url.removeprefix(f"{API}/") for request in transport.requests]
    assert paths == [
        "users/..%2Forgs%2Facme",
        "users/..%2Forgs%2Facme/repos",
        "orgs/..%2Forgs%2Facme",
        "orgs/..%2Forgs%2Facme/public_members",
        "repos/o/r%23x/forks",
    ]


def test_edges_of_timestamped_stars_use_the_item_inside():
    star = {"starred_at": "2011-01-27T19:30:43Z", "repo": {"full_name": "octocat/Spoon-Knife"}}
    client, transport = offline(json_response([star]), json_response([]))
    client.user("octocat").starred(timestamps=True).forks().collect()
    assert transport.requests[0].headers["Accept"] == "application/vnd.github.star+json"
    assert transport.requests[1].url == f"{API}/repos/octocat/Spoon-Knife/forks"
    assert transport.requests[1].headers["Accept"] == "application/vnd.github+json"


def test_an_empty_repository_has_no_commits():
    # Copied from GitHub's documentation and its own clients: the commits of a
    # repository with none are answered 409.
    empty = {
        "message": "Git Repository is empty.",
        "documentation_url": "https://docs.github.com/rest/commits/commits#list-commits",
        "status": "409",
    }
    repos = [{"full_name": "acme/full"}, {"full_name": "acme/empty"}, {"full_name": "acme/other"}]
    client, transport = offline(
        json_response(repos),
        json_response([{"sha": "1"}]),
        json_response(empty, 409),
        json_response([{"sha": "2"}]),
    )
    commits = client.org("acme").repos().commits().with_parent("repo").collect()
    assert commits == [{"sha": "1", "repo": "acme/full"}, {"sha": "2", "repo": "acme/other"}]
    assert transport.requests[2].url == f"{API}/repos/acme/empty/commits"
    client, transport = offline(json_response(empty, 409))
    assert client.repo("acme/empty").commits().raise_errors().collect() == []
    for path in (
        "repos/acme/empty/commits",
        "/repositories/123/commits/",
        f"{API}/repos/acme/empty/commits?per_page=10",
    ):
        client, _ = offline(json_response(empty, 409))
        assert client.paginate(path).collect() == []
    spec = {
        "openapi": "3.0.3",
        "paths": {
            "/repos/{owner}/{repo}/commits": {
                "get": {
                    "operationId": "repos/list-commits",
                    "parameters": [
                        {"name": name, "in": "path", "required": True} for name in ("owner", "repo")
                    ],
                }
            }
        },
    }
    client, transport = offline(json_response(empty, 409), spec=spec)
    assert client.call("repos/list-commits", owner="acme", repo="empty").collect() == []
    assert transport.requests[0].url == f"{API}/repos/acme/empty/commits"
    # HTTP 409 means something else anywhere else.
    for path in ("repos/acme/empty/pulls/1/commits", "repos/acme/commits", "repos/acme/empty/git"):
        client, _ = offline(json_response(empty, 409))
        with pytest.raises(BadRequestError, match="Git Repository is empty"):
            client.paginate(path).collect()
    # Other refusals still count.
    client, _ = offline(json_response(NOT_FOUND, 404))
    with pytest.raises(NotFoundError):
        client.repo("acme/gone").commits().collect()


def test_commits_stopped_by_their_limit_continue_when_the_limit_is_raised(tmp_path):
    # commits() follows a repository step, and a repository already finished
    # is not visited again, so the commits step runs here on its own.
    def answer(request):
        page = int(request.params.get("page", 1))
        size = int(request.params["per_page"])
        shas = [{"sha": str(n)} for n in range((page - 1) * size, page * size)]
        link = f'<{API}/repos/o/r/commits?per_page={size}&page={page + 1}>; rel="next"'
        return json_response(shas, headers={"link": link})

    transport = MockTransport(answer)
    client = GitHub("the-token", transport=transport)
    instant(client)
    progress = tmp_path / "commits.json"

    def run(limit: int) -> list[str]:
        node = client._list("repos/o/r/commits", limit, {"per_page": 2})
        return [commit["sha"] for commit in Query(client, node).resumable(progress)]

    assert run(2) == ["0", "1"]
    transport.requests.clear()
    assert run(4) == ["2", "3"]
    assert [request.params["page"] for request in transport.requests] == ["2"]
    transport.requests.clear()
    assert run(4) == []
    assert transport.requests == []


def test_a_repository_name_needs_its_owner():
    client, _ = offline()
    for name in ("Hello-World", "octocat/", "a/b/c"):
        with pytest.raises(ConfigurationError, match="owner/name"):
            client.repo(name)


# The NOT_FOUND and undefinedField bodies below are copied from real responses
# (see test_graphql_errors). The others are written from GitHub's documentation
# and from how its own client libraries read them.


def test_graphql_requests_go_to_the_graphql_endpoint_without_a_rest_version():
    client, transport = offline(json_response({"data": {"viewer": {"login": "octocat"}}}))
    assert client.graphql("query { viewer { login } }").collect() == [
        {"viewer": {"login": "octocat"}}
    ]
    (request,) = transport.requests
    assert (request.method, request.url) == ("POST", f"{API}/graphql")
    assert request.json == {"query": "query { viewer { login } }", "variables": {}}
    assert request.headers["Authorization"] == "Bearer the-token"
    assert "X-GitHub-Api-Version" not in request.headers


def test_a_graphql_rate_limit_arrives_as_200_and_is_waited_out():
    client, transport = offline()
    limited = {
        "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded for user ID 1."}]
    }
    transport._queue.extend(
        [
            json_response(limited, headers=limit_headers(client, 0, 40, "graphql")),
            json_response({"data": {"viewer": {"login": "octocat"}}}),
        ]
    )
    assert client.graphql("query { viewer { login } }").collect() == [
        {"viewer": {"login": "octocat"}}
    ]
    assert sleeps(client) == [40.0]


def test_the_other_shape_of_a_graphql_rate_limit_is_waited_out():
    # The shape other clients have met: a type of RATE_LIMIT and a code.
    client, transport = offline()
    limited = {
        "errors": [
            {
                "type": "RATE_LIMIT",
                "code": "graphql_rate_limit",
                "message": "API rate limit already exceeded for installation ID 1.",
            }
        ]
    }
    transport._queue.extend(
        [
            json_response(limited, headers=limit_headers(client, 0, 40, "graphql")),
            json_response({"data": {"viewer": {"login": "octocat"}}}),
        ]
    )
    assert client.graphql("query { viewer { login } }").collect() == [
        {"viewer": {"login": "octocat"}}
    ]
    assert sleeps(client) == [40.0]


def test_a_graphql_rate_limit_with_points_left_waits_a_minute():
    client, transport = offline()
    limited = {
        "errors": [
            {
                "type": "RATE_LIMITED",
                "message": "You have exceeded a secondary rate limit. Please wait a few minutes "
                "before you try again.",
            }
        ]
    }
    transport._queue.extend(
        [
            json_response(limited, headers=limit_headers(client, 4000, 3000, "graphql")),
            json_response({"data": {"viewer": {"login": "octocat"}}}),
        ]
    )
    assert client.graphql("query { viewer { login } }").collect() == [
        {"viewer": {"login": "octocat"}}
    ]
    assert sleeps(client) == [60.0]


def test_graphql_errors_are_classified_by_type():
    missing = {
        "data": {"repository": None},
        "errors": [
            {
                "type": "NOT_FOUND",
                "path": ["repository"],
                "locations": [{"line": 2, "column": 3}],
                "message": "Could not resolve to a Repository with the name 'octocat/nothing'.",
            }
        ],
    }
    forbidden = {
        "data": {"organization": None},
        "errors": [{"type": "FORBIDDEN", "message": "Resource protected by organization SAML."}],
    }
    rejected = {
        "errors": [
            {
                "path": ["query", "repository", "starCount"],
                "extensions": {
                    "code": "undefinedField",
                    "fieldName": "starCount",
                    "typeName": "Repository",
                },
                "locations": [{"line": 1, "column": 69}],
                "message": "Field 'starCount' doesn't exist on type 'Repository'",
            }
        ]
    }
    partial = {"data": {"viewer": {"login": "octocat"}}, "errors": [{"message": "Something minor"}]}
    client, transport = offline(
        *[json_response(body) for body in (missing, forbidden, rejected, partial)]
    )
    query = client.graphql("query { viewer { login } }")
    with pytest.raises(NotFoundError, match="Could not resolve to a Repository") as caught:
        query.collect()
    assert caught.value.code == "NOT_FOUND"
    with pytest.raises(ForbiddenError, match="SAML"):
        query.collect()
    with pytest.raises(BadRequestError, match="doesn't exist on type"):
        query.collect()
    # Errors next to data do not stop the query.
    assert query.collect() == [{"viewer": {"login": "octocat"}}]
    assert len(transport.requests) == 4


def test_a_graphql_query_that_failed_while_running_is_tried_again():
    # The GraphQL specification tells the two apart: an answer without "data"
    # was turned down before it ran, as an unknown field is, and "data": null
    # means it failed while running. The message is the one GitHub users report
    # for timeouts, which GitHub's documentation says come as a 502 or a 504.
    message = (
        "Something went wrong while executing your query. This may be the result of a "
        "timeout, or it could be a GitHub bug. Please include `0400:1A2B:3C4D5E:6F7A8B:"
        "69420000` when reporting this issue."
    )
    failed = {"data": None, "errors": [{"message": message}]}
    worked = {"data": {"viewer": {"login": "octocat"}}}
    for status in (200, 502):
        client, transport = offline(json_response(failed, status), json_response(worked))
        assert client.graphql("query { viewer { login } }").collect() == [worked["data"]]
        assert len(transport.requests) == 2
        assert len(sleeps(client)) == 1

    client, transport = offline(*[json_response(failed)] * 5)
    with pytest.raises(ServerError, match="Something went wrong") as caught:
        client.graphql("query { viewer { login } }").collect()
    assert caught.value.status == 200
    assert len(transport.requests) == 5

    # An error the client does not know, with a type, stays the query's own fault.
    refused = {"data": None, "errors": [{"type": "SOME_NEW_TYPE", "message": "Not like that."}]}
    client, transport = offline(json_response(refused))
    with pytest.raises(BadRequestError, match="Not like that") as caught:
        client.graphql("query { viewer { login } }").collect()
    assert caught.value.code == "SOME_NEW_TYPE"
    assert len(transport.requests) == 1


def test_a_connection_that_failed_part_way_is_an_error_not_the_end():
    first_page = {
        "data": {
            "repository": {
                "discussions": {
                    "nodes": [{"number": 1}, {"number": 2}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                }
            }
        }
    }
    failed = {
        "data": {"repository": {"discussions": None}},
        "errors": [
            {
                "path": ["repository", "discussions"],
                "message": "Something went wrong while executing your query.",
            }
        ],
    }
    client, transport = offline(json_response(first_page), json_response(failed))
    iterator = iter(client.repo("cli/cli").discussions())
    assert [next(iterator)["number"] for _ in range(2)] == [1, 2]
    with pytest.raises(ResponseError, match="Something went wrong") as caught:
        next(iterator)
    assert caught.value.status == 200
    # The checkpoint points at the page that failed, not at the end.
    assert caught.value.checkpoint == iterator.checkpoint
    assert iterator.checkpoint["child"]["inner"]["request"]["json"]["variables"]["cursor"] == "c1"
    assert len(transport.requests) == 2
    # A connection that is simply not there, with no error, is an empty one.
    absent = {"data": {"repository": {"discussions": None}}}
    client, _ = offline(json_response(absent))
    assert client.repo("cli/cli").discussions().collect() == []


def test_graphql_starts_from_a_cursor_given_in_the_variables():
    def page(numbers, cursor):
        connection = {
            "nodes": [{"number": n} for n in numbers],
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        }
        return json_response({"data": {"repository": {"discussions": connection}}})

    client, transport = offline(page([3, 4], "c2"), page([5], None))
    variables = {"owner": "cli", "name": "cli", "cursor": "abc"}
    query = client.graphql("query($cursor: String) ...", variables, path="repository.discussions")
    assert [discussion["number"] for discussion in query.collect()] == [3, 4, 5]
    cursors = [request.json["variables"]["cursor"] for request in transport.requests]
    assert cursors == ["abc", "c2"]


def test_a_missing_repository_has_no_discussions_to_page_through():
    body = {
        "data": {"repository": None},
        "errors": [{"type": "NOT_FOUND", "path": ["repository"], "message": "Could not resolve."}],
    }
    client, _ = offline(json_response(body))
    with pytest.raises(NotFoundError):
        client.repo("octocat/nothing").discussions().collect()
    # Skipping such errors moves on to the next repository instead.
    client, _ = offline(json_response(body))
    assert client.repo("octocat/nothing").discussions().skip_errors().collect() == []


def test_enterprise_server_has_its_own_addresses():
    base = "https://github.example.com/api/v3"
    client, transport = offline(
        json_response({"login": "someone"}),
        json_response({"data": {"viewer": {"login": "someone"}}}),
        json_response([]),
        base_url=base,
        spec=SPEC,
    )
    client.user("someone").collect()
    client.graphql("query { viewer { login } }").collect()
    # The description names api.github.com; calls go to this server all the same.
    client.call("repos/list-releases", owner="o", repo="r").collect()
    assert [request.url for request in transport.requests] == [
        f"{base}/users/someone",
        "https://github.example.com/api/graphql",
        f"{base}/repos/o/r/releases",
    ]
    assert all(
        request.headers["Authorization"] == "Bearer the-token" for request in transport.requests
    )


def test_query_types():
    client = GitHub("token")
    assert isinstance(client.user("a"), Users)
    assert isinstance(client.user("a").followers(), Users)
    assert isinstance(client.user("a").following(), Users)
    assert isinstance(client.user("a").repos(), Repos)
    assert isinstance(client.user("a").starred(), Repos)
    assert isinstance(client.user("a").orgs(), Orgs)
    assert isinstance(client.org("a"), Orgs)
    assert isinstance(client.org("a").members(), Users)
    assert isinstance(client.org("a").repos(), Repos)
    assert isinstance(client.repo("a/b"), Repos)
    assert isinstance(client.repo("a/b").forks(), Repos)
    assert isinstance(client.repo("a/b").stargazers(), Users)
    assert isinstance(client.repo("a/b").contributors(), Users)
    assert isinstance(client.repo("a/b").issues(), Issues)
    assert isinstance(client.repo("a/b").pulls(), Issues)
    assert isinstance(client.repo("a/b").issues().comments(), Query)
    assert isinstance(client.search_repos("a"), Repos)
    assert isinstance(client.search_users("a"), Users)
    assert isinstance(client.search_issues("a"), Issues)
