"""Tools for testing code that uses socialreaper, and socialreaper itself.

* :class:`MockTransport` answers requests from a function or a list of canned
  responses.
* :class:`Cassette` with :class:`RecordingTransport` and
  :class:`ReplayTransport` records real API exchanges to a JSON file, with
  credentials scrubbed, and replays them offline.
* :func:`instant` makes a client's waits return immediately.

All transports here work for both synchronous and asynchronous use.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote_plus, urlsplit

from .files import replacing
from .http import Headers, Request, Response
from .redact import REDACTED, without_secrets
from .retry import Retry
from .transport import AsyncTransport, Transport, TransportError

if TYPE_CHECKING:
    import os

    from .client import Client

__all__ = [
    "REDACTED",
    "Cassette",
    "CassetteMismatch",
    "FakeClock",
    "MockTransport",
    "RecordingTransport",
    "ReplayTransport",
    "Scrubber",
    "instant",
    "json_response",
]

Handler = Callable[[Request], "Response | TransportError"]


def json_response(
    data: Any = None,
    status: int = 200,
    headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    *,
    text: str | None = None,
) -> Response:
    """Build a response for a mock, from JSON data or from raw text.

    :param headers: A mapping, or pairs for a header that appears more than
        once, such as ``[("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]``.
    """
    if text is not None:
        content = text.encode()
        content_type = "text/plain"
    else:
        content = json.dumps(data).encode()
        content_type = "application/json"
    given = Headers(headers or {})
    pairs = [(name, value) for name in given for value in given.get_all(name)]
    if "content-type" not in given:
        pairs.insert(0, ("content-type", content_type))
    return Response(status, Headers(pairs), content, Request("GET", "mock://"))


class MockTransport:
    """Answers requests without any network.

    Give it a function from :class:`~socialreaper.http.Request` to
    :class:`~socialreaper.http.Response`, or a list of responses to hand out
    in order. An item (or return value) that is a
    :class:`~socialreaper.transport.TransportError` is raised instead, to
    simulate a network failure. Every request received, credentials included,
    is kept in :attr:`requests`.
    """

    def __init__(self, responses: Handler | Iterable[Response | TransportError]) -> None:
        self.requests: list[Request] = []
        self._handler: Handler | None = None
        self._queue: list[Response | TransportError] = []
        if callable(responses):
            self._handler = cast("Handler", responses)
        else:
            self._queue = list(responses)

    def _answer(self, request: Request) -> Response:
        self.requests.append(request)
        if self._handler is not None:
            result = self._handler(request)
        elif self._queue:
            result = self._queue.pop(0)
        else:
            raise AssertionError(f"MockTransport has no response left for {request.describe()}")
        if isinstance(result, TransportError):
            raise result
        return Response(result.status, result.headers, result.content, request)

    def send(self, request: Request) -> Response:
        return self._answer(request)

    async def asend(self, request: Request) -> Response:
        return self._answer(request)

    def close(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class FakeClock:
    """A clock that only moves when something sleeps. See :func:`instant`."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start
        #: Every wait the client asked for, in seconds.
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def asleep(self, seconds: float) -> None:
        self.sleep(seconds)
        # A real wait lets other tasks run, and one may be what this task waits for.
        await asyncio.sleep(0)


def instant(client: Client, start: float = 1_000_000.0) -> FakeClock:
    """Make a client's waits instantaneous, and its retry waits predictable.

    Returns the :class:`FakeClock` that now runs the client, which records
    every wait in ``sleeps``. Replaying recorded responses, start it at the
    real time, so that reset times in the recordings lie in the past.
    """
    clock = FakeClock(start)
    client._clock = clock.time
    client._time = clock.time
    client._sleep = clock.sleep
    client._asleep = clock.asleep
    if isinstance(client.retry, Retry):
        client.retry = replace(client.retry, jitter=False)
    return clock


# -- recording and replaying ---------------------------------------------------

_KEPT_RESPONSE_HEADERS = re.compile(
    r"content-type|link|retry-after|deprecation|sunset|x-poll-interval"
    r"|.*rate-?limit.*|.*usage.*|.*quota.*|.*backoff.*|.*api-version.*"
)


# Endings of names whose values are credentials, such as ``X-Goog-Api-Key`` and
# ``my_api_key``. A plain ``_token`` is not one of them, since ``page_token`` and
# ``next_token`` say where a page is.
_CREDENTIAL_ENDINGS = (
    "_id_token",
    "access_key",
    "access_token",
    "accesstoken",
    "api_key",
    "api_token",
    "apikey",
    "app_secret",
    "auth_key",
    "auth_token",
    "authtoken",
    "client_secret",
    "consumer_secret",
    "csrf_token",
    "csrftoken",
    "password",
    "refresh_token",
    "security_token",
    "session_token",
    "subscription_key",
    "token_secret",
    "xsrf_token",
)

# Names of parameters, headers and fields of a body whose values are credentials,
# as _words() writes them.
_CREDENTIAL_NAMES = frozenset(
    {
        *(ending.strip("_") for ending in _CREDENTIAL_ENDINGS),
        "access_jwt",
        "accessjwt",
        "appsecret_proof",
        "authorization",
        "cookie",
        "input_token",
        "key",
        "private_token",
        "proxy_authorization",
        "refresh_jwt",
        "refreshjwt",
        "secret",
        "set_cookie",
        "sig",
        "signature",
        "token",
        "x_auth",
        "x_token",
    }
)

_BETWEEN_WORDS = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[\W_]+")


def _words(name: Any) -> str:
    """``name`` in lower case with ``_`` between its words, which is how names are compared.

    ``Api-Key``, ``apiKey`` and ``API_KEY`` are all ``api_key``.
    """
    name = str(name)
    return _BETWEEN_WORDS.sub("_", name).strip("_").lower() or name.lower()


def _is_credential(name: str) -> bool:
    """Whether ``name`` is that of a credential, in any spelling."""
    name = _words(name)
    return (
        name in _CREDENTIAL_NAMES
        or name.endswith(_CREDENTIAL_ENDINGS)
        # GitHub's hide_secret is an ordinary parameter.
        or (name.startswith("x_") and name.endswith("_secret"))
    )


# Each starts at the first character of a name or a scheme only, so a long text takes no
# longer than its length.
_USERINFO = re.compile(r"(?i)(?<![a-z0-9+.-])([a-z0-9+.-]+://)[^\s/?#\"']+@")
_PAIR = re.compile(r"(?<![\w.%+$\[\]~-])([\w.%+$\[\]~-]+)=([^&?#\s\"'\\<>]+)")


class Scrubber:
    """Removes credentials from recorded requests and responses.

    Three rules apply, to both sides of an exchange: values of parameters,
    headers and JSON keys whose name is sensitive (``access_token``,
    ``Authorization``, ...) are replaced; so is every occurrence of each
    string in ``secrets``, also as it looks in a URL; and so are
    ``access_token=...`` style pairs and passwords in URLs inside any text,
    which is how "next page" URLs leak tokens.

    :param names: More names that are sensitive.
    """

    def __init__(
        self,
        secrets: Iterable[str] = (),
        names: Iterable[str] = (),
        more: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        self.secrets = sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True)
        # A client id is no secret, but it says whose app made the recording.
        self._names = {_words(name) for name in ("client_id", *names)}
        #: Called each time for secrets that only exist once requests have
        #: run, such as a token a client fetched: pass ``client._auth.secrets``.
        self.more = more

    def _hides(self, name: str) -> bool:
        return _is_credential(name) or _words(name) in self._names

    def text(self, value: str) -> str:
        value = _USERINFO.sub(rf"\1{REDACTED}@", value)
        value = _PAIR.sub(
            lambda pair: f"{pair[1]}={REDACTED}" if self._hides(unquote_plus(pair[1])) else pair[0],
            value,
        )
        return without_secrets(value, [*self.secrets, *(self.more() if self.more else ())])

    def value(self, value: Any, name: str | None = None) -> Any:
        # A flag or an empty value is no credential, whatever its name.
        if name is not None and value and value is not True and self._hides(name):
            return REDACTED
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {str(key): self.value(item, str(key)) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        return value

    def request(self, request: Request) -> dict[str, Any]:
        """The parts of a request that identify it, scrubbed. Headers are left out."""
        result: dict[str, Any] = {"method": request.method, "url": self.text(request.url)}
        if request.params:
            result["params"] = self.value(dict(request.params))
        if request.json is not None:
            result["json"] = self.value(request.json)
        if request.data is not None:
            result["data"] = self.value(dict(request.data))
        return result

    def response(self, response: Response) -> dict[str, Any]:
        headers = {
            name: self.text(value)
            for name, value in sorted(response.headers.items())
            if _KEPT_RESPONSE_HEADERS.fullmatch(name)
        }
        result: dict[str, Any] = {"status": response.status, "headers": headers}
        body = response.json_or_none() if response.content else None
        if body is not None:
            result["json"] = self.value(body)
        elif response.content:
            result["text"] = self.text(response.text)
        return result


class CassetteMismatch(AssertionError):
    """A request was made that the cassette has no recording for."""


class Cassette:
    """A file of recorded API exchanges."""

    VERSION = 1

    def __init__(
        self,
        path: str | os.PathLike[str],
        interactions: Sequence[dict[str, Any]] = (),
        note: str = "",
    ) -> None:
        self.path = Path(path)
        self.interactions: list[dict[str, Any]] = list(interactions)
        #: Free text kept in the file, such as why a cassette was written by
        #: hand instead of recorded. Recording again starts without it.
        self.note = note

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> Cassette:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(path, data.get("interactions", []), data.get("note", ""))

    def _data(self) -> dict[str, Any]:
        data: dict[str, Any] = {"version": self.VERSION, "interactions": self.interactions}
        if self.note:
            data["note"] = self.note
        return data

    def save(self) -> None:
        """Write the file, through a temporary file so that a failure keeps the old one."""
        data = self._data()
        try:
            content = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True).encode()
        except UnicodeEncodeError:
            # Half of a surrogate pair, as an API sends when it cuts text off
            # in the middle of an emoji, has no UTF-8 form. JSON escapes keep
            # it exactly.
            content = json.dumps(data, indent=2, sort_keys=True).encode()
        with replacing(self.path, "wb") as file:
            file.write(content + b"\n")


class RecordingTransport:
    """Passes requests to a real transport and records each exchange, scrubbed."""

    def __init__(
        self,
        inner: Transport | AsyncTransport,
        cassette: Cassette,
        scrubber: Scrubber | None = None,
    ) -> None:
        self.inner = inner
        self.cassette = cassette
        self.scrubber = scrubber or Scrubber()

    def _record(self, request: Request, response: Response) -> None:
        self.cassette.interactions.append(
            {
                "request": self.scrubber.request(request),
                "response": self.scrubber.response(response),
            }
        )

    def send(self, request: Request) -> Response:
        if not isinstance(self.inner, Transport):
            raise TypeError("the wrapped transport does not support synchronous use")
        response = self.inner.send(request)
        self._record(request, response)
        return response

    async def asend(self, request: Request) -> Response:
        if not isinstance(self.inner, AsyncTransport):
            raise TypeError("the wrapped transport does not support asynchronous use")
        response = await self.inner.asend(request)
        self._record(request, response)
        return response

    def close(self) -> None:
        if isinstance(self.inner, Transport):
            self.inner.close()

    async def aclose(self) -> None:
        if isinstance(self.inner, AsyncTransport):
            await self.inner.aclose()


def _same_host_and_path(recorded: str, actual: str) -> bool:
    a, b = urlsplit(recorded), urlsplit(actual)
    return (a.scheme, a.netloc.lower(), a.path) == (b.scheme, b.netloc.lower(), b.path)


class ReplayTransport:
    """Answers requests from a cassette.

    A request matches a recording when method, URL, query parameters and body
    are equal after scrubbing. Recordings of the same request are replayed in
    the order they were made, and the last one repeats.
    """

    def __init__(self, cassette: Cassette, scrubber: Scrubber | None = None) -> None:
        self.cassette = cassette
        self.scrubber = scrubber or Scrubber()
        self._used: set[int] = set()

    def _answer(self, request: Request) -> Response:
        wanted = self.scrubber.request(request)
        fallback: dict[str, Any] | None = None
        for number, interaction in enumerate(self.cassette.interactions):
            if interaction["request"] != wanted:
                continue
            if number not in self._used:
                self._used.add(number)
                return self._response(interaction["response"], request)
            fallback = interaction
        if fallback is not None:
            return self._response(fallback["response"], request)
        near = [
            json.dumps(interaction["request"], sort_keys=True)
            for interaction in self.cassette.interactions
            if _same_host_and_path(interaction["request"]["url"], wanted["url"])
        ]
        hint = "\nrecorded for that URL:\n  " + "\n  ".join(near) if near else ""
        raise CassetteMismatch(
            f"no recording in {self.cassette.path} for\n  {json.dumps(wanted, sort_keys=True)}{hint}"
            "\nrecord it again with: pytest --record"
        )

    @staticmethod
    def _response(recorded: Mapping[str, Any], request: Request) -> Response:
        if "json" in recorded:
            content = json.dumps(recorded["json"]).encode()
        else:
            content = str(recorded.get("text", "")).encode()
        return Response(
            int(recorded["status"]), Headers(recorded.get("headers", {})), content, request
        )

    def send(self, request: Request) -> Response:
        return self._answer(request)

    async def asend(self, request: Request) -> Response:
        return self._answer(request)

    def close(self) -> None:
        pass

    async def aclose(self) -> None:
        pass
