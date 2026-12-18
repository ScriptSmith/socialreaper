"""How clients prove who they are.

Requests built by platform code never carry credentials. A client's
:class:`Auth` adds them in :meth:`Auth.apply` just before each request is
sent, and can first fetch whatever it needs (an OAuth token, a session) by
yielding requests of its own from :meth:`Auth.acquire`.
"""

from __future__ import annotations

import base64
import unicodedata
from collections.abc import Generator, Mapping
from typing import TYPE_CHECKING, Any, ClassVar

from .exceptions import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    RateLimitError,
    ServerError,
)
from .http import Request, Response, Send, Sleep

if TYPE_CHECKING:
    from .client import Client

__all__ = [
    "Auth",
    "BearerAuth",
    "ClientCredentialsAuth",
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
        raise ConfigurationError(
            f"the {what} has a line break or another control character inside it"
        )
    if header and not value.isascii():
        raise ConfigurationError(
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

    def acquire(self, client: Client) -> Generator[Send | Sleep, Any, None]:
        """Fetch whatever :meth:`apply` needs, by yielding :class:`Send` effects."""
        return
        yield

    def apply(self, request: Request) -> Request:
        """Return ``request`` with credentials added."""
        return request

    def invalidate(self) -> None:
        """Forget fetched credentials, after the API rejected them."""

    def secrets(self) -> tuple[str, ...]:
        """Secret values this object holds, for scrubbing recordings."""
        return ()


class NoAuth(Auth):
    """Sends requests as they are."""


class QueryAuth(Auth):
    """Adds a fixed query parameter, such as an API key."""

    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = clean_credential(value, f"{name} parameter")

    def apply(self, request: Request) -> Request:
        return request.with_params(**{self.name: self.value})

    def secrets(self) -> tuple[str, ...]:
        return (self.value,)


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

    def ready(self, now: float) -> bool:
        return self._token is not None and now < self._expires_at - self.leeway

    def acquire(self, client: Client) -> Generator[Send | Sleep, Any, None]:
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
            raise client._fail(
                bare, cls, message=f"could not get an access token{': ' + detail if detail else ''}"
            )
        self._token = str(token)
        lifetime = payload.get("expires_in") if isinstance(payload, dict) else None
        try:
            seconds = float(lifetime) if lifetime is not None else 3600.0
        except (TypeError, ValueError):
            seconds = 3600.0
        self._expires_at = client._clock() + seconds

    def apply(self, request: Request) -> Request:
        return request.with_headers(Authorization=f"Bearer {self._token}", **self.headers)

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0

    def secrets(self) -> tuple[str, ...]:
        found = [self.client_id, self.client_secret]
        if self._token:
            found.append(self._token)
        return tuple(found)
