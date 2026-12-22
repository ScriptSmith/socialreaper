"""Collect public data from social media platforms through their official APIs.

Each platform has a client class. Its methods return lazy queries that chain
from one kind of item to the next and that work with both ``for`` and
``async for``::

    from socialreaper import YouTube

    youtube = YouTube(api_key="...")
    for comment in youtube.channel("@YouTube").videos(limit=10).comments(limit=50):
        print(comment["snippet"]["topLevelComment"]["snippet"]["textDisplay"])
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from . import tools
from .client import Client, ClientOptions, __version__
from .exceptions import (
    ApiError,
    AuthenticationError,
    BadRequestError,
    BlockedError,
    ConfigurationError,
    FatalApiError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ResponseError,
    SchemaError,
    ServerError,
    SocialReaperError,
)
from .http import Request, Response
from .query import AsyncQueryIterator, Item, Query, QueryIterator
from .ratelimit import RateLimit
from .retry import Retry, RetryPolicy

if TYPE_CHECKING:
    from .platforms.bluesky import Bluesky
    from .platforms.facebook import Facebook
    from .platforms.github import GitHub
    from .platforms.hackernews import HackerNews
    from .platforms.kick import Kick
    from .platforms.mastodon import Mastodon
    from .platforms.pinterest import Pinterest
    from .platforms.stackexchange import StackExchange
    from .platforms.threads import Threads
    from .platforms.tumblr import Tumblr
    from .platforms.twitch import Twitch
    from .platforms.x import X
    from .platforms.youtube import YouTube

# Platform clients are imported when first used, so that importing the
# package does not load every platform module.
_PLATFORMS = {
    "Bluesky": ("bluesky", "Bluesky"),
    "Facebook": ("facebook", "Facebook"),
    "GitHub": ("github", "GitHub"),
    "HackerNews": ("hackernews", "HackerNews"),
    "Kick": ("kick", "Kick"),
    "Mastodon": ("mastodon", "Mastodon"),
    "Pinterest": ("pinterest", "Pinterest"),
    "StackExchange": ("stackexchange", "StackExchange"),
    "Threads": ("threads", "Threads"),
    "Tumblr": ("tumblr", "Tumblr"),
    "Twitch": ("twitch", "Twitch"),
    "X": ("x", "X"),
    "YouTube": ("youtube", "YouTube"),
}


def __getattr__(name: str) -> Any:
    if name in _PLATFORMS:
        module, attribute = _PLATFORMS[name]
        value = getattr(import_module(f".platforms.{module}", __name__), attribute)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *_PLATFORMS})


__all__ = [
    "ApiError",
    "AsyncQueryIterator",
    "AuthenticationError",
    "BadRequestError",
    "BlockedError",
    "Bluesky",
    "Client",
    "ClientOptions",
    "ConfigurationError",
    "Facebook",
    "FatalApiError",
    "ForbiddenError",
    "GitHub",
    "HackerNews",
    "Item",
    "Kick",
    "Mastodon",
    "NetworkError",
    "NotFoundError",
    "Pinterest",
    "Query",
    "QueryIterator",
    "QuotaExceededError",
    "RateLimit",
    "RateLimitError",
    "Request",
    "Response",
    "ResponseError",
    "Retry",
    "RetryPolicy",
    "SchemaError",
    "ServerError",
    "SocialReaperError",
    "StackExchange",
    "Threads",
    "Tumblr",
    "Twitch",
    "X",
    "YouTube",
    "__version__",
    "tools",
]
