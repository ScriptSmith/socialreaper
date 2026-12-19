"""One module per platform, each with a :class:`~socialreaper.Client` subclass."""

from __future__ import annotations

import importlib
import pkgutil

from ..client import Client

__all__ = ["BUILT_IN", "all_platforms"]

#: The names of the platforms in this package. Platforms of other packages
#: cannot take them.
BUILT_IN = frozenset(
    {
        "bluesky",
        "facebook",
        "github",
        "hackernews",
        "kick",
        "mastodon",
        "pinterest",
        "stackexchange",
        "threads",
        "tumblr",
        "twitch",
        "x",
        "youtube",
    }
)


def all_platforms() -> dict[str, type[Client]]:
    """Every platform client class in this package, by its short name."""
    found: dict[str, type[Client]] = {}
    for module_info in pkgutil.iter_modules(__path__):
        module = importlib.import_module(f"{__name__}.{module_info.name}")
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and issubclass(value, Client)
                and value.__module__ == module.__name__
                and value.name
            ):
                found[value.name] = value
    return dict(sorted(found.items()))
