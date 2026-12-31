"""Facebook, through the Graph API.

Reads Pages and what is on them: posts, comments and replies, reactions,
photos, albums, videos and insights. Any other object or edge of the graph is
reachable by name with :meth:`Facebook.node` and :meth:`Nodes.edge`.

What a token can read depends on its permissions and on its app. A basic
user token, with only the ``public_profile`` permission, reads its own user
(:meth:`Facebook.me`), its permissions and the profile picture of any Page;
every Page and everything on it is refused. A token of someone who manages a
Page reads that Page, given the permissions ``pages_show_list``,
``pages_read_engagement`` and ``pages_read_user_content`` (and
``read_insights`` for insights). Pages that person does not manage are
refused unless Meta has approved the app for the Page Public Content Access
feature, which takes App Review and a verified business. Groups, events and
other people's profiles are closed to ordinary apps.

Tokens come from a Meta app, which is free to create (see
https://developers.facebook.com/documentation/development/create-an-app). A
user token lasts about 60 days at most and cannot be renewed without logging
in again; a Page token made from a long-lived user token does not expire.

::

    facebook = Facebook(access_token="...")
    for comment in facebook.page("MetaforDevelopers").posts(limit=20).comments():
        print(comment["message"])
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Literal, TypeVar, Unpack
from urllib.parse import urljoin, urlsplit

from ..auth import Auth, BearerAuth, clean_credential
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
    _CredentialsError,
)
from ..http import Request, Response
from ..query import (
    Common,
    Ending,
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
from ..util import When, filled, listify, segment, segments, split_list
from ._graph import SECRETS, graph_time, without_tokens
from ._several import several

__all__ = ["Facebook"]

log = logging.getLogger("socialreaper")

Fields = str | Iterable[str] | None
CommentOrder = Literal["asc", "desc", "chronological", "reverse_chronological"]
CommentFilter = Literal["toplevel", "stream"]
Reaction = Literal["LIKE", "LOVE", "WOW", "HAHA", "SORRY", "ANGRY", "NONE"]
Period = Literal["day", "week", "days_28", "month", "lifetime", "total_over_range"]

#: Most items to ask for in one request: what the API allows on a Page's feeds.
PAGE = 100

#: Seconds to stay away when the API says the allowance is used up but not
#: for how long. Usage is counted over a rolling hour, so it frees up gradually.
PAUSE = 300.0

#: What ``my_pages`` asks for. The API's own default includes each Page's access token.
MY_PAGE_FIELDS = ("id", "name", "category", "category_list", "tasks")

# What the API calls the two directions of a list of comments.
_ORDERS = {"asc": "chronological", "desc": "reverse_chronological"}
_USAGE_KEYS = ("call_count", "total_cputime", "total_time")
_THROTTLED = frozenset({4, 17, 32, 341, 613, *range(80000, 80015)})
_VERSIONED = re.compile(r"/?v\d+\.\d+(/|$)")
_INSIGHTS = re.compile(r"/(video_)?insights(/|$)")
# The subcode for a user token where the API wants the Page's own.
_WRONG_TOKEN = 2069032
# Refusals for want of a permission or an approved feature mostly come as code
# 100, the code for a bad parameter. A Page names what is missing; Page search
# says only "Authorization Error".
_REFUSED = re.compile(r"public (content|metadata) access|^authorization error$")

Q = TypeVar("Q", bound="Nodes")


class _CursorLimit(BadRequestError):
    """The API will not page any deeper into a list."""


class _ProofAuth(BearerAuth):
    """A bearer token with the ``appsecret_proof`` that an app can be set to require."""

    def __init__(self, token: str, app_secret: str) -> None:
        super().__init__(token)
        self.app_secret = clean_credential(app_secret, "app secret")
        key = self.app_secret.encode()
        self.proof = hmac.new(key, self.value.encode(), hashlib.sha256).hexdigest()

    def apply(self, request: Request) -> Request:
        return super().apply(request).with_params(appsecret_proof=self.proof)

    def secrets(self) -> tuple[str, ...]:
        return (self.value, self.app_secret, self.proof)


def _listing(node: Node[Item], limit: int | None) -> Node[Item]:
    """A list that ends, instead of failing, where the API stops paging.

    Lists with tens of thousands of items, comments above all, answer a
    request past a certain depth with an error. The items before it stand.
    """
    listing = Ending(
        node,
        lambda error: isinstance(error, _CursorLimit),
        "the API pages no further into this list",
    )
    return Limited(listing, limit)


def _said_in(text: str, page: str = "permalink_url", title: str | None = None) -> Common:
    """Where a post or the like has its common values: what it says and the address of its page."""
    return Common(
        id="id",
        # Videos have their address without the site.
        url=lambda item: urljoin("https://www.facebook.com", item[page]),
        author="from.name",
        created_at="created_time",
        title=title,
        text=text,
    )


class Nodes(Query[Item]):
    """Objects of any kind in the graph. The other queries here are all built on this."""

    _client: Facebook

    def edge(
        self,
        name: str,
        /,
        *,
        fields: Fields = None,
        limit: int | None = None,
        params: Mapping[str, Any] = {},
    ) -> Nodes:
        """The objects on one edge of each object, by the edge's Graph API name.

        Use it for edges that have no method of their own, such as
        ``page.edge("locations")`` or ``post.edge("attachments")``. The
        result has ``edge`` again, so any path through the graph can be
        followed.

        :param name: The edge, as in ``/{object-id}/{name}``.
        :param fields: Fields to return for each object. The API's defaults if not given.
        :param limit: Most objects per parent.
        :param params: Further parameters of the edge. A ``datetime`` or
            ``date`` as ``since`` or ``until`` is sent in seconds since 1970,
            and everything else as it is.
        """
        path, mark, query = name.partition("?")
        edge = f"{segments(path)}{mark}{query}"
        return self._follow(edge, Nodes, limit, {"fields": _fields(fields), **params})

    def _follow(self, name: str, cls: type[Q], limit: int | None, options: dict[str, Any]) -> Q:
        client = self._client
        times = {key: graph_time(options[key]) for key in ("since", "until") if key in options}
        options = {**options, **times}

        def child(item: Item) -> Node[Item]:
            key = self._key(item)
            if key is None:
                # Comments read through Page Public Content Access come without an id.
                return Fixed([])
            return client._list(f"{segment(key)}/{name}", limit, options)

        return self._each(child, cls)


class Pages(Nodes):
    """Facebook Pages."""

    def posts(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """The posts each Page published itself, newest first.

        The API returns about 600 posts for each year of a Page's history at
        most, ranked, so busy Pages come back incomplete.

        :param fields: Fields to return for each post. Without it the API
            gives ``id``, ``created_time`` and ``message``. Counts are fields
            too: ``"shares"``, ``"reactions.summary(total_count)"``,
            ``"comments.summary(true)"``.
        :param limit: Most posts per Page.
        :param since: Only posts made at or after this date or time.
        :param until: Only posts made before this time.
        """
        return _posts_of(self, "posts", fields, limit, since, until, params)

    def feed(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Everything on each Page's feed: its own posts, visitors' posts and posts that tag it.

        Unpublished posts are included; ask for the ``is_published`` field to
        tell them apart.

        :param fields: Fields to return for each post. Without it the API gives
            ``id``, ``created_time`` and ``message``. Counts are fields too:
            ``"shares"``, ``"reactions.summary(total_count)"``,
            ``"comments.summary(true)"``.
        :param limit: Most posts per Page.
        :param since: Only posts made at or after this date or time.
        :param until: Only posts made before this time.
        """
        return _posts_of(self, "feed", fields, limit, since, until, params)

    def tagged(
        self, *, fields: Fields = None, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Posts:
        """Public posts by others that tag each Page.

        :param fields: Fields to return for each post.
        :param limit: Most posts per Page.
        """
        return self._follow("tagged", Posts, limit, {"fields": _fields(fields), **params})

    def photos(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        type: Literal["uploaded", "profile"] = "uploaded",
        params: Mapping[str, Any] = {},
    ) -> Photos:
        """Each Page's photos.

        A user token gets an empty list of uploaded photos, without an error. The
        Page's own token gets them: see :meth:`Facebook.as_page`.

        :param fields: Fields to return for each photo, such as ``images``, ``name`` and ``link``.
        :param limit: Most photos per Page.
        :param type: ``uploaded`` for photos the Page posted or ``profile`` for
            its profile pictures (the API's own default).
        """
        options = {"fields": _fields(fields), "type": type, **params}
        return self._follow("photos", Photos, limit, options)

    def albums(
        self, *, fields: Fields = None, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Albums:
        """Each Page's photo albums.

        :param fields: Fields to return for each album.
        :param limit: Most albums per Page.
        """
        return self._follow("albums", Albums, limit, {"fields": _fields(fields), **params})

    def videos(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        type: Literal["uploaded", "tagged"] | None = None,
        params: Mapping[str, Any] = {},
    ) -> Videos:
        """Each Page's videos.

        :param fields: Fields to return for each video. ``source``, the file
            itself, is only given to the Page's admins.
        :param limit: Most videos per Page.
        :param type: ``uploaded`` (the API's default) or ``tagged``.
        """
        options = {"fields": _fields(fields), "type": type, **params}
        return self._follow("videos", Videos, limit, options)

    def insights(
        self,
        metrics: str | Iterable[str],
        *,
        period: Period | None = None,
        since: When = None,
        until: When = None,
        params: Mapping[str, Any] = {},
    ) -> Nodes:
        """Each Page's own statistics, one object per metric and period.

        Needs the Page's token and the ``read_insights`` permission. Meta says
        that a Page needs 100 likes too; one without them can get zeros. One
        request covers 90 days at most, and the API keeps two years.

        :param metrics: One metric name or several, such as ``page_follows``
            or ``page_media_view``. Meta removes metrics often; the current
            list is in its Page Insights reference.
        :param period: ``day``, ``week``, ``days_28``, ``month``, ``lifetime`` or
            ``total_over_range``. All of those a metric has, if not given.
        :param since: Start of the time range, a date or time.
        :param until: End of the time range, a date or time.
        """
        return _insights_of(self, metrics, period, since, until, params)


class Posts(Nodes):
    """Posts on a Page."""

    _common = _said_in("message")

    def comments(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        order: CommentOrder | None = None,
        filter: CommentFilter | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """The comments on each post.

        Who wrote a comment (``from``) is only given to the Page's own
        token. An app that reads the Page through Page Public Content Access
        gets comments without an ``id``, and so without their replies.

        :param fields: Fields to return for each comment. Without it the API
            gives ``id``, ``created_time``, ``message`` and, to a Page token, ``from``.
        :param limit: Most comments per post.
        :param order: ``asc`` (oldest first) or ``desc`` (newest first) instead of
            the API's default. The API's own words for them, ``chronological`` and
            ``reverse_chronological``, work too.
        :param filter: ``toplevel`` for comments made on the post itself (the
            API's default) or ``stream`` for those and every reply, in one list.
        :param since: Only comments made at or after this date or time.
        """
        return _comments_of(self, fields, limit, order, filter, since, params)

    def reactions(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        type: Reaction | None = None,
        params: Mapping[str, Any] = {},
    ) -> Nodes:
        """The reactions to each post that the token may see.

        A Page's own token sees who reacted to its posts. Any other token
        sees its own reaction at most. For totals, ask for the field
        ``reactions.summary(total_count)`` when fetching the posts.

        :param fields: Fields to return for each reaction.
        :param limit: Most reactions per post.
        :param type: Only ``LIKE``, ``LOVE``, ``WOW``, ``HAHA``, ``SORRY``,
            ``ANGRY`` or ``NONE``.
        """
        options = {"fields": _fields(fields), "type": type, **params}
        return self._follow("reactions", Nodes, limit, options)

    def insights(
        self,
        metrics: str | Iterable[str],
        *,
        period: Period | None = None,
        since: When = None,
        until: When = None,
        params: Mapping[str, Any] = {},
    ) -> Nodes:
        """Each post's own statistics, one object per metric and period.

        Needs the Page's token and the ``read_insights`` permission. Meta says
        that a Page needs 100 likes too; one without them can get zeros. One
        request covers 90 days at most, and the API keeps two years.

        :param metrics: One metric name or several, such as
            ``post_media_view``. Meta removes metrics often; the current list
            is in its Page Insights reference.
        :param period: ``day``, ``week``, ``days_28``, ``month``, ``lifetime``
            or ``total_over_range``. All of those a metric has, if not given.
        :param since: Start of the time range, a date or time.
        :param until: End of the time range, a date or time.
        """
        return _insights_of(self, metrics, period, since, until, params)


class Comments(Nodes):
    """Comments on posts, photos, videos and albums, and replies to comments."""

    _common = _said_in("message")

    def _key(self, item: Item) -> Any:
        # Comments read through Page Public Content Access come without one, and have no edges.
        return item.get("id")

    def replies(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        order: CommentOrder | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """The replies to each comment.

        :param fields: Fields to return for each reply. Without it the API
            gives ``id``, ``created_time``, ``message`` and, to a Page token,
            ``from``.
        :param limit: Most replies per comment.
        :param order: ``asc`` (oldest first) or ``desc`` (newest first) instead
            of the API's default. The API's own words for them,
            ``chronological`` and ``reverse_chronological``, work too.
        :param since: Only replies made at or after this date or time.
        """
        return _comments_of(self, fields, limit, order, None, since, params)

    def reactions(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        type: Reaction | None = None,
        params: Mapping[str, Any] = {},
    ) -> Nodes:
        """The reactions to each comment that the token may see.

        :param fields: Fields to return for each reaction.
        :param limit: Most reactions per comment.
        :param type: Only ``LIKE``, ``LOVE``, ``WOW``, ``HAHA``, ``SORRY``,
            ``ANGRY`` or ``NONE``.
        """
        options = {"fields": _fields(fields), "type": type, **params}
        return self._follow("reactions", Nodes, limit, options)


class Photos(Nodes):
    """Photos."""

    _common = _said_in("name", page="link")

    def comments(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        order: CommentOrder | None = None,
        filter: CommentFilter | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """The comments on each photo.

        :param fields: Fields to return for each comment. Without it the API
            gives ``id``, ``created_time``, ``message`` and, to a Page token,
            ``from``.
        :param limit: Most comments per photo.
        :param order: ``asc`` (oldest first) or ``desc`` (newest first) instead
            of the API's default. The API's own words for them,
            ``chronological`` and ``reverse_chronological``, work too.
        :param filter: ``toplevel`` for comments made on the photo itself (the
            API's default) or ``stream`` for those and every reply, in one
            list.
        :param since: Only comments made at or after this date or time.
        """
        return _comments_of(self, fields, limit, order, filter, since, params)


class Videos(Nodes):
    """Videos."""

    _common = _said_in("description", title="title")

    def comments(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        order: CommentOrder | None = None,
        filter: CommentFilter | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """The comments on each video.

        :param fields: Fields to return for each comment. Without it the API
            gives ``id``, ``created_time``, ``message`` and, to a Page token,
            ``from``.
        :param limit: Most comments per video.
        :param order: ``asc`` (oldest first) or ``desc`` (newest first) instead
            of the API's default. The API's own words for them,
            ``chronological`` and ``reverse_chronological``, work too.
        :param filter: ``toplevel`` for comments made on the video itself (the
            API's default) or ``stream`` for those and every reply, in one
            list.
        :param since: Only comments made at or after this date or time.
        """
        return _comments_of(self, fields, limit, order, filter, since, params)


class Albums(Nodes):
    """Photo albums."""

    def photos(
        self, *, fields: Fields = None, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Photos:
        """The photos in each album.

        :param fields: Fields to return for each photo.
        :param limit: Most photos per album.
        """
        return self._follow("photos", Photos, limit, {"fields": _fields(fields), **params})

    def comments(
        self,
        *,
        fields: Fields = None,
        limit: int | None = None,
        order: CommentOrder | None = None,
        filter: CommentFilter | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """The comments on each album.

        :param fields: Fields to return for each comment. Without it the API
            gives ``id``, ``created_time``, ``message`` and, to a Page token,
            ``from``.
        :param limit: Most comments per album.
        :param order: ``asc`` (oldest first) or ``desc`` (newest first) instead
            of the API's default. The API's own words for them,
            ``chronological`` and ``reverse_chronological``, work too.
        :param filter: ``toplevel`` for comments made on the album itself (the
            API's default) or ``stream`` for those and every reply, in one
            list.
        :param since: Only comments made at or after this date or time.
        """
        return _comments_of(self, fields, limit, order, filter, since, params)


def _posts_of(
    query: Nodes,
    edge: str,
    fields: Fields,
    limit: int | None,
    since: When,
    until: When,
    params: Mapping[str, Any],
) -> Posts:
    options = {"fields": _fields(fields), "since": since, "until": until, **params}
    return query._follow(edge, Posts, limit, options)


def _comments_of(
    query: Nodes,
    fields: Fields,
    limit: int | None,
    order: str | None,
    filter: str | None,
    since: When,
    params: Mapping[str, Any],
) -> Comments:
    options = {
        "fields": _fields(fields),
        "order": _order(order),
        "filter": filter,
        "since": since,
        **params,
    }
    return query._follow("comments", Comments, limit, options)


def _order(order: str | None) -> str | None:
    if order is None or order in _ORDERS.values():
        return order
    if order not in _ORDERS:
        raise ConfigurationError('order must be "asc" or "desc"')
    return _ORDERS[order]


def _insights_of(
    query: Nodes,
    metrics: str | Iterable[str],
    period: str | None,
    since: When,
    until: When,
    params: Mapping[str, Any],
) -> Nodes:
    client = query._client
    options = {
        "metric": _fields(metrics),
        "period": period,
        "since": graph_time(since),
        "until": graph_time(until),
        **params,
    }
    return query._each(
        lambda item: Paged(
            Request("GET", f"{segment(query._key(item))}/insights", options), client._page
        ),
        Nodes,
    )


def _id(value: Any) -> str:
    """An id or a username, which is what the Graph API has in the path."""
    id = str(filled(value)).strip("/")
    if "://" in id:
        raise ConfigurationError("give an id or a username, not a URL")
    return id


def _fields(fields: Fields) -> str | None:
    return ",".join(str(field) for field in listify(fields)) or None


def _header_json(response: Response, name: str) -> Any:
    value = response.headers.get(name)
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def _percent(usage: Any) -> float:
    """The highest of the percentages in one usage object."""
    if not isinstance(usage, dict):
        return 0.0
    values = [usage.get(key) for key in _USAGE_KEYS]
    return max((float(v) for v in values if isinstance(v, (int, float))), default=0.0)


class Facebook(Client):
    """Client for the Facebook Graph API.

    On the command line::

        socialreaper facebook my-pages posts --limit 20

    :param access_token: A user, Page, system user or app access token.
    :param api_version: The Graph API version to call. Meta retires a version
        about two years after the next one comes out and then answers with
        the oldest version still alive, which the client logs as a warning.
    :param app_secret: The app's secret. When given, every request carries
        an ``appsecret_proof``, which apps with "Require App Secret" switched
        on insist on.
    :param options: See :class:`~socialreaper.ClientOptions`. A request asks
        for 100 items at most, the most the API allows on a Page's feeds.
        Lower ``page_size`` if the API answers that a request asks for too
        much data.
    """

    name: ClassVar[str] = "facebook"
    title: ClassVar[str] = "Facebook"
    base_url: ClassVar[str] = "https://graph.facebook.com"
    env: ClassVar[tuple[str, ...]] = ("access_token", "app_secret")
    _page_size_param: ClassVar[str | None] = "limit"

    def __init__(
        self,
        access_token: str,
        *,
        api_version: str = "v27.0",
        app_secret: str | None = None,
        **options: Unpack[ClientOptions],
    ) -> None:
        if not access_token:
            raise _CredentialsError("Facebook needs an access_token")
        auth: Auth = (
            _ProofAuth(access_token, app_secret) if app_secret else BearerAuth(access_token)
        )
        super().__init__(auth, **options)
        self.api_version = api_version if api_version.startswith("v") else f"v{api_version}"
        self._app_secret = app_secret
        self._options = options
        self._other_versions: set[str] = set()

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

        Paging links in the answer come without the access token and the
        ``appsecret_proof``, which the API puts in them. See
        :meth:`Client.fetch <socialreaper.Client.fetch>` for the parameters.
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

    def _prepare(self, request: Request) -> Request:
        if not request.url.startswith(("http://", "https://")) and not _VERSIONED.match(
            request.url
        ):
            request = request.replace(url=f"{self.api_version}/{request.url.lstrip('/')}")
        request = super()._prepare(request)
        if request.url.endswith("/picture") and "redirect" not in request.params:
            # Without this the edge answers with a redirect to the image file.
            request = request.with_params(redirect=False)
        return request

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if not isinstance(body, dict):
            return Page(without_tokens(body) if isinstance(body, list) else [])
        data = body.get("data")
        if isinstance(data, list):
            return Page(without_tokens(data), self._next(response.request, body.get("paging")))
        if isinstance(data, dict):
            return Page([without_tokens(data)])
        # A single object, not a list.
        return Page([without_tokens(body)])

    def _paged(self, request: Request, limit: int | None) -> Node[Item]:
        return _listing(Paged(request, self._page), limit)

    @staticmethod
    def _next(request: Request, paging: Any) -> Request | None:
        """The request for the next page. A list ends where ``paging.next`` is absent.

        A page can be short or empty and still have a successor, because the
        API filters items for privacy after cutting the page.
        """
        if not isinstance(paging, dict) or not paging.get("next"):
            return None
        if _INSIGHTS.search(urlsplit(request.url).path):
            # Insights link to the next stretch of time, without end.
            return None
        cursors = paging.get("cursors")
        after = cursors.get("after") if isinstance(cursors, dict) else None
        if after:
            return request.with_params(after=after)
        # Time-based paging has no cursor. Only the link's parameters are
        # taken, without the access token it repeats, so that the request
        # keeps its own base URL and headers.
        link = Request.from_url(str(paging["next"]), drop=SECRETS)
        return request.with_params(**link.params)

    def _rate_limit(self, response: Response) -> RateLimit | None:
        hold = self._hold(response)
        return RateLimit(0, hold) if hold else None

    @staticmethod
    def _hold(response: Response) -> float | None:
        """Seconds to stay away, if the usage headers say the allowance is spent.

        ``X-App-Usage`` (user and app tokens) holds percentages of an hourly
        allowance. ``X-Business-Use-Case-Usage`` (Page and system user
        tokens) holds the same for each Page, and the minutes until a
        throttle lifts.
        """
        used = _percent(_header_json(response, "x-app-usage"))
        minutes = 0.0
        business = _header_json(response, "x-business-use-case-usage")
        for entries in business.values() if isinstance(business, dict) else ():
            for entry in entries if isinstance(entries, list) else ():
                used = max(used, _percent(entry))
                wait = (
                    entry.get("estimated_time_to_regain_access") if isinstance(entry, dict) else 0
                )
                if isinstance(wait, (int, float)):
                    minutes = max(minutes, float(wait))
        if minutes > 0:
            return minutes * 60
        return PAUSE if used >= 100 else None

    def _error(self, response: Response) -> ApiError | None:
        self._check_version(response)
        if response.ok:
            return None
        body = response.json_or_none()
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(error, dict):
            return super()._error(response)
        message = str(error.get("message") or "")
        code = error.get("code")
        cls = self._error_class(code, error.get("error_subcode"), message)
        if error.get("error_subcode") == _WRONG_TOKEN:
            # The message calls the token invalid. What is wrong is in the text for people.
            message = str(error.get("error_user_msg") or message)
        if "page access token" in message.lower():
            message = f"{message.rstrip('.')}; in Python, as_page() gives a client that has one"
        wait = (self._hold(response) or PAUSE) if cls is RateLimitError else None
        return self._failure(response, cls, message=message, code=code, retry_after=wait)

    @staticmethod
    def _error_class(code: Any, subcode: Any, message: str) -> type[ApiError] | None:
        """The error class for the API's own error ``code``, or ``None`` to go by status.

        The HTTP status does not tell Graph API errors apart: an expired
        token is a 400 or a 401 depending on how it was sent, a missing
        object is a 400, and throttling is not a 429.
        """
        if not isinstance(code, int):
            return None
        text = message.lower()
        if code in (102, 190) or (code == 2500 and "access token" in text):
            return AuthenticationError
        if code in _THROTTLED:
            return RateLimitError
        if (code == 100 and subcode == 33) or code == 803:
            return NotFoundError
        if code in (3, 10, 368) or 200 <= code <= 299 or _REFUSED.search(text):
            return ForbiddenError
        if code == 100 and "cursor" in text and "max limit" in text:
            return _CursorLimit
        if code in (1, 2):
            # Both mean "try again", except when the request itself is too big.
            return BadRequestError if "reduce the amount of data" in text else ServerError
        if code in (100, 2500):
            return BadRequestError
        return None

    def _check_version(self, response: Response) -> None:
        answered = response.headers.get("facebook-api-version")
        asked = _VERSIONED.search(urlsplit(response.request.url).path)
        if not answered or (asked and asked.group().strip("/") != self.api_version):
            return
        if answered != self.api_version and answered not in self._other_versions:
            self._other_versions.add(answered)
            log.warning(
                "%s: asked for Graph API %s and was answered by %s; set the API version to a "
                "current one",
                self.name,
                self.api_version,
                answered,
            )

    # -- building blocks -----------------------------------------------------

    def _list(self, path: str, limit: int | None, options: dict[str, Any]) -> Node[Item]:
        """A node for a list endpoint, asking for no more per page than ``limit`` needs."""
        request = Request("GET", path, {"limit": self._page_size(limit, PAGE), **options})
        return _listing(Paged(request, self._page), limit)

    def _one(self, id: str, cls: type[Q], fields: Fields, params: Mapping[str, Any]) -> Q:
        """A query for one object. Its edges go straight to their own requests."""
        id = _id(id)
        return cls(self, self._object(id, fields, params), known=Fixed([{"id": id}]))

    def _object(self, id: str, fields: Fields, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object."""
        request = Request("GET", segment(id), {"fields": _fields(fields), **params})
        return Skippable(Paged(request, self._page))

    # -- starting points -----------------------------------------------------

    def page(self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Pages:
        """One Page, by id or by username.

        Edges such as ``.posts()`` go straight to their own request without
        fetching the Page first, so :meth:`~socialreaper.Query.with_parent` on
        them adds ``id`` as it is given here.

        :param id: The Page's numeric id, or its username, the name in its
            ``facebook.com`` address.
        :param fields: Fields to return, such as ``about``, ``category``,
            ``fan_count``, ``followers_count``, ``link`` and ``website``.
            Without it the API gives ``id`` and ``name``.
        :raises ForbiddenError: When iterated, if the token may not read the
            Page: that takes ``pages_read_engagement`` for a Page its user
            manages, and Page Public Content Access or Page Public Metadata
            Access for any other. The Page's edges are refused the same way.
        :raises NotFoundError: When iterated, if no Page has that id or username.
        """
        return self._one(id, Pages, fields, params)

    def pages(
        self, ids: str | Iterable[str], /, *, fields: Fields = None, params: Mapping[str, Any] = {}
    ) -> Pages:
        """Several Pages, by id or by username, one request each. Unknown ones are left out.

        :param ids: Numeric ids or usernames.
        :param fields: Fields to return for each Page. See :meth:`page`.
        :raises ForbiddenError: When iterated, at the first Page that the token
            may not read. :meth:`~socialreaper.Query.skip_errors` leaves it out.
        """
        names = map(_id, split_list(ids))
        return Pages(self, several(names, lambda id: self._object(id, fields, params)))

    def post(self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Posts:
        """One post by id.

        :param id: The post's id, which looks like ``{page-id}_{post-id}``.
        :param fields: Fields to return. See :meth:`Pages.posts`.
        :raises NotFoundError: When iterated, if the post is missing or hidden from the token.
        """
        return self._one(id, Posts, fields, params)

    def comment(
        self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}
    ) -> Comments:
        """One comment by id.

        :param id: The comment's id.
        :param fields: Fields to return. See :meth:`Posts.comments`.
        :raises NotFoundError: When iterated, if the comment is missing or hidden from the token.
        """
        return self._one(id, Comments, fields, params)

    def photo(self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Photos:
        """One photo by id.

        :param id: The photo's numeric id.
        :param fields: Fields to return, such as ``images``, ``name`` and ``link``.
        :raises NotFoundError: When iterated, if the photo is missing or hidden from the token.
        """
        return self._one(id, Photos, fields, params)

    def video(self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Videos:
        """One video by id.

        :param id: The video's id.
        :param fields: Fields to return, such as ``title``, ``description``,
            ``length`` and ``permalink_url``.
        :raises NotFoundError: When iterated, if the video is missing or hidden from the token.
        """
        return self._one(id, Videos, fields, params)

    def album(self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Albums:
        """One photo album by id.

        :param id: The album's id.
        :param fields: Fields to return, such as ``name``, ``count`` and ``link``.
        :raises NotFoundError: When iterated, if the album is missing or hidden from the token.
        """
        return self._one(id, Albums, fields, params)

    def node(self, id: str, /, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Nodes:
        """Any object in the graph, by id.

        With :meth:`Nodes.edge` this reaches what has no method of its own.

        :param id: The object's id.
        :param fields: Fields to return. The API's defaults if not given.
        :raises NotFoundError: When iterated, if the object is missing or hidden from the token.
        """
        return self._one(id, Nodes, fields, params)

    def me(self, *, fields: Fields = None, params: Mapping[str, Any] = {}) -> Nodes:
        """Whoever the token belongs to: a person, or a Page for a Page token.

        Reading it is the quickest check that a token works. Any user token
        reads its own ``id``, ``name``, ``first_name``, ``last_name``,
        ``short_name``, ``name_format`` and ``picture``. Fields that need a
        permission the token lacks, such as ``email`` or ``birthday``, are
        left out of the answer without an error. Edges that need one, such as
        ``posts`` without ``user_posts``, are empty.

        :param fields: Fields to return. Without it the API gives ``id`` and ``name``.
        """
        return self._one("me", Nodes, fields, params)

    def my_pages(
        self, *, fields: Fields = None, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Pages:
        """The Pages that the token's user manages, with the tasks the user may do on each.

        Needs a user token with the ``pages_show_list`` permission. Without
        it, or for a user who manages no Page, the list is empty.

        :param fields: Fields to return for each Page. The default leaves out
            ``access_token``, each Page's own token, which the API would
            otherwise include. Name it here if you want the tokens.
        :param limit: Most Pages to return.
        """
        options = {"fields": _fields(fields or MY_PAGE_FIELDS), **params}
        return Pages(self, self._list("me/accounts", limit, options))

    def search_pages(
        self,
        query: str,
        *,
        fields: Fields = None,
        limit: int | None = None,
        params: Mapping[str, Any] = {},
    ) -> Pages:
        """Pages whose name matches ``query``.

        Only for apps with the Page Public Content Access or Page Public
        Metadata Access feature. Meta says the search may miss Pages with
        few followers.

        :param query: Text to look for in the names of Pages.
        :param fields: Fields to return for each Page: ``id``, ``name``,
            ``link``, ``location``, ``verification_status``, ``is_unclaimed``
            and ``is_eligible_for_branded_content``.
        :param limit: Most Pages to return.
        :raises ForbiddenError: When iterated, if the app has neither feature.
            The API says only "Authorization Error".
        """
        options = {"q": query, "fields": _fields(fields), **params}
        return Pages(self, self._list("pages/search", limit, options))

    def as_page(self, page_id: str, /) -> Facebook:
        """A client that reads as one of your Pages, with that Page's own token.

        A Page's posts, their comments and reactions, its uploaded photos and
        its insights are only given to the Page's token. This asks the API for
        it with the user token the client has, which works for Pages that user
        manages.

        :raises ForbiddenError: If the API returns no token for the Page.
        """
        return self._page_client(self.send(self._page_token(page_id)))

    async def aas_page(self, page_id: str, /) -> Facebook:
        """Asynchronous :meth:`as_page`."""
        return self._page_client(await self.asend(self._page_token(page_id)))

    @staticmethod
    def _page_token(page_id: str) -> Request:
        return Request.get(segment(page_id), fields="access_token")

    def _page_client(self, response: Response) -> Facebook:
        token = response.json().get("access_token")
        if not token:
            raise self._failure(
                response,
                ForbiddenError,
                message="the API returned no token for this Page; "
                "the user has to manage the Page and grant pages_show_list",
            )
        options = self._options.copy()
        # As it is now, which may not be what the constructor was given.
        options["page_size"] = self.page_size
        return type(self)(
            str(token), api_version=self.api_version, app_secret=self._app_secret, **options
        )
