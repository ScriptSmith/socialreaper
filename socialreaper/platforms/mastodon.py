"""Mastodon, and other servers that speak its API.

Mastodon is a network of independent servers ("instances"). Each one is its
own API host with its own data, settings and rate limits, so a client is made
for one instance. Most public data needs no credentials. A user's access
token with the ``read`` scope adds full-text search of statuses, paging
through search results, resolving addresses on other servers and longer reply
threads.

An instance answers from what it has stored. For an account on another
server that is whichever of its statuses and followers reached this instance;
the account's own instance has all of them. Servers can also hide follower
lists and switch the public timeline off, and then answer with an empty list,
so an empty result does not always mean there is nothing.

Written for Mastodon 4.3 and later. Servers that copy the API (Glitch,
Hometown, Pleroma, Akkoma, GoToSocial) should work for the common endpoints
but are not tested.

::

    masto = Mastodon("https://mastodon.social")
    for status in masto.account("Mastodon").statuses(limit=50):
        print(status["created_at"], status["url"])
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Literal, Unpack
from urllib.parse import urlsplit

from ..auth import BearerAuth
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    NotFoundError,
    RateLimitError,
    _CredentialsError,
)
from ..http import Request, Response
from ..query import (
    Common,
    Concat,
    Filtered,
    Fixed,
    Item,
    Limited,
    Node,
    Page,
    Paged,
    Query,
    Skippable,
    TakeWhile,
)
from ..ratelimit import RateLimit
from ..util import (
    When,
    address,
    at_or_after,
    excluded,
    filled,
    handle,
    link_header,
    named,
    refuse_empty,
    segment,
    split_list,
    split_url,
)
from ._several import several, together

__all__ = ["Mastodon"]

Many = str | Iterable[str] | None

#: Most statuses the API returns in one response.
STATUSES = 40
#: Most accounts in one response.
ACCOUNTS = 80
#: Most ids of accounts that one lookup takes.
ACCOUNT_BATCH = 40
#: Most trending hashtags or links in one response.
TRENDS = 20
#: Most search results of one kind in one response.
SEARCH = 40
#: How many seconds further than ``since`` a list is read, for statuses that came late.
LATE = 24 * 60 * 60

#: The addresses that are taken for each kind of thing. See :func:`~socialreaper.util.address`.
_ADDRESSES = {
    "account": ("/@{name}", "/users/{name}"),
    "status": (
        "/@{name}/{id:d}/*",
        "/deck/@{name}/{id:d}/*",
        "/users/{name}/statuses/{id}/*",
        "/ap/users/{account}/statuses/{id}/*",
        # GoToSocial, whose ids have letters in them.
        "/@{name}/statuses/{id}",
    ),
    "server": ("{host}/*",),
}

# Lists that are paged with ``offset`` and send no ``Link`` header.
_OFFSET_PATHS = ("api/v1/directory", "api/v1/accounts/search")


class _Query(Query[Item]):
    _client: Mastodon


class Accounts(_Query):
    """Accounts: people, organisations, bots and groups."""

    def statuses(
        self,
        *,
        limit: int | None = None,
        exclude: Many = None,
        only_media: bool = False,
        pinned: bool = False,
        tagged: str | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Statuses:
        """Each account's statuses, newest first.

        A boost is a status whose ``reblog`` holds the status that was
        boosted. ``since_id`` and ``max_id`` are passed through, to collect
        only statuses newer or older than one you already have. ``min_id``
        gives a single page: the statuses that come right after that id.

        Another instance than the account's own can get a status late, and then
        lists it among newer ones. With ``since`` the query reads up to a day
        further for that reason, and leaves out what is older. A status that
        came later than that still ends the list early.

        :param limit: Most statuses per account.
        :param exclude: Leave out ``replies`` to other accounts, ``reposts``,
            which Mastodon calls boosts, or both.
        :param only_media: Only statuses with media attached.
        :param pinned: Only the statuses pinned to the profile.
        :param tagged: Only statuses with this hashtag.
        :param since: Only statuses posted, and boosts made, at or after this
            time. The query stops at the first that is more than a day older.
            Not with ``pinned``.
        """
        client = self._client
        kinds = excluded(exclude)
        keep = at_or_after(since, _posted_at)
        reach = at_or_after(since, _posted_at, margin=LATE)
        options = {
            **_flags(
                exclude_replies="replies" in kinds,
                exclude_reblogs="reposts" in kinds,
                only_media=only_media,
                pinned=pinned,
            ),
            "tagged": None if tagged is None else _tag(tagged),
            **params,
        }
        if keep and options.get("pinned"):
            raise ConfigurationError(
                "since cannot be combined with pinned: pinned statuses are not sorted by date"
            )
        return self._each(
            lambda account: client._list(
                f"api/v1/accounts/{segment(self._key(account))}/statuses",
                limit,
                STATUSES,
                options,
                keep,
                reach,
            ),
            Statuses,
        )

    def followers(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Accounts:
        """The accounts that follow each account, newest follower first.

        Empty for an account that hides its followers. For an account on
        another server, only the followers this instance knows of.

        :param limit: Most followers per account.
        """
        client = self._client
        return self._each(
            lambda account: client._list(
                f"api/v1/accounts/{segment(self._key(account))}/followers",
                limit,
                ACCOUNTS,
                params,
            ),
            Accounts,
        )

    def following(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Accounts:
        """The accounts each account follows, most recently followed first.

        Empty for an account that hides who it follows.

        :param limit: Most followed accounts per account.
        """
        client = self._client
        return self._each(
            lambda account: client._list(
                f"api/v1/accounts/{segment(self._key(account))}/following",
                limit,
                ACCOUNTS,
                params,
            ),
            Accounts,
        )


class Statuses(_Query):
    """Statuses: posts, replies and boosts."""

    # A boost stands for the status it boosts, as it does for the steps that follow.
    _common = Common(
        id=["reblog.id", "id"],
        url=["reblog.url", "reblog.uri", "url", "uri"],
        author=["reblog.account.acct", "account.acct"],
        created_at=["reblog.created_at", "created_at"],
        text=["reblog.content", "content"],
    )

    def _key(self, item: Item) -> Any:
        # A boost is a wrapper with an id of its own. Its replies, boosts and
        # favourites all belong to the status it boosts.
        reblog = item.get("reblog")
        return (reblog.get("id") if isinstance(reblog, dict) else None) or item.get("id")

    def replies(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Statuses:
        """The direct replies to each status, not the replies to those.

        They are picked out of the response that :meth:`conversation` reads,
        which stops at 60 replies without a token and at 4,096 with one,
        counting those at every depth. A direct reply that comes after a long
        discussion can therefore be missing, even where there are fewer than
        60 direct ones.

        :param limit: Most replies per status.
        """
        client = self._client
        return self._each(
            lambda status: client._thread(
                self._key(status), "descendants", limit, params, direct=True
            ),
            Statuses,
        )

    def conversation(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Statuses:
        """Every reply under each status, at any depth, as one flat list in thread order.

        A reply comes before the replies to it, and ``in_reply_to_id`` names
        the status it answers. The API sends them in one response and stops
        at 60 replies, 20 levels deep, without a token. With a token it stops
        at 4,096, at any depth. The statuses above are under :meth:`ancestors`.

        :param limit: Most replies per status.
        """
        client = self._client
        return self._each(
            lambda status: client._thread(self._key(status), "descendants", limit, params),
            Statuses,
        )

    def ancestors(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Statuses:
        """The statuses each status replies to, from the start of the thread to its parent.

        Without a token the API stops at 40.

        :param limit: Most ancestors per status.
        """
        client = self._client
        return self._each(
            lambda status: client._thread(self._key(status), "ancestors", limit, params),
            Statuses,
        )

    def reblogged_by(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Accounts:
        """The accounts that boosted each status, most recent first.

        :param limit: Most accounts per status.
        """
        client = self._client
        return self._each(
            lambda status: client._list(
                f"api/v1/statuses/{segment(self._key(status))}/reblogged_by",
                limit,
                ACCOUNTS,
                params,
            ),
            Accounts,
        )

    def favourited_by(
        self, *, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Accounts:
        """The accounts that favourited each status, most recent first.

        :param limit: Most accounts per status.
        """
        client = self._client
        return self._each(
            lambda status: client._list(
                f"api/v1/statuses/{segment(self._key(status))}/favourited_by",
                limit,
                ACCOUNTS,
                params,
            ),
            Accounts,
        )


class Tags(_Query):
    """Hashtags, each with a week of daily use counts under ``history``."""

    def _key(self, item: Item) -> Any:
        return item.get("name")

    def statuses(
        self,
        *,
        limit: int | None = None,
        local: bool = False,
        remote: bool = False,
        only_media: bool = False,
        any: Many = None,
        all: Many = None,
        none: Many = None,
        params: Mapping[str, Any] = {},
    ) -> Statuses:
        """Public statuses with each hashtag, newest first.

        :param limit: Most statuses per hashtag.
        :param local: Only statuses posted on this instance.
        :param remote: Only statuses from other servers.
        :param only_media: Only statuses with media attached.
        :param any: Also statuses with any of these hashtags.
        :param all: Only statuses that have all of these hashtags too.
        :param none: Leave out statuses with any of these hashtags.
        """
        client = self._client
        options = {**_tag_options(local, remote, only_media, any, all, none), **params}
        return self._each(lambda tag: client._tagged(self._key(tag), limit, options), Statuses)


class Links(_Query):
    """Links that many people are sharing, as preview cards with a week of ``history``."""

    def _key(self, item: Item) -> Any:
        return item.get("url")

    def statuses(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Statuses:
        """Public statuses that share each link, newest first. Needs Mastodon 4.3.

        A link that has stopped trending since it was listed has none.

        :param limit: Most statuses per link.
        """
        client = self._client
        return self._each(
            lambda link: client._list(
                "api/v1/timelines/link", limit, STATUSES, {"url": self._key(link), **params}
            ),
            Statuses,
            skip=(NotFoundError,),
        )


def _posted_at(status: Item) -> list[Any]:
    """When a status was posted or, for a boost, when the boost was made."""
    return [status.get("created_at")]


def _flags(**flags: bool) -> dict[str, Any]:
    """The flags that are on, as parameters. The API's defaults are all off."""
    return {name: True for name, on in flags.items() if on}


def _timeline_options(local: bool, remote: bool, only_media: bool) -> dict[str, Any]:
    if local and remote:
        raise ConfigurationError(
            "local and remote cannot be combined: Mastodon ignores them when it gets both"
        )
    return _flags(local=local, remote=remote, only_media=only_media)


def _tag(tag: Any) -> str:
    """The name of a hashtag, with or without its ``#``."""
    return filled(str(filled(tag)).strip().lstrip("#"))


def _tag_options(
    local: bool, remote: bool, only_media: bool, any: Many, all: Many, none: Many
) -> dict[str, Any]:
    options = _timeline_options(local, remote, only_media)
    for name, tags in (("any[]", any), ("all[]", all), ("none[]", none)):
        names = [_tag(tag) for tag in split_list(tags)]
        if names:
            options[name] = names
    return options


def _number(request: Request, name: str) -> int:
    try:
        return int(str(request.params.get(name, 0)))
    except ValueError:
        return 0


def _after(request: Request, count: int) -> Request | None:
    """The next page of a list that is paged by ``offset``, given how many items came back.

    Only an empty page ends the list. A short one need not: a server can
    allow fewer items than the client asked for, and Mastodon's search drops
    statuses of accounts the user blocks or mutes after cutting the page.
    """
    if not count:
        return None
    return request.with_params(offset=_number(request, "offset") + count)


def _base_url(instance_url: str) -> str:
    text = str(instance_url or "").strip()
    if text and "://" not in text:
        text = f"https://{text}"
    parts = split_url(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigurationError(
            "Mastodon needs the address of an instance, such as https://mastodon.social"
        )
    return f"{parts.scheme}://{parts.netloc}"


class Mastodon(Client):
    """Client for one Mastodon instance.

    On the command line::

        socialreaper mastodon hashtag chess --limit 20

    :param instance_url: The instance to ask, such as ``https://mastodon.social``.
    :param access_token: A user's access token for that instance. Optional:
        most public data is readable without one.
    :param options: See :class:`~socialreaper.ClientOptions`. A request asks
        for as many items as its endpoint allows, 40 statuses or 80 accounts,
        unless ``page_size`` or the limit calls for fewer. Searches always
        ask for 40.
    """

    name: ClassVar[str] = "mastodon"
    title: ClassVar[str] = "Mastodon"
    env: ClassVar[tuple[str, ...]] = ("instance_url", "access_token")
    # An instance allows 300 requests in 5 minutes.
    min_interval: ClassVar[float] = 1.0
    _page_size_param: ClassVar[str | None] = "limit"

    def __init__(
        self,
        instance_url: str,
        access_token: str | None = None,
        **options: Unpack[ClientOptions],
    ) -> None:
        base_url = _base_url(instance_url)
        # The instance is the base URL, whatever the options say.
        options["base_url"] = base_url
        super().__init__(BearerAuth(access_token) if access_token else None, **options)
        self._host = urlsplit(base_url).netloc.lower()
        self._signed_in = bool(access_token)

    # -- hooks ---------------------------------------------------------------

    def _prepare(self, request: Request) -> Request:
        path = request.url.partition("?")[0]
        if "/api/v1/streaming/" in f"/{path}/":
            raise ConfigurationError(
                f"{path} is in the streaming API, which is not supported because its streams "
                "have no end; read a list such as timeline() again to get new statuses"
            )
        return super()._prepare(request)

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if not isinstance(body, list):
            # One object: an account, a status, the instance.
            return Page([body] if isinstance(body, dict) else [])
        return Page(body, self._next(response, len(body)))

    def _next(self, response: Response, count: int) -> Request | None:
        request = response.request
        if not count:
            return None
        link = link_header(response.headers.get("link")).get("next")
        if link:
            # Only the link's parameters are taken, on top of the request's
            # own: the server leaves filters such as remote and any[] out of
            # its links, and the cursor is not always the id of an item.
            return request.with_params(**Request.from_url(link).params)
        if request.url.partition("?")[0].rstrip("/").endswith(_OFFSET_PATHS):
            return _after(request, count)
        return None

    def _reset_after(self, response: Response) -> float | None:
        """Seconds until the rate limit resets, by the server's own clock if it sent one."""
        reset = response.headers.get("x-ratelimit-reset")
        if not reset:
            return None
        try:
            # An ISO 8601 time such as 2026-12-16T07:50:00.209023Z, not epoch seconds.
            sent = parsedate_to_datetime(response.headers["date"])
            return max(0.0, (datetime.fromisoformat(reset) - sent).total_seconds())
        except (KeyError, TypeError, ValueError):
            return self._until(reset)

    def _rate_limit(self, response: Response) -> RateLimit | None:
        remaining = response.headers.get("x-ratelimit-remaining")
        if remaining is None:
            return None
        try:
            return RateLimit(int(remaining), self._reset_after(response))
        except ValueError:
            return None

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        code, message = self._error_details(response)
        if code == message:
            # {"error": "Record not found"} is a sentence, not a code. Only
            # the OAuth endpoints send a code, with an error_description.
            code = None
        if response.status == 429:
            # No Retry-After: the window ends at X-RateLimit-Reset.
            wait = self._reset_after(response)
            return self._failure(response, RateLimitError, message=message, retry_after=wait)
        if response.status == 422 and "authenticated user" in message.lower():
            # How the API says "sign in first", for example on a public
            # timeline that the instance has closed to visitors.
            return self._failure(response, AuthenticationError, message=message)
        return self._failure(response, message=message, code=code)

    # -- building blocks -----------------------------------------------------

    def _list(
        self,
        path: str,
        limit: int | None,
        maximum: int,
        params: Mapping[str, Any],
        keep: Callable[[Item], bool] | None = None,
        reach: Callable[[Item], bool] | None = None,
    ) -> Node[Item]:
        """A node for an endpoint that returns a list.

        With ``keep`` and ``reach``, it has the items that ``keep`` accepts and ends at the
        first that ``reach`` turns down.
        """
        request = Request("GET", path, {"limit": self._page_size(limit, maximum), **params})
        items: Node[Item] = Paged(request, self._page)
        if keep and reach:
            items = Filtered(TakeWhile(items, reach), keep)
        return Limited(items, limit)

    def _one(self, path: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for an endpoint that returns one object, or 404."""
        return Skippable(Paged(Request("GET", path, params), self._page))

    def _tagged(self, tag: Any, limit: int | None, options: dict[str, Any]) -> Node[Item]:
        path = f"api/v1/timelines/tag/{segment(_tag(tag))}"
        return self._list(path, limit, STATUSES, options)

    def _thread(
        self,
        status_id: Any,
        part: str,
        limit: int | None,
        params: Mapping[str, Any],
        *,
        direct: bool = False,
    ) -> Node[Item]:
        """One side of a status's context: its ``ancestors`` or its ``descendants``."""

        def parse(response: Response) -> Page[Item]:
            items: list[Item] = list(response.json().get(part) or [])
            if direct:
                items = [i for i in items if str(i.get("in_reply_to_id")) == str(status_id)]
            return Page(items)

        request = Request("GET", f"api/v1/statuses/{segment(status_id)}/context", params)
        return Limited(Paged(request, parse), limit)

    def _search(
        self, kind: str, query: str, limit: int | None, params: Mapping[str, Any]
    ) -> Node[Item]:
        """A node for one kind of search result: ``accounts``, ``statuses`` or ``hashtags``."""

        def parse(response: Response) -> Page[Item]:
            items: list[Item] = list(response.json().get(kind) or [])
            # The API only pages a search for a signed-in user.
            if not self._signed_in:
                return Page(items)
            request = response.request
            count = len(items)
            if kind == "statuses" and items:
                # Mastodon cuts a page of statuses to the limit before it
                # leaves out those of blocked and muted accounts, so the next
                # page starts as far on as this one asked for.
                count = max(count, min(_number(request, "limit"), SEARCH))
            return Page(items, _after(request, count))

        # Without a token there is one page, and Mastodon leaves muted accounts out
        # of a page after cutting it, so a request for fewer would lose results.
        request = Request(
            "GET", "api/v2/search", {"q": query, "type": kind, "limit": SEARCH, **params}
        )
        return Limited(Paged(request, parse), limit)

    def _resolve(self, url: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for the status at an address on another server, fetched if need be."""

        def parse(response: Response) -> Page[Item]:
            found: list[Item] = list(response.json().get("statuses") or [])
            if not found:
                raise self._failure(response, NotFoundError, message="no status at that address")
            return Page(found[:1])

        request = Request(
            "GET",
            "api/v2/search",
            {"q": url, "type": "statuses", "resolve": True, "limit": 1, **params},
        )
        return Skippable(Paged(request, parse))

    def _account(self, acct: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one account by name."""
        return self._one("api/v1/accounts/lookup", {"acct": acct, **params})

    def _acct(self, account: str) -> str:
        """The ``acct`` to look up for a name, an address or a profile URL."""
        found = address(account, "account", _ADDRESSES, "{host}")
        name, _, host = handle(found["name"] if found else account).partition("@")
        if not name:
            raise ConfigurationError(f"{account!r} is not an account name")
        if found:
            host = host or found["host"]
        # Accounts of this instance are looked up by their bare name.
        return name if not host or host.lower() == self._host else f"{name}@{host}"

    # -- starting points -----------------------------------------------------

    def account(
        self, account: str | None = None, *, id: str | None = None, params: Mapping[str, Any] = {}
    ) -> Accounts:
        """One account, by name or by id.

        The instance does not go looking for an account on another server that
        it has never seen: :meth:`search_accounts` with ``resolve`` does.

        With ``id``, edges such as ``.statuses()`` skip the lookup and go
        straight to their own request.

        :param account: ``user`` for an account on this instance or
            ``user@host`` for one on another server, with or without a leading
            ``@``, or the address of a profile page.
        :param id: The account's id on this instance, instead of a name. The
            same account has a different id on every instance.
        :raises NotFoundError: When iterated, if the instance knows no such account.
        """
        if (account is None) == (id is None):
            raise ConfigurationError("give an account name or an id")
        if id is not None:
            node = self._one(f"api/v1/accounts/{segment(id)}", params)
            return Accounts(self, node, known=Fixed([{"id": str(id)}]))
        acct = self._acct(str(account))
        return Accounts(self, self._account(acct, params))

    def accounts(
        self, accounts: Many = None, *, ids: Many = None, params: Mapping[str, Any] = {}
    ) -> Accounts:
        """Several accounts, by name or by id. Unknown ones are left out.

        Names take a request each. Ids are looked up 40 at a time, come after
        the names in the instance's own order, and need Mastodon 4.3 or newer.

        :param accounts: Names or addresses, as for :meth:`account`.
        :param ids: Ids of accounts on this instance.
        """

        def fetch(part: list[str]) -> Node[Item]:
            return Paged(Request("GET", "api/v1/accounts", {"id[]": part, **params}), self._page)

        names = map(self._acct, split_list(accounts))
        nodes = [
            several(names, lambda name: self._account(name, params)),
            together(map(str, split_list(ids)), fetch, ACCOUNT_BATCH),
        ]
        return Accounts(self, Concat(nodes))

    def status(self, status: str, /, *, params: Mapping[str, Any] = {}) -> Statuses:
        """One status, by id or by the address of its page.

        An address on another server is resolved through the instance's search,
        which needs an access token and makes the instance fetch the status if
        it does not have it.

        Edges such as ``.replies()`` look the status up first, also when it is
        given by id: the id may be that of a boost, and then they follow the
        status it boosts.

        :param status: The status's id on this instance, or the address of its
            page. An address on this instance has the id in it.
        :raises ConfigurationError: For an address on another server when
            the client has no access token.
        :raises NotFoundError: When iterated, if there is no such status or
            it is not public.
        """
        text = str(filled(status)).strip()
        found = address(text, "server", _ADDRESSES)
        if found and found["host"] != self._host:
            if not self._signed_in:
                raise _CredentialsError(
                    f"{text} is on another server. Looking it up from {self._host} needs "
                    f"an access_token; a client for {found['host']} can read it without one."
                )
            url = text if "://" in text else f"https://{text}"
            return Statuses(self, self._resolve(url, params))
        status_id = named(text, "status", _ADDRESSES, self._host)
        return Statuses(self, self._one(f"api/v1/statuses/{segment(status_id)}", params))

    def hashtag(
        self,
        tag: str,
        /,
        *,
        limit: int | None = None,
        local: bool = False,
        remote: bool = False,
        only_media: bool = False,
        any: Many = None,
        all: Many = None,
        none: Many = None,
        params: Mapping[str, Any] = {},
    ) -> Statuses:
        """Public statuses with a hashtag, newest first.

        Mastodon goes by the first four hashtags in each of ``any``, ``all``
        and ``none``, and ignores the rest.

        :param tag: The hashtag, with or without the ``#``.
        :param limit: Most statuses to return.
        :param local: Only statuses posted on this instance.
        :param remote: Only statuses from other servers. Not with ``local``.
        :param only_media: Only statuses with media attached.
        :param any: Also statuses with any of these hashtags.
        :param all: Only statuses that have all of these hashtags too.
        :param none: Leave out statuses with any of these hashtags.
        """
        options = {**_tag_options(local, remote, only_media, any, all, none), **params}
        return Statuses(self, self._tagged(tag, limit, options))

    def timeline(
        self,
        *,
        limit: int | None = None,
        local: bool = False,
        remote: bool = False,
        only_media: bool = False,
        params: Mapping[str, Any] = {},
    ) -> Statuses:
        """The instance's public timeline, newest first.

        An instance can close this timeline to visitors, or to everyone but its
        moderators. Then the request fails with
        :class:`~socialreaper.AuthenticationError`, or returns nothing even
        with a token. The setting is under ``configuration.timelines_access``
        in what ``api/v2/instance`` answers.

        :param limit: Most statuses to return.
        :param local: Only statuses posted on this instance.
        :param remote: Only statuses from other servers. Not with ``local``.
        :param only_media: Only statuses with media attached.
        """
        options = {**_timeline_options(local, remote, only_media), **params}
        return Statuses(self, self._list("api/v1/timelines/public", limit, STATUSES, options))

    def search_accounts(
        self,
        query: str,
        *,
        limit: int | None = None,
        resolve: bool = False,
        params: Mapping[str, Any] = {},
    ) -> Accounts:
        """Accounts whose name, display name or bio matches ``query``.

        Without a token the API gives the first 40 and no more.

        :param query: Text to look for, or the address of an account, such as
            ``user@host``.
        :param limit: Most accounts to return.
        :param resolve: If ``query`` is the address of an account on another
            server that the instance has not seen, fetch it. Needs a token.
        """
        options = {**_flags(resolve=resolve), **params}
        return Accounts(self, self._search("accounts", query, limit, options))

    def search_statuses(
        self,
        query: str,
        *,
        limit: int | None = None,
        account_id: str | None = None,
        params: Mapping[str, Any] = {},
    ) -> Statuses:
        """Statuses whose text matches ``query``, newest first.

        Needs a token, and an instance with full-text search set up. Without
        either the result is empty. It covers public statuses of accounts that
        opted in to being searched, plus the token owner's own statuses,
        mentions, favourites and bookmarks.

        :param query: Text to look for. It takes operators such as
            ``from:user``, ``has:media``, ``language:en``,
            ``before:2026-01-01`` and ``after:2025-01-01``.
        :param limit: Most statuses to return.
        :param account_id: Only statuses by the account with this id.
        """
        refuse_empty(account_id=account_id)
        options = {"account_id": account_id, **params}
        return Statuses(self, self._search("statuses", query, limit, options))

    def search_hashtags(
        self,
        query: str,
        *,
        limit: int | None = None,
        exclude_unreviewed: bool = False,
        params: Mapping[str, Any] = {},
    ) -> Tags:
        """Hashtags whose name matches ``query``.

        Without a token the API gives the first 40 and no more.

        :param query: Text to look for in the names of hashtags.
        :param limit: Most hashtags to return.
        :param exclude_unreviewed: Only hashtags the instance's moderators have approved.
        """
        options = {**_flags(exclude_unreviewed=exclude_unreviewed), **params}
        return Tags(self, self._search("hashtags", query, limit, options))

    def trending_tags(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Tags:
        """Hashtags that are being used more than usual, strongest trend first.

        :param limit: Most hashtags to return.
        """
        return Tags(self, self._list("api/v1/trends/tags", limit, TRENDS, params))

    def trending_statuses(
        self, *, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Statuses:
        """Statuses that are being boosted and favourited more than usual.

        :param limit: Most statuses to return.
        """
        return Statuses(self, self._list("api/v1/trends/statuses", limit, STATUSES, params))

    def trending_links(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Links:
        """Links that are being shared more than usual.

        :param limit: Most links to return.
        """
        return Links(self, self._list("api/v1/trends/links", limit, TRENDS, params))

    def directory(
        self,
        *,
        limit: int | None = None,
        local: bool = False,
        sort: Literal["active", "new"] = "active",
        params: Mapping[str, Any] = {},
    ) -> Accounts:
        """Accounts that chose to be listed in the instance's profile directory.

        :param limit: Most accounts to return.
        :param local: Only accounts of this instance.
        :param sort: ``active`` for most recently active first, ``new`` for
            newest accounts first.
        """
        options = {**_flags(local=local), "order": sort, **params}
        return Accounts(self, self._list("api/v1/directory", limit, ACCOUNTS, options))
