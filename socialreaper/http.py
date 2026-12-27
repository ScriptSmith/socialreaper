"""Plain descriptions of HTTP requests and responses.

Platform code builds :class:`Request` objects and reads :class:`Response`
objects but never performs I/O itself. That keeps one implementation for the
synchronous and asynchronous APIs, lets queries be checkpointed as data, and
keeps the HTTP library an implementation detail of :mod:`socialreaper.transport`.

A :class:`Request` made by platform code never contains credentials. The
client's :class:`~socialreaper.auth.Auth` adds them just before sending, so
requests are safe to log, to store in a checkpoint and to record in a test
cassette.
"""

from __future__ import annotations

import copy
import json as jsonlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeAlias, cast
from urllib.parse import parse_qsl, urlencode, urlsplit

from .exceptions import ResponseError, SchemaError
from .redact import NOTHING, Redactor

__all__ = ["Call", "Effect", "Headers", "Request", "Response", "Send", "Sleep"]

Params = Mapping[str, Any]


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def clean_params(params: Params | None) -> dict[str, str | list[str]]:
    """Drop ``None`` values and turn the rest into strings or lists of strings."""
    cleaned: dict[str, str | list[str]] = {}
    for name, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            cleaned[name] = [_scalar(v) for v in value if v is not None]
        else:
            cleaned[name] = _scalar(value)
    return cleaned


def split_query(url: str, drop: Iterable[str] = ()) -> tuple[str, dict[str, str | list[str]]]:
    """``url`` without its query string and fragment, and the parameters of that query.

    The parameters keep their order, and a name that appears more than once
    gets a list. A URL without a query string or fragment comes back as it is.

    :param drop: Names of parameters to leave out.
    """
    head, hash_mark, _ = url.partition("#")
    bare, question_mark, query = head.partition("?")
    if not (hash_mark or question_mark):
        return url, {}
    dropped = set(drop)
    params: dict[str, str | list[str]] = {}
    for name, value in parse_qsl(query, keep_blank_values=True):
        if name in dropped:
            continue
        existing = params.get(name)
        if existing is None:
            params[name] = value
        elif isinstance(existing, list):
            existing.append(value)
        else:
            params[name] = [existing, value]
    return bare, params


_SCHEME = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*://")


def lower_scheme(url: str) -> str:
    """``url`` with its scheme in lower case, so that ``HTTP://`` is found where ``http://`` is.

    A path comes back as it is.
    """
    return _SCHEME.sub(lambda scheme: scheme[0].lower(), url)


def url_problem(url: str, *, proxy: bool = False) -> str | None:
    """Why ``url`` is refused, if it is, without any part of it.

    URLs are shown in errors and logs and saved in checkpoints, so none can have a user
    name or a password in it. The address of a proxy can, which has no other place for them.

    :param proxy: Whether it is the address of a proxy.
    """
    try:
        parts = urlsplit(url)
        # Raises for https://user:pass/word@host/, where the host ends before the password.
        _ = parts.port
    except ValueError:
        return "is malformed"
    if proxy and url and not parts.netloc:
        return "has no scheme in front of the host, such as http://"
    if "@" in parts.netloc and not proxy:
        return "has a user name or a password in it; use BasicAuth(user, password) instead"
    return None


@dataclass(frozen=True, slots=True)
class Request:
    """One HTTP request, as data.

    ``url`` is absolute, or a path that the client resolves against its base
    URL. ``params`` are query parameters: ``None`` values are dropped,
    booleans become ``true``/``false`` and sequences repeat the parameter.
    ``json`` is a JSON body and ``data`` a form-encoded body.

    A query string in ``url`` is moved into ``params``, in its order and
    before them, so that adding a parameter later cannot lose it. A
    parameter in ``params`` wins over one of the same name in the query
    string. The fragment is dropped, since it never reaches the server. The
    scheme of ``url`` is written in lower case.

    Its ``repr`` names the headers without their values. Once a client has
    sent it, the credentials of that client are hidden in its ``repr`` and in
    :meth:`describe`, and a pickle has ``REDACTED`` in their place.
    """

    method: str
    url: str
    params: Params = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    json: Any = None
    data: Mapping[str, Any] | None = None
    # That of the client that sends it.
    _redactor: Redactor = field(default=NOTHING, init=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "method", self.method.upper())
        params = clean_params(self.params)
        url, found = split_query(self.url)
        if url != self.url:
            params = {**found, **params}
        object.__setattr__(self, "url", lower_scheme(url))
        object.__setattr__(self, "params", params)
        object.__setattr__(self, "headers", dict(self.headers))
        if self.data is not None:
            object.__setattr__(self, "data", clean_params(self.data))

    def __repr__(self) -> str:
        return self._redactor.text(
            f"Request(method={self.method!r}, url={self.url!r}, params={self.params!r}, "
            f"headers={list(self.headers)!r}, json={self.json!r}, data={self.data!r})"
        )

    def __copy__(self) -> Request:
        return self.replace()

    def __deepcopy__(self, memo: Any) -> Request:
        return self.replace(json=copy.deepcopy(self.json, memo))

    def __reduce__(self) -> tuple[Any, ...]:
        # Job queues and multiprocessing pickle errors. The credentials stay here.
        hidden = self._redactor.hidden
        parts = (self.url, self.params, self.headers, self.json, self.data)
        return Request, (self.method, *map(hidden, parts))

    @classmethod
    def get(cls, url: str, **params: Any) -> Request:
        """A GET request for ``url`` with ``params`` as its query."""
        return cls("GET", url, params)

    @classmethod
    def from_url(cls, url: str, *, method: str = "GET", drop: Iterable[str] = ()) -> Request:
        """Split a full URL into a request, moving its query string into ``params``.

        Use ``drop`` to leave out parameters by name. APIs that hand back a
        ready-made "next page" URL often embed the access token in it, and
        that must not end up in a request.
        """
        bare, params = split_query(url, drop)
        return cls(method, bare, params)

    def replace(self, **changes: Any) -> Request:
        """A copy with some fields changed."""
        values: dict[str, Any] = {
            "method": self.method,
            "url": self.url,
            "params": self.params,
            "headers": self.headers,
            "json": self.json,
            "data": self.data,
        }
        values.update(changes)
        return Request(**values)._hiding(self._redactor)

    def with_params(self, **params: Any) -> Request:
        """A copy with query parameters added or replaced; ``None`` removes one."""
        merged: dict[str, Any] = dict(self.params)
        for name, value in params.items():
            if value is None:
                merged.pop(name, None)
            else:
                merged[name] = value
        return self.replace(params=merged)

    def with_headers(self, **headers: str) -> Request:
        """A copy with headers added or replaced."""
        return self.replace(headers={**self.headers, **headers})

    def _hiding(self, redactor: Redactor) -> Request:
        """A copy whose text has no credentials of the client that ``redactor`` belongs to."""
        hiding = Request(self.method, self.url, self.params, self.headers, self.json, self.data)
        object.__setattr__(hiding, "_redactor", redactor)
        return hiding

    def describe(self) -> str:
        """``METHOD url?query`` for messages and logs, without the credentials of the client."""
        query = urlencode(self.params, doseq=True)
        return self._redactor.text(f"{self.method} {self.url}{'?' + query if query else ''}")

    def to_dict(self) -> dict[str, Any]:
        """A JSON-serialisable form, as used in checkpoints and cassettes."""
        result: dict[str, Any] = {"method": self.method, "url": self.url}
        if self.params:
            result["params"] = dict(self.params)
        if self.headers:
            result["headers"] = dict(self.headers)
        if self.json is not None:
            result["json"] = self.json
        if self.data is not None:
            result["data"] = dict(self.data)
        return result

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Request:
        """The inverse of :meth:`to_dict`."""
        return cls(
            data["method"],
            data["url"],
            data.get("params") or {},
            data.get("headers") or {},
            data.get("json"),
            data.get("data"),
        )


class Headers(Mapping[str, str]):
    """Response headers with case-insensitive names.

    A header that appears more than once is joined with ``", "``. Its
    separate values are in :meth:`get_all`, for a header such as
    ``Set-Cookie`` whose values cannot be told apart once joined. The ``repr``
    has the names alone.
    """

    __slots__ = ("_all", "_values")

    def __init__(self, items: Mapping[str, str] | Iterable[tuple[str, str]] = ()) -> None:
        self._values: dict[str, str] = {}
        self._all: dict[str, list[str]] = {}
        pairs = cast("Mapping[str, str]", items).items() if isinstance(items, Mapping) else items
        for name, value in pairs:
            self._add(name, value)

    def _add(self, name: str, value: str) -> None:
        key = name.lower()
        self._all.setdefault(key, []).append(value)
        if key in self._values:
            self._values[key] = f"{self._values[key]}, {value}"
        else:
            self._values[key] = value

    def __getitem__(self, name: str) -> str:
        return self._values[name.lower()]

    def get_all(self, name: str) -> list[str]:
        """Each value of a header that appears more than once, in order; empty if it is absent."""
        return list(self._all.get(name.lower(), ()))

    def without(self, *names: str) -> Headers:
        """A copy without the headers named."""
        dropped = {name.lower() for name in names}
        return Headers(
            (name, value)
            for name, values in self._all.items()
            if name not in dropped
            for value in values
        )

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"Headers({list(self)!r})"


class _UNSET:
    """Stands for a body that is not parsed yet. A class is still itself in a copy or a pickle."""


@dataclass(slots=True)
class Response:
    """One HTTP response.

    ``request`` is the request as the platform code made it, without the
    credentials that were added for sending. ``credentials_sent`` is true
    when the client added its credentials to the request that got this
    response.

    Its ``repr`` has the size of the content and the names of the headers, since
    either can hold a token.
    """

    status: int
    headers: Headers
    content: bytes
    request: Request
    credentials_sent: bool = field(default=False, kw_only=True)
    _json: Any = field(default=_UNSET, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.headers, Headers):
            self.headers = Headers(self.headers)

    def __repr__(self) -> str:
        return (
            f"Response(status={self.status!r}, headers={list(self.headers)!r}, "
            f"content=<{len(self.content)} bytes>, request={self.request!r}, "
            f"credentials_sent={self.credentials_sent!r})"
        )

    def __getstate__(self) -> tuple[Any, dict[str, Any]]:
        # A copy or a pickle parses the body again.
        attributes, slots = cast("tuple[Any, dict[str, Any]]", object.__getstate__(self))
        return attributes, {**slots, "_json": _UNSET}

    @property
    def ok(self) -> bool:
        """Whether the status is 2xx."""
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        """The body decoded as UTF-8."""
        return self.content.decode("utf-8", errors="replace")

    def _preview(self) -> str:
        """The start of the body for an error message, without the credentials of the client.

        They are hidden first, since the cut could leave part of one.
        """
        return self.request._redactor.text(self.text.strip())[:200]

    def json(self) -> Any:
        """The body parsed as JSON.

        :raises ResponseError: If the body is not valid JSON.
        """
        if self._json is _UNSET:
            try:
                self._json = jsonlib.loads(self.content)
            except ValueError as exc:
                raise ResponseError(
                    f"expected JSON but got: {self._preview()!r}", response=self
                ) from exc
        return self._json

    def need(self, path: str) -> Any:
        """The value at ``path`` in the JSON body, which the client cannot do without.

        ``path`` is keys separated by dots, with numbers for positions in
        lists, such as ``"data.user.posts.0.id"``. Reading what pagination
        depends on this way turns a response that has changed shape into an
        error, where ``.get()`` would quietly end the results early.

        :raises SchemaError: If a key on the way is missing, or a value on
            the way is ``null`` or not an object or list. The last key may
            hold ``null``, which comes back as ``None``.
        :raises ResponseError: If the body is not JSON.
        """
        value = self.json()
        walked: list[str] = []
        for key in path.split("."):
            if isinstance(value, dict) and key in value:
                value = value[key]
            elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
                value = value[int(key)]
            else:
                where = ".".join(walked) or "the body"
                found = "null" if value is None else type(value).__name__
                if isinstance(value, (dict, list)):
                    problem = f"{where} has no {key!r}"
                else:
                    problem = f"{where} is {found}"
                raise SchemaError(f"the response has no {path!r}: {problem}", response=self)
            walked.append(key)
        return value

    def json_or_none(self) -> Any:
        """The body parsed as JSON, or ``None`` if it is not JSON."""
        try:
            return self.json()
        except ResponseError:
            return None


@dataclass(frozen=True, slots=True)
class Send:
    """Effect: send this request (credentials included) and give back the response."""

    request: Request


@dataclass(frozen=True, slots=True)
class Sleep:
    """Effect: wait this many seconds."""

    seconds: float
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Call:
    """Effect: call a function that blocks, and give back what it returns.

    For work that is not an HTTP request, such as starting another program
    or a browser to set up a session. The synchronous driver calls it in
    place; the asynchronous one runs it in a worker thread, so that other
    queries go on meanwhile. An exception it raises is raised where the
    effect was yielded, a StopIteration as a RuntimeError. A function that
    the asynchronous driver started runs to its end even if the query is
    cancelled.
    """

    function: Callable[[], Any]
    reason: str = ""


#: What generators that send requests yield. Annotate a generator that uses
#: ``yield from client._exchange(...)`` as ``Generator[Effect, Any, ...]``.
Effect: TypeAlias = Send | Sleep | Call
