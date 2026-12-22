"""Keeping credentials out of what is printed and saved.

A credential is known by its name, such as ``access_token``, or by its value,
if the auth of a client holds it. This module has the one list of names, and
the :class:`Redactor` that goes by both. Each client has one, and gives it to
the requests it sends, so that whatever shows them later hides the same.

Everything that prints or saves what a caller or an API wrote goes through
it: the text of requests, responses and errors, the log of httpx, checkpoints,
the command line and cassettes. ``tests/test_redact.py`` goes over all of
those, for every way to give a credential.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from typing import Any
from urllib.parse import quote, quote_plus, unquote, unquote_plus

REDACTED = "REDACTED"

#: What :meth:`Redactor.without_held` gives for a value of which nothing is left.
TAKEN_OUT: Any = object()

#: Endings of names whose values are credentials, such as ``X-Goog-Api-Key`` and
#: ``my_api_key``. A plain ``_token`` is not one of them, since ``page_token`` and
#: ``next_token`` say where a page is.
CREDENTIAL_ENDINGS = (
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

#: Names of parameters, headers and fields of a body whose values are credentials,
#: as :func:`_words` writes them.
CREDENTIAL_NAMES = frozenset(
    {
        *(ending.strip("_") for ending in CREDENTIAL_ENDINGS),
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

#: Those that are also names of page cursors.
_CURSOR_NAMES = {"key", "token"}

_BETWEEN_WORDS = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[\W_]+")


def _words(name: Any) -> str:
    """``name`` in lower case with ``_`` between its words, which is how names are compared.

    ``Api-Key``, ``apiKey`` and ``API_KEY`` are all ``api_key``.
    """
    name = str(name)
    return _BETWEEN_WORDS.sub("_", name).strip("_").lower() or name.lower()


class Hidden(str):
    """``"REDACTED"`` in place of a value, with a trace that tells whether the value has changed.

    The trace is two hex digits of the value's hash. Checkpoint files keep it, so it must
    be of no use for finding out a password. It lets somebody rule out guesses, and two digits
    still leave forty of the ten thousand most common passwords. The price is that one change
    in 256 goes unnoticed. A salt would make it worse: every file with a salt of its own would
    rule out more guesses.

    :param shown: What is left of the text, if only a part of it is hidden.
    """

    trace: str

    def __new__(cls, value: Any, shown: str = REDACTED) -> Hidden:
        hidden = super().__new__(cls, shown)
        hidden.trace = hashlib.sha256(str(value).encode(errors="replace")).hexdigest()[:2]
        return hidden


# It starts at the first character of a scheme only, so a long text takes no longer than its length.
_USERINFO = re.compile(r"(?i)([\"']?)(?<![a-z0-9+.-])([a-z0-9+.-]+://)([^\s/?#]+@)")


def without_userinfo(text: str) -> str:
    """``text`` with the user name and password of each URL in it hidden.

    ``https://user:password@host/`` becomes ``https://REDACTED@host/``. A
    password can have a quote in it. Only a URL with a quote right before it
    ends at the next one of that kind, unless a backslash comes before that
    or a letter or digit after it.
    """
    return _USERINFO.sub(_hide_userinfo, text)


def _hide_userinfo(match: re.Match[str]) -> str:
    mark, scheme, rest = match.groups()
    closing = re.search(rf"(?<!\\){mark}(?!\w)", rest) if mark else None
    end = closing.start() if closing else len(rest)
    userinfo, _, host = rest[:end].rpartition("@")
    if not userinfo:
        return match[0]
    return f"{mark}{scheme}{REDACTED}@{host}{rest[end:]}"


_HOST = re.compile(r"(\s*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//)(?:([^/?#]*)@)?([^/?#]*)")


def _take_apart(url: str) -> tuple[str, str, str, str]:
    """The scheme of ``url``, the user name and password in it, its host and the rest.

    All but the last are empty for a URL without a host.
    """
    found = _HOST.match(url)
    return (found[1], found[2] or "", found[3], url[found.end() :]) if found else ("", "", "", url)


def bad_port(url: str) -> bool:
    """Whether the port in ``url`` cannot be one, as in ``https://user:pass/word@host/``.

    A ``/``, ``?`` or ``#`` in a password that is not encoded ends the host, so the start of
    the password is where the port would be.
    """
    scheme, _, host, _ = _take_apart(url)
    port = host.rpartition("]")[2].partition(":")[2]
    if not port or scheme.strip().lower() not in _WITH_PORTS:
        return False
    return not (port.isascii() and port.isdigit() and int(port[:6]) < 65536)


#: Other schemes can have anything there, such as the ``at://did:plc:...`` of Bluesky.
_WITH_PORTS = {"//", "http://", "https://", "socks5://", "socks5h://"}


def hide_url(url: str) -> str:
    """``url`` without its user name and password, and with a trace of them if it has any.

    Nothing after the scheme is left of one with a :func:`bad_port`.
    """
    scheme, userinfo, host, rest = _take_apart(url)
    if bad_port(url):
        return Hidden(url, scheme + REDACTED)
    return Hidden(userinfo, f"{scheme}{REDACTED}@{host}{rest}") if userinfo else url


def url_secrets(url: str) -> tuple[str, ...]:
    """The password in ``url``, or the user name if that is all there is, as many APIs take a key."""
    user, _, password = _take_apart(url)[1].partition(":")
    secret = password or user
    return (secret, unquote(secret)) if secret else ()


_PLAIN = re.compile(r"[A-Za-z0-9_.~-]*")

#: What an HTTP library leaves as it is in a URL that it was given.
_KEPT_IN_URLS = "!$&'()*+,;=:@/?[]|\\^`{}~"


def _forms(secret: str) -> Iterator[str]:
    """``secret`` as it can look in a text: as it is, in a ``repr``, in JSON and in a URL."""
    if _PLAIN.fullmatch(secret):
        yield secret
        return
    for value in {secret, secret.strip()}:
        yield value
        yield repr(value)[1:-1]
        yield repr(value.encode(errors="replace"))[2:-1]
        yield json.dumps(value)[1:-1]
        for quoted in (
            quote(value, safe="", errors="replace"),
            quote(value, errors="replace"),
            quote(value, safe=_KEPT_IN_URLS, errors="replace"),
            quote_plus(value, errors="replace"),
        ):
            yield quoted
            yield re.sub(r"%..", lambda code: code[0].lower(), quoted)


def without_secrets(text: str, secrets: Iterable[Any]) -> str:
    """``text`` with each secret replaced, in any of its :func:`_forms`.

    One shorter than four characters is left alone, since it would be found
    inside ordinary words.
    """
    forms = {form for secret in secrets if isinstance(secret, str) for form in _forms(secret)}
    for form in sorted((form for form in forms if len(form) >= 4), key=len, reverse=True):
        text = text.replace(form, REDACTED)
    return text


_NAMED = r"[\w.%+$\[\]~-]"
_NAME = re.compile(rf"(?<!{_NAMED})({_NAMED}+)=")

#: The value of a parameter in a URL that is part of a text. A quote ends it unless a
#: letter or digit comes next. One that starts with a quote is an attribute in HTML.
_IN_TEXT = re.compile(r"(?!\\?[\"'])(?:[^&\s\"'\\<>]|\\?[\"'](?=\w))+")
#: The same in what httpx logs, which has the URL between spaces and without quotes.
IN_LOG = re.compile(r"[^&\s]+")
_ALONE = re.compile(r"[^&]+")

#: The ``name=`` of a word on the command line.
_BEFORE_VALUE = re.compile(r"[^=:/?#]*=")


class Redactor:
    """What one client hides in what it prints and saves.

    :param names: Names of credentials beyond the common ones, such as those of the
        parameters that the client's auth adds.
    :param held: Gives the credentials that the client holds at the moment. They are
        hidden wherever they are, whatever they are called.
    """

    __slots__ = ("_held", "names")

    def __init__(
        self, names: Iterable[str] = (), held: Callable[[], Iterable[Any]] = tuple
    ) -> None:
        self.names = frozenset(map(_words, names))
        self._held = held

    def __deepcopy__(self, memo: Any) -> Redactor:
        return self

    def __reduce__(self) -> tuple[type[Redactor], tuple[list[str]]]:
        # Job queues and multiprocessing pickle errors. The credentials stay here.
        return Redactor, (sorted(self.names),)

    # -- by name ----------------------------------------------------------

    def named(self, name: Any, *, header: bool = False) -> bool:
        """Whether ``name`` is that of a credential, in any spelling.

        A name that ends in ``_secret`` is one only for a header, or if it starts
        like one: GitHub's ``hide_secret`` is an ordinary parameter.
        """
        name = _words(name)
        return (
            name in CREDENTIAL_NAMES
            or name in self.names
            or name.endswith(CREDENTIAL_ENDINGS)
            or (name.endswith("_secret") and (header or name.startswith("x_")))
        )

    def hides(self, name: Any, value: Any, *, header: bool = False) -> bool:
        """Whether ``value`` is a credential, going by its ``name``.

        ``True``, ``False``, ``None`` and an empty value are none, whatever their name.
        """
        return bool(value) and value is not True and self.named(name, header=header)

    def fields(self, values: Mapping[str, Any], *, header: bool = False) -> dict[str, Any]:
        """``values``, such as parameters or headers, with those of credentials hidden."""
        return {
            name: _hidden(value) if self.hides(name, value, header=header) else value
            for name, value in values.items()
        }

    def body(self, body: Any) -> Any:
        """``body``, JSON data or a form, with the values of credentials hidden at any depth."""
        if isinstance(body, Mapping):
            return {
                name: _hidden(value) if self.hides(name, value) else self.body(value)
                for name, value in body.items()
            }
        if isinstance(body, (list, tuple)):
            return [self.body(item) for item in body]
        return body

    def credentials(self, values: Any, *, header: bool = False) -> Iterator[str]:
        """The credentials in ``values``, such as parameters or a body, at any depth."""
        if isinstance(values, Mapping):
            for name, value in values.items():
                if self.hides(name, value, header=header):
                    yield from _strings(value)
                else:
                    yield from self.credentials(value)
        elif isinstance(values, (list, tuple)):
            for value in values:
                yield from self.credentials(value)

    # -- in a request to another host -------------------------------------

    def without_held(self, value: Any, under: str = "") -> Any:
        """``value``, such as parameters or a body, without the credentials that the client holds.

        They are taken out at any depth, under any name of a credential. What the client
        does not hold is the caller's own and stays, and so does a value whose name says
        nothing.

        :param under: The name of a credential that ``value`` is under, if there is one.
        """
        if isinstance(value, Mapping):
            fields = {
                name: self.without_held(item, str(name) if self.named(name) else under)
                for name, item in value.items()
            }
            return {name: item for name, item in fields.items() if item is not TAKEN_OUT}
        if isinstance(value, (list, tuple)):
            items = [self.without_held(item, under) for item in value]
            kept = [item for item in items if item is not TAKEN_OUT]
            return kept if kept or not items else TAKEN_OUT
        if not under or value is None or isinstance(value, bool):
            return value
        text = str(value)
        if self._can_be_cursor(under):
            # The number of a page can be the same as a cookie that says little.
            return TAKEN_OUT if len(text) >= 4 and self._holds(text) else value
        return TAKEN_OUT if self._holds(text) or self.text(text) != text else value

    def _can_be_cursor(self, name: Any) -> bool:
        """Whether the parameter ``name``, that of a credential, can be one of a page cursor too."""
        words = _words(name)
        return words in _CURSOR_NAMES and words not in self.names

    # -- in a text --------------------------------------------------------

    def text(self, text: str, *more: Any) -> str:
        """``text`` without the credentials that the client holds, and without ``more``."""
        return without_secrets(text, (*self._held(), *more))

    def links(self, text: str, value: re.Pattern[str] = _IN_TEXT) -> str:
        """The same for a text with URLs in it, whose passwords and parameters are hidden too.

        :param value: What the value of a parameter looks like in it.
        """
        text = without_userinfo(text)
        shown: list[str] = []
        done = 0
        # Goes on after the name if it is not that of a credential, since a value can be a
        # URL with parameters of its own.
        found = _NAME.search(text)
        while found:
            end = found.end()
            hidden = value.match(text, end) if self.named(unquote_plus(found[1])) else None
            if hidden:
                shown += [text[done:end], REDACTED]
                done = end = hidden.end()
            found = _NAME.search(text, end)
        return self.text("".join([*shown, text[done:]]))

    def words(self, words: Iterable[str]) -> list[str]:
        """The words of a command line without the credentials in them.

        A credential can be given as ``name=value``, inside a URL, or to a step's
        option, as in ``--api-key KEY``.
        """
        hidden: list[str] = []
        rest = iter(words)
        for word in rest:
            # What follows -- is a value, even if it looks like an option.
            value = next(rest, None) if word == "--" else None
            if value is not None:
                hidden.append(word)
                word = value
            name, separator, _ = word.partition("=")
            if "?" not in name and self.named(name.lstrip("-")):
                if separator:
                    word = f"{name}={REDACTED}"
                elif value is None and word.startswith("--") and next(rest, None) is not None:
                    hidden += [word, REDACTED]
                    continue
            given = _BEFORE_VALUE.match(word)
            start = given.end() if given else 0
            hidden.append(self.links(word[:start] + hide_url(word[start:]), _ALONE))
        return hidden

    # -- in checkpoints ---------------------------------------------------

    def withhold(self, request: Mapping[str, Any], first: Mapping[str, Any]) -> dict[str, Any]:
        """``request``, as :meth:`Request.to_dict` gives it, without its credentials.

        Checkpoints are written to files and printed. They keep the places of what is
        left out, for :func:`give_back` to fill in from the first request of the step
        as the next run builds it.

        :param first: The first request of the step in this run.
        """
        kept = copy.deepcopy(dict(request))
        first = _in_its_words(first, request)
        places = [
            [part, *place]
            for part in ("params", "headers", "json", "data")
            for place in self._places(kept.get(part), first.get(part), part)
        ]
        for *place, name in places:
            _at(kept, place)[name] = REDACTED
        scheme, userinfo, host, rest = _take_apart(kept["url"])
        if userinfo:
            kept["url"] = f"{scheme}{host}{rest}"
            places.append(["url"])
        return {**kept, "withheld": places} if places else kept

    def _places(
        self, values: Any, first: Any, part: str, place: tuple[Any, ...] = ()
    ) -> Iterator[tuple[Any, ...]]:
        """Where in ``values`` there is something to withhold: the names and positions that lead there.

        :param first: What the first request of the step has in the place of ``values``.
        :param part: The part of the request that they are in.
        """
        if isinstance(values, Mapping):
            for name, value in values.items():
                there = _at(first, [name])
                if self._withholds(name, value, there, part):
                    yield (*place, name)
                else:
                    yield from self._places(value, there, part, (*place, name))
        elif isinstance(values, (list, tuple)):
            for index, value in enumerate(values):
                yield from self._places(value, _at(first, [index]), part, (*place, index))

    def _withholds(self, name: Any, value: Any, first: Any, part: str) -> bool:
        """Whether a checkpoint leaves out ``value``.

        A parameter called ``token`` or ``key`` can be a page cursor, and so can a field of
        a body with any name. The list would start again without it, so it is left out only
        if ``first`` is the same or the client holds it. Under a name that says nothing,
        a value that the client holds is left out only if ``first`` is the same.
        """
        same = value == first
        if not self.hides(name, value, header=part == "headers"):
            return same and isinstance(value, str) and self.text(value) != value
        ambiguous = self._can_be_cursor(name) if part == "params" else part != "headers"
        return same or not ambiguous or self._holds(value)

    def _holds(self, value: Any) -> bool:
        """Whether ``value`` is a credential of the client, in any of its forms.

        A ``+`` that an API puts into a link without encoding it reads as a space.
        """
        given = [held for held in self._held() if isinstance(held, str)]
        forms = {form for held in given for form in (*_forms(held), unquote_plus(held))}
        return any(str(item) in forms for item in (value if isinstance(value, list) else [value]))

    # -- in the log of httpx ----------------------------------------------

    @contextlib.contextmanager
    def active(self) -> Generator[None]:
        """Hide the same in what httpx logs meanwhile."""
        before = _active.set(self)
        try:
            yield
        finally:
            # A coroutine that nobody awaits any more can be closed from another context.
            with contextlib.suppress(ValueError):
                _active.reset(before)


def _hidden(value: Any) -> Hidden:
    return value if isinstance(value, Hidden) else Hidden(value)


def _strings(value: Any) -> Iterator[str]:
    """Each text and number in ``value``, as text."""
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


#: Hides what goes by its name alone, for a request that no client has sent.
BY_NAME = Redactor()

_active: ContextVar[Redactor] = ContextVar("socialreaper_redactor", default=BY_NAME)


def active() -> Redactor:
    """The redactor of the client that is sending a request, or :data:`BY_NAME`."""
    return _active.get()


def give_back(saved: Mapping[str, Any], first: Mapping[str, Any]) -> dict[str, Any]:
    """The request that :meth:`Redactor.withhold` kept, with its credentials taken from ``first``.

    :param first: The first request of the step as it was built for this run. A
        credential it does not have is left out. The password of a URL goes to the
        host that ``first`` has it for and to no other.
    """
    request = copy.deepcopy(dict(saved))
    first = _in_its_words(first, request)
    for *place, name in request.pop("withheld", ()):
        if [*place, name] == ["url"]:
            scheme, _, host, rest = _take_apart(request["url"])
            its_scheme, userinfo, its_host, _ = _take_apart(first["url"])
            if userinfo and (scheme, host.lower()) == (its_scheme, its_host.lower()):
                request["url"] = f"{scheme}{userinfo}@{host}{rest}"
            continue
        value = _at(first, [*place, name])
        if value is None:
            del _at(request, place)[name]
        else:
            _at(request, place)[name] = value
    return request


def _in_its_words(first: Mapping[str, Any], request: Mapping[str, Any]) -> dict[str, Any]:
    """``first`` with its headers spelt as ``request`` spells them."""
    spelt = {name.lower(): name for name in request.get("headers", ())}
    headers = first.get("headers", {})
    return {
        **first,
        "headers": {spelt.get(name.lower(), name): value for name, value in headers.items()},
    }


def _at(body: Any, place: Sequence[Any]) -> Any:
    """What ``body`` has at ``place``, or ``None`` if there is nothing."""
    for step in place:
        if isinstance(body, Mapping):
            # JSON turns names that are numbers into strings.
            body = {str(name): value for name, value in body.items()}.get(str(step))
        elif isinstance(body, (list, tuple)) and isinstance(step, int) and step < len(body):
            body = body[step]
        else:
            return None
    return body
