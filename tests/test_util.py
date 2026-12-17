"""Helpers shared by the platform modules."""

from __future__ import annotations

import inspect
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from socialreaper import Query, Request
from socialreaper.auth import BearerAuth
from socialreaper.query import Filtered, Fixed
from socialreaper.testing import MockTransport, json_response
from socialreaper.util import (
    check_extra_keywords,
    chunks,
    compact,
    link_header,
    listify,
    rfc3339,
    unique,
)

from .toy import Toy, toy


def test_rfc3339():
    assert rfc3339(None) is None
    assert rfc3339("2026-11-01") == "2026-11-01T00:00:00Z"
    assert rfc3339("2026-11-01T10:00:00+10:00") == "2026-11-01T10:00:00+10:00"
    assert rfc3339("last week") == "last week"
    assert rfc3339(date(2026, 11, 1)) == "2026-11-01T00:00:00Z"
    assert rfc3339(datetime(2026, 11, 1, 12, 30, 5, 999)) == "2026-11-01T12:30:05Z"
    assert rfc3339(datetime(2026, 11, 1, 12, tzinfo=UTC)) == "2026-11-01T12:00:00Z"
    brisbane = timezone(timedelta(hours=10))
    assert rfc3339(datetime(2026, 11, 1, 12, tzinfo=brisbane)) == "2026-11-01T02:00:00Z"


def test_listify_chunks_unique_compact():
    assert listify(None) == []
    assert listify("abc") == ["abc"]
    assert listify(5) == [5]
    assert listify(("a", "b")) == ["a", "b"]
    assert listify(x for x in "ab") == ["a", "b"]
    assert [list(part) for part in chunks([1, 2, 3, 4, 5], 2)] == [[1, 2], [3, 4], [5]]
    assert unique(["b", "a", "b", "c", "a"]) == ["b", "a", "c"]
    assert compact({"a": 1, "b": None, "c": 0, "d": ""}) == {"a": 1, "c": 0, "d": ""}


def test_link_header():
    value = (
        '<https://api.test/items?page=2>; rel="next", '
        '<https://api.test/items?page=9>; rel="last", '
        '<https://api.test/items?page=1>; rel=first; title="a, b"'
    )
    assert link_header(value) == {
        "next": "https://api.test/items?page=2",
        "last": "https://api.test/items?page=9",
        "first": "https://api.test/items?page=1",
    }
    assert link_header('<https://api.test/a?max_id=5>; rel="next prev"')["prev"].endswith(
        "max_id=5"
    )
    assert link_header(None) == {}
    assert link_header("garbage") == {}


def test_fixed_and_filtered_nodes():
    client, _, _ = toy()
    query = Query(client, Filtered(Fixed([1, 2, 3, 4, 5, 6]), lambda n: n % 2 == 0))
    assert query.collect() == [2, 4, 6]
    iterator = iter(query)
    assert next(iterator) == 2
    assert query.resume(iterator.checkpoint).collect() == [4, 6]
    assert Query(client, Fixed([])).collect() == []


def test_auth_can_leave_some_requests_alone():
    class Selective(BearerAuth):
        def needs(self, request: Request) -> bool:
            return "/private/" in request.url

    transport = MockTransport([json_response({}), json_response({})])
    client = Toy(transport=transport)
    client._auth = Selective("secret-token")
    client.fetch("public/a")
    client.fetch("private/b")
    assert "Authorization" not in transport.requests[0].headers
    assert transport.requests[1].headers["Authorization"] == "Bearer secret-token"


class Steps:
    def posts(self, *, limit=None, exclude_replies=False, safe_search=None, **params):
        return params


check_extra_keywords(Steps)


def test_a_misspelt_keyword_is_sent_but_warned_about():
    with pytest.warns(
        UserWarning,
        match="sends exclude_replys=True to the API as it is; did you mean exclude_replies",
    ):
        assert Steps().posts(exclude_replys=True) == {"exclude_replys": True}


def test_limit_on_a_step_without_one_is_warned_about():
    class Edges:
        def users(self, **params):
            return params

    check_extra_keywords(Edges)
    with pytest.warns(UserWarning, match=r"use \.limit\(1\)"):
        Edges().users(limit=1)


def test_other_keywords_pass_quietly(recwarn):
    assert Steps().posts(safeSearch="none", max_id="9") == {"safeSearch": "none", "max_id": "9"}
    assert not recwarn.list


class Noted:
    def __init__(self) -> None:
        self.notes: list[tuple[object, str, dict[str, object]]] = []

    def _note_step(self, owner: object, name: str, arguments: dict[str, object]) -> None:
        self.notes.append((owner, name, arguments))


class Chain:
    def __init__(self, result: Noted) -> None:
        self.result = result

    def step(self, a, b=2, *rest, c=3, **params):
        """What a step says about itself."""
        return self.result

    async def later(self, a):
        return a


check_extra_keywords(Chain)


def test_each_step_is_noted_on_what_it_returns():
    result = Noted()
    chain = Chain(result)
    assert chain.step(1, 5, 6, 7, c=4, d=8) is result
    assert chain.step(a=1) is result
    assert result.notes == [
        (chain, "step", {"a": 1, "b": 5, "rest": (6, 7), "c": 4, "d": 8}),
        (chain, "step", {"a": 1}),
    ]
    assert Chain.step.__doc__ == "What a step says about itself."
    assert str(inspect.signature(Chain.step)) == "(self, a, b=2, *rest, c=3, **params)"
    assert inspect.iscoroutinefunction(Chain.later)
