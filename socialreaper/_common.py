"""The same few values from the posts of any platform, for :meth:`socialreaper.Query.common`."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from types import FunctionType
from typing import TYPE_CHECKING, Any

from .exceptions import ConfigurationError
from .util import _moment, _signature, get

if TYPE_CHECKING:
    from .query import Query

__all__ = ["KEYS", "Common", "Where"]

#: The keys of what :meth:`~socialreaper.Query.common` gives, in their order.
KEYS = ("platform", "id", "url", "author", "created_at", "text")

#: One place to look for a value: a path, or a function that takes the item.
Reader = str | tuple[str | int, ...] | Callable[[Any], Any]
#: Where a value is: one place, or several of which the first that has a value counts.
#: ``None`` if no item has such a value.
Where = Reader | list[Reader] | None

#: What reading an item that is not as expected raises.
_ODD = (
    ArithmeticError,
    AttributeError,
    ConfigurationError,
    LookupError,
    TypeError,
    ValueError,
)


@dataclass(frozen=True, kw_only=True)
class Common:
    """Where a query class has the values that :meth:`~socialreaper.Query.common` gives.

    Set it as ``_common`` on a query class whose items are posts, comments or
    the like. Each value is a path, as :func:`socialreaper.tools.get` takes
    it, or a function that takes the item, for an address that has to be put
    together. In a list of them the first that has a value counts, and
    ``None`` says that the items have no such value::

        class Posts(Query[Item]):
            _common = Common(
                id="id",
                url=lambda post: f"https://forum.example/posts/{post['id']}",
                author="user.name",
                created_at="created",
                title="title",
                text="body",
            )

    The values are brought into one form afterwards: ids become strings,
    times become UTC, whatever form :attr:`created_at` has, and the title
    goes in front of the text. A function that fails on an item with a
    ``KeyError``, a ``TypeError`` or the like gives no value.

    :param id: The item's id.
    :param url: The address of its page.
    :param author: Who wrote it: the name that the platform tells accounts apart by, if it has one.
    :param created_at: When it was posted.
    :param text: What it says.
    :param title: Its title, if it has one apart from the text.
    """

    id: Where
    url: Where
    author: Where
    created_at: Where
    text: Where
    title: Where = None

    def read(self, item: Any, platform: str | None) -> dict[str, Any]:
        """The values of one item, by the names in :data:`KEYS`."""
        words = [_text(_value(item, where)) for where in (self.title, self.text)]
        return {
            "platform": platform,
            "id": _text(_value(item, self.id)),
            "url": _text(_value(item, self.url)),
            "author": _text(_value(item, self.author)),
            "created_at": _time(_value(item, self.created_at)),
            "text": "\n\n".join(word for word in words if word is not None) or None,
        }


def _value(item: Any, where: Where) -> Any:
    if where is None:
        return None
    if callable(where):
        try:
            return where(item)
        except _ODD:
            return None
    if isinstance(where, list):
        found = (_value(item, reader) for reader in where)
        return next((value for value in found if value not in (None, "")), None)
    return get(item, where)


def _text(value: Any) -> str | None:
    """``value`` if it is text with something in it, and a number as text."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and value.strip() else None


def _time(value: Any) -> str | None:
    """A time in any form as UTC in ISO 8601, to the second, so that all of them sort as text."""
    try:
        moment = None if value is None else _moment(value)
    except ConfigurationError:
        return None
    return None if moment is None else moment.isoformat().replace("+00:00", "Z")


def refusal(query: Query[Any]) -> str:
    """What is wrong with asking ``query`` for the common values, and which steps have them."""
    client = query._client
    what = "common() is for posts, comments and the like"
    own = _having(type(query))
    if own:
        return f"{what}, not for {type(query).__name__}: add a step such as {_listed(own, 'or')}"
    steps = _having(type(client))
    if not steps:
        return f"{what}, which {client.title or type(client).__name__} does not have"
    return f"{what}, which come from these steps: {_listed(steps, 'and')}"


def _having(start: type) -> list[str]:
    """The steps from ``start`` that give items with common values.

    For a client, those that come later in a chain too.
    """
    from .query import Query

    steps: dict[str, None] = {}
    classes = [start]
    for cls in classes:
        for name in dir(cls):
            found = None if name.startswith("_") else _query_class(getattr(cls, name))
            if found is None:
                continue
            if getattr(found, "_common", None) is not None:
                steps[name] = None
            if not issubclass(start, Query) and found not in classes:
                classes.append(found)
    return list(steps)


def _query_class(method: Any) -> type[Query[Any]] | None:
    """The query class that ``method`` says it returns."""
    from .query import Query

    if not isinstance(method, FunctionType):
        return None
    returned = _signature(method).return_annotation
    name = returned if isinstance(returned, str) else getattr(returned, "__name__", "")
    name = str(name).split("[", 1)[0].rsplit(".", 1)[-1]
    cls = getattr(sys.modules.get(method.__module__), name, None)
    return cls if isinstance(cls, type) and issubclass(cls, Query) else None


def _listed(names: list[str], word: str) -> str:
    calls = [f"{name}()" for name in names]
    return f" {word} ".join(filter(None, [", ".join(calls[:-1]), calls[-1]]))
