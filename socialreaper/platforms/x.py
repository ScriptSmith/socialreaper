"""X (formerly Twitter), through API v2.

Needs the bearer token of an app made in X's Developer Console, as
https://docs.x.com/x-api/getting-started/getting-access describes. The token
reads public data: users, their posts, single posts and search. Likes,
bookmarks and anything else that belongs to an account need a user token and
are not covered here.

X bills every object it returns, from credits bought in advance: a post and a
user each have a price, and so does every object that an expansion adds to a
response. Nothing here asks for more than it was told to, which is why
``limit`` has no default on methods that list posts.

::

    x = X(bearer_token="...")
    for post in x.user("XDevelopers").posts(limit=100):
        print(post["created_at"], post["text"])
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Unpack
from urllib.parse import quote, urlsplit

from ..auth import BearerAuth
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
from ..query import Concat, Fixed, Flow, Item, Node, Page, Paged, Query, State
from ..ratelimit import RateLimit
from ..util import chunks, listify, rfc3339, unique

if TYPE_CHECKING:
    from ..openapi import OpenAPI, Operation

__all__ = ["X"]

When = datetime | date | str | None
Many = str | Iterable[str] | None
Ids = str | int | Iterable[str | int]

#: The parameter that chooses a post's fields. X also takes ``post.fields``,
#: and then renames keys in its answer to match: ``retweet_count`` becomes
#: ``repost_count``, ``referenced_tweets`` becomes ``referenced_posts``,
#: ``includes.tweets`` becomes ``includes.posts``. Sending this one keeps the
#: names that X's guides and data dictionary describe.
POST_FIELDS = "tweet.fields"
#: The other vocabulary's name for the same parameter.
OTHER_POST_FIELDS = "post.fields"

#: Fields asked for on every post unless ``fields`` says otherwise. More
#: fields on a post cost nothing; more objects do.
DEFAULT_POST_FIELDS = (
    "created_at",
    "author_id",
    "conversation_id",
    "in_reply_to_user_id",
    "referenced_tweets",
    "public_metrics",
    "lang",
    "entities",
    "attachments",
    "note_tweet",
)
#: Fields asked for on every user unless ``fields`` says otherwise.
DEFAULT_USER_FIELDS = (
    "created_at",
    "description",
    "location",
    "pinned_tweet_id",
    "profile_image_url",
    "protected",
    "public_metrics",
    "url",
    "verified",
    "verified_type",
)

#: Most ids or usernames X accepts in one lookup.
BATCH = 100
#: The rate-limit bucket of full-archive search.
ARCHIVE = "tweets/search/all"

# Problem types that mean a quota or the money ran out, not a busy moment.
_QUOTA = frozenset({"credits-depleted", "usage-capped", "spend-cap-reached"})
# Problem types for something that exists but may not be seen.
_HIDDEN = frozenset({"not-authorized-for-resource", "disallowed-resource", "user-suspended"})
# Parameters that mark a lookup of several things, where a miss is not an error.
_SEVERAL = frozenset({"ids", "usernames", "user_ids", "media_keys"})


class _Query(Query[Item]):
    _client: X


class Users(_Query):
    """X users."""

    def posts(
        self,
        *,
        limit: int | None,
        exclude: Many = None,
        start_time: When = None,
        end_time: When = None,
        since_id: str | int | None = None,
        until_id: str | int | None = None,
        fields: Many = None,
        expansions: Many = None,
        user_fields: Many = None,
        media_fields: Many = None,
        **params: Any,
    ) -> Posts:
        """Each user's posts, newest first, reposts and replies included.

        X reaches back 3,200 posts per user, or 800 when replies are
        excluded.

        :param limit: Most posts per user. It has no default because X bills
            every post it returns: give a number, or ``None`` for all of them.
            A page holds at least 5 posts, and all of them are billed even
            when ``limit`` is smaller.
        :param exclude: ``replies``, ``reposts`` or both, as a list or a
            comma-separated string, to leave them out. Quote posts stay. X
            removes these after it has chosen a page, so with a small
            ``limit`` it can return fewer posts than it has and no further
            page: asked for 5 of @XDevelopers' it gave 4 and stopped, asked
            for 10 it gave 10 and went on (December 2026). If that happens,
            pass a larger ``max_results``, up to 100.
        :param start_time: Only posts made at or after this time.
        :param end_time: Only posts made before this time.
        :param since_id: Only posts newer than the post with this id.
        :param until_id: Only posts older than the post with this id.
        :param fields: Post fields to ask for, instead of the default set.
        :param expansions: Related objects to fetch with each post, such as
            ``author_id`` or ``referenced_tweets.id``. They arrive under the
            post's ``includes`` key, and X bills each one.
        :param user_fields: Fields of users that an expansion includes.
        :param media_fields: Fields of media that an expansion includes.
        """
        _check(limit)
        client = self._client
        options = _options(
            {
                # The API has kept the old word for reposts here.
                "exclude": ["retweets" if kind == "reposts" else kind for kind in _split(exclude)],
                "start_time": rfc3339(start_time),
                "end_time": rfc3339(end_time),
                "since_id": since_id,
                "until_id": until_id,
                **_post_options(fields, expansions, user_fields, media_fields),
            },
            params,
        )

        def child(user: Item) -> Node[Item]:
            path = f"users/{quote(str(self._key(user)), safe='')}/tweets"
            return client._list(path, limit, 5, BATCH, options)

        return self._each(child, Posts)


class Posts(_Query):
    """Posts. The replies to one are a search for ``conversation_id:<id>``."""


@dataclass(frozen=True)
class _Billed(Paged[Item]):
    """Pages of a list that X bills by the post, sized to what ``limit`` still needs.

    X often returns fewer posts than a page asked for, so each page after the
    first asks for what is left, between ``minimum`` and ``maximum``. Without
    this, a page 2 posts short is followed by a full page to get those 2.
    """

    minimum: int = 1
    maximum: int = BATCH

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        limit = self.limit
        if limit is None or not isinstance(client, X):
            return (yield from super().flow(client, state))
        size = client._max_results
        # Items delivered so far, and how many of the next page were delivered
        # before the run that ``state`` continues.
        seen = int(state.get("count", 0)) if state else 0
        skip = int(state.get("index", 0)) if state else 0
        parse = self.parse

        def sized(response: Response) -> Page[Item]:
            nonlocal seen, skip
            page = parse(response)
            seen += max(0, len(page.items) - skip)
            skip = 0
            if page.next is None or seen >= limit:
                return page
            left = size(limit - seen, self.minimum, self.maximum)
            return replace(page, next=page.next.with_params(max_results=left))

        return (yield from Paged.flow(replace(self, parse=sized), client, state))


def _strings(value: Any) -> Iterator[str]:
    """Every string inside a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for inner in value.values():
            yield from _strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _strings(inner)


def _mentioned(post: Mapping[str, Any]) -> set[Any]:
    """The usernames a post mentions."""
    entities = post.get("entities")
    mentions = entities.get("mentions") if isinstance(entities, dict) else None
    return {m.get("username") for m in mentions or () if isinstance(m, dict)}


def _named(includes: Mapping[str, Any], wanted: set[str], names: set[Any]) -> dict[str, list[Any]]:
    """The included objects whose id is in ``wanted``, and the users in ``names``."""
    found: dict[str, list[Any]] = {}
    for kind, objects in includes.items():
        mine = [
            obj
            for obj in (objects if isinstance(objects, list) else ())
            if isinstance(obj, dict)
            and (
                obj.get("id") in wanted
                or obj.get("media_key") in wanted
                or (kind == "users" and obj.get("username") in names)
            )
        ]
        if mine:
            found[kind] = mine
    return found


def _with_includes(item: Any, includes: Mapping[str, Any]) -> Any:
    """``item`` with the included objects it refers to, under ``includes``.

    X returns the objects that expansions ask for once per page, next to the
    items, and joins them by id. A query hands out items one at a time, so
    each takes its own along, in the shape the response had. That includes
    the author and media of a post it quotes or replies to, which only the
    included post names.
    """
    if not isinstance(item, dict):
        return item
    wanted = set(_strings(item))
    names = _mentioned(item)
    found = _named(includes, wanted, names)
    referenced = [*found.get("tweets", ()), *found.get("posts", ())]
    if referenced:
        for post in referenced:
            wanted.update(_strings(post))
            names |= _mentioned(post)
        found = _named(includes, wanted, names)
    return {**item, "includes": found} if found else item


def _kind(problem_type: Any) -> str | None:
    """The last part of a problem type URI, which names the problem.

    The host before it is ``api.x.com`` in some answers and
    ``api.twitter.com`` in others.
    """
    text = str(problem_type or "")
    return text.rsplit("/problems/", 1)[1] if "/problems/" in text else None


def _csv(value: Any) -> Any:
    """A list as X wants it: one value, joined with commas."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return ",".join(str(part) for part in value) or None
    return value


def _split(value: Many) -> list[str]:
    """The values in a list or in a comma-separated string."""
    return [
        part.strip() for text in listify(value) for part in str(text).split(",") if part.strip()
    ]


def _fields(value: Many, default: Iterable[str] = ()) -> list[str]:
    return list(default) if value is None else listify(value)


def _post_options(
    fields: Many, expansions: Many, user_fields: Many, media_fields: Many
) -> dict[str, Any]:
    return {
        POST_FIELDS: _fields(fields, DEFAULT_POST_FIELDS),
        "expansions": listify(expansions),
        "user.fields": listify(user_fields),
        "media.fields": listify(media_fields),
    }


def _user_options(fields: Many, expansions: Many) -> dict[str, Any]:
    return {
        "user.fields": _fields(fields, DEFAULT_USER_FIELDS),
        "expansions": listify(expansions),
    }


def _options(friendly: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    """Query parameters from the friendly keywords and the raw ones, which win.

    A raw name ending in ``_fields`` is sent as ``.fields``, since a Python
    keyword cannot hold the dot.
    """
    raw = {
        (f"{name[:-7]}.fields" if name.endswith("_fields") else name): value
        for name, value in params.items()
    }
    merged = {**friendly, **raw}
    if OTHER_POST_FIELDS in raw and POST_FIELDS not in raw:
        # Asking in both vocabularies gets an answer in a mix of the two.
        merged.pop(POST_FIELDS, None)
    cleaned = {name: _csv(value) for name, value in merged.items()}
    return {name: value for name, value in cleaned.items() if value is not None}


def _check(limit: int | None) -> None:
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)):
        raise ConfigurationError("limit must be a number, or None for everything")


def _next(request: Request, token: Any) -> Request | None:
    if not token:
        return None
    path = urlsplit(request.url).path
    # User search is the one list that takes its cursor only as next_token.
    if "next_token" in request.params or path.endswith("users/search"):
        name, other = "next_token", "pagination_token"
    else:
        name, other = "pagination_token", "next_token"
    return request.with_params(**{other: None, name: str(token)})


def _name(username: str) -> str:
    return username.strip().removeprefix("@")


def _left(remaining: Any) -> bool:
    """Whether a window's ``remaining``, as X gave it, says requests are left."""
    try:
        return int(remaining) > 0
    except (TypeError, ValueError):
        return False


class X(Client):
    """Client for the X API v2.

    Posts and users come back as X sends them. The client asks for a useful
    set of fields by default and for no expansions. On every method,
    ``fields``, ``user_fields``, ``media_fields`` and ``expansions`` take a
    list or a comma-separated string, and further keyword arguments go to the
    API as they are, with ``poll_fields`` standing for ``poll.fields`` and so
    on.

    Posts are asked for with ``tweet.fields``, so their keys are the ones in
    X's guides: ``retweet_count``, ``referenced_tweets``,
    ``edit_history_tweet_ids``. :meth:`call` builds requests from X's OpenAPI
    description, which names the parameter ``post.fields`` and whose answers
    say ``repost_count``, ``referenced_posts`` and ``edit_history_post_ids``.

    :param bearer_token: The app's bearer token, from the Developer Console.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "x"
    title: ClassVar[str] = "X"
    base_url: ClassVar[str] = "https://api.x.com/2"
    env: ClassVar[tuple[str, ...]] = ("bearer_token",)
    openapi_url: ClassVar[str | None] = "https://api.x.com/2/openapi.json"

    def __init__(self, bearer_token: str, **options: Unpack[ClientOptions]) -> None:
        if not bearer_token:
            raise ConfigurationError("X needs a bearer_token")
        super().__init__(BearerAuth(bearer_token), **options)
        # Full-archive search also allows one request a second, which no
        # header reports. Each request reserves its slot, so searches running
        # together on one client share the pace.
        self._limiter.space(ARCHIVE, 1.0)

    # -- hooks ---------------------------------------------------------------

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if not isinstance(body, dict):
            return Page([])
        data = body.get("data")
        items: list[Item] = [data] if isinstance(data, dict) else list(data or [])
        includes = body.get("includes")
        if isinstance(includes, dict) and includes:
            items = [_with_includes(item, includes) for item in items]
        meta = body.get("meta")
        token = meta.get("next_token") if isinstance(meta, dict) else None
        # A page can be short or empty and still have a token; only a missing
        # token ends the list.
        return Page(items, _next(response.request, token))

    def _bucket(self, request: Request) -> str:
        # X counts each endpoint separately: the path with its ids blanked out.
        url, base = request.url, f"{self._base_url}/"
        path = urlsplit(url[len(base) :] if url.startswith(base) else url).path
        parts = path.removeprefix("/2/").strip("/").split("/")
        return "/".join(
            ":id" if part.isdigit() or (index and parts[index - 1] == "username") else part
            for index, part in enumerate(parts)
        )

    def _rate_limit(self, response: Response) -> RateLimit | None:
        bucket = self._bucket(response.request)
        found: RateLimit | None = None
        # The 15-minute window, and the 24-hour one on the endpoints that have it.
        for prefix in ("x-rate-limit", "x-app-limit-24hour"):
            try:
                remaining = int(response.headers[f"{prefix}-remaining"])
            except (KeyError, ValueError):
                continue
            reset = self._until(response.headers.get(f"{prefix}-reset"))
            limit = RateLimit(remaining, reset, bucket)
            if remaining <= 0:
                return limit
            found = found or limit
        return found

    def _error(self, response: Response) -> ApiError | None:
        body = response.json_or_none()
        problem: dict[str, Any] = body if isinstance(body, dict) else {}
        listed = problem.get("errors")
        errors = [e for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []
        if response.ok:
            # A lookup of one thing that is missing is answered 200, with
            # ``errors`` and no ``data``. With ``data``, or when several things
            # were asked for, the errors only say which ones were left out.
            several = not _SEVERAL.isdisjoint(response.request.params)
            if not errors or "data" in problem or "meta" in problem or several:
                return None
            kind = _kind(errors[0].get("type"))
            message = str(errors[0].get("detail") or errors[0].get("title") or "")
            cls = ForbiddenError if kind in _HIDDEN else NotFoundError
            return self._fail(response, cls, message=message, code=kind)

        kind = _kind(problem.get("type"))
        message = str(problem.get("detail") or problem.get("title") or "")
        reasons = "; ".join(str(e["message"]) for e in errors if e.get("message"))
        if reasons:
            message = f"{message.rstrip('.')}: {reasons}" if message else reasons
        message = message or response.text.strip()[:200]
        if response.status == 402 or kind in _QUOTA:
            return self._fail(response, QuotaExceededError, message=message, code=kind)
        if response.status == 429:
            return self._fail(
                response,
                RateLimitError,
                message=message,
                code=kind,
                retry_after=self._wait(response, problem),
            )
        code = kind or next((e["code"] for e in errors if e.get("code")), None)
        return self._fail(response, message=message, code=code)

    def _wait(self, response: Response, problem: Mapping[str, Any]) -> float | None:
        """Seconds until a throttled request may be sent again, if X said.

        A window's reset counts only when that window has no requests left.
        Otherwise something else throttled the request, such as the archive's
        one request a second, and the client backs off instead.
        """
        wait = self._retry_after(response)
        stated, reset = problem.get("retry_after"), problem.get("reset")
        if wait is None and isinstance(stated, (int, float)):
            wait = float(stated)
        if wait is None and isinstance(reset, (int, float)) and not _left(problem.get("remaining")):
            # When the window that blocked the request resets, 24 hours or 15 minutes.
            wait = self._until(reset)
        if wait is None:
            daily = response.headers.get("x-app-limit-24hour-remaining") == "0"
            prefix = "x-app-limit-24hour" if daily else "x-rate-limit"
            if not _left(response.headers.get(f"{prefix}-remaining")):
                wait = self._until(response.headers.get(f"{prefix}-reset"))
        return None if wait is None else max(wait, 1.0)

    def _operation_request(
        self, spec: OpenAPI, operation: Operation, arguments: Mapping[str, Any]
    ) -> Request:
        request = super()._operation_request(spec, operation, arguments)
        # The description's paths start with the version, which a base_url
        # given to the client already ends with.
        base = self._base_url
        if base.endswith("/2") and request.url.startswith(f"{base}/2/"):
            return request.replace(url=base.removesuffix("/2") + request.url[len(base) :])
        return request

    # -- building blocks -----------------------------------------------------

    def _list(
        self, path: str, limit: int | None, minimum: int, maximum: int, options: Mapping[str, Any]
    ) -> Node[Item]:
        """A node for a list endpoint whose page size is ``max_results``.

        A ``max_results`` in ``options`` is the caller's and stays the same on
        every page.
        """
        params = {"max_results": self._max_results(limit, minimum, maximum), **options}
        if "max_results" in options:
            return Paged(Request("GET", path, params), self._page, limit)
        return _Billed(Request("GET", path, params), self._page, limit, minimum, maximum)

    def _max_results(self, limit: int | None, minimum: int, maximum: int) -> int:
        """The page size that reaches ``limit`` with the fewest unwanted items.

        Everything on a page is billed, so 250 posts are asked for as three
        pages of 84 and not as three pages of 100.
        """
        largest = self._page_size(None, maximum, minimum)
        if limit is None:
            return largest
        pages = max(1, -(-limit // largest))
        return self._page_size(-(-limit // pages), maximum, minimum)

    def _lookup(
        self, path: str, field: str, values: list[str], options: Mapping[str, Any]
    ) -> Node[Item]:
        """A node that looks objects up by id or name, 100 per request."""
        if not values:
            return Fixed([])
        return Concat(
            [
                Paged(Request("GET", path, {field: ",".join(part), **options}), self._page)
                for part in chunks(values, BATCH)
            ]
        )

    def _one(self, path: str, what: str, options: Mapping[str, Any]) -> Node[Item]:
        """A node for one object that must exist."""

        def parse(response: Response) -> Page[Item]:
            page = self._page(response)
            if not page.items:
                raise self._fail(response, NotFoundError, message=f"no such {what}")
            return Page(page.items[:1])

        return Paged(Request("GET", path, options), parse)

    # -- starting points -----------------------------------------------------

    def user(
        self,
        username: str | None = None,
        *,
        id: str | int | None = None,
        fields: Many = None,
        expansions: Many = None,
        **params: Any,
    ) -> Users:
        """One user, by username or by id.

        With ``id``, ``.posts()`` goes straight to its own request and the
        user is never looked up, which saves the price of a user.

        :param username: The handle, with or without the ``@``.
        :param id: The numeric user id.
        :param fields: User fields to ask for, instead of the default set.
        :param expansions: Related objects to fetch with the user, such as
            ``pinned_tweet_id``. They arrive under the user's ``includes``
            key, and X bills each one.
        :raises NotFoundError: When iterated, if there is no such user.
        """
        if (username is None) == (id is None):
            raise ConfigurationError("give a username or an id")
        if username is not None:
            path = f"users/by/username/{quote(_name(username), safe='')}"
        else:
            path = f"users/{quote(str(id), safe='')}"
        options = _options(_user_options(fields, expansions), params)
        query = Users(self, self._one(path, "user", options))
        if id is not None:
            query._known = Fixed([{"id": str(id)}])
        return query

    def users(
        self,
        usernames: Many = None,
        *,
        ids: Ids | None = None,
        fields: Many = None,
        expansions: Many = None,
        **params: Any,
    ) -> Users:
        """Several users, by username or by id. Unknown ones are left out.

        X bills each user it returns.

        :param usernames: Handles, with or without the ``@``.
        :param ids: Numeric user ids.
        :param fields: User fields to ask for, instead of the default set.
        :param expansions: Related objects to fetch with each user. They
            arrive under the user's ``includes`` key, and X bills each one.
        """
        options = _options(_user_options(fields, expansions), params)
        names = unique(_name(name) for name in listify(usernames))
        numbers = unique(str(number) for number in listify(ids))
        return Users(
            self,
            Concat(
                [
                    self._lookup("users/by", "usernames", names, options),
                    self._lookup("users", "ids", numbers, options),
                ]
            ),
        )

    def post(
        self,
        id: str | int,
        *,
        fields: Many = None,
        expansions: Many = None,
        user_fields: Many = None,
        media_fields: Many = None,
        **params: Any,
    ) -> Posts:
        """One post by id.

        :param fields: Post fields to ask for, instead of the default set.
        :param expansions: Related objects to fetch with the post, such as
            ``author_id`` or ``attachments.media_keys``. They arrive under the
            post's ``includes`` key, and X bills each one.
        :param user_fields: Fields of users that an expansion includes.
        :param media_fields: Fields of media that an expansion includes.
        :raises NotFoundError: When iterated, if there is no such post.
        """
        options = _options(_post_options(fields, expansions, user_fields, media_fields), params)
        return Posts(self, self._one(f"tweets/{quote(str(id), safe='')}", "post", options))

    def posts(
        self,
        ids: Ids,
        *,
        fields: Many = None,
        expansions: Many = None,
        user_fields: Many = None,
        media_fields: Many = None,
        **params: Any,
    ) -> Posts:
        """Several posts by id. Unknown and deleted ones are left out.

        X bills each post it returns. Takes the same field and expansion
        parameters as :meth:`post`.
        """
        options = _options(_post_options(fields, expansions, user_fields, media_fields), params)
        numbers = unique(str(number) for number in listify(ids))
        return Posts(self, self._lookup("tweets", "ids", numbers, options))

    def search(
        self,
        query: str,
        *,
        limit: int | None,
        archive: bool = False,
        start_time: When = None,
        end_time: When = None,
        since_id: str | int | None = None,
        until_id: str | int | None = None,
        sort_order: str | None = None,
        fields: Many = None,
        expansions: Many = None,
        user_fields: Many = None,
        media_fields: Many = None,
        **params: Any,
    ) -> Posts:
        """Posts that match a search query, newest first.

        The query uses X's search operators, such as ``from:XDevelopers``,
        ``#hashtag``, ``lang:en``, ``-is:retweet`` and
        ``conversation_id:<post id>`` for the replies to a post. ``OR`` binds
        tighter than a space, so put parentheses around every group that
        mixes the two.

        :param query: The search query, up to 512 characters, or 1,024 with
            ``archive``.
        :param limit: Most posts to return. It has no default because X bills
            every post it returns: give a number, or ``None`` for every
            match. A page holds at least 10 posts, and all of them are billed
            even when ``limit`` is smaller.
        :param archive: Search every post since 2006 instead of the last 7
            days. Without ``start_time`` X then looks at the last 30 days.
            The client sends at most one such request a second.
        :param start_time: Only posts made at or after this time.
        :param end_time: Only posts made before this time.
        :param since_id: Only posts newer than the post with this id.
        :param until_id: Only posts older than the post with this id.
        :param sort_order: ``recency`` (the default) or ``relevancy``, which
            does not return every match.
        :param fields: Post fields to ask for, instead of the default set.
        :param expansions: Related objects to fetch with each post, such as
            ``author_id`` or ``referenced_tweets.id``. They arrive under the
            post's ``includes`` key, and X bills each one.
        :param user_fields: Fields of users that an expansion includes.
        :param media_fields: Fields of media that an expansion includes.
        """
        _check(limit)
        options = _options(
            {
                "query": query,
                "start_time": rfc3339(start_time),
                "end_time": rfc3339(end_time),
                "since_id": since_id,
                "until_id": until_id,
                "sort_order": sort_order,
                **_post_options(fields, expansions, user_fields, media_fields),
            },
            params,
        )
        if not archive:
            return Posts(self, self._list("tweets/search/recent", limit, 10, BATCH, options))
        # X caps archive pages at 100 when they carry context annotations.
        annotated = any(
            "context_annotations" in str(options.get(name, "")).split(",")
            for name in (POST_FIELDS, OTHER_POST_FIELDS)
        )
        return Posts(self, self._list(ARCHIVE, limit, 10, BATCH if annotated else 500, options))
