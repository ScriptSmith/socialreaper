"""Small helpers shared by the platform modules and the rest of the package."""

from __future__ import annotations

import difflib
import functools
import inspect
import re
import warnings
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from types import FunctionType
from typing import Any, TypeVar

__all__ = [
    "check_extra_keywords",
    "chunks",
    "compact",
    "get",
    "link_header",
    "listify",
    "rfc3339",
    "unique",
]

T = TypeVar("T")

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_LINK = re.compile(r"<([^>]*)>((?:\s*;\s*[^,;]+)*)")
_REL = re.compile(r'rel\s*=\s*"?([^";,]+)"?')


def rfc3339(value: datetime | date | str | None) -> str | None:
    """A timestamp as APIs want it: ``2026-01-31T00:00:00Z``.

    Accepts a ``datetime`` (naive ones are taken as UTC), a ``date`` or a
    ``YYYY-MM-DD`` string (its midnight, UTC), or any other string, which is
    passed through unchanged.
    """
    if value is None:
        return None
    if isinstance(value, str):
        # A bare date is a common thing to type and no API accepts it as a timestamp.
        return f"{value}T00:00:00Z" if _DATE.fullmatch(value) else value
    if not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    text = value.astimezone(UTC).isoformat(timespec="seconds")
    return text.replace("+00:00", "Z")


def listify(value: Any) -> list[Any]:
    """``None`` as ``[]``, one value as a one-item list, an iterable as a list."""
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict)) or not isinstance(value, Iterable):
        return [value]
    return list(value)


def chunks(items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    """Split a sequence into runs of at most ``size``."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def unique(items: Iterable[T]) -> list[T]:
    """The items without repeats, in first-seen order."""
    return list(dict.fromkeys(items))


def compact(mapping: dict[str, Any]) -> dict[str, Any]:
    """A dictionary without its ``None`` values."""
    return {key: value for key, value in mapping.items() if value is not None}


def get(
    item: Any, path: str | Sequence[str | int], default: Any = None, *, separator: str = "."
) -> Any:
    """The value at ``path`` inside a nested item, or ``default`` if it has none.

    ``path`` is keys joined by dots, the names that
    :func:`~socialreaper.tools.flatten` gives columns:
    ``get(video, "snippet.title")``, or ``"snippet.tags.0"`` for the first
    entry of a list. An item that has the whole of ``path`` as one key, as
    flattened items and the results of :meth:`~socialreaper.Query.select`
    can, gives that key's value. For a key with a dot in it, give the keys as
    a tuple instead: ``get(item, ("labels", "a.b"))``.

    In a dictionary each part of the path is a key, numbers included; in a
    list it is a position, counted from 0. ``default`` comes back when a key
    is missing, a position is past the end, or the path goes on from
    something that is neither, such as a string or ``None``. A value that is
    there but ``null`` comes back as ``None``.

    :param item: A dictionary as an API returned it.
    :param path: Where the value is.
    :param default: What to return when there is nothing at ``path``.
    :param separator: What joins the keys in ``path``.
    """
    if isinstance(path, str):
        if isinstance(item, Mapping) and path in item:
            return item[path]
        keys: Sequence[str | int] = path.split(separator)
    else:
        keys = path
    value = item
    for key in keys:
        if isinstance(value, Mapping):
            if key in value:
                value = value[key]
            elif not isinstance(key, str) and str(key) in value:
                value = value[str(key)]
            else:
                return default
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            position = _position(key)
            if position is None or position >= len(value):
                return default
            value = value[position]
        else:
            return default
    return value


def _position(key: str | int) -> int | None:
    """``key`` as a position in a list, or ``None`` if it is not a whole number of 0 or more."""
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key if key >= 0 else None
    # No list is long enough for more digits, and int() refuses thousands of them.
    if isinstance(key, str) and key.isascii() and key.isdigit() and len(key) <= 18:
        return int(key)
    return None


def link_header(value: str | None) -> dict[str, str]:
    """The URLs in a ``Link`` response header, by relation.

    ``<https://api/x?page=2>; rel="next", <https://api/x?page=9>; rel="last"``
    becomes ``{"next": "https://api/x?page=2", "last": "https://api/x?page=9"}``.
    """
    links: dict[str, str] = {}
    for url, attributes in _LINK.findall(value or ""):
        relation = _REL.search(attributes)
        if relation:
            for name in relation.group(1).split():
                links.setdefault(name, url)
    return links


def check_extra_keywords(cls: type) -> None:
    """Wrap the public methods of a client or query class, which are its steps.

    Public methods of ``cls`` that take ``**params`` pass keywords they do not
    know straight to the API, so a misspelt argument is sent as a parameter
    and quietly ignored. Each such method is wrapped to warn when a keyword
    is close to one of the method's own arguments, or when ``limit`` goes to
    a method that has none.

    This includes methods that ``cls`` inherits from classes outside the
    package, such as a mixin that gives two query classes the same step.

    Each public method is also wrapped to note, on what it returns, which
    step made it and with which arguments, if the result has a
    ``_note_step(owner, name, arguments)`` method. Queries use this to tell
    themselves apart between runs.
    """
    for name in dir(cls):
        if name.startswith("_"):
            continue
        function = inspect.getattr_static(cls, name)
        if not inspect.isfunction(function) or function in _CHECKED:
            continue
        if name not in vars(cls) and function.__module__.startswith(f"{__package__}."):
            # What every client or query inherits, such as limit(), is not a step.
            continue
        parameters = inspect.signature(function).parameters.values()
        known: list[str] | None = None
        if any(p.kind is p.VAR_KEYWORD for p in parameters):
            known = [
                p.name
                for p in parameters
                if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.name != "self"
            ]
        elif _is_async(function):
            # Only a plain function can hand back a query to note.
            continue
        setattr(cls, name, _checked(function, known))


_CHECKED: weakref.WeakSet[Callable[..., Any]] = weakref.WeakSet()


def _is_async(function: FunctionType) -> bool:
    return (
        inspect.iscoroutinefunction(function)
        or inspect.isasyncgenfunction(function)
        or inspect.isgeneratorfunction(function)
    )


def _checked(function: FunctionType, known: list[str] | None) -> Callable[..., Any]:
    signature = inspect.signature(function)

    @functools.wraps(function)
    def checked(*args: Any, **kwargs: Any) -> Any:
        if known is not None:
            for key in kwargs.keys() - set(known):
                _warn_about_keyword(function.__name__, key, kwargs[key], known)
        result = function(*args, **kwargs)
        note = getattr(result, "_note_step", None)
        if note is not None and args:
            note(args[0], function.__name__, _given(signature, args, kwargs))
        return result

    _CHECKED.add(checked)
    return checked


def _given(
    signature: inspect.Signature, args: Sequence[Any], kwargs: dict[str, Any]
) -> dict[str, Any]:
    """The arguments of a method call by name, without ``self`` or defaults it did not give."""
    given: dict[str, Any] = {}
    bound = signature.bind(*args, **kwargs)
    for position, (name, value) in enumerate(bound.arguments.items()):
        if position == 0:
            continue
        if signature.parameters[name].kind is inspect.Parameter.VAR_KEYWORD:
            given.update(value)
        else:
            given[name] = value
    return given


def _warn_about_keyword(method: str, key: str, value: Any, known: list[str]) -> None:
    if key == "limit":
        warnings.warn(
            f"{method}() has no limit, so limit={value!r} is sent to the API as a parameter; "
            f"use .limit({value!r}) to stop after that many items",
            stacklevel=3,
        )
        return

    def plain(name: str) -> str:
        return name.replace("_", "").lower()

    # The API's own spelling of an argument, such as safeSearch for safe_search.
    if any(plain(key) == plain(name) for name in known):
        return
    close = difflib.get_close_matches(key, known, n=1, cutoff=0.8)
    if close:
        warnings.warn(
            f"{method}() sends {key}={value!r} to the API as it is; did you mean {close[0]}?",
            stacklevel=3,
        )
