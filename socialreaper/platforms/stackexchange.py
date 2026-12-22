"""Stack Exchange: Stack Overflow and the other question-and-answer sites.

Reads public data through version 2.3 of the Stack Exchange API: questions,
answers, comments, revisions, users, tags, search and the list of sites. It
works without credentials, at 300 requests a day for each IP address and 25
pages for each query. A key from an application registered on Stack Apps
(free; see https://stackapps.com/help/api-authentication) raises that to
10,000 requests a day and lifts the page limit.

::

    se = StackExchange(site="stackoverflow", key="...")
    for answer in se.questions(tagged="python", sort="votes", limit=20).answers():
        print(answer["question_id"], answer["score"])
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, ClassVar, Self, TypeVar, Unpack
from urllib.parse import quote

from ..auth import QueryAuth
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
    ServerError,
)
from ..http import Request, Response
from ..query import (
    DONE,
    Emit,
    Fixed,
    Flow,
    Item,
    Limited,
    Node,
    Page,
    Paged,
    Query,
    State,
    _fits,
    _is_done,
    advance,
)
from ..ratelimit import RateLimit
from ..util import compact, listify, unique

__all__ = ["StackExchange"]

log = logging.getLogger("socialreaper")

When = datetime | date | int | float | str | None
Bound = datetime | date | int | float | str | None
Many = str | Iterable[str] | None
Ids = int | str | Iterable[int | str] | None

Q = TypeVar("Q", bound=Query[Any])
S = TypeVar("S", bound="_Query")

#: Most ids the API takes in one request, and its largest page.
BATCH = 100

#: The daily quota of requests without a key. With a key, it means the key was ignored.
ANONYMOUS_QUOTA = 300

#: Seconds added to a ``backoff``. Users of the API report that waiting exactly
#: as long as it says is sometimes still counted as a violation.
BACKOFF_MARGIN = 1.0

#: Methods that span the whole network and take no ``site``.
_NETWORK = frozenset(
    {"sites", "errors", "filters", "access-tokens", "apps", "inbox", "notifications"}
)
_NETWORK_EDGES = frozenset({"associated", "merges", "achievements", "network-activity"})

_ERRORS: dict[int, type[ApiError]] = {
    400: BadRequestError,  # bad_parameter
    401: AuthenticationError,  # access_token_required
    402: AuthenticationError,  # invalid_access_token
    403: ForbiddenError,  # access_denied
    404: NotFoundError,  # no_method
    405: AuthenticationError,  # key_required
    406: AuthenticationError,  # access_token_compromised
    407: BadRequestError,  # write_failed
    409: BadRequestError,  # duplicate_request
    500: ServerError,  # internal_error
    502: RateLimitError,  # throttle_violation
    503: ServerError,  # temporarily_unavailable
}

#: Sorts whose ``min`` and ``max`` are times.
_DATE_SORTS = frozenset({"activity", "creation", "modified", "awarded"})

#: Parameters that leave out some of the objects asked for by id.
_NARROWING = ("fromdate", "todate", "min", "max")

_IDS = re.compile(r"-?\d+(;-?\d+)*")
_SECONDS = re.compile(r"(\d+) seconds?")


class _Query(Query[Item]):
    _client: StackExchange
    #: The site the items came from, which their edges have to ask as well.
    _site: str = ""

    def _copy(self, node: Node[Any]) -> Self:
        query = super()._copy(node)
        query._site = self._site
        return query


class Questions(_Query):
    """Questions. Also what the searches return."""

    def _key(self, item: Item) -> Any:
        return item.get("question_id")

    def answers(
        self,
        *,
        limit: int | None = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Answers:
        """The answers to each question.

        Without a ``limit``, the answers to as many as 100 questions come
        from one request, ordered by ``sort`` across all of them. Each answer
        names its question in ``question_id``.

        :param limit: Most answers per question. With a limit, every question
            costs a request of its own.
        :param sort: ``activity``, ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only answers posted at or after this time.
        :param todate: Only answers posted at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "questions/{ids}/answers", Answers, limit, options)

    def comments(
        self,
        *,
        limit: int | None = None,
        sort: str = "creation",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Query[Item]:
        """The comments on each question, not those on its answers.

        Batched like :meth:`answers`. Each comment names its question in
        ``post_id``.

        :param limit: Most comments per question.
        :param sort: ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only comments posted at or after this time.
        :param todate: Only comments posted at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "questions/{ids}/comments", Query, limit, options)

    def revisions(
        self,
        *,
        limit: int | None = None,
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Query[Item]:
        """The edit history of each question, newest revision first.

        :param limit: Most revisions per question.
        :param fromdate: Only revisions made at or after this time.
        :param todate: Only revisions made at or before this time.
        """
        return _revisions(self, limit, fromdate, todate, params)


class Answers(_Query):
    """Answers."""

    def _key(self, item: Item) -> Any:
        return item.get("answer_id")

    def comments(
        self,
        *,
        limit: int | None = None,
        sort: str = "creation",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Query[Item]:
        """The comments on each answer.

        Batched like :meth:`Questions.answers`. Each comment names its answer
        in ``post_id``.

        :param limit: Most comments per answer.
        :param sort: ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only comments posted at or after this time.
        :param todate: Only comments posted at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "answers/{ids}/comments", Query, limit, options)

    def revisions(
        self,
        *,
        limit: int | None = None,
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Query[Item]:
        """The edit history of each answer, newest revision first.

        :param limit: Most revisions per answer.
        :param fromdate: Only revisions made at or after this time.
        :param todate: Only revisions made at or before this time.
        """
        return _revisions(self, limit, fromdate, todate, params)


class Users(_Query):
    """Users of one site. The same person has a different id on each site."""

    def _key(self, item: Item) -> Any:
        return item.get("user_id")

    def questions(
        self,
        *,
        limit: int | None = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Questions:
        """The questions each user asked.

        Batched like :meth:`Questions.answers`. Each question names its user
        in ``owner``.

        :param limit: Most questions per user.
        :param sort: ``activity``, ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only questions asked at or after this time.
        :param todate: Only questions asked at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "users/{ids}/questions", Questions, limit, options)

    def answers(
        self,
        *,
        limit: int | None = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Answers:
        """The answers each user posted.

        Batched like :meth:`Questions.answers`. Each answer names its user in
        ``owner``.

        :param limit: Most answers per user.
        :param sort: ``activity``, ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only answers posted at or after this time.
        :param todate: Only answers posted at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "users/{ids}/answers", Answers, limit, options)

    def comments(
        self,
        *,
        limit: int | None = None,
        sort: str = "creation",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Query[Item]:
        """The comments each user posted.

        Batched like :meth:`Questions.answers`. Each comment names its user
        in ``owner``.

        :param limit: Most comments per user.
        :param sort: ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only comments posted at or after this time.
        :param todate: Only comments posted at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "users/{ids}/comments", Query, limit, options)

    def badges(
        self,
        *,
        limit: int | None = None,
        sort: str = "rank",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        **params: Any,
    ) -> Query[Item]:
        """The badges each user has earned.

        Batched like :meth:`Questions.answers`. Each badge names its user in
        ``user``.

        :param limit: Most badges per user.
        :param sort: ``rank``, ``name``, ``type`` or ``awarded``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: With ``sort="awarded"``, only badges earned at or after this time.
        :param todate: With ``sort="awarded"``, only badges earned at or before this time.
        """
        options = {**_window(sort, order, fromdate, todate), **params}
        return _edge(self, "users/{ids}/badges", Query, limit, options)

    def tags(
        self,
        *,
        limit: int | None = None,
        sort: str = "popular",
        order: str = "desc",
        **params: Any,
    ) -> Query[Item]:
        """The tags each user has been active in.

        Batched like :meth:`Questions.answers`. Each tag names its user in
        ``user_id``, and ``count`` is how many of the user's posts carry it.

        :param limit: Most tags per user.
        :param sort: ``popular``, ``activity`` or ``name``.
        :param order: ``desc`` or ``asc``.
        """
        options = {**_window(sort, order), **params}
        return _edge(self, "users/{ids}/tags", Query, limit, options)


def _edge(query: _Query, path: str, cls: type[Q], limit: int | None, params: dict[str, Any]) -> Q:
    """The edge at ``path``, which has ``{ids}`` where the parents' ids go."""
    client, site = query._client, query._site

    def child(parents: Item | list[Item]) -> Node[Item]:
        ids = unique(query._key(parent) for parent in listify(parents))
        ids = [value for value in ids if value is not None]
        if not ids:
            return Fixed([])
        return client._list(path.format(ids=_segment(ids)), limit, site, params)

    # One request for many parents returns a single list sorted across all of
    # them, which cannot be cut to so many per parent.
    edge = query._each(child, cls, batch=BATCH if limit is None else None)
    if isinstance(edge, _Query):
        edge._site = site
    return edge


#: What a checkpoint of :class:`_Lookup` holds.
_LOOKUP = frozenset({"start", "end", "inner"})


@dataclass(frozen=True)
class _Lookup(Node[Item]):
    """Objects by id, ``size`` ids to a request.

    A checkpoint inside a request holds where that request's ids start and
    end among ``ids``, so that a run with another page size finishes that
    request before it splits the rest its own way.
    """

    ids: Sequence[Any]
    size: int
    request: Callable[[Sequence[Any]], Node[Item]]

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        state = _fits(state, "lookup", _LOOKUP, "start")
        if _is_done(state):
            return None
        start = int(state["start"]) if state else 0
        inner: State | None = state.get("inner") if state else None
        end = int(state["end"]) if state and inner is not None else 0
        while start < len(self.ids):
            if inner is None:
                end = min(start + self.size, len(self.ids))
            items = self.request(self.ids[start:end]).flow(client, inner)
            inner = None
            while True:
                emit = yield from advance(items)
                if emit is None:
                    break
                if not _is_done(emit.state):
                    after: State = {"start": start, "end": end, "inner": emit.state}
                elif end < len(self.ids):
                    after = {"start": end}
                else:
                    after = DONE
                yield Emit(emit.value, after)
            start = end
        return None


def _revisions(
    query: _Query, limit: int | None, fromdate: When, todate: When, params: dict[str, Any]
) -> Query[Item]:
    options = {**compact({"fromdate": _epoch(fromdate), "todate": _epoch(todate)}), **params}
    return _edge(query, "posts/{ids}/revisions", Query, limit, options)


def _window(
    sort: str | None,
    order: str | None,
    fromdate: When = None,
    todate: When = None,
    min: Bound = None,
    max: Bound = None,
) -> dict[str, Any]:
    return compact(
        {
            "sort": sort,
            "order": order,
            "fromdate": _epoch(fromdate),
            "todate": _epoch(todate),
            "min": _bound(min, sort),
            "max": _bound(max, sort),
        }
    )


def _epoch(value: When) -> int | str | None:
    """A time as the API takes it: whole seconds since 1970."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        if value.lstrip("-").isdigit():
            return int(value)
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    elif not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


def _bound(value: Bound, sort: str | None) -> Any:
    """A ``min`` or ``max``: a time under a date sort or when given as one, otherwise as it is."""
    if isinstance(value, date) or sort in _DATE_SORTS:
        return _epoch(value)
    return value


def _flag(value: bool | None) -> str | None:
    # The documentation spells these True and False; the core would send true and false.
    return None if value is None else str(bool(value))


def _vector(values: Any) -> str | None:
    """Several values as the API takes them: joined with semicolons."""
    items = listify(values)
    return ";".join(str(item) for item in items) if items else None


def _segment(ids: Any) -> str | None:
    """Ids as one segment of a path, so that what is typed cannot change the path.

    Semicolons stay as they are: they separate ids, as in ``"1;2;3"``.
    """
    return _vector([quote(str(id), safe=";") for id in listify(ids)])


class StackExchange(Client):
    """Client for the Stack Exchange API, version 2.3.

    Every method takes ``filter=`` among its extra parameters to choose the
    fields that come back for that call. After a response, ``quota_max`` and
    ``quota_remaining`` hold the day's allowance and what is left of it.

    :param key: An application's API key. Without one the API allows 300
        requests a day and 25 pages per query.
    :param site: The site to ask, by its API name (``stackoverflow``,
        ``superuser``, ``math``) or its domain. Starting points take
        ``site=`` to ask another one; :meth:`sites` lists them.
    :param filter: The filter for every request that does not name one:
        ``withbody`` (bodies as HTML), ``default`` (no bodies), or the id of
        a filter made with the API's ``filters/create`` method. ``None``
        leaves the choice to the API.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "stackexchange"
    title: ClassVar[str] = "Stack Exchange"
    base_url: ClassVar[str] = "https://api.stackexchange.com/2.3"
    env: ClassVar[tuple[str, ...]] = ("key",)
    # The API cuts off an IP address that makes more than 30 requests a second.
    min_interval: ClassVar[float] = 0.04

    def __init__(
        self,
        key: str | None = None,
        *,
        site: str = "stackoverflow",
        filter: str | None = "withbody",
        **options: Unpack[ClientOptions],
    ) -> None:
        # The key goes in the query string. The Authorization header that the
        # documentation now asks for raises the quota but leaves the limit of
        # 25 pages in place (seen in December 2026).
        super().__init__(QueryAuth("key", key) if key else None, **options)
        self.site = site
        self.filter = filter
        #: The day's allowance of requests, from the latest response.
        self.quota_max: int | None = None
        #: How much of the allowance is left, from the latest response.
        self.quota_remaining: int | None = None
        self._keyed = bool(key)
        self._warned = False

    # -- hooks ---------------------------------------------------------------

    def _source(self) -> str:
        return f"{self._base_url}?site={self.site}"

    def _prepare(self, request: Request) -> Request:
        request = super()._prepare(request)
        method = self._method(request)
        if not method:
            return request
        defaults: dict[str, Any] = {}
        if self.filter and "filter" not in request.params:
            defaults["filter"] = self.filter
        parts = method.split("/")
        network = parts[0] in _NETWORK or parts[-1] in _NETWORK_EDGES
        if not network and "site" not in request.params:
            defaults["site"] = self.site
        return request.with_params(**defaults) if defaults else request

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        items: list[Item] = list(body.get("items") or []) if isinstance(body, dict) else []
        # A page with nothing on it ends the list, whatever has_more says.
        if not items or not body.get("has_more"):
            return Page(items)
        page = int(response.request.params.get("page", 1))
        return Page(items, response.request.with_params(page=page + 1))

    def _bucket(self, request: Request) -> str:
        # A backoff holds back one method, whatever ids it is called with.
        return self._method(request)

    def _rate_limit(self, response: Response) -> RateLimit | None:
        # The API has no rate-limit headers. Quota and backoff are in the body.
        body = response.json_or_none()
        if not isinstance(body, dict):
            return None
        remaining, quota_max = body.get("quota_remaining"), body.get("quota_max")
        if isinstance(remaining, int):
            self.quota_remaining = remaining
        if isinstance(quota_max, int):
            self.quota_max = quota_max
            if self._keyed and not self._warned and quota_max <= ANONYMOUS_QUOTA:
                self._warned = True
                log.warning(
                    "%s: the daily quota is %d, as it is without a key, "
                    "so the API seems to have ignored the key",
                    self.name,
                    quota_max,
                )
        backoff = body.get("backoff")
        if isinstance(backoff, (int, float)) and backoff > 0:
            return RateLimit(bucket=self._bucket(response.request), pause=backoff + BACKOFF_MARGIN)
        return None

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        body = response.json_or_none()
        if not isinstance(body, dict) or "error_id" not in body:
            # Not from the API: the CDN in front of it answers with pages of its own.
            return super()._error(response)
        # Every error from the API is HTTP 400. Its real code is error_id.
        code = body["error_id"]
        message = str(body.get("error_message") or body.get("error_name") or "")
        cls = _ERRORS.get(code, BadRequestError)
        if cls is RateLimitError:
            stated = _SECONDS.search(message)
            wait = float(stated.group(1)) if stated else None
            # Throttling for speed lasts minutes at most, so a wait of hours
            # can only be the daily quota. The last quota figure decides only
            # when no wait is stated: the quota may have been renewed after
            # that figure was read.
            if wait is not None:
                spent = wait >= 3600
            else:
                spent = self.quota_remaining is not None and self.quota_remaining <= 0
            if spent:
                cls = QuotaExceededError
            return self._fail(response, cls, message=message, code=code, retry_after=wait)
        if cls is BadRequestError and "`key`" in message:
            cls = AuthenticationError
        elif cls is BadRequestError and message.startswith("No site found"):
            cls = NotFoundError
        return self._fail(response, cls, message=message, code=code)

    # -- building blocks -----------------------------------------------------

    def _method(self, request: Request) -> str:
        """The API method a request calls, ids left out: ``questions/{}/answers``.

        Empty for a request that does not go to this API. Only numeric ids
        are recognised; a tag name in a path stays part of the result.
        """
        url = request.url.split("?", 1)[0]
        if url.startswith(("http://", "https://")):
            if not url.startswith(f"{self._base_url}/"):
                return ""
            url = url[len(self._base_url) :]
        parts = url.strip("/").split("/")
        return "/".join("{}" if _IDS.fullmatch(part) else part for part in parts)

    def _list(
        self, path: str, limit: int | None, site: str | None, params: dict[str, Any]
    ) -> Node[Item]:
        """A node for a list method, following its pages."""
        query = {"site": site, "pagesize": self._page_size(limit, BATCH), **params}
        return Limited(Paged(Request("GET", path, query), self._page), limit)

    def _lookup(
        self, path: str, ids: Sequence[Any], site: str, params: dict[str, Any]
    ) -> Node[Item]:
        """A node that fetches objects by id, 100 per request or the client's smaller page size.

        ``path`` has ``{ids}``.
        """

        def request(part: Sequence[Any]) -> Node[Item]:
            return self._list(
                path.format(ids=_segment(part)), None, site, {"pagesize": len(part), **params}
            )

        return _Lookup(list(ids), self._page_size(None, BATCH), request)

    def _one(self, path: str, what: str, site: str, params: dict[str, Any]) -> Node[Item]:
        """A node for one object that must exist. The API answers 200 and no items if not."""

        def parse(response: Response) -> Page[Item]:
            page = self._page(response)
            if not page.items:
                raise self._fail(response, NotFoundError, message=f"no such {what}")
            return Page(page.items[:1])

        return Paged(Request("GET", path, {"site": site, **params}), parse)

    def _start(
        self, cls: type[S], node: Node[Item], site: str, key: str = "", ids: Sequence[Any] = ()
    ) -> S:
        """A query of ``cls`` on ``site``. With ``key`` and ``ids``, its edges skip the lookup."""
        query = cls(self, node)
        query._site = site
        if key:
            query._known = Fixed([{key: value} for value in ids])
        return query

    def _by_ids(
        self,
        cls: type[S],
        path: str,
        key: str,
        ids: Ids,
        limit: int | None,
        site: str,
        params: dict[str, Any],
    ) -> S:
        values = unique(listify(ids))
        node = self._lookup(path, values, site, params)
        if limit is not None:
            return self._start(cls, Limited(node, limit), site)
        if any(params.get(name) is not None for name in _NARROWING):
            # Only the lookup knows which of the ids pass, so the edges follow what it returns.
            return self._start(cls, node, site)
        return self._start(cls, node, site, key, values)

    def _questions(
        self,
        path: str,
        tagged: Many,
        window: dict[str, Any],
        limit: int | None,
        site: str | None,
        params: dict[str, Any],
    ) -> Questions:
        site = site or self.site
        options = {"tagged": _vector(tagged), **window, **params}
        return self._start(Questions, self._list(path, limit, site, options), site)

    # -- starting points -----------------------------------------------------

    def questions(
        self,
        ids: Ids = None,
        *,
        tagged: Many = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Questions:
        """Questions on a site, or the questions with the given ids.

        Times are a ``datetime``, a ``date``, an ISO 8601 string or seconds
        since 1970.

        :param ids: Fetch these questions instead of listing the site's.
            Unknown ids are left out.
        :param tagged: Only questions with this tag, or with all of these (five at most).
        :param sort: ``activity``, ``creation``, ``votes``, ``hot``, ``week`` or ``month``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only questions asked at or after this time.
        :param todate: Only questions asked at or before this time.
        :param min: Least value of the field that ``sort`` names: a score for
            ``votes``, a time for ``activity`` and ``creation``.
        :param max: Greatest value of that field.
        :param limit: Most questions to return.
        :param site: The site to ask instead of the client's.
        """
        window = _window(sort, order, fromdate, todate, min, max)
        if ids is None:
            return self._questions("questions", tagged, window, limit, site, params)
        if tagged is not None:
            raise ConfigurationError("tagged does not apply to questions fetched by id")
        options = {**window, **params}
        return self._by_ids(
            Questions, "questions/{ids}", "question_id", ids, limit, site or self.site, options
        )

    def question(self, id: int | str, *, site: str | None = None, **params: Any) -> Questions:
        """One question by id.

        Its edges, such as ``.answers()``, go straight to their own request.

        :param site: The site to ask instead of the client's.
        :raises NotFoundError: When iterated, if there is no such question.
        """
        site = site or self.site
        node = self._one(f"questions/{_segment(id)}", "question", site, params)
        return self._start(Questions, node, site, "question_id", [id])

    def featured(
        self,
        *,
        tagged: Many = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Questions:
        """Questions with an open bounty.

        Takes the same parameters as :meth:`questions`, with ``sort`` one of
        ``activity``, ``creation`` and ``votes``.
        """
        window = _window(sort, order, fromdate, todate, min, max)
        return self._questions("questions/featured", tagged, window, limit, site, params)

    def unanswered(
        self,
        *,
        tagged: Many = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Questions:
        """Questions the site counts as unanswered: none of their answers has an upvote.

        Takes the same parameters as :meth:`questions`, with ``sort`` one of
        ``activity``, ``creation`` and ``votes``.
        """
        window = _window(sort, order, fromdate, todate, min, max)
        return self._questions("questions/unanswered", tagged, window, limit, site, params)

    def no_answers(
        self,
        *,
        tagged: Many = None,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Questions:
        """Questions that have no answers at all.

        Takes the same parameters as :meth:`questions`, with ``sort`` one of
        ``activity``, ``creation`` and ``votes``.
        """
        window = _window(sort, order, fromdate, todate, min, max)
        return self._questions("questions/no-answers", tagged, window, limit, site, params)

    def answers(
        self,
        ids: Ids = None,
        *,
        sort: str = "activity",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Answers:
        """Answers on a site, or the answers with the given ids.

        :param ids: Fetch these answers instead of listing the site's.
            Unknown ids are left out.
        :param sort: ``activity``, ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only answers posted at or after this time.
        :param todate: Only answers posted at or before this time.
        :param min: Least value of the field that ``sort`` names.
        :param max: Greatest value of that field.
        :param limit: Most answers to return.
        :param site: The site to ask instead of the client's.
        """
        site = site or self.site
        options = {**_window(sort, order, fromdate, todate, min, max), **params}
        if ids is None:
            return self._start(Answers, self._list("answers", limit, site, options), site)
        return self._by_ids(Answers, "answers/{ids}", "answer_id", ids, limit, site, options)

    def answer(self, id: int | str, *, site: str | None = None, **params: Any) -> Answers:
        """One answer by id.

        :param site: The site to ask instead of the client's.
        :raises NotFoundError: When iterated, if there is no such answer.
        """
        site = site or self.site
        node = self._one(f"answers/{_segment(id)}", "answer", site, params)
        return self._start(Answers, node, site, "answer_id", [id])

    def users(
        self,
        ids: Ids = None,
        *,
        inname: str | None = None,
        sort: str = "reputation",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Users:
        """Users of a site, or the users with the given ids.

        :param ids: Fetch these users instead of listing the site's. Unknown
            ids are left out.
        :param inname: Only users whose display name contains this.
        :param sort: ``reputation``, ``creation``, ``name`` or ``modified``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only users who joined at or after this time.
        :param todate: Only users who joined at or before this time.
        :param min: Least value of the field that ``sort`` names.
        :param max: Greatest value of that field.
        :param limit: Most users to return.
        :param site: The site to ask instead of the client's.
        """
        site = site or self.site
        options = {**_window(sort, order, fromdate, todate, min, max), **params}
        if ids is None:
            options = {"inname": inname, **options}
            return self._start(Users, self._list("users", limit, site, options), site)
        if inname is not None:
            raise ConfigurationError("inname does not apply to users fetched by id")
        return self._by_ids(Users, "users/{ids}", "user_id", ids, limit, site, options)

    def user(self, id: int | str, *, site: str | None = None, **params: Any) -> Users:
        """One user by id. The Community account, on every site, is ``-1``.

        :param site: The site to ask instead of the client's.
        :raises NotFoundError: When iterated, if there is no such user.
        """
        site = site or self.site
        node = self._one(f"users/{_segment(id)}", "user", site, params)
        return self._start(Users, node, site, "user_id", [id])

    def tags(
        self,
        *,
        inname: str | None = None,
        sort: str = "popular",
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Query[Item]:
        """The tags of a site, with how many questions carry each.

        :param inname: Only tags whose name contains this.
        :param sort: ``popular``, ``activity`` or ``name``.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only tags created at or after this time.
        :param todate: Only tags created at or before this time.
        :param min: Least value of the field that ``sort`` names.
        :param max: Greatest value of that field.
        :param limit: Most tags to return.
        :param site: The site to ask instead of the client's.
        """
        options = {
            "inname": inname,
            **_window(sort, order, fromdate, todate, min, max),
            **params,
        }
        return Query(self, self._list("tags", limit, site or self.site, options))

    def search(
        self,
        query: str | None = None,
        *,
        tagged: Many = None,
        nottagged: Many = None,
        title: str | None = None,
        body: str | None = None,
        user: int | None = None,
        accepted: bool | None = None,
        answers: int | None = None,
        closed: bool | None = None,
        views: int | None = None,
        sort: str | None = None,
        order: str = "desc",
        fromdate: When = None,
        todate: When = None,
        min: Bound = None,
        max: Bound = None,
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Questions:
        """Questions that match a search, as the site's own search finds them.

        Give a ``query``, some of the filters, or both.

        :param query: Free text to look for anywhere in the question.
        :param tagged: Only questions with at least one of these tags.
        :param nottagged: Only questions with none of these tags.
        :param title: Text that the title must contain.
        :param body: Text that the body must contain.
        :param user: Only questions asked by the user with this id.
        :param accepted: Only questions with an accepted answer (true) or without one (false).
        :param answers: Only questions with at least this many answers.
        :param closed: Only closed questions (true) or only open ones (false).
        :param views: Only questions with at least this many views.
        :param sort: ``relevance``, ``activity``, ``creation`` or ``votes``.
            Without it, ``relevance`` when there is a ``query`` and
            ``activity`` when there is not.
        :param order: ``desc`` or ``asc``.
        :param fromdate: Only questions asked at or after this time.
        :param todate: Only questions asked at or before this time.
        :param min: Least value of the field that ``sort`` names. Not with ``relevance``.
        :param max: Greatest value of that field. Not with ``relevance``.
        :param limit: Most questions to return.
        :param site: The site to ask instead of the client's.
        """
        site = site or self.site
        if sort is None:
            sort = "relevance" if query else "activity"
        options = {
            "q": query,
            "tagged": _vector(tagged),
            "nottagged": _vector(nottagged),
            "title": title,
            "body": body,
            "user": user,
            "accepted": _flag(accepted),
            "answers": answers,
            "closed": _flag(closed),
            "views": views,
            **_window(sort, order, fromdate, todate, min, max),
            **params,
        }
        node = self._list("search/advanced", limit, site, options)
        return self._start(Questions, node, site)

    def similar(
        self,
        title: str,
        *,
        tagged: Many = None,
        nottagged: Many = None,
        sort: str = "relevance",
        order: str = "desc",
        limit: int | None = None,
        site: str | None = None,
        **params: Any,
    ) -> Questions:
        """Questions like one with the given title, as the site suggests when asking.

        :param title: The title of the question to compare with.
        :param tagged: Prefer questions with these tags.
        :param nottagged: Leave out questions with any of these tags.
        :param sort: ``relevance``, ``activity``, ``creation`` or ``votes``.
        :param order: ``desc`` or ``asc``.
        :param limit: Most questions to return.
        :param site: The site to ask instead of the client's.
        """
        site = site or self.site
        options = {
            "title": title,
            "tagged": _vector(tagged),
            "nottagged": _vector(nottagged),
            **_window(sort, order),
            **params,
        }
        return self._start(Questions, self._list("similar", limit, site, options), site)

    def sites(self, *, limit: int | None = None, **params: Any) -> Query[Item]:
        """Every site in the network, with the name to pass as ``site`` in ``api_site_parameter``.

        :param limit: Most sites to return.
        """
        return Query(self, self._list("sites", limit, None, params))
