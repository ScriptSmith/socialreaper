"""Several accounts to start from, on platforms that look them up one at a time."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from ..exceptions import NotFoundError
from ..query import Fixed, Item, Nested, Node

__all__ = ["several"]


def several(
    names: Iterable[str],
    lookup: Callable[[str], Node[Item]],
    same: Callable[[str], str] = str.casefold,
) -> Nested[str, Item]:
    """What ``lookup`` finds under each of ``names``, in their order, one request each.

    A name that is not found is left out with a warning in the log, as APIs that
    look up many in one request leave it out, and any other error stops the query.
    The steps that follow start from what was found, so that they leave it out too.

    ``same`` gives the form in which two names are compared, since a name that
    comes again counts once. ``lookup`` is called for each name at once, so that
    it can refuse one before the first request.
    """
    first: dict[str, str] = {}
    for name in names:
        first.setdefault(same(name), name)
    nodes = {name: lookup(name) for name in first.values()}
    return Nested(Fixed(list(nodes)), nodes.__getitem__, skip=(NotFoundError,))
