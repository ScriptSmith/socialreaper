"""GitHub, through its REST and GraphQL APIs.

Public data needs no application or review. Without a token the REST API
allows 60 requests an hour per IP address and refuses stargazers, code search
and everything that goes through GraphQL (discussions). A personal access
token of either kind, with no extra permissions or scopes, lifts that to
5,000 requests an hour. Stargazer lists are shown only to a repository's
admins and collaborators.

::

    github = GitHub(token="...")
    for comment in github.repo("cli/cli").issues(state="all", limit=50).comments():
        print(comment["user"]["login"], comment["created_at"])
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Literal, TypeVar, Unpack
from urllib.parse import urlsplit

from ..auth import Auth, BearerAuth, NoAuth
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    ServerError,
)
from ..graphql import GraphQL, graphql_errors
from ..http import Request, Response
from ..query import (
    Common,
    Ending,
    Filtered,
    Fixed,
    Item,
    Limited,
    Node,
    Page,
    Paged,
    Query,
    Skippable,
)
from ..ratelimit import RateLimit
from ..util import (
    Order,
    When,
    address,
    compact,
    filled,
    filled_list,
    handle,
    link_header,
    named,
    refuse_empty,
    rfc3339,
    segment,
    segments,
    split_list,
    split_url,
)
from ._several import several

__all__ = ["GitHub"]

Many = str | Iterable[str] | None
RepoSort = Literal["full_name", "created", "updated", "pushed"]
IssueState = Literal["open", "closed", "all"]
IssueSearchSort = Literal[
    "comments",
    "reactions",
    "reactions-+1",
    "reactions--1",
    "reactions-smile",
    "reactions-thinking_face",
    "reactions-heart",
    "reactions-tada",
    "interactions",
    "created",
    "updated",
]

Q = TypeVar("Q", bound=Query[Any])

#: Most items GitHub returns in one page.
PAGE = 100
#: Search returns this many results for one query and no more.
SEARCH_CAP = 1000
#: Some lists with numbered pages end after one of these numbers of items.
LIST_CAPS = (30_000, 40_000)
#: Most weeks of star history in one page.
HISTORY_PAGE = 30

#: The addresses that are taken for each kind of thing. See :func:`~socialreaper.util.address`.
_ADDRESSES = {
    "account": ("/{login}", "/orgs/{login}/*"),
    "repository": ("/{owner}/{name}",),
}

# The path of a list of commits, alone or in a whole URL.
_COMMITS = re.compile(r"([^?#]*/)?(repos/[^/?#]+/[^/?#]+|repositories/\d+)/commits/?([?#]|$)")
_STAR = {"Accept": "application/vnd.github.star+json"}
# "Abuse detection" is what GitHub called secondary limits until 2021.
_SECONDARY = re.compile(r"secondary rate|abuse detection", re.IGNORECASE)
# What GitHub answers, with HTTP 422, to a request for a page past the cap of a list.
_PAST_LIST_CAP = re.compile(r"pagination is limited|only the first \d+ results", re.IGNORECASE)
_SPLIT = "split it, for example into date ranges such as 2026-01-01..2026-01-31,"
_GET_OTHERS = "to get others, give a later since or the opposite order if the list takes them"
# GraphQL error types and codes that mean a rate limit.
_RATE_LIMITED = frozenset({"RATE_LIMITED", "RATE_LIMIT", "graphql_rate_limit"})

_DISCUSSIONS = """\
query($owner: String!, $name: String!, $first: Int!, $cursor: String, $answered: Boolean) {
  repository(owner: $owner, name: $name) {
    discussions(first: $first, after: $cursor, answered: $answered,
                orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes {
        id
        number
        title
        url
        body
        createdAt
        updatedAt
        closed
        locked
        isAnswered
        upvoteCount
        author { login }
        category { name slug }
        comments { totalCount }
        reactions { totalCount }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


class _HostAuth(BearerAuth):
    """A token that is only sent to the API's own host.

    Pages, comments and checkpoints are followed by the URLs GitHub hands
    back, so the token must not go wherever a URL happens to point.
    """

    def __init__(self, token: str, host: str) -> None:
        super().__init__(token)
        self.host = host

    def needs(self, request: Request) -> bool:
        return urlsplit(request.url).netloc.lower() == self.host


class _Query(Query[Item]):
    _client: GitHub
    #: First segment of the paths under which these items' own lists live.
    _prefix: ClassVar[str] = ""

    def _path(self, item: Item, suffix: str) -> str | None:
        key = self._key(item)
        return f"{self._prefix}/{self._segments(key)}/{suffix}" if key else None

    def _segments(self, key: Any) -> str:
        """The key as it goes into a path."""
        return segment(key)

    def _edge(
        self,
        suffix: str,
        cls: type[Q],
        limit: int | None,
        params: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> Q:
        """The list at ``<prefix>/<key>/<suffix>`` for each item."""
        client = self._client

        def child(item: Item) -> Node[Item]:
            path = self._path(item, suffix)
            # Anonymous contributors are listed without an account to follow.
            return client._list(path, limit, params, headers) if path else Fixed([])

        return self._each(child, cls)


class Users(_Query):
    """GitHub accounts: people, bots and, in searches, organisations."""

    _prefix = "users"

    def _key(self, item: Item) -> Any:
        # Stargazers asked for with timestamps arrive as {"starred_at", "user"}.
        return item.get("login") or (item.get("user") or {}).get("login")

    def repos(
        self,
        *,
        limit: int | None = None,
        type: Literal["owner", "member", "all"] = "owner",
        sort: RepoSort = "full_name",
        order: Order | None = None,
        params: Mapping[str, Any] = {},
    ) -> Repos:
        """Each user's public repositories.

        :param limit: Most repositories per user.
        :param type: ``owner``, ``member`` or ``all``.
        :param sort: ``full_name``, ``created``, ``updated`` or ``pushed``.
        :param order: ``asc`` or ``desc``. GitHub's default is ``asc`` for
            ``full_name`` and ``desc`` for the rest.
        """
        options = compact({"type": type, "sort": sort, "direction": order})
        return self._edge("repos", Repos, limit, {**options, **params})

    def followers(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Users:
        """The accounts that follow each user.

        :param limit: Most followers per user.
        """
        return self._edge("followers", Users, limit, params)

    def following(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Users:
        """The accounts each user follows.

        :param limit: Most accounts per user.
        """
        return self._edge("following", Users, limit, params)

    def starred(
        self,
        *,
        limit: int | None = None,
        sort: Literal["created", "updated"] = "created",
        order: Order = "desc",
        timestamps: bool = False,
        params: Mapping[str, Any] = {},
    ) -> Repos:
        """The repositories each user has starred.

        :param limit: Most repositories per user.
        :param sort: ``created`` (when the star was given) or ``updated``
            (when the repository was last pushed to).
        :param order: ``asc`` or ``desc``.
        :param timestamps: Return ``{"starred_at": ..., "repo": {...}}``
            instead of the bare repository.
        """
        options = {"sort": sort, "direction": order, **params}
        return self._edge("starred", Repos, limit, options, _STAR if timestamps else None)

    def orgs(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Orgs:
        """The organisations each user is publicly a member of.

        :param limit: Most organisations per user.
        """
        return self._edge("orgs", Orgs, limit, params)

    def events(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Query[Item]:
        """Each user's recent public activity, newest first.

        GitHub keeps 30 days of events and returns 300 at most.

        :param limit: Most events per user.
        """
        return self._edge("events/public", Query, limit, params)


class Orgs(_Query):
    """Organisations."""

    _prefix = "orgs"

    def _key(self, item: Item) -> Any:
        return item.get("login")

    def repos(
        self,
        *,
        limit: int | None = None,
        type: Literal["all", "public", "private", "forks", "sources", "member"] = "all",
        sort: RepoSort = "created",
        order: Order | None = None,
        params: Mapping[str, Any] = {},
    ) -> Repos:
        """Each organisation's public repositories.

        :param limit: Most repositories per organisation.
        :param type: ``all``, ``public``, ``private``, ``forks``, ``sources`` or ``member``.
        :param sort: ``created``, ``updated``, ``pushed`` or ``full_name``.
        :param order: ``asc`` or ``desc``. GitHub's default is ``asc`` for
            ``full_name`` and ``desc`` for the rest.
        """
        options = compact({"type": type, "sort": sort, "direction": order})
        return self._edge("repos", Repos, limit, {**options, **params})

    def members(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Users:
        """The members of each organisation who show their membership publicly.

        :param limit: Most members per organisation.
        """
        return self._edge("public_members", Users, limit, params)


class Repos(_Query):
    """Repositories."""

    _prefix = "repos"

    def _key(self, item: Item) -> Any:
        # Starred repositories asked for with timestamps arrive as {"starred_at", "repo"}.
        return item.get("full_name") or (item.get("repo") or {}).get("full_name")

    def _segments(self, key: Any) -> str:
        # The owner and the name, each one segment.
        return segments(key)

    def issues(
        self,
        *,
        limit: int | None = None,
        state: IssueState = "open",
        labels: Many = None,
        creator: str | None = None,
        since: When = None,
        sort: Literal["created", "updated", "comments"] = "created",
        order: Order = "desc",
        pull_requests: bool = True,
        params: Mapping[str, Any] = {},
    ) -> Issues:
        """Each repository's issues.

        GitHub counts pull requests as issues and lists both here; the pull
        requests are the items with a ``pull_request`` key.

        :param limit: Most issues per repository.
        :param state: ``open``, ``closed`` or ``all``.
        :param labels: Only issues with this label, or with all of these.
        :param creator: Only issues opened by this user.
        :param since: Only issues updated at or after this time.
        :param sort: ``created``, ``updated`` or ``comments``.
        :param order: ``asc`` or ``desc``.
        :param pull_requests: Include pull requests, which the API counts as
            issues. It cannot leave them out, so even without this they are
            fetched, and then dropped.
        """
        refuse_empty(creator=creator)
        options = compact(
            {
                "state": state,
                "labels": ",".join(filled_list(labels)) or None,
                "creator": None if creator is None else self._client._login(creator),
                "since": rfc3339(since),
                "sort": sort,
                "direction": order,
            }
        )
        options.update(params)
        if pull_requests:
            return self._edge("issues", Issues, limit, options)
        client = self._client
        # Ask for more than ``limit`` a page, since some of each page is dropped.
        wanted = None if limit is None else 2 * limit
        options.setdefault("per_page", client._page_size(wanted, PAGE))

        def child(repo: Item) -> Node[Item]:
            path = self._path(repo, "issues")
            if not path:
                return Fixed([])
            issues = Filtered(client._list(path, None, options), _is_issue)
            return issues if limit is None else Limited(issues, limit)

        return self._each(child, Issues)

    def pulls(
        self,
        *,
        limit: int | None = None,
        state: IssueState = "open",
        head: str | None = None,
        base: str | None = None,
        sort: Literal["created", "updated", "popularity", "long-running"] = "created",
        order: Order | None = None,
        params: Mapping[str, Any] = {},
    ) -> Issues:
        """Each repository's pull requests.

        :param limit: Most pull requests per repository.
        :param state: ``open``, ``closed`` or ``all``.
        :param head: Only pull requests from this branch, as ``user:branch``.
        :param base: Only pull requests into this branch.
        :param sort: ``created``, ``updated``, ``popularity`` or ``long-running``.
        :param order: ``asc`` or ``desc``. GitHub's default is ``desc``
            when sorting by ``created`` and ``asc`` otherwise.
        """
        refuse_empty(head=head, base=base)
        options = compact(
            {"state": state, "head": head, "base": base, "sort": sort, "direction": order}
        )
        return self._edge("pulls", Issues, limit, {**options, **params})

    def issue_comments(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        sort: Literal["created", "updated"] = "created",
        order: Order | None = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """Every comment on each repository's issues and pull requests.

        One request returns 100 comments from across the repository, which
        makes this far cheaper than the comments of one issue after another
        when all of them are wanted. Each comment names its issue in
        ``issue_url``. Comments on lines of code in a pull request are in
        another list, the operation ``pulls/list-review-comments-for-repo``.

        GitHub gives the first 30,000 comments of the list and no more, which
        by default are the oldest. The query ends there with a warning. To get
        the newest comments of a repository that has more, give a later
        ``since``, or ``desc`` as the ``order``.

        :param limit: Most comments per repository.
        :param since: Only comments updated at or after this time.
        :param sort: ``created`` or ``updated``.
        :param order: ``asc`` or ``desc``.
        """
        options = compact({"since": rfc3339(since), "sort": sort, "direction": order})
        return self._edge("issues/comments", Comments, limit, {**options, **params})

    def commits(
        self,
        *,
        limit: int | None = None,
        sha: str | None = None,
        path: str | None = None,
        author: str | None = None,
        since: When = None,
        until: When = None,
        params: Mapping[str, Any] = {},
    ) -> Query[Item]:
        """Each repository's commits, newest first. An empty repository has none.

        :param limit: Most commits per repository.
        :param sha: Branch name or commit to start from, instead of the default branch.
        :param path: Only commits that touch this file or directory.
        :param author: Only commits by this GitHub login or email address.
        :param since: Only commits at or after this time.
        :param until: Only commits at or before this time.
        """
        refuse_empty(sha=sha, path=path, author=author)
        options = compact(
            {
                "sha": sha,
                "path": path,
                "author": None if author is None else self._client._login(author),
                "since": rfc3339(since),
                "until": rfc3339(until),
            }
        )
        return self._edge("commits", Query, limit, {**options, **params})

    def releases(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Query[Item]:
        """Each repository's releases, newest first.

        GitHub gives the first 10,000 and no more. The query ends there with a
        warning.

        :param limit: Most releases per repository.
        """
        return self._edge("releases", Query, limit, params)

    def stargazers(
        self, *, limit: int | None = None, timestamps: bool = False, params: Mapping[str, Any] = {}
    ) -> Users:
        """The users who starred each repository, oldest star first. Needs a token.

        Since July 2026 GitHub lists stargazers only to the repository's admins
        and collaborators. For any other repository this fails with
        :class:`~socialreaper.NotFoundError`. :meth:`star_history` counts stars
        without naming anyone and works for every public repository.

        :param limit: Most stargazers per repository.
        :param timestamps: Return ``{"starred_at": ..., "user": {...}}``
            instead of the bare user.
        """
        self._client._require_token("Listing stargazers")
        return self._edge("stargazers", Users, limit, params, _STAR if timestamps else None)

    def star_history(
        self, *, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Query[Item]:
        """The stars each repository was given, week by week, newest week first.

        Each item is ``{"week": ..., "total": ..., "days": [...]}``: the Unix
        time at which the week starts (a Sunday, UTC), the week's stars, and
        the stars of each of its seven days. No token is needed.

        :param limit: Most weeks per repository. GitHub serves 100 pages at
            most, which at the default page size of 30 is 3,000 weeks.
        """
        options = {"per_page": self._client._page_size(limit, HISTORY_PAGE), **params}
        return self._edge("stargazers/history", Query, limit, options)

    def forks(
        self,
        *,
        limit: int | None = None,
        sort: Literal["newest", "oldest", "stargazers", "watchers"] = "newest",
        params: Mapping[str, Any] = {},
    ) -> Repos:
        """The forks of each repository.

        :param limit: Most forks per repository.
        :param sort: ``newest``, ``oldest``, ``stargazers`` or ``watchers``.
        """
        return self._edge("forks", Repos, limit, {"sort": sort, **params})

    def contributors(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Users:
        """The users who have committed to each repository, most commits first.

        Each has a ``contributions`` count next to the usual user fields.

        GitHub links only the first 500 email addresses of a repository's
        authors to users, and the list leaves out the authors with other
        addresses. The API's parameter ``anon``, set to 1, adds those as items
        with a ``name``, an ``email`` and the ``type`` ``Anonymous``, and no
        ``login``.

        :param limit: Most contributors per repository.
        """
        return self._edge("contributors", Users, limit, params)

    def discussions(self, *, limit: int | None = None, answered: bool | None = None) -> Discussions:
        """Each repository's discussions, newest first. Needs a token.

        Discussions exist only in GitHub's GraphQL API, so the items have
        GraphQL's field names (``createdAt``, ``upvoteCount``) and there are no
        other parameters to give. For other fields, or for a discussion's
        comments, write the query yourself and use :meth:`GitHub.graphql`.

        :param limit: Most discussions per repository.
        :param answered: Only answered discussions (true) or only unanswered ones (false).
        """
        client = self._client
        client._require_token("Discussions")

        def child(repo: Item) -> Node[Item]:
            owner, _, name = str(self._key(repo) or "").partition("/")
            if not name:
                return Fixed([])
            variables = {
                "owner": owner,
                "name": name,
                "first": client._page_size(limit, PAGE),
                "answered": answered,
            }
            return GraphQL(
                client._graphql_url, _DISCUSSIONS, variables, "repository.discussions", limit
            )

        return self._each(child, Discussions)


class Issues(_Query):
    """Issues and pull requests."""

    _common = Common(
        id="id",
        url="html_url",
        author="user.login",
        created_at="created_at",
        title="title",
        text="body",
    )

    def comments(
        self, *, limit: int | None = None, since: When = None, params: Mapping[str, Any] = {}
    ) -> Comments:
        """The comments on each issue or pull request, oldest first.

        For a pull request these are the comments of its conversation, not
        the review comments on its diff. An issue that reports no comments
        costs no request.

        :param limit: Most comments per issue.
        :param since: Only comments updated at or after this time.
        """
        client = self._client
        options = {"since": rfc3339(since), **params}

        def child(issue: Item) -> Node[Item]:
            url = issue.get("comments_url")
            if not url or issue.get("comments") == 0:
                return Fixed([])
            return client._list(client._rebased(url), limit, options)

        return self._each(child, Comments)


class Comments(_Query):
    """Comments on issues and pull requests."""

    _common = Common(
        id="id", url="html_url", author="user.login", created_at="created_at", text="body"
    )


class Discussions(_Query):
    """Discussions, with the field names of the GraphQL API."""

    _common = Common(
        id="id",
        url="url",
        author="author.login",
        created_at="createdAt",
        title="title",
        text="body",
    )


def _is_issue(item: Item) -> bool:
    return "pull_request" not in item


def _wrapped(body: dict[str, Any]) -> list[Item] | None:
    """The list inside a ``{"total_count": ..., "<name>": [...]}`` response."""
    if "total_count" not in body:
        return None
    if isinstance(body.get("items"), list):
        return body["items"]
    lists = [value for value in body.values() if isinstance(value, list)]
    return lists[0] if len(lists) == 1 else None


def _places(request: Request) -> range:
    """The places in a list with numbered pages that a request asks for, counted from 0."""
    try:
        page = int(str(request.params.get("page", 1)))
        size = min(PAGE, int(str(request.params.get("per_page", 30))))
    except ValueError:
        return range(0)
    return range((page - 1) * size, page * size)


def _past_list_cap(error: ApiError) -> bool:
    return bool(_PAST_LIST_CAP.search(error.message))


def _details(response: Response) -> tuple[str, str | None]:
    """The message and the first error code in one of GitHub's error bodies."""
    body = response.json_or_none()
    if not isinstance(body, dict):
        return response._preview(), None
    message = str(body.get("message") or "")
    errors = body.get("errors")
    code: str | None = None
    extra: list[str] = []
    # A list of objects for a validation failure; elsewhere a plain string.
    if isinstance(errors, str):
        extra.append(errors)
    elif isinstance(errors, list):
        for error in errors:
            if not isinstance(error, dict):
                extra.append(str(error))
                continue
            if code is None and error.get("code"):
                code = str(error["code"])
            where = ".".join(str(error[key]) for key in ("resource", "field") if error.get(key))
            extra.append(str(error.get("message") or f"{where} {error.get('code') or ''}".strip()))
    detail = "; ".join(part for part in extra if part)
    if detail:
        message = f"{message}: {detail}" if message else detail
    return message, code


class GitHub(Client):
    """Client for the GitHub REST and GraphQL APIs.

    On the command line::

        socialreaper github repo python/cpython issues --limit 20

    :param token: A personal access token, or any other GitHub token. Without
        one the client reads public data at 60 requests an hour, and the
        methods that need a token raise :class:`~socialreaper.AuthenticationError`.
    :param api_version: The REST API version to ask for, sent as
        ``X-GitHub-Api-Version``. ``None`` sends no version and gets GitHub's default.
    :param options: See :class:`~socialreaper.ClientOptions`. For GitHub
        Enterprise Server pass ``base_url="https://HOSTNAME/api/v3"``.
    """

    name: ClassVar[str] = "github"
    title: ClassVar[str] = "GitHub"
    base_url: ClassVar[str] = "https://api.github.com"
    env: ClassVar[tuple[str, ...]] = ("token",)
    openapi_url: ClassVar[str | None] = (
        "https://raw.githubusercontent.com/github/rest-api-description/main"
        "/descriptions/api.github.com/api.github.com.2026-03-10.json"
    )

    def __init__(
        self,
        token: str | None = None,
        *,
        api_version: str | None = "2026-03-10",
        **options: Unpack[ClientOptions],
    ) -> None:
        host = split_url(options.get("base_url") or self.base_url, "base_url").netloc.lower()
        auth: Auth = _HostAuth(token, host) if token else NoAuth()
        super().__init__(auth, **options)
        self.api_version = api_version
        self._has_token = bool(token)

    @property
    def _graphql_url(self) -> str:
        base = self._base_url
        # Enterprise Server keeps REST at /api/v3 and GraphQL at /api/graphql.
        return (
            f"{base.removesuffix('/v3')}/graphql" if base.endswith("/api/v3") else f"{base}/graphql"
        )

    def _require_token(self, what: str) -> None:
        if not self._has_token:
            raise AuthenticationError(
                f"{what} needs a token: set SOCIALREAPER_GITHUB_TOKEN or give the client a token",
                platform=self.name,
            )

    # -- hooks ---------------------------------------------------------------

    def _prepare(self, request: Request) -> Request:
        request = super()._prepare(request)
        defaults = {"Accept": "application/vnd.github+json"}
        if self.api_version and not self._is_graphql(request):
            defaults["X-GitHub-Api-Version"] = self.api_version
        given = {name.lower() for name in request.headers}
        missing = {name: value for name, value in defaults.items() if name.lower() not in given}
        return request.with_headers(**missing) if missing else request

    def _paged(self, request: Request, limit: int | None) -> Node[Item]:
        node = super()._paged(request, limit)
        if _COMMITS.match(request.url):
            # GitHub answers the commits of a repository that has none with HTTP 409.
            return Ending(node, lambda error: error.status == 409)
        # GitHub links to a page that it then refuses after 10,000 releases, and in other lists
        # if the page size does not divide the cap.
        return Ending(node, _past_list_cap, f"a list ends before its next page; {_GET_OTHERS}")

    def _page(self, response: Response) -> Page[Item]:
        # A few lists answer 204 with no body when there is nothing in them.
        body = response.json() if response.content.strip() else []
        if isinstance(body, list):
            items: list[Item] = body
        elif isinstance(body, dict):
            wrapped = _wrapped(body)
            items = [body] if wrapped is None else wrapped
        else:
            items = []
        following = self._next(response)
        capped = self._capped(response.request, body)
        if following is None and isinstance(body, list):
            capped = self._list_capped(response.request, len(body))
        return Page(items, following, capped=capped, partial=self._partial(body))

    def _partial(self, body: Any) -> str:
        """What to say if a search ran out of time, or nothing."""
        # GitHub sets this on every search, and says that a search which ran out of time may
        # still have found everything.
        if not isinstance(body, dict) or body.get("incomplete_results") is not True:
            return ""
        return (
            f"a search ran out of time, so some of what matches may be missing; {_SPLIT} to get "
            "the rest"
        )

    def _capped(self, request: Request, body: Any) -> str:
        """What to say if a search ends with this page and more results match, or nothing."""
        found = body.get("total_count") if isinstance(body, dict) else None
        if not isinstance(found, int) or found <= SEARCH_CAP:
            return ""
        if not self._bucket(request).endswith("search") or _places(request).stop < SEARCH_CAP:
            return ""
        return (
            f"a search ends at its first {SEARCH_CAP:,} results, and {found:,} match; {_SPLIT} "
            "to get the rest"
        )

    def _list_capped(self, request: Request, count: int) -> str:
        """What to say if the last page of a list, with ``count`` items, ends at a cap, or nothing."""
        places = _places(request)
        # Lists that are paged with a cursor number their pages too, but do not end there.
        if places.stop not in LIST_CAPS or count < len(places) or "after" in request.params:
            return ""
        # A list with exactly as many items looks the same.
        return (
            f"a list ends at its first {places.stop:,} items, and there may be more; {_GET_OTHERS}"
        )

    def _next(self, response: Response) -> Request | None:
        # The next URL is followed as given: GitHub rewrites paths to their id
        # form and mixes page numbers with opaque cursors, so it cannot be built.
        url = link_header(response.headers.get("link")).get("next")
        if not url:
            return None
        sent_to = self._prepare(response.request).url
        if not sent_to.startswith(f"{GitHub.base_url}/"):
            url = self._rebased(url)
        following = Request.from_url(url).replace(headers=response.request.headers)
        # Asking past the search cap is a 422, not an empty page.
        if self._bucket(following).endswith("search") and _places(following).start >= SEARCH_CAP:
            return None
        return following

    def _rebased(self, url: str) -> str:
        """A URL that GitHub gave, at the client's base URL if it names api.github.com.

        A proxy passes GitHub's own URLs on as they are. Enterprise Server's
        name the server itself.
        """
        if not url.startswith(f"{GitHub.base_url}/"):
            return url
        return self._base_url + url.removeprefix(GitHub.base_url)

    def _is_graphql(self, request: Request) -> bool:
        return request.url == self._graphql_url or request.url.strip("/") == "graphql"

    def _bucket(self, request: Request) -> str:
        if self._is_graphql(request):
            return "graphql"
        path = request.url.removeprefix(self._base_url).lstrip("/")
        if path.startswith("search/code"):
            return "code_search"
        return "search" if path.startswith("search/") else "core"

    def _rate_limit(self, response: Response) -> RateLimit | None:
        headers = response.headers
        remaining = headers.get("x-ratelimit-remaining")
        # A limit of zero means "not without a token"; waiting would not help.
        if remaining is None or headers.get("x-ratelimit-limit") == "0":
            return None
        bucket = headers.get("x-ratelimit-resource") or self._bucket(response.request)
        try:
            return RateLimit(int(remaining), self._until(headers.get("x-ratelimit-reset")), bucket)
        except ValueError:
            return None

    def _reset_wait(self, response: Response) -> float | None:
        """Seconds until the exhausted limit of a response refills."""
        if response.headers.get("x-ratelimit-remaining") != "0":
            return None
        return self._until(response.headers.get("x-ratelimit-reset"))

    def _secondary_wait(self, response: Response) -> float:
        # GitHub's rule: Retry-After if sent, else the reset time if the
        # primary limit is also empty, else at least a minute.
        wait = self._retry_after(response)
        if wait is None:
            wait = self._reset_wait(response)
        return 60.0 if wait is None else wait

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return self._graphql_error(response) if self._is_graphql(response.request) else None
        message, code = _details(response)
        status = response.status
        sent = self._has_token and response.credentials_sent
        kept = f"the token goes only to {self._base_url}" if self._has_token else ""
        if status in (403, 429):
            # 403 covers three things: a secondary limit, the primary limit, and "not allowed".
            # GitHub says not to retry before a Retry-After, whatever the message.
            secondary = _SECONDARY.search(message) or response.headers.get("retry-after")
            spent = response.headers.get("x-ratelimit-remaining") == "0"
            if spent and not secondary and response.headers.get("x-ratelimit-limit") == "0":
                if sent:
                    return self._failure(
                        response,
                        AuthenticationError,
                        message=f"{message or 'Forbidden'} (the rate limit is zero: "
                        "GitHub allows the token given none of these requests)",
                    )
                return self._failure(
                    response,
                    AuthenticationError,
                    message="this request needs a token: "
                    + (kept or "set SOCIALREAPER_GITHUB_TOKEN or give the client a token"),
                )
            if secondary or spent or status == 429:
                return self._failure(
                    response,
                    RateLimitError,
                    message=message,
                    retry_after=self._secondary_wait(response),
                )
            return self._failure(response, ForbiddenError, message=message, code=code)
        if status == 401 and not sent:
            message = f"{message or 'Requires authentication'} ({kept or 'no token was given'})"
        if status == 404 and urlsplit(response.request.url).path.endswith("/stargazers"):
            message = (
                f"{message or 'Not Found'} (GitHub lists stargazers only to "
                "the repository's admins and collaborators)"
            )
        if status == 451:
            return self._failure(response, ForbiddenError, message=message, code=code)
        return self._failure(response, message=message, code=code)

    def _graphql_error(self, response: Response) -> ApiError | None:
        """GraphQL reports failures in the body of a 200 response."""
        errors = graphql_errors(response)
        if not errors:
            return None
        message = "; ".join(str(error["message"]) for error in errors if error.get("message"))
        types = [str(error["type"]) for error in errors if error.get("type")]
        # A used-up allowance comes back as RATE_LIMITED, or as RATE_LIMIT with the
        # code graphql_rate_limit. Any limit is waited out by GitHub's rule for
        # secondary limits, which also covers the primary one.
        kinds = types + [str(error["code"]) for error in errors if error.get("code")]
        limited = next((kind for kind in kinds if kind in _RATE_LIMITED), None)
        if limited or _SECONDARY.search(message):
            return self._failure(
                response,
                RateLimitError,
                message=message,
                code=limited,
                retry_after=self._secondary_wait(response),
            )
        if "NOT_FOUND" in types:
            return self._failure(response, NotFoundError, message=message, code="NOT_FOUND")
        for kind in ("FORBIDDEN", "INSUFFICIENT_SCOPES"):
            if kind in types:
                return self._failure(response, ForbiddenError, message=message, code=kind)
        body = response.json_or_none()
        if not isinstance(body, dict) or body.get("data") is not None:
            return None
        if "data" in body and not types:
            # By the GraphQL specification a null "data" means the query failed
            # while running, as one that times out does, and no type says why.
            return self._failure(response, ServerError, message=message)
        # Without "data" the query was turned down before it ran.
        return self._failure(
            response, BadRequestError, message=message, code=types[0] if types else None
        )

    # -- building blocks -----------------------------------------------------

    @property
    def _site(self) -> str:
        """The host of the website that belongs to the API."""
        host = urlsplit(self._base_url).hostname or ""
        if self._base_url.endswith("/api/v3"):
            return host
        # A company on GitHub's own servers has its pages at NAME.ghe.com and its API at api.NAME.
        return host.removeprefix("api.") if host.endswith(".ghe.com") else "github.com"

    def _login(self, value: Any) -> str:
        """The login name in ``name``, ``@name`` or the address of an account."""
        return handle(named(value, "account", _ADDRESSES, self._site))

    def _full_name(self, value: Any) -> str:
        """The ``owner/name`` of a repository, from that or from its address."""
        found = address(value, "repository", _ADDRESSES, self._site)
        if found:
            return f"{found['owner']}/{found['name'].removesuffix('.git')}"
        parts = str(filled(value)).strip("/").split("/")
        if len(parts) != 2 or not all(parts):
            raise ConfigurationError(
                f"{value!r} is not a repository name like 'owner/name', "
                f"nor an address like https://{self._site}/owner/name"
            )
        return "/".join(parts)

    def _list(
        self,
        path: str,
        limit: int | None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Node[Item]:
        """A node for a list endpoint, with the page size taken from ``limit``."""
        merged = {"per_page": self._page_size(limit, PAGE), **(params or {})}
        return self._paged(Request("GET", path, merged, headers or {}), limit)

    def _one(self, path: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object."""
        return Skippable(Paged(Request("GET", path, params), self._page))

    def _search(
        self, what: str, query: str, limit: int | None, params: Mapping[str, Any]
    ) -> Node[Item]:
        options = {"q": query, **params}
        # GitHub ignores ``order`` unless ``sort`` is given.
        if not options.get("sort"):
            options.pop("order", None)
        return self._list(f"search/{what}", limit, options)

    # -- starting points -----------------------------------------------------

    def user(self, login: str, /, *, params: Mapping[str, Any] = {}) -> Users:
        """One account by login name. Organisations are accounts too.

        Its edges, such as ``.repos()``, go straight to their own request
        without looking the user up first.

        :param login: The account's login name, with or without an ``@``, or
            the address of its page, ``https://github.com/<login>``.
        :raises NotFoundError: When iterated, if there is no such user.
        """
        login = self._login(login)
        node = self._one(f"users/{segment(login)}", params)
        return Users(self, node, known=Fixed([{"login": login}]))

    def users(self, logins: Many, /, *, params: Mapping[str, Any] = {}) -> Users:
        """Several accounts by login name, one request each. Unknown ones are left out.

        :param logins: Login names or addresses, as for :meth:`user`.
        """
        names = map(self._login, split_list(logins))
        return Users(self, several(names, lambda name: self._one(f"users/{segment(name)}", params)))

    def org(self, login: str, /, *, params: Mapping[str, Any] = {}) -> Orgs:
        """One organisation by login name.

        :param login: The organisation's login name, with or without an ``@``,
            or the address of its page, ``https://github.com/<login>``.
        :raises NotFoundError: When iterated, if there is no such organisation.
        """
        login = self._login(login)
        node = self._one(f"orgs/{segment(login)}", params)
        return Orgs(self, node, known=Fixed([{"login": login}]))

    def orgs(self, logins: Many, /, *, params: Mapping[str, Any] = {}) -> Orgs:
        """Several organisations by login name, one request each. Unknown ones are left out.

        :param logins: Login names or addresses, as for :meth:`org`.
        """
        names = map(self._login, split_list(logins))
        return Orgs(self, several(names, lambda name: self._one(f"orgs/{segment(name)}", params)))

    def repo(self, full_name: str, /, *, params: Mapping[str, Any] = {}) -> Repos:
        """One repository, by its full name or its address.

        :param full_name: The names of its owner and of the repository, such as
            ``python/cpython``, or its address, such as
            ``https://github.com/python/cpython``.
        :raises NotFoundError: When iterated, if the repository is missing or private.
        """
        full_name = self._full_name(full_name)
        node = self._one(f"repos/{segments(full_name)}", params)
        return Repos(self, node, known=Fixed([{"full_name": full_name}]))

    def repos(self, full_names: Many, /, *, params: Mapping[str, Any] = {}) -> Repos:
        """Several repositories, one request each. Missing and private ones are left out.

        :param full_names: Full names or addresses, as for :meth:`repo`.
        """
        names = map(self._full_name, split_list(full_names))
        return Repos(
            self, several(names, lambda name: self._one(f"repos/{segments(name)}", params))
        )

    def events(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Query[Item]:
        """Recent public activity across GitHub, newest first.

        The feed lags real time by anything from seconds to hours and holds
        300 events at most.

        :param limit: Most events to return.
        """
        return Query(self, self._list("events", limit, params))

    def search_repos(
        self,
        query: str,
        *,
        limit: int | None = None,
        sort: Literal["stars", "forks", "help-wanted-issues", "updated"] | None = None,
        order: Order = "desc",
        params: Mapping[str, Any] = {},
    ) -> Repos:
        """Repositories that match a search, best match first.

        Every search stops at 1,000 results. To get more, split the query,
        for example into ranges of dates such as
        ``created:2026-01-01..2026-01-31``, which includes both days. Give each
        range as one term. GitHub joins two ``created:`` terms with OR, so
        ``created:>=2026-01-01 created:<2026-02-01`` matches every date.

        :param query: Search terms and qualifiers, as on github.com:
            ``"scraper language:python stars:>100"``.
        :param limit: Most repositories to return.
        :param sort: ``stars``, ``forks``, ``help-wanted-issues`` or ``updated``
            instead of best match.
        :param order: ``desc`` or ``asc``, when ``sort`` is given.
        """
        options = {"sort": sort, "order": order, **params}
        return Repos(self, self._search("repositories", query, limit, options))

    def search_issues(
        self,
        query: str,
        *,
        limit: int | None = None,
        sort: IssueSearchSort | None = None,
        order: Order = "desc",
        params: Mapping[str, Any] = {},
    ) -> Issues:
        """Issues and pull requests that match a search, best match first.

        :param query: Search terms and qualifiers:
            ``"repo:cli/cli is:issue label:bug state:closed"``.
        :param limit: Most issues to return, up to the search cap of 1,000.
        :param sort: ``comments``, ``reactions``, ``interactions``, ``created``
            or ``updated`` instead of best match. ``reactions-+1``, ``reactions--1``,
            ``reactions-smile``, ``reactions-thinking_face``, ``reactions-heart``
            and ``reactions-tada`` count one kind of reaction.
        :param order: ``desc`` or ``asc``, when ``sort`` is given.
        """
        options = {"sort": sort, "order": order, **params}
        return Issues(self, self._search("issues", query, limit, options))

    def search_users(
        self,
        query: str,
        *,
        limit: int | None = None,
        sort: Literal["followers", "repositories", "joined"] | None = None,
        order: Order = "desc",
        params: Mapping[str, Any] = {},
    ) -> Users:
        """Users and organisations that match a search, best match first.

        :param query: Search terms and qualifiers: ``"location:Brisbane followers:>50"``.
        :param limit: Most accounts to return, up to the search cap of 1,000.
        :param sort: ``followers``, ``repositories`` or ``joined`` instead of best match.
        :param order: ``desc`` or ``asc``, when ``sort`` is given.
        """
        options = {"sort": sort, "order": order, **params}
        return Users(self, self._search("users", query, limit, options))

    def search_commits(
        self,
        query: str,
        *,
        limit: int | None = None,
        sort: Literal["author-date", "committer-date"] | None = None,
        order: Order = "desc",
        params: Mapping[str, Any] = {},
    ) -> Query[Item]:
        """Commits on default branches that match a search, best match first.

        :param query: Search terms and qualifiers: ``"repo:cli/cli fix author-date:>2026-01-01"``.
        :param limit: Most commits to return, up to the search cap of 1,000.
        :param sort: ``author-date`` or ``committer-date`` instead of best match.
        :param order: ``desc`` or ``asc``, when ``sort`` is given.
        """
        options = {"sort": sort, "order": order, **params}
        return Query(self, self._search("commits", query, limit, options))

    def search_code(
        self, query: str, *, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Query[Item]:
        """Files whose contents or path match a search. Needs a token.

        Only default branches and files under 384 KB are searched, and
        GitHub allows 10 code searches a minute.

        :param query: Search terms and qualifiers: ``"addClass repo:jquery/jquery"``.
            At least one search term is required.
        :param limit: Most files to return, up to the search cap of 1,000.
        """
        self._require_token("Code search")
        return Query(self, self._search("code", query, limit, params))

    def graphql(
        self,
        query: str,
        variables: Mapping[str, Any] | None = None,
        *,
        path: str | None = None,
        limit: int | None = None,
        edges: bool = False,
    ) -> Query[Item]:
        """Run a GraphQL query of your own. Needs a token.

        Without ``path`` the query is sent once and its ``data`` object is
        the only item. With ``path`` the connection found there is followed
        page by page and its nodes are the items. For that the query must
        declare ``$cursor: String``, pass it as the connection's ``after``,
        and select ``pageInfo { hasNextPage endCursor }``. A ``cursor`` in
        ``variables`` starts the connection after that cursor. This query goes
        with the path ``repository.discussions``::

            query($owner: String!, $name: String!, $cursor: String) {
              repository(owner: $owner, name: $name) {
                discussions(first: 100, after: $cursor) {
                  nodes { title url comments { totalCount } }
                  pageInfo { hasNextPage endCursor }
                }
              }
            }

        :param query: The query document.
        :param variables: Its variables.
        :param path: Dotted path from ``data`` to the connection to page through.
        :param limit: Most nodes to return.
        :param edges: Return the connection's edges whole instead of their
            nodes, for fields that live on the edge, such as ``starredAt``.
        """
        self._require_token("The GraphQL API")
        node = GraphQL(self._graphql_url, query, dict(variables or {}), path, limit, edges=edges)
        return Query(self, node)
