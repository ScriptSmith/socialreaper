"""Kick, through its public API.

Needs an app created as https://docs.kick.com/getting-started/kick-apps-setup
describes (free, the account needs two-factor authentication). Its client id and secret are traded for an app access token,
which reads public data: channels, users, categories and the livestreams that
are on air. Kick's public API has no chat history, past broadcasts, clips or
follower lists, and no search for channels.

::

    kick = Kick(client_id="...", client_secret="...")
    for stream in kick.categories("chess").livestreams(limit=50):
        print(stream["channel"]["slug"], stream["viewer_count"])
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, ClassVar, Unpack

from ..auth import Auth, BearerAuth, ClientCredentialsAuth
from ..client import Client, ClientOptions
from ..exceptions import ApiError, ConfigurationError, ForbiddenError, NotFoundError
from ..http import Request, Response
from ..openapi import OpenAPI, Operation
from ..query import Concat, Fixed, Item, Limited, Nested, Node, Page, Paged, Query
from ..util import chunks, listify, unique

__all__ = ["Kick"]

Many = str | Iterable[str] | None
Ids = int | str | Iterable[int | str] | None

CHANNELS = "public/v1/channels"
USERS = "public/v1/users"
CATEGORIES = "public/v2/categories"
LIVESTREAMS = "public/v2/livestreams"
USER_LIVESTREAMS = "public/v1/users/livestreams"
STATS = "public/v1/livestreams/stats"

#: Most slugs or ids the channels endpoint takes in one request.
CHANNEL_BATCH = 50
#: Kick documents no maximum for the users endpoint; this matches channels.
USER_BATCH = 50
#: Most user ids the livestreams-by-user endpoint takes in one request.
LIVESTREAM_BATCH = 100
#: A page of categories holds 25 unless asked otherwise, so this many ids fit one request.
CATEGORY_BATCH = 25
#: Most category ids one livestreams request can filter by.
CATEGORY_FILTER = 25
#: The largest page of categories or livestreams.
PAGE = 1000

# A valid app token gets the same 401 on these as a bad token gets anywhere.
_USER_TOKEN_ONLY = ("/v1/kicks/", "/v1/channels/rewards", "/v1/ads/")


class _Query(Query[Item]):
    _client: Kick


class Channels(_Query):
    """Kick channels."""

    def _key(self, item: Item) -> Any:
        return _user_id(item)

    def users(self, **params: Any) -> Users:
        """The user who owns each channel."""
        return _users_of(self, params)

    def livestreams(self, **params: Any) -> Livestreams:
        """The livestream of each channel that is on air now."""
        return _livestreams_of(self, params)

    def categories(self, **params: Any) -> Categories:
        """The category each channel is streaming in. Channels that are off air have none."""
        return _categories_of(self, params)


class Users(_Query):
    """Kick users."""

    def _key(self, item: Item) -> Any:
        return _user_id(item)

    def channels(self, **params: Any) -> Channels:
        """Each user's channel."""
        return _channels_of(self, params)

    def livestreams(self, **params: Any) -> Livestreams:
        """The livestream of each user who is on air now."""
        return _livestreams_of(self, params)


class Livestreams(_Query):
    """Livestreams that are on air."""

    def _key(self, item: Item) -> Any:
        # Every edge from a livestream starts from its broadcaster.
        return _user_id(item)

    def channels(self, **params: Any) -> Channels:
        """The channel each livestream is on, with its description and subscriber counts."""
        return _channels_of(self, params)

    def users(self, **params: Any) -> Users:
        """The user who is broadcasting each livestream."""
        return _users_of(self, params)

    def categories(self, **params: Any) -> Categories:
        """The category each livestream is in."""
        return _categories_of(self, params)


class Categories(_Query):
    """Categories: the games and topics that channels stream under."""

    def livestreams(
        self,
        *,
        limit: int | None = None,
        language: Many = None,
        **params: Any,
    ) -> Livestreams:
        """The livestreams on air in each category, longest-running first.

        :param limit: Most livestreams per category.
        :param language: Only livestreams in this language or these, as codes such as ``en``.
        """
        client = self._client
        filters = {"language_code": listify(language) or None, **params}
        return self._each(
            lambda category: client._list(
                LIVESTREAMS, limit, {"category_id": self._key(category), **filters}
            ),
            Livestreams,
        )


def _user_id(item: Item) -> Any:
    """The id of the account behind a channel, a user or a livestream."""
    broadcaster = item.get("broadcaster_user")
    if isinstance(broadcaster, dict):
        return broadcaster.get("id")
    return item.get("broadcaster_user_id") or item.get("user_id")


def _user_ids(items: Iterable[Item]) -> list[Any]:
    return unique(found for found in map(_user_id, items) if found is not None)


def _channels_of(query: _Query, params: dict[str, Any]) -> Channels:
    client = query._client
    return query._each(
        lambda items: client._lookup(
            CHANNELS, "broadcaster_user_id", _user_ids(items), CHANNEL_BATCH, params
        ),
        Channels,
        batch=CHANNEL_BATCH,
    )


def _users_of(query: _Query, params: dict[str, Any]) -> Users:
    client = query._client
    return query._each(
        lambda items: client._lookup(USERS, "id", _user_ids(items), USER_BATCH, params),
        Users,
        batch=USER_BATCH,
    )


def _livestreams_of(query: _Query, params: dict[str, Any]) -> Livestreams:
    client = query._client
    return query._each(
        lambda items: client._lookup(
            USER_LIVESTREAMS, "user_id", _user_ids(items), LIVESTREAM_BATCH, params
        ),
        Livestreams,
        batch=LIVESTREAM_BATCH,
    )


def _categories_of(query: _Query, params: dict[str, Any]) -> Categories:
    client = query._client

    def child(items: list[Item]) -> Node[Item]:
        found = (item.get("category") for item in items)
        # A channel that is off air has a category with id 0.
        ids = unique(c["id"] for c in found if isinstance(c, dict) and c.get("id"))
        return client._lookup(CATEGORIES, "id", ids, CATEGORY_BATCH, params)

    # The category is inside the item, so a stand-in that only holds an id
    # (see Kick.channel) cannot take the item's place here.
    return Categories(client, Nested(query._node, child, batch=CATEGORY_BATCH, key=query._key))


def _capped(node: Node[Item], limit: int | None) -> Node[Item]:
    return node if limit is None else Limited(node, limit)


class Kick(Client):
    """Client for the Kick public API.

    :param client_id: The app's client id.
    :param client_secret: The app's client secret. The client uses the two to
        get an app access token, and a new one when that expires.
    :param access_token: A token you already have, app or user, to use
        instead. It is not renewed.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "kick"
    title: ClassVar[str] = "Kick"
    base_url: ClassVar[str] = "https://api.kick.com"
    env: ClassVar[tuple[str, ...]] = ("client_id", "client_secret", "access_token")
    # Kick does not publish its rate limits or report them in headers.
    min_interval: ClassVar[float] = 1.0
    openapi_url: ClassVar[str | None] = "https://api.kick.com/swagger/doc.json"

    TOKEN_URL: ClassVar[str] = "https://id.kick.com/oauth/token"

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        access_token: str | None = None,
        **options: Unpack[ClientOptions],
    ) -> None:
        if access_token:
            auth: Auth = BearerAuth(access_token)
        elif client_id and client_secret:
            auth = ClientCredentialsAuth(self.TOKEN_URL, client_id, client_secret)
        else:
            raise ConfigurationError(
                "Kick needs a client_id and a client_secret, or an access_token"
            )
        super().__init__(auth, **options)

    # -- hooks ---------------------------------------------------------------

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else body
        if isinstance(data, dict):
            items: list[Item] = [data]
        else:
            items = data if isinstance(data, list) else []
        pagination = body.get("pagination") if isinstance(body, dict) else None
        cursor = pagination.get("next_cursor") if isinstance(pagination, dict) else None
        # The last page has an empty cursor, not a missing one.
        if not cursor or not items:
            return Page(items)
        return Page(items, response.request.with_params(cursor=cursor))

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        body = response.json_or_none()
        message = ""
        if isinstance(body, dict):
            # API errors are {"data": ..., "message": ...}, where data is {}
            # or a sentence. Cloudflare, in front of the API, answers with
            # {"error": ..., "reference": ...} instead.
            message = str(body.get("message") or body.get("error") or "")
            detail = body.get("data")
            if isinstance(detail, str) and detail:
                message = f"{message}: {detail}" if message else detail
            if body.get("reference"):
                message = f"{message} (reference {body['reference']})"
        if (
            response.status == 401
            and isinstance(self._auth, ClientCredentialsAuth)
            and any(part in response.request.url for part in _USER_TOKEN_ONLY)
        ):
            # Kick says no more than "Unauthorized", but a new app token would not help.
            return self._fail(
                response, ForbiddenError, message="this endpoint needs a user access token"
            )
        return self._fail(response, message=message)

    def _operation_request(
        self, spec: OpenAPI, operation: Operation, arguments: Mapping[str, Any]
    ) -> Request:
        # Kick's description says some lists are comma-separated, but the
        # server only takes repeated parameters.
        parameters = tuple(replace(p, explode=True) for p in operation.parameters)
        return replace(operation, parameters=parameters).request(self._base_url, **arguments)

    # -- building blocks -----------------------------------------------------

    def _list(self, path: str, limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one of the two endpoints that have pages."""
        request = Request("GET", path, {"limit": self._page_size(limit, PAGE), **params})
        return Paged(request, self._page, limit)

    def _lookup(
        self,
        path: str,
        field: str,
        values: Sequence[Any],
        size: int,
        params: Mapping[str, Any] | None = None,
    ) -> Node[Item]:
        """A node that looks objects up by id or slug, ``size`` per request."""
        if not values:
            return Fixed([])
        if len(values) <= size:
            return Paged(Request("GET", path, {field: list(values), **(params or {})}), self._page)
        return Concat(
            [self._lookup(path, field, part, size, params) for part in chunks(values, size)]
        )

    def _one(self, path: str, what: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object that must exist. Kick answers 200 and no data if not."""

        def parse(response: Response) -> Page[Item]:
            page = self._page(response)
            if not page.items:
                raise self._fail(response, NotFoundError, message=f"no such {what}")
            return Page(page.items[:1])

        return Paged(Request("GET", path, params), parse)

    # -- starting points -----------------------------------------------------

    def channel(
        self, slug: str | None = None, *, id: int | str | None = None, **params: Any
    ) -> Channels:
        """One channel, by its slug or by the id of the user who owns it.

        The slug is the name in the channel's address, ``kick.com/<slug>``.
        With ``id``, edges such as ``.livestreams()`` skip the lookup and go
        straight to their own request.

        :param slug: The channel's slug.
        :param id: The broadcaster's user id, instead of a slug.
        :raises NotFoundError: When iterated, if there is no such channel.
        """
        if (slug is None) == (id is None):
            raise ConfigurationError("give a slug or an id")
        selector = {"slug": slug} if slug is not None else {"broadcaster_user_id": id}
        query = Channels(self, self._one(CHANNELS, "channel", {**selector, **params}))
        if id is not None:
            query._known = Fixed([{"broadcaster_user_id": id}])
        return query

    def channels(self, slugs: Many = None, *, ids: Ids = None, **params: Any) -> Channels:
        """Several channels, by slug or by broadcaster user id. Unknown ones are left out.

        Kick returns them in its own order, not the order asked for.

        :param slugs: Channel slugs.
        :param ids: Broadcaster user ids.
        """
        nodes = [
            self._lookup(CHANNELS, "slug", listify(slugs), CHANNEL_BATCH, params),
            self._lookup(CHANNELS, "broadcaster_user_id", listify(ids), CHANNEL_BATCH, params),
        ]
        return Channels(self, Concat(nodes))

    def user(self, id: int | str, **params: Any) -> Users:
        """One user by id.

        An app token gets the id, name and profile picture. Kick has no
        lookup of users by name: start from :meth:`channel` and follow
        ``.users()`` instead.

        :raises NotFoundError: When iterated, if there is no such user.
        """
        query = Users(self, self._one(USERS, "user", {"id": id, **params}))
        query._known = Fixed([{"user_id": id}])
        return query

    def users(self, ids: Ids, **params: Any) -> Users:
        """Several users by id. Unknown ones are left out."""
        return Users(self, self._lookup(USERS, "id", listify(ids), USER_BATCH, params))

    def category(self, id: int | str, **params: Any) -> Categories:
        """One category by id.

        :raises NotFoundError: When iterated, if there is no such category.
        """
        query = Categories(self, self._one(CATEGORIES, "category", {"id": id, **params}))
        query._known = Fixed([{"id": id}])
        return query

    def categories(
        self,
        name: Many = None,
        *,
        ids: Ids = None,
        limit: int | None = None,
        **params: Any,
    ) -> Categories:
        """Categories, in order of id: all of them, those found by name, or a lookup by id.

        Kick also takes a ``tag`` parameter here. What it matches is not
        documented, and when tried it returned categories that do not list
        the tag, so it has no keyword of its own. Pass ``tag=...`` to try it.

        :param name: Only categories whose name starts with this text, or with
            any of several. Case is ignored. Kick asks for at least three
            characters.
        :param ids: Only the categories with these ids. Unknown ones are left
            out. Cannot be combined with ``name``.
        :param limit: Most categories to return.
        """
        names = listify(name)
        if ids is not None:
            if names:
                raise ConfigurationError("ids cannot be combined with name")
            node = self._lookup(CATEGORIES, "id", listify(ids), CATEGORY_BATCH, params)
            return Categories(self, _capped(node, limit))
        filters = {"name": names or None, **params}
        return Categories(self, self._list(CATEGORIES, limit, filters))

    def livestreams(
        self,
        *,
        limit: int | None = None,
        category_id: Ids = None,
        language: Many = None,
        broadcaster_user_id: Ids = None,
        **params: Any,
    ) -> Livestreams:
        """Livestreams that are on air now, longest-running first.

        Kick has no other order. Streams that end while the list is being
        read drop out and new ones join at the end, so each is seen at most
        once. Viewer counts are as of the request that returned them.

        :param limit: Most livestreams to return.
        :param category_id: Only livestreams in this category or these. One
            request filters by at most 25, and more are asked for 25 at a
            time. Each group's livestreams then come after the group
            before's, so the list as a whole is not longest-running first,
            and a ``limit`` can be reached before the later groups are asked
            for.
        :param language: Only livestreams in this language or these, as codes such as ``en``.
        :param broadcaster_user_id: Only the livestreams of these users. Cannot
            be combined with ``category_id`` or ``language``.
        """
        categories, languages = listify(category_id), listify(language)
        if broadcaster_user_id is not None:
            if categories or languages:
                raise ConfigurationError(
                    "broadcaster_user_id cannot be combined with category_id or language"
                )
            node = self._lookup(
                USER_LIVESTREAMS, "user_id", listify(broadcaster_user_id), LIVESTREAM_BATCH, params
            )
            return Livestreams(self, _capped(node, limit))
        filters = {"language_code": languages or None, **params}
        if len(categories) <= CATEGORY_FILTER:
            filters = {"category_id": categories or None, **filters}
            return Livestreams(self, self._list(LIVESTREAMS, limit, filters))
        nodes = [
            self._list(LIVESTREAMS, limit, {"category_id": list(part), **filters})
            for part in chunks(categories, CATEGORY_FILTER)
        ]
        return Livestreams(self, _capped(Concat(nodes), limit))

    def livestream_stats(self, **params: Any) -> Query[Item]:
        """How many livestreams are on air across Kick, as one item with ``total_count``."""
        return Query(self, Paged(Request("GET", STATS, params), self._page))
