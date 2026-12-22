"""The ``socialreaper`` command.

The command line mirrors the Python API: after the platform come the same
steps a query is built from, each with its arguments, chained one after
another::

    socialreaper youtube channel @YouTube videos --limit 10 comments --limit 50 -o comments.csv

is ``YouTube.from_env().channel("@YouTube").videos(limit=10).comments(limit=50)``
saved as CSV. Nothing here knows about any particular platform: steps, their
options and their help text are read from the client and query classes, so
whatever the Python API has, the command has too.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import difflib
import errno
import importlib
import importlib.util
import inspect
import io
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import textwrap
import threading
import time
import types
import warnings
from collections import deque
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import (
    IO,
    Annotated,
    Any,
    ForwardRef,
    Literal,
    NamedTuple,
    Optional,
    Union,
    cast,
    get_args,
    get_origin,
)

from . import credentials
from .client import Client, __version__
from .exceptions import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ServerError,
    SocialReaperError,
    _CredentialsError,
)
from .files import check_writable, replacing
from .query import (
    Ended,
    Limited,
    Query,
    State,
    _changed,
    _changed_notice,
    _fingerprint,
    _is_done,
    _LeftOut,
    _traces,
)
from .redact import BY_NAME, CREDENTIAL_NAMES, hide_url
from .tools import CsvWriter, JsonlWriter, LateFile, flatten
from .util import KeywordWarning, _is_async, _signature, get

if sys.version_info >= (3, 12):
    from typing import TypeAliasType as _TypeAlias
else:

    class _TypeAlias:
        """No alias is one before ``type`` makes them."""


if sys.version_info >= (3, 14):
    from annotationlib import Format

__all__ = ["main"]

FORMATS = ("jsonl", "json", "csv")
#: File extensions of formats that a name can ask for and the command cannot write.
OTHER_FORMATS = {
    "arrow", "avro", "feather", "h5", "hdf5", "ods", "orc", "parquet", "pdf", "pickle", "pkl",
    "psv", "sql", "db", "sqlite", "sqlite3", "duckdb", "tab", "toml", "tsv", "xls", "xlsb", "xlsm",
    "xlsx", "htm", "html", "xml", "yaml", "yml",
    "7z", "br", "bz2", "gz", "lz4", "rar", "tar", "tgz", "xz", "zip", "zst",
}  # fmt: skip
#: What ``-o`` can call standard output.
STANDARD_OUTPUT = ("-", "/dev/stdout", "/dev/fd/1")
WHEN = ("auto", "always", "never")
_HIDDEN = {name for name in dir(Client) if not name.startswith("_")} | {
    name for name in dir(Query) if not name.startswith("_")
}
# What a method calls to make a query, other than a query class.
_QUERY_MAKERS = frozenset({"_each", "_look_up", "_query", "call", "paginate"})
#: Every control character but a tab and a newline.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
#: Those that JSON text can hold as they are.
_CONTROL_IN_JSON = re.compile(r"[\x7f-\x9f]")
_PARAM = re.compile(r"^\s*:param (\w+):\s*(.*)$")
_TRUE = ("true", "yes", "1")
_FALSE = ("false", "no", "0")

USAGE = "[options] PLATFORM STEP [arguments] [STEP [arguments] ...]"

DOCUMENTATION = "https://socialreaper.readthedocs.io/en/latest"

#: The columns of a line of help where there is no terminal.
WIDTH = 79

#: The exit statuses of a run that did not succeed, which scripts depend on. The
#: guide lists them.
FAILED = 1
WRONG_COMMAND = 2
TRY_LATER = 3
NO_CREDENTIALS = 4
INTERRUPTED = 130
#: As a program stopped by SIGPIPE has, after the reader of the output went away.
PIPE_CLOSED = 141

#: From how many rows on the command says that it is writing a CSV file, which it
#: does all at once at the end.
MANY_ROWS = 1000

#: Options that apply to the whole run. They may appear anywhere on the line.
#: Modules whose platforms every run adds, as ``--load`` does. Read from the
#: environment only, never from a ``.env`` file: loading a module runs its code.
PLATFORMS_VARIABLE = "SOCIALREAPER_PLATFORMS"

#: Each is (names, value placeholder or None for a flag, help).
OPTIONS: tuple[tuple[tuple[str, ...], str | None, str], ...] = (
    (("-o", "--output"), "FILE", "Write to FILE instead of standard output, which is also -."),
    (("-f", "--format"), "FORMAT", "jsonl, json or csv. Default: FILE's extension, else jsonl."),
    (("--append",), None, "Add to FILE instead of replacing it."),
    (("--total",), "N", "Stop after N items in total, whatever the steps' own limits."),
    (
        ("--checkpoint",),
        "FILE",
        "Save a checkpoint in FILE. If FILE exists, continue from it and add to what earlier runs wrote.",
    ),
    (
        ("--skip-errors",),
        None,
        "When one item or its children cannot be read (deleted, private), carry on with the next.",
    ),
    (
        ("--flatten",),
        None,
        "Flatten nested items into one level, in JSON and JSON Lines. CSV is the same without it.",
    ),
    (
        ("--with-parent",),
        "KEY",
        "Add the id of the item each result came from under KEY, such as repo_id.",
    ),
    (
        ("--common",),
        None,
        "Give posts, comments and the like the same keys on every platform. They are platform, "
        "id, url, author, created_at and text.",
    ),
    (
        ("--select",),
        "PATHS",
        "Keep only these values of each item, such as id,text=snippet.title: each is PATH "
        "or NAME=PATH. Repeatable.",
    ),
    (
        ("--pretty",),
        "WHEN",
        "Indent JSON output: auto (when writing to a terminal), always or never.",
    ),
    (
        ("--color",),
        "WHEN",
        "Colour JSON output: auto (on a terminal, unless NO_COLOR is set), always or never.",
    ),
    (
        ("--progress",),
        "WHEN",
        "Show progress on standard error: auto (on a terminal, when the items go elsewhere), "
        "always or never. Needs the cli extra.",
    ),
    (("--env-file",), "FILE", "Read credentials from FILE instead of ./.env"),
    (
        ("--load",),
        "MODULE",
        "Add the platforms that MODULE defines, or only MODULE:CLASS. Repeatable; "
        f"{PLATFORMS_VARIABLE} names modules to load on every run.",
    ),
    (
        ("--max-wait",),
        "SECONDS",
        "Longest rate-limit wait to sit out. Default: 900, which is 15 minutes. 0 never "
        "waits, -1 waits as long as it takes.",
    ),
    (
        ("--page-size",),
        "N",
        "Ask for at most N items in each request. Default: as many as the API allows.",
    ),
    (
        ("-v", "--verbose"),
        None,
        "Log waits and retries to standard error; twice for every request.",
    ),
    (
        ("-q", "--quiet"),
        None,
        "Say nothing when all is well: no count of items, waits, retries or progress line. "
        "Errors, skipped items and paths of --select that no item had still show.",
    ),
    (("--version",), None, "Print the version and exit."),
    (("-h", "--help"), None, "Show help for wherever it appears on the line."),
)


class UsageError(SocialReaperError):
    """The command line could not be understood."""


def _status(error: SocialReaperError) -> int:
    """The exit status after ``error`` stopped the run."""
    if isinstance(error, (AuthenticationError, _CredentialsError)):
        return NO_CREDENTIALS
    if isinstance(error, (UsageError, ConfigurationError)):
        return WRONG_COMMAND
    if isinstance(error, NetworkError):
        # A request that the HTTP library refuses to send is refused every time.
        return TRY_LATER if getattr(error.__cause__, "retryable", True) else FAILED
    return TRY_LATER if isinstance(error, (RateLimitError, ServerError)) else FAILED


class _Help(Exception):
    """Help was asked for at this point of the command line."""

    def __init__(self, target: object = None, name: str = "") -> None:
        self.target = target
        self.name = name


@dataclass
class _Settings:
    output: str | None = None
    format: str | None = None
    append: bool = False
    total: int | None = None
    #: The --limit of paginate and call, another name for --total.
    limit: int | None = None
    checkpoint: str | None = None
    skip_errors: bool = False
    flatten: bool = False
    with_parent: str | None = None
    common: bool = False
    select: str | None = None
    pretty: str = "auto"
    color: str = "auto"
    progress: str = "auto"
    env_file: str | None = None
    max_wait: float | None = None
    page_size: int | None = None
    load: tuple[str, ...] = ()
    verbose: int = 0
    quiet: bool = False
    version: bool = False


class _Words:
    """The command line, consumed from the left, with the run-wide options picked out."""

    def __init__(self, words: Sequence[str]) -> None:
        self._words = list(words)
        self.settings = _Settings()
        #: The run-wide options with a value that have been read.
        self._given: set[str] = set()
        self._names = {name: (names, value) for names, value, _ in OPTIONS for name in names}

    def __bool__(self) -> bool:
        return bool(self._words)

    def peek(self) -> str | None:
        return self._words[0] if self._words else None

    def take(self) -> str:
        return self._words.pop(0)

    def remaining(self) -> list[str]:
        return list(self._words)

    def turn_into_help(self) -> None:
        """Read ``help WORDS``, which comes next, as ``WORDS --help``."""
        self._words = [*self._words[1:], "--help"]

    def value(self, option: str, options: Collection[str] | None = None) -> str:
        """Consume the value that follows ``option``.

        With ``options``, a word that names one of them, a run-wide option
        or ``--`` is refused: the value is missing, and the word is meant as
        what it names.
        """
        if not self._words:
            raise UsageError(f"{option} needs a value")
        word = self._words[0]
        name = word.partition("=")[0]
        if options is not None and (
            name in self._names or name in options or re.fullmatch(r"--|-v{2,}", word)
        ):
            raise UsageError(
                f"{option} needs a value; write {option}=VALUE for one that starts with -"
            )
        return self._words.pop(0)

    def take_global(self, options: Collection[str] = ()) -> bool:
        """Consume the next word if it is a run-wide option other than help.

        ``options`` names the other options that could come next, which
        cannot be the value of a run-wide option.
        """
        word = self.peek()
        if word is None:
            return False
        if re.fullmatch(r"-v{2,}", word):
            self.take()
            self.settings.verbose += len(word) - 1
            return True
        name, separator, inline = word.partition("=")
        known = self._names.get(name)
        if known is None or name in ("-h", "--help"):
            return False
        names, placeholder = known
        self.take()
        field = names[-1].lstrip("-").replace("-", "_")
        if placeholder is None and separator:
            if field in ("verbose", "version"):
                raise UsageError(f"{name} takes no value")
            if inline.lower() not in _TRUE + _FALSE:
                raise UsageError(f"{name} is true or false, not {inline!r}")
            setattr(self.settings, field, inline.lower() in _TRUE)
            return True
        if placeholder is None:
            current = getattr(self.settings, field)
            setattr(
                self.settings,
                field,
                current + 1 if isinstance(current, int) and not isinstance(current, bool) else True,
            )
            return True
        if not separator and self.peek() in ("-h", "--help"):
            # Help for this part of the line comes before the missing value.
            return True
        text = inline if separator else self.value(name, options)
        if field == "load":
            self.settings.load = (*self.settings.load, text)
            return True
        if field == "select":
            _selection(text)
            if self.settings.select is not None:
                text = f"{self.settings.select},{text}"
                _selection(text)
            self.settings.select = text
            return True
        if field in self._given:
            raise UsageError(f"{name} takes one value")
        self._given.add(field)
        value: Any = text
        try:
            if field in ("total", "page_size"):
                value = int(text)
            elif field == "max_wait":
                value = float(text)
        except ValueError:
            raise UsageError(f"{name} needs a number, not {text!r}") from None
        if field == "total" and value < 0:
            raise _negative(name, text)
        if field == "page_size" and value < 1:
            raise UsageError(f"{name} needs a number of 1 or more, not {text!r}")
        setattr(self.settings, field, value)
        if field == "format" and text not in FORMATS:
            raise UsageError(f"--format is one of {', '.join(FORMATS)}, not {text!r}")
        if field in ("pretty", "color", "progress") and text not in WHEN:
            raise UsageError(f"{name} is one of {', '.join(WHEN)}, not {text!r}")
        return True

    def skip_globals(self) -> None:
        while self.take_global():
            pass

    def value_of(
        self, parameter: _Parameter, option: str, options: Collection[str], *, extra: bool = False
    ) -> Any:
        """Consume and convert the value that follows ``option``, which gives ``parameter``."""
        return self.convert(parameter, self.value(option, options), extra=extra)

    def convert(self, parameter: _Parameter, text: str, *, extra: bool = False) -> Any:
        return parameter.convert(text, extra=extra)


# -- reading the Python API ---------------------------------------------------------


def _program() -> str:
    """How the command was called, which is what help tells people to type."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    if spec is not None and spec.name in (f"{__package__}.__main__", f"{__package__}.cli"):
        return f"{Path(sys.executable).name} -m {spec.name.removesuffix('.__main__')}"
    return "socialreaper"


def _negative(
    option: str, text: str, instead: str = "leave it out to get every item"
) -> UsageError:
    """The error for a negative limit. ``instead`` says how to have none, if that is possible."""
    hint = f"; {instead}" if instead else ""
    return UsageError(f"{option} needs a number of 0 or more, not {text!r}{hint}")


def _command(name: str) -> str:
    return name.replace("_", "-")


def _module(function: Callable[..., Any]) -> types.ModuleType | None:
    """The module a method was written in, where the names in its annotations are found."""
    return sys.modules.get(getattr(function, "__module__", "") or "")


def _signature_of(function: Callable[..., Any]) -> inspect.Signature:
    """The signature of a method, with its annotations as types or as text.

    From Python 3.14 on annotations are evaluated when they are asked for, and
    they can name what is only imported for a type checker. They are all text
    then, as they are in a module that imports ``annotations`` from ``__future__``.
    """
    if sys.version_info >= (3, 14):
        try:
            return inspect.signature(function)
        except Exception:
            return inspect.signature(function, annotation_format=Format.STRING)
    return inspect.signature(function)


def _query_class(function: Callable[..., Any]) -> type[Query[Any]] | None:
    """The query class a method returns, read from its return annotation."""
    module = _module(function)
    annotation = _signature_of(function).return_annotation
    name = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "")
    name = str(name).split("[", 1)[0].rsplit(".", 1)[-1]
    cls = getattr(module, name, None) if module else None
    return cls if isinstance(cls, type) and issubclass(cls, Query) else None


def _step_names(cls: type) -> list[str]:
    """The methods of a client or query class that are steps: those that return a query."""
    return [
        name
        for name in dir(cls)
        if not name.startswith("_")
        and name not in _HIDDEN
        and inspect.isfunction(getattr(cls, name))
        and _query_class(getattr(cls, name)) is not None
    ]


def _steps(target: object) -> dict[str, Callable[..., Any]]:
    """The step methods of a client or query, bound, by command name."""
    return {_command(name): getattr(target, name) for name in _step_names(type(target))}


def _unannotated(cls: type) -> list[types.FunctionType]:
    """The public methods of a client or query class that do not say what they return.

    They are no steps, since nothing tells them from helpers.
    """
    return [
        method
        for name in dir(cls)
        if not name.startswith("_")
        and name not in _HIDDEN
        and inspect.isfunction(method := getattr(cls, name))
        and not _is_async(inspect.unwrap(method))
        and _signature(method).return_annotation is inspect.Signature.empty
    ]


def _makes_query(method: types.FunctionType) -> bool:
    """Whether a method names a query class, or calls something that makes a query."""
    code = getattr(inspect.unwrap(method), "__code__", None)
    names = code.co_names if code is not None else ()
    module = _module(method)
    found = [getattr(module, name, None) for name in names]
    return not _QUERY_MAKERS.isdisjoint(names) or any(
        isinstance(value, type) and issubclass(value, Query) for value in found
    )


def _explain_missing_steps(
    cls: type[Client], command: Sequence[str], stderr: IO[str], *, shows_help: bool
) -> None:
    """Say why methods of a platform of somebody's own are not offered as steps.

    Called where its author would miss them. After a line that was refused
    these are the methods it names. With help they are also those that look
    like steps, and other helpers are not mentioned.
    """
    if cls.__module__.startswith(f"{__package__}."):
        return
    named = {_command(word) for word in command}
    missing: dict[str, None] = {}
    classes: list[type] = [cls]
    for one in classes:
        for method in _unannotated(one):
            if _command(method.__name__) in named or (shows_help and _makes_query(method)):
                missing[f"{method.__qualname__}()"] = None
        for step in _step_names(one):
            following = _query_class(getattr(one, step))
            if following is not None and following not in classes:
                classes.append(following)
    if not missing:
        return
    if len(missing) == 1:
        text = "has no return annotation, so it is not offered as a step. If it returns a query,"
    else:
        text = (
            "have no return annotation, so they are not offered as steps. If they return queries,"
        )
    stderr.write(f"socialreaper: {', '.join(missing)} {text} say so, as in -> Query[Item]\n")


def _next_steps(method: Callable[..., Any]) -> list[str]:
    """Names of the steps that can follow ``method``."""
    cls = _query_class(method)
    return [_command(step) for step in _step_names(cls)] if cls is not None else []


def _on_the_line(match: re.Match[str]) -> str:
    """What the line calls the method that ``match`` names: an option or a step."""
    name = _command(match[match.lastindex or 0])
    return f"--{name}" if any(f"--{name}" in names for names, _, _ in OPTIONS) else name


def _plain(text: str) -> str:
    """Docstring markup as plain text for a terminal, with methods called what the line does."""
    text = re.sub(r":meth:`~?(?:[\w.]*\.)?(\w+)`|``\.(\w+)\(\)``", _on_the_line, text)
    text = re.sub(r":\w+:`~?(?:[\w.]*\.)?([^`]+)`", r"\1", text)
    return text.replace("``", "")


def _prose(text: str, width: int = WIDTH) -> list[str]:
    """Docstring prose as lines for a terminal.

    Paragraphs are wrapped again, as removing markup shortens their lines,
    and indented blocks such as examples are kept as they are.
    """
    lines: list[str] = []
    for block in re.split(r"\n\s*\n", _plain(text).strip()):
        if lines:
            lines.append("")
        if any(line.startswith(" ") for line in block.splitlines()):
            lines += block.splitlines()
            continue
        lines += _wrapped(re.sub(r"::$", ":", " ".join(block.split())), width)
    return lines


def _wrapped(text: str, width: int, indent: str = "") -> list[str]:
    """``text`` as lines of at most ``width``, those after the first with ``indent``."""
    return textwrap.wrap(
        text, width, subsequent_indent=indent, break_long_words=False, break_on_hyphens=False
    )


def _summary(obj: object) -> str:
    text = inspect.getdoc(obj) or ""
    return _plain(text.split("\n\n", 1)[0].replace("\n", " ").strip())


def _summaries(cls: type) -> list[tuple[str, str]]:
    """The steps of a client or query class, each with the first sentence about it."""
    return [(_command(name), _summary(getattr(cls, name))) for name in _step_names(cls)]


def _param_docs(obj: object) -> dict[str, str]:
    """The ``:param name:`` lines of a docstring, with their continuation lines."""
    docs: dict[str, str] = {}
    current: str | None = None
    for line in (inspect.getdoc(obj) or "").splitlines():
        match = _PARAM.match(line)
        if match:
            current = match.group(1)
            docs[current] = match.group(2).strip()
        elif current and line.startswith((" ", "\t")) and line.strip():
            docs[current] += " " + line.strip()
        else:
            current = None
    return {name: _plain(text) for name, text in docs.items()}


#: The types that a parameter that takes a single value can be annotated with.
_SINGLE: dict[str, type] = {
    "int": int,
    "float": float,
    "bool": bool,
    "str": str,
    "None": type(None),
    "datetime": datetime,
    "date": date,
}

#: The types that a parameter that takes any number of values can be annotated with.
_SEVERAL: dict[str, type] = {
    kind.__name__: kind for kind in (Iterable, Collection, Sequence, list, tuple, set, frozenset)
}

#: The types that a parameter that takes a JSON object can be annotated with.
_OBJECTS: dict[str, type] = {kind.__name__: kind for kind in (Mapping, dict)}

#: What an annotation can name although its module does not have it, as when it
#: is imported for a type checker only.
_KNOWN: dict[str, Any] = {
    **_SINGLE,
    **_SEVERAL,
    **_OBJECTS,
    "Annotated": Annotated,
    "Any": Any,
    "Literal": Literal,
    "Optional": Optional,
    "Union": Union,
}


class _Missing(type):
    """Lets :class:`_Unresolved` stand wherever a name can in an annotation."""

    def __getattr__(cls, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return _KNOWN.get(name, cls)

    def __getitem__(cls, item: Any) -> Any:
        return types.GenericAlias(cls, item)

    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        return cls


class _Unresolved(metaclass=_Missing):
    """In place of a type that is not there when the code runs."""


#: Marks a union that an annotation has by its name, as ``When`` is one.
_ALIAS = object()


class _Names(dict[str, Any]):
    """The names in the module of an annotation, and something for each that it does not have."""

    def __getitem__(self, name: str) -> Any:
        value = super().__getitem__(name)
        if get_origin(value) in (Union, types.UnionType):
            return cast("Any", Annotated)[value, _ALIAS]
        return value

    def __missing__(self, name: str) -> Any:
        return _KNOWN.get(name) or getattr(builtins, name, _Unresolved)


def _evaluated(text: str, module: object) -> list[Any]:
    """The type that an annotation in text stands for, or the parts of a union, which can be text."""
    names = _Names(vars(module) if module is not None else {})
    with contextlib.suppress(Exception):
        return [eval(text, {}, names)]  # noqa: S307 - the module's own code
    try:
        tree = ast.parse(text, mode="eval").body
    except SyntaxError:
        return [_Unresolved]
    if isinstance(tree, ast.BinOp):
        # Python cannot evaluate "Region" | None with the quotes.
        return [ast.unparse(tree.left), ast.unparse(tree.right)]
    return [_Unresolved]


def _value(alias: Any) -> Any:
    """What an alias made with ``type`` stands for, which Python evaluates when it is asked for."""
    try:
        return alias.__value__
    except Exception:
        return _Unresolved


@dataclass
class _Takes:
    """What an annotation says that a parameter takes."""

    #: What a value can be, apart from a listed one or a mapping. ``object`` is
    #: for what is no class.
    types: set[Any] = field(default_factory=set)
    #: Those that a word is turned into. One that an alias has next to ``str`` is
    #: not: the methods that take a ``When`` or several ids read the text themselves.
    reads: set[Any] = field(default_factory=set)
    choices: dict[str, Any] = field(default_factory=dict)
    several: bool = False
    mapping: bool = False


def _takes(annotation: Any, module: object, within: Collection[Any] = ()) -> _Takes:
    """Read an annotation, given as a type or as text from ``module``.

    :param within: The names being read already. A type alias can name itself.
    """
    takes, named = _Takes(), {*within}
    waiting = [(annotation, False)]
    while waiting:
        kind, as_text = waiting.pop(0)
        if isinstance(kind, ForwardRef):
            kind = kind.__forward_arg__
        origin, args = get_origin(kind), get_args(kind)
        is_alias = origin is Annotated and any(note is _ALIAS for note in args[1:])
        if isinstance(kind, (str, _TypeAlias)):
            if kind in named:
                continue
            named.add(kind)
            if isinstance(kind, str):
                waiting += [(part, as_text) for part in _evaluated(kind, module)]
                continue
            is_alias, origin, args = True, Annotated, (_value(kind),)
        if origin is Annotated:
            as_text = as_text or (is_alias and str in _takes(args[0], module, named).types)
            waiting.append((args[0], as_text))
        elif origin is Literal:
            takes.choices.update((str(value), value) for value in args)
        elif origin in (Union, types.UnionType):
            waiting += [(part, as_text) for part in args]
        elif (origin or kind) in _SEVERAL.values():
            takes.several = True
            waiting += [(part, as_text) for part in args]
        elif (origin or kind) in _OBJECTS.values():
            takes.mapping = True
        elif kind is not ...:
            one = type(None) if kind is None else origin or kind
            one = one if isinstance(one, type) else object
            takes.types.add(one)
            if not as_text:
                takes.reads.add(one)
            waiting += [(part, as_text) for part in args]
    if str in takes.types and {date, datetime} & takes.types:
        # 20260101 is a date, and as a number a time in 1970.
        takes.reads -= {int, float}
    return takes


@dataclass(frozen=True, eq=False)
class _Parameter:
    """A parameter of a step, or a setting of a platform, as the command line has it.

    Reading the line, help, errors and completion all go by this.
    """

    name: str
    default: Any
    kind: Any
    #: What a value can be: see :class:`_Takes`.
    types: frozenset[Any]
    reads: frozenset[Any]
    #: The values that its type lists, by how each is written. They are in a
    #: ``Literal``, which can be behind an alias or be what it takes several of.
    choices: Mapping[str, Any]
    #: Whether those are all it takes, apart from ``None``.
    fixed: bool
    #: Whether it takes a mapping, which is a JSON object on the command line.
    takes_object: bool
    #: Whether its type is for any number of values.
    several: bool
    #: Whether it takes a single value, so that giving it twice is a mistake. One
    #: not known to may take several.
    takes_one: bool
    #: Whether it takes nothing but true or false (or ``None``).
    only_bool: bool

    @classmethod
    def of(cls, parameter: inspect.Parameter, module: object = None) -> _Parameter:
        """The record of a parameter. ``module`` is where its method was written."""
        takes = _takes(parameter.annotation, module)
        kinds, others = takes.types, takes.types - {type(None)}
        choices = {} if _Unresolved in kinds else takes.choices
        plain = not (takes.several or takes.mapping or takes.choices)
        unannotated = parameter.annotation is parameter.empty
        return cls(
            name=parameter.name,
            default=parameter.default,
            kind=parameter.kind,
            types=frozenset(kinds),
            reads=frozenset(takes.reads),
            choices=choices,
            fixed=bool(choices) and not others and not takes.mapping,
            takes_object=takes.mapping,
            several=takes.several,
            takes_one=not takes.several and kinds <= {*_SINGLE.values()},
            only_bool=(plain and others == {bool})
            or (unannotated and isinstance(parameter.default, bool)),
        )

    @property
    def option(self) -> str:
        """The option that gives it, if it has one."""
        return f"--{_command(self.name)}"

    @property
    def has_option(self) -> bool:
        """Whether it can be given by its name, and so as an option."""
        return self.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )

    @property
    def has_place(self) -> bool:
        """Whether it takes a word of the step that is not an option, or every one that is left."""
        return self.kind not in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.VAR_KEYWORD)

    @property
    def called(self) -> str:
        """What messages call it: its option, or its place in the usage line."""
        return self.option if self.has_option else self.name.upper()

    @property
    def required(self) -> bool:
        return self.default is inspect.Parameter.empty and self.kind not in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )

    @property
    def is_flag(self) -> bool:
        """Whether its option stands for true by itself, and has a ``--no-`` form."""
        return isinstance(self.default, bool) or self.only_bool

    @property
    def takes_rest(self) -> bool:
        """Whether, as the last with a place, it takes every word up to the next step."""
        return self.several or self.kind == inspect.Parameter.VAR_POSITIONAL

    def convert(self, text: str, *, extra: bool = False) -> Any:
        """Turn a command-line word into a type that it takes.

        :param extra: Whether ``-P`` can give it a value that is not one of its choices.
        """
        if text in self.choices:
            return self.choices[text]
        lower = text.lower()
        if self.fixed:
            same = next((choice for choice in self.choices if choice.lower() == lower), None)
            if same is None and lower == "none" and type(None) in self.types:
                return None
            hint = ""
            if same is not None:
                hint = f"; did you mean {same}?"
            elif extra and self.has_option:
                hint = f"; -P {shlex.quote(f'{self.name}={text}')} sends it as it is"
            raise UsageError(
                f"{self.called} is one of {', '.join(self.choices)}, not {text!r}{hint}"
            )
        if type(None) in self.reads and (
            text == "None" or (lower == "none" and str not in self.reads)
        ):
            return None
        if self.takes_object:
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
            if str not in self.types:
                raise UsageError(
                    f"{self.called} needs a JSON object, such as "
                    f'\'{{"name": "value"}}\', not {text!r}'
                )
            return text
        if (isinstance(self.default, bool) or bool in self.reads) and lower in _TRUE + _FALSE:
            return lower in _TRUE
        if self.only_bool:
            raise UsageError(f"{self.called} is true or false, not {text!r}")
        return self._number(text)

    def _number(self, text: str) -> Any:
        """A word as a number, if the parameter takes one."""
        whole = int in self.reads or (
            isinstance(self.default, int) and not isinstance(self.default, bool)
        )
        fraction = float in self.reads or isinstance(self.default, float)
        if not (whole or fraction):
            return text
        with contextlib.suppress(ValueError):
            number = int(text)
            if self.name == "limit" and number < 0:
                if self.default is None:
                    raise _negative(self.called, text)
                none = type(None) in self.reads
                without = f"{self.called} none gets every item" if none else ""
                raise _negative(self.called, text, without)
            return number
        if fraction:
            with contextlib.suppress(ValueError):
                number = float(text)
                if math.isfinite(number):
                    return number
        if self.types <= {int, float, bool, type(None), _Unresolved, inspect.Parameter.empty}:
            kind = "a number" if fraction else "a whole number"
            raise UsageError(f"{self.called} needs {kind}, not {text!r}")
        return text


def _parameters(function: Callable[..., Any]) -> list[_Parameter]:
    """The parameters of a method, as the command line has them."""
    module = _module(function)
    return [_Parameter.of(p, module) for p in _signature_of(function).parameters.values()]


def _by_option(parameters: Iterable[_Parameter]) -> dict[str, _Parameter]:
    """The parameters that have an option, by its name without the dashes."""
    return {_command(p.name): p for p in parameters if p.has_option}


def _pair(word: str) -> tuple[str, str]:
    name, separator, value = word.partition("=")
    if not separator or not name:
        raise UsageError(f"expected name=value, got {_shown(word)!r}")
    return name, value


def _collect(into: dict[str, Any], name: str, value: Any) -> None:
    """Store a value, turning repeats of the same name into a list."""
    if name in into:
        earlier = into[name]
        into[name] = [*earlier, value] if isinstance(earlier, list) else [earlier, value]
    else:
        into[name] = value


def _call_step(
    name: str,
    method: Callable[..., Any],
    words: _Words,
    *,
    dry: bool = False,
    cls: type[Client] | None = None,
    stderr: IO[str] | None = None,
) -> Any:
    """Read one step's arguments from the command line and call it.

    ``cls`` is the platform's client class, for errors to say what is a
    setting of it. Warnings about its parameters go to ``stderr``.

    With ``dry``, the arguments are read and checked but the method is not
    called: a blank object of the query class it returns stands in for its
    result, which is all that help needs.
    """
    parameters = {p.name: p for p in _parameters(method)}
    positional = [p for p in parameters.values() if p.has_place]
    variadic = bool(positional) and positional[-1].kind == inspect.Parameter.VAR_POSITIONAL
    takes_rest = bool(positional) and positional[-1].takes_rest
    by_option = _by_option(parameters.values())
    takes_extra = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    known = {"-P", "--param", *_option_names(parameters.values())}
    following = _next_steps(method)
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    # The words behind args. Each positional parameter got its first value from one.
    given: list[str] = []

    while words:
        word = words.peek() or ""
        forced = False
        if word in ("-h", "--help"):
            raise _Help(method, name)
        if word in ("-P", "--param"):
            words.take()
            key, value = _pair(words.value(word))
            if not takes_extra:
                raise UsageError(f"{name} takes no extra parameters")
            own = parameters.get(key)
            if own is not None and own.has_option:
                if value in own.choices or not own.fixed:
                    shown = "VALUE" if BY_NAME.named(key) else shlex.quote(_shown(value))
                    raise UsageError(
                        f"{name} has an option for {key}: use {own.option} {shown} "
                        f"instead of {word}"
                    )
                # A value that the API may have learnt since, in place of the usual one.
                if key in kwargs and own.takes_one:
                    raise UsageError(f"{own.option} takes one value")
                if own in positional[: len(given)]:
                    earlier, label = given[positional.index(own)], key.upper()
                    raise UsageError(
                        f"{name}: {earlier!r} already gives the {label}, so {word} cannot"
                    )
            _collect(kwargs, key, value)
            continue
        if word == "--":
            # The word after -- is a value, even if it starts with a dash.
            words.take()
            if not words:
                raise UsageError("-- needs a value after it")
            word = words.peek() or ""
            forced = True
        elif word.startswith("-") and len(word) > 1 and not _looks_negative(word):
            option, separator, inline = word.lstrip("-").partition("=")
            negated = option.startswith("no-") and option[3:] in by_option
            parameter = (
                by_option.get(option[3:] if negated else option) if word.startswith("--") else None
            )
            if parameter is None or (negated and not parameter.is_flag):
                if words.take_global(known):
                    continue
                if parameter is not None:
                    raise UsageError(
                        f"{name} has no option --{option}: --{option[3:]} is not a yes-or-no option"
                    )
                if word.startswith("--") and option in (_command(p.name) for p in positional):
                    label = option.replace("-", "_").upper()
                    raise UsageError(f"{name} has no option --{option}: {label} is given as a word")
                given_as = word.partition("=")[0]
                hint = _option_hint(given_as, known, cls, _query_class(method), words.remaining())
                if not hint and takes_extra:
                    hint = " (use -P name=value for raw API parameters)"
                if positional and not word.startswith("--"):
                    hint += "; put -- before a value that starts with -"
                raise UsageError(f"{name} has no option {given_as}{hint}")
            words.take()
            if parameter.name in kwargs and parameter.takes_one:
                raise UsageError(f"{parameter.option} takes one value")
            if parameter in positional[: len(given)]:
                word = given[positional.index(parameter)]
                raise _given_twice(name, positional, parameter, word, after=False)
            if negated:
                if separator:
                    raise UsageError(f"--{option} takes no value")
                _collect(kwargs, parameter.name, False)
            elif separator:
                value = words.convert(parameter, inline, extra=takes_extra)
                _collect(kwargs, parameter.name, value)
            elif parameter.is_flag and (words.peek() or "").lower() not in _TRUE + _FALSE:
                _collect(kwargs, parameter.name, True)
            else:
                if words.peek() in ("-h", "--help"):
                    raise _Help(method, name)
                value = words.value_of(parameter, word, known, extra=takes_extra)
                _collect(kwargs, parameter.name, value)
            continue
        filled = len(args)
        if (
            not forced
            and _command(word) in following
            and not _lacks_a_word(positional, filled, kwargs)
        ):
            if not (dry or args or kwargs) and _takes_search_words(positional):
                raise UsageError(
                    f"{name}: {word!r} is a step, and could also be the words to search for; "
                    f'write "{name} -- {word}" to search for it, or "{name} --query \'\' {word}" '
                    "for that step on everything"
                )
            break
        if filled >= len(positional) and not takes_rest:
            choices = f"; a step would be one of: {', '.join(following)}" if following else ""
            choices += _did_you_mean(word, following)
            raise UsageError(f"{name} has no place for {_shown(word)!r}{choices}")
        parameter = positional[min(filled, len(positional) - 1)]
        if parameter.name in kwargs and parameter.has_option:
            raise _given_twice(name, positional, parameter, word, after=True)
        value = words.convert(parameter, words.take(), extra=takes_extra)
        given.append(word)
        if filled < len(positional) or variadic:
            args.append(value)
        else:
            args[-1] = [*args[-1], value] if isinstance(args[-1], list) else [args[-1], value]
    if isinstance(words, _Unfinished):
        if not words:
            raise _after_step(method, positional, len(args), kwargs)
        return object.__new__(_query_class(method) or Query)
    for parameter in positional[len(args) :]:
        if parameter.kind != inspect.Parameter.POSITIONAL_ONLY:
            continue
        if parameter.name in kwargs:
            label = parameter.name.upper()
            raise UsageError(f"{name}: {label} is given as a word, so -P cannot give it")
    missing = [
        p.name.upper() if p in positional else p.called
        for p in parameters.values()
        if p.required and p not in positional[: len(args)] and p.name not in kwargs
    ]
    if missing:
        raise UsageError(f"{name} needs a value for {' and '.join(missing)}")
    try:
        _signature_of(method).bind(*args, **kwargs)
    except TypeError as exc:
        raise UsageError(f"{name}: {exc}") from exc
    if dry:
        return object.__new__(_query_class(method) or Query)
    with _warnings_worded(name, parameters, stderr or sys.stderr):
        return method(*args, **kwargs)


def _lacks_a_word(positional: Sequence[_Parameter], filled: int, given: Collection[str]) -> bool:
    """Whether a step still needs a word, so that the next one is not read as another step.

    :param filled: How many of ``positional`` have one.
    :param given: The names of those given as options.
    """
    return any(p.required for p in positional[filled:] if p.name not in given or not p.has_option)


@contextlib.contextmanager
def _warnings_worded(
    step: str, parameters: Mapping[str, _Parameter], stderr: IO[str]
) -> Generator[None, None, None]:
    """Turn the warnings about a step's parameters into lines in the words of the command line.

    Other warnings go where they would have gone.
    """
    caught: list[warnings.WarningMessage] = []
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", KeywordWarning)
            yield
    finally:
        said: set[str] = set()
        for one in caught:
            if isinstance(one.message, KeywordWarning):
                said.add(_parameter_warning(step, parameters, one.message))
            else:
                warnings.showwarning(
                    one.message, one.category, one.filename, one.lineno, one.file, one.line
                )
        for line in sorted(said):
            stderr.write(f"socialreaper: {line}\n")


def _parameter_warning(
    step: str, parameters: Mapping[str, _Parameter], warning: KeywordWarning
) -> str:
    """What to say of a ``-P`` that was probably meant as something else."""
    key, meant = warning.key, warning.meant
    if meant is None and key == "limit":
        return (
            f"{step} has no --limit, so limit goes to the API as a parameter; use --total N to "
            "stop after N items"
        )
    if meant is None:
        return f"{step} has no option for {key}, so it goes to the API as a parameter"
    parameter = parameters.get(meant)
    if parameter is None:
        instead = f"-P {meant}=VALUE"
    elif parameter.has_option:
        instead = parameter.option
    else:
        instead = f"{step} {parameter.called}"
    return f"{step} sends {key} to the API as it is; did you mean {instead}?"


def _takes_search_words(positional: Sequence[_Parameter]) -> bool:
    """Whether a step's first word is free text to search for, which could be any word."""
    return bool(positional) and positional[0].name == "query" and str in positional[0].types


def _given_twice(
    step: str, positional: Sequence[_Parameter], parameter: _Parameter, word: str, *, after: bool
) -> UsageError:
    """The error for an argument given both as a word and as an option.

    :param after: Whether the word came after the option.
    """
    label, option = parameter.name.upper(), parameter.option
    word = _shown(word)
    several = parameter is positional[-1] and parameter.takes_rest
    if after:
        verb = "add to" if several else "be"
        text = f"{word!r} would {verb} the {label} that {option} already gives"
    else:
        text = f"{word!r} already gives the {label}, so {option} cannot"
    if several:
        text += f"; give them all as words, or each with {option}"
    return UsageError(f"{step}: {text}")


def _option_names(parameters: Iterable[_Parameter]) -> set[str]:
    """The options of these parameters as they are on the command line, ``--no-`` forms included."""
    options = _by_option(parameters)
    return {f"--{name}" for name in options} | {
        f"--no-{name}" for name, parameter in options.items() if parameter.is_flag
    }


def _looks_negative(word: str) -> bool:
    return bool(re.fullmatch(r"-\d+(\.\d+)?", word))


def _shown(word: str) -> str:
    """A word of the line as an error shows it, without a credential in it."""
    return BY_NAME.words([word])[0]


def _near(word: str, names: Collection[str]) -> str | None:
    """The one of ``names`` that ``word`` looks like a misspelling of, in any case."""
    spelled = {name.lower(): name for name in names}
    near = difflib.get_close_matches(word.lower(), spelled, n=1, cutoff=0.7)
    return spelled[near[0]] if near else None


def _did_you_mean(word: str, names: Collection[str]) -> str:
    """What ends an error that lists what a word could be, if it is close to one of them."""
    near = _near(word, names)
    return f". Did you mean {near}?" if near else ""


def _steps_after(cls: type) -> Iterator[tuple[str, set[str]]]:
    """The steps of a client or query class, each with its options."""
    for name in _step_names(cls):
        _self, *parameters = _parameters(getattr(cls, name))
        yield _command(name), _option_names(parameters)


def _steps_ahead(cls: type | None, words: Iterable[str]) -> Iterator[tuple[str, set[str]]]:
    """The steps from ``cls`` on that ``words`` name, each with its options."""
    for word in map(_command, words):
        steps = dict(_steps_after(cls)) if cls is not None else {}
        if word in steps:
            yield word, steps[word]
            cls = _query_class(getattr(cls, word.replace("-", "_")))


def _option_hint(
    option: str,
    here: Collection[str],
    cls: type[Client] | None,
    following: type | None,
    words: Iterable[str],
) -> str:
    """The end of an error for an option that is not known where it stands, if there is one.

    It says where on the line the option goes, or which option it looks like
    a misspelling of.

    :param here: The options that can stand there, apart from the run-wide ones.
    :param cls: The client class of the platform, if the line names one.
    :param following: The class that has the steps that can come next.
    :param words: What comes after the option.
    """
    elsewhere: dict[str, str] = {}
    for step, options in _steps_ahead(following, words):
        for name in options:
            elsewhere.setdefault(name, f"an option of {step}, and goes after it")
    if cls is not None and following is cls:
        # The line may name no step yet.
        for step, options in _steps_after(cls):
            for name in options:
                elsewhere.setdefault(
                    name, f"an option of steps such as {step}, and goes after them"
                )
    if cls is not None:
        settings = _option_names(_settings_of(cls))
        elsewhere.update(dict.fromkeys(settings, f"a setting, and goes right after {cls.name}"))
    known = {names[-1] for names, _, _ in OPTIONS} | set(here)
    if option in elsewhere and option not in known:
        return f"; it is {elsewhere[option]}"
    near = _near(option.lstrip("-"), [name.lstrip("-") for name in {*known, *elsewhere}])
    if near is None:
        return ""
    where = "" if f"--{near}" in known else f" It is {elsewhere[f'--{near}']}."
    return f"; did you mean --{near}?{where}"


# -- help ------------------------------------------------------------------------


def _usage(text: str, width: int) -> list[str]:
    """A usage line, wrapped without parting a name from the ``...`` after it."""
    lines = _wrapped(f"usage: {text}".replace(" ...", "\xa0..."), width, " " * 7)
    return [line.replace("\xa0", " ") for line in lines]


def _width(stream: IO[str]) -> int:
    """The most columns that a line of help on ``stream`` can have."""
    if not _is_terminal(stream):
        return WIDTH
    return max(shutil.get_terminal_size((WIDTH + 1, 24)).columns - 1, 40)


def _table(
    rows: Sequence[tuple[str, str]], indent: str = "  ", width: int | None = None
) -> list[str]:
    """Rows of two columns. With ``width``, the second one is wrapped to fit in it.

    A first column that is too long for that has a line of its own.
    """
    longest = max((len(left) for left, _ in rows), default=0)
    if width is None:
        return [f"{indent}{left.ljust(longest)}  {right}".rstrip() for left, right in rows]
    most = min(32, width // 2)
    column = max((len(left) for left, _ in rows if len(left) <= most), default=2)
    margin = " " * (len(indent) + column + 2)
    lines: list[str] = []
    for left, right in rows:
        first, *others = _wrapped(right, width - len(margin)) or [""]
        if len(left) > column and first:
            lines.append(f"{indent}{left}")
            left = ""
        lines.append(f"{indent}{left.ljust(column)}  {first}".rstrip())
        lines += [f"{margin}{other}" for other in others]
    return lines


def _described(parameter: _Parameter, docs: Mapping[str, str]) -> str:
    """What the docstring says about a parameter, with its choices if it does not name them all."""
    text = docs.get(parameter.name, "")
    if not parameter.fixed or all(
        re.search(rf"(?<![\w+-]){re.escape(choice)}(?![\w+-])", text)
        for choice in parameter.choices
    ):
        return text
    return f"{text} One of {', '.join(parameter.choices)}.".strip()


def _where_options_are(width: int) -> list[str]:
    """The end of every page but the general one, which has the run-wide options."""
    return _wrapped(
        f"{_program()} --help lists the options that go anywhere, such as -o and --total.", width
    )


def _general_help(platforms: Mapping[str, type[Client]], width: int = WIDTH) -> list[str]:
    program = _program()
    options = [
        (", ".join(names) + (f" {placeholder}" if placeholder else ""), text)
        for names, placeholder, text in OPTIONS
    ]
    ending = (
        "exit status: 0 success, 1 failed, 2 wrong command line, 3 stopped but the same command "
        "can continue later, 4 credentials missing or refused, 130 interrupted.",
        "A value that starts with - goes after --, as in: youtube video -- -kJQP7kiw5Fk",
        f"Run '{program} PLATFORM --help' or '{program} help PLATFORM' for a platform's steps "
        "and credentials, and add --help after any step for its options and what can follow it. "
        f"'{program} platforms' prints the list of platforms alone. '{program} completion --help' "
        "says how to have a shell complete these commands.",
    )
    return [
        *_usage(f"{program} {USAGE}", width),
        "",
        *_wrapped(
            "Collect public data from social media platforms. Steps chain like the Python API:",
            width,
        ),
        "",
        f"  {program} twitch user twitchdev videos --limit 20 -o videos.csv",
        "",
        "platforms:",
        *_table([(name, cls.title) for name, cls in platforms.items()], width=width),
        "",
        "options (anywhere on the line):",
        *_table(options, width=width),
        *(line for text in ending for line in ("", *_wrapped(text, width))),
        "",
        "documentation:",
        f"  {DOCUMENTATION}/guide/cli.html",
    ]


def _example(cls: type[Client]) -> str | None:
    """The command in the docstring of a client class: an indented line that starts with it."""
    found = re.search(r"^ +socialreaper( .+)$", inspect.getdoc(cls) or "", re.MULTILINE)
    return f"{_program()}{found.group(1)}" if found else None


def _platform_help(cls: type[Client], width: int = WIDTH) -> list[str]:
    usage = f"{_program()} [options] {cls.name} [settings] STEP [arguments] [STEP ...]"
    lines = [*_usage(usage, width), "", *_wrapped(_summary(cls) or cls.title, width)]
    example = _example(cls)
    if example:
        lines += ["", "example:", f"  {example}"]
    variables = [(credentials.env_name(cls.name, field), "") for field in cls.env]
    if variables:
        lines += ["", "credentials (environment variables, or lines in a .env file):"]
        lines += _table(variables)
    settings = _settings_of(cls)
    if settings:
        docs = _param_docs(cls)
        lines += ["", "settings (after the platform name; they override the environment):"]
        lines += _table(
            [
                (
                    p.option + ("" if p.is_flag else f" {p.name.upper()}"),
                    _described(p, docs),
                )
                for p in settings
            ],
            width=width,
        )
    lines += ["", "starting points:", *_table(_summaries(cls), width=width)]
    generic = [
        ("fetch PATH [name=value ...]", "Call any endpoint once and print its JSON."),
        ("paginate PATH [name=value ...]", "Follow any list endpoint page by page."),
    ]
    if cls.openapi_url:
        generic += [
            ("operations [SEARCH]", "List the operations in the API's OpenAPI description."),
            ("call OPERATION [name=value ...]", "Call one of them by its id."),
        ]
    lines += ["", "any endpoint:", *_table(generic, width=width)]
    if cls.__module__.startswith(f"{__package__}.platforms."):
        lines += ["", "documentation:", f"  {DOCUMENTATION}/platforms/{cls.name}.html"]
    more = "Add --help after any step to see its options and what can follow it."
    lines += ["", *_wrapped(more, width), *_where_options_are(width)]
    return lines


_ENDPOINT_HELP = {
    "fetch": (
        "fetch PATH [name=value ...]",
        "Call any endpoint once and print its JSON. PATH is relative to the API's base "
        "URL, or a full URL, and each name=value is a query parameter. Of the options for "
        "output it takes -o, --pretty and --color.",
    ),
    "paginate": (
        "paginate PATH [name=value ...]",
        "Follow any list endpoint page by page, writing its items. PATH is relative to "
        "the API's base URL, or a full URL, and each name=value is a query parameter. "
        "--limit N (or --total N) stops after N items.",
    ),
    "operations": (
        "operations [SEARCH]",
        "List the read operations in the API's OpenAPI description whose id, path or "
        "summary contains SEARCH.",
    ),
    "call": (
        "call OPERATION [name=value ...]",
        "Call an operation in the API's OpenAPI description by its id, following its "
        "pages. Each name=value is one of its parameters; the operations command lists "
        "them. --limit N (or --total N) stops after N items.",
    ),
}


#: The run-wide options that fetch and operations, which run no query, have a
#: use for, by their long names.
_RUN_ONCE = {
    "fetch": ("--output", "--format", "--pretty", "--color"),
    "operations": (),
}
_ANY_COMMAND = (
    "--env-file", "--load", "--max-wait", "--verbose", "--quiet", "--version", "--help",
)  # fmt: skip
#: The ones they have no use for and take all the same. A script that adds them
#: to every command loses nothing by it.
_HARMLESS = {
    "fetch": ("--progress", "--skip-errors"),
    "operations": ("--progress", "--skip-errors", "--pretty", "--color"),
}


def _endpoint_help(cls: type[Client], command: str, width: int = WIDTH) -> list[str]:
    usage, text = _ENDPOINT_HELP[command]
    return [
        *_usage(f"{_program()} [options] {cls.name} {usage}", width),
        "",
        *_wrapped(text, min(width, WIDTH)),
        "",
        *_where_options_are(width),
    ]


def _refuse_unused(command: str, settings: _Settings) -> None:
    """Refuse the run-wide options on the line that an endpoint command has no use for."""
    if settings.page_size is not None and command != "operations":
        raise UsageError(
            f"{command} sets no page size, so it has no --page-size; give the API's own "
            "parameter for it as name=value"
        )
    if command not in _RUN_ONCE:
        if settings.common:
            raise UsageError(f"{command} cannot tell what its items are, so it has no --common")
        return
    default = _Settings()
    for names, _, _ in OPTIONS:
        name = names[-1]
        if name in _RUN_ONCE[command] or name in _ANY_COMMAND or name in _HARMLESS[command]:
            continue
        field = name.lstrip("-").replace("-", "_")
        if getattr(settings, field) != getattr(default, field):
            doing = "writes one response" if command == "fetch" else "lists operations"
            raise UsageError(f"{command} {doing}, so it has no {name}")
    if command == "fetch" and _format(settings) == "csv":
        raise UsageError("fetch writes one response as JSON, so it cannot write CSV")


def _settings_of(cls: type[Client]) -> list[_Parameter]:
    """The constructor's own parameters, which can be set after the platform name."""
    hidden = (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
    return [p for p in _parameters(cls.__init__)[1:] if p.kind not in hidden]


def _method_help(name: str, method: Callable[..., Any], width: int = WIDTH) -> list[str]:
    docs, parameters = _param_docs(method), _parameters(method)
    positional = [p for p in parameters if p.has_place]
    rest = positional[-1] if positional and positional[-1].takes_rest else None
    usage = [name]
    arguments: list[tuple[str, str]] = []
    options: list[tuple[str, str]] = []
    flags: list[str] = []
    for parameter in parameters:
        label = parameter.name.upper()
        words = f"{label} ..." if parameter is rest else label
        described = _described(parameter, docs)
        if parameter.takes_object:
            described = f"{described} A JSON object.".strip()
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            options.append(("-P name=value", "Any other API parameter, passed through as given."))
            continue
        option, default = _command(parameter.name), parameter.default
        flag = f"--{option} {label}"
        if parameter.is_flag:
            flag = f"--{option}, --no-{option}" if default is None else f"--{option}"
        if parameter.required and not parameter.has_place:
            described = f"{described} Required.".strip()
        elif default is True:
            described = f"{described} On by default; --no-{option} turns it off.".strip()
        elif default is not False and default not in (inspect.Parameter.empty, None, ()):
            described = f"{described} Default: {default}.".strip()
        if not parameter.has_place:
            options.append((flag, described))
            continue
        usage.append(words if parameter.required else f"[{words}]")
        arguments.append((words, described))
        if parameter.has_option:
            flags.append(flag)
    text = inspect.getdoc(method) or ""
    fields = re.search(r"^\s*:(param|raises|returns?|rtype|type)\b", text, re.MULTILINE)
    prose = text[: fields.start()] if fields else text
    lines = _usage(f"... {' '.join(usage)} [options]", width)
    about = _prose(prose, min(width, WIDTH))
    if about:
        lines += ["", *about]
    if arguments:
        named = f" (or as options, such as {flags[0]})" if flags else ""
        if flags and any(p.kind == inspect.Parameter.POSITIONAL_ONLY for p in positional):
            named = f" (also as {', '.join(flags)})"
        lines += ["", *_wrapped(f"arguments{named}:", width), *_table(arguments, width=width)]
    cls = _query_class(method)
    following = _summaries(cls) if cls is not None else []
    # An id that can be an int is a number, also where it is given as text.
    if any({str, inspect.Parameter.empty} & p.types and int not in p.types for p in positional):
        # A required word is never taken for a step.
        more = rest or not all(p.required for p in positional)
        step = " or names a step" if following and more else ""
        dashes = f"Put -- before a word that starts with -{step}: {name} -- WORD"
        lines += ["", *_wrapped(dashes, width)]
    if options:
        lines += ["", "options:", *_table(options, width=width)]
    if following:
        lines += ["", "can be followed by:", *_table(following, width=width)]
    lines += ["", *_where_options_are(width)]
    return lines


# -- output ------------------------------------------------------------------------


_PAINT = {
    "key": "\x1b[1;34m",
    "string": "\x1b[32m",
    "number": "\x1b[36m",
    "literal": "\x1b[33m",
    "null": "\x1b[2m",
}
_RESET = "\x1b[0m"


def _render(
    value: Any, *, indent: int | None, color: bool, level: int = 0, ascii: bool = False
) -> str:
    """JSON text for ``value``, indented and coloured as asked.

    With ``ascii``, every character outside ASCII is written as a JSON escape.
    """
    if indent is None and not color:
        return json.dumps(value, ensure_ascii=ascii, default=str)

    def paint(kind: str, text: str) -> str:
        return f"{_PAINT[kind]}{text}{_RESET}" if color else text

    def nested(item: Any) -> str:
        return _render(item, indent=indent, color=color, level=level + 1, ascii=ascii)

    if isinstance(value, Mapping):
        parts = [
            f"{paint('key', json.dumps(str(key), ensure_ascii=ascii))}: {nested(item)}"
            for key, item in value.items()
        ]
        return _join(parts, "{", "}", indent, level)
    if isinstance(value, (list, tuple)):
        return _join([nested(item) for item in value], "[", "]", indent, level)
    if value is None:
        return paint("null", "null")
    if isinstance(value, bool):
        return paint("literal", json.dumps(value))
    if isinstance(value, (int, float)):
        return paint("number", json.dumps(value))
    return paint(
        "string", json.dumps(value if isinstance(value, str) else str(value), ensure_ascii=ascii)
    )


def _join(parts: list[str], start: str, end: str, indent: int | None, level: int) -> str:
    if not parts:
        return start + end
    if indent is None:
        return start + ", ".join(parts) + end
    inside = "\n" + " " * (indent * (level + 1))
    return start + inside + ("," + inside).join(parts) + "\n" + " " * (indent * level) + end


class _Stream:
    """Writes items to a text stream as JSON Lines or as one JSON array.

    With ``indent``, each item is spread over several lines, which is easier
    to read on a terminal but is no longer JSON Lines. On a terminal every
    control character in the text is a JSON escape, for the reason that
    :class:`_CsvText` has, and the output is still JSON.
    """

    def __init__(
        self,
        stream: IO[str] | LateFile,
        *,
        array: bool,
        close: bool,
        indent: int | None = None,
        color: bool = False,
    ) -> None:
        self._stream = stream
        self._array = array
        self._close = close
        self._indent = indent
        self._color = color
        self._terminal = _is_terminal(stream)
        self.count = 0

    def write(self, item: Any) -> None:
        try:
            self._write(item, ascii=False)
        except UnicodeEncodeError:
            # The stream's encoding cannot hold some of the text, such as half
            # of a surrogate pair. JSON escapes keep it as the API sent it.
            self._write(item, ascii=True)
        self.count += 1

    def _write(self, item: Any, *, ascii: bool) -> None:
        level = 1 if self._array and self._indent is not None else 0
        text = _render(item, indent=self._indent, color=self._color, level=level, ascii=ascii)
        if self._terminal:
            text = _CONTROL_IN_JSON.sub(lambda match: f"\\u{ord(match[0]):04x}", text)
        if self._array:
            self._stream.write(("," if self.count else "[") + "\n  " + text)
        else:
            self._stream.write(text + "\n")
        self._stream.flush()

    def close(self) -> None:
        if self._array:
            self._stream.write("\n]\n" if self.count else "[]\n")
        if self._close:
            self._stream.close()
        else:
            self._stream.flush()

    def _leave(self) -> bool:
        """Close after a failure before the first item, and say whether a file is as it was."""
        if isinstance(self._stream, LateFile):
            return self._stream.leave()
        self.close()
        return False


class _CsvStream(CsvWriter):
    """Writes items as CSV to standard output, all at once at the end as in a file."""

    def __init__(self, stdout: IO[str], *, fields: list[str] | None = None) -> None:
        self._stdout = stdout
        super().__init__("standard output", fields=fields)

    def _open_special(self) -> IO[str]:
        return cast("IO[str]", _CsvText(self._stdout))


class _CsvText:
    """Standard output as the file of a CSV.

    Text that its encoding cannot hold is escaped, as it is in a CSV file. On
    a terminal so are the control characters in other people's text, which
    could move the cursor or worse. Windows would turn each newline into two
    characters, also those inside a cell, so that is turned off.
    """

    def __init__(self, stream: IO[str], *, close: bool = False) -> None:
        self._stream = stream
        self._close = close
        self._encoding = getattr(stream, "encoding", None) or "utf-8"
        self._terminal = _is_terminal(stream)
        if isinstance(stream, io.TextIOWrapper) and not self._terminal:
            stream.reconfigure(newline="\n")

    def write(self, text: str) -> None:
        if self._terminal:
            text = _escaped(text)
        held = text.encode(self._encoding, errors="backslashreplace")
        self._stream.write(held.decode(self._encoding))

    def close(self) -> None:
        if self._close:
            self._stream.close()
        else:
            self._stream.flush()


class _CsvFile(CsvWriter):
    """Writes items to a CSV file, which can be a terminal, such as ``/dev/tty``."""

    def _open_special(self) -> IO[str] | None:
        file = super()._open_special()
        if file is None or not _is_terminal(file):
            return file
        return cast("IO[str]", _CsvText(file, close=True))


def _escaped(text: str) -> str:
    """``text`` as a terminal can show it, with its control characters as escapes."""
    return _CONTROL.sub(lambda match: f"\\x{ord(match[0]):02x}", text)


def _names_a_terminal(path: str) -> bool:
    """Whether what is at ``path`` is a terminal, as ``/dev/tty`` is."""
    try:
        if not stat.S_ISCHR(os.stat(path).st_mode):
            return False
        with open(path, "w", encoding="utf-8") as file:
            return file.isatty()
    except OSError:
        return False


def _is_terminal(stream: IO[str] | LateFile) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def _style(settings: _Settings, stream: IO[str] | LateFile) -> tuple[int | None, bool]:
    """How to show JSON on ``stream``: the indent (or ``None``) and whether to colour it."""
    terminal = _is_terminal(stream)
    pretty = settings.pretty == "always" or (settings.pretty == "auto" and terminal)
    color = settings.color == "always" or (
        settings.color == "auto"
        and terminal
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM") != "dumb"
    )
    return (2 if pretty else None), color


def _format(settings: _Settings) -> str:
    if settings.format is not None:
        return settings.format
    suffix = Path(settings.output).suffix.lstrip(".").lower() if settings.output else ""
    if suffix in OTHER_FORMATS:
        raise UsageError(
            f"-o {settings.output}: there is no .{suffix} output, only jsonl, json and csv; "
            "add -f FORMAT to write one of them under this name"
        )
    return suffix if suffix in FORMATS else "jsonl"


def _writer(
    settings: _Settings, append: bool, stdout: IO[str], fields: list[str] | None = None
) -> Any:
    output, fmt = settings.output, _format(settings)
    if output is None:
        if settings.append:
            raise UsageError("--append needs -o FILE, the file to add to")
        if fmt == "csv":
            return _CsvStream(stdout, fields=fields)
        indent, color = _style(settings, stdout)
        return _Stream(stdout, array=fmt == "json", close=False, indent=indent, color=color)
    if fmt == "csv":
        try:
            return _CsvFile(output, append=append, fields=fields)
        except ConfigurationError as exc:
            advice = "give the encoding that it is in as encoding="
            raise UsageError(str(exc).replace(advice, "give -o another file")) from exc
    if fmt == "json" and append:
        raise UsageError("a JSON array cannot be added to; use jsonl or csv")
    styled = "always" in (settings.pretty, settings.color) or _names_a_terminal(output)
    if fmt == "jsonl" and not styled:
        return JsonlWriter(output, append=append)
    stream = LateFile(Path(output), append=append, encoding="utf-8")
    indent, color = _style(settings, stream)
    return _Stream(stream, array=fmt == "json", close=True, indent=indent, color=color)


@contextlib.contextmanager
def _naming(path: str | Path | None, doing: str = "write") -> Generator[None, None, None]:
    """Turn an error of the system about ``path``, or standard output if ``None``, into one line.

    Only what uses the output or the checkpoint is run in here, so that an
    ``OSError`` from the code of a platform keeps its traceback.
    """
    try:
        yield
    except BrokenPipeError:
        raise
    except OSError as exc:
        if path is None and sys.platform == "win32" and exc.errno == errno.EINVAL:
            # What Windows says when nobody reads the pipe any more.
            raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE)) from exc
        name = "standard output" if path is None else str(path) or "''"
        # The rows of a CSV wait in the temporary directory, which can be full as well.
        if exc.filename is not None and exc.filename == tempfile.tempdir:
            name = exc.filename
        raise UsageError(f"cannot {doing} {name}: {exc.strerror or exc}") from exc


# -- running ------------------------------------------------------------------------


def _read_settings(cls: type[Client], words: _Words) -> dict[str, Any]:
    """Read the settings after the platform name, as arguments for the client class."""
    settings = _by_option(_settings_of(cls))
    known = _option_names(settings.values())
    arguments: dict[str, Any] = {}
    while words:
        word = words.peek() or ""
        if word in ("-h", "--help"):
            raise _Help(cls)
        if not word.startswith("-"):
            break
        option, separator, inline = word.lstrip("-").partition("=")
        negated = option.startswith("no-") and option[3:] in settings
        parameter = (
            settings.get(option[3:] if negated else option) if word.startswith("--") else None
        )
        if parameter is None or (negated and not parameter.is_flag):
            if words.take_global(known):
                continue
            given = word.partition("=")[0]
            hint = _option_hint(given, known, cls, cls, words.remaining())
            raise UsageError(f"{cls.name} has no setting {given}{hint}")
        words.take()
        if negated:
            if separator:
                raise UsageError(f"--{option} takes no value")
            arguments[parameter.name] = False
        elif separator:
            arguments[parameter.name] = words.convert(parameter, inline)
        elif parameter.is_flag and (words.peek() or "").lower() not in _TRUE + _FALSE:
            arguments[parameter.name] = True
        else:
            if words.peek() in ("-h", "--help"):
                raise _Help(cls)
            arguments[parameter.name] = words.value_of(parameter, word, known)
    if not words:
        raise _Help(cls)
    return arguments


def _endpoint_words(
    words: _Words, cls: type[Client], command: str
) -> tuple[str | None, dict[str, Any]]:
    """What follows fetch, paginate, call or operations: its target, if any, and the parameters."""
    target: str | None = None
    params: dict[str, Any] = {}
    while words:
        if words.take_global({"--limit"}):
            continue
        word = words.take()
        if word in ("-h", "--help"):
            raise _Help((cls, command))
        if word == "--":
            # The word after -- is a value, even if it starts with a dash.
            if not words:
                raise UsageError("-- needs a value after it")
            word = words.take()
        elif word.startswith("-") and len(word) > 1 and not _looks_negative(word):
            option, separator, inline = word.partition("=")
            if option != "--limit" or command == "operations":
                raise _no_endpoint_option(command, word, words.peek(), cls)
            if command == "fetch":
                raise UsageError("fetch makes one request, so it has no --limit")
            if words.settings.limit is not None:
                raise UsageError("--limit takes one value")
            if not separator and words.peek() in ("-h", "--help"):
                continue
            text = inline if separator else words.value(option, {"--limit"})
            try:
                words.settings.limit = int(text)
            except ValueError:
                raise UsageError(f"--limit needs a number, not {text!r}") from None
            if words.settings.limit < 0:
                raise _negative("--limit", text)
            continue
        if target is None:
            target = word
        elif command == "operations":
            raise UsageError(f"operations has no place for {_shown(word)!r}; it takes one SEARCH")
        else:
            _collect(params, *_pair(word))
    return target, params


def _no_endpoint_option(
    command: str, word: str, following: str | None, cls: type[Client]
) -> UsageError:
    """The error for a word that looks like an option that an endpoint command does not have."""
    option, separator, value = word.partition("=")
    limit = {"--limit"} if command in ("paginate", "call") else ()
    meant = _option_hint(option, limit, cls, None, ())
    # The API can have a parameter with the name of a setting.
    if meant and (command == "operations" or "did you mean" in meant):
        return UsageError(f"{command} has no option {option}{meant}")
    if command == "operations":
        hint = "put -- before a SEARCH that starts with -"
    elif option.startswith("--"):
        if not separator:
            plain = following and not following.startswith("-") and "=" not in following
            value = following if following and plain else "VALUE"
        if _near(option.lstrip("-").replace("-", "_"), CREDENTIAL_NAMES):
            value = "VALUE"
        hint = f"write {shlex.quote(_shown(f'{option}={value}').lstrip('-'))} for an API parameter"
    else:
        hint = "write name=value for an API parameter; put -- before a path that starts with -"
    return UsageError(f"{command} has no option {option}{meant}; {hint}")


def _build(
    client: Client,
    words: _Words,
    stdout: IO[str],
    *,
    dry: bool = False,
    stderr: IO[str] | None = None,
) -> Query[Any] | Callable[[], None]:
    """Turn the rest of the command line into a query, or into something to run instead.

    With ``dry``, for help, ``client`` is a blank one and nothing is called:
    the line is read up to its ``--help``, and help is shown for the last
    step if it has none.
    """
    first = words.peek()
    if first in ("fetch", "paginate", "call", "operations"):
        words.take()
        target, params = _endpoint_words(words, type(client), first)
        if dry:
            raise _Help((type(client), first))
        _refuse_unused(first, words.settings)
        if first == "operations":

            def in_a_row(text: str) -> str:
                """Text of the API's description, which can come from the network, on one line."""
                line = " ".join(text.split())
                return _escaped(line) if _is_terminal(stdout) else line

            def list_operations() -> None:
                found = client.operations(target or "")
                rows = [
                    (in_a_row(op.id), f"{op.method} {in_a_row(op.path)}  {in_a_row(op.summary)}")
                    for op in found
                ]
                stdout.write("\n".join(_table(rows, indent="")) + "\n")

            return list_operations
        if target is None:
            raise UsageError(f"{first} needs {'an operation id' if first == 'call' else 'a path'}")
        if first == "fetch":
            settings = words.settings

            def fetch() -> None:
                stream: IO[str] | LateFile = stdout
                with _naming(settings.output):
                    if settings.output is not None:
                        stream = LateFile(Path(settings.output), append=False, encoding="utf-8")
                indent, color = _style(settings, stream)
                shown = _Stream(
                    stream, array=False, close=stream is not stdout, indent=indent, color=color
                )
                try:
                    result = client.fetch(target, params=params)
                except BaseException:
                    shown._leave()
                    raise
                with _naming(settings.output):
                    try:
                        shown.write(result)
                    finally:
                        shown.close()

            return fetch
        if first == "paginate":
            return client.paginate(target, params=params)
        # call() has limit and params arguments of its own, so the API's
        # parameters go through the mapping.
        return client.call(target, params=params)

    current: Any = client
    while words:
        if words.take_global():
            continue
        word = words.take()
        steps = _steps(current)
        if word in ("-h", "--help"):
            raise _Help(current)
        method = steps.get(_command(word))
        if method is None:
            kind = "a starting point" if current is client else "a step that can follow"
            meant = _did_you_mean(word, [*steps, *(_ENDPOINT_HELP if current is client else ())])
            raise UsageError(
                f"{_shown(word)!r} is not {kind}; choose from: {', '.join(steps) or 'nothing'}{meant}"
            )
        current = _call_step(
            _command(word), method, words, dry=dry, cls=type(client), stderr=stderr
        )
        if not isinstance(current, Query):
            raise UsageError(f"{word} does not return a query")
    if dry:
        raise _Help(current)
    return current


def _prescan(command: Sequence[str]) -> tuple[_Settings, bool]:
    """The run-wide options given anywhere on the command line, and whether help was asked for.

    Some are needed before the line is read in order: the client is built
    from ``--env-file`` before any step, starting points build their first
    request with ``--page-size`` as soon as they are called, and help needs
    no client at all. Mistakes are left for the full reading of the line,
    which reports them in order.
    """
    words = _Words(command)
    wants_help = False
    while words:
        try:
            taken = words.take_global()
        except UsageError:
            taken = True
        if taken:
            continue
        word = words.take()
        if word in ("--", "-P", "--param") and words:
            words.take()
        elif word in ("-h", "--help"):
            wants_help = True
    return words.settings, wants_help


def _query_words(command: Sequence[str]) -> list[str]:
    """The words of a command that say what to collect, without the run-wide options.

    They only show somebody which command a checkpoint is of. What tells
    commands apart is the query that the words make.
    """
    takes_value = {name: value is not None for names, value, _ in OPTIONS for name in names}
    if command and command[0] in ("paginate", "call"):
        # Their --limit is another name for --total.
        takes_value["--limit"] = True
    words: list[str] = []
    rest = iter(command)
    for word in rest:
        name, separator, _ = word.partition("=")
        if re.fullmatch(r"-v{2,}", word):
            continue
        if word == "--":
            # What follows -- is a value, whatever it looks like.
            words.append(word)
            value = next(rest, None)
            if value is not None:
                words.append(value)
            continue
        if name in takes_value and name not in ("-h", "--help"):
            if takes_value[name] and not separator:
                next(rest, None)
            continue
        words.append(word)
    return words


#: The version of the checkpoint file's format. Files of another version are refused.
_CHECKPOINT_VERSION = 3


def _about(query: Query[Any], words: Sequence[str], source: str) -> dict[str, Any]:
    """What a checkpoint file says of the command that it belongs to.

    The words and the source are for messages. They hold no credentials and
    no settings after the platform name.
    """
    return {
        "version": _CHECKPOINT_VERSION,
        "command": list(words),
        "source": hide_url(source),
        "query": _fingerprint(query),
        "hidden": _traces(query),
    }


def _load_checkpoint(path: Path, about: Mapping[str, Any]) -> dict[str, Any] | None:
    """What an earlier run of the command that ``about`` describes saved in ``path``, if anything."""
    try:
        with _naming(path, "read"):
            if not path.is_file():
                return None
            saved = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        saved = None
    if not isinstance(saved, dict) or "checkpoint" not in saved:
        raise UsageError(
            f"{path} is not a checkpoint; use another --checkpoint file, or delete this one"
        )
    if "command" not in saved and isinstance(saved.get("query"), str):
        raise UsageError(
            f"{path} holds the checkpoint of a query in Python code, which only resumable() can "
            "continue; use another --checkpoint file"
        )
    if saved.get("version") != _CHECKPOINT_VERSION:
        raise UsageError(
            f"{path} was written by another version of socialreaper, and this one cannot "
            "continue it; delete it to start again, or use another --checkpoint file"
        )
    if saved["query"] != about["query"]:
        other = f"another command ({_program()} {shlex.join(saved['command'])})"
        if saved["command"] == about["command"] and saved["source"] != about["source"]:
            other = f"this command against {saved['source']}, not {about['source']}"
        raise UsageError(
            f"{path} holds the checkpoint of {other}; delete it to start this one, or use "
            "another --checkpoint file"
        )
    return saved


class _Reached(NamedTuple):
    """A place that a run has got to, and what the runs up to there have left out."""

    checkpoint: State | None
    left_out: _LeftOut


def _save_checkpoint(
    path: Path,
    about: Mapping[str, Any],
    reached: _Reached,
    count: int,
    ended: Ended | None = None,
    finished: Sequence[int | None] | None = None,
) -> None:
    """Save a checkpoint in ``path``.

    :param ended: Why the run stopped, or ``None`` while it goes on.
    :param finished: The limits of the steps, if nothing but them stopped the
        run. The same limits then have nothing more to give.
    """
    data = {
        **about,
        "items": count,
        "ended": ended,
        **reached.left_out.saved(),
        "finished": finished,
        "checkpoint": reached.checkpoint,
    }
    with _naming(path), replacing(path, encoding="utf-8") as file:
        file.write(json.dumps(data))


class _Pending:
    """Items the query has delivered that are not in the output yet.

    With ``hold``, they are written when the query is about to send a
    request or wait, and the checkpoint is saved right after, so that the
    output holds no item that the checkpoint does not cover unless the run
    is killed while it writes them. Without it, each item is written at once.
    """

    def __init__(self, writer: Any, start: _Reached, *, hold: bool, output: str | None) -> None:
        self.writer = writer
        self._output = output
        #: Where to continue after the last item written, or further on if no item came since.
        self.written = start
        self._hold = hold
        self._items: deque[tuple[Any, _Reached]] = deque()
        self._broken = False
        #: How many items the query has delivered.
        self.count = 0

    def add(self, item: Any, after: _Reached) -> None:
        self.count += 1
        self._items.append((item, after))
        if not self._hold:
            self.flush()

    def catch_up(self, reached: _Reached) -> bool:
        """Write the items held and go on to ``reached``. Says whether that is further.

        For when the query is about to send a request: it has then given
        every item from before the place it has got to.
        """
        before = self.written
        self.flush()
        if not self._broken:
            self.written = reached
        return self.written.checkpoint is not before.checkpoint

    def flush(self) -> None:
        """Write the items held."""
        while self._items and not self._broken:
            item, after = self._items.popleft()
            try:
                with _naming(self._output):
                    self.writer.write(item)
            except BaseException:
                # The item may be half written: write nothing after it.
                self._broken = True
                raise
            self.written = after


def _selection(text: str) -> dict[str, str]:
    """The paths that ``--select`` names, by the name each value gets."""
    chosen: dict[str, str] = {}
    for part in text.split(","):
        name, separator, path = (piece.strip() for piece in part.partition("="))
        if not separator:
            path = name
        if not name or not path:
            raise UsageError(
                f"--select takes paths separated by commas, each one PATH or NAME=PATH, "
                f"not {text!r}"
            )
        if "" in path.split("."):
            raise UsageError(f"--select has a path with an empty key: {path!r}")
        if name in chosen:
            raise UsageError(f"--select gives two values the name {name!r}")
        chosen[name] = path
    return chosen


class _Looked:
    """Looks for the paths that ``--select`` names in each item, before it is cut down to them.

    The values it is cut down to do not say whether the item had a path: one
    that it lacks gives ``None``, as a null from the API does.
    """

    def __init__(self, paths: Iterable[str]) -> None:
        self._unseen = list(dict.fromkeys(paths))
        self._last: Any = None

    def look(self, item: Any) -> Any:
        """Look at an item, which goes on as it is."""
        self._unseen = [path for path in self._unseen if get(item, path, self) is self]
        self._last = item
        return item

    def notices(self, *, resumed: bool) -> list[str]:
        """What to say of the paths that no item had, with the keys that the last one did have.

        :param resumed: Whether earlier runs wrote items too, which may have had them.
        """
        if self._last is None:
            return []
        missing: dict[tuple[str, ...], list[str]] = {}
        for path in self._unseen:
            keys = tuple(path.split("."))
            # The part of the path that the item does have.
            while keys and not isinstance(get(self._last, keys), Mapping):
                keys = keys[:-1]
            missing.setdefault(keys, []).append(path)
        written = "written in this run" if resumed else "written"
        notices = []
        for keys, paths in missing.items():
            check = "check the path" if len(paths) == 1 else "check the paths"
            *others, final = paths
            named = f"{', '.join(others)} or {final}" if others else final
            notice = f"no item {written} had anything at {named}; {check}"
            there = get(self._last, keys)
            if isinstance(there, Mapping) and there:
                where = f"In {'.'.join(keys)}, the" if keys else "The"
                notice += f". {where} last one had: {', '.join(map(str, there))}"
            notices.append(notice)
        return notices


def _next_time(settings: _Settings, *, skip: bool) -> str:
    """The options that would have helped a run that failed part way, as a line, or nothing.

    :param skip: Whether it failed at an error that ``--skip-errors`` skips.
    """
    # A JSON array in a file cannot be added to.
    continues = not settings.checkpoint and not (settings.output and _format(settings) == "json")
    options = ["--skip-errors to go past an item like this one"] if skip else []
    options += ["--checkpoint FILE to continue where a run stopped"] if continues else []
    return f"next time, give {', or '.join(options)}\n" if options else ""


def _same_file(one: Path, other: Path) -> bool:
    """Whether two paths name the same file, following links, whether it exists yet or not."""
    if os.path.exists(one) and os.path.exists(other):
        return os.path.samefile(one, other)
    return os.path.realpath(one) == os.path.realpath(other)


def _total(settings: _Settings) -> tuple[int | None, str]:
    """The most items the run may collect, and the option that says so."""
    limit, total = settings.limit, settings.total
    if limit is not None and (total is None or limit < total):
        return limit, "--limit"
    return total, "--total"


def _reaches(checkpoint: State | None, total: int | None) -> bool:
    """Whether the checkpoint of a whole run counts as many items as ``--total`` allows."""
    count = checkpoint.get("count") if isinstance(checkpoint, dict) else None
    return total is not None and isinstance(count, int) and count >= total


def _run(
    query: Query[Any],
    settings: _Settings,
    words: Sequence[str],
    stdout: IO[str],
    stderr: IO[str],
    client: Client,
    signals: _Signals,
    log_handler: logging.StreamHandler[Any] | None = None,
) -> int:
    """Collect ``query`` into the output, saving a checkpoint if asked to.

    :param words: The words of the command that say what to collect, for a
        checkpoint to show.
    """

    def tell(line: str) -> None:
        """Say something that asks for nothing to be done."""
        if not settings.quiet:
            stderr.write(f"{line}\n")

    about = _about(query, words, client._source())
    limits = [limit for _, limit in query._limits]
    if settings.with_parent:
        try:
            query = query.with_parent(settings.with_parent)
        except ConfigurationError as exc:
            raise UsageError(str(exc).replace("with_parent()", "--with-parent")) from exc
    skipped = 0

    def skip(error: ApiError) -> bool:
        nonlocal skipped
        # What skip_errors() skips by itself.
        chosen = isinstance(error, (NotFoundError, ForbiddenError))
        skipped += chosen
        return chosen

    below_an_item = False

    def note(error: ApiError) -> bool:
        nonlocal below_an_item
        below_an_item = isinstance(error, (NotFoundError, ForbiddenError))
        return False

    query = query.skip_errors(skip if settings.skip_errors else note)
    if settings.common:
        try:
            query = query.common()
        except ConfigurationError as exc:
            raise UsageError(re.sub(r"(\w+)\(\)", _on_the_line, str(exc))) from exc
    columns: list[str] | None = None
    looked: _Looked | None = None
    if settings.select:
        chosen: dict[str, str | tuple[str, ...]] = dict(_selection(settings.select))
        looked = _Looked(_selection(settings.select).values())
        # --with-parent asked for the key, wherever it is on the line.
        if settings.with_parent:
            chosen.setdefault(settings.with_parent, (settings.with_parent,))
        query = query.map(looked.look).select(**chosen)
        # One column for each value, a list or an object included, in the order given.
        columns = list(chosen)
    # A limit node with or without --total, so that a checkpoint has the same
    # shape either way and --total can change between runs.
    total, total_option = _total(settings)
    query = query._copy(Limited(query._node, total))
    checkpoint_path = Path(settings.checkpoint) if settings.checkpoint else None
    if checkpoint_path and settings.output and _format(settings) == "json":
        raise UsageError("--checkpoint needs jsonl or csv output: a JSON array cannot be added to")
    if checkpoint_path and settings.output and _same_file(Path(settings.output), checkpoint_path):
        raise UsageError("-o and --checkpoint name the same file")
    show_progress = _wants_progress(settings, stdout, stderr)
    saved = _load_checkpoint(checkpoint_path, about) if checkpoint_path else None
    resumed = saved["checkpoint"] if saved else None
    before = int(saved.get("items") or 0) if saved else 0
    earlier = _LeftOut.read(saved) if saved and resumed is not None else _LeftOut()
    if checkpoint_path and saved:
        changed = _changed(saved.get("hidden"), about["hidden"])
        if changed:
            stderr.write(f"{_changed_notice(checkpoint_path, changed)}\n")
    if checkpoint_path and saved and resumed is not None:
        raised = query._raised(resumed)
        if raised is not None:
            step, lower, higher = raised
            raise UsageError(
                f"the --limit of {_command(step)} was {lower} in an earlier run and is {higher} "
                "now. That run has gone past lists that the lower limit cut short, and the rest "
                f"of their items would stay missing. Go on with --limit {lower}, or delete "
                f"{checkpoint_path} to start again."
            )
        if _is_done(resumed) or saved.get("finished") == limits:
            tell(
                f"{checkpoint_path} records a finished run of this command; "
                "delete it to run the command again"
            )
            return 0
        if _reaches(resumed, total):
            tell(
                f"{checkpoint_path} records {_plural(resumed['count'], 'item', 'items')}, which "
                f"reaches {total_option} {total:,}; give a higher {total_option} to collect more"
            )
            return 0
        query = query.resume(resumed)
        tell(f"continuing from {checkpoint_path}")
    if checkpoint_path:
        with _naming(checkpoint_path):
            check_writable(checkpoint_path)
    # Runs that gave no items left the output as it was, so there is nothing
    # of theirs in it to add to, wherever the checkpoint continues from.
    with _naming(settings.output):
        writer = _writer(settings, settings.append or before > 0, stdout, columns)
    # CsvWriter has its own rule for nested values, which keeps a list in one cell.
    flat = settings.flatten and not isinstance(writer, CsvWriter)
    iterator = iter(query)
    iterator._left_out = iterator._noted = earlier

    def reached() -> _Reached:
        return _Reached(iterator.checkpoint, iterator._left_out)

    start = reached()
    # CSV rows reach the file only when the writer closes, so saving a checkpoint
    # before then could get ahead of the file.
    save_as_we_go = checkpoint_path is not None and not isinstance(writer, CsvWriter)
    pending = _Pending(writer, start, hold=save_as_we_go, output=settings.output)

    def write_out() -> None:
        if pending.catch_up(reached()) and checkpoint_path is not None and save_as_we_go:
            _save_checkpoint(checkpoint_path, about, pending.written, before + writer.count)

    if checkpoint_path is not None:
        iterator._before_io = write_out
    label = client.title or client.name
    if settings.output:
        label += f" \u2192 {settings.output}"
    display = (
        _ProgressLine(stderr, client, label, total, before, log_handler) if show_progress else None
    )
    if display is None and not settings.verbose and not settings.quiet:
        _announce_waits(client, stderr)
    status = 0
    message = ""
    stopped: BaseException | None = None
    finished = False
    all_skipped = False
    kept = False
    try:
        try:
            for item in iterator:
                pending.add(
                    flatten(item) if flat and isinstance(item, Mapping) else item, reached()
                )
                if display is not None:
                    display.advance()
            all_skipped = skipped > 0 and not before and not pending.count
            finished = not all_skipped
            status = FAILED if all_skipped else 0
        finally:
            signals.hold()
    except ApiError as exc:
        message = f"error: {exc}\n"
        if pending.count:
            message += _next_time(settings, skip=below_an_item)
        status = _status(exc)
    except KeyboardInterrupt:
        message = "interrupted\n"
        status = INTERRUPTED
    except BaseException as exc:
        # Raised again below, once the output is closed and the checkpoint saved.
        stopped = exc
        status = FAILED
    finally:
        if display is not None:
            display.stop(finished=status == 0)
    try:
        try:
            pending.flush()
        finally:
            if isinstance(writer, CsvWriter) and writer.count >= MANY_ROWS:
                where = settings.output or "standard output"
                tell(f"writing {writer.count:,} rows to {where}")
            with _naming(settings.output):
                if finished or writer.count:
                    writer.close()
                else:
                    kept = writer._leave()
    except BrokenPipeError as exc:
        if isinstance(writer, CsvWriter):
            # The rows come all at once, and nothing says how many were read.
            raise
        stopped = stopped or exc
    except BaseException:
        # The output is not all there, so the checkpoint is not saved.
        stderr.write(message)
        raise
    written = pending.written
    ended = finished and stopped is None
    why = iterator.ended
    if ended:
        written = reached()
    if all_skipped:
        # The next run tries what this one skipped again, as after any failure.
        written, why = start, "error"
    if why is None or isinstance(stopped, BrokenPipeError):
        # Something other than the query stopped the run.
        why = "stopped"
    if checkpoint_path:
        by_steps = limits if ended and not _reaches(written.checkpoint, total) else None
        count = before + writer.count
        _save_checkpoint(checkpoint_path, about, written, count, why, by_steps)
    untouched = ""
    if kept and settings.output and not before:
        state = "is as it was" if Path(settings.output).exists() else "was not created"
        untouched = f"no items to write, so {settings.output} {state}"
    if stopped is not None:
        if checkpoint_path and not isinstance(stopped, BrokenPipeError):
            stderr.write(f"checkpoint saved to {checkpoint_path}\n")
        stderr.write(f"{untouched}\n" if untouched else "")
        raise stopped
    stderr.write(message)
    if checkpoint_path and all_skipped:
        stderr.write(f"{checkpoint_path} is no further; run the same command to try again\n")
    elif checkpoint_path and status:
        stderr.write(f"checkpoint saved to {checkpoint_path}; run the same command to continue\n")
    for notice in looked.notices(resumed=before > 0) if looked else ():
        stderr.write(f"{notice}\n")
    last = untouched
    if not last:
        more = "more " if before else ""
        last = f"wrote {_plural(writer.count, f'{more}item', f'{more}items')}"
        if settings.output:
            last += f" to {settings.output}"
            last += f", {before + writer.count:,} in all" if before else ""
    # Some steps go past an error that is normal for them without --skip-errors.
    passed_over = iterator.skipped - earlier.skipped
    if iterator.skipped:
        more = "more " if earlier.skipped else ""
        words = (f"{more}item with an error", f"{more}items with errors")
        last += f"; skipped {_plural(passed_over, *words)}"
        last += f", {iterator.skipped:,} in all" if earlier.skipped else ""
    if why == "cap":
        last += f"; {client.title or client.name} may have more than it gives"
    elif why == "limit":
        by_total = _reaches(iterator.checkpoint, total)
        last += f"; there may be more past {f'{total_option} {total:,}' if by_total else '--limit'}"
    if passed_over or why == "cap" or (settings.output and status):
        stderr.write(f"{last}\n")
    elif settings.output:
        tell(last)
    return status


# -- progress -----------------------------------------------------------------------


def _rich_installed() -> bool:
    return importlib.util.find_spec("rich") is not None


def _wants_progress(settings: _Settings, stdout: IO[str], stderr: IO[str]) -> bool:
    """Whether to show a progress line: by default when it would not get in the way."""
    if settings.progress == "never" or (settings.quiet and settings.progress == "auto"):
        return False
    if settings.progress == "always":
        if not _rich_installed():
            raise UsageError("--progress needs the rich package: pip install 'socialreaper[cli]'")
        return True
    # CSV comes at the end, when the line is done with.
    elsewhere = settings.output is not None or _format(settings) == "csv"
    wanted = (
        _is_terminal(stderr)
        and (elsewhere or not _is_terminal(stdout))
        and os.environ.get("TERM") != "dumb"
    )
    if wanted and not _rich_installed():
        stderr.write(
            "no progress line, as it needs the rich package: pip install 'socialreaper[cli]', "
            "or give --progress never\n"
        )
        return False
    return wanted


def _announce_waits(client: Client, stderr: IO[str]) -> None:
    """Print a line before each wait for a rate limit that is long enough to look like a hang.

    Waits before retries need none, since the client logs a warning for each.
    """
    sleep = client._sleep

    def announced(seconds: float) -> None:
        # The usual space between two requests is no wait for a limit.
        long = seconds >= 5 and seconds > client._limiter.min_interval
        if long and client.stats.waiting == "rate limit":
            stderr.write(
                f"{client.name}: rate limit reached; waiting {_duration(seconds)} "
                "(Ctrl-C to stop, --max-wait to limit)\n"
            )
        sleep(seconds)

    client._sleep = announced


def _is_no_retry(record: logging.LogRecord) -> bool:
    """Whether a line of the log is about something other than a request that is sent again."""
    return "retrying in" not in str(record.msg)


def _duration(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


class _ProgressLine:
    """A live line on standard error: the items so far, how fast they come, and
    what the client is doing, such as waiting out a rate limit.

    It needs rich, from the ``cli`` extra.
    """

    def __init__(
        self,
        stderr: IO[str],
        client: Client,
        label: str,
        total: int | None,
        before: int,
        log_handler: logging.StreamHandler[Any] | None,
    ) -> None:
        from rich.console import Console
        from rich.progress import (
            BarColumn,
            MofNCompleteColumn,
            Progress,
            ProgressColumn,
            SpinnerColumn,
            TextColumn,
            TimeElapsedColumn,
            TimeRemainingColumn,
        )
        from rich.table import Column
        from rich.text import Text

        stats = client.stats

        class Mark(SpinnerColumn):
            def render(self, task: Any) -> Any:
                state = task.fields.get("state")
                if state == "done":
                    return Text("\u2713", style="green")
                if state == "stopped":
                    return Text("\u2717", style="red")
                return super().render(task)

        class Items(ProgressColumn):
            def render(self, task: Any) -> Any:
                text = Text()
                if task.total is None:
                    text.append(_plural(int(task.completed), "item", "items"))
                # The average over this run: items come a page at a time, so
                # the rate between two of them says little.
                elapsed = task.elapsed or 0.0
                if elapsed >= 1:
                    speed = (task.completed - task.fields["before"]) / elapsed
                    rate = f"{speed:,.0f}" if speed >= 10 else f"{speed:.1f}"
                    text.append(f"  {rate}/s" if text else f"{rate}/s", style="cyan")
                return text

        class Activity(ProgressColumn):
            def render(self, task: Any) -> Any:
                # A wait comes first: it is what matters while it lasts.
                text = Text()
                left = (stats.waiting_until or 0) - time.time()
                if stats.waiting and left >= 1:
                    reason = "for the rate limit" if stats.waiting == "rate limit" else "to retry"
                    text.append(f"waiting {_duration(left)} {reason}  ", style="yellow")
                text.append(_plural(stats.requests, "request", "requests"), style="dim")
                if stats.remaining is not None:
                    text.append(f", {stats.remaining:,} left", style="dim")
                if stats.retries:
                    text.append("  " + _plural(stats.retries, "retry", "retries"), style="dim")
                text.no_wrap, text.overflow = True, "ellipsis"
                return text

        def fixed() -> Column:
            return Column(no_wrap=True)

        columns: list[Any] = [
            Mark(table_column=fixed()),
            TextColumn("{task.description}", style="bold", markup=False, table_column=fixed()),
        ]
        if total is None:
            columns += [Items(table_column=fixed()), TimeElapsedColumn(table_column=fixed())]
        else:
            columns += [
                BarColumn(bar_width=20, table_column=fixed()),
                MofNCompleteColumn(table_column=fixed()),
                Items(table_column=fixed()),
                TimeRemainingColumn(elapsed_when_finished=True, table_column=fixed()),
            ]
        # When the line is too long for the terminal, the activity gives way.
        columns.append(Activity(table_column=Column(overflow="ellipsis")))
        if isinstance(stderr, _Messages):
            stderr = stderr.styled()
        self._console = Console(file=stderr)
        self._progress = Progress(*columns, console=self._console, refresh_per_second=8)
        self._task = self._progress.add_task(
            _escaped(label), total=total, completed=before, state="", before=before
        )
        self._handler = log_handler
        self._log_stream: Any = None
        if log_handler is not None:
            # Log lines go above the progress line instead of through it.
            self._log_stream = log_handler.setStream(_ConsoleLines(self._console))
        self._progress.start()

    def advance(self) -> None:
        self._progress.advance(self._task)

    def stop(self, *, finished: bool) -> None:
        self._progress.update(self._task, state="done" if finished else "stopped")
        self._progress.stop()
        if self._handler is not None and self._log_stream is not None:
            self._handler.setStream(self._log_stream)


class _ConsoleLines:
    """A stream for a log handler that prints through a rich console."""

    def __init__(self, console: Any) -> None:
        self._console = console

    def write(self, text: str) -> None:
        text = text.rstrip("\n")
        if _is_terminal(self._console.file):
            text = _escaped(text)
        if text:
            self._console.print(text, markup=False, emoji=False, highlight=False, soft_wrap=True)

    def flush(self) -> None:
        pass


def _discard(stream: IO[str]) -> None:
    """Send the rest of ``stream`` nowhere, after a write to it has failed.

    Python writes out what is left in standard output and standard error when
    it exits, which would fail again and change the exit status.
    """
    if stream in (sys.stdout, sys.stderr):
        try:
            nowhere = os.open(os.devnull, os.O_WRONLY)
            os.dup2(nowhere, stream.fileno())
            os.close(nowhere)
        except (OSError, ValueError):
            pass


class _Messages:
    """Standard error for a run that goes on when nobody can read it any more.

    Writing fails once the terminal is closed, or after what read a pipe has
    gone. That must not keep the output and the checkpoint from being saved.

    Messages repeat what an API sent, so on a terminal their control characters
    are escapes, as in :class:`_CsvText`.
    """

    def __init__(self, stream: IO[str], *, escape: bool = True) -> None:
        self._stream = stream
        self._escape = escape and _is_terminal(stream)

    def styled(self) -> IO[str]:
        """The same stream for a writer that has control characters of its own."""
        return cast("IO[str]", _Messages(self._stream, escape=False))

    def write(self, text: str) -> int:
        with contextlib.suppress(OSError):
            self._stream.write(_escaped(text) if self._escape else text)
        return len(text)

    def flush(self) -> None:
        with contextlib.suppress(OSError):
            self._stream.flush()

    def finish(self) -> None:
        """Drop what could not be written, so that Python does not try it again."""
        try:
            self._stream.flush()
        except OSError:
            _discard(self._stream)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _Signals:
    """Treats ``kill`` and a closed terminal like Ctrl-C, and ignores all while the output is finished.

    A second signal can follow the first at once, such as an impatient
    Ctrl-C, and must not stop what saves the output and the checkpoint.
    Leaving the ``with`` block puts the previous handlers back.
    """

    def __init__(self) -> None:
        self._held = False
        self._previous: dict[int, Any] = {}

    def __enter__(self) -> _Signals:
        # Only the main thread can set handlers. One that something else has
        # set stays, as does a signal ignored for a job in the background or
        # by nohup. Windows has no SIGHUP.
        if threading.current_thread() is threading.main_thread():
            numbers = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGHUP"):
                numbers.append(signal.SIGHUP)
            for number in numbers:
                handler = signal.getsignal(number)
                if handler in (signal.SIG_DFL, signal.default_int_handler):
                    self._previous[number] = signal.signal(number, self._stop)
        return self

    def __exit__(self, *exc: object) -> None:
        for number, handler in self._previous.items():
            signal.signal(number, handler)

    def hold(self) -> None:
        """Ignore signals from now on."""
        self._held = True

    def _stop(self, signum: int, frame: object) -> None:
        if not self._held:
            raise KeyboardInterrupt


def _loaded(variable: Sequence[str], options: Sequence[str]) -> dict[str, type[Client]]:
    """The platforms that :data:`PLATFORMS_VARIABLE` and ``--load`` add, by name.

    Each module the variable or the options name is a module, for every
    client class with a ``name`` that it defines or imports from outside
    socialreaper, or ``module:Class`` for one class. Modules that ``--load``
    names are imported as ``python -m`` would, from the current directory or
    the installed packages. The variable's come from the installed packages
    only: it is set once for every run, wherever that is, and a file in the
    current directory must not take the place of a module it names.
    """
    found: dict[str, type[Client]] = {}
    named = [(spec, PLATFORMS_VARIABLE) for spec in variable]
    named += [(spec, "--load") for spec in options]
    for spec, source in named:
        where = f"{source} {spec}"
        module_name, _, class_name = spec.partition(":")
        module = _import(module_name, where, here=source == "--load")
        if class_name:
            cls = getattr(module, class_name, None)
            if not (isinstance(cls, type) and issubclass(cls, Client) and cls.name):
                raise UsageError(
                    f"{where}: {module_name} has no client class {class_name!r} with a name"
                )
            classes = [cls]
        else:
            classes = [
                value
                for value in vars(module).values()
                if isinstance(value, type)
                and issubclass(value, Client)
                and value.name
                and not value.__module__.startswith(f"{__package__}.")
            ]
            if not classes and module_name.startswith(f"{__package__}."):
                raise UsageError(f"{where}: the built-in platforms need no --load")
            if not classes:
                raise UsageError(f"{where}: {module_name} has no client class with a name")
        for cls in classes:
            other = found.setdefault(_find_platform(cls.name, found) or cls.name, cls)
            if other is not cls:
                called = f"both called {cls.name!r}"
                if other.name != cls.name:
                    called = (
                        f"called {other.name!r} and {cls.name!r}, which differ only in case and "
                        "so are the same platform to the command"
                    )
                raise UsageError(
                    f"{source}: {other.__module__}.{other.__qualname__} and "
                    f"{cls.__module__}.{cls.__qualname__} are {called}"
                )
    return found


def _with_loaded(
    platforms: Mapping[str, type[Client]], options: Sequence[str]
) -> Mapping[str, type[Client]]:
    """``platforms`` with those that :data:`PLATFORMS_VARIABLE` and ``--load`` add."""
    variable = os.environ.get(PLATFORMS_VARIABLE, "").replace(",", " ").split()
    if not variable and not options:
        return platforms
    loaded = _loaded(variable, options)
    # One that is loaded takes the place of the one with its name, in any case.
    kept = {
        name: cls
        for name, cls in platforms.items()
        if name in loaded or not _find_platform(name, loaded)
    }
    return {**kept, **loaded}


def _find_platform(word: str, platforms: Mapping[str, type[Client]]) -> str | None:
    """The name in ``platforms`` that ``word`` is, as written there or else in another case."""
    if word in platforms:
        return word
    return next((name for name in platforms if name.lower() == word.lower()), None)


def _import(name: str, where: str, *, here: bool) -> Any:
    """Import a module, also from the current directory if ``here``."""
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        raise UsageError(f"{where}: {name!r} is not a module name; give one such as mytool.forum")
    directory = os.getcwd()
    added = here and directory not in sys.path
    if added:
        sys.path.insert(0, directory)
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise UsageError(f"{where}: cannot import {name}: {exc}") from exc
    finally:
        if added:
            sys.path.remove(directory)


def main(
    argv: Sequence[str] | None = None,
    *,
    platforms: Mapping[str, type[Client]] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    """Run the command line and return its exit status.

    :param argv: The arguments, without the program name. Defaults to ``sys.argv``.
    :param platforms: Use these client classes instead of the installed platforms.
        ``--load`` and :data:`PLATFORMS_VARIABLE` add to them.
    :param stdout: Where results and help go. Defaults to ``sys.stdout``.
    :param stderr: Where messages go. Defaults to ``sys.stderr``.
    """
    out = stdout or sys.stdout
    messages = _Messages(stderr or sys.stderr)
    err = cast("IO[str]", messages)
    command = list(sys.argv[1:] if argv is None else argv)
    if command[:1] == [COMPLETE_LINE]:
        return _complete(command[1:], platforms, out)
    try:
        with _Signals() as signals:
            status = _main(command, platforms, out, err, signals)
            try:
                with _naming(None):
                    out.flush()
            except UsageError as exc:
                _discard(out)
                # Unless this is the error that has ended the run already.
                if status != WRONG_COMMAND:
                    err.write(f"socialreaper: {exc}\n")
                status = WRONG_COMMAND
    except BrokenPipeError:
        # Whatever read the output stopped early, as with ``| head``.
        _discard(out)
        return PIPE_CLOSED
    finally:
        messages.finish()
    return status


# -- completion ----------------------------------------------------------------------


#: The first word of a line that asks what a word can be completed to. It is for
#: the scripts below. No platform can have its name, which has a dash in it.
COMPLETE_LINE = "complete-line"

#: A line of the answer to them that stands for the names of files. Any other is
#: a candidate, with what it does after it where the shell shows that.
_FILES = "\tfiles"

_COMPLETION_SCRIPTS = {
    "bash": r"""# Completion for the socialreaper command in bash.

_socialreaper() {
    local program=$1 line IFS=$'\n'
    [[ $program == "~/"* ]] && program=$HOME/${program:2}
    type -P -- "$program" >/dev/null || program=socialreaper
    COMPREPLY=()
    while IFS= read -r line; do
        case $line in
            "") ;;
            $'\t'*) compopt -o default 2>/dev/null ;;
            *) COMPREPLY+=("$line") ;;
        esac
    done <<<"$("$program" complete-line bash "${COMP_LINE:0:COMP_POINT}" "$2" </dev/null 2>/dev/null)"
}

if type compopt >/dev/null 2>&1; then
    complete -F _socialreaper socialreaper
else
    # Bash 3.2, as on macOS, can only be told once to complete names of files where
    # there is nothing else.
    complete -o default -F _socialreaper socialreaper
fi
""",
    "zsh": r"""#compdef socialreaper
# Completion for the socialreaper command in zsh.

_socialreaper() {
    local program=${~words[1]}
    local -a answer
    whence -p -- $program >/dev/null || program=socialreaper
    answer=("${(@f)$($program complete-line zsh "${(@)words[2,CURRENT-1]}" "$PREFIX" </dev/null 2>/dev/null)}")
    if [[ $answer[1] == $'\t'* ]]; then
        [[ $PREFIX == -*=* ]] && compset -P '*='
        _files
    elif [[ -n $answer[1] ]]; then
        _describe -t arguments argument answer
    else
        return 1
    fi
}

if [[ $zsh_eval_context[-1] == loadautofunc ]]; then
    _socialreaper "$@"
else
    compdef _socialreaper socialreaper
fi
""",
    "fish": r"""# Completion for the socialreaper command in fish.

function __socialreaper_complete
    set -l words (commandline --current-process --cut-at-cursor --tokens-expanded 2>/dev/null
        or commandline --current-process --cut-at-cursor --tokenize)
    set -l word (commandline --current-token --cut-at-cursor)
    command -q -- $words[1]; or set words[1] socialreaper
    set -l answer ($words[1] complete-line fish $words[2..] "$word" </dev/null 2>/dev/null)
    if string match -q \t'*' -- $answer[1]
        set -l option (string match -r -- '^-[^=]*=' $word)
        __fish_complete_path (string replace -- "$option" '' $word) | string replace -r -- '^' "$option"
    else if set -q answer[1]
        printf '%s\n' $answer
    end
end

complete -c socialreaper -f -a '(__socialreaper_complete)'
""",
}


@dataclass(eq=False)
class _Here(Exception):
    """The line has been read up to the word to complete, and this is what it can be.

    Each candidate comes with what it does.
    """

    words: list[tuple[str, str]] = field(default_factory=list)
    options: list[tuple[str, str]] = field(default_factory=list)
    #: The run-wide options that have a use here, by their long names, or ``None`` for all.
    run_wide: Collection[str] | None = None
    #: Whether something has to come here that only the person who types can know.
    is_open: bool = False
    #: Whether this is the value of an option.
    is_value: bool = False
    #: Whether it is the name of a file.
    is_file: bool = False


class _Unfinished(_Words):
    """The words before the one to complete.

    What is wrong with them, such as a variable where a number should be, is
    left for the run to report.
    """

    def take_global(self, options: Collection[str] = ()) -> bool:
        try:
            return super().take_global(options)
        except UsageError:
            return True

    def value(self, option: str, options: Collection[str] | None = None) -> str:
        if self:
            return super().value(option, options)
        _, placeholder = self._names.get(option, ((), None))
        listed = {"FORMAT": FORMATS, "WHEN": WHEN}.get(placeholder or "", ())
        words = [(value, "") for value in listed]
        raise _Here(words, is_value=True, is_file=placeholder == "FILE")

    def value_of(
        self, parameter: _Parameter, option: str, options: Collection[str], *, extra: bool = False
    ) -> Any:
        if not self:
            raise _Here([(choice, "") for choice in parameter.choices], is_value=True)
        return super().value_of(parameter, option, options, extra=extra)

    def convert(self, parameter: _Parameter, text: str, *, extra: bool = False) -> Any:
        try:
            return super().convert(parameter, text, extra=extra)
        except UsageError:
            return text

    def run_wide(self, useful: Collection[str] | None) -> list[tuple[str, str]]:
        """The run-wide options that can still be given, out of the ``useful`` ones."""
        found = []
        for names, _, text in OPTIONS:
            setting = names[-1].lstrip("-").replace("-", "_")
            given = setting in self._given or getattr(self.settings, setting, None) is True
            if not given and (useful is None or names[-1] in useful):
                found += [(name, _brief(text)) for name in names]
        return found


def _brief(text: str) -> str:
    """The first sentence of a description, for a list where each has one line."""
    return textwrap.shorten(re.split(r"(?<=\.)\s", text, maxsplit=1)[0], 100, placeholder=" ...")


def _option_candidates(
    parameters: Iterable[_Parameter], docs: Mapping[str, str]
) -> list[tuple[str, str]]:
    """The options that give these parameters."""
    found = []
    for option, parameter in _by_option(parameters).items():
        text = _brief(_described(parameter, docs))
        found.append((f"--{option}", text))
        if parameter.is_flag and parameter.default is not False:
            found.append((f"--no-{option}", text))
    return found


def _after_step(
    method: Callable[..., Any],
    positional: Sequence[_Parameter],
    filled: int,
    given: Collection[str],
) -> _Here:
    """What can come after the words of a step that have been read. See :func:`_lacks_a_word`."""
    # A step right after one that searches could be the words to search for, so it is refused.
    is_open = _lacks_a_word(positional, filled, given) or (
        _takes_search_words(positional) and not filled and not given
    )
    words: list[tuple[str, str]] = []
    if filled < len(positional) or (positional and positional[-1].takes_rest):
        place = positional[min(filled, len(positional) - 1)]
        if place.name not in given:
            words += [(choice, "") for choice in place.choices]
    cls = _query_class(method)
    if cls is not None and not is_open:
        words += _summaries(cls)
    parameters = _parameters(method)
    by_word = {p.name for p in positional[:filled]}
    left = [
        p for p in parameters if p.name not in by_word and not (p.name in given and p.takes_one)
    ]
    options = _option_candidates(left, _param_docs(method))
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters):
        options += [(name, "Any other API parameter, as name=value.") for name in ("-P", "--param")]
    return _Here(words, options, is_open=is_open)


def _after_platform(cls: type[Client]) -> _Here:
    """What can come after a platform and its settings."""
    commands = [
        (name, _brief(text))
        for name, (_, text) in _ENDPOINT_HELP.items()
        if cls.openapi_url or name in ("fetch", "paginate")
    ]
    options = _option_candidates(_settings_of(cls), _param_docs(cls))
    return _Here([*_summaries(cls), *commands], options)


def _read_up_to(words: _Unfinished, platforms: Mapping[str, type[Client]] | None) -> _Here:
    """Read the words before the one to complete as a run would, and say what can come next."""
    load = _prescan(words.remaining())[0].load
    known: Mapping[str, type[Client]] = platforms or {}
    with contextlib.suppress(Exception, SystemExit):
        # A module that cannot be loaded leaves the other platforms.
        known = _with_loaded(known, load)
    words.skip_globals()
    while words.peek() == "help" and not _find_platform("help", known):
        words.take()
        words.skip_globals()
    if not words:
        found = {
            "platforms": "Print the list of platforms.",
            "completion": "Print a script that completes these commands in a shell.",
            "help": "Show help, as --help does.",
        }
        if platforms is None:
            # Their titles are in modules that take a while to import.
            from .platforms import BUILT_IN

            found |= {name: "" for name in sorted(BUILT_IN) if not _find_platform(name, known)}
        return _Here([*{**found, **{name: cls.title for name, cls in known.items()}}.items()])
    name = words.take()
    if platforms is None and not _find_platform(name, known):
        from .platforms import one_platform

        known = one_platform(name)
    platform = _find_platform(name, known)
    if platform is None:
        words.skip_globals()
        shells = _COMPLETION_SCRIPTS if name == "completion" and not words else ()
        is_command = name in ("completion", "platforms")
        return _Here(
            [(shell, "") for shell in shells], run_wide=("--load", "--help") if is_command else ()
        )
    cls = known[platform]
    try:
        _read_settings(cls, words)
        if words.peek() == "help" and "help" not in _step_names(cls):
            words.take()
            _read_settings(cls, words)
        _build(object.__new__(cls), words, sys.stdout, dry=True)
    except _Help as request:
        if request.target is cls:
            return _after_platform(cls)
        if isinstance(request.target, tuple):
            command = request.target[1]
            if command in _RUN_ONCE:
                useful = (*_RUN_ONCE[command], *_ANY_COMMAND)
                return _Here(run_wide=useful, is_open=command == "fetch")
            limit = [("--limit", "Stop after N items.")] if words.settings.limit is None else []
            useful = {names[-1] for names, _, _ in OPTIONS} - {"--page-size", "--common"}
            return _Here(options=limit, run_wide=useful, is_open=True)
    return _Here(run_wide=())


def _candidates(
    before: Sequence[str], word: str, platforms: Mapping[str, type[Client]] | None
) -> list[tuple[str, str]] | None:
    """What a word can be completed to, each with what it does, or ``None`` for names of files.

    Nothing is called and no request is sent.

    :param before: The words before it on the line.
    :param word: What has been typed of it.
    """
    option, separator, _ = word.partition("=")
    if not (word.startswith("-") and separator):
        option = ""
    words = _Unfinished([*before, option] if option else before)
    try:
        here = _read_up_to(words, platforms)
    except _Here as reached:
        here = reached
    except UsageError:
        return []
    if here.is_file:
        return None
    if option:
        return [(f"{option}={text}", about) for text, about in here.words] if here.is_value else []
    found = here.words
    if not here.is_value and (word.startswith("-") or not (word or found or here.is_open)):
        found = [*here.options, *words.run_wide(here.run_wide)]
    return [
        (text, _escaped(" ".join(about.split())))
        for text, about in found
        if not re.search(r"[\x00-\x1f\x7f-\x9f]", text)
    ]


#: Something in quotes, which can lack its end, or a redirection with the file it names.
_REDIRECTION = re.compile(
    r"""(?P<quoted>\\.|'[^']*(?:'|$)|"(?:\\.|[^"\\])*(?:"|$))"""
    r"""|(?:(?<!\S)\d+|&)?(?:<<?<?|<>|[<>]&|>>|>\||>)\s*"""
    r"""(?P<file>(?:\\.|'[^']*(?:'|$)|"(?:\\.|[^"\\])*(?:"|$)|[^\s<>|&;()'"\\])*)"""
)


def _without_redirections(line: str) -> str | None:
    """A line of bash without its redirections, or ``None`` if it ends in the file of one."""
    for match in _REDIRECTION.finditer(line):
        if not match["quoted"] and match.end() == len(line):
            return None
    return _REDIRECTION.sub(lambda match: match["quoted"] or "", line)


def _shell_words(line: str) -> tuple[list[str], str]:
    """The words of a line that is still being typed in a shell, and the quote that is open."""
    for quote in ("", '"', "'"):
        with contextlib.suppress(ValueError):
            # What marks the end keeps the word there, which can be empty.
            return shlex.split(f"{line}\0{quote}"), quote
    return ["\0"], ""


def _in_bash(text: str, quote: str) -> str:
    """``text`` as it has to be typed, where ``quote`` is open."""
    if quote == "'":
        return text.replace("'", r"'\''")
    return re.sub(r'["$`\\]' if quote else r"[^\w@%+=:,./-]", r"\\\g<0>", text)


def _answer(
    shell: str, given: Sequence[str], platforms: Mapping[str, type[Client]] | None
) -> list[str]:
    """The lines that one of the scripts reads.

    :param given: From bash, the line up to the cursor and what of it bash
        replaces, since it parts a word at ``=`` and ``:``. From the others,
        the words after the command up to the cursor.
    """
    if shell == "bash":
        line, replaced = given
        line = _without_redirections(line)
        if line is None:
            return [_FILES]
        (_, *before, word), quote = _shell_words(line)
        word = word.removesuffix("\0")
        if not quote:
            replaced = "".join(_shell_words(replaced)[0]).removesuffix("\0")
        kept = len(word) - len(replaced) if word.endswith(replaced) else 0
    else:
        *before, word = given
        if shell == "zsh":
            before = ["".join(_shell_words(one)[0]).removesuffix("\0") for one in before]
        word = "".join(_shell_words(word)[0]).removesuffix("\0")
    candidates = _candidates(before, word, platforms)
    if candidates is None:
        return [_FILES]
    if shell == "bash":
        return [_in_bash(text[kept:], quote) for text, _ in candidates if text.startswith(word)]
    if shell == "zsh":
        candidates = [(re.sub(r"[:\\]", r"\\\g<0>", text), about) for text, about in candidates]
    separator = ":" if shell == "zsh" else "\t"
    return [f"{text}{separator}{about}" if about else text for text, about in candidates]


def _complete(
    arguments: Sequence[str], platforms: Mapping[str, type[Client]] | None, stdout: IO[str]
) -> int:
    """Answer one of the scripts.

    Whatever goes wrong is kept to itself, since it would show in the middle of
    the line that somebody is typing.
    """
    nowhere = io.StringIO()
    with (
        contextlib.suppress(Exception, SystemExit, KeyboardInterrupt),
        contextlib.redirect_stdout(nowhere),
        contextlib.redirect_stderr(nowhere),
    ):
        shell, *given = arguments
        lines = _answer(shell, given, platforms)
        stdout.write("".join(f"{line}\n" for line in lines))
        stdout.flush()
    return 0


def _completion_script(words: _Words) -> str:
    """The script that the words after ``completion`` ask for."""
    words.skip_globals()
    shell = words.take() if words else "--help"
    words.skip_globals()
    if "--help" in (shell, words.peek()) or "-h" in (shell, words.peek()):
        raise _Help("completion")
    if shell not in _COMPLETION_SCRIPTS:
        raise UsageError(f"completion is for bash, zsh or fish, not {_shown(shell)!r}")
    if words:
        raise UsageError(
            f"completion has no place for {_shown(words.take())!r}; it takes the name of one shell"
        )
    if words.settings.output is not None:
        raise UsageError("completion has no --output; write > FILE after it")
    return _COMPLETION_SCRIPTS[shell]


def _completion_help(width: int = WIDTH) -> list[str]:
    return [
        *_usage(f"{_program()} completion bash|zsh|fish", width),
        "",
        *_wrapped(
            "Print a script that has the shell complete platforms, steps, options and the values "
            "of options that have a fixed set, when you press Tab after 'socialreaper'. The "
            "script asks the command, which sends no request and needs no credentials for it.",
            min(width, WIDTH),
        ),
        "",
        "bash, as a line in ~/.bashrc:",
        '  eval "$(socialreaper completion bash)"',
        "",
        "zsh, as a line in ~/.zshrc below the one that runs compinit:",
        '  eval "$(socialreaper completion zsh)"',
        "",
        "fish, once:",
        "  socialreaper completion fish > ~/.config/fish/completions/socialreaper.fish",
    ]


def _before_platform(
    option: str, words: Sequence[str], platforms: Mapping[str, type[Client]]
) -> UsageError:
    """The error for an option before the platform that is not a run-wide one."""
    found = ((place, _find_platform(word, platforms)) for place, word in enumerate(words))
    place, name = next(((place, name) for place, name in found if name), (len(words), None))
    cls = platforms[name] if name else None
    hint = _option_hint(option, (), cls, cls, words[place + 1 :])
    listed = f"; {_program()} --help lists the options that can"
    return UsageError(f"{option} cannot come before the platform{hint or listed}")


def _main(
    command: list[str],
    platforms: Mapping[str, type[Client]] | None,
    out: IO[str],
    err: IO[str],
    signals: _Signals,
) -> int:
    words = _Words(command)
    client: Client | None = None
    cls: type[Client] | None = None
    wants_help = False
    handler: logging.StreamHandler[Any] | None = None
    log = logging.getLogger("socialreaper")
    level = log.level
    try:
        early, wants_help = _prescan(command)
        if early.version:
            out.write(f"socialreaper {__version__}\n")
            return 0
        if platforms is None:
            from .platforms import all_platforms

            platforms = all_platforms()
        platforms = _with_loaded(platforms, early.load)
        words.skip_globals()
        while words.peek() == "help" and not _find_platform("help", platforms):
            words.turn_into_help()
            words.skip_globals()
            wants_help = True
        if not words or words.peek() in ("-h", "--help"):
            raise _Help()
        name = words.take()
        platform = _find_platform(name, platforms)
        if platform is None and name == "platforms":
            words.skip_globals()
            if words and words.peek() not in ("-h", "--help"):
                raise UsageError(
                    f"platforms has no place for {_shown(words.take())!r}; it only prints the list "
                    "of platforms"
                )
            out.write(
                "\n".join(_table([(n, c.title) for n, c in platforms.items()], indent="")) + "\n"
            )
            return 0
        if platform is None and name == "completion":
            out.write(_completion_script(words))
            return 0
        if platform is None and name.startswith("-"):
            raise _before_platform(name.partition("=")[0], words.remaining(), platforms)
        if platform is None:
            meant = _did_you_mean(name, platforms)
            raise UsageError(
                f"no platform called {_shown(name)!r}; choose from: {', '.join(platforms)}{meant}"
            )
        cls = platforms[platform]
        arguments = _read_settings(cls, words)
        if words.peek() == "help" and "help" not in _step_names(cls):
            words.turn_into_help()
            wants_help = True
            # Shows the help of the platform if the line has no step.
            _read_settings(cls, words)
        if wants_help:
            # Help reads the line without calling anything, so it needs no credentials.
            _build(object.__new__(cls), words, out, dry=True)
        client = cls.from_env(env_file=early.env_file, **arguments)
        # What a checkpoint shows of the command: the platform and the steps, without
        # the settings, which may hold credentials, or the run-wide options.
        query_words = [platform, *client._redactor.words(_query_words(words.remaining()))]
        # Starting points build their first request as soon as they are
        # called, so the client needs the page size before any step is read.
        if early.page_size is not None:
            client.page_size = early.page_size
        query = _build(client, words, out, stderr=err)
        settings = words.settings
        if settings.output in STANDARD_OUTPUT:
            settings.output = None
        if settings.verbose or not log.hasHandlers():
            # Without one, Python writes warnings to standard error itself, past err.
            handler = logging.StreamHandler(err)
            handler.setLevel(logging.NOTSET if settings.verbose else logging.WARNING)
            handler.setFormatter(logging.Formatter("%(message)s"))
            log.addHandler(handler)
        if settings.verbose:
            log.setLevel(logging.DEBUG if settings.verbose > 1 else logging.INFO)
        elif settings.quiet:
            log.addFilter(_is_no_retry)
        if settings.max_wait is not None:
            client.max_wait = None if settings.max_wait < 0 else settings.max_wait
        if not isinstance(query, Query):
            if not settings.verbose and not settings.quiet:
                _announce_waits(client, err)
            query()
            return 0
        return _run(query, settings, query_words, out, err, client, signals, handler)
    except _Help as request:
        target, width = request.target, _width(out)
        if target is None:
            lines = _general_help(platforms or {}, width)
        elif target == "completion":
            lines = _completion_help(width)
        elif isinstance(target, tuple):
            lines = _endpoint_help(*target, width)
        elif isinstance(target, type) and issubclass(target, Client):
            lines = _platform_help(target, width)
        elif inspect.ismethod(target) or inspect.isfunction(target):
            lines = _method_help(request.name, target, width)
        else:
            rows = [(step, _summary(method)) for step, method in _steps(target).items()]
            lines = (
                ["steps that can follow:", *_table(rows, width=width)]
                if rows
                else ["nothing can follow this step"]
            )
        if cls is not None:
            _explain_missing_steps(cls, command, err, shows_help=True)
        out.write("\n".join(lines) + "\n")
        return 0
    except (UsageError, ConfigurationError) as exc:
        err.write(f"socialreaper: {exc}\n")
        if cls is not None and isinstance(exc, UsageError):
            _explain_missing_steps(cls, command, err, shows_help=wants_help)
        return _status(exc)
    except ApiError as exc:
        err.write(f"error: {exc}\n")
        return _status(exc)
    except KeyboardInterrupt:
        signals.hold()
        err.write("interrupted\n")
        return INTERRUPTED
    finally:
        if handler is not None:
            log.removeHandler(handler)
            log.setLevel(level)
        log.removeFilter(_is_no_retry)
        if client is not None:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
