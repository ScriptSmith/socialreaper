"""Small helpers shared by the platform modules and the rest of the package."""

from __future__ import annotations

import functools
import inspect
import math
import re
import sys
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from types import FunctionType
from typing import Any, Literal, TypeVar
from urllib.parse import SplitResult, quote, unquote, urlsplit

from .exceptions import ConfigurationError

if sys.version_info >= (3, 14):
    from annotationlib import Format

__all__ = [
    "Order",
    "When",
    "address",
    "at_or_after",
    "chunks",
    "compact",
    "epoch",
    "filled",
    "filled_list",
    "get",
    "handle",
    "link_header",
    "listify",
    "named",
    "note_steps",
    "refuse_empty",
    "rfc3339",
    "segment",
    "segments",
    "split_list",
    "split_url",
    "unique",
]

T = TypeVar("T")
F = TypeVar("F", bound=Callable[..., Any])

#: The direction of a sorted list, on every platform.
Order = Literal["asc", "desc"]

#: What a date argument takes, on every platform. See :func:`rfc3339`.
When = datetime | date | int | float | str | None

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_EIGHT_DIGITS = re.compile(r"\d{8}", re.ASCII)
_YEAR = re.compile(r"\d{4}", re.ASCII)
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})", re.IGNORECASE
)
# The start of an address without its https://, which no id and no name of an account looks like.
_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+/", re.IGNORECASE)
# The names in the escaped pattern of an address, and those of numbers.
_BRACES = re.compile(r"\\\{(\w+)\\\}")
_NUMBER = re.compile(r"\\\{(\w+):d\\\}")
_LINK = re.compile(r"<([^>]*)>((?:\s*;\s*[^,;]+)*)")
_REL = re.compile(r'rel\s*=\s*"?([^";,]+)"?')


def rfc3339(value: When) -> str | None:
    """A time as many APIs want it: ``2026-01-31T00:00:00Z``.

    Accepts a ``datetime`` (naive ones are taken as UTC), a ``date`` (its
    midnight, UTC), seconds since 1970, or a string with any of these:
    ``2026-01-31``, ``20260131``, ``2026-01-31T09:30`` or ``1769817600``. Any
    other string goes through unchanged, and so does one that is a whole
    timestamp already.

    The time is cut to the second, whichever end of a range it is. Two ranges
    then still meet where one's end is the other's start.

    :raises ConfigurationError: For empty or blank text, a date that does not
        exist, a year alone, a number that is no time, such as one in
        milliseconds, or a value of another type.
    """
    if value is None:
        return None
    if isinstance(value, str) and _TIMESTAMP.fullmatch(value):
        return value
    moment = _moment(value)
    return str(value) if moment is None else moment.isoformat().replace("+00:00", "Z")


def epoch(value: When) -> int | str | None:
    """A time as other APIs want it: whole seconds since 1970.

    Takes what :func:`rfc3339` takes. A string that is no time goes through unchanged.
    """
    if value is None:
        return None
    moment = _moment(value)
    return str(value) if moment is None else int(moment.timestamp())


def at_or_after(
    since: When, times: Callable[[Any], Iterable[Any]], *, margin: int = 0
) -> Callable[[Any], bool] | None:
    """A function that says whether an item is from ``since`` or later, or ``None`` without one.

    It is for a list that comes newest first from an API with no filter for dates. Given to
    :class:`~socialreaper.query.TakeWhile`, it ends the list at the first older item. An item
    with no time that can be read passes, so that it does not end the list.

    :param times: Gives the times that the place of an item in the list goes by. The earliest
        counts, to the second.
    :param margin: How many seconds before ``since`` an item can be from as well.
    :raises ConfigurationError: As :func:`epoch` does, and for a string that is no time.
    """
    start = epoch(since)
    if start is None:
        return None
    if isinstance(start, str):
        raise ConfigurationError(f"since={since!r} is not a time")

    def seconds(value: Any) -> int | None:
        try:
            found = epoch(value)
        except ConfigurationError:
            return None
        return found if isinstance(found, int) else None

    def recent(item: Any) -> bool:
        found = [moment for value in times(item) if (moment := seconds(value)) is not None]
        return not found or min(found) >= start - margin

    return recent


def _moment(value: datetime | date | float | str) -> datetime | None:
    """``value`` as a time in UTC, cut to the second, or ``None`` for a string that is no time."""
    found: datetime | date | float | None
    filled(value, "a date")
    if not isinstance(value, str):
        found = value
    elif _YEAR.fullmatch(value.strip()):
        raise ConfigurationError(
            f"{value!r} is not a time; for that year, give {value.strip()}-01-01"
        )
    elif _EIGHT_DIGITS.fullmatch(value.strip()) or _DATE.fullmatch(value.strip()):
        try:
            found = date.fromisoformat(value.strip())
        except ValueError:
            raise ConfigurationError(f"there is no such date as {value!r}") from None
    else:
        found = _number(value)
        if found is None:
            try:
                found = datetime.fromisoformat(value.strip())
            except ValueError:
                return None
    if isinstance(found, bool) or not isinstance(found, (date, int, float)):
        raise ConfigurationError(f"{value!r} is not a time")
    try:
        if isinstance(found, (int, float)):
            return _EPOCH + timedelta(seconds=math.floor(found))
        if not isinstance(found, datetime):
            found = datetime(found.year, found.month, found.day)
        if found.tzinfo is None:
            found = found.replace(tzinfo=UTC)
        return found.astimezone(UTC).replace(microsecond=0)
    except (OverflowError, ValueError):
        raise ConfigurationError(
            f"{value!r} is not a time: a number is in seconds since 1970, not in milliseconds"
        ) from None


def _number(text: str) -> float | None:
    """The number that ``text`` is, or ``None``. Eight digits are one too."""
    try:
        # float() reads 2026_01_31 as a number.
        return None if "_" in text else float(text)
    except ValueError:
        return None


def filled(value: T, what: str = "an id or a name") -> T:
    """``value`` as it is, if there is anything in it.

    An unset variable in a shell gives empty text. An API can take that for a
    filter that was not given, and then answers with everything.

    :param what: What the message calls the value.
    :raises ConfigurationError: For ``None``, and for text that is empty or blank.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ConfigurationError(f"{what} is empty; check that the variable it comes from is set")
    return value


def filled_list(value: Any) -> list[Any]:
    """What :func:`listify` gives, if there is something in each of the values.

    :raises ConfigurationError: As :func:`filled` does, for any of them.
    """
    return [filled(one) for one in listify(value)]


def split_list(value: Any, separators: str = ",") -> list[Any]:
    """The values in a list, in text with commas between them, or in a list of such texts.

    For ids, codes and tags, which have no commas in them. The names of games
    can, as in "Warhammer 40,000": see :func:`filled_list` for those. What is
    not text, such as a number, stays as it is, and nothing between two commas
    is no value.

    :param separators: The characters that can be between the values.
    :raises ConfigurationError: As :func:`filled` does, for text without a value in it.
    """
    values: list[Any] = []
    for one in filled_list(value):
        if isinstance(one, str):
            for separator in separators[1:]:
                one = one.replace(separator, separators[0])
            parts = [part.strip() for part in one.split(separators[0])]
            filled("".join(parts))
            values += filter(None, parts)
        else:
            values.append(one)
    return values


def excluded(value: Any) -> set[str]:
    """What an account's posts are asked for without: ``replies``, ``reposts`` or both.

    :raises ConfigurationError: For any other word.
    """
    kinds = set(split_list(value))
    for kind in kinds - {"replies", "reposts"}:
        raise ConfigurationError(f"exclude takes replies and reposts, not {kind!r}")
    return kinds


def refuse_empty(**arguments: Any) -> None:
    """Refuse empty text in arguments that can be left out. ``None`` is one that was.

    :raises ConfigurationError: As :func:`filled` does, naming the argument.
    """
    for name, value in arguments.items():
        if value is not None:
            filled(value, name)


def handle(value: Any) -> str:
    """The name of an account from ``name`` or ``@name``.

    :raises ConfigurationError: As :func:`filled` does, also for ``@`` alone.
    """
    return filled(str(filled(value)).strip().removeprefix("@"))


def segment(value: Any, safe: str = "") -> str:
    """An id or a name as one segment of a URL path, so that what is typed cannot change the path.

    :param safe: Characters to leave as they are, besides letters, digits and ``_.-~``.
    :raises ConfigurationError: For ``None``, empty or blank text, ``.`` and
        ``..``, which would make it the path of another endpoint.
    """
    text = str(filled(value))
    if text in (".", ".."):
        raise ConfigurationError(f"{text!r} is not an id or a name")
    return quote(text, safe=safe)


def segments(value: Any) -> str:
    """Text with slashes in it, such as ``owner/name``, as that many segments of a URL path.

    Slashes at its ends are dropped.

    :raises ConfigurationError: As :func:`segment` does, for any of them.
    """
    return "/".join(segment(part) for part in str(filled(value)).strip("/").split("/"))


def split_url(url: str, what: str | None = None) -> SplitResult:
    """What ``urlsplit`` gives for a URL that somebody typed.

    :param what: What the message calls the URL. Without it, the message shows
        what comes after any password in it.
    :raises ConfigurationError: For one that cannot be taken apart, such as
        ``https://[half/``.
    """
    try:
        return urlsplit(url)
    except ValueError:
        shown = what or repr(url.rpartition("@")[2])
        raise ConfigurationError(f"{shown} is not a valid URL") from None


def address(
    value: Any, kind: str, table: Mapping[str, Sequence[str]], *hosts: str
) -> dict[str, str] | None:
    """What the address of a web page names, or ``None`` if ``value`` is a name or an id.

    ``table`` has the patterns of the addresses that are taken for each kind of thing::

        {"user": ("/{name}",), "post": ("/{name}/status/{id:d}/*", "/post?id={id:d}")}

    ``{name}`` stands for one segment of the path, or for one value in the query
    that has only letters, digits, ``_`` and ``-``. ``{id:d}`` stands for a
    number, and ``/*`` at the end of a path for any more segments, or none. A
    pattern that starts with a slash counts on each of ``hosts``, which can have
    braces too, and any other pattern has its own host. The first one that fits
    gives what its braces stand for, by name.

    An address can be without its ``https://``. A ``www.``, ``m.`` or
    ``mobile.`` in front of the host, a fragment, and parameters that are not in
    the pattern make no difference.

    :raises ConfigurationError: For an address that no pattern fits, and as
        :func:`split_url` does.
    """
    text = str(value).strip()
    if "://" not in text:
        if not _HOST.match(text):
            return None
        text = f"https://{text}"
    url = split_url(text)
    page = f"{url.scheme}://{url.netloc.lower()}{unquote(url.path)}".rstrip("/")
    patterns = [
        f"{host}{pattern}"
        for pattern in table[kind]
        for host in (hosts if pattern.startswith("/") else ("",))
    ]
    for pattern in patterns:
        found = _address_pattern(pattern).match(f"{page}?{url.query}")
        if found:
            return found.groupdict()
    wanted = "its id"
    if patterns:
        example = patterns[0].removesuffix("/*").replace(":d}", "}")
        wanted = f"an address like https://{example}"
    raise ConfigurationError(f"{value!r} does not name one {kind}: give {wanted}")


def named(value: Any, kind: str, table: Mapping[str, Sequence[str]], *hosts: str) -> Any:
    """What :func:`address` gives for the last braces of the pattern, or ``value`` if it is none.

    That is the name or the id of the thing itself, as in ``/{name}/status/{id}``.

    :raises ConfigurationError: As :func:`address` and :func:`filled` do.
    """
    found = address(value, kind, table, *hosts)
    return filled(value) if found is None else list(found.values())[-1]


@functools.cache
def _address_pattern(pattern: str) -> re.Pattern[str]:
    """A pattern for :func:`address` as a regular expression. A ``?`` ends the path."""
    page, _, query = (re.escape(part) for part in pattern.partition("?"))
    page = _BRACES.sub(r"(?P<\1>[^/?]+)", page.replace(r"/\*", "(/.*)?"))
    if query:
        query = _BRACES.sub(r"(?P<\1>[\\w-]+)", query.replace(r"\&", "&(.*&)?"))
        query = f"(.*&)?{query}(&|$)"
    # Lazy, as a www. can be part of what the braces of a host stand for.
    start = "" if "://" in pattern else r"https?://((www|m|mobile)\.)??"
    return re.compile(_NUMBER.sub(r"(?P<\1>-?[0-9]+)", rf"{start}{page}\?{query}"))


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


def note_steps(cls: type) -> None:
    """Wrap the public methods of a client or query class, which are its steps.

    What a step returns then has a note of the step and its arguments, if it has
    a ``_note_step(owner, name, named, positional)`` method. Queries use this to
    tell themselves apart between runs.

    This includes methods that ``cls`` inherits from classes outside the
    package, such as a mixin that gives two query classes the same step.

    A dictionary given as ``params`` is copied, since a query reads it only
    when it runs. ``None`` stands for an empty one.
    """
    for name in dir(cls):
        if name.startswith("_"):
            continue
        function = inspect.getattr_static(cls, name)
        # Only a plain function can hand back a query to note.
        if not inspect.isfunction(function) or function in _NOTING or _is_async(function):
            continue
        if name not in vars(cls) and function.__module__.startswith(f"{__package__}."):
            # What every client or query inherits, such as limit(), is not a step.
            continue
        setattr(cls, name, _noting(function))


_NOTING: weakref.WeakSet[Callable[..., Any]] = weakref.WeakSet()


def notes_itself(function: F) -> F:
    """Leave a method out of :func:`note_steps`, as what it calls has noted the step."""
    _NOTING.add(function)
    return function


def _signature(function: Callable[..., Any]) -> inspect.Signature:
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


def _noting(function: FunctionType) -> Callable[..., Any]:
    signature = _signature(function)

    @functools.wraps(function)
    def noting(*args: Any, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if "params" in kwargs and isinstance(params, Mapping):
            kwargs["params"] = dict(params)
        result = function(*args, **kwargs)
        note = getattr(result, "_note_step", None)
        if note is not None and args:
            note(args[0], function.__name__, *_given(signature, args, kwargs))
        return result

    _NOTING.add(noting)
    return noting


def _given(
    signature: inspect.Signature, args: Sequence[Any], kwargs: dict[str, Any]
) -> tuple[dict[str, Any], list[Any]]:
    """The arguments of a method call, without ``self`` or defaults it did not give.

    First those with names, and then those that can only be given by position,
    without the names that the method has for them.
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
    return named, positional
