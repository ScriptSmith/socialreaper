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

import json as jsonlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode

from .exceptions import ResponseError

__all__ = ["Headers", "Request", "Response", "Send", "Sleep"]

Params = Mapping[str, Any]

#: Query parameters whose values are credentials, in any case. Their values
#: are hidden wherever a request is described, in case a caller puts one there.
CREDENTIAL_PARAMS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "appsecret_proof",
        "client_secret",
        "input_token",
        "key",
        "sig",
        "signature",
        "token",
    }
)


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
    string. The fragment is dropped, since it never reaches the server.
    """

    method: str
    url: str
    params: Params = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    json: Any = None
    data: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "method", self.method.upper())
        params = clean_params(self.params)
        url, found = split_query(self.url)
        if url != self.url:
            object.__setattr__(self, "url", url)
            params = {**found, **params}
        object.__setattr__(self, "params", params)
        object.__setattr__(self, "headers", dict(self.headers))
        if self.data is not None:
            object.__setattr__(self, "data", clean_params(self.data))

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
        return Request(**values)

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

    def describe(self) -> str:
        """``METHOD url?query`` for messages and logs, with credentials in the query hidden."""
        shown = {
            name: "REDACTED" if name.lower() in CREDENTIAL_PARAMS else value
            for name, value in self.params.items()
        }
        query = urlencode(shown, doseq=True)
        return f"{self.method} {self.url}{'?' + query if query else ''}"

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

    A header that appears more than once is joined with ``", "``.
    """

    __slots__ = ("_values",)

    def __init__(self, items: Mapping[str, str] | Iterable[tuple[str, str]] = ()) -> None:
        self._values: dict[str, str] = {}
        pairs = cast("Mapping[str, str]", items).items() if isinstance(items, Mapping) else items
        for name, value in pairs:
            self._add(name, value)

    def _add(self, name: str, value: str) -> None:
        key = name.lower()
        if key in self._values:
            self._values[key] = f"{self._values[key]}, {value}"
        else:
            self._values[key] = value

    def __getitem__(self, name: str) -> str:
        return self._values[name.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"Headers({self._values!r})"


_UNSET: Any = object()


@dataclass(slots=True)
class Response:
    """One HTTP response.

    ``request`` is the request as the platform code made it, without the
    credentials that were added for sending.
    """

    status: int
    headers: Headers
    content: bytes
    request: Request
    _json: Any = field(default=_UNSET, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.headers, Headers):
            self.headers = Headers(self.headers)

    @property
    def ok(self) -> bool:
        """Whether the status is 2xx."""
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        """The body decoded as UTF-8."""
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """The body parsed as JSON.

        :raises ResponseError: If the body is not valid JSON.
        """
        if self._json is _UNSET:
            try:
                self._json = jsonlib.loads(self.content)
            except ValueError as exc:
                preview = self.text[:200]
                raise ResponseError(f"expected JSON but got: {preview!r}", response=self) from exc
        return self._json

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
