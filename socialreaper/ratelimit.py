"""Request pacing.

The limiter only does arithmetic: it says how long to wait before the next
request and the caller does the waiting. That keeps it usable from both the
synchronous and the asynchronous drivers.
"""

from __future__ import annotations

import bisect
import threading
from dataclasses import dataclass

__all__ = ["RateLimit", "RateLimiter"]


@dataclass(frozen=True, slots=True)
class RateLimit:
    """What a response said about the caller's rate limit.

    :ivar remaining: Requests left in the current window.
    :ivar reset_after: Seconds from now until the window resets.
    :ivar bucket: Which limit this is, for APIs that keep several. The default
        ``None`` is the one that the request counts against, as the client's
        ``_bucket`` names it. ``""`` is the limit shared by every request.
    :ivar pause: Seconds to hold back the bucket's next request, whatever
        ``remaining`` says, for an API that asks for a pause without saying
        how many requests are left.
    """

    remaining: int | None = None
    reset_after: float | None = None
    bucket: str | None = None
    pause: float | None = None


class RateLimiter:
    """Spaces requests out and holds them back while a window is exhausted.

    ``min_interval`` is the least time between the starts of any two
    requests, whatever their buckets. :meth:`space` sets a least time for the
    requests of one bucket on top of that. Responses that report an empty
    window, and throttled responses, block their bucket until the window
    resets. Other buckets go on in the meantime, and leave room for the
    requests that wait out the block.
    """

    def __init__(self, min_interval: float = 0.0) -> None:
        self.min_interval = max(0.0, min_interval)
        # The starts that have been handed out, in order, back to the last
        # one that a new request could still be too close to.
        self._starts: list[float] = []
        self._intervals: dict[str, float] = {}
        self._next_in: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def space(self, bucket: str, seconds: float) -> None:
        """Keep the starts of two requests in ``bucket`` at least ``seconds`` apart."""
        with self._lock:
            self._intervals[bucket] = max(0.0, seconds)

    def delay(self, now: float, bucket: str = "") -> float:
        """Seconds a request in ``bucket`` would have to wait, without reserving a slot."""
        with self._lock:
            return max(0.0, self._start(now, bucket) - now)

    def blocked(self, now: float, bucket: str = "") -> float:
        """Seconds that responses said ``bucket`` must wait, leaving out the spacing."""
        with self._lock:
            return max(0.0, self._blocked(bucket) - now)

    def acquire(self, now: float, bucket: str = "") -> float:
        """Reserve the next slot and return how many seconds to wait for it."""
        with self._lock:
            start = self._start(now, bucket)
            if self.min_interval:
                stale = bisect.bisect_right(self._starts, now - self.min_interval)
                del self._starts[:stale]
                bisect.insort(self._starts, start)
            interval = self._intervals.get(bucket)
            if interval:
                self._next_in[bucket] = start + interval
            return max(0.0, start - now)

    def update(self, limit: RateLimit | None, now: float, bucket: str = "") -> None:
        """Take note of the limits reported in the response to a request in ``bucket``."""
        if limit is None:
            return
        if limit.bucket is not None:
            bucket = limit.bucket
        if limit.pause is not None and limit.pause > 0:
            self.block(limit.pause, now, bucket)
        if limit.remaining is None or limit.reset_after is None:
            return
        if limit.remaining <= 0 and limit.reset_after > 0:
            self.block(limit.reset_after, now, bucket)

    def block(self, seconds: float, now: float, bucket: str = "") -> None:
        """Hold back requests in ``bucket`` for ``seconds``."""
        with self._lock:
            until = now + max(0.0, seconds)
            if until > self._blocked_until.get(bucket, 0.0):
                self._blocked_until[bucket] = until

    def _blocked(self, bucket: str) -> float:
        blocked = self._blocked_until.get("", 0.0)
        if bucket:
            blocked = max(blocked, self._blocked_until.get(bucket, 0.0))
        return blocked

    def _start(self, now: float, bucket: str) -> float:
        """The earliest start for a request in ``bucket`` that keeps every interval."""
        start = max(now, self._next_in.get(bucket, 0.0), self._blocked(bucket))
        gap = self.min_interval
        for taken in self._starts:
            if taken <= start - gap:
                continue
            if taken >= start + gap:
                break
            # Too close to a start already handed out: try just after it.
            start = taken + gap
        return start
