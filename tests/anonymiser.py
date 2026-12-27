"""Stand-ins for the people in recorded API responses.

A recording never leaves the machine that made it (see "Tests" in
docs/development/index.md). It still names people who have nothing to do with
the test, so each platform's tests hold an ``ANONYMISE``, an
:class:`Anonymiser` that a recording goes through before it is saved.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from socialreaper.testing import Cassette

_WORDS = ("lorem", "ipsum", "dolor", "sit", "amet", "elit", "sed", "do", "tempor", "magna")

# Not git@host:owner/repo, which is an address of a repository.
_EMBEDDED_EMAIL = re.compile(
    r"[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-]|\.[A-Za-z0-9]|:)"
)

_TOKEN_SPLIT = re.compile(r"[/?&=,;:\s]+")


class Recording(Cassette):
    """A cassette whose file says whether an :class:`Anonymiser` has been applied."""

    anonymised = False

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> Recording:
        recording = super().load(path)
        data = json.loads(recording.path.read_text(encoding="utf-8"))
        recording.anonymised = bool(data.get("anonymised"))
        return recording

    def _data(self) -> dict[str, Any]:
        data = super()._data()
        return {**data, "anonymised": True} if self.anonymised else data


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

    def cassette(self, cassette: Recording) -> None:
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
