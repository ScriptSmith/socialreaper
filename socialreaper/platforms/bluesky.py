"""Bluesky, through the AT Protocol's XRPC API.

Most of Bluesky is readable without credentials: profiles, posts, threads,
likes, reposts, quotes, followers, custom feeds, lists and the first page of a
post search. A handle and an app password (made at
https://bsky.app/settings/app-passwords, free) add the rest of a post search or
of a long conversation, the home timeline and the account's own likes.

The client stays anonymous until a call needs the session, because Bluesky
allows an account only about ten logins a day. A session lasts for months
once made: keep :attr:`Bluesky.session` and pass it back to skip the login.

::

    bluesky = Bluesky()
    for item in bluesky.profile("bsky.app").posts(limit=50):
        print(item["post"]["record"]["text"])
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, TypeVar, Unpack, cast
from urllib.parse import urlsplit

from ..auth import Auth, _retire_secret, clean_credential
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
    _CredentialsError,
)
from ..http import Effect, Request, Response, Send, lower_scheme
from ..openapi import OpenAPI, Operation
from ..query import (
    DONE,
    Common,
    Custom,
    Emit,
    Fixed,
    Flow,
    Item,
    Limited,
    Nested,
    Node,
    Page,
    Paged,
    Query,
    Skippable,
    SkipRule,
    State,
    TakeWhile,
)
from ..ratelimit import RateLimit
from ..transport import TransportError
from ..util import (
    When,
    address,
    at_or_after,
    compact,
    excluded,
    filled,
    get,
    handle,
    named,
    refuse_empty,
    rfc3339,
    split_list,
    split_url,
)
from ._several import several, together

__all__ = ["Bluesky"]

Many = str | Iterable[str]
Q = TypeVar("Q", bound=Query[Any])

#: Most items Bluesky returns in one page of any list.
PAGE = 100
#: Most profiles or posts Bluesky looks up in one request.
BATCH = 25

#: Where post search is answered without credentials. The public host refuses it.
SEARCH_URL = "https://api.bsky.app/xrpc"
SEARCH = frozenset({"app.bsky.feed.searchPosts", "app.bsky.feed.searchPostsV2"})
#: Methods that only answer a session. Others are added as Bluesky refuses them.
SESSION_ONLY = frozenset({"app.bsky.feed.getTimeline", "app.bsky.feed.getActorLikes"})

POST = "app.bsky.feed.post"
FEED = "app.bsky.feed.generator"
LIST = "app.bsky.graph.list"
_NOUNS = {POST: "post", FEED: "feed", LIST: "list"}
#: The addresses that are taken for each kind of thing. See :func:`~socialreaper.util.address`.
_ADDRESSES = {
    "account": ("/profile/{handle}", "at://{handle}", "at://{handle}/app.bsky.actor.profile/self"),
    "post": ("/profile/{handle}/post/{key}", f"at://{{handle}}/{POST}/{{key}}"),
    "feed": ("/profile/{handle}/feed/{key}", f"at://{{handle}}/{FEED}/{{key}}"),
    "list": ("/profile/{handle}/lists/{key}", f"at://{{handle}}/{LIST}/{{key}}"),
}
# Any site counts. Bluesky is an open network, and people use other apps for it, such as
# deer.social, that have the same accounts and posts at the same paths. Nothing is ever sent
# to the site, only a name and a key are read from the path.
_SITES = ("bsky.app", "{site}")

#: Error names that mean the thing asked for is not there, whatever the status.
_MISSING_NAMES = frozenset(
    {
        "NotFound",
        "RecordNotFound",
        "HandleNotFound",
        "ActorNotFound",
        "UnknownFeed",
        "UnknownList",
        "AccountTakedown",
        "AccountDeactivated",
    }
)
#: Error names that mean an account is suspended or switched off. About someone
#: else's account they mean it is not there to read; the account's own server
#: answers them with 401 to every request of that account's session.
_ACCOUNT_OFF = frozenset({"AccountTakedown", "AccountDeactivated"})
# A missing profile or handle is a plain InvalidRequest; only the message tells.
_MISSING_TEXT = re.compile(r"not found|could not (?:find|locate)|unable to resolve", re.IGNORECASE)


class _Session(Auth):
    """A password session at the account's service, made on first need and then renewed."""

    refreshable: ClassVar[bool] = True

    def __init__(
        self,
        service: str,
        identifier: str | None,
        password: str | None,
        session: Mapping[str, Any] | str | None,
    ) -> None:
        self.service = service
        self.identifier = identifier and clean_credential(identifier, "identifier")
        self.password = password and clean_credential(password, "app password")
        given = _saved(session)
        self._access: str | None = given.get("accessJwt") or None
        self._refresh: str | None = given.get("refreshJwt") or None
        self._did: str | None = given.get("did") or None
        self._handle: str | None = given.get("handle") or None
        # Tokens no longer in use, oldest first.
        self._replaced: dict[str, None] = {}

    @property
    def session(self) -> dict[str, str] | None:
        if not (self._access or self._refresh):
            return None
        return compact(
            {
                "accessJwt": self._access,
                "refreshJwt": self._refresh,
                "did": self._did,
                "handle": self._handle,
            }
        )

    def needs(self, request: Request) -> bool:
        return request.url.startswith(self.service + "/")

    def ready(self, now: float) -> bool:
        return self._access is not None

    def acquire(self, client: Client) -> Generator[Effect, Any, None]:
        if self._refresh:
            # Renewing takes the refresh token where other calls take the access token.
            headers = {"Authorization": f"Bearer {self._refresh}"}
            response = yield Send(Request("POST", self._url("refreshSession"), headers=headers))
            if self._accept(response):
                return
            self._refuse(client, response, "refreshSession")
            error = self._failure(client, response, "refreshSession", AuthenticationError)
            if error.code in _ACCOUNT_OFF:
                # A login would be turned down for the same reason.
                raise error
            _retire_secret(self._replaced, self._refresh)
            self._refresh = None
        if not (self.identifier and self.password):
            raise AuthenticationError(
                "the session has expired and there is no app_password to log in again with",
                platform=client.name,
            )
        login = {"identifier": self.identifier, "password": self.password}
        response = yield Send(Request("POST", self._url("createSession"), json=login))
        if not self._accept(response):
            self._refuse(client, response, "createSession")
            raise self._failure(client, response, "createSession", AuthenticationError)

    def apply(self, request: Request) -> Request:
        return request.with_headers(Authorization=f"Bearer {self._access}")

    def invalidate(self) -> None:
        _retire_secret(self._replaced, self._access)
        self._access = None

    def secrets(self) -> tuple[str, ...]:
        held = tuple(s for s in (self.password, self._access, self._refresh) if s)
        return (*held, *(value for value in self._replaced if value not in held))

    def _url(self, method: str) -> str:
        return f"{self.service}/xrpc/com.atproto.server.{method}"

    def _accept(self, response: Response) -> bool:
        body = response.json_or_none()
        if not response.ok or not isinstance(body, dict) or not body.get("accessJwt"):
            return False
        access = str(body["accessJwt"])
        refresh = str(body.get("refreshJwt") or "") or None
        for old, new in ((self._access, access), (self._refresh, refresh)):
            if old != new:
                _retire_secret(self._replaced, old)
        self._access, self._refresh = access, refresh
        self._did = str(body.get("did") or "") or self._did
        self._handle = str(body.get("handle") or "") or self._handle
        return True

    def _refuse(self, client: Client, response: Response, method: str) -> None:
        """Raise for a session response that is no verdict on the credentials."""
        if response.status == 429:
            reset = client._until(response.headers.get("ratelimit-reset"))
            if method == "createSession":
                raise self._failure(
                    client,
                    response,
                    method,
                    QuotaExceededError,
                    "Bluesky allows an account about ten logins a day and they are used up. "
                    "Keep one client for the whole run, or pass an earlier client's session",
                    reset,
                )
            raise self._failure(client, response, method, RateLimitError, retry_after=reset)
        if response.status == 408 or response.status >= 500:
            # Raised as a transport failure so that the client retries with its usual backoff.
            raise TransportError(f"Bluesky answered {method} with HTTP {response.status}")

    def _failure(
        self,
        client: Client,
        response: Response,
        method: str,
        cls: type[ApiError],
        message: str = "",
        retry_after: float | None = None,
    ) -> ApiError:
        body = response.json_or_none()
        name = body.get("error") if isinstance(body, dict) else None
        if not message:
            said = str(body.get("message") or name or "") if isinstance(body, dict) else ""
            message = f"could not log in to Bluesky{': ' + said if said else ''}"
            if name == "AuthFactorTokenRequired":
                message += " (use an app password, not the account's own password)"
        # The request that was sent holds the password or a token, so the error gets a bare copy.
        bare = Response(
            response.status, response.headers, response.content, Request("POST", self._url(method))
        )
        return cls(message, platform=client.name, response=bare, code=name, retry_after=retry_after)


def _saved(session: Mapping[str, Any] | str | None) -> Mapping[str, Any]:
    """A session given to the constructor, as a mapping. ``None`` is an empty one."""
    if session is None:
        return {}
    given: Any = session
    if isinstance(session, str):
        try:
            given = json.loads(session)
        except ValueError:
            given = None
    if not isinstance(given, Mapping) or not (given.get("accessJwt") or given.get("refreshJwt")):
        raise _CredentialsError(
            "session must be the session of an earlier client, as a dictionary or as JSON "
            "text, with an accessJwt or a refreshJwt"
        )
    return given


def _stub(item: Any) -> bool:
    """Whether a thread node stands for a reply that was deleted or is blocked."""
    return isinstance(item, dict) and (item.get("notFound") is True or item.get("blocked") is True)


@dataclass(frozen=True)
class _Located(Node[Item]):
    """One record's AT URI in DID form, resolving the handle in it on first use.

    ``getPostThread`` takes a URI with a handle in it; ``getLikes`` and others
    answer HTTP 500 to one. Edges therefore always get the DID form.
    """

    authority: str
    collection: str
    rkey: str

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        if state and state.get("done") is True:
            return
        did = yield from cast("Bluesky", client)._did(self.authority)
        yield Emit({"uri": f"at://{did}/{self.collection}/{self.rkey}"}, DONE)


def _actor(value: str) -> str:
    """A handle or DID, from either, ``@handle``, the address of a profile or an ``at://`` URI."""
    return handle(named(value, "account", _ADDRESSES, *_SITES))


def _record(value: str, collection: str) -> tuple[str, str]:
    """The account and record key of a record given as a bsky.app URL or an ``at://`` URI."""
    noun = _NOUNS[collection]
    found = address(filled(value), noun, _ADDRESSES, *_SITES)
    if found is None:
        raise ConfigurationError(
            f"{value!r} is not a Bluesky {noun}: give its bsky.app URL or at:// URI"
        )
    return found["handle"], found["key"]


def _page_url(post: Item) -> str:
    """The bsky.app address of a post. It has the DID, since the handle can change."""
    actor, key = _record(post["uri"], POST)
    return f"https://bsky.app/profile/{actor}/post/{key}"


def _listed_at(item: Item) -> list[Any]:
    """The times that the place of an item in a feed goes by. A pinned post has none."""
    if item.get("reason"):
        return [get(item, "reason.indexedAt")]
    # Bluesky sorts posts by the earlier of the two. An imported post has an old createdAt.
    return [get(item, "post.record.createdAt"), get(item, "post.indexedAt")]


def _nsid(url: str) -> str:
    """The method name at the end of a request's URL or path."""
    return url.rstrip("/").rsplit("/", 1)[-1]


def _next(response: Response, body: Any) -> Request | None:
    # A page can be short or empty and still have a cursor. Only a missing
    # cursor ends a list.
    cursor = body.get("cursor") if isinstance(body, dict) else None
    if not cursor or not isinstance(cursor, str):
        return None
    return response.request.with_params(cursor=cursor)


class _Query(Query[Item]):
    _client: Bluesky

    def _edge(
        self,
        cls: type[Q],
        method: str,
        key: str,
        name: str,
        limit: int | None,
        params: Mapping[str, Any],
        since: When = None,
    ) -> Q:
        """A query of a list method's items for each item here, passed to it as ``name``."""
        client = self._client
        keep = at_or_after(since, _listed_at)
        return self._each(
            lambda item: client._list(method, key, limit, {name: self._key(item), **params}, keep),
            cls,
        )


class Profiles(_Query):
    """Bluesky accounts. Also what likes and list memberships are read as."""

    def _key(self, item: Item) -> Any:
        # A like holds its account under ``actor`` and a list member under
        # ``subject``; everything else is the profile itself.
        for name in ("actor", "subject"):
            inner = item.get(name)
            if isinstance(inner, dict):
                return inner.get("did")
        return item.get("did")

    def posts(
        self,
        *,
        limit: int | None = None,
        exclude: Many | None = None,
        filter: Literal["posts_with_media", "posts_with_video", "posts_and_author_threads"]
        | None = None,
        include_pins: bool = False,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Each account's own posts and its reposts, newest first.

        Every item wraps a post as ``item["post"]``. A repost says so in
        ``item["reason"]``, and a reply carries what it answers in
        ``item["reply"]``.

        :param limit: Most items per account.
        :param exclude: Leave out ``replies`` or ``reposts``. Bluesky cannot
            leave out both: exclude the replies, and give :meth:`where` a
            function that turns down items with a ``reason``.
        :param filter: Only posts with media (``posts_with_media``) or video
            (``posts_with_video``), or everything but the replies to other
            accounts (``posts_and_author_threads``). Cannot be combined with
            ``exclude``.
        :param include_pins: Put the account's pinned post first.
        :param since: Only posts and reposts from at or after this time. The query
            stops at the first older one, except that a pinned post comes whatever
            its age. A repost counts by when it was made. A post counts by its own
            date, or by when Bluesky got it if that is earlier, so one that was
            imported with an old date is old.
        """
        kinds = excluded(exclude)
        if len(kinds) > 1:
            raise ConfigurationError(
                "Bluesky leaves out replies or reposts, not both: exclude the replies, and "
                "drop items that have a reason with where()"
            )
        if kinds and filter is not None:
            raise ConfigurationError("exclude cannot be combined with filter")
        without = {"replies": "posts_no_replies", "reposts": "posts_and_replies_only"}
        chosen = without[kinds.pop()] if kinds else filter or "posts_with_replies"
        options = {"filter": chosen, "includePins": include_pins or None, **params}
        return self._edge(
            Posts, "app.bsky.feed.getAuthorFeed", "feed", "actor", limit, options, since
        )

    def followers(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Profiles:
        """The accounts that follow each account, newest follower first.

        :param limit: Most followers per account.
        """
        return self._edge(
            Profiles, "app.bsky.graph.getFollowers", "followers", "actor", limit, params
        )

    def following(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Profiles:
        """The accounts that each account follows, most recently followed first.

        :param limit: Most followed accounts per account.
        """
        return self._edge(Profiles, "app.bsky.graph.getFollows", "follows", "actor", limit, params)

    def lists(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Lists:
        """The lists each account has made.

        Bluesky leaves some lists out after it has counted a page, so a
        small ``limit`` can take several requests to fill.

        :param limit: Most lists per account.
        """
        return self._edge(Lists, "app.bsky.graph.getLists", "lists", "actor", limit, params)

    def feeds(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Feeds:
        """The custom feeds each account has made.

        :param limit: Most feeds per account.
        """
        return self._edge(Feeds, "app.bsky.feed.getActorFeeds", "feeds", "actor", limit, params)

    def likes(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Posts:
        """The posts each account has liked, most recently liked first.

        This needs credentials and works only for the account they belong to.
        Any other raises :class:`~socialreaper.NotFoundError`. Its likes are
        public records all the same, which :meth:`Bluesky.paginate` can read
        from the account's own server. The documentation has an example.

        :param limit: Most posts per account.
        """
        self._client._session_needed("reading your own account's likes")
        return self._edge(Posts, "app.bsky.feed.getActorLikes", "feed", "actor", limit, params)


class Posts(_Query):
    """Bluesky posts, bare or wrapped as feeds and threads return them."""

    _common = Common(
        id=["post.uri", "uri"],
        url=lambda item: _page_url(item.get("post") or item),
        author=["post.author.handle", "author.handle"],
        created_at=["post.record.createdAt", "record.createdAt"],
        text=["post.record.text", "record.text"],
    )

    def _key(self, item: Item) -> Any:
        # Feed items and thread nodes hold the post under ``post``.
        post = item.get("post")
        return post.get("uri") if isinstance(post, dict) else item.get("uri")

    def _each(
        self,
        child: Callable[[Any], Node[Any]],
        cls: type[Q],
        *,
        batch: int | None = None,
        skip: tuple[SkipRule, ...] = (),
    ) -> Q:
        # A deleted or blocked reply has no likes, replies or thread to read,
        # and Bluesky answers its address with an error that would end the query.
        def live(item: Any) -> Node[Any]:
            return Fixed([]) if _stub(item) else child(item)

        return super()._each(live, cls, batch=batch, skip=skip)

    def replies(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Posts:
        """The direct replies to each post, as thread nodes with the reply under ``post``.

        They come in one response with no further pages, and Bluesky cuts
        that response at about 200 replies without saying so. For a post with
        more, :meth:`conversation` goes on past that, but can lack some that
        are here. A reply that was deleted or is blocked shows up as a stub
        with no ``post``, and steps chained after this one pass over it.

        :param limit: Most replies per post.
        """

        def parse(response: Response) -> Page[Item]:
            thread = response.json().get("thread")
            return Page(list(thread.get("replies") or []) if isinstance(thread, dict) else [])

        def child(post: Item) -> Node[Item]:
            options = {"uri": self._key(post), "depth": 1, "parentHeight": 0, **params}
            return Limited(
                Paged(Request("GET", "app.bsky.feed.getPostThread", options), parse), limit
            )

        return self._each(child, Posts)

    def conversation(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Posts:
        """The replies in the thread of each post, at any depth, as one flat list, newest first.

        They come from Bluesky's post search, as bare posts. What a reply
        answers is in its ``record``, under ``reply``. The search does not
        stop at about 200 replies as a thread does, but it can lack some that
        :meth:`thread` shows.

        Without credentials Bluesky gives the first page only, 100 replies at
        most, and the query then stops with an
        :class:`~socialreaper.AuthenticationError`, as :meth:`Bluesky.search`
        does.

        This is for the first post of a thread. A post that is a reply itself
        raises :class:`~socialreaper.NotFoundError`, which names the first
        post, and :meth:`~socialreaper.Query.skip_errors` goes past it. The
        ``exclude`` of :meth:`Profiles.posts` leaves out an account's own
        replies, but not the replies that it reposted.

        :param limit: Most replies per post.
        """
        client = self._client
        return self._each(
            lambda item: client._conversation(item.get("post") or item, limit, params), Posts
        )

    def thread(
        self, *, depth: int = 6, parent_height: int = 80, params: Mapping[str, Any] = {}
    ) -> Query[Item]:
        """Each post's thread as one nested object.

        ``item["post"]`` is the post, ``item["replies"]`` its replies, each
        with replies of its own down to ``depth``, and ``item["parent"]``
        the post it answers, and so on upwards.

        :param depth: How many levels of replies to include, up to 1000.
        :param parent_height: How many posts above to include, up to 1000.
        """
        client = self._client

        def child(post: Item) -> Node[Item]:
            options = {
                "uri": self._key(post),
                "depth": depth,
                "parentHeight": parent_height,
                **params,
            }
            return Paged(
                Request("GET", "app.bsky.feed.getPostThread", options), client._object("thread")
            )

        return self._each(child, Query)

    def likes(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Profiles:
        """The likes on each post, newest first: ``item["actor"]`` is the account.

        :param limit: Most likes per post.
        """
        return self._edge(Profiles, "app.bsky.feed.getLikes", "likes", "uri", limit, params)

    def reposts(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Profiles:
        """The accounts that reposted each post.

        :param limit: Most accounts per post.
        """
        return self._edge(
            Profiles, "app.bsky.feed.getRepostedBy", "repostedBy", "uri", limit, params
        )

    def quotes(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Posts:
        """The posts that quote each post, newest first.

        :param limit: Most quoting posts per post.
        """
        return self._edge(Posts, "app.bsky.feed.getQuotes", "posts", "uri", limit, params)


class Feeds(_Query):
    """Custom feeds, which Bluesky calls feed generators."""

    def _key(self, item: Item) -> Any:
        # One feed looked up on its own comes wrapped: {"view": ..., "isOnline": ...}.
        view = item.get("view")
        return view.get("uri") if isinstance(view, dict) else item.get("uri")

    def posts(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Posts:
        """The posts each feed is showing now, in the feed's own order.

        Items have the same shape as :meth:`Profiles.posts`. Some feeds are
        personal and show nothing without a session.

        :param limit: Most items per feed.
        """
        return self._edge(Posts, "app.bsky.feed.getFeed", "feed", "feed", limit, params)


class Lists(_Query):
    """Lists of accounts: curated lists and moderation lists."""

    def _key(self, item: Item) -> Any:
        return item.get("uri")

    def members(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Profiles:
        """The accounts on each list: ``item["subject"]`` is the account.

        :param limit: Most members per list.
        """
        return self._edge(Profiles, "app.bsky.graph.getList", "items", "list", limit, params)

    def posts(
        self, *, limit: int | None = None, since: When = None, params: Mapping[str, Any] = {}
    ) -> Posts:
        """Recent posts by the accounts on each list, newest first, without their reposts.

        Items have the same shape as :meth:`Profiles.posts`.

        :param limit: Most items per list.
        :param since: Only posts from at or after this time, which count by the
            same dates as in :meth:`Profiles.posts`. The query stops at the first
            older one.
        """
        return self._edge(Posts, "app.bsky.feed.getListFeed", "feed", "list", limit, params, since)


class Bluesky(Client):
    """Client for Bluesky's API.

    Works without credentials for public data. Give both to reach what
    Bluesky keeps for signed-in accounts; the client logs in the first time
    a call needs it and not before.

    On the command line::

        socialreaper bluesky profile bsky.app posts --limit 20

    :param identifier: The account's handle, such as ``alice.bsky.social``.
    :param app_password: An app password for it, from
        https://bsky.app/settings/app-passwords.
    :param session: The :attr:`session` of an earlier client, as it is or as
        JSON text, to carry on with instead of logging in again.
    :param service: Where the account logs in. Accounts that Bluesky does not
        host give their own server here.
    :param options: See :class:`~socialreaper.ClientOptions`. ``base_url``
        replaces the address of the public API. Post search always goes to
        https://api.bsky.app, and what needs a session goes to ``service``.
    """

    name: ClassVar[str] = "bluesky"
    title: ClassVar[str] = "Bluesky"
    base_url: ClassVar[str] = "https://public.api.bsky.app/xrpc"
    env: ClassVar[tuple[str, ...]] = ("identifier", "app_password", "session")
    openapi_url: ClassVar[str | None] = "https://endpoints.bsky.app/openapi.bluesky-app.json"
    _page_size_param: ClassVar[str | None] = "limit"

    def __init__(
        self,
        identifier: str | None = None,
        app_password: str | None = None,
        *,
        session: Mapping[str, Any] | str | None = None,
        service: str = "https://bsky.social",
        **options: Unpack[ClientOptions],
    ) -> None:
        if bool(identifier) != bool(app_password):
            raise _CredentialsError(
                "Bluesky needs an identifier and an app_password together, or neither"
            )
        self._service = lower_scheme(service).rstrip("/")
        split_url(self._service, "service")
        self._session: _Session | None = None
        if identifier or session:
            handle = identifier.removeprefix("@") if identifier else None
            self._session = _Session(self._service, handle, app_password, session)
        super().__init__(self._session, **options)
        self._session_only: set[str] = set(SESSION_ONLY)
        self._dids: dict[str, str] = {}

    @property
    def session(self) -> dict[str, str] | None:
        """The session's tokens once the client has logged in, otherwise ``None``.

        A dictionary with ``accessJwt``, ``refreshJwt``, ``did`` and
        ``handle``. Whoever has it can act as the account for up to 90 days,
        so store it like a password. Pass it to a later client as
        ``session=...`` and that client renews it instead of logging in.
        """
        return self._session.session if self._session else None

    # -- hooks ---------------------------------------------------------------

    def _prepare(self, request: Request) -> Request:
        if request.url.startswith(("http://", "https://")):
            return request
        method = _nsid(request.url)
        if method in self._session_only:
            host = f"{self._service}/xrpc"
        elif method in SEARCH:
            host = SEARCH_URL
        else:
            host = self._base_url
        return request.replace(url=f"{host}/{method}")

    def _credential_hosts(self) -> set[str]:
        # The session belongs to the service it was made at. The public hosts take no token.
        return {urlsplit(self._service).netloc.lower()}

    def _bucket(self, request: Request) -> str:
        # Each host counts on its own, and only the account's service says how.
        return urlsplit(self._prepare(request).url).netloc

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if not isinstance(body, dict):
            return Page(body if isinstance(body, list) else [body])
        # Every list names its items differently (feed, posts, followers, ...).
        # What they share is an array with a cursor or a few fields of context
        # beside it. An object that merely contains arrays, as a profile does
        # its labels, has more beside them and is returned whole.
        arrays = [value for value in body.values() if isinstance(value, list)]
        beside = len(body) - len(arrays) - ("cursor" in body)
        if not arrays or ("cursor" not in body and beside > 3):
            return Page([body])
        objects = [a for a in arrays if all(isinstance(entry, dict) for entry in a)]
        # An empty array, such as detectedQueryLanguages, holds objects only
        # vacuously, so one with objects in it comes first.
        filled = [a for a in objects if a]
        return Page((filled or objects or arrays)[0], _next(response, body))

    def _rate_limit(self, response: Response) -> RateLimit | None:
        remaining = response.headers.get("ratelimit-remaining")
        if remaining is None:
            return None
        try:
            return RateLimit(int(remaining), self._until(response.headers.get("ratelimit-reset")))
        except ValueError:
            return None

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        # Bluesky answers 400 for a missing post and for an expired token
        # alike, so the name in the body decides before the status does. The
        # servers in front of it answer with HTML or nothing at all.
        body = response.json_or_none()
        name = str(body.get("error") or "") if isinstance(body, dict) else ""
        message = str(body.get("message") or "") if isinstance(body, dict) else ""
        code = name or None
        status = response.status
        if status == 429 or name == "RateLimitExceeded":
            wait = self._retry_after(response)
            if wait is None:
                wait = self._until(response.headers.get("ratelimit-reset"))
            return self._failure(
                response, RateLimitError, message=message, code=code, retry_after=wait
            )
        if name in ("ExpiredToken", "InvalidToken"):
            return self._failure(response, AuthenticationError, message=message, code=code)
        if name in _ACCOUNT_OFF and status == 401:
            # The session's own account: no other parent would fare any better.
            return self._failure(response, AuthenticationError, message=message or name, code=code)
        if name in _MISSING_NAMES or (status == 400 and _MISSING_TEXT.search(message)):
            return self._failure(response, NotFoundError, message=message or name, code=code)
        if name in ("BlockedActor", "BlockedByActor"):
            return self._failure(response, ForbiddenError, message=message or name, code=code)
        if status == 501:
            # An unknown method. Not a server failure worth retrying.
            return self._failure(response, BadRequestError, message=message or name, code=code)
        if status in (401, 403) and not response.credentials_sent:
            return self._refused(response, message, code)
        return self._failure(response, message=message or name, code=code)

    def _refused(self, response: Response, message: str, code: str | None) -> ApiError:
        """The error for a request that was turned away for having no session."""
        method = _nsid(response.request.url)
        if self._session is not None:
            text = message or f"{method} was refused without a session"
        elif method in SEARCH:
            text = (
                "Bluesky refused this post search without credentials (it gives away "
                "the first page of results at most): pass identifier and app_password"
            )
        else:
            text = f"{method} needs credentials: pass identifier and app_password"
        return self._failure(response, AuthenticationError, message=text, code=code)

    def _recover(self, error: ApiError) -> bool:
        """Send a method that was refused without a session through the session from now on."""
        response = error.response
        if (
            self._session is None
            or not isinstance(error, AuthenticationError)
            or response is None
            or response.credentials_sent
            or response.request.url.startswith(("http://", "https://"))
        ):
            return False
        self._session_only.add(_nsid(response.request.url))
        return True

    def _operation_request(
        self, spec: OpenAPI, operation: Operation, arguments: Mapping[str, Any]
    ) -> Request:
        # The description names the public host first. Leaving the host out
        # lets each method go where it is answered.
        return operation.request("", **arguments)

    # -- building blocks -----------------------------------------------------

    def _session_needed(self, what: str) -> None:
        if self._session is None:
            raise _CredentialsError(f"{what} needs an identifier and an app_password")

    def _items(self, key: str) -> Callable[[Response], Page[Item]]:
        """A page parser for a list whose items are under ``key``."""

        def parse(response: Response) -> Page[Item]:
            body = response.json()
            return Page(list(body.get(key) or []), _next(response, body))

        return parse

    def _object(self, key: str | None = None) -> Callable[[Response], Page[Item]]:
        """A page parser for one object: the response itself, or what is under ``key``."""

        def parse(response: Response) -> Page[Item]:
            body = response.json()
            return Page([body if key is None else body[key]])

        return parse

    def _list(
        self,
        method: str,
        key: str,
        limit: int | None,
        params: Mapping[str, Any],
        keep: Callable[[Item], bool] | None = None,
    ) -> Node[Item]:
        """A node for a list method, asking for no bigger a page than ``limit`` needs.

        The list ends at the first item that ``keep`` turns down.
        """
        request = Request("GET", method, {"limit": self._page_size(limit, PAGE), **params})
        items: Node[Item] = Paged(request, self._items(key))
        return Limited(TakeWhile(items, keep) if keep else items, limit)

    def _refuse_reply(self, post: Item) -> None:
        """Raise for a post that is a reply, as the search takes the first post of a thread."""
        if reply := post["record"].get("reply"):
            raise NotFoundError(
                f"{post['uri']} is a reply, and a conversation starts at the first post of the "
                f"thread, {reply['root']['uri']}",
                platform=self.name,
            )

    def _conversation(self, post: Item, limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        """A node for every reply in the thread that ``post`` starts.

        ``post`` can be its address alone. The search finds nothing for a reply, as for a
        post that nobody has answered, and only then is the post looked up.
        """
        lookup = "app.bsky.feed.getPosts"
        found = self._items("posts")

        def parse(response: Response) -> Page[Item]:
            page = found(response)
            if _nsid(response.request.url) == lookup:
                if not page.items:
                    raise self._failure(response, NotFoundError, message="no such post")
                self._refuse_reply(page.items[0])
                return Page([])
            if page.items or page.next or "cursor" in response.request.params or "record" in post:
                return page
            return Page([], Request("GET", lookup, {"uris": [post["uri"]]}))

        def refused() -> Generator[Any, Any, None]:
            self._refuse_reply(post)
            yield from ()

        if "record" in post and "reply" in post["record"]:
            return Limited(Custom(refused), limit)
        options = {
            "threadRootUri": post["uri"],
            "allTime": True,
            "sort": "recent",
            # Bluesky leaves hidden replies out of a page after it has counted it, and the page
            # after it needs credentials. A page as small as the limit would often fall short.
            "limit": self._page_size(None, PAGE),
            **params,
        }
        request = Request("GET", "app.bsky.feed.searchPostsV2", options)
        return Limited(Paged(request, parse), limit)

    def _did(self, actor: str) -> Generator[Effect, Any, str]:
        """The DID of a handle, asked for once and then remembered."""
        if actor.startswith("did:"):
            return actor
        handle = actor.lower()
        if handle not in self._dids:
            request = Request.get("com.atproto.identity.resolveHandle", handle=handle)
            response = yield from self._exchange(request)
            self._dids[handle] = str(response.json()["did"])
        return self._dids[handle]

    def _located(self, value: str, collection: str) -> Node[Item]:
        """A node that yields ``{"uri": ...}`` for a record given as a URL or URI."""
        authority, rkey = _record(value, collection)
        return Skippable(_Located(authority, collection, rkey))

    # -- starting points -----------------------------------------------------

    def profile(self, actor: str, /, *, params: Mapping[str, Any] = {}) -> Profiles:
        """One account, with its description and its follower, follow and post counts.

        Its edges, such as ``.posts()``, go straight to their own request
        without looking the profile up first, so
        :meth:`~socialreaper.Query.with_parent` on them adds the handle or DID
        read from ``actor``, not one looked up.

        :param actor: A handle (``bsky.app`` or ``@bsky.app``), a DID
            (``did:plc:...``) or the address of a profile, on bsky.app or in another
            app that has it at the same path.
        :raises NotFoundError: When iterated, if there is no such account.
        """
        who = _actor(actor)
        request = Request("GET", "app.bsky.actor.getProfile", {"actor": who, **params})
        node = Skippable(Paged(request, self._object()))
        return Profiles(self, node, known=Fixed([{"did": who}]))

    def profiles(self, actors: Many, /, *, params: Mapping[str, Any] = {}) -> Profiles:
        """Several accounts, by handle, DID or profile URL. Unknown ones are left out.

        :param actors: What :meth:`profile` takes, as a list or as text with commas.
        """

        def fetch(part: list[str]) -> Node[Item]:
            request = Request("GET", "app.bsky.actor.getProfiles", {"actors": part, **params})
            return Paged(request, self._items("profiles"))

        def names(profile: Item) -> tuple[Any, Any]:
            return profile.get("did"), profile.get("handle")

        wanted = map(_actor, split_list(actors))
        return Profiles(self, together(wanted, fetch, BATCH, names, same=str.casefold))

    def post(self, post: str, /, *, params: Mapping[str, Any] = {}) -> Posts:
        """One post, with its text, embeds and its like, repost, reply and quote counts.

        Its edges, such as ``.likes()``, go straight to their own request
        without fetching the post first.

        :param post: The post's bsky.app URL
            (``https://bsky.app/profile/bsky.app/post/3l6oveex3ii2l``) or its
            ``at://`` URI.
        :raises NotFoundError: When iterated, if there is no such post.
        """
        located = self._located(post, POST)

        def parse(response: Response) -> Page[Item]:
            found = response.json().get("posts") or []
            if not found:
                raise self._failure(response, NotFoundError, message="no such post")
            return Page(found[:1])

        def child(item: Item) -> Node[Item]:
            request = Request("GET", "app.bsky.feed.getPosts", {"uris": [item["uri"]], **params})
            return Paged(request, parse)

        return Posts(self, Nested(located, child), known=located)

    def posts(self, posts: Many, /, *, params: Mapping[str, Any] = {}) -> Posts:
        """Several posts, by bsky.app URL or ``at://`` URI. Unknown ones are left out.

        :param posts: The posts' bsky.app URLs or ``at://`` URIs.
        """
        located = several(split_list(posts), lambda post: self._located(post, POST), same=str)

        def fetch(uris: list[str]) -> Node[Item]:
            request = Request("GET", "app.bsky.feed.getPosts", {"uris": uris, **params})
            return Paged(request, self._items("posts"))

        def uri(item: Item) -> Any:
            return item.get("uri")

        return Posts(self, together(located, fetch, BATCH, uri, wants=uri))

    def search(
        self,
        query: str,
        *,
        limit: int | None = None,
        sort: Literal["latest", "top"] = "latest",
        since: When = None,
        until: When = None,
        author: str | None = None,
        mentions: str | None = None,
        language: str | None = None,
        domain: str | None = None,
        url: str | None = None,
        tag: Many | None = None,
        params: Mapping[str, Any] = {},
    ) -> Posts:
        """Posts that match a search.

        Without credentials Bluesky gives the first page only, 100 posts at
        most, and the query then stops with an
        :class:`~socialreaper.AuthenticationError`. With credentials the
        client logs in at that point and carries on.

        :param query: What to look for. Quotes make a phrase, and
            ``from:handle``, ``#tag`` and ``lang:en`` work as in the app.
        :param limit: Most posts to return.
        :param sort: ``latest`` or ``top``.
        :param since: Only posts from this time on.
        :param until: Only posts before this time.
        :param author: Only posts by this account, given as in :meth:`profile`.
        :param mentions: Only posts that mention this account, given the same way.
        :param language: Only posts in this language, as a code such as ``en``.
        :param domain: Only posts that link to this domain.
        :param url: Only posts that link to this URL.
        :param tag: Only posts with this hashtag, or with all of these,
            written without the ``#``.
        """
        refuse_empty(language=language, domain=domain, url=url)
        filters: dict[str, Any] = {
            "q": query,
            "sort": sort,
            "since": rfc3339(since),
            "until": rfc3339(until),
            "author": None if author is None else _actor(author),
            "mentions": None if mentions is None else _actor(mentions),
            "lang": language,
            "domain": domain,
            "url": url,
            "tag": split_list(tag) or None,
            **params,
        }
        return Posts(self, self._list("app.bsky.feed.searchPosts", "posts", limit, filters))

    def search_profiles(
        self, query: str, *, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Profiles:
        """Accounts whose name, handle or description matches a search.

        :param query: Text to look for in names, handles and descriptions.
        :param limit: Most accounts to return.
        """
        return Profiles(
            self, self._list("app.bsky.actor.searchActors", "actors", limit, {"q": query, **params})
        )

    def timeline(
        self, *, limit: int | None = None, since: When = None, params: Mapping[str, Any] = {}
    ) -> Posts:
        """The home timeline of the account the credentials belong to, newest first.

        Items have the same shape as :meth:`Profiles.posts`.

        :param limit: Most items to return.
        :param since: Only posts and reposts from at or after this time, which count
            by the same dates as in :meth:`Profiles.posts`. The query stops at the
            first older one.
        """
        self._session_needed("the home timeline")
        keep = at_or_after(since, _listed_at)
        return Posts(self, self._list("app.bsky.feed.getTimeline", "feed", limit, params, keep))

    def feed(self, feed: str, /, *, params: Mapping[str, Any] = {}) -> Feeds:
        """One custom feed: who made it, its description and whether it is online.

        The description is under ``view``. ``.posts()`` reads the feed itself.

        :param feed: The feed's bsky.app URL
            (``https://bsky.app/profile/bsky.app/feed/whats-hot``) or its
            ``at://`` URI.
        :raises NotFoundError: When iterated, if there is no such feed.
        """
        located = self._located(feed, FEED)

        def child(item: Item) -> Node[Item]:
            request = Request(
                "GET", "app.bsky.feed.getFeedGenerator", {"feed": item["uri"], **params}
            )
            return Paged(request, self._object())

        return Feeds(self, Nested(located, child), known=located)

    # Defined last: inside the class, a method called ``list`` hides the built-in.
    def list(self, list: str, /, *, params: Mapping[str, Any] = {}) -> Lists:
        """One list of accounts: its name, purpose, maker and size.

        ``.members()`` reads the accounts on it and ``.posts()`` what they post.

        :param list: The list's bsky.app URL
            (``https://bsky.app/profile/bsky.app/lists/3lvpca43j5z26``) or
            its ``at://`` URI.
        :raises NotFoundError: When iterated, if there is no such list.
        """
        located = self._located(list, LIST)

        def child(item: Item) -> Node[Item]:
            # The list comes with a page of its members; one is the least to ask for.
            request = Request(
                "GET", "app.bsky.graph.getList", {"list": item["uri"], "limit": 1, **params}
            )
            return Paged(request, self._object("list"))

        return Lists(self, Nested(located, child), known=located)
