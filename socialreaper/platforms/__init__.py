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
        found.update(_clients_in(module_info.name))
    return dict(sorted(found.items()))


def one_platform(name: str) -> dict[str, type[Client]]:
    """The one of :func:`all_platforms` called ``name``, in any case, if there is one.

    It is found without importing the others.
    """
    return _clients_in(name.lower()) if name.lower() in BUILT_IN else {}


def _clients_in(module_name: str) -> dict[str, type[Client]]:
    module = importlib.import_module(f"{__name__}.{module_name}")
    return {
        value.name: value
        for value in vars(module).values()
        if isinstance(value, type)
        and issubclass(value, Client)
        and value.__module__ == module.__name__
        and value.name
    }
