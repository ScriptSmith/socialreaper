"""Threads, through Meta's Threads API.

Needs a Meta app with the "Access the Threads API" use case (free; see
https://developers.facebook.com/documentation/development/create-an-app) and a
user access token from its OAuth flow. Without App Review, which is how a personal app runs, that token reads
its owner's own data: profile, posts, replies, mentions, insights and the
replies under those posts. Of other people's content it reads the profiles
and posts of four Meta accounts (``meta``, ``threads``, ``instagram`` and
``facebook``), and keyword search covers the owner's posts only. Everyone
else's public posts and profiles need an app that has passed App Review for
the permission concerned.

A token lasts 60 days and is not renewed automatically; see
:meth:`Threads.refresh_token`.

::

    threads = Threads(access_token="...")
    for reply in threads.me().posts(limit=20).conversation():
        print(reply.get("username"), reply.get("text"))
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Literal, Unpack
from urllib.parse import urlsplit

from ..auth import BearerAuth, _retire_secret
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ResponseError,
    ServerError,
    _CredentialsError,
)
from ..http import Request, Response
from ..query import (
    Common,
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
    compact,
    filled,
    handle,
    listify,
    named,
    split_list,
    split_url,
)
from ._graph import graph_time, without_tokens
from ._several import several

__all__ = ["Threads"]

Fields = str | Iterable[str] | None

#: The hosts of Threads itself.
SITES = ("threads.com", "threads.net")
#: The addresses that are taken for each kind of thing. See :func:`~socialreaper.util.address`.
_ADDRESSES = {"profile": ("/@{username}",)}
#: Most items the API returns in one page.
PAGE = 100

_SHARED_FIELDS = (
    "id",
    "media_product_type",
    "media_type",
    "media_url",
    "permalink",
    "username",
    "text",
    "timestamp",
    "shortcode",
    "thumbnail_url",
    "children",
    "is_quote_post",
    "quoted_post",
    "reposted_post",
    "gif_url",
    "topic_tag",
    "has_replies",
)
#: Fields asked for by default on lists of posts. The API returns only ``id`` unasked.
POST_FIELDS = (*_SHARED_FIELDS, "alt_text", "link_attachment_url")
#: Default fields for one post by id and for search results, which can be replies.
POST_OR_REPLY_FIELDS = (*POST_FIELDS, "is_reply", "root_post", "replied_to")
#: Default fields for the token owner's own replies.
OWN_REPLY_FIELDS = (
    *_SHARED_FIELDS,
    "is_reply",
    "root_post",
    "replied_to",
    "is_reply_owned_by_me",
)
#: Default fields for the replies under a post.
REPLY_FIELDS = (*OWN_REPLY_FIELDS, "hide_status")
#: Default fields for the token owner's profile.
USER_FIELDS = (
    "id",
    "username",
    "name",
    "threads_profile_picture_url",
    "threads_biography",
    "is_verified",
)
#: Default metrics for a post's insights.
POST_METRICS = ("views", "likes", "replies", "reposts", "quotes", "shares")
#: Default metrics for the token owner's insights.
USER_METRICS = ("views", "likes", "replies", "reposts", "quotes", "clicks", "followers_count")

# Meta's Graph API error codes. The HTTP status says little: nearly every
# failure is a 400, and a rejected token is a 401 or a 400 depending on how it
# was sent.
_AUTH_CODES = frozenset({102, 190})
_FORBIDDEN_CODES = frozenset({3, 10, 368})
# The replies to one post. The API refuses them with a 200 and no body.
_POST_REPLIES = re.compile(r"(^|/)\d+/replies$")
_THROTTLE_CODES = frozenset({4, 17, 32, 341, 613})
_TEMPORARY_CODES = frozenset({1, 2})

#: Endpoints with a daily allowance of their own, per user and across apps.
_QUOTA_PATHS = frozenset({"keyword_search", "profile_lookup", "profile_posts"})

_HOSTS = frozenset({"graph.threads.com", "graph.threads.net"})

#: A path that already names its version, as ``fetch("v1.0/me")`` may.
_VERSIONED = re.compile(r"/?v\d+(\.\d+)?/")


class _TokenAuth(BearerAuth):
    """The user's token, sent to the Threads API only."""

    def __init__(self, token: str, hosts: frozenset[str]) -> None:
        super().__init__(token)
        self.hosts = hosts
        # Tokens no longer in use, oldest first.
        self._replaced: dict[str, None] = {}

    def needs(self, request: Request) -> bool:
        # oEmbed is public, and works when the token has expired.
        parts = urlsplit(request.url)
        return parts.netloc.lower() in self.hosts and not parts.path.endswith("/oembed")

    def apply(self, request: Request) -> Request:
        if urlsplit(request.url).path.endswith("/refresh_access_token"):
            # Documented with the token as a parameter, not as a header.
            return request.with_params(access_token=self.value)
        return super().apply(request)

    def renew(self, token: str) -> None:
        """Use a new token in place of the current one."""
        if token != self.value:
            _retire_secret(self._replaced, self.value)
        self.value = token

    def secrets(self) -> tuple[str, ...]:
        return (self.value, *(value for value in self._replaced if value != self.value))


class _Query(Query[Item]):
    _client: Threads


class Users(_Query):
    """Threads users. The API serves one: the user the token belongs to."""

    def posts(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """The user's posts, newest first. Their replies are under :meth:`replies`.

        :param limit: Most posts to return.
        :param since: Only posts made at or after this date or time. Threads
            opened on 2023-07-05 and the API rejects anything earlier.
        :param until: Only posts made before this time.
        :param fields: Fields to ask for instead of :data:`POST_FIELDS`.
        """
        return self._posts("threads", limit, since, until, fields, POST_FIELDS, params)

    def replies(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """The replies the user has written, newest first.

        Needs the ``threads_read_replies`` permission.

        :param limit: Most replies to return.
        :param since: Only replies made at or after this date or time. Threads
            opened on 2023-07-05 and the API rejects anything earlier.
        :param until: Only replies made before this time.
        :param fields: Fields to ask for instead of :data:`OWN_REPLY_FIELDS`.
        """
        return self._posts("replies", limit, since, until, fields, OWN_REPLY_FIELDS, params)

    def mentions(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Public posts that mention the user.

        Needs the ``threads_manage_mentions`` permission. Until the app has
        passed App Review for it, only mentions made by the app's own testers
        are returned.

        :param limit: Most posts to return.
        :param since: Only posts made at or after this date or time. Threads
            opened on 2023-07-05 and the API rejects anything earlier.
        :param until: Only posts made before this time.
        :param fields: Fields to ask for instead of :data:`POST_FIELDS`.
        """
        return self._posts("mentions", limit, since, until, fields, POST_FIELDS, params)

    def insights(
        self,
        *,
        metrics: Fields = None,
        since: When = None,
        until: When = None,
        breakdown: Literal["country", "city", "age", "gender"] | None = None,
        params: Mapping[str, Any] = {},
    ) -> Query[Item]:
        """The user's account metrics, one item per metric.

        Needs the ``threads_manage_insights`` permission. The shape of an
        item depends on the metric: ``values`` holds a daily series,
        ``total_value`` one number and ``link_total_values`` clicks per link.
        ``clicks`` has none of them if nobody clicked a link.

        :param metrics: Metrics to ask for instead of :data:`USER_METRICS`.
            ``follower_demographics`` has to be asked for on its own, with a
            ``breakdown``, and needs 100 followers.
        :param since: Start of the period. Without it the API covers
            yesterday and today. Dates before 2024-04-13 are rejected.
        :param until: End of the period.
        :param breakdown: For ``follower_demographics``: ``country``,
            ``city``, ``age`` or ``gender``.
        """
        client = self._client
        options = compact(
            {
                "metric": _fields(metrics, USER_METRICS),
                "since": graph_time(since),
                "until": graph_time(until),
                "breakdown": breakdown,
            }
        )
        return self._each(
            lambda user: Paged(
                Request("GET", f"{self._key(user)}/threads_insights", {**options, **params}),
                client._page,
            ),
            Query,
        )

    def _posts(
        self,
        edge: str,
        limit: int | None,
        since: When,
        until: When,
        fields: Fields,
        default: tuple[str, ...],
        params: Mapping[str, Any],
    ) -> Posts:
        client = self._client
        options = {"since": graph_time(since), "until": graph_time(until), **params}
        return self._each(
            lambda user: client._list(f"{self._key(user)}/{edge}", limit, fields, default, options),
            Posts,
        )


class Posts(_Query):
    """Posts and replies. The API calls both media objects."""

    _common = Common(
        id="id", url="permalink", author="username", created_at="timestamp", text="text"
    )

    def replies(
        self,
        *,
        limit: int | None = None,
        order: Order = "desc",
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """The direct replies to each post.

        Needs the ``threads_read_replies`` permission. Replies to replies are
        one level further down: chain ``.replies()`` again, or get every
        level at once with :meth:`conversation`. A post that the API says has
        no replies costs no request.

        :param limit: Most replies per post.
        :param order: ``desc`` (newest first, as the API does by default) or ``asc``
            (oldest first).
        :param fields: Fields to ask for instead of :data:`REPLY_FIELDS`.
        """
        return self._under("replies", limit, order, fields, params)

    def conversation(
        self,
        *,
        limit: int | None = None,
        order: Order = "desc",
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Every reply under each post, at any depth, as one flat list.

        Meant for top-level posts. ``replied_to`` on each reply names its
        parent and ``root_post`` the post at the top. For a post whose replies
        the token may not read the API gives an empty list, where
        :meth:`replies` raises :class:`~socialreaper.ForbiddenError`.

        :param limit: Most replies per post.
        :param order: ``desc`` (newest first, as the API does by default) or
            ``asc`` (oldest first).
        :param fields: Fields to ask for instead of :data:`REPLY_FIELDS`.
        """
        return self._under("conversation", limit, order, fields, params)

    def insights(self, *, metrics: Fields = None, params: Mapping[str, Any] = {}) -> Query[Item]:
        """Each post's metrics, one item per metric. Only for the token owner's posts.

        Needs the ``threads_manage_insights`` permission. A repost has none.

        :param metrics: Metrics to ask for instead of :data:`POST_METRICS`.
        """
        client = self._client
        options = {"metric": _fields(metrics, POST_METRICS), **params}
        return self._each(
            lambda post: Paged(
                Request("GET", f"{self._key(post)}/insights", options), client._page
            ),
            Query,
        )

    def _under(
        self,
        edge: str,
        limit: int | None,
        order: str,
        fields: Fields,
        params: Mapping[str, Any],
    ) -> Posts:
        if order not in ("asc", "desc"):
            raise ConfigurationError('order must be "asc" or "desc"')
        client = self._client
        options = {"reverse": order == "desc", **params}

        def child(post: Item) -> Node[Item]:
            if post.get("has_replies") is False:
                return Fixed([])
            return client._list(f"{self._key(post)}/{edge}", limit, fields, REPLY_FIELDS, options)

        return self._each(child, Posts)


class Profiles(_Query):
    """Public profiles, as profile lookup returns them. They have no ``id``."""

    def _key(self, item: Item) -> Any:
        return item.get("username")

    def posts(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Each profile's public posts, newest first.

        :param limit: Most posts per profile.
        :param since: Only posts made at or after this date or time. Threads
            opened on 2023-07-05 and the API rejects anything earlier.
        :param until: Only posts made before this time.
        :param fields: Fields to ask for instead of :data:`POST_FIELDS`.
        """
        client = self._client
        options = {"since": graph_time(since), "until": graph_time(until), **params}
        return self._each(
            lambda profile: client._list(
                "profile_posts",
                limit,
                fields,
                POST_FIELDS,
                {"username": self._key(profile), **options},
            ),
            Posts,
        )


def _fields(value: Fields, default: tuple[str, ...]) -> str:
    return ",".join(listify(value) or default)


def _username(value: Any) -> str:
    """The username in ``name``, ``@name`` or the address of a profile."""
    return handle(named(value, "profile", _ADDRESSES, *SITES))


def _regain(response: Response) -> float | None:
    """Seconds until calls are accepted again, when a usage header says.

    Meta's ``X-Business-Use-Case-Usage`` header is JSON: lists of usage
    records keyed by an id, each with ``estimated_time_to_regain_access`` in
    minutes, which is zero unless the caller is being throttled.
    """
    try:
        usage = json.loads(response.headers.get("x-business-use-case-usage") or "")
    except ValueError:
        return None
    minutes = 0.0
    for records in usage.values() if isinstance(usage, dict) else ():
        for record in records if isinstance(records, list) else ():
            value = record.get("estimated_time_to_regain_access") if isinstance(record, dict) else 0
            if isinstance(value, (int, float)):
                minutes = max(minutes, float(value))
    return minutes * 60 or None


class Threads(Client):
    """Client for the Threads API.

    On the command line::

        socialreaper threads me posts --limit 20

    :param access_token: A Threads user access token. A long-lived one lasts 60
        days, and ``refresh_token()`` in Python extends it.
    :param api_version: API version, which goes in the path after the host.
    :param options: See :class:`~socialreaper.ClientOptions`. ``base_url`` is
        the address without the version; Meta serves the same API at
        ``https://graph.threads.net``.
    """

    name: ClassVar[str] = "threads"
    title: ClassVar[str] = "Threads"
    base_url: ClassVar[str] = "https://graph.threads.com"
    env: ClassVar[tuple[str, ...]] = ("access_token",)
    _page_size_param: ClassVar[str | None] = "limit"

    def __init__(
        self,
        access_token: str,
        *,
        api_version: str = "v1.0",
        **options: Unpack[ClientOptions],
    ) -> None:
        if not access_token:
            raise _CredentialsError("Threads needs an access_token")
        host = split_url(options.get("base_url") or self.base_url, "base_url").netloc.lower()
        self._token = _TokenAuth(access_token, _HOSTS | {host})
        super().__init__(self._token, **options)
        self.api_version = api_version.strip("/")

    # -- generic calls -------------------------------------------------------

    def fetch(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        method: str = "GET",
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Call any endpoint once and return its parsed JSON.

        Paging links in the answer come without the access token, which the
        API can put in them. See :meth:`Client.fetch <socialreaper.Client.fetch>`
        for the parameters.
        """
        body = super().fetch(url, params=params, method=method, json=json, headers=headers)
        return without_tokens(body)

    async def afetch(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        method: str = "GET",
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Asynchronous :meth:`fetch`."""
        body = await super().afetch(url, params=params, method=method, json=json, headers=headers)
        return without_tokens(body)

    # -- hooks ---------------------------------------------------------------

    def _credential_hosts(self) -> set[str]:
        return set(self._token.hosts)

    def _prepare(self, request: Request) -> Request:
        versioned = request.url.startswith(("http://", "https://")) or _VERSIONED.match(request.url)
        if self.api_version and not versioned:
            request = request.replace(url=f"{self.api_version}/{request.url.lstrip('/')}")
        return super()._prepare(request)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if not isinstance(body, dict):
            return Page(without_tokens(body) if isinstance(body, list) else [])
        # Trending topics are the one list that is not under "data".
        data = body.get("data", body.get("trends"))
        if isinstance(data, list):
            items: list[Item] = without_tokens(data)
        elif isinstance(data, dict):
            items = [without_tokens(data)]
        else:
            # One object, as lookups by id return it.
            items = [without_tokens(body)] if body else []
        paging = body.get("paging")
        cursors = paging.get("cursors") if isinstance(paging, dict) else None
        after = cursors.get("after") if isinstance(cursors, dict) else None
        # paging.next is not followed: it embeds the access token, and the
        # documentation does not promise it. A cursor can come with the last
        # page; the empty page after it ends the list.
        if not after or not items:
            return Page(items)
        return Page(items, response.request.with_params(after=after))

    def _rate_limit(self, response: Response) -> RateLimit | None:
        wait = _regain(response)
        return RateLimit(0, wait) if wait else None

    def _error(self, response: Response) -> ApiError | None:
        body = response.json_or_none()
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(error, dict):
            path = urlsplit(response.request.url).path
            if response.ok and not response.content and _POST_REPLIES.search(path):
                message = "empty answer: the token may not read the replies to this post"
                return self._failure(response, ForbiddenError, message=message)
            return super()._error(response)
        code = error.get("code")
        number = code if isinstance(code, int) else -1
        message = str(error.get("message") or "")
        cls: type[ApiError] | None = None
        retry_after: float | None = None
        if number in _AUTH_CODES:
            cls = AuthenticationError
        elif (
            number in _FORBIDDEN_CODES
            or 200 <= number <= 299
            or (number == 100 and "in dev mode" in message)
        ):
            cls = ForbiddenError
        elif number == 24 or (number == 100 and error.get("error_subcode") == 33):
            cls = NotFoundError
        elif number == 100:
            cls = BadRequestError
            if message and " " not in message:
                # For a bad value the message is the parameter's name and nothing else.
                message = f"invalid parameter: {message}"
        elif number in _THROTTLE_CODES or 80000 <= number <= 80099:
            retry_after = _regain(response)
            endpoint = urlsplit(response.request.url).path.rsplit("/", 1)[-1]
            # Search and profile lookups have daily allowances. Without a
            # time to wait, a refusal there is taken to be the allowance.
            exhausted = retry_after is None and endpoint in _QUOTA_PATHS
            cls = QuotaExceededError if exhausted else RateLimitError
        elif number in _TEMPORARY_CODES or error.get("is_transient") is True:
            cls = ServerError
        return self._failure(response, cls, message=message, code=code, retry_after=retry_after)

    # -- building blocks -----------------------------------------------------

    def _list(
        self,
        path: str,
        limit: int | None,
        fields: Fields,
        default: tuple[str, ...],
        params: Mapping[str, Any],
    ) -> Node[Item]:
        """A node for a list endpoint. ``params`` win over the fields and page size."""
        query = {"fields": _fields(fields, default), "limit": self._page_size(limit, PAGE)}
        return Limited(Paged(Request("GET", path, {**query, **params}), self._page), limit)

    def _profile(self, name: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one public profile."""

        def parse(response: Response) -> Page[Item]:
            body = response.json()
            if not isinstance(body, dict) or not body:
                raise self._failure(response, NotFoundError, message="no such profile")
            return Page([body])

        request = Request("GET", "profile_lookup", {"username": name, **params})
        return Skippable(Paged(request, parse))

    # -- starting points -----------------------------------------------------

    def me(self, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Users:
        """The user the token belongs to.

        The API does not serve any other user this way; for a public profile
        see :meth:`profile`. Edges such as ``.posts()`` skip the profile
        request, so :meth:`~socialreaper.Query.with_parent` on them adds
        ``me``, not the user's id.

        :param fields: Fields to ask for instead of :data:`USER_FIELDS`.
        """
        request = Request("GET", "me", {"fields": _fields(fields, USER_FIELDS), **params})
        return Users(self, Skippable(Paged(request, self._page)), known=Fixed([{"id": "me"}]))

    def post(
        self, id: str | int, /, *, fields: Fields = None, params: Mapping[str, Any] = {}
    ) -> Posts:
        """One post or reply by id.

        Without App Review only posts made by the app's own testers can be
        fetched.

        :param id: The numeric media id, which is the ``id`` field of a post
            from this API. The API has no lookup by URL or by the shortcode in
            a post's address.
        :param fields: Fields to ask for instead of :data:`POST_OR_REPLY_FIELDS`.
        :raises NotFoundError: When iterated, if there is no such post or the
            token may not see it. The API does not tell the two apart.
        :raises ForbiddenError: When iterated, if the app is not published and
            somebody without a role on it wrote the post.
        """
        media_id = str(filled(id))
        if not media_id.isdigit():
            raise ConfigurationError(
                f"{id!r} is not a media id: the Threads API takes the numeric id of a post, "
                "not its URL or shortcode"
            )
        request = Request(
            "GET", media_id, {"fields": _fields(fields, POST_OR_REPLY_FIELDS), **params}
        )
        return Posts(self, Skippable(Paged(request, self._page)), known=Fixed([{"id": media_id}]))

    def search(
        self,
        query: str,
        *,
        type: Literal["top", "recent"] = "top",
        mode: Literal["keyword", "tag"] = "keyword",
        media_type: Literal["text", "image", "video"] | None = None,
        author: str | None = None,
        since: When = None,
        until: When = None,
        limit: int | None = None,
        fields: Fields = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Public posts that match a keyword or carry a topic tag.

        Needs the ``threads_keyword_search`` permission. Until the app has
        passed App Review for it, the search covers the token owner's own
        posts only. A user gets 2,200 searches in any 24 hours, across all
        apps; a search without results is free. Words that Threads considers
        sensitive return nothing.

        :param query: The keyword, or the topic tag when ``mode`` is ``tag``.
        :param type: ``top`` for the most popular posts or ``recent`` for the newest.
        :param mode: ``keyword`` or ``tag``.
        :param media_type: Only ``text``, ``image`` or ``video`` posts.
        :param author: Only posts by this user, given as for :meth:`profile`.
        :param since: Only posts made at or after this time. See :meth:`Users.posts`.
        :param until: Only posts made before this time.
        :param limit: Most posts to return.
        :param fields: Fields to ask for instead of :data:`POST_OR_REPLY_FIELDS`.
        """
        filters = {
            "q": query,
            "search_type": type.upper(),
            "search_mode": mode.upper(),
            "media_type": media_type.upper() if media_type else None,
            "author_username": None if author is None else _username(author),
            "since": graph_time(since),
            "until": graph_time(until),
        }
        node = self._list(
            "keyword_search", limit, fields, POST_OR_REPLY_FIELDS, {**filters, **params}
        )
        return Posts(self, node)

    def profile(self, username: str, /, *, params: Mapping[str, Any] = {}) -> Profiles:
        """One public profile, by username, with its follower count.

        Needs the ``threads_profile_discovery`` permission. Until the app has
        passed App Review for it, only ``meta``, ``threads``, ``instagram``
        and ``facebook`` can be looked up. After that, any public profile
        with at least 100 followers. A user gets 1,000 lookups in any 24
        hours, counting the requests of ``.posts()``, which skips the
        profile request itself.

        :param username: The exact username, with or without the ``@``, or the
            address of the profile, ``https://www.threads.com/@<username>``.
        :raises NotFoundError: When iterated, if the API returns no profile.
        """
        name = _username(username)
        return Profiles(self, self._profile(name, params), known=Fixed([{"username": name}]))

    def profiles(
        self, usernames: str | Iterable[str], /, *, params: Mapping[str, Any] = {}
    ) -> Profiles:
        """Several public profiles, one request each. Those not found are left out.

        Each one takes a lookup, and so does each page of their ``.posts()``.
        :meth:`profile` has the permission this needs and the limit on lookups.

        :param usernames: Usernames or addresses, as for :meth:`profile`.
        """
        names = map(_username, split_list(usernames))
        return Profiles(self, several(names, lambda name: self._profile(name, params)))

    def oembed(
        self,
        url: str,
        /,
        *,
        max_width: int | None = None,
        theme: Literal["light", "dark", "auto"] | None = None,
        params: Mapping[str, Any] = {},
    ) -> Query[Item]:
        """The embed code for a public post or profile, as one item.

        Sent without the access token, which this endpoint does not need.
        Meta allows 1,000 of these an hour, and its terms allow the result to
        be used for showing the embed and for nothing else.

        :param url: The address of the post or profile on threads.com.
        :param max_width: Width of the embed in pixels, from 320 to 658.
        :param theme: ``light``, ``dark`` or ``auto``.
        :raises NotFoundError: When iterated, if there is nothing public at the address.
        """
        options = {
            "url": filled(url, "the address"),
            "maxwidth": max_width,
            "theme": theme,
            **params,
        }
        return Query(self, Skippable(Paged(Request("GET", "oembed", options), self._page)))

    # -- the token -----------------------------------------------------------

    def refresh_token(self) -> Item:
        """Trade the long-lived token for one that lasts another 60 days.

        The token has to be at least a day old and not yet expired. Returns
        the API's answer, whose ``access_token`` is the token to store in
        place of the old one and whose ``expires_in`` is its life in seconds.
        This client uses the new token from then on. Nothing calls this for
        you.
        """
        return self._refreshed(self.send(self._refresh_request()))

    async def arefresh_token(self) -> Item:
        """Asynchronous :meth:`refresh_token`."""
        return self._refreshed(await self.asend(self._refresh_request()))

    def _refresh_request(self) -> Request:
        # No version in this path. The token is added by _TokenAuth.
        return Request.get(f"{self._base_url}/refresh_access_token", grant_type="th_refresh_token")

    def _refreshed(self, response: Response) -> Item:
        body = response.json()
        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            raise self._failure(
                response, ResponseError, message="the refresh answer has no access_token"
            )
        self._token.renew(str(token))
        return body
