"""Pinterest, through API v5.

API v5 reads the account that owns the access token: its profile, its boards,
their sections and its pins. Other accounts' boards and pins, public ones
included, are answered with 404 as if they did not exist, and there is no
open search of public pins, which is what socialreaper 1.x did through the
retired API v1. The one dataset about Pinterest as a whole is trending
keywords.

Applications registered on or after 14 September 2026 are restricted further:
Pinterest answers 403 ``PINNER_DATA_ACCESS_DENIED`` when they read the boards
or pins of a personal account, the token owner's own included. Business
accounts are not affected.

Checked against the production API on 17 December 2026 with a "production
limited" test token of an application with Trial access.

Needs an application that Pinterest has approved (see
https://developers.pinterest.com/docs/getting-started/connect-app/) and an
access token for it with the ``user_accounts:read``, ``boards:read`` and
``pins:read`` scopes. Test tokens from the application's page last 24 hours
and OAuth tokens 30 days. This client does not renew them.

::

    pinterest = Pinterest(access_token="pina_...")
    for pin in pinterest.boards(privacy="PUBLIC").pins(limit=100):
        print(pin["title"], pin["link"])
"""

from __future__ import annotations

import re
from collections.abc import Generator, Iterable, Mapping
from typing import Any, ClassVar, Literal, Unpack

from ..auth import BearerAuth
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    ConfigurationError,
    ForbiddenError,
    QuotaExceededError,
    RateLimitError,
    _CredentialsError,
)
from ..http import Request, Response
from ..openapi import OpenAPI, Operation
from ..query import (
    Common,
    Custom,
    Fixed,
    Item,
    Limited,
    Mapped,
    Node,
    Page,
    Paged,
    Query,
    Skippable,
    _check_limit,
)
from ..ratelimit import RateLimit
from ..util import address, compact, filled, segment, split_list

__all__ = ["Pinterest"]

Many = str | Iterable[str] | None

#: Most items v5 returns in one page.
PAGE_SIZE = 250
#: Most trending keywords v5 returns for one request.
TRENDS_LIMIT = 50

SANDBOX_URL = "https://api-sandbox.pinterest.com/v5"

# Pinterest has a host for each country: pinterest.co.uk, de.pinterest.com, pinterest.com.au.
_SITE = re.compile(r"([a-z]{2}\.)?pinterest\.(com|info|[a-z]{2}|com?\.[a-z]{2})")

#: Pinterest's own error code for a request that went over a rate limit.
RATE_LIMITED = 8
#: Codes Pinterest sends with a 401 although the token itself was accepted.
#: 3: the token lacks a scope the request needs, the application lacks a
#: restricted feature, or the application is not approved yet. 7: the
#: object may not be read.
NOT_ALLOWED = frozenset({3, 7})
#: Standard access is limited per second and per minute, Trial access per
#: day. A reset further away than this is the daily allowance running out.
QUOTA_WAIT = 3600.0


class _Query(Query[Item]):
    _client: Pinterest


class Boards(_Query):
    """Boards of the token's account, and group boards it collaborates on."""

    def pins(
        self,
        *,
        limit: int | None = None,
        creative_types: Many = None,
        metrics: bool = False,
        **params: Any,
    ) -> Pins:
        """The pins on each board.

        :param limit: Most pins per board.
        :param creative_types: Only pins of this type or these, such as
            ``REGULAR``, ``VIDEO``, ``CAROUSEL``, ``COLLECTION`` or ``IDEA``.
        :param metrics: Add 90-day and lifetime metrics to each pin, under
            ``pin_metrics``.
        """
        client = self._client
        options = _pin_options(creative_types, metrics)
        return self._each(
            lambda board: client._list(
                f"boards/{segment(self._key(board))}/pins", limit, {**options, **params}
            ),
            Pins,
        )

    def sections(self, *, limit: int | None = None, **params: Any) -> Sections:
        """The sections of each board.

        Pinterest describes a section with an ``id`` and a ``name`` only.
        Each one here also has a ``board_id``, added by this module, because
        a section's pins cannot be requested without it.

        :param limit: Most sections per board.
        """
        client = self._client

        def child(board: Item) -> Node[Item]:
            board_id = str(self._key(board))
            listing = client._list(f"boards/{segment(board_id)}/sections", limit, params)
            return Mapped(listing, lambda section: {"board_id": board_id, **section})

        return self._each(child, Sections)


class Sections(_Query):
    """Sections of boards, as :meth:`Boards.sections` returns them."""

    def pins(self, *, limit: int | None = None, **params: Any) -> Pins:
        """The pins in each section.

        :param limit: Most pins per section.
        """
        client = self._client
        return self._each(
            lambda section: client._list(
                f"boards/{segment(section['board_id'])}/sections/{segment(section['id'])}/pins",
                limit,
                params,
            ),
            Pins,
        )


class Pins(_Query):
    """Pins."""

    _common = Common(
        id="id",
        # A pin's own ``link`` is what it links to.
        url=lambda pin: f"https://www.pinterest.com/pin/{segment(pin['id'])}/",
        author="board_owner.username",
        created_at="created_at",
        title="title",
        text="description",
    )


def _pin_id(value: Any) -> Any:
    """The id of a pin, from the id or the address of the pin."""
    found = address(value)
    if found is None:
        return filled(value)
    if found.host == "pin.it":
        raise ConfigurationError(
            f"{value!r} is a short link, which has no id in it: "
            "open it, and give the address of the page it leads to"
        )
    parts = found.parts
    # /pin/<id> and /pin/<title>--<id>
    id = parts[1].rsplit("--", 1)[-1] if parts[:1] == ("pin",) and len(parts) > 1 else ""
    if not _SITE.fullmatch(found.host) or not id.isdigit():
        raise ConfigurationError(
            f"{value!r} is not the address of a pin: "
            "give the pin's id, or an address like https://www.pinterest.com/pin/id"
        )
    return id


def _board_id(value: Any) -> Any:
    """``value`` as it is, unless it is an address, which has no id in it."""
    if address(value) is not None:
        raise ConfigurationError(
            f"{value!r} is an address, and those of boards have no id in them: "
            "give the board's id, which is in what boards() returns"
        )
    return filled(value)


def _pin_options(creative_types: Many, metrics: bool) -> dict[str, Any]:
    return compact(
        {
            "creative_types": split_list(creative_types) or None,
            "pin_metrics": True if metrics else None,
        }
    )


def _number(value: str | None) -> float | None:
    """The first number in a header such as ``100, 100;w=1, 1000;w=60``."""
    if not value:
        return None
    try:
        return float(value.split(",")[0].split(";")[0].strip())
    except ValueError:
        return None


class Pinterest(Client):
    """Client for Pinterest API v5. Reads the account that owns the token.

    On the command line::

        socialreaper pinterest boards pins --limit 20

    :param access_token: An access token for an approved application, with
        the ``user_accounts:read``, ``boards:read`` and ``pins:read`` scopes.
        It is used as it is and not renewed.
    :param sandbox: Use Pinterest's sandbox instead of production. It needs a
        sandbox token, refuses production tokens, and only sees boards and
        pins created in the sandbox.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "pinterest"
    title: ClassVar[str] = "Pinterest"
    base_url: ClassVar[str] = "https://api.pinterest.com/v5"
    env: ClassVar[tuple[str, ...]] = ("access_token",)
    openapi_url: ClassVar[str | None] = (
        "https://raw.githubusercontent.com/pinterest/api-description/main/v5/openapi.json"
    )

    def __init__(
        self, access_token: str, *, sandbox: bool = False, **options: Unpack[ClientOptions]
    ) -> None:
        auth = BearerAuth(access_token or "")
        if not auth.value:
            raise _CredentialsError("Pinterest needs an access_token")
        if sandbox:
            options["base_url"] = SANDBOX_URL
        super().__init__(auth, **options)

    # -- hooks ---------------------------------------------------------------

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if isinstance(body, list):
            return Page(body)
        if not isinstance(body, dict):
            return Page([])
        items = body.get("items")
        if isinstance(items, list):
            # The last page has a null bookmark, or none. A short or empty
            # page that still has one is not the end. Production answered a
            # page of 25 pins with 6 and a bookmark, and the sandbox is
            # documented to filter each page after fetching it, which can
            # leave several empty pages in a row.
            bookmark = body.get("bookmark")
            following = response.request.with_params(bookmark=bookmark) if bookmark else None
            return Page(items, following)
        if len(body) == 1:
            # Trends and a few other lists come under a name of their own:
            # {"trends": [...]}, {"data": [...]}.
            (only,) = body.values()
            if isinstance(only, list):
                return Page(only)
        return Page([body])

    @staticmethod
    def _object(response: Response) -> Page[Item]:
        return Page([response.json()])

    def _reset_after(self, response: Response) -> float | None:
        # Seconds until the window resets, not a time of day.
        return _number(response.headers.get("x-ratelimit-reset"))

    def _rate_limit(self, response: Response) -> RateLimit | None:
        remaining = _number(response.headers.get("x-ratelimit-remaining"))
        reset = self._reset_after(response)
        if remaining is None or reset is None:
            return None
        return RateLimit(int(remaining), reset)

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        body = response.json_or_none()
        code: int | str | None = None
        message = ""
        if isinstance(body, dict):
            # ``code`` is Pinterest's own number, not the HTTP status. The
            # explanation is sometimes in ``detail`` or ``message_detail``.
            code = body.get("code")
            message = str(body.get("message") or "")
            detail = str(body.get("detail") or body.get("message_detail") or "")
            if detail:
                message = f"{message}: {detail}" if message else detail
        if response.status == 429 or code == RATE_LIMITED:
            wait = self._reset_after(response)
            if wait is not None and wait > QUOTA_WAIT:
                return self._failure(
                    response, QuotaExceededError, message=message, code=code, retry_after=wait
                )
            return self._failure(
                response, RateLimitError, message=message, code=code, retry_after=wait
            )
        if response.status == 401 and code in NOT_ALLOWED:
            return self._failure(response, ForbiddenError, message=message, code=code)
        return self._failure(response, message=message, code=code)

    def _operation_request(
        self, spec: OpenAPI, operation: Operation, arguments: Mapping[str, Any]
    ) -> Request:
        # The description names the production server. A sandbox client has
        # to stay on its own host.
        return operation.request(self._base_url, **arguments)

    # -- building blocks -----------------------------------------------------

    def _list(self, path: str, limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        """A node for a list endpoint, asking for no bigger a page than ``limit`` needs."""
        query = {"page_size": self._page_size(limit, PAGE_SIZE), **params}
        return Limited(Paged(Request("GET", path, query), self._page), limit)

    def _one(self, path: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one object. Pinterest answers 404 if there is none."""
        return Skippable(Paged(Request("GET", path, params), self._object))

    # -- starting points -----------------------------------------------------

    def me(self, **params: Any) -> Query[Item]:
        """The account that owns the access token.

        One item, with the username, the account type (``PINNER`` or
        ``BUSINESS``) and counts of boards, pins, followers and monthly views.
        """
        return Query(self, self._one("user_account", params))

    def boards(
        self,
        *,
        limit: int | None = None,
        privacy: Literal["PUBLIC", "PROTECTED", "SECRET", "PUBLIC_AND_SECRET", "ALL"] | None = None,
        **params: Any,
    ) -> Boards:
        """The account's boards, and group boards it collaborates on.

        :param limit: Most boards to return.
        :param privacy: Only boards with this privacy setting: ``PUBLIC``,
            ``PROTECTED``, ``SECRET``, ``PUBLIC_AND_SECRET`` or ``ALL``.
            Secret boards also need the ``boards:read_secret`` scope.
        """
        return Boards(
            self, self._list("boards", limit, {**compact({"privacy": privacy}), **params})
        )

    def board(self, id: str, /, **params: Any) -> Boards:
        """One of the account's boards, by id.

        Edges such as ``.pins()`` skip the lookup and go straight to their own
        request.

        :param id: The board's numeric id, as the API returns it, not the name
            in its web address.
        :raises NotFoundError: When iterated, if there is no such board or it
            belongs to another account.
        """
        node = self._one(f"boards/{segment(_board_id(id))}", params)
        return Boards(self, node, known=Fixed([{"id": str(id)}]))

    def pins(
        self,
        *,
        limit: int | None = None,
        filter: Literal["exclude_native", "exclude_repins", "has_been_promoted"] | None = None,
        creative_types: Many = None,
        include_protected: bool = False,
        metrics: bool = False,
        **params: Any,
    ) -> Pins:
        """The account's pins, whichever board they are on.

        :param limit: Most pins to return.
        :param filter: ``exclude_native``, ``exclude_repins`` or
            ``has_been_promoted``.
        :param creative_types: Only pins of this type or these, such as
            ``REGULAR``, ``VIDEO``, ``CAROUSEL``, ``COLLECTION`` or ``IDEA``.
        :param include_protected: Include pins on protected boards. Pinterest
            warns that this can time out when combined with ``creative_types``.
        :param metrics: Add 90-day and lifetime metrics to each pin, under
            ``pin_metrics``.
        """
        options = compact(
            {
                "pin_filter": filter,
                "include_protected_pins": True if include_protected else None,
                **_pin_options(creative_types, metrics),
            }
        )
        return Pins(self, self._list("pins", limit, {**options, **params}))

    def pin(self, id: str, /, *, metrics: bool = False, **params: Any) -> Pins:
        """One of the account's pins, by id or by its address.

        :param id: The pin's numeric id, or its address,
            ``https://www.pinterest.com/pin/<id>/``.
        :param metrics: Add 90-day and lifetime metrics, under ``pin_metrics``.
            Pinterest leaves them null on pins the account saved from others.
        :raises NotFoundError: When iterated, if there is no such pin or it
            belongs to another account.
        """
        options = _pin_options(None, metrics)
        return Pins(self, self._one(f"pins/{segment(_pin_id(id))}", {**options, **params}))

    def trending_keywords(
        self,
        region: str = "US",
        trend_type: Literal["growing", "monthly", "yearly", "seasonal"] = "growing",
        *,
        limit: int | None = None,
        **params: Any,
    ) -> Query[Item]:
        """Search terms that are trending on Pinterest as a whole, in one region.

        The one list in v5 that is not about the token's account. It is a
        single request for the current figures: each keyword comes with its
        growth in search volume week on week, month on month and year on
        year, in per cent, and a ``time_series`` of weekly search volume over
        the past year, scaled to 0 to 100. Filters go through by their API
        names, such as ``interests``, ``genders``, ``ages`` and
        ``include_keywords``.

        :param region: ``US``, ``CA``, ``GB+IE``, ``AU+NZ``, ``DE`` and others
            listed in Pinterest's reference.
        :param trend_type: ``growing``, ``monthly``, ``yearly`` or ``seasonal``.
        :param limit: Most keywords to return. Pinterest gives 50 at most.
        """
        _check_limit(limit)
        options = {} if limit is None else {"limit": max(1, min(limit, TRENDS_LIMIT))}
        path = f"trends/keywords/{segment(region)}/top/{segment(trend_type)}"
        request = Request("GET", path, {**options, **params})

        def keywords() -> Generator[Any, Any, None]:
            # The list has no pages, and asking for fewer keywords does not
            # make it end there. A run with a higher limit asks again, and
            # Custom passes over the keywords that earlier runs gave.
            response = yield from self._exchange(request)
            yield from self._page(response).items

        return Query(self, Limited(Custom(keywords), limit))
