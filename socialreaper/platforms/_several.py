"""Several accounts or other things to start from, looked up by name or by id."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from ..exceptions import ApiError, NotFoundError
from ..query import Fixed, Item, Lookup, Nested, Node
from ..util import unique

__all__ = ["several", "together"]


def several(
    names: Iterable[str],
    lookup: Callable[[str], Node[Item]],
    same: Callable[[str], str] = str.casefold,
) -> Nested[str, Item]:
    """What ``lookup`` finds under each of ``names``, in their order, one request each.

    A name that is not found is left out with a warning in the log, and any other
    error stops the query. The steps that follow start from what was found, so
    that they leave it out too.

    ``same`` gives the form in which two names are compared, since a name that
    comes again counts once. ``lookup`` is called for each name at once, so that
    it can refuse one before the first request.
    """
    first: dict[str, str] = {}
    for name in names:
        first.setdefault(same(name), name)
    nodes = {name: lookup(name) for name in first.values()}
    return Nested(Fixed(list(nodes)), nodes.__getitem__, skip=(NotFoundError,))


def together(
    names: Iterable[Any] | Node[Any],
    fetch: Callable[[list[Any]], Node[Item]],
    size: int,
    has: Callable[[Any], Any] | None = None,
    same: Callable[[str], str] = str,
    **options: Any,
) -> Lookup[Any, Item]:
    """What ``fetch`` finds under ``names``, for an API that takes ``size`` of them at once.

    A name that is not found is left out with a warning in the log, as in
    :func:`several`. The arguments are those of :class:`~socialreaper.query.Lookup`.
    """
    parent = names if isinstance(names, Node) else Fixed(unique(names))
    if has is not None:
        options["has"] = has
    return Lookup(parent, fetch, size, same=same, named=True, skip=(_is_unknown,), **options)


def _is_unknown(error: ApiError) -> bool:
    """Whether an error is about names that a request brought nothing back for.

    If the request itself fails with a 404, that says nothing about the other names.
    """
    return isinstance(error, NotFoundError) and error.response is None
