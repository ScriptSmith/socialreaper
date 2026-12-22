"""Where requests actually get sent.

A transport turns a :class:`~socialreaper.http.Request` into a
:class:`~socialreaper.http.Response`. The synchronous and asynchronous
protocols use different method names (``send`` and ``asend``) so that one
object can implement both, as the test transports do.

Clients reach the HTTP library only through this module.
:func:`~socialreaper.tools.download`, which uses no client, calls it
directly. A platform that sends requests some other way, such as with
another HTTP library, overrides
:meth:`Client._new_transport <socialreaper.Client._new_transport>` and
:meth:`Client._new_async_transport <socialreaper.Client._new_async_transport>`.
Whatever it uses, a transport:

* sends the request as given, with its method, URL, parameters, headers and
  body, and adds no credentials or cookies of its own;
* does not follow redirects, but returns them, so that the client can decide
  at each step whether credentials go along;
* does not keep cookies that responses set: the client's auth sees them;
* keeps each value of a repeated header, such as ``Set-Cookie``, as a pair
  of its own in the response's headers;
* does not retry, and raises :class:`TransportError` when no response
  arrives, saying whether sending again could work.

A transport that keeps a session of its own, such as one that sends requests
from a browser, cannot do all of this: the browser holds cookies and may
follow redirects itself. The credentials it holds never pass through the
client, which can then neither keep them to the credential hosts nor hide
them. Such a transport must send its session only to the hosts it belongs
to, and its client's auth should add nothing that may not go wherever the
transport sends a request.
"""

from __future__ import annotations

import logging
import re
import ssl
import threading
from collections.abc import Iterable, Mapping
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote_plus

import httpx

from .http import CREDENTIAL_PARAMS, Headers, Request, Response, without_userinfo

__all__ = [
    "AsyncHttpxTransport",
    "AsyncTransport",
    "HttpxTransport",
    "Transport",
    "TransportError",
    "tls_context",
]


def _credential_pattern(names: Iterable[str]) -> re.Pattern[str]:
    listed = "|".join(map(re.escape, sorted(names)))
    return re.compile(rf"(?i)(?:\b|(?<=[?&]))({listed})=([^&\s\"']+)")


# The query parameters whose values the log filter hides, in lower case, by their
# names and by what those look like in a URL.
_hidden_params = set(CREDENTIAL_PARAMS)
_URL_CREDENTIAL = _credential_pattern(_hidden_params)
_hiding = threading.Lock()


def hide_param(name: str) -> None:
    """Hide the value of the query parameter called ``name`` in the URLs httpx logs.

    The names in :data:`~socialreaper.http.CREDENTIAL_PARAMS` are hidden
    already. :class:`~socialreaper.auth.QueryAuth` calls this for the name
    it adds, and so can an auth of your own that adds a parameter under
    another name.
    """
    global _URL_CREDENTIAL
    forms = {name.lower(), quote_plus(name).lower()}
    with _hiding:
        if not forms <= _hidden_params:
            _hidden_params.update(forms)
            _URL_CREDENTIAL = _credential_pattern(_hidden_params)


class _HideCredentials(logging.Filter):
    """Hides credentials in the URLs that httpx logs.

    Some APIs take their key as a query parameter, and httpx logs every
    request's full URL at INFO, so ``logging.basicConfig(level=logging.INFO)``
    would otherwise print keys. A user name and password in a URL are hidden
    too.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        hidden = without_userinfo(_URL_CREDENTIAL.sub(r"\1=REDACTED", message))
        if hidden != message:
            record.msg, record.args = hidden, ()
        return True


_httpx_log = logging.getLogger("httpx")
if not any(isinstance(existing, _HideCredentials) for existing in _httpx_log.filters):
    _httpx_log.addFilter(_HideCredentials())


class TransportError(Exception):
    """A request got no response.

    ``retryable`` says whether sending it again could work.
    """

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@runtime_checkable
class Transport(Protocol):
    """Sends requests synchronously."""

    def send(self, request: Request) -> Response:
        """Send ``request``; raise :class:`TransportError` if no response arrives."""
        ...

    def close(self) -> None: ...


@runtime_checkable
class AsyncTransport(Protocol):
    """Sends requests asynchronously."""

    async def asend(self, request: Request) -> Response:
        """Send ``request``; raise :class:`TransportError` if no response arrives."""
        ...

    async def aclose(self) -> None: ...


def _request_kwargs(request: Request) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "params": request.params or None,
        "headers": request.headers or None,
        "follow_redirects": False,
    }
    if request.json is not None:
        kwargs["json"] = request.json
    if request.data is not None:
        kwargs["data"] = request.data
    return kwargs


def _response(raw: httpx.Response, request: Request) -> Response:
    return Response(raw.status_code, Headers(raw.headers.multi_items()), raw.content, request)


def _error(exc: Exception) -> TransportError:
    # A request the HTTP library refuses to send, such as one with a line
    # break in a header, would be refused again.
    if isinstance(exc, UnicodeEncodeError):
        # Only headers are encoded as ASCII. The value is left out of the
        # message, since it may be a credential.
        return TransportError(
            f"{type(exc).__name__}: a header has a character outside ASCII, which HTTP cannot send",
            retryable=False,
        )
    retryable = isinstance(exc, (httpx.TransportError, httpx.DecodingError)) and not isinstance(
        exc, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)
    )
    return TransportError(f"{type(exc).__name__}: {exc}", retryable=retryable)


def _no_cookies() -> CookieJar:
    """A cookie jar that keeps nothing.

    APIs are called with explicit credentials. Cookies they set (several send
    tracking cookies) must not be stored and sent back on later requests.
    """
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


def tls_context(*, session_tickets: bool = True) -> ssl.SSLContext:
    """The TLS settings for a transport.

    ``session_tickets=False`` turns off TLS session tickets. Some servers drop
    connections from OpenSSL 3.0, which many Python builds still bundle, when
    it offers them; Tumblr's API is one.
    """
    context = ssl.create_default_context()
    if not session_tickets:
        context.options |= ssl.OP_NO_TICKET
    return context


def _client_options(
    timeout: float,
    headers: Mapping[str, str] | None,
    proxy: str | None,
    tls: ssl.SSLContext | None,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "timeout": timeout,
        "headers": dict(headers or {}),
        "proxy": proxy,
        # The client follows redirects itself, so that it can decide at each
        # step whether the credentials may go along.
        "follow_redirects": False,
        "cookies": _no_cookies(),
    }
    if tls is not None:
        options["verify"] = tls
    return options


class HttpxTransport:
    """Synchronous transport backed by :class:`httpx.Client`.

    Pass your own ``client`` to control connection pooling, proxies, TLS or
    anything else httpx supports; it is then yours to close. Its
    ``follow_redirects`` is not used: socialreaper follows redirects itself,
    and sends credentials along only to the API's own host. ``tls`` replaces the
    default TLS settings; see :func:`tls_context`.
    """

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        timeout: float = 30.0,
        headers: Mapping[str, str] | None = None,
        proxy: str | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self._owned = client is None
        self._client = client or httpx.Client(**_client_options(timeout, headers, proxy, tls))

    def send(self, request: Request) -> Response:
        try:
            raw = self._client.request(request.method, request.url, **_request_kwargs(request))
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise _error(exc) from exc
        return _response(raw, request)

    def close(self) -> None:
        if self._owned:
            self._client.close()


class AsyncHttpxTransport:
    """Asynchronous transport backed by :class:`httpx.AsyncClient`."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        timeout: float = 30.0,
        headers: Mapping[str, str] | None = None,
        proxy: str | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self._owned = client is None
        self._client = client or httpx.AsyncClient(**_client_options(timeout, headers, proxy, tls))

    async def asend(self, request: Request) -> Response:
        try:
            raw = await self._client.request(
                request.method, request.url, **_request_kwargs(request)
            )
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise _error(exc) from exc
        return _response(raw, request)

    async def aclose(self) -> None:
        if self._owned:
            await self._client.aclose()
