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
where to continue after it, which makes any query resumable. A flow that got
further without finding an item yields a :class:`Place`, which is a
checkpoint alone. A flow that a limit stops returns the checkpoint to
continue from, so that a later run with a higher limit can carry on; a flow
that has nothing more returns ``None``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import itertools
import json
import logging
import math
import operator
import os
import re
import time
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Generic,
    Literal,
    NamedTuple,
    Protocol,
    SupportsIndex,
    TypeAlias,
    TypeVar,
    cast,
)

from ._common import KEYS, Common, refusal
from .exceptions import (
    ApiError,
    AuthenticationError,
    BlockedError,
    ConfigurationError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ResponseError,
    SchemaError,
)
from .files import check_writable, replacing
from .http import Call, Effect, Request, Send, Sleep, url_problem
from .transport import TransportError
from .util import get, note_steps

if TYPE_CHECKING:
    from typing import Self

    from .client import Client

__all__ = [
    "DONE",
    "AsyncQueryIterator",
    "Common",
    "Concat",
    "Custom",
    "Emit",
    "Ended",
    "Ending",
    "Filtered",
    "Fixed",
    "Flow",
    "Item",
    "Limited",
    "Lookup",
    "Mapped",
    "Nested",
    "Node",
    "Page",
    "Paged",
    "Place",
    "Query",
    "QueryIterator",
    "SkipRule",
    "Skippable",
    "Skipped",
    "State",
    "TakeWhile",
    "advance",
    "run_async",
    "run_sync",
]

log = logging.getLogger("socialreaper")

#: An error class to skip, or a function that says whether to skip an error.
SkipRule = type[ApiError] | Callable[[ApiError], bool]

#: Errors that say nothing about one parent in particular.
_NEVER_SKIPPED = (AuthenticationError, RateLimitError, NetworkError, BlockedError, SchemaError)

#: Errors that the next request would most likely get as well.
_NO_USE_ASKING = (AuthenticationError, RateLimitError, NetworkError, BlockedError)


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

#: Why a run of a query stopped. :attr:`QueryIterator.ended` says what each means.
Ended: TypeAlias = Literal["complete", "limit", "cap", "error", "stopped"]

# The keys each kind of node puts in its checkpoints.
_PAGED = frozenset({"request", "given", "carry", "refused"})
_NESTED = frozenset({"parent", "child", "key", "waiting", "cut"})
_LOOKUP = frozenset({"parent", "left", "asked"})
_CUSTOM = frozenset({"skip"})
_FIXED = frozenset({"index", "next"})
_CONCAT = frozenset({"node", "inner", "cut"})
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
    """An item produced by a flow, with the checkpoint to continue after it.

    Where a step has a list for each parent, ``source`` stands for the one that the
    item is from. Whoever takes the item can answer it with ``ENOUGH``, and gets no
    more of that list.
    """

    value: T
    state: State
    source: object = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class Place:
    """Where a flow has got to without an item to show for it.

    A query that is stopped continues from the latest place, so it does not
    repeat requests that led to no item.
    """

    state: State


@dataclass(frozen=True, slots=True)
class Page(Generic[T]):
    """The items in one response, and the request for the page after it."""

    items: Sequence[T]
    next: Request | None = None
    #: What :attr:`Paged.parse` is given along with the next page.
    carry: Any = None
    #: An error to raise when another page is needed. ``next`` is not followed then.
    problem: Exception | None = None
    #: What to say in the log when the platform has more items but gives none after this page.
    #: ``next`` is not followed then.
    capped: str = ""
    #: What to say in the log when the platform may have left items out of the list, on this
    #: page or another. The list goes on, and says it once in a run.
    partial: str = ""


@dataclass(frozen=True, slots=True)
class Skipped:
    """A parent that a query went past because of an error.

    ``step`` is the step that failed, by the name of its method, such as
    ``comments``. It is ``None`` for a step that no such method made.
    ``parent`` is the parent's id, or whatever else its query tells items
    apart by. For a step that looks things up by id, it is that id. If a query
    starts from several things, it is the name or id that one was asked for by,
    and if it starts from one, it is ``None``. ``error`` is the text of the
    error, without credentials.
    """

    step: str | None
    parent: Any
    error: str


@dataclass(frozen=True, slots=True)
class _Note:
    """Something that a flow leaves out, on its way up to the iterator.

    It passes through the steps above as an effect does, but asks for nothing.
    """

    #: The parents that a step went past.
    skipped: tuple[Skipped, ...] = ()
    #: Whether the platform has more of a list than it gives, or may have.
    capped: bool = False


Flow: TypeAlias = Generator[Effect | _Note | Emit[T] | Place, Any, State | None]


@dataclass(frozen=True, slots=True)
class _End:
    """The end of a flow, with the checkpoint it returned.

    ``state`` is where to continue if the limit that stopped the flow is
    raised, or ``None`` if the flow has nothing more.
    """

    state: State | None = None


class _Answer(Enum):
    """What can be sent into a flow after an item."""

    ENOUGH = "enough"


#: The item was turned down, and so is the rest of its list.
ENOUGH: Final = _Answer.ENOUGH


def _next(
    flow: Flow[T],
    before: Callable[[], None] | None = None,
    note: Callable[[_Note], None] | None = None,
    answer: _Answer | None = None,
) -> Generator[Effect | _Note, Any, Emit[T] | Place | _End]:
    """Run ``flow`` up to its next item or place, or to its end.

    :param before: Called once, before the first effect is passed on, if
        the item needs one.
    :param note: Takes the notes, which are passed on like effects without it.
    :param answer: What to answer the item before with.
    """
    result: Any = answer
    error: BaseException | None = None
    while True:
        try:
            step = flow.throw(error) if error is not None else flow.send(result)
        except StopIteration as stop:
            return _End(stop.value)
        result, error = None, None
        if isinstance(step, (Emit, Place)):
            return step
        if note is not None and isinstance(step, _Note):
            note(step)
            continue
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


def advance(flow: Flow[T]) -> Generator[Effect | _Note, Any, Emit[T] | None]:
    """Run ``flow`` up to its next item.

    Effects pass through to the caller and their results (or exceptions) pass
    back in. Returns the next :class:`Emit`, or ``None`` when the flow ends.
    Use as ``emit = yield from advance(flow)``.
    """
    while True:
        step = yield from _next(flow)
        if not isinstance(step, Place):
            return step if isinstance(step, Emit) else None


class _Cap(NamedTuple):
    """The ``limit`` given to one step of a query, which stops each of its lists."""

    #: The step's place in the chain, counted from 0.
    step: int
    limit: int | None
    #: The name of the step's method.
    name: str


#: The limits that stopped lists which a query has gone past, by the place of their step in
#: the chain. A higher one would leave out what those lists still had.
_Cuts: TypeAlias = dict[str, int]


def _cuts(state: Any) -> _Cuts:
    """The limits that cut short what ``state`` has gone past, in any step."""
    if not isinstance(state, dict):
        return {}
    cut = state.get("cut")
    found = cut if isinstance(cut, dict) else {}
    waiting = state.get("waiting")
    for name in ("inner", "parent", "child"):
        found = _lowest(found, _cuts(state.get(name)))
    for place in waiting if isinstance(waiting, list) else ():
        found = _lowest(found, _cuts(place))
    return found


def _lowest(one: _Cuts, other: _Cuts) -> _Cuts:
    return {step: min(cuts[step] for cuts in (one, other) if step in cuts) for step in one | other}


def _past(cut: _Cuts, cap: _Cap | None) -> _Cuts:
    """``cut`` once the query goes past a list that ``cap`` stopped."""
    if cap is None or cap.limit is None:
        return cut
    return _lowest(cut, {str(cap.step): cap.limit})


def _capped(node: Node[T], cap: _Cap | None, since: int = 0) -> Node[T]:
    """``node`` with ``cap`` on each step in it that goes through several lists or skips errors.

    :param since: Leave alone what belongs to a step before this one in the chain.
    """

    def apply(node: Node[Any]) -> Node[Any]:
        if not isinstance(node, (Nested, Concat, Lookup, Skippable)) or node.cap == cap:
            return node
        return node if node.cap and node.cap.step < since else replace(node, cap=cap)

    return node.rewrite(apply)


def _id(item: Any) -> Any:
    """The ``id`` of an object, or a number or a string itself."""
    if isinstance(item, dict):
        return item.get("id")
    return item if isinstance(item, (int, str)) else None


def _name(item: Any, key: Callable[[Any], Any]) -> Any:
    """What a checkpoint calls ``item``, or ``None`` if ``key`` finds nothing to call it."""
    # Checkpoints work without it. A step that needs the key asks for it too, and
    # raises what is wrong with it.
    with contextlib.suppress(Exception):
        found = _plain(key(item))
        return json.dumps(found, sort_keys=True) if isinstance(found, (dict, list)) else found
    return None


def _item_name(item: Any, key: Callable[[Any], Any] | None) -> Any:
    """The id of an item, or else what ``key`` finds."""
    name = _name(item, _id)
    return _name(item, key) if name is None and key is not None else name


def _pass_over(client: Client, error: ApiError, cap: _Cap | None, parents: Sequence[Any]) -> _Note:
    """Log an error that a step carries on after, and note the ``parents`` it goes past."""
    log.warning("skipping after error: %s", error)
    # An iterator keeps these and a checkpoint file has them.
    hide = client._redactor.text
    step, text = cap.name if cap else None, hide(str(error))
    names = [hide(parent) if isinstance(parent, str) else parent for parent in parents]
    return _Note(skipped=tuple(Skipped(step, name, text) for name in names))


def _mark(data: Any) -> str:
    """A short hash that tells an item, or the dictionary of a request, from others."""
    text = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _marks(items: Sequence[Any], key: Callable[[Any], Any] | None) -> Counter[Any] | None:
    """The name and the mark of each item of a page, or ``None`` if an item has no name."""
    with contextlib.suppress(Exception):
        marks = Counter((_item_name(item, key), _mark(item)) for item in items)
        return None if any(name is None for name, _ in marks) else marks
    return None


def _alike(page: Counter[Any] | None, before: Counter[Any] | None) -> bool:
    """Whether two pages have the same items, going by their :func:`_marks`.

    The names have to be the same, and more than half of the items unchanged.
    Rows about one thing can share an id, such as a count for each day. And the
    counts of a few items can change between two requests for the same page.
    """
    if not page or not before:
        return False
    names, earlier = (Counter(name for name, _ in each.elements()) for each in (page, before))
    return names == earlier and 2 * (page & before).total() > page.total()


#: How many pages in a row may have the same items as the page before each of them. On a busy
#: list that is paged by number, new items can move a whole page down, so one or two mean nothing.
_SAME_PAGES = 3

_CIRCLE = (
    "the next page would have the items of an earlier one again, and the list would never end. "
    "The API may have no more items, or may ignore what asks for the next page. "
    "A limit stops the query before this error."
)


def _at_cap(client: Client, text: str, request: Request | None) -> _Note:
    """Log what the platform leaves out of a list, and note it."""
    if request is not None:
        text = f"{text} [{request.describe()}]"
    log.warning("%s: %s", client.name, client._redactor.text(text))
    return _Note(capped=True)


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

    When a response has items but no way to get the page after it, such as
    one that says there is another page and gives no cursor, ``parse``
    returns the error as :attr:`Page.problem` instead of raising it. The
    items of the page come first, and the error is raised after them, unless
    a limit has stopped the query by then. A run that continues from there
    asks for the same page again, to see whether the problem is still there.

    When the platform has more items but gives none after a page, as a search
    that stops at its first 1,000 results does, ``parse`` says so in
    :attr:`Page.capped`. The list ends after that page, the text goes to the
    log as a warning, and :attr:`QueryIterator.ended` is ``"cap"``. Use it
    only where the response shows that there is more.

    When a list may lack items and goes on all the same, as that of a search
    which ran out of time does, ``parse`` says so in :attr:`Page.partial`.
    The first such page of a run is logged, and :attr:`QueryIterator.ended` is
    ``"cap"`` too, unless a limit stops the query before that page.

    A checkpoint within a page holds the ids of the items given from it, so
    that a page that has gained or lost items by the time it is asked for
    again continues with those not given yet. An item given before that has
    moved to a later page is left out there. ``key`` finds an id for an item
    without an ``id``, and a :class:`Query` sets it to its own. Items that
    have neither are counted.

    A page whose next request is the one that got it ends the list. A list that
    goes round in circles raises :class:`~socialreaper.SchemaError` in the
    same way as a :attr:`Page.problem`: when the next request is one that this
    run has sent before, when three pages in a row have had the same items as
    the page before them, or when a page that ends the list has the same items
    as the page before. Two pages have the same items if they have the same
    ids and more than half of the items are unchanged. A later run starts with
    no memory of the requests, so it can go round once more, but it does not
    send the request that this one refused.
    """

    request: Request
    parse: Callable[..., Page[T]]
    carry: Any = field(default=None, kw_only=True)
    key: Callable[[Any], Any] | None = field(default=None, kw_only=True)

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        state = _fits(state, "paged", _PAGED, "given")
        if _is_done(state):
            return None
        request: Request | None = self.request
        given: list[Any] = []
        carry = self.carry
        refused: str | None = None
        size: str | None = None
        if state:
            if "request" in state:
                request = _restored(client, state["request"], self.request)
            given, carry = list(state["given"]), state.get("carry", carry)
            refused = state.get("refused")
            size = request.params.get(client._page_size_param or "")
            if not given and refused is None:
                request = self._sized(client, request, size)

        sent: set[str] = set()
        before: Counter[Any] | None = None
        same = 0
        warned = False
        while request is not None:
            sent.add(_mark(request.to_dict()))
            response = yield from client._exchange(request)
            page = self.parse(response) if self.carry is None else self.parse(response, carry)
            items, moved = _ungiven(page.items, given, self.key)
            # A consumer can change the items once it has them.
            marks = _marks(page.items, self.key)
            same = same + 1 if _alike(marks, before) else 0
            before = marks
            following, problem = None if page.capped else page.next, page.problem
            if following is not None:
                if wrong := url_problem(following.url):
                    message = f"the URL of the next page {wrong}"
                    problem = problem or client._failure(response, ResponseError, message=message)
                    following = None
                else:
                    following = client._onward(following, client._prepare(request).url)
            capped = bool(page.capped) and problem is None
            stop: str | None = None
            if following is not None and problem is None:
                # A checkpoint holds this one, so it is made without credentials.
                mark = _mark(_storable(client, following, self.request))
                ends = following == request
                circles = (
                    same > 0 if ends else _mark(following.to_dict()) in sent or same >= _SAME_PAGES
                )
                if circles or (mark == refused and not moved):
                    stop, problem = mark, client._failure(response, SchemaError, message=_CIRCLE)
                elif ends:
                    following = None
            if following is not None:
                following = self._sized(client, following, size)
            here = _storable(client, request, self.request)
            after = DONE
            if following is not None:
                after = self._place(_storable(client, following, self.request), moved, page.carry)
            if page.partial and not warned:
                # Before the first item, as what is missing can come before that.
                warned = True
                yield _at_cap(client, page.partial, request)
            if capped and not items:
                yield _at_cap(client, page.capped, request)
            for position, (item, name) in enumerate(items, 1):
                given = [*given, name]
                last = position == len(items) and problem is None
                if last and capped:
                    # Before the item, as nothing goes back to this list from the place after it.
                    yield _at_cap(client, page.capped, request)
                yield Emit(item, after if last else self._place(here, given, carry, stop))
            if problem is not None:
                if stop is not None and not items:
                    yield Place(self._place(here, given, carry, stop))
                raise problem
            if not items and following is not None:
                yield Place(after)
            given, request, carry, refused = moved, following, page.carry, None
        return None

    def _sized(self, client: Client, request: Request, size: str | None) -> Request:
        """``request`` in the page size of this run, if it has the ``size`` of the one before.

        A page that the earlier run stopped in is asked for as it was, and only
        those after it in another size. A size that the API put into its link
        stays as it is.
        """
        name = client._page_size_param
        new = self.request.params.get(name) if name else None
        if name is None or new is None or size is None or request.params.get(name) != size:
            return request
        return request.with_params(**{name: new})

    def _place(
        self, request: dict[str, Any], given: list[Any], carry: Any, refused: str | None = None
    ) -> State:
        """The checkpoint for a place in a page.

        :param request: The request for the page, without credentials.
        :param refused: The mark of the request for the page after it, if that is not to be sent.
        """
        place: State = {"request": request, "given": given}
        if self.carry is not None:
            place["carry"] = carry
        return place if refused is None else {**place, "refused": refused}


def _storable(client: Client, request: Request, first: Request) -> dict[str, Any]:
    """``request`` for a checkpoint, without the credentials of ``client``.

    An API can repeat them in the link to the next page. ``lost`` names what is left out
    and :func:`_restored` cannot get from ``first``, the first request of the same step.
    """
    kept = request.to_dict()
    given = first.to_dict()
    lost: list[str] = []
    for part in ("params", "headers", "json", "data"):
        if isinstance(kept.get(part), dict):
            lost += client._redactor.lost(kept[part], given.get(part) or {})
            kept[part] = client._redactor.kept(kept[part])
    return {**kept, "lost": lost} if lost else kept


def _restored(client: Client, saved: Mapping[str, Any], first: Request) -> Request:
    """The request that :func:`_storable` gave ``saved`` for.

    :param first: The first request of the same step, which has what the caller gave of
        the credentials of the client. The auth adds them to any request by itself.
    :raises ConfigurationError: If something was left out that ``first`` does not have.
    """
    request = dict(saved)
    if lost := request.pop("lost", None):
        raise ConfigurationError(
            f"this checkpoint has no place to continue from: {', '.join(lost)} of the next "
            "request had a credential of the client in it, which a checkpoint does not keep. "
            "Start again without the checkpoint"
        )
    for part, given in first.to_dict().items():
        if isinstance(given, dict):
            kept = client._redactor.kept(given)
            held = {name: value for name, value in given.items() if name not in kept}
            if held:
                request[part] = {**(request.get(part) or {}), **held}
    return Request.from_dict(request)


def _ungiven(
    items: Sequence[T], given: Sequence[Any], key: Callable[[Any], Any] | None
) -> tuple[list[tuple[T, Any]], list[Any]]:
    """The items that ``given`` does not name, each with its own name.

    Also the names in ``given`` that none of the items has. An item without
    a name takes the place of one given without a name.
    """
    left = Counter(given)
    found = []
    for item in items:
        name = _item_name(item, key)
        if left[name] > 0:
            left[name] -= 1
        else:
            found.append((item, name))
    return found, [name for name in left.elements() if name is not None]


@dataclass(frozen=True)
class Ending(Node[T]):
    """Another node's items, ending instead of failing at an error that ``when`` matches.

    For a list whose end the API reports as an error. ``warning`` says what
    happened, for a list that has more items than the API will give. It is
    logged with the error and the request, and the query has ended at a cap, as
    with :attr:`Page.capped`.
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
                yield _at_cap(client, f"{self.warning}: {exc.message}", exc.request)
            return None


@dataclass(frozen=True)
class Skippable(Node[T]):
    """Another node's items, or none if it fails with an error that ``skip`` matches.

    For what a query starts from when that is one thing which may be missing,
    such as an account, so that :meth:`Query.skip_errors` covers it. A list or
    a search does not belong in one: if it fails part way, the items that it
    did not get to would be missing. ``skip`` is as in :class:`Nested`.
    """

    node: Node[T]
    skip: tuple[SkipRule, ...] = ()
    #: The step that this belongs to, which a :class:`Query` sets.
    cap: _Cap | None = field(default=None, repr=False)

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        try:
            return (yield from self.node.flow(client, state))
        except ApiError as exc:
            if not _skips(self.skip, exc):
                raise
            yield _pass_over(client, exc, self.cap, [None])
            return None


@dataclass(frozen=True)
class Nested(Node[U], Generic[T, U]):
    """For each item of ``parent``, the items of the node that ``child`` makes for it.

    With ``batch``, parent items are taken that many at a time and ``child``
    receives a list, for APIs that look up several ids in one request. If
    the parents fail part way through a batch, the items of those taken so
    far come first and the error is raised after them. After an error that
    another request would most likely get as well, such as a quota that is
    used up, it is raised at once, and a later run comes back to them.

    Errors that ``skip`` matches end that parent's children and move on to
    the next parent instead of stopping the whole query. Each entry of
    ``skip`` is an error class or a function that takes the error and says
    whether to skip it.

    When a limit stopped the children of the last parent, the flow returns
    that place, so that a run with a higher limit continues them. It does not
    go back to the parents before the last one. Once it has gone past one
    whose children a limit stopped, its checkpoints hold that limit, and it
    never says that it is done, so that :class:`Query` can refuse a higher
    one instead of leaving a gap.

    With ``key``, a checkpoint among a parent's children also holds that
    parent's key, or the keys of the batch. When the flow continues and other
    parents come first, because the list has new ones, they are taken from
    the beginning and the place waits for the parent it belongs to. If that
    one never comes, because it was deleted or a :meth:`Query.where` now
    drops it, the place is not used.
    """

    parent: Node[T]
    child: Callable[[Any], Node[U]]
    batch: int | None = None
    skip: tuple[SkipRule, ...] = ()
    parent_key: str | None = None
    key: Callable[[Any], Any] | None = None
    #: Reads the key of a child item, for the lists that the items come from.
    child_key: Callable[[Any], Any] | None = None
    #: The limit on each parent's children, which a :class:`Query` sets.
    cap: _Cap | None = field(default=None, repr=False)

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, parent=self.parent.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[U]:
        state = _fits(state, "nested", _NESTED, "parent")
        if _is_done(state):
            return None
        if state and _is_done(state["parent"]):
            return state
        start: State | None = state["parent"] if state else None
        # The places among the children of parents that have not come yet.
        waiting: list[State] = list(state.get("waiting") or ()) if state else []
        if state and state.get("child") is not None:
            waiting.insert(0, {name: state[name] for name in ("child", "key") if name in state})
        parents = self.parent.flow(client, start)
        early: Emit[T] | None = None
        end: _End | None = None
        # Where the children of the latest parent stopped at their limit, if they did.
        last: State | None = None
        # The limits that stopped the children of parents before it.
        cut: _Cuts = state.get("cut") or {} if state else {}
        # What was left out among the parents of a batch. A run that stops within the batch
        # goes through them again, so it waits until a checkpoint is past them.
        held: list[_Note] = []
        while end is None:
            values: list[T] = []
            names: list[Any] = []
            place: State | None = None
            after: State = DONE
            size = self.batch or 1
            problem: ApiError | None = None
            while len(values) < size:
                try:
                    note = held.append if values else None
                    step = early or (yield from _next(parents, note=note))
                except ApiError as exc:
                    # A batch that was stopped in is not cut short: its place is for all of it.
                    if not values or place is not None or isinstance(exc, _NO_USE_ASKING):
                        raise
                    problem = exc
                    break
                early = None
                if isinstance(step, _End):
                    end = step
                    break
                if last is not None:
                    last, cut = None, _past(cut, self.cap)
                if isinstance(step, Place):
                    if values:
                        after = step.state
                    else:
                        start = step.state
                        yield Place(self._after(start, waiting, cut))
                    continue
                name = _name(step.value, self.key) if self.key else None
                found = next((one for one in waiting if self._belongs(one, name)), None)
                if not values:
                    place = found
                    if self.batch and found is not None and "key" in found:
                        # The batch that was stopped in is made up as it was.
                        size = len(found["key"])
                elif found is not place:
                    early = step
                    break
                values.append(step.value)
                names.append(name)
                after = step.state
            if not values:
                break
            waiting = [one for one in waiting if one is not place]
            mark = names if self.batch else names[0]
            node = _capped(self.child(values if self.batch else values[0]), self.cap)
            if self.child_key is not None:
                node = _keyed(node, self.child_key)
            # The parents' own list can be past a place that ``start`` is still before.
            passed = _lowest(cut, _cuts(after))
            children = node.flow(client, place["child"] if place else None)
            source = object()
            try:
                while True:
                    produced = yield from _next(children)
                    if isinstance(produced, _End):
                        if produced.state is not None:
                            last = self._among(start, produced.state, mark, waiting, passed)
                        break
                    if _is_done(produced.state):
                        while held:
                            yield held.pop(0)
                        position = self._after(after, waiting, cut)
                    else:
                        position = self._among(start, produced.state, mark, waiting, passed)
                    if isinstance(produced, Place):
                        yield Place(position)
                        continue
                    value = produced.value
                    if self.parent_key and self.key and not self.batch and isinstance(value, dict):
                        value = cast("U", self._with_parent(value, self.key(values[0])))
                    if (yield Emit(value, position, source)) is ENOUGH:
                        children.close()
                        break
            except ApiError as exc:
                if not _skips(self.skip, exc):
                    raise
                # Without a key, a parent is known by its id if it has one.
                passed_over = names if self.key else [_name(value, _id) for value in values]
                yield _pass_over(client, exc, self.cap, passed_over)
            while held:
                yield held.pop(0)
            start = after
            if last is None:
                yield Place(self._after(after, waiting, cut))
            if problem is not None:
                raise problem
        if last is not None:
            return last
        if end is not None and end.state is not None:
            return self._after(end.state, waiting, cut)
        return self._after(DONE, waiting, cut) if cut else None

    def _with_parent(self, item: Item, parent: Any) -> Item:
        """``item`` with the id of its parent under ``parent_key``."""
        key = cast("str", self.parent_key)
        if key not in item:
            return {**item, key: parent}
        # An API can give the same id as a number in one place and as text in another.
        if str(item[key]) != str(parent):
            raise ConfigurationError(
                f"an item already has something else under {key!r}, where the id of its parent "
                f"would go. Choose another key, such as {'parent_' + key!r}."
            )
        return item

    def _belongs(self, place: State, name: Any) -> bool:
        """Whether ``place`` is among the children of the parent called ``name``."""
        if self.key is None or "key" not in place:
            return True
        key = place["key"]
        return isinstance(key, list) and name in key if self.batch else name == key

    def _among(
        self, start: State | None, child: State, mark: Any, waiting: list[State], cut: _Cuts
    ) -> State:
        """The checkpoint for a place among the children of the parent that ``mark`` names."""
        place: State = {"parent": start, "child": child}
        if self.key is not None:
            place["key"] = mark
        if waiting:
            place["waiting"] = waiting
        return {**place, "cut": cut} if cut else place

    @staticmethod
    def _after(parent: State, waiting: list[State], cut: _Cuts) -> State:
        """The checkpoint for a place between two parents, or after the last one."""
        place: State = {"parent": parent, "child": None}
        if _is_done(parent):
            return {**place, "cut": cut} if cut else DONE
        if waiting:
            place["waiting"] = waiting
        return {**place, "cut": cut} if cut else place


@dataclass(frozen=True)
class Lookup(Node[U], Generic[T, U]):
    """The one object that each item of ``parent`` leads to, looked up ``size`` at a time.

    For APIs that take several ids in one request. ``wants`` reads the id to
    ask for from an item of ``parent``, or ``None`` if it has none, and
    ``fetch`` makes the node that asks for a list of them. ``has`` reads the
    same id from an object that comes back. Both read ``id`` unless told
    otherwise, and an item that is a number or a string is its own id.

    Objects can come back in any order, and an id that brings nothing back is
    passed over. With ``named``, for ids that the caller gave, that is a
    :class:`~socialreaper.NotFoundError` after the objects of the same request,
    which ``skip`` can match. An id is asked for once for every ``size``
    parents, however many of them name it.

    ``same`` turns an id into the form in which the two are compared, such as
    ``str.casefold`` for names whose case the API ignores. ``has`` can return a
    tuple, for objects that can be asked for by one of several ids.

    A checkpoint holds the ids that are still to be given and the place after
    the parents they came from, so it does not depend on those parents being
    there again. ``skip`` is as in :class:`Nested`, for one request. If the
    parents fail before there are ``size`` of them, the objects of those taken
    so far come first, as with a batch there.

    One request can have ids from the lists of several parents. An object that is
    turned down with ``ENOUGH`` ends those that its id is from. The ids of a
    checkpoint do not say where they are from, so there it ends nothing.
    """

    parent: Node[T]
    fetch: Callable[[list[Any]], Node[U]]
    size: int
    wants: Callable[[Any], Any] = _id
    has: Callable[[Any], Any] = _id
    skip: tuple[SkipRule, ...] = ()
    same: Callable[[str], str] = str
    named: bool = False
    #: The step that this belongs to, which a :class:`Query` sets.
    cap: _Cap | None = field(default=None, repr=False)

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, parent=self.parent.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[U]:
        state = _fits(state, "lookup", _LOOKUP, "left")
        if _is_done(state):
            return None
        place: State | None = state["parent"] if state else None
        left: list[Any] = list(state["left"]) if state else []
        # The ids of the parents taken so far for one request, or None once it is made up.
        asked: list[Any] | None = state.get("asked") if state else []
        parents = self.parent.flow(client, place)
        end: _End | None = None
        # The lists that each id of a request is from, and those that have been ended.
        sources: dict[str | None, set[object]] = {}
        over: set[object] = set()
        latest: object = None
        while end is None:
            asked = None if asked is None else list(asked)
            problem: ApiError | None = None
            while asked is not None and len(asked) < self.size:
                try:
                    answer = ENOUGH if latest in over else None
                    step = yield from _next(parents, answer=answer)
                except ApiError as exc:
                    if not left or isinstance(exc, _NO_USE_ASKING):
                        raise
                    problem = exc
                    break
                if isinstance(step, _End):
                    end = step
                    break
                place = step.state
                # The answer is to an item. After a place, a step in between can be at another.
                latest = step.source if isinstance(step, Emit) else None
                if isinstance(step, Emit) and latest not in over:
                    id = _plain(self.wants(step.value))
                    if id is not None and self._form(id) not in map(self._form, asked):
                        left.append(id)
                    asked.append(id)
                    if latest is not None and id is not None:
                        sources.setdefault(self._form(id), set()).add(latest)
                yield Place(self._place(place, left, asked))
            else:
                asked = None
            if left:
                items = self.fetch(list(left)).flow(client, None)
                # Without this many objects, those left were not found. If one has no id or
                # another than was asked for, there is no telling which are missing.
                expected = len(left) if self.named else 0
                wanted = set(map(self._form, left))
                try:
                    while True:
                        produced = yield from _next(items)
                        if isinstance(produced, _End):
                            break
                        if isinstance(produced, Emit):
                            has = self.has(produced.value)
                            got = {self._form(id) for id in (has if type(has) is tuple else [has])}
                            left = [id for id in left if self._form(id) not in got]
                            expected = 0 if got.isdisjoint(wanted) else expected - 1
                            source = set().union(*(sources.get(form, ()) for form in got))
                            if source and source <= over:
                                continue
                            state = self._place(place, left, asked)
                            one = next(iter(source), None)
                            if (yield Emit(produced.value, state, one)) is ENOUGH:
                                over |= source
                                left = [id for id in left if not self._is_over(id, sources, over)]
                    if left and expected > 0:
                        raise _not_found(client, left)
                except ApiError as exc:
                    if not _skips(self.skip, exc):
                        raise
                    yield _pass_over(client, exc, self.cap, left)
                left = []
                sources.clear()
                yield Place(self._place(place, left, asked))
            if problem is not None:
                raise problem
            if end is None:
                asked = []
        return None if end.state is None else self._place(end.state, [], asked)

    def _form(self, id: Any) -> str | None:
        return None if id is None else self.same(str(id))

    def _is_over(
        self, id: Any, sources: Mapping[str | None, set[object]], over: set[object]
    ) -> bool:
        """Whether every list that an id is from has been ended."""
        found = sources.get(self._form(id))
        return bool(found) and found <= over

    @staticmethod
    def _place(parent: State | None, left: list[Any], asked: list[Any] | None) -> State:
        if _is_done(parent) and not left:
            return DONE
        place: State = {"parent": parent, "left": list(left)}
        return place if asked is None else {**place, "asked": list(asked)}


def _not_found(client: Client, ids: Sequence[Any]) -> NotFoundError:
    names = ", ".join(map(str, ids[:10]))
    more = f" and {len(ids) - 10} more" if len(ids) > 10 else ""
    message = client._redactor.text(f"nothing found for {names}{more}")
    return NotFoundError(message, platform=client.name)


def _keyed(node: Node[T], key: Callable[[Any], Any]) -> Node[T]:
    """``node`` with ``key`` given to the lists its items come from, where they have none."""
    if isinstance(node, Paged):
        return node if node.key is not None else replace(node, key=key)
    if isinstance(node, Nested):
        return node if node.child_key is not None else replace(node, child_key=key)
    if isinstance(node, (Limited, Ending, Skippable, Filtered, TakeWhile)):
        return replace(node, node=_keyed(node.node, key))
    if isinstance(node, Concat):
        return replace(node, nodes=[_keyed(inner, key) for inner in node.nodes])
    return node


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
            if isinstance(step, _Note):
                # The run that gave the items passed over now has noted what came before them.
                if count >= skip:
                    yield step
                continue
            count += 1
            if count > skip:
                yield Emit(step, {"skip": count})


@dataclass(frozen=True)
class Fixed(Node[T]):
    """Items that are already known, with no request at all.

    A checkpoint holds the index of the next item, and the item itself if it
    is a number or a string, such as an id. If the list has gained or lost
    others by the next run, it continues at the same item.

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
        start = int(state["index"]) if state else 0
        if state and "next" in state:
            places = [n for n, item in enumerate(self.items) if item == state["next"]]
            start = min(places, key=lambda n: abs(n - start), default=start)
        for position in range(start, len(self.items)):
            yield Emit(self.items[position], self._place(position + 1))
        return None

    def _place(self, index: int) -> State:
        if index >= len(self.items):
            return DONE
        item = self.items[index]
        return {"index": index, "next": item} if isinstance(item, (int, str)) else {"index": index}


@dataclass(frozen=True)
class Concat(Node[T]):
    """The items of several nodes, one node after another.

    It does not go back to a node before the last one that a limit stopped.
    Its checkpoints then hold that limit, as those of :class:`Nested` do.
    """

    nodes: Sequence[Node[T]]
    #: The limit on each node, which a :class:`Query` sets.
    cap: _Cap | None = field(default=None, repr=False)

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, nodes=[node.rewrite(fn) for node in self.nodes]))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        state = _fits(state, "concatenated", _CONCAT, "node")
        if _is_done(state):
            return None
        start = int(state.get("node", 0)) if state else 0
        inner_state: State | None = state.get("inner") if state else None
        cut: _Cuts = state.get("cut") or {} if state else {}
        end: State | None = None
        for number in range(start, len(self.nodes)):
            if end is not None:
                cut = _past(cut, self.cap)
            inner = self.nodes[number].flow(client, inner_state)
            inner_state = None
            while True:
                emit = yield from _next(inner)
                if isinstance(emit, _End):
                    end = emit.state
                    break
                done = _is_done(emit.state)
                yield replace(emit, state=self._place(number, None if done else emit.state, cut))
        if end is not None:
            return self._place(len(self.nodes) - 1, end, cut)
        return self._place(len(self.nodes) - 1, None, cut) if cut else None

    def _place(self, number: int, inner: State | None, cut: _Cuts) -> State:
        """The checkpoint for a place in a node, or after it if ``inner`` is ``None``."""
        if inner is None:
            number += 1
            if number >= len(self.nodes) and not cut:
                return DONE
        place: State = {"node": number, "inner": inner}
        return {**place, "cut": cut} if cut else place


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
        answer = None
        while True:
            emit = yield from _next(inner, answer=answer)
            if isinstance(emit, _End):
                return None if emit.state is None else {"inner": emit.state, "count": count}
            count += isinstance(emit, Emit)
            position = DONE if _is_done(emit.state) else {"inner": emit.state, "count": count}
            answer = yield replace(emit, state=position)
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
        answer = None
        while True:
            emit = yield from _next(inner, answer=answer)
            if isinstance(emit, _End):
                return emit.state
            if isinstance(emit, Emit):
                emit = Emit(self.fn(emit.value), emit.state, emit.source)
            answer = yield emit


@dataclass(frozen=True)
class Filtered(Node[T]):
    """Another node's items, without those that ``keep`` turns down."""

    node: Node[T]
    keep: Callable[[T], bool]

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        inner = self.node.flow(client, state)
        answer = None
        while True:
            emit = yield from _next(inner, answer=answer)
            if isinstance(emit, _End):
                return emit.state
            keeps = isinstance(emit, Place) or self.keep(emit.value)
            answer = yield emit if keeps else Place(emit.state)


@dataclass(frozen=True)
class TakeWhile(Node[T]):
    """Another node's items up to the first that ``keep`` turns down.

    If the items are from a list for each parent, that ends the list which the
    item is from, and those of the parents after it follow. The flow has nothing
    more after the end of its only list. If a limit has cut short a list that it
    went past, it returns the place before that item all the same, as
    :class:`Nested` does, so that :class:`Query` can refuse a higher limit.
    """

    node: Node[T]
    keep: Callable[[T], bool]

    def rewrite(self, fn: Callable[[Node[Any]], Node[Any]]) -> Node[Any]:
        return fn(replace(self, node=self.node.rewrite(fn)))

    def flow(self, client: Client, state: State | None) -> Flow[T]:
        inner = self.node.flow(client, state)
        place = state
        goes_on = _has_sources(self.node)
        answer = None
        while True:
            step = yield from _next(inner, answer=answer)
            if isinstance(step, _End):
                return step.state
            if isinstance(step, Emit) and not self.keep(step.value):
                if goes_on:
                    answer = ENOUGH
                    continue
                inner.close()
                return place if _cuts(step.state) else None
            place = step.state
            answer = yield step


def _has_sources(node: Node[Any]) -> bool:
    """Whether the items of ``node`` are from a list for each parent, and not from one list."""
    *_, last = _down(node)
    return isinstance(last, Nested) and last.key is not None


def _down(node: Node[Any]) -> Iterator[Node[Any]]:
    """``node`` and what it takes its items from, down to the node that makes the lists."""
    while True:
        yield node
        if isinstance(node, (Limited, Mapped, Filtered, TakeWhile, Ending, Skippable)):
            node = node.node
        elif isinstance(node, Lookup):
            node = node.parent
        else:
            return


def run_sync(steps: Generator[Effect | _Note, Any, R], client: Client) -> R:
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
                elif isinstance(effect, _Note):
                    result = None
                else:
                    with client._redactor.active():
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


async def run_async(steps: Generator[Effect | _Note, Any, R], client: Client) -> R:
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
                elif isinstance(effect, _Note):
                    result = None
                else:
                    with client._redactor.active():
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


#: How many skipped parents an iterator and a checkpoint file name. The rest are counted.
FIRST_SKIPPED = 100


@dataclass(frozen=True, slots=True)
class _LeftOut:
    """What a query has left out up to some place, over all the runs that led there."""

    #: Whether the platform has more of a list than it gives, or may have.
    capped: bool = False
    #: How many parents were skipped, and the first of them.
    skipped: int = 0
    first_skipped: tuple[Skipped, ...] = ()

    def adding(self, note: _Note) -> _LeftOut:
        room = FIRST_SKIPPED - len(self.first_skipped)
        return _LeftOut(
            self.capped or note.capped,
            self.skipped + len(note.skipped),
            self.first_skipped + note.skipped[:room],
        )

    def saved(self) -> dict[str, Any]:
        """The fields of a checkpoint file that hold this."""
        return {
            "capped": self.capped,
            "skipped": self.skipped,
            "first_skipped": [asdict(skipped) for skipped in self.first_skipped],
        }

    @classmethod
    def read(cls, data: Mapping[str, Any]) -> _LeftOut:
        """What the fields of a checkpoint file say, or nothing if it has none of them."""
        first = tuple(
            Skipped(one.get("step"), one.get("parent"), str(one.get("error")))
            for one in data.get("first_skipped") or ()
        )
        return cls(bool(data.get("capped")), int(data.get("skipped") or 0), first)


_NOT_BOTH = (
    "resume() and resumable() cannot be combined: a checkpoint file has a place of its own to "
    "continue from. Use resumable() alone, from the first run on"
)

#: The version of the checkpoint file's format. Files of another version are refused.
_FILE_VERSION = 4


class _Output(Protocol):
    """A writer that says in the checkpoint file of a query how far its files go."""

    def _mark(self) -> None:
        """Take what is written so far as what goes with the checkpoint of this moment."""

    def _written(self) -> dict[str, Any]:
        """The files with their sizes at the last :meth:`_mark`, for the checkpoint file."""


#: What the latest iterator of this process for each checkpoint file keeps it with.
_KEPT: weakref.WeakValueDictionary[str, _CheckpointFile] = weakref.WeakValueDictionary()


class _CheckpointFile:
    """The file that keeps a query's checkpoint between runs, for one iterator.

    :param every: Seconds between saves while the query runs, or ``None`` to
        save before each request.
    :param query: The fingerprint of the query that the file belongs to.
    :param limits: Every limit that the query has.
    """

    def __init__(
        self, path: Path, every: float | None, query: str, limits: Sequence[int | None]
    ) -> None:
        self.path = path
        self.every = every
        self._query = query
        self._limits = list(limits)
        #: Items collected by earlier runs.
        self.before = 0
        #: What earlier runs left out.
        self.left_out = _LeftOut()
        #: Why the last run stopped.
        self.ended: Ended | None = None
        #: Whether earlier runs got all that this query can give.
        self.finished = False
        #: What :meth:`_Output._written` gave for the last save.
        self.written: dict[str, Any] = {}
        _KEPT[os.path.realpath(path)] = self

    def load(self) -> State | None:
        """The checkpoint in the file, or ``None`` if there is no file.

        :raises OSError: If the file cannot be read, or not be written later.
        """
        if not self.path.is_file():
            check_writable(self.path)
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            check_writable(self.path)
        except ValueError:
            data = None
        if not isinstance(data, dict) or "checkpoint" not in data:
            raise ConfigurationError(
                f"{self.path} is not a checkpoint file; use another file, or delete this one"
            )
        if data.get("version") != _FILE_VERSION:
            raise ConfigurationError(
                f"{self.path} was written by another version of socialreaper, and this one "
                "cannot continue it; delete it to start again, or use another file"
            )
        if data.get("query") != self._query:
            raise ConfigurationError(
                f"{self.path} holds the checkpoint of a different query, one with other steps, "
                "arguments or source; delete it to start this one, or use another file"
            )
        self.before = int(data.get("items") or 0)
        self.left_out = _LeftOut.read(data)
        self.ended = data.get("ended")
        self.written = data.get("written") or {}
        # Limits that are no higher than those that stopped a run have nothing more to give.
        then = data.get("finished")
        self.finished = _is_done(data["checkpoint"]) or (
            isinstance(then, list)
            and len(then) == len(self._limits)
            and all(
                old is None or (new is not None and new <= old)
                for old, new in zip(then, self._limits, strict=True)
            )
        )
        return data["checkpoint"]

    @property
    def output_is_made(self) -> bool:
        """Whether the output has every item that the checkpoint has gone past.

        One that is made from rows is not if the last run was killed. That run may have
        saved the checkpoint after its last item, and had the output still to make.
        """
        size = (self.written.get("output") or {}).get("size", 0)
        return size is not None and ("rows" not in self.written or self.ended is not None)

    def save(
        self,
        checkpoint: State | None,
        items: int,
        left_out: _LeftOut,
        ended: Ended | None,
        written: dict[str, Any] | None,
    ) -> None:
        """Write the file, unless a later iterator keeps it now.

        :param items: How many items this run has collected.
        :param written: What the writer of the items says of its files, if there is one.
        """
        if _KEPT.get(os.path.realpath(self.path)) is not self:
            return
        self.written = self.written if written is None else written
        data = {
            "version": _FILE_VERSION,
            "query": self._query,
            "items": self.before + items,
            "ended": ended,
            **left_out.saved(),
            "finished": self._limits if ended in ("complete", "limit", "cap") else None,
            "written": self.written,
            "checkpoint": checkpoint,
        }
        text = json.dumps(data)
        try:
            with replacing(self.path, encoding="utf-8") as file:
                file.write(text)
        except OSError as exc:
            raise OSError(exc.errno, exc.strerror, str(self.path)) from exc


#: One step of a query as the caller asked for it: the method's name, its arguments by name
#: and, if it has any, a list of those that can only be given by position.
_Step: TypeAlias = tuple[str, dict[str, Any]] | tuple[str, dict[str, Any], list[Any]]

#: Where an object is in memory, as its ``repr`` says. Windows writes it in capitals.
_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


def _fingerprint(query: Query[Any]) -> str:
    """Tells queries apart across runs.

    A query is known by its platform, where the client gets its data (such
    as a Mastodon instance or a Stack Exchange site), and the steps it was
    built from, with the arguments given to each: what was asked for, not
    how it is fetched. An argument that can only be given by position counts
    without its name, so that the name can change. The numbers given as
    limits are left out so that they can change between runs, and so are the
    page sizes that follow from limits and from the client's ``page_size``.
    Whether a step has a limit at all is kept, since that can change how the
    step is fetched and what its checkpoints hold. The credentials that the
    client was given do not count either. A query built some other way, from
    nodes of the caller's own, is known by the requests in them.

    :meth:`Query.map`, :meth:`Query.where` and :meth:`Query.select` are
    left out, so that the functions and paths given to them can change
    between runs.
    """
    source = query._client._source()
    if query._steps is not None:
        where = [query._client.name, source]
        text = json.dumps([*where, query._steps], sort_keys=True, default=str)
    else:

        def bare(node: Node[Any]) -> Node[Any]:
            if isinstance(node, Paged):
                return replace(node, request=cast("Any", node.request.to_dict()))
            return _without_shaping(node)

        node = query._node.rewrite(bare)
        text = source + _ADDRESS.sub("", repr(node))
        text = re.sub(r"\blimit=\d+", "limit=n", text)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _without_shaping(node: Node[Any]) -> Node[Any]:
    """``node`` without a step that changes or drops items, which never touches checkpoints."""
    return node.node if isinstance(node, (Mapped, Filtered, TakeWhile, Skippable)) else node


def _is_shaped(node: Node[Any]) -> bool:
    """Whether :meth:`Query.map` or :meth:`Query.select` made the items of ``node``."""
    found = False

    def look(inner: Node[Any]) -> Node[Any]:
        nonlocal found
        found = found or (isinstance(inner, Mapped) and not inner.keeps_keys)
        return inner

    node.rewrite(look)
    return found


def _check_function(method: str, fn: Any, takes: str = "a function", each: str = "item") -> None:
    """Refuse ``fn`` for ``method`` unless it is an ordinary function to call on each item.

    :param takes: What the method takes, for the error.
    :param each: What the function is called on.
    :raises ConfigurationError: If it is not callable, or is ``async def``.
    """
    if not callable(fn):
        raise ConfigurationError(f"{method}() takes {takes}, not {fn!r}")
    if any(
        inspect.iscoroutinefunction(candidate) or inspect.isasyncgenfunction(candidate)
        for candidate in (fn, type(fn).__call__)
    ):
        raise ConfigurationError(
            f"{method}() takes an ordinary function, not an async one: it is called as each "
            f"{each} arrives"
        )


def _test(method: str, keep: Callable[[T], bool]) -> Callable[[T], bool]:
    """``keep`` as ``method`` calls it on each item.

    :raises ConfigurationError: As :func:`_check_function` does. When called,
        if ``keep`` returns something to await.
    """
    _check_function(method, keep)

    def test(item: T) -> bool:
        result = keep(item)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise ConfigurationError(
                f"{method}() got something to await from its function, which is never true "
                "or false; give it an ordinary function"
            )
        return bool(result)

    return test


def _check_limit(limit: Any) -> None:
    """Refuse a limit that is neither ``None`` nor a whole number of 0 or more.

    :raises ConfigurationError: If it is something else, such as a string, a
        fraction or a negative number.
    """
    if limit is None:
        return
    if isinstance(limit, bool) or not isinstance(limit, SupportsIndex) or operator.index(limit) < 0:
        raise ConfigurationError(
            f"limit must be a whole number of 0 or more, or None for no limit, not {limit!r}"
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
    return _ADDRESS.sub("", repr(value))


class _Cursor(Generic[T]):
    """What the synchronous and asynchronous iterators share."""

    def __init__(
        self,
        client: Client,
        node: Node[T],
        checkpoint: State | None,
        file: _CheckpointFile | None = None,
    ) -> None:
        self._client = client
        self._node = node
        self._flow: Flow[T] | None = None
        self._file = file
        self._finished = _is_done(checkpoint) or (file is not None and file.finished)
        # A writer that puts the items into a file. It saves the last checkpoint itself,
        # once the file is complete.
        self._output: _Output | None = None
        self._saved_at = time.monotonic()
        self._items = 0
        #: Where to resume after the last item returned, or further on if the
        #: query was stopped while it looked for the next. ``None`` before the
        #: first request.
        self.checkpoint: State | None = checkpoint
        # What was left out before ``checkpoint``, and with what the flow has noted since.
        self._left_out = self._noted = file.left_out if file else _LeftOut()
        #: Why the run stopped, or ``None`` while it goes on:
        #:
        #: - ``"complete"``: the query has given all there is, or has come to
        #:   the end that :meth:`Query.take_while` or a step's ``since`` sets.
        #: - ``"limit"``: a limit stopped it, or one of its lists, and there
        #:   may be more. A list with as many items as its limit counts as
        #:   complete if the API had said by then that there are no more.
        #: - ``"cap"``: a list ended at a cap of the platform, which has more
        #:   items than it gives, or a search ran out of time and may have
        #:   missed some. A warning in the log says which list. That goes
        #:   before a limit. Not every platform says that it has more, so a
        #:   query that ended at a cap can be ``"complete"``.
        #: - ``"error"``: an error was raised. :attr:`checkpoint` is where to
        #:   continue.
        #: - ``"stopped"``: the caller closed the iterator, or something
        #:   interrupted it, such as Ctrl-C or the end of its task.
        #:
        #: Asking for the next item after an error continues the run. After a
        #: ``break`` it is ``None`` until the iterator is closed.
        self.ended: Ended | None = None
        if self._finished:
            done = file is None or _is_done(checkpoint)
            self.ended = self._at_end(None) if done else file.ended
        # The checkpoint, the item count and what was left out as of the last item the
        # caller has finished with, which is what the checkpoint file records.
        self._handled: tuple[State | None, int, _LeftOut] = (checkpoint, 0, self._left_out)
        self._began = self._on_file = self._handled
        self._unsaved = False

    @property
    def skipped(self) -> int:
        """How many parents the query has gone past because of an error.

        :meth:`Query.skip_errors` and some edges do that. A parent counts if
        it failed after some of its items too. If one request was for several
        parents, each of them counts. For a :meth:`Query.resumable` query
        this covers the earlier runs too, as :attr:`ended` does for a cap.
        """
        return self._left_out.skipped

    @property
    def first_skipped(self) -> tuple[Skipped, ...]:
        """The first 100 of the :attr:`skipped` parents, each with its error.

        Each is a :class:`~socialreaper.query.Skipped`, with the ``step`` that
        failed, the id of the ``parent`` and the text of the ``error``.
        """
        return self._left_out.first_skipped

    def _at_end(self, end: State | None) -> Ended:
        """Why a flow ended that returned ``end``."""
        if self._left_out.capped:
            return "cap"
        return "complete" if end is None else "limit"

    def _note(self, note: _Note) -> None:
        self._noted = self._noted.adding(note)

    def save_checkpoint(self) -> None:
        """Write :attr:`checkpoint` to the query's checkpoint file, if it has one.

        Queries made with :meth:`Query.resumable` do this by themselves.
        """
        self._handle(self.checkpoint, self._items)
        self._save()

    def _handle(self, checkpoint: State | None, items: int) -> None:
        self._handled = (checkpoint, items, self._left_out)
        self._unsaved = True
        if self._output is not None:
            self._output._mark()

    def _save(self) -> None:
        """Write what the caller has finished with to the checkpoint file."""
        if self._file is not None:
            written = None if self._output is None else self._output._written()
            self._file.save(*self._handled, self.ended, written)
            self._saved_at = time.monotonic()
        self._on_file = self._handled
        # A file written while the run goes on does not say yet why it stopped.
        self._unsaved = self._file is not None and self.ended is None

    def _take_back(self) -> None:
        """Save the place that this run started from, for the next to try all of it again."""
        self._handled, self.ended = self._began, "error"
        self._save_at_end()

    @contextlib.contextmanager
    def _all_or_nothing(self) -> Generator[None]:
        """Save no place until the block ends, for items that the caller gets only then.

        An error in it has the place that this run started from.
        """
        if self._file is not None:
            self._file.every = math.inf
        try:
            yield
        except BaseException as exc:
            if isinstance(exc, ApiError):
                exc.checkpoint = self._began[0]
            self._take_back()
            raise

    def _go_back(self) -> None:
        """Have the next item be the one after the last that the caller has finished with."""
        if self._items != self._handled[1]:
            self.close()
            self.checkpoint, self._items, self._left_out = self._handled
            self._noted = self._left_out

    def _save_at_end(self) -> None:
        if self._output is None:
            self._save()

    def _save_last(self) -> None:
        """Stop, and write the file for a writer whose own files are complete."""
        self.close()
        self._save()

    def _stop(self) -> None:
        if self.ended is None:
            self.ended = "stopped"

    def _confirm(self) -> None:
        # Asking for the next item means the caller is done with the last one,
        # so the checkpoint never gets ahead of what was handled.
        if self._items != self._handled[1]:
            self._handle(self.checkpoint, self._items)
        self._save_in_time()

    def _save_in_time(self) -> None:
        every = None if self._file is None else self._file.every
        if every is not None and time.monotonic() - self._saved_at >= every:
            self._save()

    def _before_request(self) -> None:
        file = self._file
        if file is not None and file.every is None and self._on_file is not self._handled:
            self._save()

    def _delivered(self, emit: Emit[T]) -> T:
        self.checkpoint, self._left_out = emit.state, self._noted
        self._items += 1
        return emit.value

    def _steps(self) -> Generator[Effect | _Note, Any, Emit[T] | _End]:
        if self._flow is None:
            self._flow = self._node.flow(self._client, self.checkpoint)
        while True:
            step = yield from _next(self._flow, self._before_request, self._note)
            if not isinstance(step, Place):
                return step
            # The caller has finished with every item before this place.
            self.checkpoint, self._left_out = step.state, self._noted
            self._handle(step.state, self._items)
            self._save_in_time()

    def _failed(self, exc: BaseException) -> None:
        # The flow cannot continue after an exception. Dropping it makes the
        # next call start a new one from the last checkpoint.
        if self._flow is not None:
            self._flow.close()
            self._flow = None
        # The new flow comes to what the old one noted after the checkpoint again.
        self._noted = self._left_out
        self.ended = "error" if isinstance(exc, Exception) else "stopped"
        if isinstance(exc, ApiError) and exc.checkpoint is None:
            exc.checkpoint = self.checkpoint
        self._save_at_end()

    def _finish(self, end: State | None) -> None:
        self._finished = True
        self._flow = None
        # Where a limit stopped the query, so that a higher one continues.
        self.checkpoint = dict(DONE) if end is None else end
        self._left_out = self._noted
        self.ended = self._at_end(end)
        self._handle(self.checkpoint, self._items)
        self._save_at_end()

    def close(self) -> None:
        """Stop early and release the flow.

        A :meth:`Query.resumable` query also writes its checkpoint, as of the
        last item the loop finished with, unless a later iteration of the same
        query keeps the file by now. If a writer has this iterator, the
        checkpoint is written when the writer closes.
        """
        if self._flow is not None:
            self._flow.close()
            self._flow = None
            self._noted = self._left_out
        self._stop()
        if self._unsaved:
            self._save_at_end()

    def __del__(self) -> None:
        # A loop that stops on an exception, Ctrl-C among them, drops its
        # iterator without closing it. The items since the last save would
        # otherwise be collected again by the next run.
        with contextlib.suppress(Exception):
            self._stop()
            if self._unsaved:
                self._save_at_end()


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
        self.ended = None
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
        self.ended = None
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

    :param client: The client that sends the requests.
    :param node: The step that gives the items.
    :param known: Stand-ins for the items, for the steps that follow, which
        then do without the request that ``node`` would send. For when the
        caller has given what :meth:`_key` reads, such as
        ``Fixed([{"id": id}])`` for a user asked for by id.
    """

    #: Where the items have what :meth:`common` gives, on a class of posts or the like.
    _common: Common | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        note_steps(cls)

    def __init__(self, client: Client, node: Node[T], *, known: Node[Any] | None = None) -> None:
        self._client = client
        self._node = _keyed(node, self._key)
        self._start: State | None = None
        # The path and the time between saves that resumable() was given.
        self._file: tuple[Path, float | None] | None = None
        self._known = known
        # What skip_errors() was given, for the steps that follow.
        self._skip: tuple[SkipRule, ...] = ()
        # The key that with_parent() was given, if it was called, so that no step may follow.
        self._with_parent: str | None = None
        # The steps this query was built from, as the caller asked for them,
        # or None if it was built some other way.
        self._steps: tuple[_Step, ...] | None = None
        # The name and the limit of each of those steps, in the order of the chain.
        self._limits: tuple[tuple[str, int | None], ...] = ()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} of {self._client.name or type(self._client).__name__}>"

    def __iter__(self) -> QueryIterator[T]:
        return QueryIterator(self._client, self._node, *self._open())

    def __aiter__(self) -> AsyncQueryIterator[T]:
        return AsyncQueryIterator(self._client, self._node, *self._open())

    def _open(self) -> tuple[State | None, _CheckpointFile | None]:
        """Where an iteration starts, and the checkpoint file it keeps, if any."""
        if self._file is None:
            self._refuse_gaps(self._start, "start again without the checkpoint")
            return self._start, None
        file = _CheckpointFile(*self._file, _fingerprint(self), self._all_limits())
        start = file.load()
        self._refuse_gaps(start, f"delete {file.path} to start again")
        return start, file

    def _all_limits(self) -> list[int | None]:
        """The limits of the steps, then those of :meth:`limit`."""
        limits = [limit for _, limit in self._limits]

        def look(node: Node[Any]) -> Node[Any]:
            if isinstance(node, Limited):
                limits.append(node.limit)
            return node

        self._node.rewrite(look)
        return limits

    def _raised(self, checkpoint: State | None) -> tuple[str, int, int | None] | None:
        """The first step whose limit is too high now to continue ``checkpoint``, if there is one.

        That is a step which has gone past lists that a lower limit stopped.
        The result is its name, that limit and the one it has now.
        """
        cuts = _cuts(checkpoint)
        for step, (name, now) in enumerate(self._limits):
            before = cuts.get(str(step))
            if before is not None and (now is None or now > before):
                return name, before, now
        return None

    def _refuse_gaps(self, checkpoint: State | None, again: str) -> None:
        """Refuse a checkpoint that a higher limit cannot continue without a gap.

        :param again: How to start again, for the error.
        """
        raised = self._raised(checkpoint)
        if raised is None:
            return
        name, before, now = raised
        raise ConfigurationError(
            f"the limit of {name}() was {before} in an earlier run and "
            f"{'is gone' if now is None else f'is {now}'} now. That run has gone past lists that "
            "the lower limit cut short, and the rest of their items would stay missing. Go on with "
            f"limit={before}, or {again}."
        )

    def _note_limit(self, owner: object, name: str, limit: int | None) -> None:
        """Record the limit that ``owner.<name>()`` was given, here and in the nodes it added."""
        before = owner._limits if isinstance(owner, Query) else ()
        self._limits = (*before, (name, limit))
        self._node = _capped(self._node, _Cap(len(before), limit, name), len(before))

    def _note_step(
        self, owner: object, name: str, named: Mapping[str, Any], positional: Sequence[Any] = ()
    ) -> None:
        """Record that ``owner.<name>(*positional, **named)`` made this query.

        Called for each public method of a client or query class; see
        :func:`~socialreaper.util.note_steps`.

        :raises ConfigurationError: If the method was given a limit that is
            negative or not a whole number.
        """
        _check_limit(named.get("limit"))
        self._note_limit(owner, name, named.get("limit"))
        if isinstance(owner, Query):
            if owner._steps is None:
                self._steps = None
                return
            before = owner._steps
        else:
            before = ()
        given = {
            key: _plain(value)
            for key, value in named.items()
            if key != "limit" and (key != "params" or value != {})
        }
        if named.get("limit") is not None:
            given["limit"] = True
        step = (name, given, _plain(positional)) if positional else (name, given)
        self._steps = (*before, step)

    @property
    def continuing(self) -> bool:
        """Whether a :meth:`resumable` query is to add to the output of earlier runs.

        True once they have given any items, or one of them has finished.
        Runs that failed before their first item leave a checkpoint file too,
        and the next run continues from it, but they have no output to add
        to: a file already there holds something older, and is replaced.
        """
        if self._file is None or not self._file[0].is_file():
            return False
        try:
            data = json.loads(self._file[0].read_text(encoding="utf-8"))
            return data["items"] > 0 or _is_done(data["checkpoint"])
        except (KeyError, TypeError, ValueError):
            return False

    def collect(self) -> list[T]:
        """Collect every item into a list.

        If that fails, you get none of them. The checkpoint of the error is
        then where this call started, or ``None`` for the beginning, and a
        :meth:`resumable` query starts the next run there too. Use a loop or
        a writer to keep what was collected before an error.
        """
        iterator = iter(self)
        with iterator._all_or_nothing():
            return list(iterator)

    async def acollect(self) -> list[T]:
        """Collect every item into a list, asynchronously. See :meth:`collect`."""
        iterator = aiter(self)
        with iterator._all_or_nothing():
            return [item async for item in iterator]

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

    def one(self) -> T:
        """The only item, for a query that has exactly one, such as a lookup of one user.

        ``x.user("NASA").one()["id"]`` needs no check for ``None``, which
        :meth:`first` can return. On a list it reads up to the second item,
        to see that there is none. It leaves the file of a :meth:`resumable`
        query alone.

        :raises NotFoundError: If the query has no items.
        :raises ConfigurationError: If it has more than one. :meth:`first`
            takes the first of several.
        """
        iterator = iter(self._without_file())
        try:
            with iterator._all_or_nothing():
                found = list(itertools.islice(iterator, 2))
            return self._only(found)
        finally:
            iterator.close()

    async def aone(self) -> T:
        """The only item, asynchronously. See :meth:`one`."""
        iterator = self._without_file().__aiter__()
        found: list[T] = []
        try:
            with iterator._all_or_nothing():
                async for item in iterator:
                    found.append(item)
                    if len(found) > 1:
                        break
            return self._only(found)
        finally:
            iterator.close()

    def _without_file(self) -> Self:
        query = self._copy(self._node)
        query._file = None
        return query

    def _only(self, found: list[T]) -> T:
        """The item of a query that gave ``found``, of which two are enough to refuse it."""
        if not found:
            raise NotFoundError(
                "the query has no items, and one() needs exactly one",
                platform=self._client.name or None,
            )
        if len(found) > 1:
            raise ConfigurationError(
                "the query has more than one item, and one() needs exactly one. "
                "first() takes the first of several."
            )
        return found[0]

    def limit(self, count: int) -> Self:
        """At most ``count`` items in total, however many steps the query has.

        :raises ConfigurationError: If ``count`` is negative or not a whole number.
        """
        _check_limit(count)
        query = self._copy(Limited(self._node, count))
        if query._steps is not None:
            query._steps = (*query._steps, ("limit", {}))
        return query

    def resume(self, checkpoint: State | None) -> Self:
        """Start from a checkpoint instead of the beginning.

        The checkpoint comes from :attr:`QueryIterator.checkpoint` or from the
        ``checkpoint`` of an :class:`~socialreaper.ApiError`, and must have
        been made by a query built the same way as this one. To continue from
        a checkpoint file, give its path to :meth:`resumable`.

        :raises ConfigurationError: At once, if the checkpoint is a string or a
            path, or if the query is :meth:`resumable`. When iterated, if it is not one that this query makes, or if a
            step has a higher limit than the one that made the query leave items
            out before the checkpoint.
        """
        if isinstance(checkpoint, (str, bytes, os.PathLike)):
            kind = "path" if isinstance(checkpoint, os.PathLike) else "string"
            raise ConfigurationError(
                f"resume() takes a checkpoint, which is a dictionary, not a {kind}; to continue "
                "from a checkpoint file, give its path to resumable()"
            )
        if checkpoint is not None and self._file is not None:
            raise ConfigurationError(_NOT_BOTH)
        query = self._copy(self._node)
        query._start = checkpoint
        return query

    def resumable(self, path: str | os.PathLike[str], *, every: float = 10.0) -> Self:
        """Keep the checkpoint in a file, and continue from it when run again.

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
        after a hard crash so may the items of the last few seconds. With
        :meth:`collect` a run that fails counts for nothing. The file also
        has what :attr:`QueryIterator.ended` and :attr:`~QueryIterator.skipped`
        say, for the runs so far together. The functions in
        :mod:`socialreaper.tools` add to their file when they are given the
        query, and take off what a run wrote after its last checkpoint. The
        writers there do so when given its iterator.

        :param path: The checkpoint file. Use one per query. If another
            iterator of this process starts on the same file, this one stops
            saving to it.
        :param every: Seconds between saves while the query runs.
        :raises ConfigurationError: When iterated, if ``path`` holds the
            checkpoint of a different query: one whose steps or their
            arguments differ, that adds or drops :meth:`limit`, or that
            gives a step a limit it did not have or takes one away. The
            numbers given as limits can change between runs, and so can the
            client's ``page_size`` and credentials. Also if a
            step has a higher limit now, and the lower one has already made
            the query leave items out.
        """
        if self._start is not None:
            raise ConfigurationError(_NOT_BOTH)
        query = self._copy(self._node)
        query._file = (Path(path), max(0.0, every))
        return query

    def skip_errors(self, *errors: SkipRule) -> Self:
        """Carry on with the next parent when one parent's children fail.

        If the account, post or other item that the query starts from cannot
        be fetched, there is no next one and the query ends without items. A
        list or a search that the query starts from still raises its errors,
        since the items it did not get to would be missing.

        The whole chain is covered, wherever the call stands in it:
        ``posts().skip_errors().comments()`` is the same as
        ``posts().comments().skip_errors()``.

        Without arguments this skips :class:`~socialreaper.NotFoundError` and
        :class:`~socialreaper.ForbiddenError`, the errors that usually mean
        one item is deleted, private or has the feature turned off. Pass error
        classes to choose others, or a function that takes the error and
        returns whether to skip it. Skipped errors are logged as warnings, and
        :attr:`QueryIterator.skipped` and :attr:`~QueryIterator.first_skipped`
        say what was skipped.

        Errors that affect every parent alike are never skipped: bad
        credentials, throttling and quotas, network failures, a service
        that refuses the client (:class:`~socialreaper.BlockedError`) and
        responses that lack what the client depends on
        (:class:`~socialreaper.SchemaError`).

        :raises ConfigurationError: If one of ``errors`` is neither a class of
            :class:`~socialreaper.ApiError` nor a function, or is an
            ``async def`` function.
        """
        takes = "ApiError, its subclasses and functions"
        for rule in errors:
            if isinstance(rule, type) and not issubclass(rule, ApiError):
                raise ConfigurationError(f"skip_errors() takes {takes}, not {rule.__name__}")
            _check_function("skip_errors", rule, takes, each="error")
        chosen = errors or (NotFoundError, ForbiddenError)
        return self._skipping(lambda rules: (*rules, *chosen))

    def raise_errors(self) -> Self:
        """Stop at the first error, even where an edge would normally skip it.

        Some edges carry on past failures that are normal for them, such as
        comments turned off on one video. This turns that off for every step
        of the query, and takes back :meth:`skip_errors`. A step added after
        it has its own way of carrying on again, so call it last.
        """
        return self._skipping(lambda rules: ())

    def _skipping(self, change: Callable[[tuple[SkipRule, ...]], tuple[SkipRule, ...]]) -> Self:
        """This query with ``change`` made to what each step skips, and to what later ones will."""

        def apply(node: Node[Any]) -> Node[Any]:
            if isinstance(node, (Nested, Lookup, Skippable)):
                return replace(node, skip=change(node.skip))
            return node

        query = self._copy(self._node.rewrite(apply))
        query._known = None if self._known is None else self._known.rewrite(apply)
        query._skip = change(self._skip)
        return query

    def with_parent(self, key: str = "parent_id") -> Self:
        """Add the id of the item each result came from, under ``key``.

        Applies to the last step of the chain, and only to results that are
        JSON objects. A result that already has the id under ``key`` stays as
        it is. A further step raises
        :class:`~socialreaper.ConfigurationError`, since its results would
        not have the key. :meth:`where`, :meth:`limit`, :meth:`map` and the
        like can follow.

        :raises ConfigurationError: If the query has no step that follows
            from another one, as in ``posts().with_parent()``: call it after
            the step whose results are to have the key. If the last step
            looks up its items for many parents in one request, which leaves
            no way to tell which parent an item came from. Such items usually
            name their parent already. Also if it comes after :meth:`map`,
            :meth:`select` or :meth:`common`, whose results need not keep the
            key: call it before them. When iterated, if a result has something
            else under ``key``, such as its own id under ``"id"``.
        """
        found = False

        def apply(node: Node[Any]) -> Node[Any]:
            nonlocal found
            if isinstance(node, Mapped) and not node.keeps_keys:
                raise ConfigurationError(
                    "with_parent() cannot follow map(), select() or common(): their results need "
                    "not keep the key it adds. Call with_parent() before them."
                )
            if isinstance(node, (Nested, Lookup)):
                if isinstance(node, Lookup) or node.batch:
                    raise ConfigurationError(
                        "with_parent() cannot be used on this step: it fetches the items of "
                        "many parents in one request. Its items usually name their parent."
                    )
                if node.key is not None:
                    found = True
                    return replace(node, parent_key=key)
            if isinstance(node, (Limited, Ending, Skippable, Mapped, Filtered, TakeWhile)):
                return replace(node, node=apply(node.node))
            if isinstance(node, Concat):
                return replace(node, nodes=[apply(inner) for inner in node.nodes])
            return node

        node = apply(self._node)
        if not found:
            raise ConfigurationError(
                "with_parent() needs a step that follows from another one, such as the comments "
                "on posts. The items of this query come from no other item."
            )
        query = self._copy(node)
        query._with_parent = key
        return query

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

        It reads the list to its end, since an item that is kept can come
        after any number that are not. Use :meth:`take_while` to stop at the
        first that is not.

        :raises ConfigurationError: If ``keep`` is not a function, or is an
            ``async def`` function. When iterated, if it returns something to
            await.
        """
        return self._copy(Filtered(self._node, _test("where", keep)))

    def take_while(self, keep: Callable[[T], bool]) -> Self:
        """The items of each list up to the first that ``keep`` returns false for.

        The list ends there and no further pages are requested. That suits one
        that is sorted newest first and has no date filter, such as a user's
        submissions on Hacker News, where :meth:`where` would read the user's
        whole history::

            start = datetime(2026, 11, 1, tzinfo=UTC).timestamp()
            submissions = hackernews.user("jl").submissions()
            recent = submissions.take_while(lambda item: item["time"] >= start)

        An item that is out of order ends the list too. A pinned post at the
        top of a list, which can be old, ends it at once unless ``keep``
        accepts it.

        Each parent has a list of its own, as for the ``limit`` of a step: at
        the first old post of one account, the query goes on with the next
        account. Call it before a step that gives one item for each parent, such
        as ``.authors()``: those items are in no order of their own, so it can
        end early or never. Parents that share a request have one list between
        them, as on Stack Exchange where the step has no ``limit``.

        Like :meth:`where`, it keeps the query's type and takes an ordinary
        function. A :meth:`resumable` query that has stopped this way has
        finished.

        :raises ConfigurationError: As :meth:`where` does. Also after
            :meth:`limit` if there are several parents, since that would count
            the items that end their lists. Call :meth:`limit` after it.
        """
        if _has_sources(self._node) and any(
            isinstance(node, Limited) and node.limit is not None for node in _down(self._node)
        ):
            raise ConfigurationError(
                "limit() goes after take_while() here: it counts the items of all parents, and "
                "take_while() ends the list of each"
            )
        return self._copy(TakeWhile(self._node, _test("take_while", keep)))

    def map(self, fn: Callable[[T], U]) -> Query[U]:
        """Each item passed through ``fn``.

        Unlike a generator expression over the query, the result is still a
        query: it works with ``for`` and ``async for``, with :meth:`limit`
        and :meth:`resumable`, and with the writers in
        :mod:`socialreaper.tools`, which add to their file when a resumable
        query continues::

            threads = youtube.channel("@BBCNews").videos(limit=10).comments()
            comments = threads.map(lambda thread: thread["snippet"]["topLevelComment"])
            write_jsonl(comments.resumable("comments.checkpoint"), "comments.jsonl")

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
        query._file = self._file
        query._steps = self._steps
        query._limits = self._limits
        query._skip = self._skip
        query._with_parent = self._with_parent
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

    def common(self) -> Query[Item]:
        """Each post, comment or the like as the same few values on every platform.

        The API's own objects have a shape for each platform. This gives a
        dictionary with these keys in their place, for putting the posts of
        several platforms into one table::

            posts = bluesky.search("solar eclipse", limit=100).common()
            stories = hackernews.search("solar eclipse", limit=100).common()
            write_csv(itertools.chain(posts, stories), "eclipse.csv")

        - ``platform``: the name of the platform, such as ``bluesky``.
        - ``id``: the item's id, as text.
        - ``url``: the address of its page.
        - ``author``: the name that the platform tells accounts apart by, or
          the name it shows where the item has no other.
        - ``created_at``: when it was posted, in UTC and to the second:
          ``2026-01-31T09:30:00Z``.
        - ``text``: what it says, as the API has it, which is HTML on some
          platforms. A title comes first, then an empty line and the text
          under it.

        A value that an item does not have is ``None``. Nothing more is
        requested for it, and an item of an unexpected shape does not stop
        the query. The guide says what is particular about each platform.

        The key of a :meth:`with_parent` that comes before is kept. As with
        :meth:`map`, the result is a plain :class:`Query`, so put the steps
        that follow from items before this one.

        :raises ConfigurationError: If the items are something else, such as
            users or tags. If it comes after :meth:`map` or :meth:`select`,
            whose results need not have the values. If :meth:`with_parent`
            was given one of the keys above.
        """
        table, key = self._common, self._with_parent
        if table is None:
            if _is_shaped(self._node):
                raise ConfigurationError(
                    "common() reads items as the API returned them. Call it before map() and "
                    "select()."
                )
            raise ConfigurationError(refusal(self))
        if key in KEYS:
            raise ConfigurationError(
                f"common() has a value of its own for {key!r}, which with_parent() was given. "
                f"Choose another key, such as {'parent_' + key!r}."
            )
        platform = self._client.name or None

        def read(item: T) -> Item:
            values = table.read(item, platform)
            return values if key is None else {**values, key: get(item, (key,))}

        return self.map(read)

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
        rules = (*skip, *self._skip)
        return self._step(cls, Nested(parent, child, batch=batch, skip=rules, key=self._key))

    def _look_up(
        self,
        fetch: Callable[[list[Any]], Node[Any]],
        cls: type[Q],
        *,
        size: int,
        wants: Callable[[Any], Any] | None = None,
        has: Callable[[Any], Any] = _id,
        skip: tuple[SkipRule, ...] = (),
    ) -> Q:
        """A query of the one object that each item of this one leads to, asked for by id.

        :param fetch: Makes the node that gets the objects with some ids, in one request.
        :param cls: The query class to return.
        :param size: The most ids for one request.
        :param wants: Reads the id to ask for from an item of this query, or
            ``None`` if it leads to nothing. By default it is the item's key.
        :param has: Reads that id from an object that comes back.
        :param skip: Errors that pass over one request without stopping the query.
        """
        # A stand-in holds the key of an item and nothing else.
        known = self._known if wants is None else None
        parent = known if known is not None else self._node
        rules = (*skip, *self._skip)
        return self._step(cls, Lookup(parent, fetch, size, wants or self._key, has, rules))

    def _step(self, cls: type[Q], node: Node[Any]) -> Q:
        """The query of a step from this one, whose items ``node`` gives."""
        if self._with_parent is not None:
            raise ConfigurationError(
                "with_parent() goes after the last step: the items of a step that follows it "
                "would not have the key it adds"
            )
        if self._file is not None or self._start is not None:
            raise ConfigurationError(
                "resumable() and resume() go after the last step: a checkpoint is of the whole "
                "query, and a step that follows would leave it out"
            )
        query = cls(self._client, node)
        query._skip = self._skip
        return query
