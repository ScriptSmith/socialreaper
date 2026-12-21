"""Hacker News, through its two public read APIs.

The official API (https://github.com/HackerNews/API), served by Firebase, has
every story, comment, job and poll as an *item* with a numeric id, the
profile of every user who has posted, and the lists behind the front page,
"new", "best", Ask HN, Show HN and jobs. It returns one item per request and
cannot search. The search API that Algolia runs at https://hn.algolia.com adds
full-text search, filters by kind, author, date, points and comment count,
and a whole comment thread in one request. Neither needs credentials.

::

    hn = HackerNews()
    for comment in hn.top(limit=10).comments(limit=50):
        print(comment.get("by"), comment.get("text"))
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Unpack
from urllib.parse import quote, urlsplit

from ..client import Client, ClientOptions
from ..exceptions import ApiError, ConfigurationError, NotFoundError, RateLimitError
from ..http import Request, Response
from ..query import (
    DONE,
    Concat,
    Emit,
    Fixed,
    Item,
    Limited,
    Nested,
    Node,
    Page,
    Paged,
    Query,
    _fits,
    _restored,
    _saved,
)
from ..util import listify, unique

if TYPE_CHECKING:
    from ..query import Flow, State

__all__ = ["HackerNews"]

When = datetime | date | int | float | str | None
Ids = int | str | Iterable[int | str]

#: The search API.
SEARCH_URL = "https://hn.algolia.com/api/v1"
#: Most hits in one page of search results, and most hits one search returns in all.
HITS = 1000
#: Least seconds between requests to the search API, which allows 10,000 an
#: hour from one IP address.
SEARCH_INTERVAL = 0.36
#: Seconds to wait when the search API throttles without saying how long. Its
#: limit counts the last hour, so some room comes back every minute.
SEARCH_BACKOFF = 60.0
#: Items taken together when looking up their authors, so that an author who
#: posted several of them costs one request.
BATCH = 100

# The first segment of every path that belongs to the search API.
_SEARCH_PATHS = frozenset({"search", "search_by_date", "items", "users"})
_TITLE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_WINDOW = re.compile(r"created_at_i<=\d+")

# The keys in the checkpoints of the two nodes below.
_WALK = frozenset({"stack", "count"})
_BY_DATE = frozenset({"request", "index", "count", "second", "given"})


class _Query(Query[Item]):
    _client: HackerNews


class Items(_Query):
    """Items: stories, comments, jobs, polls and poll options.

    Items from the official API have the fields it documents: ``id``,
    ``type``, ``by``, ``time``, ``text``, ``kids`` and so on. Search results
    and the comments of :meth:`thread` come from the search API and have its
    fields instead: ``objectID`` or ``id``, ``author``, ``created_at_i``, and
    others. Every edge works from either kind.
    """

    def _key(self, item: Item) -> Any:
        return _item_id(item)

    def comments(self, *, limit: int | None = None, direct: bool = False, **params: Any) -> Items:
        """Every comment under each item, in the order Hacker News shows them.

        The comments come from the official API, one request each, depth
        first: a comment, then the replies under it, then the next comment.
        Dead and deleted comments are included as the API returns them, with
        ``dead`` or ``deleted`` set to true; a deleted one has no ``by`` or
        ``text``. Replies to a deleted comment are still collected. For a
        long thread, :meth:`thread` is much faster.

        :param limit: Most comments per item. The requests stop there too.
        :param direct: Only the replies to the item itself, without the replies to those.
        """
        return self._each(lambda item: _Walk(item, limit, direct, params), Items)

    def thread(self, *, limit: int | None = None, **params: Any) -> Items:
        """Every comment under each item, from the search API in one request per item.

        Compared with :meth:`comments`, the search API leaves out dead and
        deleted comments, orders replies oldest first instead of as Hacker
        News ranks them, and can lag a little behind the site. The comments
        come depth first and have the search API's fields: ``id``,
        ``author``, ``text``, ``created_at_i``, ``parent_id`` and
        ``story_id``. Their ``children`` are the ids of their replies, which
        follow as comments of their own.

        An item the search API does not have, such as a dead story, has no
        comments here.

        :param limit: Most comments per item.
        """
        client = self._client
        return self._each(
            lambda item: client._thread(self._key(item), limit, params),
            Items,
            skip=(NotFoundError,),
        )

    def authors(self, **params: Any) -> Users:
        """The profile of the user who posted each item.

        Each author is looked up once for every 100 items. Deleted items have
        no author and are passed over.
        """
        client = self._client

        def child(items: list[Item]) -> Node[Item]:
            names = unique(name for name in map(_author, items) if name)
            return Concat([client._found(f"user/{_segment(name)}.json", params) for name in names])

        return self._each(child, Users, batch=BATCH)


class Users(_Query):
    """User profiles from the official API.

    A profile has the username in ``id``, ``created``, ``karma``, ``about``
    (HTML) and, under ``submitted``, the ids of everything the user has
    posted, newest first.
    """

    def submissions(self, *, limit: int | None = None, **params: Any) -> Items:
        """What each user has posted, newest first: stories, comments, polls and jobs.

        Fetched from the official API one request per item, dead and deleted
        items included. For only stories or only comments, or a date range,
        :meth:`HackerNews.search` with ``author=`` is quicker.

        :param limit: Most items per user. The requests stop there too.
        """
        client = self._client
        return self._each(
            lambda user: client._items(Fixed(list(user.get("submitted") or [])), limit, params),
            Items,
        )


@dataclass(frozen=True)
class _Walk(Node[Item]):
    """The comments under one item, from the official API, depth first in display order.

    One request per comment. The checkpoint holds the ids still to visit, so
    resuming repeats no request.
    """

    root: Item
    limit: int | None = None
    direct: bool = False
    params: Mapping[str, Any] = field(default_factory=dict)

    def _request(self, id: Any) -> Request:
        return Request("GET", f"item/{_segment(id)}.json", self.params)

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        state = _fits(state, "comments", _WALK, "stack")
        if state and state.get("done"):
            return None
        if self.limit is not None and self.limit <= 0:
            return state or {"stack": None, "count": 0}
        if state and state["stack"] is not None:
            stack = list(state["stack"])
            count = int(state.get("count", 0))
        else:
            if _official(self.root):
                kids = self.root.get("kids")
            else:
                # A search result. Only the official API has the replies in display order.
                response = yield from client._exchange(self._request(_item_id(self.root)))
                body = response.json()
                kids = body.get("kids") if isinstance(body, dict) else None
            stack = list(reversed(kids or []))
            count = 0
        if self.limit is not None and count >= self.limit:
            return {"stack": stack, "count": count} if stack else None
        while stack:
            response = yield from client._exchange(self._request(stack.pop()))
            item = response.json()
            if not isinstance(item, dict):
                continue
            if not self.direct:
                stack.extend(reversed(item.get("kids") or []))
            count += 1
            after: State = {"stack": list(stack), "count": count} if stack else DONE
            yield Emit(item, after)
            if after is DONE:
                return None
            if self.limit is not None and count >= self.limit:
                return after
        return None


@dataclass(frozen=True)
class _ByDate(Node[Item]):
    """A search sorted by date, which carries on past the cap as new searches.

    Pages as :class:`~socialreaper.query.Paged` does. A search past the cap
    starts again at the second of the last hit, so it can give hits from that
    second that came before the cap, on an earlier page. The checkpoint holds
    the ids given from the latest second, and those are left out.
    """

    request: Request
    limit: int | None = None

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        state = _fits(state, "date-sorted search", _BY_DATE, "request")
        if state and state.get("done"):
            return None
        request: Request | None = self.request
        index = count = 0
        second: Any = None
        given: list[Any] = []
        if state:
            request = _restored(state["request"], self.request)
            index = int(state.get("index", 0))
            count = int(state.get("count", 0))
            second, given = state.get("second"), list(state.get("given") or [])
        if self.limit is not None and count >= self.limit:
            return state or {"request": _saved(self.request), "index": 0, "count": 0}
        while request is not None:
            response = yield from client._exchange(request)
            page = client._page(response)
            following = page.next if page.next != request else None
            for position in range(index, len(page.items)):
                hit = page.items[position]
                when, key = hit.get("created_at_i"), _item_id(hit)
                if when == second and key in given:
                    continue
                if when == second:
                    given.append(key)
                else:
                    second, given = when, [key]
                count += 1
                where: Request | None = None
                if position + 1 < len(page.items):
                    where, start = request, position + 1
                elif following is not None:
                    where, start = following, 0
                after: State = DONE
                if where is not None:
                    after = {
                        "request": _saved(where),
                        "index": start,
                        "count": count,
                        "second": second,
                        "given": list(given),
                    }
                yield Emit(hit, after)
                if self.limit is not None and count >= self.limit:
                    return None if after is DONE else after
            index = 0
            request = following
        return None


def _official(item: Any) -> bool:
    """Whether an item came from the official API rather than the search API."""
    return isinstance(item, dict) and "objectID" not in item and "created_at_i" not in item


def _item_id(item: Any) -> Any:
    """An item's id as a number: ``id`` from either API, ``objectID`` in search results."""
    if not isinstance(item, dict):
        return item
    value = item.get("id", item.get("objectID"))
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _author(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    return item.get("by") or item.get("author")


def _segment(value: Any) -> str:
    """A value made safe to use as one segment of a URL path."""
    return quote(str(value), safe="")


def _number(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _epoch(value: When) -> int | None:
    """A time as the search API filters on it: whole seconds since 1970."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ConfigurationError(f"{value!r} is not a time")
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
        try:
            value = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ConfigurationError(f"{text!r} is not a time") from exc
    elif not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


def _conditions(value: Any) -> list[str]:
    """The conditions in a ``numericFilters`` value, a string or a list of them."""
    return [
        part.strip() for text in listify(value) for part in str(text).split(",") if part.strip()
    ]


def _by_date(request: Request) -> bool:
    return urlsplit(request.url).path.rstrip("/").endswith("search_by_date")


def _older(request: Request, hits: list[Item]) -> Page[Item]:
    """The last page before the cap, and a new search for what is older than it.

    The cap may cut the second of the last hit in two, so the hits from that
    second are left out here and come first in the next search.
    """
    last = hits[-1].get("created_at_i")
    if not isinstance(last, int):
        return Page(hits)
    current = _conditions(request.params.get("numericFilters"))
    bound = f"created_at_i<={last}"
    if bound in current:
        # A whole search's worth of hits in one second: move on without the rest of it.
        bound, kept = f"created_at_i<{last}", hits
    else:
        kept = [hit for hit in hits if hit.get("created_at_i") != last]
    conditions = [condition for condition in current if not _WINDOW.fullmatch(condition)]
    following = request.with_params(page=None, numericFilters=",".join([*conditions, bound]))
    return Page(kept, following)


def _flatten(tree: Any) -> list[Item]:
    """The comments of a thread from the search API, depth first, with ``children`` as ids."""
    if not isinstance(tree, dict):
        return []
    comments: list[Item] = []
    stack = list(reversed(tree.get("children") or []))
    while stack:
        node = stack.pop()
        children = node.get("children") or []
        comments.append({**node, "children": [child.get("id") for child in children]})
        stack.extend(reversed(children))
    return comments


def _message(response: Response) -> str:
    body = response.json_or_none()
    if isinstance(body, dict):
        return str(body.get("message") or body.get("error") or "")
    # The search API's own error pages are HTML.
    title = _TITLE.search(response.text)
    return title.group(1).strip() if title else response.text.strip()[:200]


class HackerNews(Client):
    """Client for Hacker News: the official API and the search API.

    Paths given to :meth:`fetch` and :meth:`paginate` go to the search API
    when they start with ``search``, ``search_by_date``, ``items`` or
    ``users``, and to the official API otherwise, with ``.json`` added if it
    is missing: ``hn.fetch("maxitem")``, ``hn.fetch("items/8863")``.

    :param search_interval: Least seconds between requests to the search
        API. The default keeps one client under that API's limit of 10,000
        requests an hour from an IP address. The official API has no limit,
        and its requests are not held back by this.
    :param options: See :class:`~socialreaper.ClientOptions`. ``base_url``
        replaces the official API's address.
    """

    name: ClassVar[str] = "hackernews"
    title: ClassVar[str] = "Hacker News"
    base_url: ClassVar[str] = "https://hacker-news.firebaseio.com/v0"
    env: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self, *, search_interval: float = SEARCH_INTERVAL, **options: Unpack[ClientOptions]
    ) -> None:
        super().__init__(None, **options)
        self._search_host = urlsplit(SEARCH_URL).netloc
        self.search_interval = search_interval

    @property
    def search_interval(self) -> float:
        """Least seconds between the starts of two requests to the search API."""
        return self._search_interval

    @search_interval.setter
    def search_interval(self, seconds: float) -> None:
        self._search_interval = seconds
        # Each search request reserves its slot, so searches running together
        # on one client share the pace, and the official API is not slowed.
        self._limiter.space(self._search_host, seconds)

    # -- hooks ---------------------------------------------------------------

    def _prepare(self, request: Request) -> Request:
        if request.url.startswith(("http://", "https://")):
            return request
        path = request.url.lstrip("/")
        if path.split("/", 1)[0] in _SEARCH_PATHS:
            return request.replace(url=f"{SEARCH_URL}/{path}")
        if not path.endswith(".json"):
            path += ".json"
        return request.replace(url=f"{self._base_url}/{path}")

    def _bucket(self, request: Request) -> str:
        # The two APIs are separate services with separate limits.
        return urlsplit(self._prepare(request).url).netloc.lower()

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if isinstance(body, list):
            # A list of ids from the official API.
            return Page(body)
        if not isinstance(body, dict):
            # The official API answers null for an item or user that does not exist.
            return Page([] if body is None else [body])
        hits = body.get("hits")
        if isinstance(hits, list):
            return self._hits(response.request, body, hits)
        return Page([body])

    def _paged(self, request: Request, limit: int | None) -> Node[Item]:
        # A search by date carries on past the cap as a new search, which
        # can give hits again that _ByDate leaves out.
        if _by_date(request):
            return _ByDate(request, limit)
        return super()._paged(request, limit)

    def _hits(self, request: Request, body: dict[str, Any], hits: list[Item]) -> Page[Item]:
        if not hits:
            return Page([])
        page = _number(body.get("page"))
        size = _number(body.get("hitsPerPage")) or len(hits)
        if page * size + len(hits) < HITS:
            more = page + 1 < _number(body.get("nbPages"))
            return Page(hits, request.with_params(page=page + 1) if more else None)
        # A search stops at 1,000 hits. Sorted by date, it can carry on as a
        # new search for what is older than the last hit.
        if not _by_date(request) or _number(body.get("nbHits")) <= HITS:
            return Page(hits)
        return _older(request, hits)

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        message = _message(response)
        if response.status == 401:
            # The official API's answer to a path outside the published ones.
            # There are no credentials that could change it.
            return self._fail(response, NotFoundError, message=message)
        if response.status == 429:
            wait = self._retry_after(response)
            if wait is None and self._bucket(response.request) == self._search_host:
                wait = SEARCH_BACKOFF
            return self._fail(response, RateLimitError, message=message, retry_after=wait)
        return self._fail(response, message=message)

    # -- building blocks -----------------------------------------------------

    def _found(self, path: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object of the official API, or nothing if it answers null."""
        return Paged(Request("GET", path, params), self._page)

    def _one(self, path: str, what: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object that must exist. The official API answers null if not."""

        def parse(response: Response) -> Page[Item]:
            body = response.json()
            if body is None:
                raise self._fail(response, NotFoundError, message=f"no such {what}")
            return Page([body])

        return Paged(Request("GET", path, params), parse)

    def _items(self, ids: Node[Any], limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        """The items whose ids ``ids`` yields, one request each. Missing ones are left out."""
        node: Node[Item] = Nested(ids, lambda id: self._found(f"item/{_segment(id)}.json", params))
        return node if limit is None else Limited(node, limit)

    def _listing(self, name: str, limit: int | None, params: Mapping[str, Any]) -> Items:
        ids = Paged(Request("GET", f"{name}.json", params), self._page)
        return Items(self, self._items(ids, limit, {}))

    def _thread(self, id: Any, limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        def parse(response: Response) -> Page[Item]:
            return Page(_flatten(response.json()))

        return Paged(Request("GET", f"items/{_segment(id)}", params), parse, limit)

    # -- starting points -----------------------------------------------------

    def top(self, *, limit: int | None = None, **params: Any) -> Items:
        """The stories on the front page and the pages after it, in order, up to 500.

        Job ads appear among them as items of type ``job``.

        :param limit: Most stories to return. Each costs a request, and the requests stop there.
        """
        return self._listing("topstories", limit, params)

    def new(self, *, limit: int | None = None, **params: Any) -> Items:
        """The newest stories, newest first, up to 500.

        :param limit: Most stories to return.
        """
        return self._listing("newstories", limit, params)

    def best(self, *, limit: int | None = None, **params: Any) -> Items:
        """The stories on the "best" page, the highest voted of recent days, up to 200.

        :param limit: Most stories to return.
        """
        return self._listing("beststories", limit, params)

    def ask(self, *, limit: int | None = None, **params: Any) -> Items:
        """The Ask HN stories on the "ask" page, up to 200.

        :param limit: Most stories to return.
        """
        return self._listing("askstories", limit, params)

    def show(self, *, limit: int | None = None, **params: Any) -> Items:
        """The Show HN stories on the "show" page, up to 200.

        :param limit: Most stories to return.
        """
        return self._listing("showstories", limit, params)

    def jobs(self, *, limit: int | None = None, **params: Any) -> Items:
        """The job ads on the "jobs" page, newest first, up to 200.

        :param limit: Most job ads to return.
        """
        return self._listing("jobstories", limit, params)

    def item(self, id: int | str, **params: Any) -> Items:
        """One item by id: a story, comment, job, poll or poll option.

        A dead or deleted item comes as the API returns it, with ``dead`` or
        ``deleted`` set to true.

        :raises NotFoundError: When iterated, if there is no such item.
        """
        return Items(self, self._one(f"item/{_segment(id)}.json", "item", params))

    def items(self, ids: Ids, **params: Any) -> Items:
        """Several items by id, one request each. Ids with no item are left out."""
        return Items(self, self._items(Fixed(unique(listify(ids))), None, params))

    def user(self, name: str, **params: Any) -> Users:
        """One user's profile, by username. Usernames are case-sensitive.

        Only users who have posted something have a profile.

        :raises NotFoundError: When iterated, if there is no such user.
        """
        return Users(self, self._one(f"user/{_segment(name)}.json", "user", params))

    def search(
        self,
        query: str | None = None,
        *,
        sort: str = "relevance",
        tags: str | Iterable[str] | None = None,
        author: str | None = None,
        story: int | str | None = None,
        since: When = None,
        until: When = None,
        min_points: int | None = None,
        min_comments: int | None = None,
        numeric_filters: str | Iterable[str] | None = None,
        limit: int | None = None,
        **params: Any,
    ) -> Items:
        """Items that match a search, from the search API.

        Results have the search API's fields: ``objectID`` (the item's id, as
        text), ``author``, ``title``, ``url``, ``points``, ``num_comments``,
        ``story_text`` or ``comment_text``, ``created_at_i`` and ``_tags``.
        Dead and deleted items are not in the index.

        One search returns 1,000 hits at most. Sorted by date, the client
        carries on past that with a new search for what is older than the
        last hit, so that a search can collect everything in a period. A
        search by relevance stops at 1,000; split it into periods with
        ``since`` and ``until`` to get more.

        Times are a ``datetime``, a ``date``, an ISO 8601 string or seconds
        since 1970.

        :param query: Words to look for in titles, text, URLs and authors.
            Without it, every item that passes the filters.
        :param sort: ``relevance`` (best match first, then points and
            comments) or ``date`` (newest first).
        :param tags: Only items with all of these tags: ``story``,
            ``comment``, ``poll``, ``pollopt``, ``job``, ``ask_hn``,
            ``show_hn`` or ``front_page``. A string is passed as it is, so
            ``"(story,poll)"`` means either.
        :param author: Only items posted by this user.
        :param story: Only items under the story with this id: its comments.
        :param since: Only items posted at or after this time.
        :param until: Only items posted before this time.
        :param min_points: Only items with at least this many points.
        :param min_comments: Only stories with at least this many comments.
        :param numeric_filters: More conditions on ``created_at_i``,
            ``points`` or ``num_comments``, such as ``"points<10"``.
        :param limit: Most items to return.
        """
        if sort not in ("relevance", "date"):
            raise ConfigurationError('sort must be "relevance" or "date"')
        labels = [tags] if isinstance(tags, str) else list(tags or ())
        if author:
            labels.append(f"author_{author}")
        if story is not None:
            labels.append(f"story_{story}")
        conditions = _conditions(numeric_filters)
        for name, operator, value in (
            ("created_at_i", ">=", _epoch(since)),
            ("created_at_i", "<", _epoch(until)),
            ("points", ">=", min_points),
            ("num_comments", ">=", min_comments),
        ):
            if value is not None:
                conditions.append(f"{name}{operator}{value}")
        options = {
            "query": query,
            "tags": ",".join(labels) or None,
            "numericFilters": ",".join(conditions) or None,
            "hitsPerPage": self._page_size(limit, HITS),
            **params,
        }
        if sort == "date":
            return Items(self, _ByDate(Request("GET", "search_by_date", options), limit))
        return Items(self, Paged(Request("GET", "search", options), self._page, limit))
