"""Tools for testing code that uses socialreaper, and socialreaper itself.

* :class:`MockTransport` answers requests from a function or a list of canned
  responses.
* :class:`Cassette` with :class:`RecordingTransport` and
  :class:`ReplayTransport` records real API exchanges to a JSON file, with
  credentials scrubbed, and replays them offline. :class:`Anonymiser`
  replaces the members of the public in a recording with stand-ins.
* :func:`instant` makes a client's waits return immediately.

All transports here work for both synchronous and asynchronous use.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from .http import CREDENTIAL_PARAMS, Headers, Request, Response
from .retry import Retry
from .transport import AsyncTransport, Transport, TransportError

if TYPE_CHECKING:
    import os

    from .client import Client

__all__ = [
    "REDACTED",
    "Anonymiser",
    "Cassette",
    "CassetteMismatch",
    "FakeClock",
    "MockTransport",
    "RecordingTransport",
    "ReplayTransport",
    "Rule",
    "Scrubber",
    "instant",
    "json_response",
]

REDACTED = "REDACTED"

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

_SENSITIVE_NAMES = frozenset(
    {
        "access_token",
        "accessjwt",
        "api_key",
        "apikey",
        "app_password",
        "appsecret_proof",
        "authorization",
        "client_id",
        "client-id",
        "client_secret",
        "cookie",
        "id_token",
        "input_token",
        "key",
        "password",
        "proxy-authorization",
        "refresh_token",
        "refreshjwt",
        "secret",
        "set-cookie",
        "sig",
        "signature",
        "token",
        "x-api-key",
    }
)

_KEPT_RESPONSE_HEADERS = re.compile(
    r"content-type|link|retry-after|deprecation|sunset|x-poll-interval"
    r"|.*rate-?limit.*|.*usage.*|.*quota.*|.*backoff.*|.*api-version.*"
)

_URL_SECRET = re.compile(
    rf"(?i)\b({'|'.join(map(re.escape, sorted(CREDENTIAL_PARAMS)))})=([^&\"'\s\\]+)"
)


class Scrubber:
    """Removes credentials from recorded requests and responses.

    Three rules apply, to both sides of an exchange: values of parameters,
    headers and JSON keys whose name is sensitive (``access_token``,
    ``Authorization``, ...) are replaced; so is every occurrence of each
    string in ``secrets``; and so are ``access_token=...`` style pairs inside
    any text, which is how "next page" URLs leak tokens.
    """

    def __init__(
        self,
        secrets: Iterable[str] = (),
        names: Iterable[str] = (),
        more: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        self.secrets = sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True)
        self.names = _SENSITIVE_NAMES | {name.lower() for name in names}
        #: Called each time for secrets that only exist once requests have
        #: run, such as a token a client fetched: pass ``client._auth.secrets``.
        self.more = more

    def _all_secrets(self) -> list[str]:
        if self.more is None:
            return self.secrets
        found = {s for s in self.more() if s and len(s) >= 4} | set(self.secrets)
        return sorted(found, key=len, reverse=True)

    def text(self, value: str) -> str:
        for secret in self._all_secrets():
            value = value.replace(secret, REDACTED)
        return _URL_SECRET.sub(lambda match: f"{match.group(1)}={REDACTED}", value)

    def value(self, value: Any, name: str | None = None) -> Any:
        if name is not None and name.lower() in self.names and value not in (None, ""):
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
        *,
        anonymised: bool = False,
    ) -> None:
        self.path = Path(path)
        self.interactions: list[dict[str, Any]] = list(interactions)
        #: Free text kept in the file, such as why a cassette was written by
        #: hand instead of recorded. Recording again starts without it.
        self.note = note
        #: Whether an :class:`Anonymiser` has been applied.
        self.anonymised = anonymised

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> Cassette:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            path,
            data.get("interactions", []),
            data.get("note", ""),
            anonymised=bool(data.get("anonymised")),
        )

    def save(self) -> None:
        """Write the file, through a temporary file so that a failure keeps the old one."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {"version": self.VERSION, "interactions": self.interactions}
        if self.note:
            data["note"] = self.note
        if self.anonymised:
            data["anonymised"] = True
        try:
            content = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True).encode()
        except UnicodeEncodeError:
            # Half of a surrogate pair, as an API sends when it cuts text off
            # in the middle of an emoji, has no UTF-8 form. JSON escapes keep
            # it exactly.
            content = json.dumps(data, indent=2, sort_keys=True).encode()
        temporary = self.path.with_name(f".{self.path.name}.tmp")
        try:
            temporary.write_bytes(content + b"\n")
            temporary.replace(self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


# -- anonymising ---------------------------------------------------------------

_WORDS = ("lorem", "ipsum", "dolor", "sit", "amet", "elit", "sed", "do", "tempor", "magna")

# Not git@host:owner/repo, which is an address of a repository.
_EMBEDDED_EMAIL = re.compile(
    r"[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-]|\.[A-Za-z0-9]|:)"
)

_TOKEN_SPLIT = re.compile(r"[/?&=,;:\s]+")


@dataclass(frozen=True)
class Rule:
    """One kind of object, in recorded responses, that belongs to a person.

    ``match`` picks the objects out: it is called with every JSON object in
    every response. The other fields are dotted paths inside a matched object
    (``"snippet.authorDisplayName"``); a path that crosses a list applies to
    each element.

    :ivar match: Whether an object is of this kind.
    :ivar ids: Identifiers. Each is swapped for a stand-in of the same form
        everywhere in the cassette, requests and headers included, so that
        follow-up requests still match on replay. A lower-case copy of an id
        is swapped too.
    :ivar handles: Usernames and handles, replaced by ``user`` and a short
        hash. A leading ``@`` and a server (``@host``, or the last two labels
        of a domain handle such as ``.bsky.social``) are kept. Handles that
        appear elsewhere, as in request paths, belong in ``ids`` as well.
    :ivar names: Display names, replaced by ``Person`` and a short hash.
    :ivar text: Free text written by the person, replaced by filler words.
    :ivar urls: Links to the person or their content, and their images:
        replaced by a link on example.com that keeps the file extension.
    :ivar clear: Fields emptied whatever they hold.
    :ivar owner: Path to the person who wrote this object, as an object or an
        id. The object is kept unchanged when its owner is kept.
    :ivar trim: Lists to cut down to the given length, kept or not, for
        endpoints without a page size.
    """

    match: Callable[[Mapping[str, Any]], bool]
    ids: Sequence[str] = ()
    handles: Sequence[str] = ()
    names: Sequence[str] = ()
    text: Sequence[str] = ()
    urls: Sequence[str] = ()
    clear: Sequence[str] = ()
    owner: str | None = None
    trim: Mapping[str, int] = field(default_factory=dict)


class Anonymiser:
    """Replaces the members of the public in a cassette with stand-ins.

    Recordings of comments, replies, followers and search results name people
    who have nothing to do with the test. The :class:`Rule` objects say what
    their accounts and posts look like; the anonymiser swaps their ids,
    handles, names, text and links for stand-ins derived from a hash of the
    real value, so recording again gives the same stand-ins for the same
    people. Email addresses inside longer text are replaced too.

    An object is kept as it is when the test asked for it: when one of its ids
    or handles appears in a request before any response contained it, or is
    in ``keep``. The owner of a kept object is kept too, so a test that starts
    from an official account still sees that account's own posts.
    """

    def __init__(self, *rules: Rule, keep: Iterable[str] = ()) -> None:
        self.rules = rules
        self.keep = {_normal(value) for value in keep}

    def cassette(self, cassette: Cassette) -> None:
        """Anonymise a cassette in place and mark it as done."""
        bodies = [
            interaction["response"]["json"]
            for interaction in cassette.interactions
            if "json" in interaction["response"]
        ]
        keep = self.keep | _asked_for(cassette.interactions)
        self._settle(bodies, keep)
        swaps: dict[str, str] = {}
        numbers: dict[int, int] = {}
        for body in bodies:
            self._walk(body, keep, swaps, numbers)
        for interaction in cassette.interactions:
            _swap_all(interaction, swaps, numbers)
            response = interaction["response"]
            if "json" in response:
                response["json"] = _scrub_emails(response["json"])
        cassette.anonymised = True

    def _rule(self, item: Mapping[str, Any]) -> Rule | None:
        for rule in self.rules:
            if rule.match(item):
                return rule
        return None

    def _identity(self, item: Mapping[str, Any], rule: Rule) -> set[str]:
        values = {_normal(v) for path in (*rule.ids, *rule.handles) for v in _values(item, path)}
        return {value for value in values if value}

    def _owner(self, item: Mapping[str, Any], rule: Rule) -> set[str]:
        if rule.owner is None:
            return set()
        found: set[str] = set()
        for owner in _values(item, rule.owner):
            if isinstance(owner, Mapping):
                owner_rule = self._rule(owner)
                if owner_rule is not None:
                    found |= self._identity(owner, owner_rule)
            elif owner is not None:
                found.add(_normal(owner))
        return found

    def _kept(self, item: Mapping[str, Any], rule: Rule, keep: set[str]) -> bool:
        return bool((self._identity(item, rule) | self._owner(item, rule)) & keep)

    def _settle(self, bodies: list[Any], keep: set[str]) -> None:
        """Grow ``keep`` with the owners of kept objects until nothing changes."""
        while True:
            before = len(keep)
            for item in _objects(bodies):
                rule = self._rule(item)
                if rule is not None and self._kept(item, rule, keep):
                    keep |= self._identity(item, rule) | self._owner(item, rule)
            if len(keep) == before:
                return

    def _walk(
        self, value: Any, keep: set[str], swaps: dict[str, str], numbers: dict[int, int]
    ) -> None:
        if isinstance(value, list):
            for item in value:
                self._walk(item, keep, swaps, numbers)
            return
        if not isinstance(value, dict):
            return
        rule = self._rule(value)
        if rule is not None:
            for path, size in rule.trim.items():
                _replace(value, path, lambda v, size=size: v[:size] if isinstance(v, list) else v)
            if not self._kept(value, rule, keep):
                self._anonymise(value, rule, swaps, numbers)
        for item in value.values():
            self._walk(item, keep, swaps, numbers)

    def _anonymise(
        self, item: dict[str, Any], rule: Rule, swaps: dict[str, str], numbers: dict[int, int]
    ) -> None:
        for path in rule.ids:
            for value in _values(item, path):
                if isinstance(value, bool):
                    continue
                # The same id can be a number in one place and a string in
                # another, so a numeric id is swapped in both forms.
                if isinstance(value, int):
                    numbers[value] = _fake_number(value)
                    if value >= 10:
                        swaps[str(value)] = str(numbers[value])
                elif isinstance(value, str) and len(value) >= 2:
                    swaps[value] = _fake_id(value)
                    if value.isdigit() and not value.startswith("0"):
                        numbers[int(value)] = int(swaps[value])
                    # A login is often repeated in lower case, as in a repository's name.
                    if value.lower() != value and len(value) >= 4:
                        swaps.setdefault(value.lower(), swaps[value].lower())
        for paths, fake in (
            (rule.handles, _fake_handle),
            (rule.names, _fake_name),
            (rule.text, _fake_text),
            (rule.urls, _fake_url),
        ):
            for path in paths:
                _replace(item, path, lambda v, fake=fake: _each_string(v, fake))
        for path in rule.clear:
            _replace(item, path, _empty)


def _normal(value: Any) -> str:
    return str(value).strip().lstrip("@").lower()


def _digest(value: str, kind: str) -> str:
    return hashlib.sha256(f"socialreaper:{kind}:{value}".encode(errors="surrogatepass")).hexdigest()


def _fake_id(value: str) -> str:
    """A stand-in with the same length, character classes and ``scheme:`` prefix."""
    prefix, _, rest = value.rpartition(":")
    if prefix:
        prefix += ":"
    stream = iter(int(digit, 16) for digit in _digest(value, "id") * 4)
    out = []
    for position, char in enumerate(rest):
        if char.isdigit():
            digit = next(stream) % 10
            if position == 0 and digit == 0 and char != "0":
                digit = 1
            out.append(str(digit))
        elif "a" <= char <= "z":
            out.append(chr(ord("a") + next(stream) % 26))
        elif "A" <= char <= "Z":
            out.append(chr(ord("A") + next(stream) % 26))
        else:
            out.append(char)
    return prefix + "".join(out)


def _fake_number(value: int) -> int:
    return int(_fake_id(str(value))) if value >= 0 else value


def _fake_handle(value: str) -> str:
    """A stand-in that keeps a handle's server or domain, and nothing of the name.

    ``user@host`` keeps ``@host``; a domain handle such as
    ``first.last.bsky.social`` keeps its last two labels; ``@first.last``
    keeps nothing.
    """
    at = "@" if value.startswith("@") else ""
    body = value[len(at) :]
    local, sep, domain = body.partition("@")
    if not sep:
        labels = body.split(".")
        local, sep, domain = body, "", ""
        if len(labels) >= 3:
            sep, domain = ".", ".".join(labels[-2:])
    return f"{at}user{_digest(local.lower(), 'handle')[:6]}{sep}{domain}"


def _fake_name(value: str) -> str:
    return f"Person {_digest(value, 'name')[:4]}"


def _fake_text(value: str) -> str:
    digest = _digest(value, "text")
    count = max(1, min(40, len(value.split())))
    words = [_WORDS[int(digest[i % 64 : i % 64 + 2], 16) % len(_WORDS)] for i in range(count)]
    text = " ".join(words).capitalize() + "."
    return f"<p>{text}</p>" if value.lstrip().startswith("<") else text


def _each_string(value: Any, fake: Callable[[str], str]) -> Any:
    """``fake`` applied to a string, or to each string in a list."""
    if isinstance(value, str):
        return fake(value) if value else value
    if isinstance(value, list):
        return [_each_string(element, fake) for element in value]
    return value


def _fake_url(value: str) -> str:
    """A stand-in on example.com, since a host can name a person or a place too."""
    parts = urlsplit(value)
    scheme = parts.scheme or "https"
    name = parts.path.rsplit("/", 1)[-1]
    suffix = name[name.rfind(".") :] if "." in name and len(name) - name.rfind(".") <= 5 else ""
    return f"{scheme}://example.com/anonymised/{_digest(value, 'url')[:12]}{suffix}"


def _empty(value: Any) -> Any:
    if isinstance(value, list):
        return []
    if isinstance(value, dict):
        return {}
    if isinstance(value, str):
        return ""
    return None


def _values(item: Any, path: str) -> list[Any]:
    """Every value at a dotted path, fanning out over lists."""
    found: list[Any] = []

    def visit(value: Any, keys: list[str]) -> None:
        if isinstance(value, list):
            for element in value:
                visit(element, keys)
        elif not keys:
            found.append(value)
        elif isinstance(value, Mapping) and keys[0] in value:
            visit(value[keys[0]], keys[1:])

    visit(item, path.split("."))
    return found


def _replace(item: Any, path: str, change: Callable[[Any], Any]) -> None:
    """Apply ``change`` to every value at a dotted path, in place."""

    def visit(value: Any, keys: list[str]) -> None:
        if isinstance(value, list):
            for element in value:
                visit(element, keys)
        elif isinstance(value, dict) and keys and keys[0] in value:
            if len(keys) == 1:
                value[keys[0]] = change(value[keys[0]])
            else:
                visit(value[keys[0]], keys[1:])

    visit(item, path.split("."))


def _objects(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _objects(item)
    elif isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _objects(item)


def _asked_for(interactions: Sequence[Mapping[str, Any]]) -> set[str]:
    """Values the test put in its requests before any response mentioned them."""
    seen = ""
    asked: set[str] = set()
    for interaction in interactions:
        request = interaction["request"]
        words: list[str] = []
        path = urlsplit(request["url"]).path
        for segment in path.split("/"):
            words += [segment, segment.rsplit(".", 1)[0]]
        for value in _strings(request.get("params")) + _strings(request.get("json")):
            words += [value, *_TOKEN_SPLIT.split(value)]
        for word in words:
            if len(word) >= 2 and word not in seen:
                asked.add(_normal(word))
        seen += json.dumps(interaction["response"], ensure_ascii=False)
    return asked


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)]
    return []


def _swap_all(value: Any, swaps: Mapping[str, str], numbers: Mapping[int, int]) -> Any:
    """Swap ids everywhere inside ``value`` (in place for containers)."""
    if not swaps and not numbers:
        return value
    pattern = _swap_pattern(swaps, numbers)

    def swap_text(text: str) -> str:
        if text in swaps:
            return swaps[text]
        if pattern is None:
            return text
        return pattern.sub(lambda m: swaps.get(m.group(0)) or str(numbers[int(m.group(0))]), text)

    def visit(item: Any) -> Any:
        if isinstance(item, str):
            return swap_text(item)
        if isinstance(item, bool):
            return item
        if isinstance(item, int):
            return numbers.get(item, item)
        if isinstance(item, list):
            item[:] = [visit(element) for element in item]
        elif isinstance(item, dict):
            for key in list(item):
                item[key] = visit(item[key])
        return item

    return visit(value)


def _swap_pattern(swaps: Mapping[str, str], numbers: Mapping[int, int]) -> re.Pattern[str] | None:
    words = [w for w in swaps if len(w) >= 4] + [str(n) for n in numbers if len(str(n)) >= 4]
    if not words:
        return None
    alternatives = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])")


def _scrub_emails(value: Any) -> Any:
    if isinstance(value, str):
        if _EMBEDDED_EMAIL.fullmatch(value.strip()):
            return value
        return _EMBEDDED_EMAIL.sub("someone@example.com", value)
    if isinstance(value, list):
        return [_scrub_emails(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_emails(item) for key, item in value.items()}
    return value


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
