"""Keeping the credentials that a client holds out of what is printed and saved.

A credential is known by its value, which the auth of the client gives. The
:class:`Redactor` of the client replaces it in the text of errors, requests and
responses and in the log of httpx2, and leaves it out of checkpoints and of
requests to other hosts. A credential that a caller puts into a request is not
known, and shows like any other value.

``tests/test_redact.py`` goes over all of those places for every way to give a
client a credential.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextvars import ContextVar
from typing import Any
from urllib.parse import quote, quote_plus, unquote_plus

REDACTED = "REDACTED"

_TAKEN_OUT: Any = object()

_PLAIN = re.compile(r"[A-Za-z0-9_.~-]*")

#: What an HTTP library leaves as it is in a URL that it was given.
_KEPT_IN_URLS = "!$&'()*+,;=:@/?[]|\\^`{}~"


def _forms(secret: str) -> Iterator[str]:
    """``secret`` as it can look in a text: as it is, in a ``repr``, in JSON and in a URL."""
    if _PLAIN.fullmatch(secret):
        yield secret
        return
    # A + that an API puts into a link without encoding it reads as a space.
    for value in {secret, secret.strip(), unquote_plus(secret)}:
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


class Redactor:
    """What one client keeps out of what it prints and saves.

    :param held: Gives the credentials that the client holds at the moment.
    :param names: The names of the parameters that the client's auth adds.
    """

    __slots__ = ("_held", "_names")

    def __init__(
        self, held: Callable[[], Iterable[Any]] = tuple, names: Iterable[str] = ()
    ) -> None:
        self._held = held
        self._names = frozenset(names)

    def text(self, text: str) -> str:
        """``text`` with the credentials that the client holds replaced."""
        return without_secrets(text, self._held())

    def hidden(self, value: Any) -> Any:
        """``value`` with :meth:`text` applied to each text in it, at any depth."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {name: self.hidden(item) for name, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.hidden(item) for item in value]
        return value

    def without_held(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        """``fields`` for another host, without each value that has a credential in it.

        It is taken out at any depth, whatever its name is.
        """
        found = {name: self._without_held(value) for name, value in fields.items()}
        return {name: value for name, value in found.items() if value is not _TAKEN_OUT}

    def _without_held(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return self.without_held(value)
        if isinstance(value, (list, tuple)):
            items = [self._without_held(item) for item in value]
            left = [item for item in items if item is not _TAKEN_OUT]
            return left if left or not items else _TAKEN_OUT
        text = str(value)
        return value if self.text(text) == text else _TAKEN_OUT

    def kept(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """``values``, such as parameters, without the credentials of the client, for a checkpoint.

        What the auth adds goes by its name, since the value may have been renewed. A
        credential shorter than eight characters stays. It could be a cookie that is the
        same as the number of a page, or as a part of a cursor.
        """
        held = [text for text in self._held() if isinstance(text, str) and len(text) >= 8]
        return {
            name: value
            for name, value in values.items()
            if name not in self._names
            and not any(without_secrets(text, held) != text for text in _strings(value))
        }

    def lost(self, values: Mapping[str, Any], first: Mapping[str, Any]) -> list[str]:
        """The names in ``values`` that :meth:`kept` leaves out and nothing gives back.

        That is a value with a credential as a part of it, such as a cursor. The auth adds
        one that is a credential and no more, and ``first``, the fields of the first
        request, has what the caller gave.
        """
        kept, held = self.kept(values), set(self._held())
        return [
            name
            for name, value in values.items()
            if name not in kept
            and name not in self._names
            and value != first.get(name)
            and str(value) not in held
        ]

    @contextlib.contextmanager
    def active(self) -> Generator[None]:
        """Hide the same in what httpx2 logs meanwhile."""
        before = _active.set(self)
        try:
            yield
        finally:
            # A coroutine that nobody awaits any more can be closed from another context.
            with contextlib.suppress(ValueError):
                _active.reset(before)


def _strings(value: Any) -> Iterator[str]:
    """Each text and number in ``value``, as text."""
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


#: Hides nothing, for a request that no client has sent.
NOTHING = Redactor()

_active: ContextVar[Redactor] = ContextVar("socialreaper_redactor", default=NOTHING)


def active() -> Redactor:
    """The redactor of the client that is sending a request, or :data:`NOTHING`."""
    return _active.get()
