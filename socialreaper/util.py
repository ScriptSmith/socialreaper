"""Small helpers shared by the platform modules and the rest of the package."""

from __future__ import annotations

import difflib
import functools
import inspect
import math
import re
import sys
import warnings
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from types import FunctionType
from typing import Any, Literal, TypeVar
from urllib.parse import SplitResult, quote, unquote, urlsplit

from .exceptions import ConfigurationError
from .http import split_query
from .redact import hide_url

if sys.version_info >= (3, 14):
    from annotationlib import Format

__all__ = [
    "ISO_TIME",
    "UNIX_TIME",
    "Order",
    "When",
    "address",
    "check_extra_keywords",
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
    "own_words",
    "refuse_empty",
    "rfc3339",
    "segment",
    "segments",
    "split_list",
    "split_url",
    "takes_dates",
    "unique",
]

T = TypeVar("T")
F = TypeVar("F", bound=Callable[..., Any])

#: The direction of a sorted list, on every platform.
Order = Literal["asc", "desc"]

#: What a date argument takes, on every platform. See :func:`rfc3339`.
When = datetime | date | int | float | str | None

#: Patterns for ``Client._date_params``: seconds since 1970, and what :func:`rfc3339` gives.
#: Eight digits are a date, which an API would read as a time in 1970.
UNIX_TIME = r"(?!\d{8}$)-?\d+"
ISO_TIME = r"\d{4}-\d{2}-\d{2}[Tt]\S+"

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
        the URL without its query and any password.
    :raises ConfigurationError: For one that cannot be taken apart, such as
        ``https://[half/``.
    """
    try:
        return urlsplit(url)
    except ValueError:
        shown = what or repr(hide_url(split_query(url)[0]))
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


def check_extra_keywords(cls: type) -> None:
    """Wrap the public methods of a client or query class, which are its steps.

    Public methods of ``cls`` that take ``**params`` pass keywords they do not
    know straight to the API, so a misspelt argument is sent as a parameter
    and quietly ignored. Each such method is wrapped to warn when a keyword
    is close to one of the method's own arguments, when it is another
    platform's word for sorting or for the start or the end of a date range,
    when it is an argument that the method used to have, or when ``limit`` goes
    to a method that has none. The name of an argument that can only be given by position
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
        own = _OWN_WORDS.get(function, frozenset())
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
        setattr(cls, name, _checked(function, known, own))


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


_OWN_WORDS: weakref.WeakKeyDictionary[Callable[..., Any], frozenset[str]] = (
    weakref.WeakKeyDictionary()
)


def own_words(*names: str) -> Callable[[F], F]:
    """Mark a method whose endpoint has parameters that look like a mistake.

    ``names`` are what the API calls something that the method has another word
    for, such as ``direction`` for ``order``. As extra keywords they give no
    warning, and unlike the method's arguments they are not suggested either.
    """

    def mark(function: F) -> F:
        _OWN_WORDS[function] = frozenset(names)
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


def _checked(
    function: FunctionType, known: list[str] | None, own: frozenset[str]
) -> Callable[..., Any]:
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
            for key in kwargs.keys() - set(known) - own:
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


# The words of the platforms' APIs and methods for the two ends of a date
# range, as _plain() gives them.
_DATE_WORDS = {
    "since": frozenset({"after", "fromdate", "publishedafter", "since", "startedat", "starttime"}),
    "until": frozenset(
        {"before", "beforetimestamp", "endedat", "endtime", "publishedbefore", "todate", "until"}
    ),
}
# Their words for what a list is sorted by and for the direction, as _plain() gives them.
_SORT_WORDS = frozenset({"direction", "order", "reverse", "sort", "sortorder"})
_DIRECTIONS = frozenset({"asc", "ascending", "desc", "descending"})
# These are paging cursors in some APIs, which are text.
_CURSORS = frozenset({"after", "before"})
# Arguments of 2.0.0b1 that no API knows, with what each is called now, if it is still there.
_FORMER = {"direct": None, "newest_first": "order"}


def _plain(name: str) -> str:
    return name.replace("_", "").lower()


class KeywordWarning(UserWarning):
    """A keyword that a step sends to the API, though it was probably meant as something else.

    The command words it for the command line from ``key`` and ``meant``, the
    name that the step or its endpoint has for it, if one is close.
    """

    def __init__(self, message: str, key: str = "", meant: str | None = None) -> None:
        super().__init__(message)
        self.key = key
        self.meant = meant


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
            KeywordWarning(
                f"{method}() has no limit, so limit={value!r} is sent to the API as a parameter; "
                f"use .limit({value!r}) to stop after that many items",
                key,
            ),
            stacklevel=3,
        )
        return
    # The API's own spelling of an argument, such as safeSearch for safe_search.
    if any(_plain(key) == _plain(name) for name in known):
        return
    end = next((end for end, words in _DATE_WORDS.items() if _plain(key) in words), None)
    former = _FORMER.get(key)
    # The API of a client from elsewhere may have a parameter by any of these names.
    ours = function.__module__.startswith(f"{__package__}.platforms.")
    if ours and _plain(key) in _SORT_WORDS:
        if value is not None:
            _warn_about_sorting(method, key, value, known)
        return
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
            KeywordWarning(
                f"{method}() sends {key}={value!r} to the API as it is; did you mean {meant}?",
                key,
                close[0],
            ),
            stacklevel=3,
        )
    elif (end or key in _FORMER) and ours:
        dates = any(_plain(name) in words for name in known for words in _DATE_WORDS.values())
        missing = key if end is None else end if dates else "date filter"
        warnings.warn(
            KeywordWarning(
                f"{method}() has no {missing}, so {key}={value!r} is sent to the API as a parameter",
                key,
            ),
            stacklevel=3,
        )


def _warn_about_sorting(method: str, key: str, value: Any, known: list[str]) -> None:
    directs = _plain(key) in ("direction", "reverse") or str(value).lower() in _DIRECTIONS
    name = "order" if directs else "sort"
    meant = name if name in known else None
    warnings.warn(
        KeywordWarning(
            f"{method}() sends {key}={value!r} to the API as it is; did you mean {meant}?"
            if meant
            else f"{method}() has no {key}, so {key}={value!r} is sent to the API as a parameter",
            key,
            meant,
        ),
        stacklevel=4,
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
