"""The base class of every platform client.

:class:`Client` owns what all platforms share: sending a request through
authentication, pacing, retries and error mapping (:meth:`Client._exchange`),
creating transports, and the generic :meth:`Client.fetch` and
:meth:`Client.paginate` calls. A platform subclass adds its base URL, its
credentials, a few hooks that describe how its API reports pages, errors and
rate limits, and friendly methods that return queries.
"""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from importlib import metadata
from typing import TYPE_CHECKING, Any, ClassVar, TypedDict, TypeVar
from urllib.parse import SplitResult, urljoin, urlsplit

from . import credentials, openapi
from .auth import Auth, NoAuth
from .exceptions import (
    ApiError,
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ResponseError,
    ServerError,
)
from .http import (
    Effect,
    Request,
    Response,
    Send,
    Sleep,
    lower_scheme,
    split_query,
    url_problem,
)
from .openapi import OpenAPI, Operation
from .query import (
    Flow,
    Item,
    Limited,
    Node,
    Page,
    Paged,
    Query,
    State,
    _check_limit,
    run_async,
    run_sync,
)
from .ratelimit import RateLimit, RateLimiter
from .redact import Redactor, hide_url, url_secrets
from .retry import Retry, RetryPolicy
from .transport import (
    AsyncHttpxTransport,
    AsyncTransport,
    HttpxTransport,
    Transport,
    TransportError,
    tls_context,
)
from .util import check_extra_keywords, listify

if TYPE_CHECKING:
    import os
    from types import TracebackType
    from typing import Self

__all__ = ["Client", "ClientOptions", "Stats"]

log = logging.getLogger("socialreaper")

Q = TypeVar("Q", bound=Query[Any])

try:
    __version__ = metadata.version("socialreaper")
except metadata.PackageNotFoundError:  # pragma: no cover - running from a source tree
    __version__ = "0+unknown"

#: Most redirects followed for one request, as many as httpx follows.
MAX_REDIRECTS = 20

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass
class Stats:
    """What a client has done so far, for progress displays.

    Every query made from the client adds to the same counts.

    :ivar requests: Requests sent, retries included.
    :ivar retries: Requests sent again after a failure or a throttle. Sending
        a request again with renewed credentials does not count.
    :ivar waited: Seconds spent waiting, for rate limits and before retries.
    :ivar waiting: What the client is waiting for right now, ``"rate limit"``
        or ``"retry"``, or ``None``.
    :ivar waiting_until: When that wait ends, in :func:`time.time` seconds.
    :ivar remaining: Requests left in the rate-limit window, if the last
        response that said so was recent.
    """

    requests: int = 0
    retries: int = 0
    waited: float = 0.0
    waiting: str | None = None
    waiting_until: float | None = None
    remaining: int | None = None


class ClientOptions(TypedDict, total=False):
    """Keyword arguments every platform client accepts.

    :param base_url: Send requests to this address instead of the platform's
        usual one, such as a sandbox or a self-hosted server. A user name and
        password in it go out in the ``Authorization`` header, so a client
        that sends a token there raises
        :class:`~socialreaper.ConfigurationError` at its first request.
    :param min_interval: Least seconds between requests. Each platform has a
        default that suits its documented limits.
    :param retry: When to send a failed request again and how long to wait
        first: a :class:`~socialreaper.Retry`, or a function that takes the
        error and the number of failures so far and returns seconds or
        ``None``. A function is asked about throttling too. The default
        retries network failures and server errors four times with
        exponential backoff, and waits out throttling four times.
    :param max_wait: Longest single wait, in seconds, that the client will sit
        out when the API throttles it. Longer waits raise
        :class:`~socialreaper.RateLimitError`. ``None`` waits as long as it takes.
    :param page_size: Most items to ask for in one request. By default a
        request asks for as many as the endpoint allows, or as few as the
        limit needs.
    :param timeout: Seconds to wait for each response.
    :param user_agent: ``User-Agent`` header to send.
    :param proxy: Proxy URL for all requests.
    :param transport: An object with ``send`` and/or ``asend`` to use instead
        of the built-in HTTP transports.
    :param spec: An OpenAPI description for :meth:`Client.call` to use instead
        of the one the platform publishes: a file path, a parsed document or
        an :class:`~socialreaper.openapi.OpenAPI`.
    """

    base_url: str | None
    min_interval: float | None
    retry: RetryPolicy | None
    max_wait: float | None
    page_size: int | None
    timeout: float
    user_agent: str | None
    proxy: str | None
    transport: Transport | AsyncTransport | None
    spec: str | os.PathLike[str] | Mapping[str, Any] | OpenAPI | None


@dataclass(frozen=True)
class _Call(Node[Item]):
    """The node behind :meth:`Client.call`: looks the operation up, then pages."""

    operation: str
    arguments: Mapping[str, Any]
    limit: int | None = None

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        spec = yield from client._load_spec()
        operation = spec.operation(self.operation)
        if operation.method != "GET":
            raise ConfigurationError(
                f"{operation.id} is a {operation.method} operation; socialreaper only reads"
            )
        request = client._operation_request(spec, operation, self.arguments)
        return (yield from client._paged(request, self.limit).flow(client, state))


class Client:
    """A connection to one platform's API. Subclassed once per platform."""

    #: Short lowercase name, used in environment variables, logs and the CLI.
    name: ClassVar[str] = ""
    #: Name as the platform writes it.
    title: ClassVar[str] = ""
    #: Requests with a relative URL are resolved against this.
    base_url: ClassVar[str] = ""
    #: Default least seconds between requests.
    min_interval: ClassVar[float] = 0.0
    #: Constructor arguments that ``from_env`` reads from the environment.
    env: ClassVar[tuple[str, ...]] = ()
    #: Where the platform publishes an OpenAPI description, if it does.
    openapi_url: ClassVar[str | None] = None
    #: Whether to offer TLS session tickets. See :func:`socialreaper.transport.tls_context`.
    tls_session_tickets: ClassVar[bool] = True
    # What the API itself calls ``since`` and ``until``, if it has other names for
    # them, each with a pattern for the values it takes. The methods that have those
    # arguments pass such a keyword on without a warning.
    _date_params: ClassVar[Mapping[str, str]] = {}
    #: What the API calls the number of items for a page. A query that continues then
    #: asks for the pages after its place in the size of the new run. Only for an API
    #: whose cursors point to an item: a page number means another place in another size.
    _page_size_param: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        sealed = sorted(name for name in _SEALED if getattr(cls, name) is not vars(Client)[name])
        if sealed:
            raise TypeError(
                f"{cls.__name__} overrides {', '.join(sealed)}, which fetch credentials, keep "
                "them to the hosts allowed to receive them and keep them out of logs; override "
                "_credential_hosts or the auth instead"
            )
        if "name" in vars(cls) and not cls.__module__.startswith(f"{__package__}.platforms."):
            _check_name(cls)
        if isinstance(vars(cls).get("env"), str):
            raise TypeError(
                f"{cls.__name__}.env is a string, and has to be a tuple of argument names, "
                f"such as ({cls.env!r},)"
            )
        check_extra_keywords(cls)

    def __init__(
        self,
        auth: Auth | None = None,
        *,
        base_url: str | None = None,
        min_interval: float | None = None,
        retry: RetryPolicy | None = None,
        max_wait: float | None = 900.0,
        page_size: int | None = None,
        timeout: float = 30.0,
        user_agent: str | None = None,
        proxy: str | None = None,
        transport: Transport | AsyncTransport | None = None,
        spec: str | os.PathLike[str] | Mapping[str, Any] | OpenAPI | None = None,
    ) -> None:
        if page_size is not None and (
            isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1
        ):
            raise ConfigurationError(
                "page_size must be a number of 1 or more, or None for the most each endpoint allows"
            )
        self._auth: Auth = auth or NoAuth()
        self._base_url = lower_scheme(base_url or self.base_url).rstrip("/")
        for name, url in (("base_url", self._base_url), ("proxy", str(proxy or ""))):
            if problem := url_problem(url):
                raise ConfigurationError(f"{name} {problem}")
        self._limiter = RateLimiter(self.min_interval if min_interval is None else min_interval)
        self.retry: RetryPolicy = retry or Retry()
        #: What this client has done so far. See :class:`Stats`.
        self.stats = Stats()
        self.max_wait = max_wait
        self.page_size = page_size
        self.timeout = timeout
        self.user_agent = user_agent or f"socialreaper/{__version__}"
        self.proxy = proxy
        self._transport = transport
        self._sync: Transport | None = None
        self._async: AsyncTransport | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._spec_source = spec
        self._spec: OpenAPI | None = None
        self._acquiring = False
        # Counts the times credentials were forgotten or fetched, so that a
        # refusal of credentials that have since changed renews nothing.
        self._renewals = 0
        # Replaced in tests so that nothing really waits.
        self._clock: Callable[[], float] = time.monotonic
        self._time: Callable[[], float] = time.time
        self._sleep: Callable[[float], None] = time.sleep
        self._asleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def __repr__(self) -> str:
        return f"<{type(self).__name__} client>"

    # -- construction -----------------------------------------------------

    @classmethod
    def from_env(
        cls,
        *,
        env_file: str | os.PathLike[str] | None = None,
        environ: Mapping[str, str] | None = None,
        **options: Any,
    ) -> Self:
        """Create a client from ``SOCIALREAPER_<PLATFORM>_<FIELD>`` variables.

        The variables come from the environment and from a ``.env`` file in
        the current directory, if there is one. The environment wins over the
        file, and the file is not loaded into the environment.

        :param env_file: Read this file instead of ``./.env``. It must exist.
        :param environ: Read from this mapping instead of ``os.environ``.
            ``./.env`` is then left alone unless ``env_file`` names it.
        :param options: Further constructor arguments; these win over the variables.
        :raises ConfigurationError: If a required variable is missing and no
            option gives its value, or ``env_file`` does not exist.
        """
        variables = credentials.environment(env_file, environ)
        values = credentials.from_env(cls, variables, given=options)
        return cls(**{**values, **options})

    # -- public generic calls --------------------------------------------

    def send(self, request: Request) -> Response:
        """Send one request with this client's credentials, pacing and retries."""
        return run_sync(self._exchange(request), self)

    async def asend(self, request: Request) -> Response:
        """Asynchronous :meth:`send`."""
        return await run_async(self._exchange(request), self)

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

        Use this for endpoints that have no friendly method.

        :param url: A path relative to the API's base URL, or a full URL.
        :param params: Query parameters.
        :param method: The HTTP method.
        :param json: A JSON body.
        :param headers: Extra headers, such as an ``Accept`` media type.
        """
        return self.send(Request(method, url, params or {}, headers or {}, json=json)).json()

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
        request = Request(method, url, params or {}, headers or {}, json=json)
        return (await self.asend(request)).json()

    def paginate(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        limit: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Query[Item]:
        """Query any list endpoint, following pages the way this API does them.

        Use this for endpoints that have no friendly method.

        :param url: A path relative to the API's base URL, or a full URL.
        :param params: Query parameters. Set the API's page-size parameter
            here; neither ``limit`` nor the client's ``page_size`` sets it.
        :param limit: Stop after this many items.
        :param headers: Extra headers, such as an ``Accept`` media type.
        """
        request = Request("GET", url, params or {}, headers or {})
        query = Query(self, self._paged(request, limit))
        named = {name.lower(): value for name, value in request.headers.items()}
        step = {
            "url": hide_url(request.url),
            "params": request._hiding(self._redactor)._shown_params(),
            "headers": self._redactor.fields(named, header=True),
            "limit": limit,
        }
        query._note_step(self, "paginate", step)
        return query

    def call(
        self,
        operation: str,
        /,
        *,
        limit: int | None = None,
        params: Mapping[str, Any] | None = None,
        **arguments: Any,
    ) -> Query[Item]:
        """Query any operation in the platform's OpenAPI description, by its id.

        Arguments are checked against the description and matched loosely, so
        ``max_results`` finds ``maxResults``. List operations are followed
        page by page like any other query. :meth:`operations` lists what
        there is to call.

        :param operation: The operation id, such as ``"issues/list-for-repo"``.
        :param limit: Stop after this many items.
        :param params: Parameters given as a mapping, for an operation whose own
            parameter is called ``limit`` or ``params``.
        :param arguments: The operation's path, query and header parameters.
        """
        given = {**(params or {}), **arguments}
        query = Query(self, _Call(operation, given, limit))
        step = {
            "operation": operation,
            # Apart from the limit, since a parameter of the API can be called that too.
            "arguments": self._redactor.fields(given),
            "limit": limit,
        }
        query._note_step(self, "call", step)
        return query

    def operations(self, search: str = "", *, refresh: bool = False) -> list[Operation]:
        """The read operations in the platform's OpenAPI description.

        :param search: Only operations whose id, path or summary contains this.
        :param refresh: Download the description again instead of using the cached copy.
        """
        return run_sync(self._load_spec(refresh), self).find(search)

    async def aoperations(self, search: str = "", *, refresh: bool = False) -> list[Operation]:
        """Asynchronous :meth:`operations`."""
        return (await run_async(self._load_spec(refresh), self)).find(search)

    def close(self) -> None:
        """Close the connections used by synchronous calls."""
        if self._sync is not None and self._sync is not self._transport:
            self._sync.close()
        self._sync = None

    async def aclose(self) -> None:
        """Close the connections used by asynchronous calls."""
        transport, self._async = self._async, None
        if transport is None or transport is self._transport:
            return
        # Connections opened in an event loop that has since ended cannot be
        # closed from another one, only dropped.
        if self._async_loop is _running_loop():
            await transport.aclose()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    # -- hooks for platform subclasses -----------------------------------

    def _prepare(self, request: Request) -> Request:
        """Make a request sendable: resolve its URL, add defaults. No credentials."""
        if request.url.startswith(("http://", "https://")):
            return request
        if not self._base_url:
            raise ConfigurationError(f"{hide_url(request.url)!r} is not an absolute URL")
        return request.replace(url=f"{self._base_url}/{request.url.lstrip('/')}")

    def _page(self, response: Response) -> Page[Item]:
        """Split a list response into its items and the request for the next page."""
        raise NotImplementedError(f"{type(self).__name__} does not define generic pagination")

    def _paged(self, request: Request, limit: int | None) -> Node[Item]:
        """The node that :meth:`paginate` and :meth:`call` follow a list with.

        By default a :class:`~socialreaper.query.Paged` that reads each page
        with :meth:`_page`. Override it for lists that need more than
        :meth:`_page` can say, such as leaving out items that come back on a
        later page.
        """
        return Limited(Paged(request, self._page), limit)

    def _error(self, response: Response) -> ApiError | None:
        """The error a response amounts to, or ``None`` if it succeeded.

        It only describes the response. What the client has to do about an
        error goes in :meth:`_recover` or in the auth's
        :meth:`~socialreaper.auth.Auth.invalidate`.

        An override need not know every failure. When it gives ``None`` for a
        status of 400 or more, the client raises the error that this method
        makes of the response.
        """
        if response.ok:
            return None
        code, message = self._error_details(response)
        return self._failure(response, message=message, code=code)

    def _error_details(self, response: Response) -> tuple[str | int | None, str]:
        """Pull the API's error code and message out of a failed response."""
        body = response.json_or_none()
        code: str | int | None = None
        message = ""
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                code = error.get("code") or error.get("type")
                message = str(error.get("message") or "")
            elif isinstance(error, str):
                described = body.get("error_description") or body.get("message")
                message = str(described or error)
                # OAuth-style bodies pair a code with a description; a lone
                # sentence is only a message.
                code = error if described or " " not in error else None
            if not message:
                errors = body.get("errors")
                first = errors[0] if isinstance(errors, list) and errors else None
                if isinstance(first, dict):
                    message = str(first.get("message") or first.get("detail") or "")
                    code = code or first.get("code")
                elif isinstance(first, str):
                    message = first
            if not message:
                message = str(body.get("message") or body.get("detail") or "")
        if not message:
            message = response._preview()
        return code, message

    def _rate_limit(self, response: Response) -> RateLimit | None:
        """What a response's headers say about the rate limit, if anything.

        Returns a :class:`~socialreaper.RateLimit`, or ``None``.
        """
        return None

    def _credential_hosts(self) -> set[str]:
        """Hosts that may receive this client's credentials. Others get requests without them.

        By default only the host of the base URL, so that a full URL to
        somewhere else (a link found in an item, say) cannot leak a token.
        A base URL with a port other than the usual one names the host with
        that port, so that the usual port gets no credentials.
        """
        url = urlsplit(self._base_url)
        host = url.hostname
        if not host:
            return set()
        scheme, _, port = _origin(url)
        if port == _DEFAULT_PORTS.get(scheme):
            return {host}
        return {f"[{host}]:{port}" if ":" in host else f"{host}:{port}"}

    def _credentials_for(self, request: Request) -> bool:
        """Whether credentials may go with a request.

        Its host must be one of :meth:`_credential_hosts`, and it must go
        either exactly where the base URL points, or over HTTPS to the port
        the host was named with (443 unless the name has one). Plain HTTP
        to anywhere but the base URL only reaches this machine.
        """
        try:
            url = urlsplit(request.url)
            port = url.port
        except ValueError:
            return False
        hosts = {_host(name) for name in self._credential_hosts()}
        named = _host(url.netloc).lower() in hosts
        if not named and url.hostname not in hosts:
            return False
        if _origin(url) == _origin(urlsplit(self._base_url)):
            return True
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in _LOOPBACK):
            return False
        return named or port is None or port == _DEFAULT_PORTS[url.scheme]

    def _bucket(self, request: Request) -> str:
        """Which rate limit a request counts against, for APIs with several.

        Asked each time the request is about to be sent. ``request`` is as
        the platform code made it. If the bucket depends on where
        :meth:`_prepare` sends it, call that here.
        """
        return ""

    def _recover(self, error: ApiError) -> bool:
        """Whether whatever caused ``error`` has been put right, so that the request can be sent again.

        Asked about each error that :meth:`_error` returns, before the retry
        policy, until it has returned ``True`` once for the request. Return
        ``True`` after marking what is out of date, such as an identifier
        that the service has changed, so that the auth's
        :meth:`~socialreaper.auth.Auth.ready` reports it and
        :meth:`~socialreaper.auth.Auth.acquire` fetches it again before the
        request is sent once more. Or do so after changing where
        :meth:`_prepare` sends the request.

        Queries that run together share the client. If another one has put
        the cause right while this error was on its way, return ``True`` too.

        The client renews credentials without asking. It does that for the
        first :class:`~socialreaper.AuthenticationError` of a request, if
        the request had credentials (``error.response.credentials_sent``)
        and the auth is ``refreshable``. One that was refused without
        credentials is sent again only if this returns ``True``.
        """
        return False

    def _new_transport(self) -> Transport:
        """The transport for synchronous calls, made when the first one is sent.

        Used unless the client was given a ``transport``. Override it to send
        requests some other way; read :attr:`timeout` and :attr:`proxy` for the
        client's settings. :mod:`socialreaper.transport` describes what a
        transport must do.
        """
        return HttpxTransport(timeout=self.timeout, proxy=self.proxy, tls=self._tls())

    def _new_async_transport(self) -> AsyncTransport:
        """The transport for asynchronous calls, made once for each event loop.

        See :meth:`_new_transport`.
        """
        return AsyncHttpxTransport(timeout=self.timeout, proxy=self.proxy, tls=self._tls())

    # -- helpers for platform subclasses ---------------------------------

    def _query(self, node: Node[Any], cls: type[Q]) -> Q:
        return cls(self, node)

    def _source(self) -> str:
        """Where this client gets its data, which tells resumable queries apart.

        By default the base URL. An override adds the settings that choose
        the data, and leaves credentials out.
        """
        return self._base_url

    def _page_size(self, limit: int | None, maximum: int, minimum: int = 1) -> int:
        """How many items a request should ask for.

        The endpoint's ``maximum``, cut to :attr:`page_size` if that is set,
        then to ``limit`` if there is one, and never below ``minimum``.

        :raises ConfigurationError: If ``limit`` is negative or not a whole number.
        """
        _check_limit(limit)
        size = maximum if self.page_size is None else min(maximum, self.page_size)
        if limit is not None:
            size = min(size, limit)
        return max(minimum, size)

    def _failure(
        self,
        response: Response,
        cls: type[ApiError] | None = None,
        *,
        message: str = "",
        code: str | int | None = None,
        retry_after: float | None = None,
    ) -> ApiError:
        """Make the error for a response. It is returned, not raised.

        Credentials that the API repeats in its ``message`` or ``code`` are hidden.

        :param cls: The class of the error, chosen by the status if not given.
        :param message: What went wrong, in the API's words where it has some.
        :param code: The API's own code for the error.
        :param retry_after: Seconds to wait before the next request, if the
            client is throttled. Read from the ``Retry-After`` header if not given.
        """
        if cls is None:
            cls = _error_class(response.status)
        if retry_after is None:
            retry_after = self._retry_after(response)
        error = cls(
            message or f"HTTP {response.status}",
            platform=self.name or None,
            response=response,
            code=code,
            retry_after=retry_after,
        )
        return _censored(error, self._redactor, response.request)

    def _retry_after(self, response: Response) -> float | None:
        """Seconds to wait according to the ``Retry-After`` header."""
        value = response.headers.get("retry-after")
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            pass
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, when.timestamp() - self._time())

    def _until(self, moment: float | str | datetime | None) -> float | None:
        """Seconds from now until a reset time given as epoch seconds or ISO 8601."""
        if moment is None or moment == "":
            return None
        if isinstance(moment, datetime):
            when = moment
        else:
            try:
                return max(0.0, float(moment) - self._time())
            except ValueError:
                pass
            try:
                when = datetime.fromisoformat(str(moment))
            except ValueError:
                return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, when.timestamp() - self._time())

    # -- the request pipeline --------------------------------------------

    @property
    def _redactor(self) -> Redactor:
        """What hides this client's credentials, and those of its callers, in text and checkpoints."""

        def held() -> Iterator[str]:
            yield from self._auth.secrets()
            yield from url_secrets(self._base_url)

        return Redactor(self._auth.credential_params(), held)

    def _exchange(self, request: Request) -> Generator[Effect, Any, Response]:
        """Send one request and return its successful response.

        A generator of effects, shared by the synchronous and asynchronous
        drivers. It waits for the rate limiter, sits out throttling up to
        ``max_wait``, gets credentials when they are missing or rejected,
        follows redirects, asks the retry policy about every other failure,
        and raises the matching :class:`~socialreaper.ApiError` when the
        policy gives up.
        """
        failures = 0
        throttles = 0
        just_throttled = False
        refreshed = False
        recovered = False
        request = request._hiding(self._redactor)
        # The hooks read the URL as well, so it is checked before they do.
        try:
            _check_url(request.url)
        except TransportError as exc:
            raise NetworkError(str(exc), platform=self.name or None, request=request) from exc
        while True:
            # _recover can change where a request goes, and with that its bucket.
            prepared = self._prepare(request)
            bucket = self._bucket(request)
            # Only the part of the wait that the API asked for counts against
            # max_wait. The spacing between requests is always sat out.
            blocked = self._limiter.blocked(self._clock(), bucket)
            if self.max_wait is not None and blocked > self.max_wait:
                raise RateLimitError(
                    "rate limit reached, and the wait is longer than the max wait of "
                    f"{self.max_wait:g} seconds",
                    platform=self.name or None,
                    request=request,
                    retry_after=blocked,
                )
            asked = self._clock()
            wait = self._limiter.acquire(asked, bucket)
            # A wait has one line. After a throttle it has one however short it is.
            if just_throttled:
                log.info("%s: throttled; waiting %.0fs", self.name, wait)
                just_throttled = False
            elif wait >= 5:
                log.info("%s: waiting %.0fs for the rate limit", self.name, wait)
            if wait > 0:
                yield from self._pause(wait, "rate limit")
                # Another request may have closed the window meanwhile. The
                # check is at the start that was reserved, since a timer can
                # wake a little early.
                if self._limiter.blocked(asked + wait, bucket) > 0:
                    continue
            if log.isEnabledFor(logging.DEBUG):
                log.debug("%s: %s", self.name, request.describe())
            error: ApiError | None
            applied: list[int] = []
            try:
                raw = yield from self._follow(prepared, applied=applied)
            except TransportError as exc:
                hidden = self._without_secrets(exc, request)
                error = NetworkError(str(hidden), platform=self.name or None, request=request)
                if not exc.retryable:
                    raise error from hidden
                error.__cause__ = hidden
            except (ServerError, RateLimitError) as exc:
                # From getting credentials: a token endpoint that is down or busy.
                if isinstance(exc, QuotaExceededError):
                    raise
                error = exc
            else:
                response = Response(
                    raw.status,
                    raw.headers,
                    raw.content,
                    request,
                    credentials_sent=raw.credentials_sent,
                )
                now = self._clock()
                limit = self._rate_limit(response)
                if limit is not None and limit.remaining is not None:
                    self.stats.remaining = limit.remaining
                self._limiter.update(limit, now, bucket)
                error = self._error(response)
                if error is None and response.status >= 400:
                    # An override may know only some failures. The others are no pages either.
                    error = Client._error(self, response)
                if error is None:
                    return response
                error = _censored(error, self._redactor, request)
                if (
                    isinstance(error, AuthenticationError)
                    and response.credentials_sent
                    and self._auth.refreshable
                    and not refreshed
                ):
                    refreshed = True
                    # Concurrent requests refused the same credentials renew
                    # them once: credentials a neighbour forgot or fetched
                    # since this request went out are not the ones the API
                    # refused.
                    if applied[-1] == self._renewals:
                        self._renewals += 1
                        self._auth.invalidate()
                    continue
                if not recovered and self._recover(error):
                    recovered = True
                    continue

            if isinstance(error, RateLimitError) and not isinstance(error, QuotaExceededError):
                throttles += 1
                # A stated wait of next to nothing, such as Retry-After: 0 or a
                # reset time that the local clock puts in the past, is taken
                # once. After that the growing wait applies. Platforms round
                # such waits up to a second, so a second counts as nothing.
                if error.retry_after is None or (throttles > 1 and error.retry_after <= 1.0):
                    error.retry_after = min(300.0, 5.0 * 2 ** (throttles - 1))
                pause = self.retry(error, throttles)
                hold = error.retry_after if pause is None else max(pause, error.retry_after)
                # Blocking the limiter first means later requests wait, or fail
                # fast, instead of being sent into the same throttle, also when
                # this one is not retried.
                self._limiter.block(hold, self._clock(), bucket)
                if pause is None or (self.max_wait is not None and hold > self.max_wait):
                    raise error
                just_throttled = True
                self.stats.retries += 1
                continue
            failures += 1
            pause = self.retry(error, failures)
            if pause is None:
                raise error
            # A wait the server asked for is not cut short, whatever the policy says.
            pause = max(pause, error.retry_after or 0.0)
            # A server that asks for a longer wait than max_wait is not waited for either.
            if self.max_wait is not None and (error.retry_after or 0.0) > self.max_wait:
                raise error
            log.warning("%s: %s; retrying in %.1fs", self.name, error.message, pause)
            yield from self._pause(pause, "retry")
            self.stats.retries += 1

    def _follow(
        self,
        request: Request,
        *,
        credentials: bool = True,
        ensure: bool = True,
        applied: list[int] | None = None,
    ) -> Generator[Effect, Any, Response]:
        """Send a prepared request and follow its redirects. Returns the last response.

        At each step credentials go along only where :meth:`_credentials_for`
        allows, and the auth's :meth:`~socialreaper.auth.Auth.observe` sees
        each response to a step that had them. Without ``credentials`` none
        are added, and nothing is counted in :attr:`stats`. As in browsers, a
        303, and a 301 or 302 after a POST, continue as a GET without a body.
        Headers that hold credentials, such as an ``Authorization`` the caller
        set, are dropped at a redirect to another origin that may not receive
        credentials. Parameters that the auth added are dropped from a
        location that repeats them, and added again where they may go. A
        request to a host that may not receive credentials goes without those
        that this client holds, if the link that led there or the caller put
        one into its parameters or its body.

        The response returned holds the request of the last step without
        credentials, and no ``Set-Cookie`` headers. Its ``credentials_sent``
        says whether that step had them.

        :param ensure: Fetch credentials first if the auth is not ready.
            ``False`` sends the credentials held so far, which is how an
            auth's :meth:`~socialreaper.auth.Auth.acquire` sends requests
            that the session it is starting should go along with. What such a
            request holds itself goes to the host that the auth sends it to.
        :param applied: Gets how many times credentials had been forgotten or
            fetched, each time they were added.
        """
        for _ in range(MAX_REDIRECTS + 1):
            request = request._hiding(self._redactor)
            _check_url(request.url)
            outgoing = request
            trusted = False
            if credentials:
                if self._auth.needs(request) and self._credentials_for(request):
                    if ensure:
                        yield from self._ensure_credentials()
                    outgoing = self._auth.apply(request)
                    if outgoing.url != request.url and not self._credentials_for(outgoing):
                        raise ConfigurationError(
                            f"the auth of {self.name or type(self).__name__} sent a request to "
                            "a host that may not receive credentials"
                        )
                    trusted = True
                    if applied is not None:
                        applied.append(self._renewals)
                elif ensure and not self._credentials_for(request):
                    outgoing = request = _without_held(self, request)
                self.stats.requests += 1
            response: Response = yield Send(outgoing)
            if trusted:
                self._auth.observe(outgoing, response)
            following = _redirect(request, response, outgoing.url)
            if following is None:
                return Response(
                    response.status,
                    response.headers.without("set-cookie"),
                    response.content,
                    request,
                    credentials_sent=trusted,
                )
            if trusted:
                following = _without_added(following, request, outgoing)
            request = _onward(self, following, outgoing.url)
        raise TransportError(f"more than {MAX_REDIRECTS} redirects", retryable=False)

    def _without_secrets(
        self, exc: TransportError, request: Request | None = None
    ) -> TransportError:
        """``exc``, or a copy of it without the credentials of this client and ``request`` in its text.

        The HTTP library quotes a header that it refuses to send, so a token
        with a stray line break would otherwise end up in errors and logs.
        """
        text = str(exc)
        given = request._secrets() if request is not None else ()
        hidden = self._redactor.text(text, *given)
        return exc if hidden == text else TransportError(hidden, retryable=exc.retryable)

    def _pause(self, seconds: float, reason: str) -> Generator[Sleep, Any, None]:
        """Sleep, with :attr:`stats` saying what for and until when."""
        self.stats.waiting, self.stats.waiting_until = reason, self._time() + seconds
        try:
            yield Sleep(seconds, reason)
        finally:
            self.stats.waiting = self.stats.waiting_until = None
            self.stats.waited += seconds

    def _ensure_credentials(self) -> Generator[Effect, Any, None]:
        """Fetch credentials if they are missing, once even when many requests want them.

        Concurrent queries on one client would otherwise each log in or fetch
        a token, which some platforms limit to a few a day.
        """
        while not self._auth.ready(self._clock()):
            if self._acquiring:
                yield Sleep(0.05, "waiting for credentials")
                continue
            self._acquiring = True
            self._renewals += 1
            try:
                yield from self._auth.acquire(self)
            except ApiError as exc:
                _censored(exc, self._redactor)
                raise
            finally:
                self._acquiring = False
            return

    def _outgoing(self, request: Request) -> Request:
        """Last touch before a request leaves, credentials already added.

        A user name and password in the URL go out as Basic authentication,
        in the header that a token goes in. The HTTP library would replace the
        token with them and say nothing, so a request with both is refused.
        """
        given = {name.lower() for name in request.headers}
        if "authorization" in given and _readable(request.url):
            url = urlsplit(request.url)
            if url.username or url.password:
                raise ConfigurationError(
                    "the user name and password in the URL would replace the Authorization header "
                    f"of the request to {_host(url.netloc)}. Take them out of the URL, which is "
                    "base_url unless the request has one of its own, or give the client no token."
                )
        if "user-agent" in given:
            return request
        return request.with_headers(**{"User-Agent": self.user_agent})

    def _load_spec(self, refresh: bool = False) -> Generator[Effect, Any, OpenAPI]:
        """Get the OpenAPI description: given, cached on disk, or downloaded.

        The download is sent without credentials, since descriptions are
        public and often live on another host.
        """
        if self._spec is not None and not refresh:
            return self._spec
        if self._spec_source is not None:
            self._spec = OpenAPI.load(self._spec_source)
            return self._spec
        url = self.openapi_url
        if not url:
            raise ConfigurationError(
                f"{self.title or type(self).__name__} does not publish an OpenAPI description. "
                "Use fetch or paginate with a path, or give the client a description with spec."
            )
        spec = None if refresh else openapi.read_cache(url)
        if spec is None:
            request = Request.get(url)
            try:
                response = yield from self._follow(request, credentials=False)
            except TransportError as exc:
                raise NetworkError(str(exc), platform=self.name or None, request=request) from exc
            response = Response(response.status, response.headers, response.content, request)
            if not response.ok:
                raise self._failure(response, message="could not download the OpenAPI description")
            try:
                spec = OpenAPI.parse(response.content)
            except ConfigurationError as exc:
                message = f"could not read the OpenAPI description: {exc}"
                raise self._failure(response, ResponseError, message=message) from exc
            openapi.write_cache(url, spec)
        self._spec = spec
        return spec

    def _operation_request(
        self, spec: OpenAPI, operation: Operation, arguments: Mapping[str, Any]
    ) -> Request:
        """Build the request for a :meth:`call`.

        The description's server is used unless the client was given its own
        ``base_url`` (a sandbox, an Enterprise server), which then wins.
        """
        overridden = self._base_url != lower_scheme(type(self).base_url).rstrip("/")
        server = self._base_url if overridden or not spec.server else spec.server
        return operation.request(server, **arguments)

    # -- transports ------------------------------------------------------

    @classmethod
    def _tls(cls) -> ssl.SSLContext | None:
        """TLS settings for the built-in transports, or ``None`` for httpx's defaults."""
        return None if cls.tls_session_tickets else tls_context(session_tickets=False)

    def _sync_transport(self) -> Transport:
        if self._sync is None:
            if self._transport is None:
                self._sync = self._new_transport()
            elif isinstance(self._transport, Transport):
                self._sync = self._transport
            else:
                raise ConfigurationError("the transport given does not support synchronous use")
        return self._sync

    def _async_transport(self) -> AsyncTransport:
        if self._transport is not None:
            if not isinstance(self._transport, AsyncTransport):
                raise ConfigurationError("the transport given does not support asynchronous use")
            self._async = self._transport
            return self._async
        loop = _running_loop()
        if self._async is None or loop is not self._async_loop:
            # httpx keeps connections in the event loop that opened them, and
            # asyncio.run() closes its loop at the end. Each loop gets its own
            # transport, and connections left in a loop that ended are dropped.
            self._async = self._new_async_transport()
            self._async_loop = loop
        return self._async


#: Methods a platform can neither override nor inherit from a class other than
#: Client: together they fetch credentials, keep them to the hosts allowed to
#: receive them and keep them out of messages.
_SEALED = frozenset(
    {
        "_follow",
        "_credentials_for",
        "_without_secrets",
        "_ensure_credentials",
        "_outgoing",
        "_redactor",
    }
)


def _check_name(cls: type[Client]) -> None:
    """Refuse a platform of another package whose name is taken or cannot be used.

    The name picks the environment variables credentials are read from and
    the command line's platform, so taking a built-in name would read that
    platform's credentials. Names are compared as the variables spell them,
    in capitals. A subclass of the built-in client may keep it. A shell can
    only set variables whose names are ASCII letters, digits and underscores.
    """
    from .platforms import BUILT_IN

    spelled = cls.name.upper()
    if spelled not in {name.upper() for name in BUILT_IN}:
        if cls.name and not re.fullmatch(r"[A-Za-z0-9_]+", cls.name):
            raise TypeError(
                f"{cls.__name__} is called {cls.name!r}, which cannot be part of the name of an "
                "environment variable; use only the letters a to z, digits and _"
            )
        return
    if any(
        base is not cls and str(getattr(base, "name", "")).upper() == spelled
        for base in cls.__mro__
    ):
        return
    raise TypeError(
        f"{cls.__name__} is called {cls.name!r}, which is the name of a platform socialreaper "
        f"includes; give it a name of its own, which also keeps its "
        f"SOCIALREAPER_<NAME>_... variables apart"
    )


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _readable(url: str) -> bool:
    """Whether ``url`` can be taken apart. ``https://[half`` cannot, for one."""
    try:
        urlsplit(url)
    except ValueError:
        return False
    return True


def _check_url(url: str) -> None:
    """Refuse a URL that nothing can be sent to, as a request that will never get an answer.

    The error that the caller gets names the request.
    """
    if problem := url_problem(url):
        raise TransportError(f"the URL {problem}", retryable=False)


def _host(netloc: str) -> str:
    """The host and port of a URL's ``netloc``, without a user name and password."""
    return netloc.rpartition("@")[2]


def _origin(url: SplitResult) -> tuple[str, str | None, int | None]:
    """Scheme, host and port of a URL, with the port filled in when it is the usual one."""
    try:
        port = url.port
    except ValueError:
        port = None
    return url.scheme, url.hostname, port or _DEFAULT_PORTS.get(url.scheme)


def _redirect(request: Request, response: Response, sent_to: str) -> Request | None:
    """The request that a redirect asks for next, or ``None`` if ``response`` is not one.

    Headers carry over as they are, without the credentials the auth added,
    since ``request`` has none. A relative location is resolved against
    ``sent_to``, the URL the request went to, which the auth may have changed.

    :raises TransportError: If the location is malformed.
    """
    location = response.headers.get("location", "").strip()
    if response.status not in _REDIRECTS or not location:
        return None
    if not _readable(location):
        shown = hide_url(split_query(location)[0])
        raise TransportError(f"redirected to a malformed URL, {shown!r}", retryable=False)
    url = urljoin(sent_to, location)
    if (response.status == 303 and request.method != "HEAD") or (
        response.status in (301, 302) and request.method == "POST"
    ):
        return Request.from_url(url).replace(headers=request.headers)
    following = Request.from_url(url, method=request.method)
    return following.replace(headers=request.headers, json=request.json, data=request.data)


def _onward(client: Client, following: Request, sent_to: str) -> Request:
    """``following``, which a server named, without the credentials that may not go there.

    Its headers are those of a request that went to ``sent_to``. The ones that
    hold credentials are dropped at another origin that may not receive any, and
    so are the credentials of the client in its parameters and its body.
    A malformed URL stays as it is, and is refused when it is to be sent.
    """
    if not _readable(following.url):
        return following
    url = urljoin(sent_to, following.url)
    if _origin(urlsplit(url)) == _origin(urlsplit(sent_to)) or client._credentials_for(following):
        return following
    named = client._redactor.named
    kept = {
        name: value for name, value in following.headers.items() if not named(name, header=True)
    }
    return _without_held(client, following.replace(headers=kept))


def _without_held(client: Client, request: Request) -> Request:
    """``request`` without the credentials of ``client`` in its parameters and its body.

    An API can repeat the key that it was sent in a link to another host.
    """
    take_out = client._redactor.without_held
    return request.replace(
        params=take_out(request.params),
        json=take_out(request.json),
        data=take_out(request.data),
    )


def _without_added(following: Request, request: Request, outgoing: Request) -> Request:
    """``following`` without what the auth added to the parameters of ``request``.

    A server that keeps the query string when it redirects repeats the
    credential in the location. ``outgoing`` is the request as it was sent.
    """
    added = {
        name: listify(value)
        for name, value in outgoing.params.items()
        if request.params.get(name) != value
    }
    kept: dict[str, Any] = {}
    for name, value in following.params.items():
        left = [one for one in listify(value) if one not in added.get(name, ())]
        if left:
            kept[name] = left if isinstance(value, list) else value
    return following.replace(params=kept)


def _censored(error: ApiError, redactor: Redactor, request: Request | None = None) -> ApiError:
    """``error``, with the credentials of a client and of ``request`` hidden in what the API said.

    It is changed in place, since a platform can build one of a class of its own.
    """
    given = request._secrets() if request is not None else ()

    def hide(value: Any) -> Any:
        return redactor.text(value, *given) if isinstance(value, str) else value

    error.message, error.code = hide(error.message), hide(error.code)
    error.args = tuple(map(hide, error.args))
    return error


def _error_class(status: int) -> type[ApiError]:
    if status == 401:
        return AuthenticationError
    if status == 403:
        return ForbiddenError
    if status in (404, 410):
        return NotFoundError
    if status == 429:
        return RateLimitError
    if status == 408 or status >= 500:
        return ServerError
    if 400 <= status < 500:
        return BadRequestError
    return ApiError
