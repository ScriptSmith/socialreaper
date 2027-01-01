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

import collections.abc
import contextlib
import difflib
import errno
import importlib
import importlib.util
import inspect
import io
import itertools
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
import textwrap
import threading
import time
import types
import typing
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import (
    IO,
    Annotated,
    Any,
    Literal,
    Union,
    cast,
    get_args,
    get_origin,
)

from . import credentials
from ._common import KEYS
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
from .query import (
    Limited,
    Query,
    QueryIterator,
    State,
)
from .tools import CsvWriter, JsonlWriter, LateFile, flatten
from .util import _is_async, _signature, get

__all__ = ["main"]

FORMATS = ("jsonl", "json", "csv")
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
    """Help was asked for, about the last thing that has been read."""


class _Unfinished(UsageError):
    """The line ends where a value has to come. Completion offers those that are listed."""

    def __init__(self, message: str, choices: Collection[str] = (), *, is_file: bool = False):
        super().__init__(message)
        self.choices = choices
        self.is_file = is_file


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
    #: These two are looked up before the line is read. See :func:`_ahead`.
    load: str | None = None
    version: bool = False
    verbose: int = 0
    quiet: bool = False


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


def _query_class(function: Callable[..., Any]) -> type[Query[Any]] | None:
    """The query class a method returns, read from its return annotation."""
    hint = _hint(_signature(function).return_annotation, _module(function))
    cls = get_origin(hint) or hint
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
_SINGLE = {int, float, bool, str, type(None), datetime, date}

#: The types that a parameter that takes any number of values can be annotated with.
_SEVERAL = {Iterable, Collection, Sequence, list, tuple, set, frozenset}

#: The types that a parameter that takes a JSON object can be annotated with.
_OBJECTS = {Mapping, dict}

#: What an annotation can name although its module does not have it, as when it
#: is imported for a type checker only.
_KNOWN: dict[str, Any] = {
    **vars(typing),
    **vars(collections.abc),
    "collections": collections,
    "date": date,
    "datetime": datetime,
    "typing": typing,
}

#: Marks a union that an annotation has by its name, as ``When`` is one.
_ALIAS = object()


class _Unknown:
    """In place of a type that is not there when the code runs, or of what is no class."""

    def __init__(self, *args: Any) -> None:
        """What it is made with is for the type checker too, as in ``Annotated[int, Over(3)]``."""


def _hint(annotation: Any, module: object) -> Any:
    """The type that an annotation of a method in ``module`` stands for."""
    names = {**_KNOWN, **(vars(module) if module is not None else {})}
    for name, value in names.items():
        if get_origin(value) in (Union, types.UnionType):
            names[name] = cast("Any", Annotated)[value, _ALIAS]
    holder = types.SimpleNamespace(__annotations__={"it": annotation})
    while True:
        try:
            return typing.get_type_hints(holder, names, include_extras=True)["it"]
        except NameError as exc:
            if exc.name in names:
                return _Unknown
            names[exc.name] = _Unknown
        except Exception:
            return _Unknown


def _kinds(hint: Any, within: tuple[Any, ...] = ()) -> Iterator[tuple[Any, bool]]:
    """The types that ``hint`` is made of, each with whether a word is turned into it.

    One that an alias has next to ``str`` is not: the methods that take a
    ``When`` or several ids read the text themselves.

    :param within: The aliases being read already. One can name itself.
    """
    if hasattr(type(hint), "__value__"):
        value: Any = _Unknown
        with contextlib.suppress(Exception):
            # Made with ``type``, which evaluates it when it is asked for.
            value = hint.__value__
        if hint not in within:
            yield from _kinds(cast("Any", Annotated)[value, _ALIAS], (*within, hint))
        return
    origin, args = get_origin(hint), get_args(hint)
    if origin is Annotated:
        kinds = [*_kinds(args[0], within)]
        is_text = _ALIAS in args and any(kind is str for kind, _ in kinds)
        yield from ((kind, read and not is_text) for kind, read in kinds)
    elif origin is Literal:
        yield hint, True
    elif origin in (Union, types.UnionType):
        for part in args:
            yield from _kinds(part, within)
    else:
        kind = origin or hint
        yield kind if isinstance(kind, type) else _Unknown, True
        if kind in _SEVERAL:
            for part in args:
                yield from _kinds(part, within)


@dataclass(frozen=True, eq=False)
class _Parameter:
    """A parameter of a step, or a setting of a platform, as the command line has it.

    Reading the line, help, errors and completion all go by this.
    """

    name: str
    default: Any
    kind: Any
    #: What a value can be, apart from a listed one or a mapping.
    types: frozenset[Any]
    #: Those that a word is turned into. See :func:`_kinds`.
    reads: frozenset[Any]
    #: The values that its type lists, by how each is written. They are in a
    #: ``Literal``, which can be behind an alias or be what it takes several of.
    choices: Mapping[str, Any]
    #: Whether it takes a mapping, which is a JSON object on the command line.
    takes_object: bool
    #: Whether its type is for any number of values.
    several: bool

    @classmethod
    def of(cls, parameter: inspect.Parameter, module: object = None) -> _Parameter:
        """The record of a parameter. ``module`` is where its method was written."""
        kinds = [*_kinds(_hint(parameter.annotation, module))]
        listed = [kind for kind, _ in kinds if get_origin(kind) is Literal]
        found = {kind for kind, _ in kinds}
        types = found - {*listed} - _SEVERAL - _OBJECTS
        reads = {kind for kind, is_read in kinds if is_read}
        choices = {str(value): value for kind in listed for value in get_args(kind)}
        if str in types and {date, datetime} & types:
            # 20260101 is a date, and as a number a time in 1970.
            reads -= {int, float}
        return cls(
            name=parameter.name,
            default=parameter.default,
            kind=parameter.kind,
            types=frozenset(types),
            reads=frozenset(reads),
            choices={} if _Unknown in types else choices,
            takes_object=not found.isdisjoint(_OBJECTS),
            several=not found.isdisjoint(_SEVERAL),
        )

    @property
    def fixed(self) -> bool:
        """Whether the choices are all it takes, apart from ``None``."""
        return bool(self.choices) and self.types <= {type(None)} and not self.takes_object

    @property
    def takes_one(self) -> bool:
        """Whether it takes a single value, so that giving it twice is a mistake.

        One not known to may take several.
        """
        return not self.several and self.types <= _SINGLE

    @property
    def only_bool(self) -> bool:
        """Whether it takes nothing but true or false (or ``None``)."""
        if self.several or self.takes_object or self.choices:
            return False
        kinds = self.types - {type(None)}
        return kinds == {bool} or (
            kinds == {inspect.Parameter.empty} and isinstance(self.default, bool)
        )

    @property
    def option(self) -> str:
        """The option that gives it, if it has one."""
        return f"--{_command(self.name)}"

    @property
    def is_params(self) -> bool:
        """Whether it is the dictionary for the API's own parameters, which ``-P`` fills."""
        return self.name == "params" and self.kind == inspect.Parameter.KEYWORD_ONLY

    @property
    def has_option(self) -> bool:
        """Whether it can be given by its name, and so as an option."""
        return not self.is_params and self.kind in (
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

    def convert(self, text: str) -> Any:
        """Turn a command-line word into a type that it takes."""
        if text in self.choices:
            return self.choices[text]
        lower = text.lower()
        if self.fixed:
            same = next((choice for choice in self.choices if choice.lower() == lower), None)
            if same is None and lower == "none" and type(None) in self.types:
                return None
            hint = f"; did you mean {same}?" if same is not None else ""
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
        if self.types <= {int, float, bool, type(None), _Unknown, inspect.Parameter.empty}:
            kind = "a number" if fraction else "a whole number"
            raise UsageError(f"{self.called} needs {kind}, not {text!r}")
        return text


def _parameters(function: Callable[..., Any]) -> list[_Parameter]:
    """The parameters of a method, as the command line has them."""
    module = _module(function)
    return [_Parameter.of(p, module) for p in _signature(function).parameters.values()]


def _by_option(parameters: Iterable[_Parameter]) -> dict[str, _Parameter]:
    """The parameters that have an option, by its name without the dashes."""
    return {_command(p.name): p for p in parameters if p.has_option}


def _pair(word: str) -> tuple[str, str]:
    name, separator, value = word.partition("=")
    if not separator or not name:
        raise UsageError(f"expected name=value, got {word!r}")
    return name, value


def _collect(into: dict[str, Any], name: str, value: Any) -> None:
    """Store a value, turning repeats of the same name into a list."""
    if name in into:
        earlier = into[name]
        into[name] = [*earlier, value] if isinstance(earlier, list) else [earlier, value]
    else:
        into[name] = value


def _option_names(parameters: Iterable[_Parameter]) -> set[str]:
    """The options of these parameters as they are on the command line, ``--no-`` forms included."""
    options = _by_option(parameters)
    return {f"--{name}" for name in options} | {
        f"--no-{name}" for name, parameter in options.items() if parameter.is_flag
    }


def _looks_negative(word: str) -> bool:
    return bool(re.fullmatch(r"-\d+(\.\d+)?", word))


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
    near = _near(option.lstrip("-"), [n[2:] for n in {*known, *elsewhere} if n.startswith("--")])
    if near is None:
        return ""
    where = "" if f"--{near}" in known else f" It is {elsewhere[f'--{near}']}."
    return f"; did you mean --{near}?{where}"


# -- reading the line --------------------------------------------------------------

#: The run-wide options, by each of their names: the long one, and what stands for the value.
_RUN_WIDE = {name: (names[-1], value) for names, value, _ in OPTIONS for name in names}

#: The values that some of them take, by what stands for them in the help.
_LISTED = {"FORMAT": FORMATS, "WHEN": WHEN}


def _taking(name: str, kind: Any = inspect.Parameter.POSITIONAL_ONLY, **rest: Any) -> _Parameter:
    return _Parameter.of(inspect.Parameter(name, kind, **rest))


#: The name=value words of the commands for any endpoint.
_PAIRS = _taking("parameters", inspect.Parameter.VAR_POSITIONAL)
_LIMIT = _taking("limit", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=int | None)
#: The commands that are no steps, with what each takes. They are read as steps are.
_COMMANDS = {
    "platforms": [],
    "completion": [
        _taking("shell", default=None, annotation=Literal["bash", "zsh", "fish"]),
    ],
    "fetch": [_taking("path"), _PAIRS],
    "paginate": [_taking("path"), _PAIRS, _LIMIT],
    "operations": [_taking("search", default="")],
    "call": [_taking("operation"), _PAIRS, _LIMIT],
}


@dataclass
class _Step:
    """A step of a query, or a command that is none, with the arguments that the line gives it."""

    name: str
    parameters: Sequence[_Parameter]
    #: What it calls, unless it is a command.
    method: Callable[..., Any] | None = None
    args: list[Any] = field(default_factory=list)
    kwargs: dict[str, Any] = field(default_factory=dict)
    #: The words behind ``args``. Each place got its first value from one.
    typed: list[str] = field(default_factory=list)

    @property
    def query_class(self) -> type[Query[Any]] | None:
        """The class of the query it returns, which has the steps that can follow."""
        return _query_class(self.method) if self.method is not None else None

    @property
    def options(self) -> set[str]:
        """Its options, as they are on the line."""
        extra = {"-P", "--param"} if self.method is not None else set()
        return _option_names(self.parameters) | extra

    @property
    def takes_params(self) -> bool:
        """Whether it takes any other parameter of the API with ``-P``."""
        return any(p.is_params for p in self.parameters)

    @property
    def places(self) -> list[_Parameter]:
        """The parameters that take a word that is no option."""
        return [p for p in self.parameters if p.has_place]

    @property
    def place(self) -> _Parameter | None:
        """The one that takes the next word. The last can take every word that is left."""
        places = self.places
        if len(self.args) < len(places):
            return places[len(self.args)]
        return places[-1] if places and places[-1].takes_rest else None

    @property
    def lacks_a_word(self) -> bool:
        """Whether it still needs a word, so that the next one is not read as another step."""
        return any(p.required for p in self.places[len(self.args) :] if p.name not in self.kwargs)

    @property
    def could_search(self) -> bool:
        """Whether a step right after it could also be the words to search for."""
        if self.args or self.kwargs or not self.places:
            return False
        return self.places[0].name == "query" and str in self.places[0].types

    def given_twice(self, parameter: _Parameter, word: str | None = None) -> UsageError:
        """The error for an argument given both as a word and as an option.

        :param word: The word, if it came after the option.
        """
        label, option = parameter.name.upper(), parameter.option
        several = parameter is self.places[-1] and parameter.takes_rest
        if word is not None:
            verb = "add to" if several else "be"
            text = f"{word!r} would {verb} the {label} that {option} already gives"
        else:
            first = self.typed[self.places.index(parameter)]
            text = f"{first!r} already gives the {label}, so {option} cannot"
        if several:
            text += f"; give them all as words, or each with {option}"
        return UsageError(f"{self.name}: {text}")


@dataclass
class _Line:
    """What a command line says. The run, the help and completion are made from this."""

    settings: _Settings = field(default_factory=_Settings)
    #: The run-wide options with a value that can be given once and have been.
    given: set[str] = field(default_factory=set)
    cls: type[Client] | None = None
    #: The settings after the platform name, as arguments for its class.
    arguments: dict[str, Any] = field(default_factory=dict)
    #: The steps, or a single command.
    steps: list[_Step] = field(default_factory=list)


class _Reader:
    """Reads a command line into a :class:`_Line`, once and from left to right.

    It goes by the classes and the signatures of their methods. No step is
    called and no client is made, so it needs no credentials.

    :param lenient: Go past what is wrong with a value, such as a variable where
        a number should be. Completion leaves that for the run to report.
    """

    def __init__(
        self,
        words: Iterable[str],
        platforms: Mapping[str, type[Client]],
        line: _Line,
        *,
        lenient: bool = False,
    ) -> None:
        self._words = list(words)
        self._platforms = platforms
        self._line = line
        self._lenient = lenient
        self._wants_help = False

    def read(self) -> None:
        """Read the whole line.

        :raises _Help: Where the line has ``--help``, and at its end if it has the word ``help``.
        """
        self._skip_run_wide()
        while self._next() == "help" and not _find_platform("help", self._platforms):
            self._take_help()
            self._skip_run_wide()
        if self._next() is None:
            return
        name = self._words.pop(0)
        platform = _find_platform(name, self._platforms)
        if platform is not None:
            self._line.cls = self._platforms[platform]
            self._read_platform(self._line.cls)
        elif name in ("platforms", "completion"):
            self.read_arguments(_Step(name, _COMMANDS[name]))
        elif name.startswith("-"):
            raise _before_platform(name.partition("=")[0], self._words, self._platforms)
        else:
            meant = _did_you_mean(name, self._platforms)
            raise UsageError(
                f"no platform called {name!r}; choose from: {', '.join(self._platforms)}{meant}"
            )

    def _next(self) -> str | None:
        """The next word, which stays where it is, or ``None`` at the end of the line."""
        word = self._words[0] if self._words else None
        if word in ("-h", "--help") or (word is None and self._wants_help):
            raise _Help
        return word

    def _take_help(self) -> None:
        """Consume the word ``help``, which asks for help about what comes after it."""
        self._words.pop(0)
        self._wants_help = not self._lenient

    def _after(self, sign: str) -> str:
        """Consume ``--`` or ``-P`` and the word after it, which is a value whatever it looks like."""
        self._words.pop(0)
        if not self._words:
            raise _Unfinished(f"{sign} needs a value after it")
        return self._words.pop(0)

    def _value(
        self,
        option: str,
        options: Collection[str],
        choices: Collection[str] = (),
        *,
        is_file: bool = False,
    ) -> str:
        """Consume the value that follows ``option``.

        A word that names one of ``options``, a run-wide option or ``--`` is
        refused: the value is missing, and the word is meant as what it names.
        """
        word = self._next()
        if word is None:
            raise _Unfinished(f"{option} needs a value", choices, is_file=is_file)
        name = word.partition("=")[0]
        if name in _RUN_WIDE or name in options or re.fullmatch(r"--|-v{2,}", word):
            raise UsageError(
                f"{option} needs a value; write {option}=VALUE for one that starts with -"
            )
        return self._words.pop(0)

    def _skip_run_wide(self) -> None:
        while self._read_run_wide():
            pass

    def _read_run_wide(self, options: Collection[str] = ()) -> bool:
        """Consume the next word if it is a run-wide option, and its value.

        ``options`` names the other options that could come next, which
        cannot be the value.
        """
        word = self._next() or ""
        name, separator, text = word.partition("=")
        if re.fullmatch(r"-v{2,}", word):
            self._line.settings.verbose += len(self._words.pop(0)) - 1
            return True
        if name not in _RUN_WIDE or name in ("-h", "--help"):
            return False
        self._words.pop(0)
        option, placeholder = _RUN_WIDE[name]
        try:
            if placeholder is None:
                self._set_flag(name, option, text if separator else None)
            else:
                if not separator:
                    listed = _LISTED.get(placeholder, ())
                    text = self._value(name, options, listed, is_file=placeholder == "FILE")
                self._set(name, option, placeholder, text)
        except UsageError as exc:
            if isinstance(exc, _Unfinished) or not self._lenient:
                raise
        return True

    def _set_flag(self, name: str, option: str, text: str | None) -> None:
        """Set a run-wide option that needs no value. ``name`` is what the line calls it."""
        settings, setting = self._line.settings, _setting(option)
        if text is not None and setting in ("verbose", "version"):
            raise UsageError(f"{name} takes no value")
        if text is not None and text.lower() not in _TRUE + _FALSE:
            raise UsageError(f"{name} is true or false, not {text!r}")
        if setting == "verbose":
            settings.verbose += 1
        else:
            setattr(settings, setting, text is None or text.lower() in _TRUE)

    def _set(self, name: str, option: str, placeholder: str, text: str) -> None:
        """Set a run-wide option that has a value. ``name`` is what the line calls it."""
        settings, setting = self._line.settings, _setting(option)
        value: Any = text
        if setting == "select":
            _selection(text)
            if settings.select is not None:
                value = f"{settings.select},{text}"
                _selection(value)
        elif setting != "load":
            if setting in self._line.given:
                raise UsageError(f"{name} takes one value")
            self._line.given.add(setting)
        try:
            if placeholder == "N":
                value = int(text)
            elif placeholder == "SECONDS":
                value = float(text)
        except ValueError:
            raise UsageError(f"{name} needs a number, not {text!r}") from None
        if setting == "total" and int(text) < 0:
            raise _negative(name, text)
        if setting == "page_size" and int(text) < 1:
            raise UsageError(f"{name} needs a number of 1 or more, not {text!r}")
        if text not in _LISTED.get(placeholder, (text,)):
            raise UsageError(f"{option} is one of {', '.join(_LISTED[placeholder])}, not {text!r}")
        setattr(settings, setting, value)

    def _read_platform(self, cls: type[Client]) -> None:
        """Read what follows the name of a platform."""
        self._read_settings(cls)
        if self._next() == "help" and "help" not in _step_names(cls):
            self._take_help()
            self._read_settings(cls)
        word = self._next()
        if word in _ENDPOINT_HELP:
            self.read_arguments(_Step(self._words.pop(0), _COMMANDS[word]))
            return
        target: type = cls
        while (word := self._next()) is not None:
            steps, name = _steps(object.__new__(target)), _command(word)
            if name not in steps:
                meant = _did_you_mean(word, [*steps, *_ENDPOINT_HELP])
                raise UsageError(
                    f"{word!r} is not a starting point; choose from: "
                    f"{', '.join(steps) or 'nothing'}{meant}"
                )
            self._words.pop(0)
            step = _Step(name, _parameters(steps[name]), steps[name])
            self.read_arguments(step)
            target = step.query_class or Query
        for step, following in itertools.pairwise(self._line.steps):
            if step.could_search and not self._lenient:
                raise UsageError(
                    f"{step.name}: {following.name!r} is a step, and could also be the words to "
                    f'search for; write "{step.name} -- {following.name}" to search for it, or '
                    f"\"{step.name} --query '' {following.name}\" for that step on everything"
                )

    def _read_settings(self, cls: type[Client]) -> None:
        """Read the settings after the platform name."""
        settings = _settings_of(cls)
        known = _option_names(settings)
        while (word := self._next() or "").startswith("-"):
            setting = _given_by(word, settings)
            if setting is not None:
                self._line.arguments[setting.name] = self._read_option(setting, known)
            elif not self._read_run_wide(known):
                given = word.partition("=")[0]
                hint = _option_hint(given, known, cls, cls, self._words)
                raise UsageError(f"{cls.name} has no setting {given}{hint}")

    def _read_option(self, parameter: _Parameter, known: Collection[str]) -> Any:
        """Consume the option that gives ``parameter``, and return the value."""
        option, separator, text = self._words.pop(0).partition("=")
        if option.lstrip("-") != _command(parameter.name):
            if separator:
                raise UsageError(f"{option} takes no value")
            return False
        if not separator:
            if parameter.is_flag and (self._next() or "").lower() not in _TRUE + _FALSE:
                return True
            text = self._value(option, known, parameter.choices)
        return self._convert(parameter, text)

    def _convert(self, parameter: _Parameter, text: str) -> Any:
        try:
            return parameter.convert(text)
        except UsageError:
            if not self._lenient:
                raise
            return text

    def read_arguments(self, step: _Step) -> None:
        """Read the arguments of a step, up to the next one or the end of the line."""
        self._line.steps.append(step)
        known = step.options if step.method is not None else {"--limit"}
        following = [_command(name) for name in _step_names(step.query_class or Query)]
        while (word := self._next()) is not None:
            option = _given_by(word, step.parameters)
            if option is not None:
                if option.name in step.kwargs and option.takes_one:
                    raise UsageError(f"{option.option} takes one value")
                if option in step.places[: len(step.args)]:
                    raise step.given_twice(option)
                _collect(step.kwargs, option.name, self._read_option(option, known))
            elif word in ("-P", "--param") and step.method is not None:
                pair = _pair(self._after(word))
                if not step.takes_params:
                    raise UsageError(f"{step.name} takes no extra parameters")
                _collect(step.kwargs.setdefault("params", {}), *pair)
            elif word == "--":
                self._place(step, self._after(word), following)
            elif word.startswith("-") and len(word) > 1 and not _looks_negative(word):
                if not self._read_run_wide(known):
                    raise self._no_option(step, word.partition("=")[0])
            elif _command(word) in following and not step.lacks_a_word:
                break
            else:
                self._place(step, self._words.pop(0), following)
        missing = [
            p.name.upper() if p.has_place else p.option
            for p in step.parameters
            if p.required and p not in step.places[: len(step.args)] and p.name not in step.kwargs
        ]
        if missing and not self._lenient:
            raise UsageError(f"{step.name} needs a value for {' and '.join(missing)}")

    def _place(self, step: _Step, word: str, following: Collection[str]) -> None:
        """Take a word that is no option as the next argument of a step."""
        parameter = step.place
        if parameter is None:
            takes = " and ".join(p.name.upper() for p in step.places) or "no words"
            choices = f"a step would be one of: {', '.join(following)}" if following else ""
            meant = _did_you_mean(word, following)
            raise UsageError(
                f"{step.name} has no place for {word!r}; {choices or f'it takes {takes}'}{meant}"
            )
        if parameter is _PAIRS:
            _collect(step.kwargs.setdefault("params", {}), *_pair(word))
            return
        if parameter.name in step.kwargs:
            raise step.given_twice(parameter, word)
        value = self._convert(parameter, word)
        step.typed.append(word)
        if len(step.args) < len(step.places) or parameter.kind == parameter.kind.VAR_POSITIONAL:
            step.args.append(value)
        else:
            earlier = step.args[-1]
            step.args[-1] = [*(earlier if isinstance(earlier, list) else [earlier]), value]

    def _no_option(self, step: _Step, option: str) -> UsageError:
        """The error for an option that a step does not have.

        It does not show the value, which can be a credential given in the wrong place.
        """
        text, name = f"{step.name} has no option {option}", option.lstrip("-")
        is_long = option.startswith("--")
        if is_long and name.startswith("no-") and name[3:] in _by_option(step.parameters):
            return UsageError(f"{text}: --{name[3:]} is not a yes-or-no option")
        if is_long and name in (_command(p.name) for p in step.places):
            return UsageError(f"{text}: {name.replace('-', '_').upper()} is given as a word")
        hint = _option_hint(option, step.options, self._line.cls, step.query_class, self._words)
        if _PAIRS in step.parameters and "did you mean" not in hint:
            # The API can have a parameter with the name of a setting.
            hint += f"; write {f'{name}=VALUE' if is_long else 'name=value'} for an API parameter"
        elif step.takes_params and not hint:
            hint = " (use -P name=value for raw API parameters)"
        if step.places and not is_long:
            hint += "; put -- before a value that starts with -"
        return UsageError(f"{text}{hint}")


def _setting(option: str) -> str:
    """The name in :class:`_Settings` of a run-wide option."""
    return option.lstrip("-").replace("-", "_")


def _given_by(word: str, parameters: Iterable[_Parameter]) -> _Parameter | None:
    """The parameter that a word gives as an option, which can be its ``--no-`` form."""
    if not word.startswith("--"):
        return None
    option, options = word.lstrip("-").partition("=")[0], _by_option(parameters)
    if option.startswith("no-") and option[3:] in options:
        return options[option[3:]] if options[option[3:]].is_flag else None
    return options.get(option)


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


def _needs_limit(cls: type[Client]) -> bool:
    """Whether ``paginate`` has to be told how many items to ask for, since they cost money."""
    limit = _signature(cls.paginate).parameters.get("limit")
    return limit is not None and limit.default is inspect.Parameter.empty


def _endpoint_help(cls: type[Client], command: str, width: int = WIDTH) -> list[str]:
    usage, text = _ENDPOINT_HELP[command]
    if command in ("paginate", "call") and _needs_limit(cls):
        lists = "It" if command == "paginate" else "An operation that has pages"
        text += (
            f" {lists} needs one of them, as {cls.title} bills every item: --limit none is all. "
            "Pages are billed whole, and N does not set their size: give the API's own "
            "parameter for that, such as max_results=10."
        )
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
    return [p for p in _parameters(cls.__init__)[1:] if p.has_option]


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
        if parameter.is_params:
            options.append(("-P name=value", "Any other API parameter, passed through as given."))
        if parameter.is_params or parameter.kind == inspect.Parameter.VAR_KEYWORD:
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
            text = _escaped_json(text)
        if self._array:
            self._stream.write(("," if self.count else "[") + "\n  " + text)
        else:
            self._stream.write(text + "\n")
        self._stream.flush()

    def _end(self, *, failed: bool) -> bool:
        """Close, and say whether a file is as it was, after a failure before the first item."""
        if failed and not self.count and isinstance(self._stream, LateFile):
            return self._stream.leave()
        if self._array:
            self._stream.write("\n]\n" if self.count else "[]\n")
        if self._close:
            self._stream.close()
        else:
            self._stream.flush()
        return False


class _StyledFile(JsonlWriter):
    """Writes items to a file as :class:`_Stream` does to a terminal."""

    def __init__(
        self, path: str, *, append: bool, iterator: QueryIterator[Any], settings: _Settings
    ) -> None:
        super().__init__(path, append=append, iterator=iterator)
        self._indent, self._color = _style(settings, self._lines)

    def _text(self, item: Any) -> str:
        text = _render(item, indent=self._indent, color=self._color)
        try:
            text.encode()
        except UnicodeEncodeError:
            text = _render(item, indent=self._indent, color=self._color, ascii=True)
        return _escaped_json(text) if _is_terminal(self._lines) else text


class _CsvStream(CsvWriter):
    """Writes items as CSV to standard output, all at once at the end as in a file."""

    def __init__(
        self,
        stdout: IO[str],
        *,
        fields: list[str] | None,
        flat: bool,
        iterator: QueryIterator[Any],
    ) -> None:
        self._stdout = stdout
        super().__init__("standard output", fields=fields, flat=flat, iterator=iterator)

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
        with _broken_pipe():
            self._stream.write(held.decode(self._encoding))

    def close(self) -> None:
        with _broken_pipe():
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


def _escaped_json(text: str) -> str:
    """The same for JSON, which stays JSON."""
    return _CONTROL_IN_JSON.sub(lambda match: f"\\u{ord(match[0]):04x}", text)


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
    if suffix and suffix not in FORMATS:
        raise UsageError(
            f"-o {settings.output}: there is no .{suffix} output, only jsonl, json and csv; "
            "add -f FORMAT to write one of them under this name"
        )
    return suffix or "jsonl"


def _writer(
    settings: _Settings,
    stdout: IO[str],
    fields: list[str] | None,
    iterator: QueryIterator[Any],
) -> Any:
    output, fmt = settings.output, _format(settings)
    flat = not settings.select
    if output is None:
        if fmt == "csv":
            return _CsvStream(stdout, fields=fields, flat=flat, iterator=iterator)
        indent, color = _style(settings, stdout)
        return _Stream(stdout, array=fmt == "json", close=False, indent=indent, color=color)
    if fmt == "csv":
        return _CsvFile(output, append=settings.append, fields=fields, flat=flat, iterator=iterator)
    if fmt == "json":
        stream = LateFile(Path(output))
        indent, color = _style(settings, stream)
        return _Stream(stream, array=True, close=True, indent=indent, color=color)
    if "always" in (settings.pretty, settings.color) or _names_a_terminal(output):
        return _StyledFile(output, append=settings.append, iterator=iterator, settings=settings)
    return JsonlWriter(output, append=settings.append, iterator=iterator)


def _check_output(settings: _Settings) -> None:
    """Refuse options for the output that do not go together."""
    output, fmt = settings.output, _format(settings)
    if settings.append:
        if output is None:
            raise UsageError("--append needs -o FILE, the file to add to")
        if settings.checkpoint:
            raise UsageError(
                "--append cannot go with --checkpoint. A run that continues adds to its output by "
                "itself, and needs a file that nothing else adds to."
            )
        if fmt == "json":
            raise UsageError("a JSON array cannot be added to; use jsonl or csv")
        if fmt == "csv" and not (settings.select or settings.common):
            raise UsageError(
                "--append to a CSV needs --select or --common, so that its columns are known "
                "before the first request"
            )
    if settings.checkpoint and output:
        if fmt == "json":
            raise UsageError(
                "--checkpoint needs jsonl or csv output: a JSON array cannot be added to"
            )
        if _same_file(Path(output), Path(settings.checkpoint)):
            raise UsageError("-o and --checkpoint name the same file")


@contextlib.contextmanager
def _broken_pipe() -> Generator[None, None, None]:
    """Raise what other systems do where Windows says that nobody reads a pipe any more."""
    try:
        yield
    except OSError as exc:
        if sys.platform == "win32" and exc.errno == errno.EINVAL:
            raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE)) from exc
        raise


@contextlib.contextmanager
def _naming(path: str | Path | None, doing: str = "write") -> Generator[None, None, None]:
    """Turn an error of the system about ``path``, or standard output if ``None``, into one line.

    Only what uses the output or the checkpoint is run in here, so that an
    ``OSError`` from the code of a platform keeps its traceback.
    """
    try:
        with _broken_pipe() if path is None else contextlib.nullcontext():
            yield
    except BrokenPipeError:
        raise
    except OSError as exc:
        # The rows of a CSV wait in another file, and the checkpoint is in a third.
        name = exc.filename or ("standard output" if path is None else str(path) or "''")
        raise UsageError(f"cannot {doing} {name}: {exc.strerror or exc}") from exc


# -- running ------------------------------------------------------------------------


def _query(client: Client, steps: Iterable[_Step]) -> Query[Any]:
    """Call the steps of a line one after another."""
    current: Any = client
    for step in steps:
        method = getattr(current, step.name.replace("-", "_"), None)
        if method is None:
            # The step before it returned another class than its annotation says.
            raise UsageError(f"{step.name} is not a step of {type(current).__name__}")
        current = method(*step.args, **step.kwargs)
        if not isinstance(current, Query):
            raise UsageError(f"{step.name} does not return a query")
    return current


def _list_operations(client: Client, command: _Step, stdout: IO[str]) -> None:
    def in_a_row(text: str) -> str:
        """Text of the API's description, which can come from the network, on one line."""
        line = " ".join(text.split())
        return _escaped(line) if _is_terminal(stdout) else line

    rows = [
        (in_a_row(op.id), f"{op.method} {in_a_row(op.path)}  {in_a_row(op.summary)}")
        for op in client.operations(*command.args)
    ]
    stdout.write("\n".join(_table(rows, indent="")) + "\n")


def _fetch(client: Client, command: _Step, settings: _Settings, stdout: IO[str]) -> None:
    stream: IO[str] | LateFile = stdout
    with _naming(settings.output):
        if settings.output is not None:
            stream = LateFile(Path(settings.output), append=False, encoding="utf-8")
    indent, color = _style(settings, stream)
    shown = _Stream(stream, array=False, close=stream is not stdout, indent=indent, color=color)
    try:
        result = client.fetch(*command.args, **command.kwargs)
    except BaseException:
        shown._end(failed=True)
        raise
    with _naming(settings.output):
        try:
            shown.write(result)
        finally:
            shown._end(failed=False)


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


def _in_words_of_the_line(error: ConfigurationError) -> UsageError:
    """An error about the methods that made a query, as one about the options and the steps."""
    text = re.sub(r"\blimit=(\d+)", r"--limit \1", str(error))
    text = text.replace("the limit of ", "the --limit of ")
    return UsageError(re.sub(r"(\w+)\(\)", _on_the_line, text))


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
    stdout: IO[str],
    stderr: IO[str],
    client: Client,
    signals: _Signals,
    log_handler: logging.StreamHandler[Any] | None = None,
) -> int:
    """Collect ``query`` into the output, saving a checkpoint if asked to."""

    def tell(line: str) -> None:
        """Say something that asks for nothing to be done."""
        if not settings.quiet:
            stderr.write(f"{line}\n")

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
            raise _in_words_of_the_line(exc) from exc
    columns: list[str] | None = None
    looked: _Looked | None = None
    if settings.common and settings.append:
        columns = [*KEYS, *([settings.with_parent] if settings.with_parent else [])]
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
    if query._steps is not None:
        query._steps = (*query._steps, ("limit", {}))
    checkpoint_path = Path(settings.checkpoint) if settings.checkpoint else None
    show_progress = _wants_progress(settings, stdout, stderr)
    if checkpoint_path:
        query = query.resumable(checkpoint_path)
        # What a run that is killed has to ask for again is then one page.
        query._file = (checkpoint_path, None)
        if checkpoint_path.is_file():
            with _naming(checkpoint_path, "read"):
                checkpoint_path.open("rb").close()
    try:
        with _naming(checkpoint_path):
            iterator = iter(query)
    except ConfigurationError as exc:
        raise _in_words_of_the_line(exc) from exc
    file = iterator._file
    before = file.before if file else 0
    skipped_before = iterator.skipped
    if file is not None and file.output_is_made:
        # Also with --quiet: a job that runs this every day would never collect anything again.
        if _reaches(iterator.checkpoint, total):
            stderr.write(
                f"{checkpoint_path} records {_plural(before, 'item', 'items')}, which "
                f"reaches {total_option} {total:,}; give a higher {total_option} to collect more\n"
            )
            return 0
        if iterator._finished:
            stderr.write(
                f"{checkpoint_path} records a finished run of this command; "
                "delete it to run the command again\n"
            )
            return 0
    if iterator.checkpoint is not None:
        tell(f"continuing from {checkpoint_path}")
    with _naming(settings.output):
        # The items of the earlier runs can have other columns, from another --select.
        writer = _writer(settings, stdout, None if before else columns, iterator)
    # CsvWriter has its own rule for nested values, which keeps a list in one cell.
    flat = settings.flatten and not isinstance(writer, CsvWriter)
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
    failed = True
    try:
        try:
            for item in iterator:
                with _naming(settings.output):
                    writer.write(flatten(item) if flat and isinstance(item, Mapping) else item)
                if display is not None:
                    display.advance()
            failed = False
        finally:
            signals.hold()
    except ApiError as exc:
        message = f"error: {exc}\n"
        if writer.count:
            message += _next_time(settings, skip=below_an_item)
        status = _status(exc)
    except KeyboardInterrupt:
        message = "interrupted\n"
        status = INTERRUPTED
    except BaseException as exc:
        # Raised again below, once the output is closed and the checkpoint saved.
        stopped = exc
        if isinstance(exc, OSError) and checkpoint_path and exc.filename == str(checkpoint_path):
            stopped = UsageError(f"cannot write {checkpoint_path}: {exc.strerror or exc}")
        status = FAILED
    kept = False
    all_skipped = not failed and skipped > 0 and not before and not writer.count
    if all_skipped:
        # The next run tries what this one skipped again, as after any failure.
        iterator._take_back()
        failed, status = True, FAILED
    if display is not None:
        display.stop(finished=status == 0)
    try:
        if isinstance(writer, CsvWriter):
            rows = writer.count + (before if settings.output else 0)
            if rows >= MANY_ROWS:
                tell(f"writing {rows:,} rows to {settings.output or 'standard output'}")
        with _naming(settings.output):
            kept = writer._end(failed=failed)
            iterator.close()
    except BrokenPipeError as exc:
        if isinstance(writer, CsvWriter):
            # The rows come all at once, and nothing says how many were read.
            raise
        iterator.close()
        stopped = stopped or exc
    except BaseException:
        stderr.write(message)
        raise
    why = iterator.ended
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
    passed_over = iterator.skipped - skipped_before
    if iterator.skipped:
        more = "more " if skipped_before else ""
        words = (f"{more}item with an error", f"{more}items with errors")
        last += f"; skipped {_plural(passed_over, *words)}"
        last += f", {iterator.skipped:,} in all" if skipped_before else ""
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


def _is_no_wait(record: logging.LogRecord) -> bool:
    """Whether a line of the log is not about a wait, which has a line of its own here."""
    return "waiting %" not in str(record.msg)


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


def _run_wide_candidates(line: _Line) -> list[tuple[str, str]]:
    """The run-wide options that have a use on the line and can still be given."""
    useful = {names[-1] for names, _, _ in OPTIONS}
    command = line.steps[-1] if line.steps and line.steps[-1].method is None else None
    if command is not None and line.cls is None:
        useful = {"--load", "--help"}
    elif command is not None and command.name in _RUN_ONCE:
        useful = {*_RUN_ONCE[command.name], *_ANY_COMMAND}
    elif command is not None:
        useful -= {"--page-size", "--common"}
    return [
        (name, _brief(text))
        for names, _, text in OPTIONS
        for name in names
        if names[-1] in useful
        and _setting(names[-1]) not in line.given
        and getattr(line.settings, _setting(names[-1]), None) is not True
    ]


def _after_platform(cls: type[Client]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The words and the options that can come after a platform and its settings."""
    commands = [
        (name, _brief(text))
        for name, (_, text) in _ENDPOINT_HELP.items()
        if cls.openapi_url or name in ("fetch", "paginate")
    ]
    options = _option_candidates(_settings_of(cls), _param_docs(cls))
    return [*_summaries(cls), *commands], options


def _after_step(step: _Step) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The words and the options that can come after what the line has of a step."""
    place, cls = step.place, step.query_class
    words: list[tuple[str, str]] = []
    if place is not None and place.name not in step.kwargs:
        words += [(choice, "") for choice in place.choices]
    if cls is not None and not _is_open(step):
        words += _summaries(cls)
    left = [
        p
        for p in step.parameters
        if p not in step.places[: len(step.args)] and not (p.name in step.kwargs and p.takes_one)
    ]
    docs = _param_docs(step.method) if step.method else {"limit": "Stop after N items."}
    options = _option_candidates(left, docs)
    if step.takes_params:
        options += [(name, "Any other API parameter, as name=value.") for name in ("-P", "--param")]
    return words, options


def _is_open(step: _Step) -> bool:
    """Whether something has to come next that only the person who types can know.

    A step right after one that searches could be the words to search for, so it is refused.
    """
    return step.lacks_a_word or step.could_search or step.place is _PAIRS


def _candidates(
    before: Sequence[str], word: str, platforms: Mapping[str, type[Client]] | None
) -> list[tuple[str, str]] | None:
    """What a word can be completed to, each with what it does, or ``None`` for names of files.

    Nothing is called and no request is sent.

    :param before: The words before it on the line.
    :param word: What has been typed of it.
    """
    from .platforms import BUILT_IN, one_platform

    option, separator, _ = word.partition("=")
    if not (word.startswith("-") and separator):
        option = ""
    words = [*before, option] if option else before
    known = platforms
    if known is None:
        # The modules of the others take a while to import.
        known = {name: cls for one in before for name, cls in one_platform(one).items()}
    with contextlib.suppress(Exception, SystemExit):
        # A module that cannot be loaded leaves the other platforms.
        known = _with_loaded(known, _ahead(words)[0])
    line = _Line()
    found: list[tuple[str, str]] = []
    options: list[tuple[str, str]] = []
    try:
        _Reader(words, known, line, lenient=True).read()
    except _Unfinished as missing:
        if missing.is_file:
            return None
        start = f"{option}=" if option else ""
        return [(f"{start}{choice}", "") for choice in missing.choices]
    except _Help:
        if line.cls is None or line.steps:
            return []
    except UsageError:
        return []
    if option:
        return []
    if line.steps:
        found, options = _after_step(line.steps[-1])
    elif line.cls is not None:
        found, options = _after_platform(line.cls)
    else:
        names = {
            "platforms": "Print the list of platforms.",
            "completion": "Print a script that completes these commands in a shell.",
            "help": "Show help, as --help does.",
        }
        built_in = sorted(BUILT_IN) if platforms is None else ()
        names |= {name: "" for name in built_in if not _find_platform(name, known)}
        found = [*{**names, **{name: cls.title for name, cls in known.items()}}.items()]
    is_open = bool(line.steps) and _is_open(line.steps[-1])
    if word.startswith("-") or not (word or found or is_open):
        found = [*options, *_run_wide_candidates(line)]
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


def _ahead(command: Sequence[str]) -> tuple[list[str], bool]:
    """The modules that ``--load`` names, and whether ``--version`` is on the line.

    They come before anything else. A module can define the platform that is
    named before it, and the version is printed whatever else the line says.
    """
    modules: list[str] = []
    wants_version = is_value = False
    for word, after in zip(command, [*command[1:], "--"], strict=False):
        if is_value:
            is_value = False
            continue
        is_value = word in ("--", "-P", "--param")
        wants_version = wants_version or word == "--version"
        name, separator, module = word.partition("=")
        if name == "--load" and separator:
            modules.append(module)
        elif name == "--load" and after.partition("=")[0] not in {*_RUN_WIDE, "--"}:
            modules.append(after)
    return modules, wants_version


def _page(line: _Line, platforms: Mapping[str, type[Client]], width: int) -> list[str]:
    """Help about the last thing on a line."""
    step = line.steps[-1] if line.steps else None
    if line.cls is None and step is not None and step.name == "platforms":
        return _table([(name, cls.title) for name, cls in platforms.items()], indent="")
    if line.cls is None:
        return _completion_help(width) if step is not None else _general_help(platforms, width)
    if step is None:
        return _platform_help(line.cls, width)
    if step.method is None:
        return _endpoint_help(line.cls, step.name, width)
    return _method_help(step.name, step.method, width)


def _main(
    command: list[str],
    platforms: Mapping[str, type[Client]] | None,
    out: IO[str],
    err: IO[str],
    signals: _Signals,
) -> int:
    line = _Line()
    client: Client | None = None
    handler: logging.StreamHandler[Any] | None = None
    log = logging.getLogger("socialreaper")
    level = log.level
    try:
        modules, wants_version = _ahead(command)
        if wants_version:
            out.write(f"socialreaper {__version__}\n")
            return 0
        if platforms is None:
            from .platforms import all_platforms

            platforms = all_platforms()
        platforms = _with_loaded(platforms, modules)
        _Reader(command, platforms, line).read()
        settings, steps = line.settings, line.steps
        if line.cls is None and steps and steps[0].args:
            if settings.output is not None:
                raise UsageError("completion has no --output; write > FILE after it")
            out.write(_COMPLETION_SCRIPTS[steps[0].args[0]])
            return 0
        if line.cls is None or not steps:
            raise _Help
        first, is_command = steps[0], steps[0].method is None
        if is_command:
            says_limit = "limit" in first.kwargs or settings.total is not None
            settings.limit = first.kwargs.pop("limit", None)
            if first.name in ("paginate", "call") and says_limit:
                # The run counts the items itself, so that the number can change between runs.
                first.kwargs["limit"] = None
            elif first.name == "paginate" and _needs_limit(line.cls):
                raise UsageError("paginate needs a value for --limit")
            _refuse_unused(first.name, settings)
        if settings.output in STANDARD_OUTPUT:
            settings.output = None
        runs_once = is_command and first.name in _RUN_ONCE
        if not runs_once:
            _check_output(settings)
        client = line.cls.from_env(env_file=settings.env_file, **line.arguments)
        # Starting points build their first request as soon as they are called.
        if settings.page_size is not None:
            client.page_size = settings.page_size
        query = None if runs_once else _query(client, steps)
        if settings.verbose or not log.hasHandlers():
            # Without one, Python writes warnings to standard error itself, past err.
            handler = logging.StreamHandler(err)
            handler.setLevel(logging.NOTSET if settings.verbose else logging.WARNING)
            handler.setFormatter(logging.Formatter("%(message)s"))
            log.addHandler(handler)
        if settings.verbose:
            log.setLevel(logging.DEBUG if settings.verbose > 1 else logging.INFO)
        else:
            log.addFilter(_is_no_wait)
            if settings.quiet:
                log.addFilter(_is_no_retry)
        if settings.max_wait is not None:
            client.max_wait = None if settings.max_wait < 0 else settings.max_wait
        if query is not None:
            return _run(query, settings, out, err, client, signals, handler)
        if not settings.verbose and not settings.quiet:
            _announce_waits(client, err)
        if first.name == "fetch":
            _fetch(client, first, settings, out)
        else:
            _list_operations(client, first, out)
        return 0
    except _Help:
        lines = _page(line, platforms or {}, _width(out))
        if line.cls is not None:
            _explain_missing_steps(line.cls, command, err, shows_help=True)
        out.write("\n".join(lines) + "\n")
        return 0
    except (UsageError, ConfigurationError) as exc:
        err.write(f"socialreaper: {exc}\n")
        if line.cls is not None and isinstance(exc, UsageError):
            shows_help = not {"-h", "--help", "help"}.isdisjoint(command)
            _explain_missing_steps(line.cls, command, err, shows_help=shows_help)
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
        log.removeFilter(_is_no_wait)
        log.removeFilter(_is_no_retry)
        if client is not None:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
