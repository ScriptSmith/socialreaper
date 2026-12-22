"""Lazy queries and the machinery that runs them.

A :class:`Query` describes what to collect. Nothing is requested until it is
iterated, with ``for`` or with ``async for``: the same object supports both.

Underneath, a query is a tree of :class:`Node` objects. Each node's
:meth:`Node.flow` is a generator that yields *effects* (:class:`Send` a
request, :class:`Sleep` for a while, :class:`Call` a function that blocks)
and receives their results, and yields
:class:`Emit` for each item it produces. Flows never do I/O themselves, so
every pagination loop, limit, retry and rate-limit wait is written once and
driven either by :func:`run_sync` or by :func:`run_async`.

Each emitted item comes with a small JSON-serialisable *checkpoint* saying
where to continue after it, which makes any query resumable. A flow that a
limit stops returns the checkpoint to continue from, so that a later run
with a higher limit can carry on; a flow that has nothing more returns
``None``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Generic, TypeAlias, TypeVar, cast

from .exceptions import (
    ApiError,
    AuthenticationError,
    BlockedError,
    ConfigurationError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    SchemaError,
)
from .http import (
    CREDENTIAL_PARAMS,
    Call,
    Effect,
    Request,
    Send,
    Sleep,
    credential_header,
)
from .transport import TransportError
from .util import check_extra_keywords, get

if TYPE_CHECKING:
    import os
    from typing import Self

    from .client import Client

__all__ = [
    "DONE",
    "AsyncQueryIterator",
    "Concat",
    "Custom",
    "Emit",
    "Ending",
    "Filtered",
    "Fixed",
    "Flow",
    "Item",
    "Limited",
    "Mapped",
    "Nested",
    "Node",
    "Page",
    "Paged",
    "Query",
    "QueryIterator",
    "SkipRule",
    "State",
    "advance",
    "run_async",
    "run_sync",
]

log = logging.getLogger("socialreaper")

#: An error class to skip, or a function that says whether to skip an error.
SkipRule = type[ApiError] | Callable[[ApiError], bool]

#: Errors that say nothing about one parent in particular.
_NEVER_SKIPPED = (AuthenticationError, RateLimitError, NetworkError, BlockedError, SchemaError)


def _skips(rules: tuple[SkipRule, ...], error: ApiError) -> bool:
    if isinstance(error, _NEVER_SKIPPED):
        return False
    return any(isinstance(error, rule) if isinstance(rule, type) else rule(error) for rule in rules)


T = TypeVar("T")
U = TypeVar("U")
R = TypeVar("R")
Q = TypeVar("Q", bound="Query[Any]")

#: A JSON object as returned by an API.
Item: TypeAlias = dict[str, Any]
#: Where a flow has got to, as plain JSON-serialisable data.
State: TypeAlias = dict[str, Any]

#: The checkpoint of a finished flow.
DONE: Final[State] = {"done": True}

# The keys each kind of node puts in its checkpoints.
_PAGED = frozenset({"request", "index", "carry"})
_NESTED = frozenset({"parent", "child", "key"})
_CUSTOM = frozenset({"skip"})
_FIXED = frozenset({"index"})
_CONCAT = frozenset({"node", "inner"})
_LIMITED = frozenset({"inner", "count"})


def _is_done(state: State | None) -> bool:
    return isinstance(state, dict) and state.get("done") is True


def _fits(state: State | None, step: str, keys: frozenset[str], required: str) -> State | None:
    """``state``, if it is a checkpoint that this kind of step makes.

    A checkpoint made by a query with other steps would otherwise be read as
    if it were this step's own, and the query would start again or fail.

    :param step: What kind of step this is, for the error.
    :param keys: The keys this kind of step puts in its checkpoints.
    :param required: The key it always puts there.
    :raises ConfigurationError: If ``state`` was made by another kind of step.
    """
    if state is None or _is_done(state):
        return state
    if isinstance(state, dict) and required in state and state.keys() <= keys:
        return state
    found = ", ".join(map(str, state)) if isinstance(state, dict) else type(state).__name__
    raise ConfigurationError(
        f"the checkpoint does not fit this query: a {step} step cannot continue from a "
        f"checkpoint holding {found or 'nothing'}. A checkpoint continues only a query "
        "built with the same steps as the one that made it."
    )


@dataclass(frozen=True, slots=True)
class Emit(Generic[T]):
    """An item produced by a flow, with the checkpoint to continue after it."""

    value: T
    state: State


@dataclass(frozen=True, slots=True)
class Page(Generic[T]):
    """The items in one response, and the request for the page after it."""

    items: Sequence[T]
    next: Request | None = None
    #: What :attr:`Paged.parse` is given along with the next page.
    carry: Any = None


Flow: TypeAlias = Generator[Effect | Emit[T], Any, State | None]


@dataclass(frozen=True, slots=True)
class _End:
    """The end of a flow, with the checkpoint it returned.

    ``state`` is where to continue if the limit that stopped the flow is
    raised, or ``None`` if the flow has nothing more.
    """

    state: State | None = None


def _next(
    flow: Flow[T], before: Callable[[], None] | None = None
) -> Generator[Effect, Any, Emit[T] | _End]:
    """Run ``flow`` up to its next item, or to its end.

    :param before: Called once, before the first effect is passed on, if
        the item needs one.
    """
    result: Any = None
    error: BaseException | None = None
    while True:
        try:
            step = flow.throw(error) if error is not None else flow.send(result)
        except StopIteration as stop:
            return _End(stop.value)
        result, error = None, None
        if isinstance(step, Emit):
            return step
        if before is not None:
            before()
            before = None
        try:
            result = yield step
        except GeneratorExit:
            flow.close()
            raise
        except BaseException as exc:
            error = exc


def advance(flow: Flow[T]) -> Generator[Effect, Any, Emit[T] | None]:
    """Run ``flow`` up to its next item.

    Effects pass through to the caller and their results (or exceptions) pass
    back in. Returns the next :class:`Emit`, or ``None`` when the flow ends.
    Use as ``emit = yield from advance(flow)``.
    """
    emit = yield from _next(flow)
    return emit if isinstance(emit, Emit) else None


#: What a checkpoint holds in place of the value of a credential parameter.
_WITHHELD = "REDACTED"


def _saved(request: Request) -> dict[str, Any]:
    """``request`` as a checkpoint keeps it, without the values of credentials.

    A caller can put a credential in a request's parameters, in the query
    string of a URL, or in a header such as ``Authorization`` or ``Cookie``.
    Checkpoints are written to files and printed, so they keep a placeholder
    instead, which :func:`_restored` fills in again.
    """
    data = request.to_dict()
    params = data.get("params")
    if params:
        data["params"] = {
            name: _WITHHELD if name.lower() in CREDENTIAL_PARAMS else value
            for name, value in params.items()
        }
    headers = data.get("headers")
    if headers:
        data["headers"] = {
            name: _WITHHELD if credential_header(name) else value for name, value in headers.items()
        }
    return data


def _restored(data: Mapping[str, Any], origin: Request) -> Request:
    """The request that :func:`_saved` kept, with its credentials taken from ``origin``.

    ``origin`` is the first request of the step as it was built for this
    run. A credential it does not have is left out.
    """
    request = Request.from_dict(data)
    withheld = [
        name
        for name, value in request.params.items()
        if name.lower() in CREDENTIAL_PARAMS and value == _WITHHELD
    ]
    if withheld:
        request = request.with_params(**{name: origin.params.get(name) for name in withheld})
    if any(
        credential_header(name) and value == _WITHHELD for name, value in request.headers.items()
    ):
        given = {name.lower(): value for name, value in origin.headers.items()}
        headers = {}
        for name, value in request.headers.items():
            if credential_header(name) and value == _WITHHELD:
                value = given.get(name.lower())
                if value is None:
                    continue
            headers[name] = value
        request = request.replace(headers=headers)
    return request


class Node(Generic[T]):
    """One step of a query: something that can produce a flow of items."""

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        """Produce items, starting from ``state`` (``None`` means the beginning).

        Returns the checkpoint to continue from when a limit stops it with
        items left, and ``None`` when it has nothing more.
        """
        raise NotImplementedError

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        """Apply ``fn`` to this node and the nodes it wraps, bottom up."""
        return fn(self)


@dataclass(frozen=True)
class Paged(Node[T]):
    """Follows pages: sends ``request``, then whatever ``parse`` says comes next.

    ``parse`` turns a response into a :class:`Page`. To stop after a number
    of items, put it in a :class:`Limited`, which also keeps it from
    requesting a page it does not need.

    With ``carry``, ``parse`` is called as ``parse(response, carry)``, for a
    list whose pages cannot be read on their own, such as one that repeats
    items of the page before. It gets ``carry`` for the first page, and then
    the :attr:`Page.carry` that it returned for the page before. Checkpoints
    keep it, so it has to be JSON data, and ``parse`` must not change it.
    """

    request: Request
    parse: Callable[..., Page[T]]
    carry: Any = field(default=None, kw_only=True)

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        state = _fits(state, "paged", _PAGED, "request")
        if _is_done(state):
            return None
        request: Request | None = self.request
        index, carry = 0, self.carry
        if state:
            request = _restored(state["request"], self.request)
            index, carry = int(state.get("index", 0)), state.get("carry", carry)
        while request is not None:
            response = yield from client._exchange(request)
            page = self.parse(response) if self.carry is None else self.parse(response, carry)
            following = page.next if page.next != request else None
            for position in range(index, len(page.items)):
                if position + 1 < len(page.items):
                    after = self._place(request, position + 1, carry)
                elif following is not None:
                    after = self._place(following, 0, page.carry)
                else:
                    after = DONE
                yield Emit(page.items[position], after)
            index, request, carry = 0, following, page.carry
        return None

    def _place(self, request: Request, index: int, carry: Any) -> State:
        place: State = {"request": _saved(request), "index": index}
        return place if self.carry is None else {**place, "carry": carry}


@dataclass(frozen=True)
class Ending(Node[T]):
    """Another node's items, ending instead of failing at an error that ``when`` matches.

    For a list whose end the API reports as an error. ``warning`` says what
    happened, for a list that has more items than the API will give; without
    it nothing is logged.
    """

    node: Node[T]
    when: Callable[[ApiError], bool]
    warning: str = ""

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        try:
            return (yield from self.node.flow(client, state))
        except ApiError as exc:
            if not self.when(exc):
                raise
            if self.warning:
                log.warning("%s: %s: %s", client.name, self.warning, exc.message)
            return None


@dataclass(frozen=True)
class Nested(Node[U], Generic[T, U]):
    """For each item of ``parent``, the items of the node that ``child`` makes for it.

    With ``batch``, parent items are taken that many at a time and ``child``
    receives a list, for APIs that look up several ids in one request.

    Errors that ``skip`` matches end that parent's children and move on to
    the next parent instead of stopping the whole query. Each entry of
    ``skip`` is an error class or a function that takes the error and says
    whether to skip it.

    When a limit stopped the children of the last parent, the flow returns
    that place, so that a run with a higher limit continues them.

    With ``key``, a checkpoint among a parent's children also holds that
    parent's key. If the parent that comes next when the flow continues has
    another key, because the one before was deleted or a
    :meth:`Query.where` now drops it, its children start from the beginning
    instead of where the other parent's stopped.
    """

    parent: Node[T]
    child: Callable[[Any], Node[U]]
    batch: int | None = None
    skip: tuple[SkipRule, ...] = ()
    parent_key: str | None = None
    key: Callable[[Any], Any] | None = None

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, parent=self.parent.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[U]:
        state = _fits(state, "nested", _NESTED, "parent")
        if _is_done(state):
            return None
        resume: State | None = state.get("parent") if state else None
        child_state: State | None = state.get("child") if state else None
        checked = bool(state) and "key" in state and self.key is not None
        expected = state.get("key") if state else None
        parents = self.parent.flow(client, resume)
        size = self.batch or 1
        end: _End | None = None
        # Where the children of the latest parent stopped at their limit, if they did.
        last: State | None = None
        while end is None:
            values: list[T] = []
            after: State = DONE
            while len(values) < size:
                emit = yield from _next(parents)
                if isinstance(emit, _End):
                    end = emit
                    break
                values.append(emit.value)
                after = emit.state
            if not values:
                break
            mark = self._mark(values)
            if checked and child_state is not None and mark != expected:
                child_state = None
            node = self.child(values if self.batch else values[0])
            children = node.flow(client, child_state)
            child_state = None
            last = None
            try:
                while True:
                    produced = yield from _next(children)
                    if isinstance(produced, _End):
                        if produced.state is not None:
                            last = self._place(resume, produced.state, mark)
                        break
                    value = produced.value
                    if self.parent_key and self.key and not self.batch and isinstance(value, dict):
                        value = cast("U", {**value, self.parent_key: self.key(values[0])})
                    if not _is_done(produced.state):
                        position = self._place(resume, produced.state, mark)
                    elif _is_done(after):
                        position = DONE
                    else:
                        position = {"parent": after, "child": None}
                    yield Emit(value, position)
            except ApiError as exc:
                if not _skips(self.skip, exc):
                    raise
                log.warning("skipping after error: %s", exc)
            resume = after
        if last is not None:
            return last
        if end is not None and end.state is not None:
            return {"parent": end.state, "child": None}
        return None

    def _mark(self, values: list[T]) -> Any:
        """The key of a parent, or the keys of a batch, as a checkpoint keeps them."""
        key = self.key
        if key is None:
            return None

        def mark(value: T) -> Any:
            # The key only tells parents apart here. A child that needs it asks for
            # it too, and one that does not works with items that have none.
            try:
                return _plain(key(value))
            except SchemaError:
                return None

        return [mark(value) for value in values] if self.batch else mark(values[0])

    def _place(self, resume: State | None, child: State, mark: Any) -> State:
        """The checkpoint for a place among the children of the parent that ``mark`` names."""
        place: State = {"parent": resume, "child": child}
        if self.key is not None:
            place["key"] = mark
        return place


@dataclass(frozen=True)
class Custom(Node[T]):
    """Runs a hand-written flow, for APIs that do not fit :class:`Paged`.

    ``run()`` is a generator, usually a closure or a method of the client,
    that gets responses with
    ``response = yield from client._exchange(request)`` and yields plain items.
    It may also yield a :class:`~socialreaper.http.Call` for work that blocks.
    Its checkpoint is coarse: resuming runs it again from the start and drops
    the items already delivered.
    """

    run: Callable[[], Generator[Any, Any, None]]

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        state = _fits(state, "custom", _CUSTOM, "skip")
        if _is_done(state):
            return None
        skip = int(state.get("skip", 0)) if state else 0
        inner = self.run()
        count = 0
        result: Any = None
        error: BaseException | None = None
        while True:
            try:
                step = inner.throw(error) if error is not None else inner.send(result)
            except StopIteration:
                return None
            result, error = None, None
            if isinstance(step, (Send, Sleep, Call)):
                try:
                    result = yield step
                except GeneratorExit:
                    inner.close()
                    raise
                except BaseException as exc:
                    error = exc
                continue
            count += 1
            if count > skip:
                yield Emit(step, {"skip": count})


@dataclass(frozen=True)
class Fixed(Node[T]):
    """Items that are already known, with no request at all.

    With no items it accepts any checkpoint. An edge makes one for a parent
    that has nothing to ask for, and between two runs such a parent can take
    the place where the earlier run stopped, inside another kind of step.
    """

    items: Sequence[T]

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        if not self.items:
            return None
        state = _fits(state, "fixed", _FIXED, "index")
        if _is_done(state):
            return None
        start = int(state.get("index", 0)) if state else 0
        for position in range(start, len(self.items)):
            last = position + 1 >= len(self.items)
            yield Emit(self.items[position], DONE if last else {"index": position + 1})
        return None


@dataclass(frozen=True)
class Concat(Node[T]):
    """The items of several nodes, one node after another."""

    nodes: Sequence[Node[T]]

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, nodes=[node.rewrite(fn) for node in self.nodes]))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        state = _fits(state, "concatenated", _CONCAT, "node")
        if _is_done(state):
            return None
        start = int(state.get("node", 0)) if state else 0
        inner_state: State | None = state.get("inner") if state else None
        end: State | None = None
        for number in range(start, len(self.nodes)):
            inner = self.nodes[number].flow(client, inner_state)
            inner_state = None
            while True:
                emit = yield from _next(inner)
                if isinstance(emit, _End):
                    end = emit.state
                    break
                if not _is_done(emit.state):
                    position: State = {"node": number, "inner": emit.state}
                elif number + 1 < len(self.nodes):
                    position = {"node": number + 1, "inner": None}
                else:
                    position = DONE
                yield Emit(emit.value, position)
        return None if end is None else {"node": len(self.nodes) - 1, "inner": end}


@dataclass(frozen=True)
class Limited(Node[T]):
    """At most ``limit`` items of another node, counted over every run.

    With ``limit=None`` it only counts, which keeps the checkpoint the same
    shape whether a limit is set or not. Once the limit is reached, a run
    with a higher one continues from there.
    """

    node: Node[T]
    limit: int | None

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        state = _fits(state, "limited", _LIMITED, "count")
        limit = self.limit
        if _is_done(state):
            return None
        count = int(state.get("count", 0)) if state else 0
        if limit is not None and count >= limit:
            return state or {"inner": None, "count": 0}
        inner = self.node.flow(client, state.get("inner") if state else None)
        while True:
            emit = yield from _next(inner)
            if isinstance(emit, _End):
                return None if emit.state is None else {"inner": emit.state, "count": count}
            count += 1
            position = DONE if _is_done(emit.state) else {"inner": emit.state, "count": count}
            yield Emit(emit.value, position)
            if limit is not None and count >= limit:
                inner.close()
                return None if position is DONE else position


@dataclass(frozen=True)
class Mapped(Node[U], Generic[T, U]):
    """Another node's items, each passed through ``fn``.

    ``keeps_keys`` says that ``fn`` returns each item with the keys it had,
    so that a key added beneath it, as :meth:`Query.with_parent` does,
    comes through.
    """

    node: Node[T]
    fn: Callable[[T], U]
    keeps_keys: bool = True

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[U]:
        inner = self.node.flow(client, state)
        while True:
            emit = yield from _next(inner)
            if isinstance(emit, _End):
                return emit.state
            yield Emit(self.fn(emit.value), emit.state)


@dataclass(frozen=True)
class Filtered(Node[T]):
    """Another node's items, without those that ``keep`` turns down."""

    node: Node[T]
    keep: Callable[[T], bool]

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        inner = self.node.flow(client, state)
        while True:
            emit = yield from _next(inner)
            if isinstance(emit, _End):
                return emit.state
            if self.keep(emit.value):
                yield emit


def run_sync(steps: Generator[Effect, Any, R], client: Client) -> R:
    """Drive a generator of effects to completion with blocking I/O.

    If something stops it part way, such as Ctrl-C, the generator is closed,
    so that whatever it holds, such as the client's claim on getting a
    token, is let go at once.
    """
    transport = client._sync_transport()
    try:
        effect = next(steps)
        while True:
            try:
                if isinstance(effect, Sleep):
                    client._sleep(effect.seconds)
                    result = None
                elif isinstance(effect, Call):
                    result = _call(effect.function)
                else:
                    result = transport.send(client._outgoing(effect.request))
            except TransportError as exc:
                effect = steps.throw(exc)
            except Exception as exc:
                if not isinstance(effect, Call):
                    raise
                effect = steps.throw(exc)
            else:
                effect = steps.send(result)
    except StopIteration as stop:
        return stop.value
    finally:
        steps.close()


async def run_async(steps: Generator[Effect, Any, R], client: Client) -> R:
    """Drive a generator of effects to completion with asyncio I/O.

    If it is cancelled or times out part way, the generator is closed, as in
    :func:`run_sync`.
    """
    transport = client._async_transport()
    try:
        effect = next(steps)
        while True:
            try:
                if isinstance(effect, Sleep):
                    await client._asleep(effect.seconds)
                    result = None
                elif isinstance(effect, Call):
                    result = await asyncio.to_thread(_call, effect.function)
                else:
                    result = await transport.asend(client._outgoing(effect.request))
            except TransportError as exc:
                effect = steps.throw(exc)
            except Exception as exc:
                if not isinstance(effect, Call):
                    raise
                effect = steps.throw(exc)
            else:
                effect = steps.send(result)
    except StopIteration as stop:
        return stop.value
    finally:
        steps.close()


def _call(function: Callable[[], R]) -> R:
    """Run a :class:`Call`'s function, raising RuntimeError where it raises StopIteration.

    A StopIteration cannot be raised into a generator, and on Python 3.11 one
    raised in a worker thread leaves the task waiting for it waiting forever.
    """
    try:
        return function()
    except StopIteration as exc:
        raise RuntimeError("a Call's function raised StopIteration") from exc


#: The version of the progress file's format. Files of another version are refused.
_PROGRESS_VERSION = 1


@dataclass
class _Progress:
    """A file that keeps a query's checkpoint between runs."""

    path: Path
    every: float
    #: The fingerprint of the query that the file belongs to.
    query: str = ""
    #: Items collected by earlier runs.
    before: int = 0
    #: The file's text as this iteration last read or wrote it, ``None`` for no file.
    seen: str | None = None

    def read(self) -> str | None:
        """The file's text, or ``None`` if there is no file."""
        return self.path.read_text(encoding="utf-8") if self.path.is_file() else None

    def changed(self) -> bool:
        """Whether something else has written the file since this iteration read or wrote it."""
        try:
            return self.read() != self.seen
        except OSError:
            return True

    def load(self) -> State | None:
        text = self.seen = self.read()
        if text is None:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict) or data.get("version") != _PROGRESS_VERSION:
            raise ConfigurationError(
                f"{self.path} is not a progress file this version of socialreaper can "
                "continue; delete it to start again, or give this query another file"
            )
        if data.get("query") != self.query:
            raise ConfigurationError(
                f"{self.path} holds the progress of a different query; delete it to start "
                "this one, or give this query its own file"
            )
        self.before = int(data.get("items") or 0)
        return data.get("checkpoint")

    def has_output(self) -> bool:
        """Whether the file says that earlier runs gave items, or that one finished with none."""
        try:
            data = json.loads(self.read() or "{}")
            return data["items"] > 0 or _is_done(data["checkpoint"])
        except (KeyError, TypeError, ValueError):
            return False

    def save(self, checkpoint: State | None, items: int) -> None:
        data = {
            "version": _PROGRESS_VERSION,
            "query": self.query,
            "items": self.before + items,
            "checkpoint": checkpoint,
        }
        text = json.dumps(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(text, "utf-8")
        temporary.replace(self.path)
        self.seen = text


#: One step of a query as the caller asked for it: the method's name and its arguments.
_Step: TypeAlias = tuple[str, dict[str, Any]]


def _fingerprint(query: Query[Any]) -> str:
    """Tells queries apart across runs.

    A query is known by its platform, where the client gets its data (such
    as a Mastodon instance or a Stack Exchange site), and the steps it was
    built from, with the arguments given to each: what was asked for, not
    how it is fetched. The numbers given as limits are left out so that they
    can change between runs, and so are the page sizes that follow from
    limits and from the client's ``page_size``. Whether a step has a limit at
    all is kept, since that can change how the step is fetched and what its
    checkpoints hold. A query built some other way, such as with
    :meth:`Client.paginate`, is known by the requests in its nodes.

    :meth:`Query.map`, :meth:`Query.where` and :meth:`Query.select` are
    left out, so that the functions and paths given to them can change
    between runs.
    """
    if query._steps is not None:
        where = [query._client.name, query._client._source()]
        text = json.dumps([*where, query._steps], sort_keys=True, default=str)
    else:
        node = query._node.rewrite(_without_shaping)
        text = query._client._source() + re.sub(r" at 0x[0-9a-f]+", "", repr(node))
        text = re.sub(r"\blimit=\d+", "limit=n", text)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _without_shaping(node: Node[Any]) -> Node[Any]:
    """``node`` without a step that changes or drops items, which never touches checkpoints."""
    return node.node if isinstance(node, (Mapped, Filtered)) else node


def _check_function(method: str, fn: Any) -> None:
    """Refuse ``fn`` for ``method`` unless it is an ordinary function to call on each item.

    :raises ConfigurationError: If it is not callable, or is ``async def``.
    """
    if not callable(fn):
        raise ConfigurationError(f"{method}() takes a function, not {fn!r}")
    if any(
        inspect.iscoroutinefunction(candidate) or inspect.isasyncgenfunction(candidate)
        for candidate in (fn, type(fn).__call__)
    ):
        raise ConfigurationError(
            f"{method}() takes an ordinary function, not an async one: it is called as each "
            "item arrives"
        )


def _plain(value: Any) -> Any:
    """``value`` as plain JSON data that is the same in every process."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return _plain(value.value)
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_plain(item) for item in value), key=lambda item: json.dumps(item))
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return re.sub(r" at 0x[0-9a-f]+", "", repr(value))


class _Cursor(Generic[T]):
    """What the synchronous and asynchronous iterators share."""

    def __init__(
        self,
        client: Client,
        node: Node[T],
        checkpoint: State | None,
        progress: _Progress | None = None,
    ) -> None:
        self._client = client
        self._node = node
        self._flow: Flow[T] | None = None
        self._finished = _is_done(checkpoint)
        self._progress = progress
        self._autosave = True
        self._saved_at = time.monotonic()
        self._items = 0
        #: Where to resume after the last item returned. ``None`` before the first item.
        self.checkpoint: State | None = checkpoint
        # The checkpoint and item count as of the last item the caller has
        # finished with, which is what the progress file records.
        self._handled: tuple[State | None, int] = (checkpoint, 0)
        self._unsaved = False
        # Called when the next item needs a request or a wait, before it is
        # made, so that whoever holds the items so far can write them out.
        self._before_io: Callable[[], None] | None = None

    def save_progress(self) -> None:
        """Write :attr:`checkpoint` to the query's progress file, if it has one.

        Queries made with :meth:`Query.resumable` do this by themselves.
        """
        self._handle(self.checkpoint, self._items)
        self._save()

    def _handle(self, checkpoint: State | None, items: int) -> None:
        self._handled = (checkpoint, items)
        self._unsaved = True

    def _save(self) -> None:
        """Write what the caller has finished with to the progress file."""
        if self._progress is not None:
            self._progress.save(*self._handled)
            self._saved_at = time.monotonic()
        self._unsaved = False

    def _confirm(self) -> None:
        # Asking for the next item means the caller is done with the last one,
        # so the checkpoint never gets ahead of what was handled.
        if self._items != self._handled[1]:
            self._handle(self.checkpoint, self._items)
        if (
            self._autosave
            and self._progress is not None
            and time.monotonic() - self._saved_at >= self._progress.every
        ):
            self._save()

    def _delivered(self, emit: Emit[T]) -> T:
        self.checkpoint = emit.state
        self._items += 1
        return emit.value

    def _steps(self) -> Generator[Effect, Any, Emit[T] | _End]:
        if self._flow is None:
            self._flow = self._node.flow(self._client, self.checkpoint)
        return _next(self._flow, self._before_io)

    def _failed(self, exc: BaseException) -> None:
        # The flow cannot continue after an exception. Dropping it makes the
        # next call start a new one from the last checkpoint.
        if self._flow is not None:
            self._flow.close()
            self._flow = None
        if isinstance(exc, ApiError) and exc.checkpoint is None:
            exc.checkpoint = self.checkpoint
        if self._autosave:
            self._save()

    def _finish(self, end: State | None) -> None:
        self._finished = True
        self._flow = None
        # Where a limit stopped the query, so that a higher one continues.
        self.checkpoint = dict(DONE) if end is None else end
        self._handle(self.checkpoint, self._items)
        if self._autosave:
            self._save()

    def close(self) -> None:
        """Stop early and release the flow.

        A :meth:`Query.resumable` query also writes its progress, up to the
        last item the loop finished with, unless something else has written
        the progress file since this iterator last read or wrote it, such as
        a later iteration of the same query.
        """
        if self._flow is not None:
            self._flow.close()
            self._flow = None
        if self._autosave and self._unsaved and not self._progress_changed():
            self._save()

    def __del__(self) -> None:
        # A loop that stops on an exception, Ctrl-C among them, drops its
        # iterator without closing it. Progress since the last save would
        # otherwise be collected again by the next run. An iterator kept
        # alive meanwhile, by a traceback for one, must not write over what
        # a later iteration of the same query saved.
        with contextlib.suppress(Exception):
            if self._autosave and self._unsaved and not self._progress_changed():
                self._save()

    def _progress_changed(self) -> bool:
        return self._progress is not None and self._progress.changed()


class QueryIterator(_Cursor[T], Iterator[T]):
    """Iterates a query synchronously.

    After an :class:`~socialreaper.ApiError` the iterator is still usable:
    calling ``next()`` again retries from :attr:`checkpoint`.
    """

    def __iter__(self) -> QueryIterator[T]:
        return self

    def __next__(self) -> T:
        if self._finished:
            raise StopIteration
        self._confirm()
        try:
            emit = run_sync(self._steps(), self._client)
        except BaseException as exc:
            self._failed(exc)
            raise
        if isinstance(emit, _End):
            self._finish(emit.state)
            raise StopIteration
        return self._delivered(emit)


class AsyncQueryIterator(_Cursor[T], AsyncIterator[T]):
    """Iterates a query asynchronously. See :class:`QueryIterator`."""

    def __aiter__(self) -> AsyncQueryIterator[T]:
        return self

    async def __anext__(self) -> T:
        if self._finished:
            raise StopAsyncIteration
        self._confirm()
        try:
            emit = await run_async(self._steps(), self._client)
        except BaseException as exc:
            self._failed(exc)
            raise
        if isinstance(emit, _End):
            self._finish(emit.state)
            raise StopAsyncIteration
        return self._delivered(emit)

    async def aclose(self) -> None:
        """Stop early and release the flow."""
        self.close()


class Query(Generic[T]):
    """A lazy collection of items from an API.

    Iterate it with ``for`` or ``async for``; nothing is requested before
    that, and each iteration starts again from the beginning. Platform
    clients return subclasses whose methods follow edges to related items,
    so steps chain: ``client.channel(...).videos(limit=10).comments()``.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        check_extra_keywords(cls)

    def __init__(self, client: Client, node: Node[T]) -> None:
        self._client = client
        self._node = node
        self._start: State | None = None
        self._progress: _Progress | None = None
        # A stand-in for ``_node`` when only the keys of its items are needed
        # and they are already known, so that edges skip the lookup request.
        self._known: Node[T] | None = None
        # The steps this query was built from, as the caller asked for them,
        # or None if it was built some other way.
        self._steps: tuple[_Step, ...] | None = None

    def __repr__(self) -> str:
        return f"<{type(self).__name__} of {self._client.name or type(self._client).__name__}>"

    def __iter__(self) -> QueryIterator[T]:
        return QueryIterator(self._client, self._node, *self._open())

    def __aiter__(self) -> AsyncQueryIterator[T]:
        return AsyncQueryIterator(self._client, self._node, *self._open())

    def _open(self) -> tuple[State | None, _Progress | None]:
        """Where an iteration starts, and the progress file it keeps, if any."""
        if self._progress is None:
            return self._start, None
        progress = replace(self._progress, query=_fingerprint(self), before=0)
        if self._start is not None:
            progress.seen = progress.read()
            return self._start, progress
        return progress.load(), progress

    def _note_step(self, owner: object, name: str, arguments: Mapping[str, Any]) -> None:
        """Record that ``owner.<name>(**arguments)`` made this query.

        Called for each public method of a client or query class; see
        :func:`~socialreaper.util.check_extra_keywords`.
        """
        if isinstance(owner, Query):
            if owner._steps is None:
                self._steps = None
                return
            before = owner._steps
        else:
            before = ()
        given = {key: _plain(value) for key, value in arguments.items() if key != "limit"}
        if arguments.get("limit") is not None:
            given["limit"] = True
        self._steps = (*before, (name, given))

    @property
    def continuing(self) -> bool:
        """Whether a :meth:`resumable` query is to add to the output of earlier runs.

        True once they have given any items, or one of them has finished.
        Runs that failed before their first item leave a progress file too,
        and the next run continues from it, but they have no output to add
        to: a file already there holds something older, and is replaced.
        """
        return self._progress is not None and self._progress.has_output()

    def collect(self) -> list[T]:
        """Collect every item into a list."""
        return list(self)

    async def acollect(self) -> list[T]:
        """Collect every item into a list, asynchronously."""
        return [item async for item in self]

    def first(self) -> T | None:
        """The first item, or ``None`` if there are none."""
        iterator = iter(self)
        try:
            return next(iterator, None)
        finally:
            iterator.close()

    async def afirst(self) -> T | None:
        """The first item, or ``None`` if there are none, asynchronously."""
        iterator = self.__aiter__()
        try:
            return await anext(iterator, None)
        finally:
            iterator.close()

    def limit(self, count: int) -> Self:
        """At most ``count`` items in total, however many steps the query has."""
        query = self._copy(Limited(self._node, count))
        if query._steps is not None:
            query._steps = (*query._steps, ("limit", {}))
        return query

    def resume(self, checkpoint: State | None) -> Self:
        """Start from a checkpoint instead of the beginning.

        The checkpoint comes from :attr:`QueryIterator.checkpoint` or from the
        ``checkpoint`` of an :class:`~socialreaper.ApiError`, and must have
        been made by a query built the same way as this one.
        """
        query = self._copy(self._node)
        query._start = checkpoint
        return query

    def resumable(self, path: str | os.PathLike[str], *, every: float = 10.0) -> Self:
        """Keep progress in a file, and continue from it when run again.

        The checkpoint is written to ``path`` every ``every`` seconds, when the
        query stops with an error, when it finishes, and when the loop stops
        early, by ``break``, an exception or Ctrl-C. Running the same query
        again, in this process or a later one, continues after the last item
        the earlier run finished with, so a script can simply be started again
        after an interruption. A query that has finished yields nothing more
        until the file is deleted. One that stopped at a limit yields nothing
        more with the same limit, and continues from there with a higher one.

        The file only records items that the loop asked past, so nothing is
        skipped: the item the loop was on when it stopped comes again, and
        after a hard crash so may the items of the last few seconds. The
        writers in :mod:`socialreaper.tools` add to their file, instead of
        replacing it, when given a query that is :attr:`continuing`. A
        :class:`~socialreaper.tools.CsvWriter` in a loop of your own needs
        the iterator as its ``progress``; see there.

        :param path: The progress file. Use one per query.
        :param every: Seconds between saves while the query runs.
        :raises ConfigurationError: When iterated, if ``path`` holds the
            progress of a different query: one whose steps or their
            arguments differ, that adds or drops :meth:`limit`, or that
            gives a step a limit it did not have or takes one away. The
            numbers given as limits can change between runs, and so can the
            client's ``page_size``.
        """
        query = self._copy(self._node)
        query._progress = _Progress(Path(path), max(0.0, every))
        return query

    def skip_errors(self, *errors: SkipRule) -> Self:
        """Carry on with the next parent when one parent's children fail.

        Without arguments this skips :class:`~socialreaper.NotFoundError` and
        :class:`~socialreaper.ForbiddenError`, the errors that usually mean
        one item is deleted, private or has the feature turned off. Pass error
        classes to choose others, or a function that takes the error and
        returns whether to skip it, which can also note what was skipped.
        Skipped errors are logged as warnings.

        Errors that affect every parent alike are never skipped: bad
        credentials, throttling and quotas, network failures, a service
        that refuses the client (:class:`~socialreaper.BlockedError`) and
        responses that lack what the client depends on
        (:class:`~socialreaper.SchemaError`).
        """
        chosen = errors or (NotFoundError, ForbiddenError)

        def apply(node: Node[Any]) -> Node[Any]:
            if isinstance(node, Nested):
                return replace(node, skip=(*node.skip, *chosen))
            return node

        return self._copy(self._node.rewrite(apply))

    def raise_errors(self) -> Self:
        """Stop at the first error, even where an edge would normally skip it.

        Some edges carry on past failures that are normal for them, such as
        comments turned off on one video. This turns that off for every step
        of the query.
        """

        def apply(node: Node[Any]) -> Node[Any]:
            return replace(node, skip=()) if isinstance(node, Nested) else node

        return self._copy(self._node.rewrite(apply))

    def with_parent(self, key: str = "parent_id") -> Self:
        """Add the id of the item each result came from, under ``key``.

        Applies to the last step of the chain, and only to results that are
        JSON objects.

        :raises ConfigurationError: If the last step looks up its items for
            many parents in one request, which leaves no way to tell which
            parent an item came from. Such items usually name their parent
            already. Also if it comes after :meth:`map` or :meth:`select`,
            whose results need not keep the key: call it before them.
        """

        def apply(node: Node[Any]) -> Node[Any]:
            if isinstance(node, Mapped) and not node.keeps_keys:
                raise ConfigurationError(
                    "with_parent() cannot follow map() or select(): their results need not "
                    "keep the key it adds. Call with_parent() before them."
                )
            if isinstance(node, Nested):
                if node.batch:
                    raise ConfigurationError(
                        "with_parent() cannot be used on this step: it fetches the items of "
                        "many parents in one request. Its items usually name their parent."
                    )
                return replace(node, parent_key=key)
            if isinstance(node, (Limited, Ending, Mapped, Filtered)):
                return replace(node, node=apply(node.node))
            if isinstance(node, Concat):
                return replace(node, nodes=[apply(inner) for inner in node.nodes])
            return node

        return self._copy(apply(self._node))

    def where(self, keep: Callable[[T], bool]) -> Self:
        """Only the items that ``keep`` returns true for.

        The query keeps its type, so the steps that follow from its items
        still work, and run only for the items kept. Testing videos before
        asking for their comments saves the requests for the rest::

            videos = youtube.channel("@BBCNews").videos(limit=50)
            busy = videos.where(lambda video: int(video["statistics"].get("commentCount", 0)) > 100)
            for thread in busy.comments(limit=20):
                ...

        A step's own ``limit`` counts the items before they are tested, and
        a :meth:`limit` after ``where`` counts the items kept. ``keep`` is
        called as each item arrives, in ``for`` and in ``async for`` alike,
        so it must be an ordinary function, not ``async def``. If it raises,
        see :meth:`map`.

        :raises ConfigurationError: If ``keep`` is not a function, or is an
            ``async def`` function. When iterated, if it returns something to
            await.
        """
        _check_function("where", keep)

        def kept(item: T) -> bool:
            result = keep(item)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise ConfigurationError(
                    "where() got something to await from its function, which is never true "
                    "or false; give it an ordinary function"
                )
            return bool(result)

        return self._copy(Filtered(self._node, kept))

    def map(self, fn: Callable[[T], U]) -> Query[U]:
        """Each item passed through ``fn``.

        Unlike a generator expression over the query, the result is still a
        query: it works with ``for`` and ``async for``, with :meth:`limit`
        and :meth:`resumable`, and with the writers in
        :mod:`socialreaper.tools`, which add to their file when a resumable
        query continues::

            threads = youtube.channel("@BBCNews").videos(limit=10).comments()
            comments = threads.map(lambda thread: thread["snippet"]["topLevelComment"])
            write_jsonl(comments.resumable("comments.progress"), "comments.jsonl")

        The result is a plain :class:`Query`, because the steps that follow
        from items, such as ``.comments()``, read them as the API returned
        them. Put those steps, and :meth:`with_parent`, before ``map``.

        ``fn`` is called as each item arrives, so it must be an ordinary
        function, not ``async def``. If it raises, the query stops with its
        error at that item, and retrying or resuming comes back to the same
        item, so ``fn`` should cope with missing data itself, as
        :meth:`select` does.

        :raises ConfigurationError: If ``fn`` is not a function, or is an
            ``async def`` function.
        """
        _check_function("map", fn)
        query: Query[U] = Query(self._client, Mapped(self._node, fn, keeps_keys=False))
        query._start = self._start
        query._progress = self._progress
        query._steps = self._steps
        return query

    def select(self, /, *paths: str, **named: str | tuple[str | int, ...]) -> Query[Item]:
        """Each item cut down to the values at ``paths``, one key for each.

        A path is keys joined by dots, as :func:`socialreaper.tools.get`
        takes it. A path given by position keeps the path as its name, and a
        keyword gives its value a name of its own::

            threads = youtube.channel("@BBCNews").videos(limit=10).comments()
            comments = threads.select(
                "id",
                "snippet.videoId",
                text="snippet.topLevelComment.snippet.textOriginal",
                likes="snippet.topLevelComment.snippet.likeCount",
            )
            # {"id": "Ugz...", "snippet.videoId": "...", "text": "...", "likes": 3}

        Keep an id among them: a resumed collection can deliver an item a
        second time, and the id is how to tell. A path that an item does not
        have gives ``None``, so every result has the same keys and a
        collection never stops at an item that lacks one. A keyword's path
        can be a tuple of keys, for a key with a dot in it. The result is a
        plain :class:`Query`, as with :meth:`map`.

        :raises ConfigurationError: If no path is given, a path has an empty
            key, or two values would have the same name.
        """
        if not paths and not named:
            raise ConfigurationError("select() needs at least one path")
        for path in paths:
            if not isinstance(path, str):
                raise ConfigurationError(
                    f"select() takes paths by position as strings, not {path!r}; give a tuple "
                    "of keys as a keyword, which names it"
                )
        chosen: dict[str, str | tuple[str | int, ...]] = {}
        for name, path in [*((path, path) for path in paths), *named.items()]:
            if not isinstance(path, (str, tuple)):
                raise ConfigurationError(f"select() takes a path as a string, not {path!r}")
            if isinstance(path, str) and "" in path.split("."):
                raise ConfigurationError(f"select() got a path with an empty key: {path!r}")
            if name in chosen:
                raise ConfigurationError(f"select() would give two values the name {name!r}")
            chosen[name] = path

        def pick(item: T) -> Item:
            return {name: get(item, path) for name, path in chosen.items()}

        return self.map(pick)

    def _copy(self, node: Node[Any]) -> Self:
        """This query with another node, keeping whatever else it holds."""
        query = copy.copy(self)
        query._node = node
        if node is not self._node:
            query._known = None
        return query

    def _key(self, item: T) -> Any:
        """The id of an item of this query, as its edges need it.

        :raises SchemaError: If the item has no ``id``. A query class whose
            items keep it somewhere else overrides this.
        """
        if not isinstance(item, dict):
            return item
        if item.get("id") is None:
            raise SchemaError(
                f"an item of {type(self).__name__} has no id for the next step to use; "
                "a query class whose items keep it elsewhere overrides _key()",
                platform=self._client.name,
            )
        return item["id"]

    def _each(
        self,
        child: Callable[[Any], Node[Any]],
        cls: type[Q],
        *,
        batch: int | None = None,
        skip: tuple[SkipRule, ...] = (),
    ) -> Q:
        """A query of the items that ``child`` yields for each item of this one.

        :param child: Makes the node for one parent item, or for a list of
            them when ``batch`` is set.
        :param cls: The query class to return.
        :param batch: Take parents this many at a time.
        :param skip: Errors that end one parent's children without stopping
            the query, for failures that are normal for this edge.
        """
        parent = self._known if self._known is not None else self._node
        return cls(self._client, Nested(parent, child, batch=batch, skip=skip, key=self._key))
