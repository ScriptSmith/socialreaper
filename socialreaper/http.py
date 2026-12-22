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

import hashlib
import json as jsonlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeAlias, cast
from urllib.parse import parse_qsl, quote, urlencode

from .exceptions import ResponseError, SchemaError

__all__ = ["Call", "Effect", "Headers", "Request", "Response", "Send", "Sleep"]

Params = Mapping[str, Any]

#: Query parameters whose values are credentials, in any case. Their values
#: are hidden wherever a request is described, in case a caller puts one there.
CREDENTIAL_PARAMS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "app_password",
        "appsecret_proof",
        "client_secret",
        "id_token",
        "input_token",
        "key",
        "password",
        "refresh_token",
        "secret",
        "sig",
        "signature",
        "token",
    }
)

#: Request headers whose values are credentials, in any case. Checkpoints keep
#: a placeholder in their place, in case a caller puts one in a request. See
#: :func:`credential_header`, which also goes by how a name ends.
CREDENTIAL_HEADERS = frozenset(
    {
        "api-key",
        "apikey",
        "authorization",
        "cookie",
        "private-token",
        "proxy-authorization",
        "x-api-key",
        "x-apikey",
    }
)

#: Endings of header names whose values are credentials, such as
#: ``X-Auth-Token`` and ``X-Goog-Api-Key``. A plain ``-token`` is not one of
#: them, since some APIs send a page token in a header.
CREDENTIAL_HEADER_ENDINGS = (
    "-access-token",
    "-api-key",
    "-apikey",
    "-auth-key",
    "-auth-token",
    "-csrf-token",
    "-csrftoken",
    "-id-token",
    "-password",
    "-refresh-token",
    "-secret",
    "-security-token",
    "-session-token",
    "-xsrf-token",
)


def credential_header(name: str) -> bool:
    """Whether the value of the request header called ``name`` is a credential."""
    name = name.lower()
    return name in CREDENTIAL_HEADERS or name.endswith(CREDENTIAL_HEADER_ENDINGS)


class Hidden(str):
    """``"REDACTED"`` in place of a value, with a trace that tells whether the value has changed.

    The trace is two hex digits of the value's hash. Checkpoint files keep it, so it must
    be of no use for finding out a password. It lets somebody rule out guesses, and two digits
    still leave forty of the ten thousand most common passwords. The price is that one change
    in 256 goes unnoticed. A salt would make it worse: every file with a salt of its own would
    rule out more guesses.
    """

    trace: str

    def __new__(cls, value: Any) -> Hidden:
        hidden = super().__new__(cls, "REDACTED")
        hidden.trace = hashlib.sha256(str(value).encode(errors="replace")).hexdigest()[:2]
        return hidden


def redact_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """``params`` with the values of credentials hidden, going by their names.

    ``True`` and ``False`` are no credentials, whatever their name.
    """
    return {
        name: Hidden(value)
        if name.lower() in CREDENTIAL_PARAMS and not isinstance(value, bool)
        else value
        for name, value in params.items()
    }


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """``headers`` with the values of credentials hidden, going by their names."""
    return {
        name: Hidden(value) if credential_header(name) else value for name, value in headers.items()
    }


def credential_field(name: Any, value: Any) -> bool:
    """Whether ``value`` is a credential, as the field called ``name`` of a request's body.

    ``True``, ``False``, ``None`` and an empty value are none, whatever their name.
    """
    return bool(value) and value is not True and str(name).lower() in CREDENTIAL_PARAMS


def redact_body(body: Any) -> Any:
    """``body``, JSON data or a form, with the values of credentials hidden at any depth.

    See :func:`credential_field`.
    """
    if isinstance(body, Mapping):
        return {
            name: Hidden(value) if credential_field(name, value) else redact_body(value)
            for name, value in body.items()
        }
    if isinstance(body, (list, tuple)):
        return [redact_body(item) for item in body]
    return body


_USERINFO = re.compile(r"(?i)([\"']?)\b([a-z][a-z0-9+.-]*://)([^\s/?#]+@)")


def without_userinfo(text: str) -> str:
    """``text`` with the user name and password of each URL in it hidden.

    ``https://user:password@host/`` becomes ``https://REDACTED@host/``. A
    password can have a quote in it. Only a URL with a quote right before it
    ends at the next one of that kind, unless a backslash comes before that
    or a letter or digit after it.
    """
    return _USERINFO.sub(_hide_userinfo, text)


def _hide_userinfo(match: re.Match[str]) -> str:
    quote, scheme, rest = match.groups()
    closing = re.search(rf"(?<!\\){quote}(?!\w)", rest) if quote else None
    end = closing.start() if closing else len(rest)
    userinfo, _, host = rest[:end].rpartition("@")
    if not userinfo:
        return match[0]
    return f"{quote}{scheme}REDACTED@{host}{rest[end:]}"


def without_secrets(text: str, secrets: Iterable[str]) -> str:
    """``text`` with each secret replaced, also as it looks in a ``repr`` or in a URL.

    One shorter than four characters is left alone, since it would be found
    inside ordinary words.
    """
    forms: set[str] = set()
    for secret in secrets:
        if not isinstance(secret, str):
            continue
        for value in (secret, secret.strip()):
            forms |= {value, repr(value)[1:-1], repr(value.encode())[2:-1], quote(value, safe="")}
    for form in sorted((form for form in forms if len(form) >= 4), key=len, reverse=True):
        text = text.replace(form, "REDACTED")
    return text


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

    Its ``repr`` hides credentials in the URL, the parameters, the headers and
    the body, in case a caller puts one there.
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

    def __repr__(self) -> str:
        return (
            f"Request(method={self.method!r}, url={without_userinfo(self.url)!r}, "
            f"params={redact_params(self.params)!r}, headers={redact_headers(self.headers)!r}, "
            f"json={redact_body(self.json)!r}, data={redact_body(self.data)!r})"
        )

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

    def _secrets(self) -> list[str]:
        """The credentials that the caller put in the parameters and headers, going by their names."""
        found: list[str] = []
        for name, value in self.params.items():
            if name.lower() in CREDENTIAL_PARAMS:
                found += value if isinstance(value, list) else [value]
        for name, value in self.headers.items():
            if credential_header(name):
                # An API may repeat the token of "Bearer <token>" alone.
                found += [value, value.rpartition(" ")[2]]
        return found

    def describe(self) -> str:
        """``METHOD url?query`` for messages and logs, with credentials in the URL hidden."""
        query = urlencode(redact_params(self.params), doseq=True)
        return f"{self.method} {without_userinfo(self.url)}{'?' + query if query else ''}"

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
    ``Set-Cookie`` whose values cannot be told apart once joined.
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
        return f"Headers({self._values!r})"


class _UNSET:
    """Stands for a body that is not parsed yet. A class is still itself in a copy or a pickle."""


class Secrets:
    """The credentials that a :class:`Response` holds, to hide them in the text of its errors.

    They stay where they are: a pickle has none of them, since job queues and
    :mod:`multiprocessing` store errors that way, and neither the ``repr`` of
    this object nor :func:`dataclasses.asdict` of a response shows them.
    """

    __slots__ = ("values",)

    def __init__(self, values: Iterable[str] = ()) -> None:
        self.values = tuple(values)

    def __deepcopy__(self, memo: Any) -> Secrets:
        return self

    def __reduce__(self) -> tuple[type[Secrets], tuple[()]]:
        return Secrets, ()


@dataclass(slots=True)
class Response:
    """One HTTP response.

    ``request`` is the request as the platform code made it, without the
    credentials that were added for sending. ``credentials_sent`` is true
    when the client added its credentials to the request that got this
    response.
    """

    status: int
    headers: Headers
    content: bytes
    request: Request
    credentials_sent: bool = field(default=False, kw_only=True)
    _json: Any = field(default=_UNSET, repr=False, compare=False)
    _secrets: Secrets = field(default=Secrets(), repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.headers, Headers):
            self.headers = Headers(self.headers)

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
        """The start of the body for an error message, without credentials.

        They are hidden first, since the cut could leave part of one.
        """
        secrets = (*self._secrets.values, *self.request._secrets())
        return without_secrets(self.text.strip(), secrets)[:200]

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
