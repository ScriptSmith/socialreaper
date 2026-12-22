"""Small helpers shared by the platform modules and the rest of the package."""

from __future__ import annotations

import difflib
import functools
import inspect
import re
import sys
import warnings
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from types import FunctionType
from typing import Any, Literal, TypeVar
from urllib.parse import quote

from .exceptions import ConfigurationError
from .http import redact_params

if sys.version_info >= (3, 14):
    from annotationlib import Format

__all__ = [
    "ISO_TIME",
    "UNIX_TIME",
    "Order",
    "check_extra_keywords",
    "chunks",
    "compact",
    "get",
    "link_header",
    "listify",
    "rfc3339",
    "segment",
    "segments",
    "takes_dates",
    "unique",
]

T = TypeVar("T")
F = TypeVar("F", bound=Callable[..., Any])

#: The direction of a sorted list, on every platform.
Order = Literal["asc", "desc"]

#: Patterns for ``Client._date_params``: seconds since 1970, and what :func:`rfc3339` gives.
UNIX_TIME = r"-?\d+"
ISO_TIME = r"\d{4}-\d{2}-\d{2}[Tt]\S+"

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


def segment(value: Any, safe: str = "") -> str:
    """An id or a name as one segment of a URL path, so that what is typed cannot change the path.

    :param safe: Characters to leave as they are, besides letters, digits and ``_.-~``.
    :raises ConfigurationError: For ``None``, an empty string, ``.`` and
        ``..``, which would make it the path of another endpoint.
    """
    text = "" if value is None else str(value)
    if not text:
        raise ConfigurationError(
            "an id or a name is empty; check that the variable it comes from is set"
        )
    if text in (".", ".."):
        raise ConfigurationError(f"{text!r} is not an id or a name")
    return quote(text, safe=safe)


def segments(value: Any) -> str:
    """Text with slashes in it, such as ``owner/name``, as that many segments of a URL path.

    Slashes at its ends are dropped.

    :raises ConfigurationError: As :func:`segment` does, for any of them.
    """
    return "/".join(segment(part) for part in str(value).strip("/").split("/"))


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
    is close to one of the method's own arguments, when it is another
    platform's word for the start or the end of a date range, when it is an
    argument that the method used to have, or when ``limit`` goes to a method
    that has none. The name of an argument that can only be given by position
    raises :class:`TypeError` when that argument is missing, since the keyword
    would go to the API in its place.

    This includes methods that ``cls`` inherits from classes outside the
    package, such as a mixin that gives two query classes the same step.

    Each public method is also wrapped to note, on what it returns, which
    step made it and with which arguments, if the result has a
    ``_note_step(owner, name, named, positional)`` method. Queries use this to
    tell themselves apart between runs.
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
        parameters = _signature(function).parameters.values()
        known: list[str] | None = None
        if any(p.kind is p.VAR_KEYWORD for p in parameters):
            known = [
                p.name
                for p in parameters
                if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.name != "self"
            ]
            known += _TAKES_DATES.get(function, ())
        elif _is_async(function):
            # Only a plain function can hand back a query to note.
            continue
        setattr(cls, name, _checked(function, known))


_CHECKED: weakref.WeakSet[Callable[..., Any]] = weakref.WeakSet()
_TAKES_DATES: weakref.WeakKeyDictionary[Callable[..., Any], tuple[str, ...]] = (
    weakref.WeakKeyDictionary()
)


def takes_dates(*names: str) -> Callable[[F], F]:
    """Mark a method that has no date arguments, but whose endpoint filters by date.

    ``names`` are what the API calls the start and the end. As extra keywords
    they then give no warning, and are suggested for other platforms' words.
    """

    def mark(function: F) -> F:
        _TAKES_DATES[function] = names
        return function

    return mark


def _signature(function: FunctionType) -> inspect.Signature:
    """The signature of a method, also while the class it returns is still being made.

    From Python 3.14 on annotations are evaluated when they are asked for, and
    they can name a class that does not exist yet.
    """
    if sys.version_info >= (3, 14):
        return inspect.signature(function, annotation_format=Format.FORWARDREF)
    return inspect.signature(function)


def _is_async(function: FunctionType) -> bool:
    return (
        inspect.iscoroutinefunction(function)
        or inspect.isasyncgenfunction(function)
        or inspect.isgeneratorfunction(function)
    )


def _checked(function: FunctionType, known: list[str] | None) -> Callable[..., Any]:
    signature = _signature(function)
    by_position = [p.name for p in signature.parameters.values() if p.kind is p.POSITIONAL_ONLY]

    @functools.wraps(function)
    def checked(*args: Any, **kwargs: Any) -> Any:
        if known is not None:
            absent = by_position[len(args) :]
            for name in absent:
                if name in kwargs:
                    raise TypeError(
                        f"{function.__name__}() takes {' and '.join(by_position[1:])} by position, "
                        f"so leave out {name}="
                    )
            for key in kwargs.keys() - set(known):
                _warn_about_keyword(function, args, key, kwargs[key], known, absent)
        result = function(*args, **kwargs)
        note = getattr(result, "_note_step", None)
        if note is not None and args:
            note(args[0], function.__name__, *_given(signature, args, kwargs))
        return result

    _CHECKED.add(checked)
    return checked


def _given(
    signature: inspect.Signature, args: Sequence[Any], kwargs: dict[str, Any]
) -> tuple[dict[str, Any], list[Any]]:
    """The arguments of a method call, without ``self`` or defaults it did not give.

    First those with names, and then those that can only be given by position,
    without the names that the method has for them. A credential is hidden,
    going by the name of its argument or extra keyword.
    """
    named: dict[str, Any] = {}
    positional: list[Any] = []
    bound = signature.bind(*args, **kwargs)
    for position, (name, value) in enumerate(bound.arguments.items()):
        if position == 0:
            continue
        kind = signature.parameters[name].kind
        if kind is inspect.Parameter.VAR_KEYWORD:
            named.update(value)
        elif kind is inspect.Parameter.VAR_POSITIONAL:
            positional.extend(value)
        elif kind is inspect.Parameter.POSITIONAL_ONLY:
            positional.append(value)
        else:
            named[name] = value
    return redact_params(named), positional


# The words of the platforms' APIs and methods for the two ends of a date
# range, as _plain() gives them.
_DATE_WORDS = {
    "since": frozenset({"after", "fromdate", "publishedafter", "since", "startedat", "starttime"}),
    "until": frozenset(
        {"before", "beforetimestamp", "endedat", "endtime", "publishedbefore", "todate", "until"}
    ),
}
# These are paging cursors in some APIs, which are text.
_CURSORS = frozenset({"after", "before"})
# Arguments of 2.0.0b1 that no API knows, with what each is called now, if it is still there.
_FORMER = {"direct": None, "newest_first": "order"}


def _plain(name: str) -> str:
    return name.replace("_", "").lower()


def _warn_about_keyword(
    function: FunctionType,
    args: Sequence[Any],
    key: str,
    value: Any,
    known: list[str],
    absent: list[str],
) -> None:
    method = function.__name__
    if key == "limit":
        warnings.warn(
            f"{method}() has no limit, so limit={value!r} is sent to the API as a parameter; "
            f"use .limit({value!r}) to stop after that many items",
            stacklevel=3,
        )
        return
    # The API's own spelling of an argument, such as safeSearch for safe_search.
    if any(_plain(key) == _plain(name) for name in known):
        return
    end = next((end for end, words in _DATE_WORDS.items() if _plain(key) in words), None)
    former = _FORMER.get(key)
    if former in known:
        close = [former]
    elif end is None:
        close = difflib.get_close_matches(key, [*known, *absent], n=1, cutoff=0.8)
    elif _is_meant(args, key, value, end in known):
        return
    else:
        close = [name for name in known if _plain(name) in _DATE_WORDS[end]]
    if close:
        meant = f"{method}({value!r})" if close[0] in absent else close[0]
        warnings.warn(
            f"{method}() sends {key}={value!r} to the API as it is; did you mean {meant}?",
            stacklevel=3,
        )
    # The API of a client from elsewhere may have a parameter by that name.
    elif (end or key in _FORMER) and function.__module__.startswith(f"{__package__}.platforms."):
        dates = any(_plain(name) in words for name in known for words in _DATE_WORDS.values())
        missing = key if end is None else end if dates else "date filter"
        warnings.warn(
            f"{method}() has no {missing}, so {key}={value!r} is sent to the API as a parameter",
            stacklevel=3,
        )


def _is_meant(args: Sequence[Any], key: str, value: Any, has_argument: bool) -> bool:
    """Whether a word for a date is right as it is: ``None``, a cursor, or the API's own.

    The API's own name for an argument works only with a value that needs no
    conversion, since extra keywords get none.
    """
    if value is None:
        return True
    client = getattr(args[0], "_client", args[0]) if args else None
    own = getattr(client, "_date_params", {}).get(key)
    if own is not None:
        return has_argument and re.fullmatch(own, str(value)) is not None
    return _plain(key) in _CURSORS and isinstance(value, str) and not _DATE.match(value)
