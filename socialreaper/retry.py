"""When and how long to wait before sending a failed request again.

A client asks its retry policy about every failed request it could try again:
network failures, server errors, throttling, and anything else the API
refused. The policy answers with the seconds to wait, or ``None`` to give up
and raise. :class:`Retry` is the default; any function with the same
signature can replace it. A function that returns ``None`` for a
:class:`~socialreaper.RateLimitError` makes throttles raise at once, so hand
what it does not decide itself to a :class:`Retry`::

    usual = Retry()

    def patient(error: ApiError, attempt: int) -> float | None:
        if isinstance(error, (NetworkError, ServerError)):
            return 30.0 * attempt if attempt <= 10 else None
        return usual(error, attempt)

    youtube = YouTube.from_env(retry=patient)
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from .exceptions import ApiError, NetworkError, QuotaExceededError, RateLimitError, ServerError

__all__ = ["Retry", "RetryPolicy"]

#: Takes the error and how many times this request has failed that way
#: (1 the first time) and returns the seconds to wait, or ``None`` to raise.
RetryPolicy = Callable[[ApiError, int], "float | None"]


@dataclass(frozen=True)
class Retry:
    """Exponential backoff for transient failures, and patience with throttling.

    A request that fails with one of the errors in ``on`` is retried up to
    ``attempts`` times, waiting ``backoff`` seconds the first time and
    ``factor`` times longer each time after, up to ``max_backoff``. With
    ``jitter`` each wait is a random amount between half and all of that, so
    that many clients do not retry in step. A ``Retry-After`` from the API is
    never cut short: when it is longer than the client's ``max_wait``, the
    error is raised instead.

    Throttling is waited out up to ``throttles`` times for one request, for as
    long as the API says (or 5 seconds, then 10, doubling up to 5 minutes, when
    it does not say). When the request is throttled again after a stated wait,
    the next one is at least as long as if none were stated. The client's
    ``max_wait`` still caps any one wait.
    Exhausted quotas are never retried: waiting does not refill them.

    :param attempts: Retries after a failure of a type in ``on``. ``0`` never retries.
    :param backoff: Seconds before the first retry.
    :param factor: How much longer each wait is than the one before.
    :param max_backoff: Longest wait between retries.
    :param jitter: Randomise each wait between half and all of it.
    :param throttles: Times to wait out throttling on one request. ``0`` raises
        :class:`~socialreaper.RateLimitError` at once.
    :param on: Which errors are worth retrying. Add, say,
        :class:`~socialreaper.BadRequestError` for an API that refuses requests
        at random under load.
    """

    attempts: int = 4
    backoff: float = 1.0
    factor: float = 2.0
    max_backoff: float = 60.0
    jitter: bool = True
    throttles: int = 4
    on: tuple[type[ApiError], ...] = (NetworkError, ServerError)

    def __call__(self, error: ApiError, attempt: int) -> float | None:
        if isinstance(error, QuotaExceededError):
            return None
        if isinstance(error, RateLimitError):
            return (error.retry_after or 0.0) if attempt <= self.throttles else None
        if not isinstance(error, self.on) or attempt > self.attempts:
            return None
        wait = min(self.max_backoff, self.backoff * self.factor ** (attempt - 1))
        if self.jitter:
            wait *= 0.5 + random.random() / 2  # noqa: S311 - not for security
        return max(wait, error.retry_after or 0.0)
