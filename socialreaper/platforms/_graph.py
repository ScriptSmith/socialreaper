"""What the Graph APIs of Facebook and Threads have in common."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote_plus

from ..util import When, _number, epoch, filled

__all__ = ["SECRETS", "graph_time", "without_tokens"]

#: Parameters of a link that carry the caller's credentials.
SECRETS = frozenset({"access_token", "appsecret_proof"})


def graph_time(value: When) -> int | str | None:
    """A time as the Graph APIs take it: Unix seconds.

    They read dates such as ``2026-01-31`` and words such as ``yesterday``
    themselves, so a string that is not a number goes through unchanged.

    :raises ConfigurationError: As :func:`~socialreaper.util.epoch` does.
    """
    if isinstance(value, str) and _number(value) is None:
        return filled(value, "a date")
    return epoch(value)


def without_tokens(value: Any) -> Any:
    """``value`` with the credentials taken out of every paging link in it, at any depth.

    The Graph API repeats the caller's access token, and the ``appsecret_proof``
    when there is one, in the ``next`` and ``previous`` links of a list. Lists
    come inside items too, such as the comments that the field
    ``comments.summary(true)`` adds to each post, so without this the token
    would end up wherever the items are saved.
    """
    if isinstance(value, list):
        return [without_tokens(item) for item in value]
    if not isinstance(value, dict):
        return value
    cleaned = {key: without_tokens(item) for key, item in value.items()}
    paging = cleaned.get("paging")
    if isinstance(paging, dict):
        cleaned["paging"] = {
            key: _strip(link) if key in ("next", "previous") and isinstance(link, str) else link
            for key, link in paging.items()
        }
    return cleaned


def _strip(link: str) -> str:
    """``link`` without the parameters named in :data:`SECRETS`, and otherwise as it was."""
    head, mark, rest = link.partition("?")
    if not mark:
        return link
    query, hash_mark, fragment = rest.partition("#")
    kept = [
        part for part in query.split("&") if unquote_plus(part.partition("=")[0]) not in SECRETS
    ]
    query = "&".join(kept)
    return f"{head}{'?' if query else ''}{query}{hash_mark}{fragment}"
