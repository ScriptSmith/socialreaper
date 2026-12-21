"""Tumblr, through API v2.

Needs an application registered as
https://www.tumblr.com/docs/en/api/v2#what-you-need describes (free).
Its OAuth consumer key works as an API key, which reads public data: blogs,
their posts, the notes on a post (likes, reblogs and replies), posts by tag,
and the likes of blogs that share them. Followers, queues, drafts and the
dashboard need a user's OAuth token and are not covered here.

::

    tumblr = Tumblr(api_key="...")
    for post in tumblr.blog("staff").posts(limit=50):
        print(post["post_url"], post["summary"])
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, ClassVar, Unpack
from urllib.parse import parse_qsl, quote, urlsplit

from ..auth import QueryAuth
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
)
from ..http import Request, Response
from ..query import (
    DONE,
    Emit,
    Fixed,
    Flow,
    Item,
    Node,
    Page,
    Paged,
    Query,
    State,
    _fits,
    _restored,
    _saved,
)
from ..ratelimit import RateLimit
from ..util import compact, listify, rfc3339

__all__ = ["Tumblr"]

When = datetime | date | int | float | str | None
Many = str | Iterable[str] | None

#: Most items Tumblr returns in one page. A larger ``limit`` is cut to this without an error.
PAGE = 20

#: Where a response's list is, for the endpoints that return one.
_LISTS = (
    "posts",
    "liked_posts",
    "notes",
    "elements",
    "blogs",
    "users",
    "pages",
    "notifications",
    "members",
    "invitations",
    "blocked_tumblelogs",
)

#: The error code of a route that wants a logged-in user.
_LOGIN_REQUIRED = 1034

# Parameters that say where a page starts. A next link that leaves them out
# starts somewhere else, and some may not be sent together.
_PLACES = frozenset(
    {"offset", "page", "page_number", "before", "after", "before_timestamp", "since_id"}
)


class _Query(Query[Item]):
    _client: Tumblr


class Blogs(_Query):
    """Tumblr blogs."""

    def _key(self, item: Item) -> Any:
        return item.get("name")

    def posts(
        self,
        *,
        limit: int | None = None,
        type: str | None = None,
        tag: Many = None,
        before: When = None,
        after: When = None,
        sort: str | None = None,
        npf: bool = True,
        notes_info: bool = False,
        reblog_info: bool = False,
        filter: str | None = None,
        **params: Any,
    ) -> Posts:
        """Each blog's published posts, newest first.

        Posts come in the Neue Post Format: ``type`` is always ``blocks``,
        the content is a list of blocks under ``content``, the reblog trail
        is under ``trail``, and ``original_type`` says what kind of post it
        was. ``npf=False`` gives the older format instead, with HTML in
        fields that depend on the post's type (``body``, ``caption``, ...).
        In that format Tumblr shows nearly every recent post as a text post.

        Tumblr pages by publish time, to the second, and can skip a post
        published in the same second as the last post of a page.

        :param limit: Most posts per blog.
        :param type: Only posts of this kind: ``text``, ``photo``, ``quote``,
            ``link``, ``chat``, ``audio``, ``video`` or ``answer``.
        :param tag: Only posts with this tag, or with all of up to four tags.
        :param before: Only posts published before this time.
        :param after: Only posts published after this time. Best with ``sort="asc"``.
        :param sort: ``desc`` (newest first, the default) or ``asc`` (oldest first).
        :param npf: Return the Neue Post Format. False returns the legacy format.
        :param notes_info: Include the first 50 or so notes of each post under
            ``notes``. :meth:`Posts.notes` gets all of them.
        :param reblog_info: Include the ``reblogged_from_*`` and ``reblogged_root_*`` fields.
        :param filter: With ``npf=False``, return ``text`` (plain text) or
            ``raw`` (as the author typed it) instead of HTML.
        """
        client = self._client
        options = {
            **_post_options(npf, notes_info, reblog_info, filter),
            **compact({"before": _epoch(before), "after": _epoch(after), "sort": sort}),
            **_indexed("tag", tag),
            **params,
        }
        suffix = f"/{_path(type)}" if type else ""
        return self._each(
            lambda blog: client._list(
                f"blog/{_path(self._key(blog))}/posts{suffix}", limit, options
            ),
            Posts,
        )

    def likes(
        self,
        *,
        limit: int | None = None,
        before: When = None,
        after: When = None,
        npf: bool = True,
        **params: Any,
    ) -> Posts:
        """The posts each blog has liked, most recently liked first.

        Only blogs that share their likes allow this (``share_likes`` in the
        blog's information). The others raise
        :class:`~socialreaper.ForbiddenError`. Each post has a
        ``liked_timestamp``.

        :param limit: Most posts per blog.
        :param before: Only posts liked before this time.
        :param after: Only posts liked after this time.
        :param npf: Return the Neue Post Format. False returns the legacy format.
        """
        client = self._client
        options = {
            **_post_options(npf),
            **compact({"before": _epoch(before), "after": _epoch(after)}),
            **params,
        }
        return self._each(
            lambda blog: client._list(f"blog/{_path(self._key(blog))}/likes", limit, options),
            Posts,
        )


class Posts(_Query):
    """Tumblr posts."""

    def _key(self, item: Item) -> Any:
        return _post_id(item) or None

    def notes(
        self,
        *,
        limit: int | None = None,
        mode: str = "all",
        before_timestamp: int | None = None,
        **params: Any,
    ) -> Query[Item]:
        """The notes on each post, newest first: likes, reblogs and replies.

        A note has a ``type`` (``like``, ``reblog``, ``reply`` or
        ``posted``), a ``timestamp`` and the blog that left it. Replies
        carry ``reply_text``, and reblogs the ``post_id`` of the reblog.
        Tumblr decides how many notes a request returns.

        :param limit: Most notes per post.
        :param mode: ``all``, ``likes``, ``conversation`` (replies and reblogs
            with a comment), ``rollup`` (likes and reblogs) or
            ``reblogs_with_tags``.
        :param before_timestamp: Only notes left before this Unix time, in
            seconds. In ``conversation`` mode Tumblr wants microseconds.
        """
        client = self._client

        def child(post: Item) -> Node[Item]:
            blog = post.get("blog_name") or (post.get("blog") or {}).get("name")
            request = Request(
                "GET",
                f"blog/{_path(blog)}/notes",
                {
                    "id": self._key(post),
                    "mode": mode,
                    "before_timestamp": before_timestamp,
                    **params,
                },
            )
            return Paged(request, client._page, limit)

        return self._each(child, Query)


#: What a checkpoint of :class:`_Tagged` holds.
_TAGGED = frozenset({"request", "index", "count", "seen"})


@dataclass(frozen=True)
class _Tagged(Node[Item]):
    """Follows ``/tagged``, which has no next link.

    Each page asks for posts before the last one of the page it follows.
    Tumblr does not always return a page in time order, so a post older than
    the last one comes back once the cursor reaches its time, on the next
    page or later. The ids and times of such posts are kept, in the
    checkpoint too, until the cursor has gone past them, and those posts are
    not emitted again.
    """

    request: Request
    limit: int | None = None

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        state = _fits(state, "tagged", _TAGGED, "request")
        if state and state.get("done") is True:
            return None
        request: Request | None = self.request
        index = 0
        count = 0
        seen: dict[str, int | None] = {}
        if state:
            request = _restored(state["request"], self.request)
            index = int(state.get("index", 0))
            count = int(state.get("count", 0))
            seen = _seen(state.get("seen"))
        if self.limit is not None and count >= self.limit:
            return state or {"request": _saved(self.request), "index": 0, "count": 0}
        while request is not None:
            response = yield from client._exchange(request)
            posts = _tagged_posts(response)
            ids = [_post_id(post) for post in posts]
            fresh = [position for position, post_id in enumerate(ids) if post_id not in seen]
            # A page with nothing new means the cursor has stopped moving.
            following = _before_last(request, posts) if fresh else None
            carried = _carried(seen, posts, ids, following)
            for place, position in enumerate(fresh):
                if position < index:
                    continue
                count += 1
                if place + 1 < len(fresh):
                    after: State = {
                        "request": _saved(request),
                        "index": fresh[place + 1],
                        "seen": seen,
                    }
                elif following is not None:
                    after = {"request": _saved(following), "index": 0, "seen": carried}
                else:
                    after = DONE
                if after is not DONE and self.limit is not None:
                    after["count"] = count
                yield Emit(posts[position], after)
                if self.limit is not None and count >= self.limit:
                    return None if after is DONE else after
            index = 0
            seen = carried
            request = following
        return None


def _post_id(post: Item) -> str:
    return str(post.get("id_string") or post.get("id") or "")


def _moment(post: Item) -> int | None:
    """Where a post stands in the order ``/tagged`` pages by."""
    # A featured tag is ordered by when each post was featured, not when it was published.
    cursor = post.get("featured_timestamp") or post.get("timestamp")
    try:
        return None if cursor is None else int(cursor)
    except (TypeError, ValueError):
        return None


def _seen(saved: Any) -> dict[str, int | None]:
    """The posts that a checkpoint says not to emit again."""
    if isinstance(saved, dict):
        return {str(post_id): moment for post_id, moment in saved.items()}
    return {str(post_id): None for post_id in saved or ()}


def _carried(
    seen: dict[str, int | None], posts: list[Item], ids: list[str], following: Request | None
) -> dict[str, int | None]:
    """The posts that ``following`` can bring back: those no newer than its cursor.

    A post with no time to go by is kept for one page.
    """
    if following is None:
        return {}
    cursor = int(str(following.params["before"]))
    carried: dict[str, int | None] = {
        post_id: moment
        for post_id, moment in seen.items()
        if moment is not None and moment <= cursor
    }
    for post, post_id in zip(posts, ids, strict=True):
        moment = _moment(post)
        if moment is None or moment <= cursor:
            carried[post_id] = moment
    return carried


def _is_tagged(request: Request) -> bool:
    return urlsplit(request.url).path.rstrip("/").endswith("tagged")


def _tagged_posts(response: Response) -> list[Item]:
    data = _unwrap(response)
    return [post for post in data if isinstance(post, dict)] if isinstance(data, list) else []


def _before_last(request: Request, posts: list[Item]) -> Request | None:
    """The request for the posts before the last of ``posts``, if there can be any."""
    if not posts:
        return None
    moment = _moment(posts[-1])
    if moment is None:
        return None
    try:
        previous = int(str(request.params["before"])) if "before" in request.params else None
    except (TypeError, ValueError):
        return None
    # Going back to the same time or a later one would fetch the same posts for ever.
    if previous is not None and moment >= previous:
        return None
    return request.with_params(before=moment)


def _after_last(request: Request, posts: list[Item]) -> Request | None:
    """The request for the posts after the last of ``posts``, in a list sorted oldest first."""
    try:
        moment = int(posts[-1]["timestamp"])
        previous = int(str(request.params["after"])) if "after" in request.params else None
    except (KeyError, TypeError, ValueError):
        return None
    if previous is not None and moment <= previous:
        return None
    return request.with_params(after=moment, page_number=None, offset=None)


def _unwrap(response: Response) -> Any:
    """The ``response`` member of Tumblr's ``{"meta": ..., "response": ...}`` envelope."""
    body = response.json()
    return body.get("response") if isinstance(body, dict) and "meta" in body else body


def _path(value: Any) -> str:
    return quote(str(value), safe=":.-_~@")


def _blog_name(blog: str) -> str:
    """A blog identifier from a name, a hostname, a ``t:`` UUID or the blog's URL."""
    text = blog.strip()
    if "://" in text:
        parts = urlsplit(text)
        host = parts.netloc.lower()
        if host in ("www.tumblr.com", "tumblr.com"):
            # https://www.tumblr.com/staff, /@staff, /blog/staff and /blog/view/staff
            segments = [segment for segment in parts.path.split("/") if segment]
            if segments[:1] == ["blog"]:
                segments = segments[2:] if segments[1:2] == ["view"] else segments[1:]
            text = segments[0] if segments else ""
        else:
            text = host
    text = text.split("/", 1)[0].lstrip("@")
    if not text:
        raise ConfigurationError(f"{blog!r} does not name a blog")
    return text


def _epoch(value: When) -> int | str | None:
    """A time as Tumblr wants it, in Unix seconds. Naive times are taken as UTC."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = rfc3339(value) or ""
    if text.isdigit():
        return int(text)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp())


def _indexed(name: str, values: Any) -> dict[str, Any]:
    """Tumblr reads a list as ``name[0]=a&name[1]=b``, not as a repeated parameter."""
    items = listify(values)
    if len(items) == 1:
        return {name: items[0]}
    return {f"{name}[{number}]": item for number, item in enumerate(items)}


def _base(name: str) -> str:
    """A parameter's name without the index that Tumblr puts after a list's name."""
    return name.split("[", 1)[0]


def _flatten(params: Mapping[str, Any]) -> dict[str, Any]:
    """Query parameters from a next link, with lists and objects spelled the way Tumblr reads them."""
    flat: dict[str, Any] = {}
    for name, value in params.items():
        if isinstance(value, Mapping):
            flat.update(_flatten({f"{name}[{key}]": item for key, item in value.items()}))
        elif isinstance(value, (list, tuple)):
            flat.update(_flatten({f"{name}[{n}]": item for n, item in enumerate(value)}))
        else:
            flat[name] = value
    return flat


def _post_options(
    npf: bool,
    notes_info: bool = False,
    reblog_info: bool = False,
    filter: str | None = None,
) -> dict[str, Any]:
    if npf and filter is not None:
        raise ConfigurationError("filter only applies to the legacy format: pass npf=False with it")
    return compact(
        {
            "npf": True if npf else None,
            "notes_info": notes_info or None,
            "reblog_info": reblog_info or None,
            "filter": filter,
        }
    )


def _windows(response: Response) -> dict[str, tuple[int, float]]:
    """The hourly and daily allowances a response reports: requests left, seconds to the reset."""
    found: dict[str, tuple[int, float]] = {}
    for window in ("perhour", "perday"):
        try:
            remaining = int(response.headers[f"x-ratelimit-{window}-remaining"])
            reset = float(response.headers[f"x-ratelimit-{window}-reset"])
        except (KeyError, ValueError):
            continue
        found[window] = (remaining, max(0.0, reset))
    return found


class Tumblr(Client):
    """Client for the Tumblr API, version 2.

    :param api_key: The OAuth consumer key of a registered application.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "tumblr"
    title: ClassVar[str] = "Tumblr"
    base_url: ClassVar[str] = "https://api.tumblr.com/v2"
    env: ClassVar[tuple[str, ...]] = ("api_key",)
    # Tumblr's servers drop connections from OpenSSL 3.0 when it offers TLS
    # session tickets, which many Python builds bundle.
    tls_session_tickets: ClassVar[bool] = False

    def __init__(self, api_key: str, **options: Unpack[ClientOptions]) -> None:
        super().__init__(QueryAuth("api_key", api_key), **options)
        # When the daily quota, once seen to be used up, is full again.
        self._quota_back_at = 0.0

    # -- hooks ---------------------------------------------------------------

    def _prepare(self, request: Request) -> Request:
        # The limiter would sit a spent hourly window out. A spent day is not
        # worth waiting for, so no request is sent until it is over.
        left = self._quota_back_at - self._clock()
        if left > 0:
            raise QuotaExceededError(
                "the daily request quota is used up",
                platform=self.name,
                request=request,
                retry_after=left,
            )
        return super()._prepare(request)

    def _page(self, response: Response) -> Page[Item]:
        data = _unwrap(response)
        request = response.request
        if isinstance(data, list):
            items = [item for item in data if isinstance(item, dict)]
            return Page(items, _before_last(request, items) if _is_tagged(request) else None)
        if not isinstance(data, dict):
            return Page([])
        # Search and community timelines keep their list and links one level down.
        timeline = data.get("timeline")
        holder = timeline if isinstance(timeline, dict) else data
        for name in _LISTS:
            found = holder.get(name)
            if isinstance(found, list):
                items = [item for item in found if isinstance(item, dict)]
                following = self._next(request, holder) if items else None
                if following is not None and request.params.get("sort") == "asc":
                    # A list sorted oldest first has a next link when there is
                    # more, but the link leads to an empty page (seen in
                    # December 2026). The time of the last post leads on.
                    following = _after_last(request, items)
                return Page(items, following)
        blog = data.get("blog")
        return Page([blog if isinstance(blog, dict) else data])

    def _paged(self, request: Request, limit: int | None) -> Node[Item]:
        # /tagged can send a post again on a later page, which _Tagged leaves out.
        if _is_tagged(request):
            return _Tagged(request, limit)
        return super()._paged(request, limit)

    @staticmethod
    def _next(request: Request, holder: Mapping[str, Any]) -> Request | None:
        links = holder.get("_links")
        link = links.get("next") if isinstance(links, dict) else None
        if not isinstance(link, dict):
            return None
        params = link.get("query_params")
        if not isinstance(params, dict):
            href = link.get("href")
            if not isinstance(href, str):
                return None
            params = dict(parse_qsl(urlsplit(href).query, keep_blank_values=True))
        # The link of a list of posts repeats every parameter of the request
        # and adds the cursor, but those in Tumblr's documentation name only
        # the cursor. What the request asked for, apart from where to start,
        # carries over unless the link says otherwise. The link names no key
        # today, and must not put one into a request if it ever does.
        params = {name: value for name, value in params.items() if name != "api_key"}
        following = _flatten(params)
        named = {_base(name) for name in following} | _PLACES
        kept = {name: value for name, value in request.params.items() if _base(name) not in named}
        return request.replace(params={**kept, **following})

    def _blog_page(self, response: Response) -> Page[Item]:
        data = _unwrap(response)
        blog = data.get("blog") if isinstance(data, dict) else None
        if not isinstance(blog, dict):
            raise self._fail(response, NotFoundError, message="no such blog")
        return Page([blog])

    def _post_page(self, response: Response) -> Page[Item]:
        posts = self._page(response).items
        if not posts:
            raise self._fail(response, NotFoundError, message="no such post")
        return Page(posts[:1])

    def _rate_limit(self, response: Response) -> RateLimit | None:
        windows = _windows(response)
        if not windows:
            return None
        day = windows.get("perday")
        if day is not None and day[0] <= 0:
            self._quota_back_at = self._clock() + day[1]
        spent = [window for window in windows.values() if window[0] <= 0]
        if spent:
            remaining, reset = max(spent, key=lambda window: window[1])
        else:
            remaining, reset = min(windows.values(), key=lambda window: window[0])
        return RateLimit(remaining, reset)

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        body = response.json_or_none()
        meta = body.get("meta") if isinstance(body, dict) else None
        message = str(meta.get("msg") or "") if isinstance(meta, dict) else ""
        code, detail = _error_detail(body)
        windows = _windows(response)
        if response.status == 429:
            day = windows.get("perday")
            hour = windows.get("perhour")
            if day is not None and day[0] <= 0:
                return self._fail(response, QuotaExceededError, message=message, retry_after=day[1])
            if hour is not None and hour[0] <= 0:
                return self._fail(response, RateLimitError, message=message, retry_after=hour[1])
            # Neither allowance is used up: a limit per address or per endpoint,
            # which has no headers. They are counted by the minute.
            wait = self._retry_after(response) or 60.0
            return self._fail(response, RateLimitError, message=message, retry_after=wait)
        if response.status == 401 and (code == _LOGIN_REQUIRED or windows):
            # Tumblr only reports the allowances of a key it accepted, so this
            # key is fine and the route wants a logged-in user. A bad key gets
            # the same status and body without those headers.
            detail = detail or "this endpoint needs a user's OAuth token, not an API key"
            return self._fail(response, ForbiddenError, message=f"{message}: {detail}", code=code)
        if detail:
            message = f"{message}: {detail}" if message else detail
        return self._fail(response, message=message, code=code)

    # -- building blocks -----------------------------------------------------

    def _list(self, path: str, limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        """A node for an endpoint that takes ``limit`` and answers with a next link."""
        request = Request("GET", path, {"limit": self._page_size(limit, PAGE), **params})
        return Paged(request, self._page, limit)

    # -- starting points -----------------------------------------------------

    def blog(self, name: str, *, fields: Many = None, **params: Any) -> Blogs:
        """One blog's information: title, description, post count, avatar and theme.

        Edges such as ``.posts()`` go straight to their own request without
        fetching the blog first.

        :param name: The blog's name (``staff``), its hostname
            (``staff.tumblr.com`` or a custom domain), its ``t:...`` UUID or
            its URL.
        :param fields: Only these fields of the blog, for a smaller response.
        :raises NotFoundError: When iterated, if there is no such blog.
        """
        identifier = _blog_name(name)
        options = {"fields[blogs]": ",".join(listify(fields)) or None, **params}
        query = Blogs(
            self, Paged(Request("GET", f"blog/{_path(identifier)}/info", options), self._blog_page)
        )
        query._known = Fixed([{"name": identifier}])
        return query

    def post(
        self,
        blog: str,
        id: int | str,
        *,
        npf: bool = True,
        notes_info: bool = False,
        reblog_info: bool = False,
        filter: str | None = None,
        **params: Any,
    ) -> Posts:
        """One post of a blog, by its id.

        ``.notes()`` goes straight to the notes without fetching the post.
        The format parameters are those of :meth:`Blogs.posts`.

        :param blog: The blog, named as for :meth:`blog`.
        :param id: The post's id, the number in its URL.
        :raises NotFoundError: When iterated, if there is no such post.
        """
        identifier = _blog_name(blog)
        options = {"id": id, **_post_options(npf, notes_info, reblog_info, filter), **params}
        query = Posts(
            self, Paged(Request("GET", f"blog/{_path(identifier)}/posts", options), self._post_page)
        )
        query._known = Fixed([{"blog_name": identifier, "id_string": str(id)}])
        return query

    def tagged(
        self,
        tag: str,
        *,
        limit: int | None = None,
        before: When = None,
        npf: bool = True,
        filter: str | None = None,
        **params: Any,
    ) -> Posts:
        """Posts from all of Tumblr with a tag, newest first.

        Tumblr gives only part of what its own tag pages show, and not always
        in order. A tag that Tumblr features (``gif``, for one) returns its
        featured posts instead, which can be years old; those are ordered by
        ``featured_timestamp``.

        :param limit: Most posts to return.
        :param before: Only posts published (or featured) before this time.
        :param npf: Return the Neue Post Format. False returns the legacy format.
        :param filter: With ``npf=False``, ``text`` or ``raw`` instead of HTML.
        """
        options = {
            "tag": tag,
            "before": _epoch(before),
            "limit": self._page_size(limit, PAGE),
            **_post_options(npf, filter=filter),
            **params,
        }
        return Posts(self, _Tagged(Request("GET", "tagged", options), limit))


def _error_detail(body: Any) -> tuple[int | str | None, str]:
    """What an error body says beyond its status, if it says anything real.

    Errors with code 0 carry a joke phrase picked at random ("Tumblr went
    thud. Try again."), which explains nothing and is left out.
    """
    if not isinstance(body, dict):
        return None, ""
    errors = body.get("errors")
    real = [
        error
        for error in (errors if isinstance(errors, list) else [])
        if isinstance(error, dict) and error.get("code")
    ]
    if real:
        details = [str(error.get("detail") or error.get("title") or "") for error in real]
        return real[0]["code"], "; ".join(detail for detail in details if detail)
    said = body.get("response")
    return None, said if isinstance(said, str) else ""
