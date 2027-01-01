"""Twitch, through the Helix API.

Needs an application registered as
https://dev.twitch.tv/docs/authentication/register-app/ describes (free, the
account needs two-factor authentication). Its client id and secret are
traded for an app access token, which reads public data: users, channels,
live streams, videos, clips, games, teams and search. Follower lists,
subscribers and chat need a user token that the broadcaster grants, and are
not covered here.

::

    twitch = Twitch(client_id="...", client_secret="...")
    for video in twitch.user("twitchdev").videos(limit=50):
        print(video["title"])
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any, ClassVar, Literal, Unpack

from ..auth import Auth, ClientCredentialsAuth, clean_credential
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    _CredentialsError,
)
from ..http import Request, Response
from ..query import (
    Common,
    Concat,
    Fixed,
    Item,
    Limited,
    Lookup,
    Nested,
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
    at_or_after,
    compact,
    filled,
    filled_list,
    handle,
    named,
    refuse_empty,
    rfc3339,
    split_list,
    unique,
)
from ._several import together

__all__ = ["Twitch"]

Many = str | Iterable[str] | None
VideoType = Literal["all", "archive", "highlight", "upload"]
VideoSort = Literal["time", "trending", "views"]
VideoPeriod = Literal["all", "day", "week", "month"]

#: Most ids or logins Helix accepts in one request.
BATCH = 100
#: Most items in one page of a list.
PAGE = 100
#: Most broadcasts in one page of a schedule.
SCHEDULE_PAGE = 25

#: The host of Twitch's website.
SITE = "twitch.tv"
#: The addresses that are taken for each kind of thing. See :func:`~socialreaper.util.address`.
_ADDRESSES = {
    "user": ("/{login}",),
    "video": ("/videos/{id:d}", "/{login}/video/{id:d}", "/{login}/v/{id:d}"),
    "clip": (
        "/{login}/clip/{id}",
        "/clip/{id}",
        "clips.twitch.tv/embed?clip={id}",
        "clips.twitch.tv/{id}",
    ),
    "team": ("/team/{name}",),
}


class _TokenAuth(Auth):
    """A token the caller already has. Helix wants the client id next to it."""

    def __init__(self, client_id: str, token: str) -> None:
        self.client_id = clean_credential(client_id, "client id", header=True)
        self.token = clean_credential(token, "access token", header=True)

    def apply(self, request: Request) -> Request:
        return request.with_headers(
            **{"Authorization": f"Bearer {self.token}", "Client-Id": self.client_id}
        )

    def secrets(self) -> tuple[str, ...]:
        return (self.client_id, self.token)


class _Query(Query[Item]):
    _client: Twitch


class Users(_Query):
    """Twitch users. Also what searches for channels return."""

    def _key(self, item: Item) -> Any:
        # Users and channel search results have ``id``; streams, videos and
        # team members name the user ``user_id``; clips ``broadcaster_id``.
        return item.get("user_id") or item.get("broadcaster_id") or item.get("id")

    def videos(
        self,
        *,
        limit: int | None = None,
        type: VideoType = "all",
        sort: VideoSort = "time",
        period: VideoPeriod = "all",
        language: str | None = None,
        since: When = None,
        params: Mapping[str, Any] = {},
    ) -> Videos:
        """Each user's videos, newest first.

        :param limit: Most videos per user.
        :param type: ``all``, ``archive`` (past broadcasts), ``highlight`` or ``upload``.
        :param sort: ``time``, ``trending`` or ``views``.
        :param period: ``all``, ``day``, ``week`` or ``month``.
        :param language: Only videos in this language, as an ISO 639-1 code.
        :param since: Only videos published at or after this time. The query stops
            at the first older one. Needs the default ``sort``, ``time``.
        """
        client = self._client
        refuse_empty(language=language)
        keep = at_or_after(since, lambda video: [video.get("published_at")])
        options = compact(
            {"type": type, "sort": sort, "period": period, "language": language, **params}
        )
        by = options.get("sort", "time")
        if keep and by != "time":
            raise ConfigurationError(
                f"since cannot be combined with sort={by!r}: only sort='time' is by date"
            )
        return self._each(
            lambda user: client._list(
                "videos", limit, {"user_id": self._key(user), **options}, keep=keep
            ),
            Videos,
        )

    def clips(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        featured: bool | None = None,
        params: Mapping[str, Any] = {},
    ) -> Clips:
        """Each user's clips, most viewed first.

        Twitch returns about 1,000 clips per query at most. To get more, ask
        for one stretch of time after another with ``since`` and ``until``.

        :param limit: Most clips per user.
        :param since: Only clips made at or after this time. Without ``until``,
            it covers one week.
        :param until: Only clips made before this time. It needs ``since``,
            because Twitch ignores it on its own.
        :param featured: Only featured clips (true) or only the rest (false).
        """
        client = self._client
        options = _clip_options(since, until, featured, params)
        return self._each(
            lambda user: client._list(
                "clips", limit, {"broadcaster_id": self._key(user), **options}
            ),
            Clips,
        )

    def streams(self, *, params: Mapping[str, Any] = {}) -> Streams:
        """The live stream of each user who is live right now."""
        client = self._client
        return self._look_up(
            lambda ids: client._list("streams", None, {"user_id": ids, **params}),
            Streams,
            size=BATCH,
            has=lambda stream: stream.get("user_id"),
        )

    def channels(self, *, params: Mapping[str, Any] = {}) -> Query[Item]:
        """Each user's channel information: title, category, language and tags."""
        client = self._client
        return self._look_up(
            lambda ids: client._list("channels", None, {"broadcaster_id": ids, **params}),
            Query,
            size=BATCH,
            has=lambda channel: channel.get("broadcaster_id"),
        )

    def schedule(
        self, *, limit: int | None = None, start_time: When = None, params: Mapping[str, Any] = {}
    ) -> Query[Item]:
        """The upcoming broadcasts on each user's schedule.

        A channel without a schedule has none; that is not an error.

        :param limit: Most broadcasts per user.
        :param start_time: Start from this time instead of now.
        """
        client = self._client

        def child(user: Item) -> Node[Item]:
            options = {
                "broadcaster_id": self._key(user),
                "start_time": rfc3339(start_time),
                "first": client._page_size(limit, SCHEDULE_PAGE),
                **params,
            }
            return Limited(Paged(Request("GET", "schedule", options), client._schedule_page), limit)

        return self._each(child, Query, skip=(NotFoundError,))

    def teams(self, *, params: Mapping[str, Any] = {}) -> Teams:
        """The teams each user's channel belongs to."""
        client = self._client
        return self._each(
            lambda user: client._list(
                "teams/channel", None, {"broadcaster_id": self._key(user), **params}, paged=False
            ),
            Teams,
        )

    def emotes(self, *, params: Mapping[str, Any] = {}) -> Query[Item]:
        """The custom emotes of each user's channel."""
        client = self._client
        return self._each(
            lambda user: client._list(
                "chat/emotes", None, {"broadcaster_id": self._key(user), **params}, paged=False
            ),
            Query,
        )


class Games(_Query):
    """Games and other categories that people stream under."""

    def _key(self, item: Item) -> Any:
        return item.get("game_id") or item.get("id")

    def streams(
        self, *, limit: int | None = None, language: Many = None, params: Mapping[str, Any] = {}
    ) -> Streams:
        """The live streams in each game, most viewers first.

        :param limit: Most streams per game.
        :param language: Only streams in this language or these, as ISO 639-1 codes.
        """
        client = self._client
        filters = {"language": split_list(language), **params}
        return self._each(
            lambda game: client._list("streams", limit, {"game_id": self._key(game), **filters}),
            Streams,
        )

    def videos(
        self,
        *,
        limit: int | None = None,
        type: VideoType = "all",
        sort: VideoSort = "time",
        period: VideoPeriod = "all",
        language: str | None = None,
        params: Mapping[str, Any] = {},
    ) -> Videos:
        """Videos of each game. Twitch returns 500 per game at most.

        :param limit: Most videos per game.
        :param type: ``all``, ``archive`` (past broadcasts), ``highlight`` or
            ``upload``.
        :param sort: ``time``, ``trending`` or ``views``.
        :param period: ``all``, ``day``, ``week`` or ``month``.
        :param language: Only videos in this language, as an ISO 639-1 code.
        """
        client = self._client
        refuse_empty(language=language)
        options = compact({"type": type, "sort": sort, "period": period, "language": language})
        return self._each(
            lambda game: client._list(
                "videos", limit, {"game_id": self._key(game), **options, **params}
            ),
            Videos,
        )

    def clips(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        until: When = None,
        featured: bool | None = None,
        params: Mapping[str, Any] = {},
    ) -> Clips:
        """Clips of each game, most viewed first.

        :param limit: Most clips per game.
        :param since: Only clips made at or after this time. Without ``until``,
            it covers one week.
        :param until: Only clips made before this time. It needs ``since``,
            because Twitch ignores it on its own.
        :param featured: Only featured clips (true) or only the rest (false).
        """
        client = self._client
        options = _clip_options(since, until, featured, params)
        return self._each(
            lambda game: client._list("clips", limit, {"game_id": self._key(game), **options}),
            Clips,
        )


class Streams(_Query):
    """Live streams."""

    def users(self, *, params: Mapping[str, Any] = {}) -> Users:
        """The user who is broadcasting each stream."""
        return _users_of(self, "user_id", params)

    def games(self, *, params: Mapping[str, Any] = {}) -> Games:
        """The game each stream is in."""
        return _games_of(self, params)


class Videos(_Query):
    """Videos: past broadcasts, highlights and uploads."""

    _common = Common(
        id="id",
        url="url",
        author="user_login",
        created_at="created_at",
        title="title",
        text="description",
    )

    def users(self, *, params: Mapping[str, Any] = {}) -> Users:
        """The user who owns each video."""
        return _users_of(self, "user_id", params)


class Clips(_Query):
    """Clips: short excerpts that viewers cut from streams."""

    # The API has the login of neither the viewer nor the broadcaster.
    _common = Common(
        id="id",
        url="url",
        author="creator_name",
        created_at="created_at",
        title="title",
        text=None,
    )

    def broadcasters(self, *, params: Mapping[str, Any] = {}) -> Users:
        """The user whose stream each clip was cut from."""
        return _users_of(self, "broadcaster_id", params)

    def creators(self, *, params: Mapping[str, Any] = {}) -> Users:
        """The user who made each clip."""
        return _users_of(self, "creator_id", params)

    def games(self, *, params: Mapping[str, Any] = {}) -> Games:
        """The game each clip shows."""
        return _games_of(self, params)


class Teams(_Query):
    """Teams: groups of channels."""

    def users(self, *, params: Mapping[str, Any] = {}) -> Users:
        """The members of each team, as full user objects.

        A team fetched with :meth:`Twitch.team` already lists its members
        under ``users``, with their ids and names only.
        """
        client = self._client

        def members(team: Item) -> Node[Item]:
            ids = unique(member["user_id"] for member in team.get("users") or ())
            return Lookup(Fixed(ids), client._fetch("users", "id", params), BATCH)

        def child(team: Item) -> Node[Item]:
            if "users" in team:
                return members(team)
            # Teams listed for a channel come without their members.
            return Nested(client._one("teams", "team", {"id": team["id"]}), members)

        return self._each(child, Users)


def _login(value: Any) -> str:
    """The login name in ``name``, ``@name`` or the address of a channel."""
    return handle(named(value, "user", _ADDRESSES, SITE))


def _users_of(query: _Query, field: str, params: Mapping[str, Any]) -> Users:
    return query._look_up(
        query._client._fetch("users", "id", params),
        Users,
        size=BATCH,
        wants=lambda item: item.get(field) or None,
    )


def _games_of(query: _Query, params: Mapping[str, Any]) -> Games:
    def game(item: Item) -> str | None:
        # Twitch uses "" and "0" for "no game".
        found = item.get("game_id")
        return None if found in ("", "0") else found

    return query._look_up(
        query._client._fetch("games", "id", params), Games, size=BATCH, wants=game
    )


def _clip_options(
    since: When, until: When, featured: bool | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    options = compact(
        {
            "started_at": rfc3339(since),
            "ended_at": rfc3339(until),
            "is_featured": featured,
            **params,
        }
    )
    if "ended_at" in options and "started_at" not in options:
        raise ConfigurationError("until needs since: Twitch ignores it on its own")
    return options


class Twitch(Client):
    """Client for the Twitch Helix API.

    On the command line::

        socialreaper twitch user twitchdev videos --limit 20

    :param client_id: The application's client id.
    :param client_secret: The application's client secret. The client uses it
        to get an app access token, and a new one whenever that expires.
    :param access_token: A token you already have, app or user, to use
        instead. It is not renewed.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "twitch"
    title: ClassVar[str] = "Twitch"
    base_url: ClassVar[str] = "https://api.twitch.tv/helix"
    env: ClassVar[tuple[str, ...]] = ("client_id", "client_secret", "access_token")

    TOKEN_URL: ClassVar[str] = "https://id.twitch.tv/oauth2/token"
    _page_size_param: ClassVar[str | None] = "first"

    def __init__(
        self,
        client_id: str,
        client_secret: str | None = None,
        access_token: str | None = None,
        **options: Unpack[ClientOptions],
    ) -> None:
        if access_token:
            auth: Auth = _TokenAuth(client_id, access_token)
        elif client_secret:
            auth = ClientCredentialsAuth(
                self.TOKEN_URL, client_id, client_secret, headers={"Client-Id": client_id}
            )
        else:
            raise _CredentialsError("Twitch needs a client_secret or an access_token")
        super().__init__(auth, **options)

    # -- hooks ---------------------------------------------------------------

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        data = body.get("data")
        if isinstance(data, dict):
            items: list[Item] = [data]
        else:
            items = list(data or [])
        return Page(items, self._next(response, body, bool(items)))

    def _schedule_page(self, response: Response) -> Page[Item]:
        # The schedule's list is one level down, at data.segments.
        body = response.json()
        segments = (body.get("data") or {}).get("segments") or []
        return Page(segments, self._next(response, body, bool(segments)))

    @staticmethod
    def _next(response: Response, body: dict[str, Any], more: bool) -> Request | None:
        pagination = body.get("pagination")
        cursor = pagination.get("cursor") if isinstance(pagination, dict) else None
        # Some lists hand out a cursor with their last page; an empty page ends them.
        if not cursor or not more:
            return None
        return response.request.with_params(after=cursor)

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
        body = response.json_or_none()
        message = (
            str(body.get("message") or body.get("error") or "") if isinstance(body, dict) else ""
        )
        if response.status == 429:
            # No Retry-After: the bucket is full again at Ratelimit-Reset. With
            # points left, something else throttled the request, and the
            # client backs off instead.
            wait = None
            if response.headers.get("ratelimit-remaining") == "0":
                wait = self._until(response.headers.get("ratelimit-reset"))
            return self._failure(response, RateLimitError, message=message, retry_after=wait)
        if response.status == 401 and message.lower().startswith("missing scope"):
            # A token that is valid but not allowed; a new app token would not help.
            return self._failure(response, ForbiddenError, message=message)
        return self._failure(response, message=message)

    # -- building blocks -----------------------------------------------------

    def _list(
        self,
        path: str,
        limit: int | None,
        params: Mapping[str, Any],
        *,
        paged: bool = True,
        keep: Callable[[Item], bool] | None = None,
    ) -> Node[Item]:
        """A node for a list endpoint. ``paged=False`` for those that take no ``first``.

        The list ends at the first item that ``keep`` turns down.
        """
        query = dict(params)
        if paged:
            query.setdefault("first", self._page_size(limit, PAGE))
        items: Node[Item] = Paged(Request("GET", path, query), self._page)
        return Limited(TakeWhile(items, keep) if keep else items, limit)

    def _lookup(
        self, path: str, field: str, values: list[str], params: Mapping[str, Any] | None = None
    ) -> Node[Item]:
        """A node that looks objects up by id or name, 100 per request.

        ``field`` is both the parameter and what the objects have it in.
        """
        return together(
            values,
            self._fetch(path, field, params or {}),
            BATCH,
            lambda item: item.get(field),
            same=str if field == "id" else str.casefold,
        )

    def _fetch(
        self, path: str, field: str, params: Mapping[str, Any]
    ) -> Callable[[list[Any]], Node[Item]]:
        """What makes the node for the objects with some ids, in one request."""
        return lambda ids: Paged(Request("GET", path, {field: ids, **params}), self._page)

    def _one(self, path: str, what: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object that must exist. Helix answers 200 and no data if not."""

        def parse(response: Response) -> Page[Item]:
            page = self._page(response)
            if not page.items:
                raise self._failure(response, NotFoundError, message=f"no such {what}")
            return Page(page.items[:1])

        return Skippable(Paged(Request("GET", path, params), parse))

    # -- starting points -----------------------------------------------------

    def user(
        self, login: str | None = None, *, id: str | None = None, params: Mapping[str, Any] = {}
    ) -> Users:
        """One user, by login name or by id.

        With ``id``, edges such as ``.videos()`` skip the lookup and go
        straight to their own request.

        :param login: The user's login name, with or without an ``@``, or the
            address of the channel, ``https://twitch.tv/<login>``.
        :param id: The numeric user id, instead of a login name.
        :raises NotFoundError: When iterated, if there is no such user.
        """
        if (login is None) == (id is None):
            raise ConfigurationError("give a login or an id")
        selector = {"login": _login(login)} if login is not None else {"id": filled(id)}
        known = None if id is None else Fixed([{"id": str(id)}])
        return Users(self, self._one("users", "user", {**selector, **params}), known=known)

    def users(
        self, logins: Many = None, *, ids: Many = None, params: Mapping[str, Any] = {}
    ) -> Users:
        """Several users, by login name or by id. Unknown ones are left out.

        :param logins: Login names, or the addresses of channels.
        :param ids: Numeric user ids.
        """
        nodes = [
            self._lookup("users", "login", [_login(n) for n in split_list(logins)], params),
            self._lookup("users", "id", split_list(ids), params),
        ]
        return Users(self, Concat(nodes))

    def game(
        self,
        name: str | None = None,
        *,
        id: str | None = None,
        igdb_id: str | None = None,
        params: Mapping[str, Any] = {},
    ) -> Games:
        """One game or category, by exact name, Twitch id or IGDB id.

        :param name: The exact name of the game or category.
        :param id: Its id on Twitch, instead of a name.
        :param igdb_id: Its id on IGDB, instead of a name.
        :raises NotFoundError: When iterated, if there is no such game.
        """
        refuse_empty(name=name, id=id, igdb_id=igdb_id)
        selector = compact({"name": name, "id": id, "igdb_id": igdb_id})
        if len(selector) != 1:
            raise ConfigurationError("give exactly one of name, id and igdb_id")
        known = None if id is None else Fixed([{"id": str(id)}])
        return Games(self, self._one("games", "game", {**selector, **params}), known=known)

    def games(
        self, names: Many = None, *, ids: Many = None, params: Mapping[str, Any] = {}
    ) -> Games:
        """Several games, by exact name or by id. Unknown ones are left out.

        :param names: Exact names of games or categories.
        :param ids: Their ids on Twitch.
        """
        return Games(
            self,
            Concat(
                [
                    self._lookup("games", "name", filled_list(names), params),
                    self._lookup("games", "id", split_list(ids), params),
                ]
            ),
        )

    def top_games(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> Games:
        """Games ordered by how many people are watching them now.

        :param limit: Most games to return.
        """
        return Games(self, self._list("games/top", limit, params))

    def streams(
        self,
        *,
        limit: int | None = None,
        game_id: Many = None,
        user_id: Many = None,
        user_login: Many = None,
        language: Many = None,
        type: Literal["live", "all"] | None = None,
        params: Mapping[str, Any] = {},
    ) -> Streams:
        """Streams that are live now, most viewers first.

        Each filter takes one value or up to 100. The list follows live
        viewer counts, so on a long crawl a stream can show up twice or be
        missed.

        :param limit: Most streams to return.
        :param game_id: Only streams in these games.
        :param user_id: Only streams by these users.
        :param user_login: Only streams by these users, given as for :meth:`users`.
        :param language: Only streams in these languages, as ISO 639-1 codes.
        :param type: ``live`` or ``all``.
        """
        filters: dict[str, Any] = {
            "game_id": split_list(game_id),
            "user_id": split_list(user_id),
            "user_login": [_login(name) for name in split_list(user_login)],
            "language": split_list(language),
            "type": type,
        }
        return Streams(self, self._list("streams", limit, {**filters, **params}))

    def video(self, id: str, /, *, params: Mapping[str, Any] = {}) -> Videos:
        """One video, by id or by its address.

        :param id: The video's id, or its address, ``https://twitch.tv/videos/<id>``.
        :raises NotFoundError: When iterated, if there is no such video.
        """
        wanted = named(id, "video", _ADDRESSES, SITE)
        return Videos(self, self._one("videos", "video", {"id": wanted, **params}))

    def videos(self, ids: Many, /, *, params: Mapping[str, Any] = {}) -> Videos:
        """Several videos, by id or by address. Unknown ones are left out.

        :param ids: Video ids, or the addresses of videos.
        """
        wanted = [named(id, "video", _ADDRESSES, SITE) for id in split_list(ids)]
        return Videos(self, self._lookup("videos", "id", wanted, params))

    def clip(self, id: str, /, *, params: Mapping[str, Any] = {}) -> Clips:
        """One clip, by id or by its address.

        :param id: The clip's id, or its address: ``https://clips.twitch.tv/<id>``
            or ``https://twitch.tv/<login>/clip/<id>``.
        :raises NotFoundError: When iterated, if there is no such clip.
        """
        wanted = named(id, "clip", _ADDRESSES, SITE)
        return Clips(self, self._one("clips", "clip", {"id": wanted, **params}))

    def clips(self, ids: Many, /, *, params: Mapping[str, Any] = {}) -> Clips:
        """Several clips, by id or by address. Unknown ones are left out.

        :param ids: Clip ids, or the addresses of clips.
        """
        wanted = [named(id, "clip", _ADDRESSES, SITE) for id in split_list(ids)]
        return Clips(self, self._lookup("clips", "id", wanted, params))

    def team(
        self, name: str | None = None, *, id: str | None = None, params: Mapping[str, Any] = {}
    ) -> Teams:
        """One team, by name or by id, with its members listed under ``users``.

        :param name: The team's name, such as ``livecoders``, which can differ
            from its display name, or the address of its page,
            ``https://twitch.tv/team/<name>``.
        :param id: The team's id, instead of a name.
        :raises NotFoundError: When iterated, if there is no such team.
        """
        if (name is None) == (id is None):
            raise ConfigurationError("give a name or an id")
        selector = (
            {"id": filled(id)} if name is None else {"name": named(name, "team", _ADDRESSES, SITE)}
        )
        return Teams(self, self._one("teams", "team", {**selector, **params}))

    def search_channels(
        self,
        query: str,
        *,
        limit: int | None = None,
        live_only: bool = False,
        params: Mapping[str, Any] = {},
    ) -> Users:
        """Channels whose login or display name starts with ``query``.

        With ``live_only`` Twitch also looks in the name of the category that
        a channel is streaming, and matches the start of any word.

        :param query: Text to look for. Twitch does not search descriptions.
        :param limit: Most channels to return.
        :param live_only: Only channels that are live now.
        """
        return Users(
            self,
            self._list(
                "search/channels",
                limit,
                {"query": query, "live_only": live_only or None, **params},
            ),
        )

    def search_categories(
        self, query: str, *, limit: int | None = None, params: Mapping[str, Any] = {}
    ) -> Games:
        """Games and categories whose name matches ``query``.

        :param query: Text to look for in the names of games and categories.
        :param limit: Most games to return.
        """
        return Games(self, self._list("search/categories", limit, {"query": query, **params}))
