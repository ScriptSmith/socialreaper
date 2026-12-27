"""How clients prove who they are.

Requests built by platform code never carry credentials. A client's
:class:`Auth` adds them in :meth:`Auth.apply` just before each request is
sent, and can first fetch whatever it needs (an OAuth token, a session) by
yielding requests of its own from :meth:`Auth.acquire`. It sees the response
to each request it added credentials to in :meth:`Auth.observe`, for
credentials that the service replaces as it answers, such as cookies.
"""

from __future__ import annotations

import base64
import time
import unicodedata
from collections.abc import Generator, Iterable, Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

from .exceptions import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    RateLimitError,
    ServerError,
    _CredentialsError,
)
from .http import Effect, Request, Response, Send, url_problem

if TYPE_CHECKING:
    from .client import Client

__all__ = [
    "Auth",
    "BasicAuth",
    "BearerAuth",
    "ClientCredentialsAuth",
    "CookieAuth",
    "HeaderAuth",
    "NoAuth",
    "QueryAuth",
]


def clean_credential(value: str, what: str, *, header: bool = False) -> str:
    """A credential without the whitespace around it, such as a line break read from a file.

    :param what: What the value is, for the error message. The value itself
        is never shown.
    :param header: Whether the value goes in a header, which carries only ASCII.
    :raises ConfigurationError: If a line break or other control character
        is left inside, which no header can carry, or a value for a header
        has a character outside ASCII, such as a "…" from a shortened copy.
    """
    if not isinstance(value, str):
        return value
    value = value.strip()
    if any(unicodedata.category(character) == "Cc" for character in value):
        raise _CredentialsError(
            f"the {what} has a line break or another control character inside it"
        )
    if header and not value.isascii():
        raise _CredentialsError(
            f"the {what} has a character outside ASCII inside it, which a header cannot carry"
        )
    return value


class Auth:
    """Base class: no credentials at all."""

    #: Whether :meth:`acquire` can replace credentials that the API rejected.
    refreshable: ClassVar[bool] = False

    def needs(self, request: Request) -> bool:
        """Whether this request wants credentials at all.

        Override for APIs where only some requests are authenticated, so that
        the others do not trigger :meth:`acquire`.
        """
        return True

    def ready(self, now: float) -> bool:
        """Whether :meth:`apply` can be used without calling :meth:`acquire` first."""
        return True

    def acquire(self, client: Client) -> Generator[Effect, Any, None]:
        """Fetch whatever :meth:`apply` needs, by yielding :class:`Send` effects.

        To send a request with the credentials held so far, and have its
        responses reach :meth:`observe`, use
        ``response = yield from client._follow(request, ensure=False)``;
        ``credentials=False`` sends one without any. Do not use
        ``client._exchange`` here for a request that needs credentials: it
        would wait for this method to finish.

        Work that is not an HTTP request, such as running another program
        or a browser, goes in a :class:`~socialreaper.http.Call` effect, so
        that it does not hold up an event loop:
        ``result = yield Call(function)``.
        """
        return
        yield

    def apply(self, request: Request) -> Request:
        """Return ``request`` with credentials added.

        It may also change the URL, such as to fill in an identifier that
        the service changes from time to time and that should not be kept
        in checkpoints, as long as the request still goes to a host that
        may receive credentials.
        """
        return request

    def observe(self, sent: Request, response: Response) -> None:
        """Take what a response gives back, such as cookies the service set.

        Called with the response to each request that :meth:`apply` added
        credentials to, the steps of a redirect included, and with no other.
        This is the only place ``Set-Cookie`` headers reach: the response
        that platform code gets has none.

        :param sent: The request as :meth:`apply` returned it.
        """

    def invalidate(self) -> None:
        """Forget fetched credentials, after the API rejected them.

        Called for an authentication error in answer to a request that
        carried them, and not for one sent without them, or with ones that
        have been replaced since.
        """

    def secrets(self) -> tuple[str, ...]:
        """Secret values this object holds or has held, to hide in logs, errors and recordings.

        Keep values that were replaced, such as an expired token or a cookie
        the service changed: they may still appear in text from before.
        """
        return ()

    def credential_params(self) -> tuple[str, ...]:
        """Names of the query parameters that :meth:`apply` puts credentials in.

        The client leaves them out of checkpoints, also where the API repeats
        them with a value that :meth:`secrets` does not have, such as an old one in
        the link to the next page.
        """
        return ()


class NoAuth(Auth):
    """Sends requests as they are."""


class QueryAuth(Auth):
    """Adds a fixed query parameter, such as an API key.

    Its value is hidden in logs and errors and is not in checkpoints, whatever
    the parameter is called.
    """

    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = clean_credential(value, f"{name} parameter")

    def apply(self, request: Request) -> Request:
        return request.with_params(**{self.name: self.value})

    def secrets(self) -> tuple[str, ...]:
        return (self.value,)

    def credential_params(self) -> tuple[str, ...]:
        return (self.name,)


class HeaderAuth(Auth):
    """Adds a fixed header."""

    def __init__(self, name: str, value: str, *, prefix: str = "") -> None:
        self.name = name
        self.value = clean_credential(value, f"{name} header", header=True)
        self.prefix = prefix

    def apply(self, request: Request) -> Request:
        return request.with_headers(**{self.name: f"{self.prefix}{self.value}"})

    def secrets(self) -> tuple[str, ...]:
        return (self.value,)


class BearerAuth(HeaderAuth):
    """Adds ``Authorization: Bearer <token>``."""

    def __init__(self, token: str) -> None:
        super().__init__("Authorization", token, prefix="Bearer ")


class BasicAuth(HeaderAuth):
    """Adds ``Authorization: Basic ...``, for a server that asks for a user name and a password.

    :raises ConfigurationError: If the user name has a colon in it, which ends it there.
    """

    def __init__(self, user: str, password: str = "") -> None:
        user = clean_credential(user, "user name")
        password = clean_credential(password, "password")
        if ":" in user:
            raise _CredentialsError("the user name has a colon in it")
        given = base64.b64encode(f"{user}:{password}".encode()).decode()
        super().__init__("Authorization", given, prefix="Basic ")
        self._secret = password or user

    def secrets(self) -> tuple[str, ...]:
        return (self.value, self._secret)


class CookieAuth(Auth):
    """Sends cookies, and keeps the cookies that responses set.

    For services that identify a session with cookies. Like any credential,
    cookies go only to the client's credential hosts. The cookies given here
    go to all of them; a cookie that a response sets goes back to the host
    that set it, or to every host under its ``Domain``, unless that is a
    domain that many sites share, such as ``co.uk``. Paths are not tracked:
    a cookie goes with requests for any path. A cookie the service sets
    replaces a given one of the same name.

    Every value held is a secret that logs and error messages hide, and so
    are the last hundred values that were replaced or removed, which may
    still appear in text from before.

    Subclasses that start the session themselves can send requests from
    :meth:`~Auth.acquire` with ``client._follow(request, ensure=False)``, so
    that the cookies set in answer are kept.

    :param cookies: Cookies to start with: the value of a ``Cookie`` header,
        such as ``"a=1; b=2"``, or a mapping of names to values.
    """

    def __init__(self, cookies: str | Mapping[str, str] = "") -> None:
        # (name, domain) -> (value, host_only). A domain of None is a cookie
        # that was given rather than set, and goes to every credential host.
        self._jar: dict[tuple[str, str | None], tuple[str, bool]] = {}
        # Values no longer in the jar, oldest first.
        self._replaced: dict[str, None] = {}
        pairs = _cookie_pairs(cookies) if isinstance(cookies, str) else cookies.items()
        for name, value in pairs:
            self.set(name, value)

    def set(self, name: str, value: str, *, domain: str | None = None) -> None:
        """Keep a cookie, such as one read from a browser.

        :param domain: The host it belongs to, which also covers the hosts
            under it. Without one, it goes to every credential host.
        """
        name = clean_credential(name, "cookie name", header=True)
        value = clean_credential(value, f"{name} cookie", header=True)
        self._keep(name, value, domain.lstrip(".").lower() if domain else None, host_only=False)

    def get(self, name: str, default: str | None = None) -> str | None:
        """The value of the cookie called ``name``, as last set."""
        found = [value for (key, _), (value, _) in self._jar.items() if key == name]
        return found[-1] if found else default

    def __getitem__(self, name: str) -> str:
        value = self.get(name)
        if value is None:
            raise KeyError(name)
        return value

    def __contains__(self, name: object) -> bool:
        return any(key == name for key, _ in self._jar)

    def clear(self) -> None:
        """Forget every cookie, such as before starting a new session.

        The values stay secrets, as replaced values do, and remain hidden in logs.
        """
        for value, _ in self._jar.values():
            self._retire(value)
        self._jar.clear()

    def apply(self, request: Request) -> Request:
        host = (urlsplit(request.url).hostname or "").lower()
        chosen: dict[str, tuple[int, str]] = {}
        for (name, domain), (value, host_only) in self._jar.items():
            if domain is None:
                rank = 0
            elif host == domain or (not host_only and host.endswith(f".{domain}")):
                # The cookie for the most specific domain wins.
                rank = len(domain) + (1 if host_only else 0)
            else:
                continue
            if name not in chosen or rank >= chosen[name][0]:
                chosen[name] = (rank, value)
        if not chosen:
            return request
        cookie = "; ".join(f"{name}={value}" for name, (_, value) in chosen.items())
        existing = next(
            (value for name, value in request.headers.items() if name.lower() == "cookie"), None
        )
        if existing:
            cookie = f"{existing}; {cookie}"
        headers = {
            name: value for name, value in request.headers.items() if name.lower() != "cookie"
        }
        return request.replace(headers={**headers, "Cookie": cookie})

    def observe(self, sent: Request, response: Response) -> None:
        host = (urlsplit(sent.url).hostname or "").lower()
        for header in response.headers.get_all("set-cookie"):
            parsed = _set_cookie(header)
            if parsed is None:
                continue
            name, value, attributes = parsed
            domain = attributes.get("domain", "").lstrip(".").lower()
            if domain and ((host != domain and not host.endswith(f".{domain}")) or _shared(domain)):
                # A host cannot set cookies for another site.
                continue
            if not value.isascii() or any(unicodedata.category(c) == "Cc" for c in value):
                continue
            # The service's cookie replaces one of the same name that was given.
            self._drop((name, None))
            if _expired(value, attributes):
                self._drop((name, domain or host))
            else:
                self._keep(name, value, domain or host, host_only=not domain)

    def secrets(self) -> tuple[str, ...]:
        held = {value for value, _ in self._jar.values()}
        return (*held, *(value for value in self._replaced if value not in held))

    def _keep(self, name: str, value: str, domain: str | None, *, host_only: bool) -> None:
        old = self._jar.pop((name, domain), None)
        if old is not None and old[0] != value:
            self._retire(old[0])
        self._jar[(name, domain)] = (value, host_only)
        self._replaced.pop(value, None)

    def _drop(self, key: tuple[str, str | None]) -> None:
        old = self._jar.pop(key, None)
        if old is not None:
            self._retire(old[0])

    def _retire(self, value: str) -> None:
        """Keep a value that is no longer held as a secret, among the last few."""
        _retire_secret(self._replaced, value)


#: How many values an auth no longer holds that it keeps as secrets.
_REPLACED_KEPT = 100


def _retire_secret(replaced: dict[str, None], value: str | None) -> None:
    """Add a secret that is no longer held to ``replaced``, which keeps the last few.

    Text from before, such as an error message, may still hold it.
    """
    if not value:
        return
    replaced.pop(value, None)
    replaced[value] = None
    while len(replaced) > _REPLACED_KEPT:
        del replaced[next(iter(replaced))]


#: Second-level names that many countries' domains offer to the public, as in
#: ``co.uk`` or ``com.au``. The list is the one :mod:`http.cookiejar` uses.
_SHARED_SECOND_LEVEL = frozenset(
    {
        "ac",
        "aero",
        "biz",
        "cat",
        "co",
        "com",
        "coop",
        "edu",
        "eu",
        "gov",
        "info",
        "int",
        "jobs",
        "mil",
        "mobi",
        "museum",
        "name",
        "net",
        "org",
        "pro",
        "travel",
    }
)


def _shared(domain: str) -> bool:
    """Whether many sites share a domain, so that no cookie may be set for all of it.

    Without a public suffix list this catches top-level domains and the usual
    country-code ones, such as ``co.uk``.
    """
    labels = domain.split(".")
    if len(labels) < 2:
        return True
    return len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SHARED_SECOND_LEVEL


def _cookie_pairs(header: str) -> Iterable[tuple[str, str]]:
    """The names and values in the value of a ``Cookie`` header."""
    for part in header.split(";"):
        name, equals, value = part.partition("=")
        if equals and name.strip():
            yield name.strip(), value.strip()


def _set_cookie(header: str) -> tuple[str, str, dict[str, str]] | None:
    """The name, value and lower-cased attributes of a ``Set-Cookie`` header."""
    first, *rest = header.split(";")
    name, equals, value = first.partition("=")
    name = name.strip()
    if not equals or not name:
        return None
    attributes: dict[str, str] = {}
    for part in rest:
        key, _, attribute = part.partition("=")
        attributes[key.strip().lower()] = attribute.strip()
    return name, value.strip(), attributes


def _expired(value: str, attributes: Mapping[str, str]) -> bool:
    """Whether a ``Set-Cookie`` header removes its cookie rather than setting it."""
    if not value:
        return True
    max_age = attributes.get("max-age")
    if max_age is not None:
        try:
            return int(max_age) <= 0
        except ValueError:
            return False
    expires = attributes.get("expires")
    if expires:
        try:
            when = parsedate_to_datetime(expires)
        except (TypeError, ValueError):
            return False
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return when.timestamp() <= time.time()
    return False


class ClientCredentialsAuth(Auth):
    """OAuth 2.0 client credentials: trades an app's id and secret for a bearer token.

    The token is fetched on first use, again shortly before it expires, and
    again if the API rejects it.

    :param token_url: The token endpoint.
    :param basic: Send the id and secret as HTTP Basic auth instead of in the form body.
    :param scope: Space-separated scopes to ask for.
    :param params: Extra form fields for the token request.
    :param token_headers: Extra headers for the token request.
    :param headers: Extra headers for every API request, next to ``Authorization``.
    :param leeway: Seconds before expiry at which the token is renewed.
    """

    refreshable: ClassVar[bool] = True

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        *,
        basic: bool = False,
        scope: str | None = None,
        params: Mapping[str, str] | None = None,
        token_headers: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        leeway: float = 60.0,
    ) -> None:
        if problem := url_problem(token_url):
            raise ConfigurationError(f"token_url {problem}")
        self.token_url = token_url
        self.client_id = clean_credential(client_id, "client id")
        self.client_secret = clean_credential(client_secret, "client secret")
        self.basic = basic
        self.scope = scope
        self.params = dict(params or {})
        self.token_headers = dict(token_headers or {})
        # Often a credential too, such as the client id that some APIs want beside the token.
        self.headers = {
            name: clean_credential(value, f"{name} header", header=True)
            for name, value in (headers or {}).items()
        }
        self.leeway = leeway
        self._token: str | None = None
        self._expires_at = 0.0
        # Tokens no longer in use, oldest first.
        self._replaced: dict[str, None] = {}

    def ready(self, now: float) -> bool:
        return self._token is not None and now < self._expires_at - self.leeway

    def acquire(self, client: Client) -> Generator[Effect, Any, None]:
        data: dict[str, str] = {"grant_type": "client_credentials", **self.params}
        headers = dict(self.token_headers)
        if self.basic:
            pair = f"{self.client_id}:{self.client_secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        else:
            data["client_id"] = self.client_id
            data["client_secret"] = self.client_secret
        if self.scope:
            data["scope"] = self.scope
        response: Response = yield Send(Request("POST", self.token_url, headers=headers, data=data))
        payload = response.json_or_none()
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not response.ok or not token:
            detail = ""
            if isinstance(payload, dict):
                detail = str(
                    payload.get("error_description")
                    or payload.get("message")
                    or payload.get("error")
                    or ""
                )
            # The token request holds the client secret, so the error gets a bare copy.
            bare = Response(
                response.status,
                response.headers,
                response.content,
                Request("POST", self.token_url),
            )
            # A token endpoint that is down or busy says nothing about the
            # credentials, and the client retries these like any request.
            cls: type[ApiError] = AuthenticationError
            if response.status == 429:
                cls = RateLimitError
            elif response.status == 408 or response.status >= 500:
                cls = ServerError
            raise client._failure(
                bare, cls, message=f"could not get an access token{': ' + detail if detail else ''}"
            )
        token = str(token)
        if token != self._token:
            _retire_secret(self._replaced, self._token)
        self._token = token
        lifetime = payload.get("expires_in") if isinstance(payload, dict) else None
        try:
            seconds = float(lifetime) if lifetime is not None else 3600.0
        except (TypeError, ValueError):
            seconds = 3600.0
        self._expires_at = client._clock() + seconds

    def apply(self, request: Request) -> Request:
        return request.with_headers(Authorization=f"Bearer {self._token}", **self.headers)

    def invalidate(self) -> None:
        _retire_secret(self._replaced, self._token)
        self._token = None
        self._expires_at = 0.0

    def secrets(self) -> tuple[str, ...]:
        found = [self.client_id, self.client_secret]
        if self._token:
            found.append(self._token)
        return (*found, *(value for value in self._replaced if value != self._token))
