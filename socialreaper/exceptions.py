"""Exceptions raised by socialreaper.

Everything derives from :class:`SocialReaperError`. Failed API requests raise
:class:`ApiError` or one of its subclasses, which say whether trying again
could help:

* :class:`NetworkError`, :class:`ServerError` and :class:`RateLimitError` are
  temporary. The client has already retried or waited as far as its settings
  allow before raising them.
* :class:`FatalApiError` and its subclasses will fail again until something
  changes: the credentials, the permissions, or the request itself.

An error raised while iterating a query carries a ``checkpoint`` that
:meth:`socialreaper.Query.resume` accepts, so a collection can continue from
where it stopped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .http import Request, Response

__all__ = [
    "ApiError",
    "AuthenticationError",
    "BadRequestError",
    "BlockedError",
    "ConfigurationError",
    "FatalApiError",
    "ForbiddenError",
    "NetworkError",
    "NotFoundError",
    "QuotaExceededError",
    "RateLimitError",
    "ResponseError",
    "SchemaError",
    "ServerError",
    "SocialReaperError",
]


class SocialReaperError(Exception):
    """Base class for every error socialreaper raises."""


class ConfigurationError(SocialReaperError, ValueError):
    """Credentials or arguments are missing or invalid.

    Most are found before any request. Some show only while a query runs, such
    as a query with several items in :meth:`~socialreaper.Query.one`, or a
    function given to :meth:`~socialreaper.Query.where` that returns something
    to await.
    """


class _CredentialsError(ConfigurationError):
    """Credentials are missing, or cannot be sent as they are.

    The command line gives this an exit status of its own.
    """


class ApiError(SocialReaperError):
    """An API request could not be fulfilled.

    :ivar message: What went wrong, from the API where it said.
    :ivar platform: Name of the platform client that raised the error.
    :ivar request: The request that failed, without credentials, or ``None`` if
        no request led to the error.
    :ivar response: The API's response, or ``None`` if there was none.
    :ivar status: HTTP status code, or ``None`` if there was no response.
    :ivar code: The platform's own error code or reason, if it gave one.
    :ivar retry_after: Seconds until the API says to try again, if known.
        For a throttled request, the client's own backoff if that is longer.
    :ivar checkpoint: Where the query had got to, when raised during iteration.
    """

    def __init__(
        self,
        message: str = "",
        *,
        platform: str | None = None,
        request: Request | None = None,
        response: Response | None = None,
        code: str | int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.platform = platform
        self.request = request if request is not None else getattr(response, "request", None)
        self.response = response
        self.status: int | None = response.status if response is not None else None
        self.code = code
        self.retry_after = retry_after
        self.checkpoint: dict[str, Any] | None = None

    def __str__(self) -> str:
        text = self.message or type(self).__name__
        if self.platform:
            text = f"{self.platform}: {text}"
        details = []
        if self.status is not None:
            details.append(f"HTTP {self.status}")
        if self.code is not None:
            details.append(f"code {self.code}")
        if self.retry_after is not None:
            wait = f"{self.retry_after:.1f}" if self.retry_after < 10 else f"{self.retry_after:.0f}"
            details.append(f"retry after {wait}s")
        if details:
            text += f" ({', '.join(details)})"
        if self.request is not None:
            text += f" [{self.request.describe()}]"
        return text


class NetworkError(ApiError):
    """No response arrived: connection failures and timeouts, after retries."""


class ServerError(ApiError):
    """The API failed with a 5xx response, after retries."""


class ResponseError(ApiError):
    """The API answered with something that could not be understood."""


class SchemaError(ResponseError):
    """A response lacks something the client depends on, such as the cursor of the next page.

    The API has changed in a way the client does not know about. Skipping
    parents would not help, since every response would lack it, so
    :meth:`~socialreaper.Query.skip_errors` never skips this error. It is also
    raised for a list that leads back to pages it has given already, and so
    would never end.
    """


class RateLimitError(ApiError):
    """The API is throttling requests, and the client has waited as long as its settings allow.

    Either the next wait would be longer than ``max_wait``, or the request has
    been throttled more often than the retry policy waits out: ``throttles``
    in the default :class:`~socialreaper.Retry`.
    """


class QuotaExceededError(RateLimitError):
    """A daily or monthly quota, or a spending cap, is used up."""


class FatalApiError(ApiError):
    """The request will fail again if sent unchanged."""


class AuthenticationError(FatalApiError):
    """The credentials are missing, invalid or expired."""


class BlockedError(FatalApiError):
    """The service refused the client as a whole, not this one request.

    A service may answer this way when it asks for a check that the client
    cannot pass, or refuses the network address requests come from. Every
    request would fail alike, so :meth:`~socialreaper.Query.skip_errors`
    never skips this error, and it is not retried.
    """


class ForbiddenError(FatalApiError):
    """The credentials are valid but do not allow this request."""


class NotFoundError(FatalApiError):
    """The requested resource does not exist or is not visible."""


class BadRequestError(FatalApiError):
    """The API rejected the request's parameters."""
