"""Queries: pagination, limits, nesting, checkpoints and resuming."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import gc
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from socialreaper import (
    ApiError,
    ConfigurationError,
    Mastodon,
    NotFoundError,
    Query,
    RateLimitError,
    Request,
    Response,
    Retry,
    SchemaError,
    ServerError,
    StackExchange,
)
from socialreaper.auth import ClientCredentialsAuth
from socialreaper.http import redact_headers, redact_params
from socialreaper.query import (
    DONE,
    Concat,
    Custom,
    Ending,
    Fixed,
    Item,
    Limited,
    Lookup,
    Mapped,
    Nested,
    Node,
    Page,
    Paged,
    _fingerprint,
)
from socialreaper.testing import MockTransport, instant, json_response

from .toy import Posts, Toy, ToyServer, toy


def ids(items: list[dict[str, Any]]) -> list[str]:
    return [item["id"] for item in items]


def test_follows_pages_to_the_end(collect):
    client, server, _ = toy(ToyServer(posts=5, page_size=2))
    assert ids(collect(client.posts())) == ["p0", "p1", "p2", "p3", "p4"]
    assert server.paths == ["/posts"] * 3


def test_limit_does_not_fetch_a_page_it_does_not_need(collect):
    # socialreaper 1.x checked the limit after fetching the next page.
    client, server, _ = toy(ToyServer(posts=6, page_size=2))
    assert ids(collect(client.posts(limit=2))) == ["p0", "p1"]
    assert len(server.paths) == 1


def test_limit_in_the_middle_of_a_page(collect):
    client, server, _ = toy(ToyServer(posts=6, page_size=2))
    assert ids(collect(client.posts(limit=3))) == ["p0", "p1", "p2"]
    assert len(server.paths) == 2


def test_limit_of_zero_requests_nothing(collect):
    client, server, _ = toy()
    assert collect(client.posts(limit=0)) == []
    assert server.paths == []


def test_nested_steps_apply_their_limit_per_parent(collect):
    client, _, _ = toy(ToyServer(posts=3, comments=3, page_size=2))
    comments = collect(client.posts(limit=2).comments(limit=2))
    assert ids(comments) == ["p0c0", "p0c1", "p1c0", "p1c1"]


def test_query_limit_caps_the_total(collect):
    client, server, _ = toy(ToyServer(posts=3, comments=3, page_size=2))
    comments = collect(client.posts().comments().limit(4))
    assert ids(comments) == ["p0c0", "p0c1", "p0c2", "p1c0"]
    assert server.paths == [
        "/posts",
        "/posts/p0/comments",
        "/posts/p0/comments",
        "/posts/p1/comments",
    ]


def test_query_can_be_iterated_again(collect):
    client, _, _ = toy()
    query = client.posts(limit=3)
    assert collect(query) == collect(query)


def test_first(first):
    client, server, _ = toy()
    assert first(client.posts())["id"] == "p0"
    assert len(server.paths) == 1
    assert first(client.posts(limit=0)) is None


def test_one(one):
    client, server, _ = toy(ToyServer(posts=5, page_size=1))
    single = Query(client, Paged(Request.get("posts/p0"), lambda r: Page([r.json()])))
    post: Any = one(single)
    assert post["id"] == "p0"
    assert server.paths == ["/posts/p0"]
    # A list has to be read on to see whether it has more.
    assert one(client.posts().where(lambda post: post["id"] == "p3"))["id"] == "p3"
    assert len(server.paths) == 6
    server.paths.clear()
    with pytest.raises(ConfigurationError, match=r"more than one item.*first\(\)"):
        one(client.posts())
    assert len(server.paths) == 2
    assert one(client.posts().limit(1))["id"] == "p0"


def test_one_raises_when_there_is_none(one):
    client, _, _ = toy()
    with pytest.raises(NotFoundError, match="toy: the query has no items"):
        one(client.posts(limit=0))
    with pytest.raises(NotFoundError, match="no such post"):
        one(Query(client, Paged(Request.get("posts/gone/comments"), client._page)))


def test_one_leaves_a_checkpoint_file_alone(tmp_path, one):
    client, _, _ = toy()
    progress = tmp_path / "progress.json"
    with pytest.raises(ConfigurationError, match="more than one"):
        one(client.posts().resumable(progress, every=0))
    assert not progress.exists()
    single = client.posts(limit=1).resumable(progress, every=0)
    assert [one(single)["id"], one(single)["id"]] == ["p0", "p0"]
    assert ids(single) == ["p0"]
    assert one(client.posts(limit=2).resume(stopped_after_one(client)))["id"] == "p1"


def stopped_after_one(client: Toy) -> Any:
    iterator = iter(client.posts(limit=2))
    next(iterator)
    return iterator.checkpoint


def test_steps_after_a_query_with_known_items_skip_its_request(collect):
    client, server, _ = toy()
    node = Paged(Request.get("posts/p1"), lambda response: Page([response.json()]))
    post = Posts(client, node, known=Fixed([{"id": "p1"}]))
    assert ids(collect(post.comments(limit=1))) == ["p1c0"]
    assert ids(collect(post.skip_errors().comments(limit=1).with_parent("of"))) == ["p1c0"]
    assert server.paths == ["/posts/p1/comments"] * 2
    # The query itself still gives what the API returns.
    assert collect(post)[0]["title"] == "Post 1"
    # What narrows the items cannot be applied to stand-ins for them.
    server.paths.clear()
    assert collect(post.where(lambda post: post["title"] == "another").comments()) == []
    assert server.paths == ["/posts/p1"]


def test_limit_keeps_the_query_type():
    client, _, _ = toy()
    assert isinstance(client.posts().limit(3), Posts)
    assert ids(client.posts().limit(1).comments(limit=1).collect()) == ["p0c0"]


def test_with_parent_adds_the_parent_id(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=1))
    comments = collect(client.posts().comments().with_parent())
    assert [c["parent_id"] for c in comments] == ["p0", "p1"]
    named = collect(client.posts().comments().with_parent("post_id"))
    assert named[0]["post_id"] == "p0"


def test_errors_in_a_child_stop_the_query_by_default(collect):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    server.broken.add("p1")
    with pytest.raises(NotFoundError):
        collect(client.posts().comments())


def test_skip_errors_moves_on_to_the_next_parent(collect, caplog):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    server.broken.add("p1")
    comments = collect(client.posts().comments().skip_errors())
    assert ids(comments) == ["p0c0", "p2c0"]
    assert "skipping" in caplog.text


def test_skip_errors_only_skips_the_types_given(collect):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    server.broken.add("p1")
    with pytest.raises(NotFoundError):
        collect(client.posts().comments().skip_errors(ServerError))


def test_skip_errors_takes_a_function_that_can_note_what_it_skipped(collect):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    server.broken.add("p1")
    skipped = []

    def missing(error):
        skipped.append(error.request.url)
        return error.status == 404

    assert ids(collect(client.posts().comments().skip_errors(missing))) == ["p0c0", "p2c0"]
    assert skipped == ["posts/p1/comments"]


def test_errors_that_affect_every_parent_are_never_skipped(collect):
    server = ToyServer(posts=3, comments=1)

    def handle(request):
        if request.url.endswith("p1/comments"):
            return json_response({"error": {"message": "throttled"}}, 429)
        return server(request)

    client = Toy(transport=MockTransport(handle), retry=Retry(throttles=0))
    instant(client)
    with pytest.raises(RateLimitError):
        collect(client.posts().comments().skip_errors(ApiError, lambda error: True))


# -- checkpoints -----------------------------------------------------------


def take(query: Query[Any], count: int) -> tuple[list[Any], dict[str, Any] | None]:
    iterator = iter(query)
    items = [next(iterator) for _ in range(count)]
    return items, iterator.checkpoint


def queries(client: Toy) -> dict[str, Query[Any]]:
    one_by_one = client.posts(limit=4)
    comments_of = client._page

    def batch_child(posts: list[dict[str, Any]]) -> Node[Any]:
        return Concat(
            [Paged(Request.get(f"posts/{post['id']}/comments"), comments_of) for post in posts]
        )

    def custom():
        for post in ("p0", "p1"):
            response = yield from client._exchange(Request.get(f"posts/{post}/comments"))
            yield from response.json()["items"]

    return {
        "paged": client.posts(),
        "paged with limit": client.posts(limit=4),
        "nested": client.posts().comments(),
        "nested with limits": client.posts(limit=3).comments(limit=2),
        "total limit": client.posts().comments().limit(7),
        "concat": Query(client, Concat([one_by_one._node, client.posts(limit=2)._node])),
        "mapped": Query(
            client, Mapped(client.posts()._node, lambda post: {"id": post["id"] + "!"})
        ),
        "batched": Query(client, Nested(client.posts()._node, batch_child, batch=2)),
        "custom": Query(client, Custom(custom)),
        "custom with limit": Query(client, Limited(Custom(custom), 3)),
        "limited custom": Query(client, Limited(Custom(custom), 3)),
    }


QUERY_NAMES = list(queries(toy()[0]))


@pytest.mark.parametrize("name", QUERY_NAMES)
def test_resuming_from_any_checkpoint_gives_the_rest(name):
    client, _, _ = toy(ToyServer(posts=5, comments=3, page_size=2))
    query = queries(client)[name]
    everything = ids(query.collect())
    assert everything
    for count in range(len(everything) + 1):
        taken, checkpoint = take(query, count)
        # A checkpoint must survive being stored as JSON.
        checkpoint = json.loads(json.dumps(checkpoint))
        rest = query.resume(checkpoint).collect()
        assert ids(taken) + ids(rest) == everything, f"after {count} items"


@pytest.mark.parametrize("name", QUERY_NAMES)
def test_resuming_asynchronously(name):
    client, _, _ = toy(ToyServer(posts=5, comments=3, page_size=2))
    query = queries(client)[name]
    everything = ids(query.collect())
    _, checkpoint = take(query, len(everything) // 2)
    rest = asyncio.run(query.resume(checkpoint).acollect())
    assert ids(rest) == everything[len(everything) // 2 :]


def test_checkpoint_after_the_last_item_is_done():
    client, server, _ = toy(ToyServer(posts=4, page_size=2))
    taken, checkpoint = take(client.posts(), 4)
    assert len(taken) == 4
    assert checkpoint == DONE
    server.paths.clear()
    assert client.posts().resume(checkpoint).collect() == []
    assert server.paths == []


def test_nested_checkpoint_skips_finished_parents():
    client, server, _ = toy(ToyServer(posts=4, comments=2, page_size=2))
    query = client.posts().comments()
    _, checkpoint = take(query, 4)  # every comment of p0 and p1
    server.paths.clear()
    rest = query.resume(checkpoint).collect()
    assert ids(rest) == ["p2c0", "p2c1", "p3c0", "p3c1"]
    assert "/posts/p0/comments" not in server.paths
    assert "/posts/p1/comments" not in server.paths


def test_an_error_carries_the_checkpoint_and_the_iterator_can_continue():
    client, server, _ = toy(ToyServer(posts=5, page_size=2), retry=Retry(attempts=0))
    iterator = iter(client.posts())
    assert [next(iterator)["id"], next(iterator)["id"]] == ["p0", "p1"]
    server.failures.append(500)
    with pytest.raises(ServerError) as caught:
        next(iterator)
    assert caught.value.checkpoint == iterator.checkpoint
    assert caught.value.checkpoint is not None
    # The same iterator carries on once the API recovers.
    assert ids(list(iterator)) == ["p2", "p3", "p4"]


def test_an_error_checkpoint_resumes_in_a_new_query():
    client, server, _ = toy(ToyServer(posts=3, comments=2, page_size=2), retry=Retry(attempts=0))
    query = client.posts().comments()
    collected: list[dict[str, Any]] = []
    iterator = iter(query)
    collected.extend(next(iterator) for _ in range(4))
    server.failures.append(503)
    with pytest.raises(ApiError) as caught:
        next(iterator)
    collected.extend(query.resume(caught.value.checkpoint))
    assert ids(collected) == ["p0c0", "p0c1", "p1c0", "p1c1", "p2c0", "p2c1"]


def test_an_error_before_the_first_item_has_no_checkpoint():
    client, server, _ = toy(retry=Retry(attempts=0))
    server.failures.append(500)
    with pytest.raises(ServerError) as caught:
        client.posts().collect()
    assert caught.value.checkpoint is None


def test_async_iterator_continues_after_an_error():
    async def scenario() -> list[str]:
        client, server, _ = toy(ToyServer(posts=4, page_size=2), retry=Retry(attempts=0))
        iterator = client.posts().__aiter__()
        seen = [(await anext(iterator))["id"], (await anext(iterator))["id"]]
        server.failures.append(500)
        with pytest.raises(ServerError):
            await anext(iterator)
        seen.extend([item["id"] async for item in iterator])
        return seen

    assert asyncio.run(scenario()) == ["p0", "p1", "p2", "p3"]


def test_a_page_that_points_at_itself_ends_the_query():
    client, _, _ = toy()

    def parse(response):
        return type(client._page(response))(response.json()["items"], response.request)

    query = Query(client, Paged(Request.get("posts"), parse))
    assert ids(query.collect()) == ["p0", "p1"]


def test_custom_flow_passes_errors_to_the_caller(collect):
    client, server, _ = toy(retry=Retry(attempts=0))

    def flow():
        response = yield from client._exchange(Request.get("posts/nope/comments"))
        yield from response.json()["items"]

    with pytest.raises(NotFoundError):
        collect(Query(client, Custom(flow)))
    assert server.paths == ["/posts/nope/comments"]


def test_closing_an_iterator_early_is_safe():
    client, _, _ = toy()
    iterator = iter(client.posts().comments())
    next(iterator)
    iterator.close()
    iterator.close()


def test_copies_keep_what_a_query_subclass_holds():
    client, _, _ = toy()
    query = client.posts()._each(lambda post: Fixed([post]), Posts)
    query.site = "somewhere"  # ty: ignore[unresolved-attribute]
    for copy in (query.limit(2), query.resume(None), query.skip_errors(), query.with_parent()):
        assert copy.site == "somewhere"
        assert isinstance(copy, Posts)


def test_raise_errors_turns_off_an_edges_own_skipping(collect):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    server.broken.add("p1")
    posts = client.posts()
    lenient = posts._each(
        lambda post: Paged(Request.get(f"posts/{post['id']}/comments"), client._page),
        Query,
        skip=(NotFoundError,),
    )
    assert ids(collect(lenient)) == ["p0c0", "p2c0"]
    with pytest.raises(NotFoundError):
        collect(lenient.raise_errors())


def test_a_problem_with_the_next_page_ends_one_parent_after_its_items(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=3, page_size=2))
    problem = NotFoundError("the rest is gone")

    def comments(limit: int | None = None) -> Query[Any]:
        def child(post: Any) -> Node[Any]:
            def parse(response: Any) -> Page[Any]:
                return Page(client._page(response).items, problem=problem)

            return Limited(Paged(Request.get(f"posts/{post['id']}/comments"), parse), limit)

        return client.posts()._each(child, Query)

    with pytest.raises(NotFoundError, match="the rest is gone"):
        collect(comments())
    assert ids(collect(comments().limit(2))) == ["p0c0", "p0c1"]
    assert ids(collect(comments().skip_errors())) == ["p0c0", "p0c1", "p1c0", "p1c1"]
    # A step that reaches its own limit first goes on to the next parent.
    assert ids(collect(comments(limit=2))) == ["p0c0", "p0c1", "p1c0", "p1c1"]


def book(**pages: tuple[list[Any], str | None]) -> tuple[Toy, list[str]]:
    """A client of an API that answers each cursor with some items and the next cursor.

    The first page is called ``start``. Also the list of the cursors asked for.
    """
    asked: list[str] = []

    def answer(request: Request) -> Any:
        asked.append(str(request.params.get("cursor", "start")))
        assert len(asked) < 1000, "the list does not end"
        items, following = pages[asked[-1]]
        body = {"items": [{"id": item} if isinstance(item, str) else item for item in items]}
        return json_response(body if following is None else {**body, "next": following})

    client = Toy(transport=MockTransport(answer))
    instant(client)
    return client, asked


def until_circle(collect: Any, query: Query[Any]) -> tuple[list[Any], Any]:
    """The items before a query finds that its list goes in circles, and where it had got to."""
    got: list[Any] = []

    def keep(item: Any) -> Any:
        got.append(item)
        assert len(got) < 1000, "the list does not end"
        return item

    with pytest.raises(SchemaError, match="the list would never end") as caught:
        collect(query.map(keep))
    return got, json.loads(json.dumps(caught.value.checkpoint))


@pytest.mark.parametrize("last", ["start", "b", "c"])
def test_cursors_that_come_round_again_end_with_an_error(collect, last):
    pages: dict[str, Any] = {
        "start": (["p0", "p1"], "b"),
        "b": (["p2"], "c"),
        "c": ([], "d"),
        "d": (["p3", "p4"], None if last == "start" else last),
    }
    client, asked = book(**pages)
    if last == "start":
        assert ids(collect(client.posts())) == ["p0", "p1", "p2", "p3", "p4"]
        return
    got, checkpoint = until_circle(collect, client.posts())
    assert ids(got) == ["p0", "p1", "p2", "p3", "p4"]
    assert asked == ["start", "b", "c", "d"]
    # Later runs ask for the last page again, to see whether it leads on now.
    for _ in range(2):
        asked.clear()
        got, checkpoint = until_circle(collect, client.posts().resume(checkpoint))
        assert (got, asked) == ([], ["d"])
    pages["d"] = (["p3", "p4"], "e")
    client, _ = book(**pages, e=(["p5"], None))
    assert ids(collect(client.posts().resume(checkpoint))) == ["p5"]


def test_a_cursor_with_the_name_of_a_credential_is_told_apart(collect):
    class Tokens(Toy):
        def _page(self, response: Response) -> Page[Item]:
            page = super()._page(response)
            following = page.next and Request.get("posts", token=page.next.params["cursor"])
            return Page(page.items, following)

    def answer(request: Request) -> Any:
        number = int(str(request.params.get("token", 0)))
        return json_response({"items": [{"id": number}], "next": (number + 1) % 5})

    client = Tokens(transport=MockTransport(answer))
    instant(client)
    assert until_circle(collect, client.posts())[0] == [{"id": n} for n in (0, 1, 2, 3, 4, 0)]


@pytest.mark.parametrize("first", [{}, {"token": "0"}])
def test_a_circle_is_found_in_a_list_whose_cursor_is_in_the_body(collect, first):
    class Posted(Toy):
        def _page(self, response: Response) -> Page[Item]:
            body = response.json()
            sent = response.request.json
            return Page(
                body["items"], response.request.replace(json={**sent, "token": body["next"]})
            )

    asked: list[str] = []

    def answer(request: Request) -> Any:
        asked.append(request.json.get("token", "0"))
        number = int(asked[-1])
        after = leads.get(number, number + 1)
        return json_response({"items": [{"id": number}], "next": str(after)})

    client = Posted(transport=MockTransport(answer))
    instant(client)

    def posts() -> Query[Item]:
        request = Request("POST", "posts", json={"q": "cats", **first})
        return Query(client, Paged(request, client._page))

    # The first request is sent again only if it had the cursor.
    for back in (0, 2):
        leads = {4: back}
        asked.clear()
        got, checkpoint = until_circle(collect, posts())
        again = [0] if back == 0 and not first else []
        assert [item["id"] for item in got] == [0, 1, 2, 3, 4, *again]
        last = asked[-1]
        for _ in range(2):
            asked.clear()
            got, checkpoint = until_circle(collect, posts().resume(checkpoint))
            assert (got, asked) == ([], [last])
    leads = {6: 6}
    got = collect(posts().resume(checkpoint))
    assert [item["id"] for item in got] == [5, 6]


def test_a_circle_is_found_in_a_later_run_from_wherever_it_starts(collect):
    client, asked = book(start=(["p0"], "a"), a=(["p1", "p2"], "b"), b=(["p3", "p4"], "a"))
    for taken in range(1, 6):
        iterator = iter(client.posts())
        first = [next(iterator) for _ in range(taken)]
        asked.clear()
        got, checkpoint = until_circle(collect, client.posts().resume(iterator.checkpoint))
        assert ids(first + got)[:5] == ["p0", "p1", "p2", "p3", "p4"]
        assert len(asked) <= 3
        assert until_circle(collect, client.posts().resume(checkpoint))[0] == []


def test_an_empty_page_can_close_a_circle(collect):
    client, asked = book(start=(["p0"], "a"), a=([], "b"), b=([], "a"))
    got, checkpoint = until_circle(collect, client.posts())
    assert (ids(got), asked) == (["p0"], ["start", "a", "b"])
    asked.clear()
    assert until_circle(collect, client.posts().resume(checkpoint))[0] == []
    assert asked == ["b"]


def test_a_circle_comes_after_the_items_of_its_page_and_a_limit_before_it(collect):
    client, _ = book(start=(["p0"], "a"), a=(["p1"], "b"), b=(["p2"], "a"))
    assert ids(collect(client.posts(limit=3))) == ["p0", "p1", "p2"]
    assert ids(collect(client.posts().limit(3))) == ["p0", "p1", "p2"]


class Numbered(Toy):
    """Asks for pages by number, up to the first without items."""

    def _page(self, response: Response) -> Page[Item]:
        items = response.json()["items"]
        number = int(str(response.request.params.get("page", 1))) + 1
        return Page(items, response.request.with_params(page=number) if items else None)


def test_an_api_that_ignores_the_page_number_ends_with_an_error(collect):
    served = [["p0", "p1"]] * 100
    asked: list[int] = []

    def answer(request: Request) -> Any:
        asked.append(int(str(request.params.get("page", 1))))
        items = served[asked[-1] - 1] if asked[-1] <= len(served) else []
        return json_response({"items": [{"id": item} for item in items]})

    client = Numbered(transport=MockTransport(answer))
    instant(client)
    got, checkpoint = until_circle(collect, client.posts())
    assert asked == [1, 2, 3, 4]
    assert ids(got) == ["p0", "p1"] * 4
    for _ in range(2):
        asked.clear()
        got, checkpoint = until_circle(collect, client.posts().resume(checkpoint))
        assert (got, asked) == ([], [4])
    # Once the API goes by the number, so does the query.
    served[:] = [[f"q{n}", f"r{n}"] for n in range(6)]
    assert ids(collect(client.posts().resume(checkpoint))) == ["q3", "r3", "q4", "r4", "q5", "r5"]


@pytest.mark.parametrize(
    "served",
    [
        # New items can move everything down by a page or two between two requests.
        [["p0", "p1"]] * 3 + [["p2", "p3"]] * 3 + [["p4"]],
        # Another item is enough.
        [["p0", "p1"], ["p0", "p1"], ["p0", "p1"], ["p1"], ["p0", "p1"], ["p0", "p1"]],
        # Without ids there is no telling.
        [[{"name": "ada"}, "p0"]] * 9,
    ],
)
def test_pages_that_only_look_alike_do_not_end_a_list(collect, served):
    def answer(request: Request) -> Any:
        number = int(str(request.params.get("page", 1)))
        items = served[number - 1] if number <= len(served) else []
        return json_response({"items": [{"id": i} if isinstance(i, str) else i for i in items]})

    client = Numbered(transport=MockTransport(answer))
    instant(client)
    assert len(collect(client.posts())) == sum(map(len, served))


def day(number: int, rows: int = 1, constant: int = 0) -> list[Item]:
    """Rows for a day that have the ids of what they count, some with a count of the day."""
    counts = [{"id": f"views{n}", "day": number} for n in range(rows)]
    return [*counts, *({"id": f"total{n}", "count": 5} for n in range(constant))]


@pytest.mark.parametrize(("rows", "constant"), [(1, 0), (3, 1), (2, 2)])
@pytest.mark.parametrize("itself", [False, True])
def test_rows_that_share_an_id_are_not_the_same_items(collect, rows, constant, itself):
    pages: dict[str, Any] = {
        f"d{n}": (day(n, rows, constant), f"d{n + 1}" if n < 7 else "d7" if itself else None)
        for n in range(1, 8)
    }
    client, asked = book(start=(day(0, rows, constant), "d1"), **pages)
    want = [row for n in range(8) for row in day(n, rows, constant)]
    assert collect(client.posts()) == want
    assert asked == ["start", *pages]


def test_an_api_that_ignores_the_page_number_is_found_while_counts_change(collect):
    asked: list[Any] = []

    def answer(request: Request) -> Any:
        asked.append(request.params.get("page"))
        # The views of two of the five go up with every request.
        views = [len(asked), len(asked), 0, 0, 0]
        return json_response(
            {"items": [{"id": n, "views": count} for n, count in enumerate(views)]}
        )

    client = Numbered(transport=MockTransport(answer))
    instant(client)
    got, checkpoint = until_circle(collect, client.posts())
    assert (len(got), len(asked)) == (20, 4)
    assert until_circle(collect, client.posts().resume(checkpoint))[0] == []
    assert len(asked) == 5


def test_what_a_consumer_does_to_the_items_does_not_count(collect):
    def label(item: Item) -> Item:
        labels.append(item)
        item["label"] = len(labels)
        return item

    def forget(item: Item) -> Item:
        del item["day"]
        return item

    labels: list[Item] = []
    client = Numbered(transport=MockTransport(lambda _: json_response({"items": day(1, 2)})))
    instant(client)
    assert len(until_circle(collect, client.posts().map(label))[0]) == 8

    pages: dict[str, Any] = {f"d{n}": (day(n), f"d{n + 1}") for n in range(1, 8)}
    client, _ = book(start=(day(0), "d1"), **pages, d8=(day(8), None))
    assert collect(client.posts().map(forget)) == [{"id": "views0"}] * 9


def test_a_page_that_leads_to_itself_ends_a_list_unless_its_items_came_before(collect):
    # Some APIs give the same cursor again when there is no more.
    for last in (["p2"], []):
        client, asked = book(start=(["p0", "p1"], "a"), a=(last, "a"))
        assert ids(collect(client.posts())) == ["p0", "p1", *last]
        assert asked == ["start", "a"]
    # One that ignores the cursor gives the first page again, and has more.
    client, asked = book(start=(["p0", "p1"], "a"), a=(["p0", "p1"], "a"))
    got, checkpoint = until_circle(collect, client.posts())
    assert (ids(got), asked) == (["p0", "p1"] * 2, ["start", "a"])
    asked.clear()
    assert until_circle(collect, client.posts().resume(checkpoint))[0] == []
    assert asked == ["a"]


def test_a_checkpoint_does_not_grow_with_the_list():
    pages: dict[str, Any] = {f"c{n}": ([f"p{n}"], f"c{n + 1}") for n in range(300)}
    client, _ = book(start=(["first"], "c0"), **pages, c300=(["last"], None))
    iterator = iter(client.posts())
    sizes = [len(json.dumps(iterator.checkpoint)) for _ in iterator]
    assert len(sizes) == 302
    assert max(sizes) <= sizes[0] + 10


def test_with_parent_reaches_through_a_total_limit(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=2))
    comments = collect(client.posts().comments().limit(3).with_parent("post"))
    assert [c["post"] for c in comments] == ["p0", "p0", "p1"]


def test_with_parent_refuses_batched_steps():
    client, _, _ = toy()
    batched = client.posts()._each(lambda posts: Concat([]), Query, batch=10)
    with pytest.raises(ConfigurationError, match="many parents"):
        batched.with_parent()


def test_with_parent_refuses_a_query_whose_items_have_no_parents():
    client, server, _ = toy()
    posts = client.posts()
    looked_up = Query(client, Nested(Fixed([1, 2]), lambda id: Fixed([{"id": id}])))
    for query in (posts, posts.limit(3), posts.where(bool), looked_up):
        with pytest.raises(ConfigurationError, match="needs a step that follows from another one"):
            query.with_parent("post_id")
    # The key would be on the posts, and only the comments are given.
    with pytest.raises(ConfigurationError, match="needs a step that follows from another one"):
        posts.with_parent("post_id").comments()
    assert server.paths == []


def test_with_parent_refuses_a_step_after_it(collect):
    client, server, _ = toy()
    comments = client.posts(limit=2).comments(limit=1).with_parent("of")
    for query in (
        comments,
        comments.limit(3),
        comments.where(bool).skip_errors(),
        comments.resume(None),
        comments.map(dict),
    ):
        with pytest.raises(ConfigurationError, match="goes after the last step"):
            query._each(lambda comment: Fixed([{"id": "a reply"}]), Query)
        with pytest.raises(ConfigurationError, match="goes after the last step"):
            query._each(lambda comments: Fixed([{"id": "a reply"}]), Query, batch=2)
        with pytest.raises(ConfigurationError, match="goes after the last step"):
            query._look_up(lambda ids: Fixed([{"id": id} for id in ids]), Query, size=5)
    assert server.paths == []
    # It leaves the query it was called on as it was.
    again = client.posts(limit=2).comments(limit=1)
    again.with_parent("of")
    replies = again._each(lambda comment: Fixed([{"id": "a reply"}]), Query)
    assert collect(replies.with_parent("to")) == [
        {"id": "a reply", "to": "p0c0"},
        {"id": "a reply", "to": "p1c0"},
    ]


def test_with_parent_takes_one_list_with_parents_among_several(collect):
    client, _, _ = toy(ToyServer(posts=1, comments=1))
    comments = client.posts().comments()
    both = Query(client, Concat([Fixed([{"id": "alone"}]), comments._node]))
    assert collect(both.with_parent("of")) == [
        {"id": "alone"},
        {"id": "p0c0", "post": "p0", "of": "p0"},
    ]


def test_with_parent_does_not_replace_what_an_item_has(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=1))
    comments = client.posts().comments()
    with pytest.raises(ConfigurationError, match=r"under 'id'.*such as 'parent_id'"):
        collect(comments.with_parent("id"))
    # These say the same as the key would.
    assert collect(comments.with_parent("post")) == collect(comments)


def test_with_parent_takes_a_number_and_its_text_for_the_same_id(collect):
    client, _, _ = toy()
    replies = Query(client, Fixed([{"id": 7}]))._each(
        lambda post: Fixed([{"id": 1, "post": "7"}, {"id": 2}]), Query
    )
    assert collect(replies.with_parent("post")) == [{"id": 1, "post": "7"}, {"id": 2, "post": 7}]


# -- shaping items -----------------------------------------------------------


def odd(post: dict[str, Any]) -> bool:
    return int(post["id"][1:]) % 2 == 1


def test_where_keeps_the_items_a_function_accepts(collect):
    client, _, _ = toy()
    assert ids(collect(client.posts().where(odd))) == ["p1", "p3"]


def test_where_keeps_the_steps_that_follow_and_skips_their_requests(collect):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    query = client.posts().where(lambda post: post["id"] != "p1")
    assert isinstance(query, Posts)
    assert ids(collect(query.comments())) == ["p0c0", "p2c0"]
    assert not any(path.startswith("/posts/p1/") for path in server.paths)


def test_a_steps_limit_counts_before_where_and_a_query_limit_after_it(collect):
    client, _, _ = toy()
    assert ids(collect(client.posts(limit=2).where(odd))) == ["p1"]
    assert ids(collect(client.posts().where(odd).limit(2))) == ["p1", "p3"]


def new(item: dict[str, Any]) -> bool:
    """Whether a post, or the post that a comment is on, is among the first three."""
    return item["id"][:2] in ("p0", "p1", "p2")


def test_take_while_stops_at_the_first_item_a_function_turns_down(collect):
    client, server, _ = toy(ToyServer(posts=20, page_size=2))
    query = client.posts().take_while(new)
    assert isinstance(query, Posts)
    assert ids(collect(query)) == ["p0", "p1", "p2"]
    assert len(server.paths) == 2
    # Later ones that it would accept do not count.
    assert ids(collect(client.posts().take_while(lambda post: not odd(post)))) == ["p0"]
    assert collect(client.posts().take_while(odd)) == []
    assert len(collect(client.posts().take_while(bool))) == 20


def test_take_while_works_with_limits_and_further_steps(collect):
    client, server, _ = toy(ToyServer(posts=9, comments=2, page_size=2))
    posts = client.posts().take_while(new)
    assert ids(collect(posts.limit(2))) == ["p0", "p1"]
    assert ids(collect(client.posts().limit(2).take_while(new))) == ["p0", "p1"]
    assert ids(collect(client.posts().where(odd).take_while(new))) == ["p1"]
    assert collect(posts.map(lambda post: post["id"])) == ["p0", "p1", "p2"]
    server.paths.clear()
    assert ids(collect(posts.comments(limit=1))) == ["p0c0", "p1c0", "p2c0"]
    assert "/posts/p3/comments" not in server.paths
    # The comments on all posts are one list, which ends at the first that is turned down.
    comments = client.posts().comments().take_while(lambda c: c["id"] != "p1c1")
    for named in (comments.with_parent("of"), comments):
        assert ids(collect(named)) == ["p0c0", "p0c1", "p1c0"]
    assert collect(comments.with_parent("of"))[-1]["of"] == "p1"


def test_a_query_that_take_while_stopped_is_finished(tmp_path):
    client, server, _ = toy(ToyServer(posts=9, page_size=2))
    progress = tmp_path / "progress.json"
    query = client.posts().take_while(new).resumable(progress, every=0)
    iterator = iter(query)
    assert ids([next(iterator), next(iterator)]) == ["p0", "p1"]
    iterator.save_checkpoint()
    assert ids(query) == ["p2"]
    assert json.loads(progress.read_text())["checkpoint"] == {"done": True}
    server.paths.clear()
    # The function is not part of what the query is known by, so another one finds it finished too.
    assert query.collect() == []
    assert client.posts().take_while(bool).resumable(progress).collect() == []
    assert client.posts().resumable(progress).collect() == []
    assert server.paths == []


def test_a_limit_reached_before_take_while_stops_can_go_up():
    client, _, _ = toy(ToyServer(posts=9, page_size=2))
    query = client.posts().take_while(new)
    iterator = iter(query.limit(2))
    assert ids(iterator) == ["p0", "p1"]
    assert ids(query.limit(9).resume(iterator.checkpoint)) == ["p2"]


def test_map_passes_each_item_through_a_function(collect):
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    titles = client.posts().map(lambda post: post["title"])
    assert collect(titles) == ["Post 0", "Post 1", "Post 2"]
    # Its items are no longer posts, so the steps for posts are gone.
    assert type(titles) is Query
    assert not hasattr(titles, "comments")
    comments = client.posts().comments(limit=1).map(lambda comment: comment["id"])
    assert collect(comments.limit(2)) == ["p0c0", "p1c0"]
    assert collect(client.posts().where(odd).map(lambda post: post["id"])) == ["p1"]


def test_select_keeps_the_values_at_some_paths(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=1))
    query = client.posts().comments().select("id", post="post", missing="post.id")
    assert collect(query) == [
        {"id": "p0c0", "post": "p0", "missing": None},
        {"id": "p1c0", "post": "p1", "missing": None},
    ]
    assert collect(client.posts().select(self="id", dotted=("title",)))[0] == {
        "self": "p0",
        "dotted": "Post 0",
    }
    odd_items = Query(client, Fixed([1, "text", None, {"id": {"deep": [7]}}]))
    assert collect(odd_items.select("id.deep.0")) == [{"id.deep.0": None}] * 3 + [{"id.deep.0": 7}]


def test_select_refuses_what_it_cannot_name():
    posts = toy()[0].posts()
    with pytest.raises(ConfigurationError, match="at least one path"):
        posts.select()
    with pytest.raises(ConfigurationError, match="two values the name 'id'"):
        posts.select("id", id="title")
    with pytest.raises(ConfigurationError, match="as a keyword"):
        posts.select(("a", "b"))  # ty: ignore[invalid-argument-type]
    with pytest.raises(ConfigurationError, match="as a string, not 3"):
        posts.select(three=3)  # ty: ignore[invalid-argument-type]
    for path in ("", "id.", "a..b"):
        with pytest.raises(ConfigurationError, match="empty key"):
            posts.select(path)


class Later:
    async def __call__(self, item: Any) -> Any:
        return item


async def later(item: Any) -> Any:
    return item


async def stream(item: Any) -> Any:
    yield item


@pytest.mark.parametrize("fn", [later, stream, Later()])
def test_map_and_where_refuse_async_functions(fn):
    posts = toy()[0].posts()
    with pytest.raises(ConfigurationError, match="not an async one"):
        posts.map(fn)
    for method in (posts.where, posts.take_while):
        with pytest.raises(ConfigurationError, match="not an async one"):
            method(fn)


def test_map_and_where_refuse_what_is_not_a_function():
    posts = toy()[0].posts()
    for method in (posts.map, posts.where, posts.take_while):
        with pytest.raises(ConfigurationError, match="takes a function, not None"):
            method(None)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("rule", [404, "NotFoundError", None, (NotFoundError,), ValueError])
def test_skip_errors_refuses_what_can_never_match_an_error(rule):
    comments = toy()[0].posts().comments()
    with pytest.raises(ConfigurationError, match=r"takes ApiError, its subclasses and functions"):
        comments.skip_errors(NotFoundError, rule)


@pytest.mark.parametrize("fn", [later, stream, Later()])
def test_skip_errors_refuses_async_functions(fn):
    with pytest.raises(ConfigurationError, match="not an async one: it is called as each error"):
        toy()[0].posts().comments().skip_errors(fn)


@pytest.mark.parametrize("limit", ["3", 2.5, True, [3], float("inf")])
def test_a_limit_that_is_not_a_whole_number_is_refused_before_any_request(limit):
    client = searchable()
    for ask in (
        lambda: client.posts().limit(limit),
        lambda: client.posts().comments(limit=limit),
        lambda: client.posts(limit=limit),
        lambda: client.search("cats", limit=limit),
        lambda: client.paginate("posts", limit=limit),
        lambda: client.call("posts/list", limit=limit),
    ):
        with pytest.raises(ConfigurationError, match=r"limit must be a whole number.* not "):
            ask()
    assert client._transport.requests == []


def test_a_negative_limit_is_refused_and_zero_is_not(collect):
    client = searchable()
    for ask in (
        lambda limit: client.posts().limit(limit),
        lambda limit: client.posts().comments(limit=limit),
        lambda limit: client.posts(limit=limit),
        lambda limit: client.search("cats", limit=limit),
        lambda limit: client.paginate("posts", limit=limit),
        lambda limit: client.call("posts/list", limit=limit),
    ):
        with pytest.raises(ConfigurationError, match=r"number of 0 or more, or None .* not -1$"):
            ask(-1)
    assert client._transport.requests == []
    assert collect(client.posts(limit=0)) == []
    assert collect(client.posts().limit(0)) == []


def test_a_limit_can_be_none_or_a_whole_number_of_another_kind(collect):
    @functools.total_ordering
    class Int64:
        """What the limit needs of a number that is not an ``int``, such as numpy's."""

        def __init__(self, value: int) -> None:
            self.value = value

        def __index__(self) -> int:
            return self.value

        def __eq__(self, other: object) -> bool:
            return self.value == other

        def __lt__(self, other: Any) -> bool:
            return self.value < other

    client = searchable()
    assert len(collect(client.posts(limit=None).comments(limit=None).limit(None))) == 10
    three: Any = Int64(3)
    assert ids(collect(client.search("cats", limit=three))) == ["p0", "p1", "p2"]
    assert ids(collect(client.posts().limit(three))) == ["p0", "p1", "p2"]


def test_a_limit_that_goes_to_the_api_can_be_anything():
    class Loose(Toy):
        def feed(self, **params: Any) -> Posts:
            return Posts(self, Paged(Request.get("posts", **params), self._page))

    transport = MockTransport(ToyServer(posts=1))
    with pytest.warns(UserWarning, match="has no limit"):
        query = Loose(transport=transport).feed(limit="max")
    assert ids(query.collect()) == ["p0"]
    assert transport.requests[0].params == {"limit": "max"}


def test_where_refuses_a_function_that_gives_something_to_await(collect):
    posts = toy()[0].posts()
    for method in (posts.where, posts.take_while):
        with pytest.raises(
            ConfigurationError, match=rf"{method.__name__}\(\) got something to await"
        ):
            collect(method(lambda post: later(post)))


def test_with_parent_must_come_before_map_or_select(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=1))
    comments = client.posts().comments()
    with pytest.raises(ConfigurationError, match="before them"):
        comments.select("id").with_parent()
    with pytest.raises(ConfigurationError, match="before them"):
        comments.map(dict).limit(3).with_parent()
    assert collect(comments.with_parent("post_id").select("id", "post_id")) == [
        {"id": "p0c0", "post_id": "p0"},
        {"id": "p1c0", "post_id": "p1"},
    ]
    assert ids(collect(comments.where(lambda c: c["id"] != "p0c0").with_parent())) == ["p1c0"]


def test_shaped_queries_keep_where_to_start_and_their_checkpoint_file(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    comments = client.posts().comments()
    iterator = iter(comments.resumable(progress, every=0).select("id"))
    assert [next(iterator) for _ in range(3)] == [{"id": "p0c0"}, {"id": "p0c1"}, {"id": "p1c0"}]
    iterator.save_checkpoint()
    checkpoint = iterator.checkpoint
    rest = ["p1c1", "p2c0", "p2c1"]
    assert comments.resume(checkpoint).map(lambda c: c["id"]).collect() == rest
    assert ids(comments.where(bool).resume(checkpoint).collect()) == rest
    # The same steps, shaped another way, continue the same checkpoint file.
    later = comments.where(lambda c: c["id"] != "p2c0").map(lambda c: c["id"])
    assert later.resumable(progress).collect() == ["p1c1", "p2c1"]


def test_a_where_changed_between_runs_never_gives_one_parents_children_to_another(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=4, comments=3))

    def comments(keep: Any) -> Query[Any]:
        query = client.posts().where(keep).comments().with_parent("post_id")
        return query.resumable(progress, every=0)

    iterator = iter(comments(lambda post: True))
    assert ids([next(iterator) for _ in range(4)]) == ["p0c0", "p0c1", "p0c2", "p1c0"]
    iterator.save_checkpoint()
    rest = comments(lambda post: post["id"] != "p1").collect()
    assert [(c["id"], c["post_id"]) for c in rest] == [
        ("p2c0", "p2"),
        ("p2c1", "p2"),
        ("p2c2", "p2"),
        ("p3c0", "p3"),
        ("p3c1", "p3"),
        ("p3c2", "p3"),
    ]


def test_a_parent_gone_between_runs_leaves_the_next_ones_children_whole(tmp_path):
    server = ToyServer(posts=3, comments=3)
    client, _, _ = toy(server)
    query = client.posts().comments().resumable(tmp_path / "progress.json", every=0)
    iterator = iter(query)
    assert ids([next(iterator) for _ in range(4)]) == ["p0c0", "p0c1", "p0c2", "p1c0"]
    iterator.save_checkpoint()
    del server.posts[1]
    assert ids(query.collect()) == ["p2c0", "p2c1", "p2c2"]


def test_a_checkpoint_names_the_parent_or_the_batch_its_children_belong_to():
    client, _, _ = toy(ToyServer(posts=4, comments=2))
    iterator = iter(client.posts().comments())
    next(iterator)
    checkpoint = dict(iterator.checkpoint or {})
    assert checkpoint.pop("key") == "p0"

    def comments_of(posts: list[dict[str, Any]]) -> Node[Any]:
        pages = [Paged(Request.get(f"posts/{post['id']}/comments"), client._page) for post in posts]
        return Concat(pages)

    iterator = iter(client.posts()._each(comments_of, Query, batch=2))
    next(iterator)
    assert iterator.checkpoint["key"] == ["p0", "p1"]
    # A checkpoint without a key is taken as it is.
    assert ids(client.posts().comments().resume(checkpoint).collect())[:2] == ["p0c1", "p1c0"]


def test_an_error_in_map_stops_at_that_item_and_retrying_comes_back_to_it():
    client, _, _ = toy(ToyServer(posts=3))
    broken = {"p1"}

    def title(post: dict[str, Any]) -> str:
        if post["id"] in broken:
            raise KeyError("title")
        return post["title"]

    iterator = iter(client.posts().map(title))
    assert next(iterator) == "Post 0"
    with pytest.raises(KeyError):
        next(iterator)
    broken.clear()
    assert list(iterator) == ["Post 1", "Post 2"]


def test_shaping_items_leaves_the_fingerprint_alone():
    client = searchable()
    for query in (
        client.search("cats").comments(order="new"),
        Query(client, client.posts()._node),
        client.paginate("posts"),
        client.paginate("posts", limit=3),
    ):
        for shaped in (
            query.map(str),
            query.where(bool),
            query.take_while(bool),
            query.select("id"),
        ):
            assert _fingerprint(shaped) == _fingerprint(query)
    new, top = (
        client.search("cats").comments(order=order).select("id") for order in ("new", "top")
    )
    assert _fingerprint(new) != _fingerprint(top)


# -- resumable queries -----------------------------------------------------


EVERYTHING = ["p0c0", "p0c1", "p1c0", "p1c1", "p2c0", "p2c1"]


def test_a_resumable_query_continues_in_a_later_run(tmp_path, mode):
    progress = tmp_path / "progress.json"
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    server.broken.add("p1")
    query = client.posts().comments().resumable(progress, every=0)

    first: list[Any] = []

    def run():
        if mode == "sync":
            first.extend(query)
            return

        async def collect():
            iterator = aiter(query)
            while True:
                first.append(await anext(iterator))

        asyncio.run(collect())

    with pytest.raises(NotFoundError):
        run()
    assert ids(first) == ["p0c0", "p0c1"]
    assert json.loads(progress.read_text())["checkpoint"] is not None

    server.broken.clear()
    later = client.posts().comments().resumable(progress)
    assert later.continuing
    rest = later.collect() if mode == "sync" else asyncio.run(later.acollect())
    assert ids(first + rest) == EVERYTHING
    assert json.loads(progress.read_text())["checkpoint"] == DONE
    assert later.collect() == []


def test_the_checkpoint_never_gets_ahead_of_the_loop(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    query = client.posts().comments().resumable(progress, every=0)
    handled = []

    def handle_all():
        for item in query:
            if item["id"] == "p1c1":
                raise RuntimeError("the loop failed on this item")
            handled.append(item)

    with pytest.raises(RuntimeError):
        handle_all()
    assert ids(handled) == ["p0c0", "p0c1", "p1c0"]
    # The item the loop failed on comes again; nothing is skipped.
    assert ids(query.collect()) == ["p1c1", "p2c0", "p2c1"]


def test_the_checkpoint_is_saved_from_time_to_time(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    iterator = iter(client.posts().comments().resumable(progress, every=3600))
    next(iterator)
    next(iterator)
    assert not progress.exists()
    iterator.save_checkpoint()
    assert json.loads(progress.read_text())["items"] == 2


def test_the_checkpoint_is_saved_while_the_loop_runs(tmp_path, mode):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    query = client.posts().comments().resumable(progress, every=0)
    counts: list[int] = []

    def look(_: Item) -> None:
        # Another process, or the next run after a kill, sees only what the file has now.
        counts.append(json.loads(progress.read_text())["items"] if progress.exists() else 0)

    if mode == "sync":
        for item in query:
            look(item)
    else:

        async def loop() -> None:
            async for item in query:
                look(item)

        asyncio.run(loop())
    # Each item is saved once the loop asks for the next one.
    assert counts == [0, 1, 2, 3, 4, 5]


def test_the_checkpoint_is_saved_when_the_query_stops_by_itself(tmp_path, mode):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    query = client.posts().comments()

    async def run_out(iterator: Any) -> None:
        async for _ in iterator:
            pass

    def saved(progress: Path) -> dict[str, Any]:
        """What the file holds after the query stops, with its iterator still around."""
        kept = query.resumable(progress, every=3600)
        iterator: Any = iter(kept) if mode == "sync" else aiter(kept)
        with contextlib.suppress(NotFoundError):
            if mode == "sync":
                list(iterator)
            else:
                asyncio.run(run_out(iterator))
        return json.loads(progress.read_text())

    server.broken.add("p2")
    assert saved(tmp_path / "failed.json")["items"] == 4
    server.broken.clear()
    ended = saved(tmp_path / "ended.json")
    assert (ended["items"], ended["checkpoint"]) == (6, DONE)


def test_a_checkpoint_file_belongs_to_one_query(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    iterator = iter(client.posts().comments().limit(10).resumable(progress, every=0))
    next(iterator)
    next(iterator)
    iterator.save_checkpoint()
    with pytest.raises(ConfigurationError, match="different query"):
        client.posts().limit(10).resumable(progress).collect()
    # A limit is a total over every run, and can change between them.
    rest = client.posts().comments().limit(4).resumable(progress).collect()
    assert ids(rest) == ["p1c0", "p1c1"]
    assert json.loads(progress.read_text())["items"] == 4


class Searches(Posts):
    def comments(self, *, order: str = "new", limit: int | None = None) -> Query[Item]:
        client = self._client
        return self._each(
            lambda post: Limited(
                Paged(Request.get(f"posts/{post['id']}/comments", order=order), client._page),
                limit,
            ),
            Query,
        )


class Searchable(Toy):
    def search(self, text: str, *, limit: int | None = None, **params: Any) -> Searches:
        request = Request.get("posts", q=text, per_page=self._page_size(limit, 3), **params)
        return Searches(self, Limited(Paged(request, self._page), limit))


def searchable(**options: Any) -> Searchable:
    client = Searchable(transport=MockTransport(ToyServer(posts=5, comments=2)), **options)
    instant(client)
    return client


def test_limits_and_page_sizes_can_change_between_runs(tmp_path):
    progress = tmp_path / "progress.json"
    iterator = iter(searchable().search("cats", limit=2).comments().resumable(progress, every=0))
    assert ids([next(iterator), next(iterator), next(iterator)]) == ["p0c0", "p0c1", "p1c0"]
    iterator.save_checkpoint()
    # The limit and the client's page_size both set the page size of the first request.
    later = searchable(page_size=1).search("cats", limit=3).comments().resumable(progress)
    assert ids(later.collect()) == ["p1c1", "p2c0", "p2c1"]


def test_the_arguments_of_every_step_tell_queries_apart():
    client = searchable()
    same = [client.search("cats").comments(limit=3), client.search(text="cats").comments(limit=9)]
    assert len({_fingerprint(query) for query in same}) == 1
    different = [
        client.search("cats").comments(),
        client.search("cats", limit=3).comments(limit=3),
        client.search("cats").comments(order="top"),
        client.search("dogs").comments(),
        client.search("cats", lang="en").comments(),
        client.search("cats"),
        client.search("cats").limit(5).comments(),
        client.search("cats").comments().limit(5),
        client.posts().comments(),
    ]
    prints = [_fingerprint(query) for query in [same[0], *different]]
    assert len(set(prints)) == len(prints)
    # What does not change what is collected leaves the fingerprint alone.
    query = client.search("cats").comments()
    assert _fingerprint(query) == _fingerprint(client.search("cats").comments(limit=None))
    for variant in (query.skip_errors(), query.with_parent(), query.resume({"done": True})):
        assert _fingerprint(variant) == _fingerprint(query)
    assert _fingerprint(query.limit(5)) == _fingerprint(query.limit(50))


def test_the_name_of_an_argument_by_position_can_change_between_versions(tmp_path):
    class Before(Toy):
        def post(self, id: str, order: str | None = None, /, **params: Any) -> Posts:
            request = Request.get("posts", **{"q": id, **params})
            return Posts(self, Limited(Paged(request, self._page), None))

    class After(Toy):
        def post(self, post: str, sort: str | None = None, /, **params: Any) -> Posts:
            request = Request.get("posts", **{"q": post, **params})
            return Posts(self, Limited(Paged(request, self._page), None))

    def client(cls: type[Any]) -> Any:
        return cls(transport=MockTransport(ToyServer(posts=3)))

    before, after = client(Before), client(After)
    progress = tmp_path / "progress.json"
    iterator = iter(before.post("a").resumable(progress, every=0))
    next(iterator)
    iterator.save_checkpoint()
    assert ids(after.post("a").resumable(progress).collect()) == ["p1", "p2"]
    # The order they are given in still counts, and so does a parameter with the old name.
    different = [
        after.post("a"),
        after.post("b"),
        after.post("a", "b"),
        after.post("b", "a"),
        after.post("a", id="b"),
        after.post("b", id="a"),
        after.post("a", post="b"),
    ]
    assert len({_fingerprint(query) for query in different}) == len(different)


def test_a_checkpoint_file_refuses_a_query_whose_edge_has_other_arguments(tmp_path):
    progress = tmp_path / "progress.json"
    iterator = iter(searchable().search("cats").comments(order="new").resumable(progress))
    next(iterator)
    iterator.save_checkpoint()
    with pytest.raises(ConfigurationError, match="different query"):
        searchable().search("cats").comments(order="top").resumable(progress).collect()


def test_a_query_is_told_apart_by_where_its_client_gets_data():
    def site(name: str) -> str:
        return _fingerprint(StackExchange(site=name).questions(tagged="python"))

    def instance(url: str) -> str:
        return _fingerprint(Mastodon(url).hashtag("python"))

    assert site("superuser") == site("superuser")
    assert site("superuser") != site("stackoverflow")
    assert instance("https://mastodon.social") != instance("https://fosstodon.org")


def assert_told_apart(same: list[Query[Any]], different: list[Query[Any]]) -> None:
    """Check that ``same`` count as one query, and each of ``different`` as one of its own."""
    assert len({_fingerprint(query) for query in same}) == 1
    prints = [_fingerprint(query) for query in [same[0], *different]]
    assert len(set(prints)) == len(prints)


def test_paginate_queries_are_told_apart_by_what_was_asked_for():
    client, _, _ = toy()

    def query(
        url: str = "posts?sort=new", headers: dict[str, str] | None = None, **params: Any
    ) -> Query[Item]:
        return client.paginate(url, params=params, headers=headers, limit=3)

    assert_told_apart(
        [
            query(lang="en", per_page=5),
            query(per_page="5", lang="en"),
            query("posts", sort="new", lang="en", per_page=5),
            client.paginate("posts?sort=new&lang=en&per_page=5", limit=30),
        ],
        [
            query("users?sort=new", lang="en", per_page=5),
            query(lang="de", per_page=5),
            query(lang="en"),
            query(lang="en", per_page=5, limit=5),
            query(lang="en", per_page=5, headers={"Accept": "text/html"}),
            query(lang="en", per_page=5, headers={"Accept": "text/plain"}),
            client.paginate("posts?sort=new&lang=en&per_page=5"),
            query(lang="en", per_page=5).limit(3),
        ],
    )
    assert_told_apart(
        [query(headers={"Accept": "text/html"}), query(headers={"accept": "text/html"})], []
    )


def test_calls_are_told_apart_by_what_was_asked_for():
    client, _, _ = toy()
    assert_told_apart(
        [
            client.call("posts/list", limit=3, lang="en"),
            client.call("posts/list", limit=30, params={"lang": "en"}),
        ],
        [
            client.call("posts/list", lang="en"),
            client.call("posts/find", limit=3, lang="en"),
            client.call("posts/list", limit=3, lang="de"),
            client.call("posts/list", limit=3, lang="en", sort="new"),
            # Parameters of the API with the names of call()'s own.
            client.call("posts/list", limit=3, lang="en", params={"limit": 3}),
            client.call("posts/list", limit=3, lang="en", params={"limit": 4}),
            client.call("posts/list", lang="en", params={"limit": 3}),
            client.call("posts/list", limit=3, lang="en", params={"params": "x"}),
        ],
    )


def test_a_credentials_value_does_not_tell_queries_apart():
    client = searchable()

    def by_hand(token: str) -> Query[Any]:
        headers = {"Authorization": f"Bearer {token}"}
        request = Request("GET", f"https://me:{token}@toy.test/api/posts", {"key": token}, headers)
        return Query(client, Paged(request, client._page))

    def in_a_body(token: str) -> Query[Any]:
        json = {"auth": [{"password": token}], "token": token}
        request = Request("POST", "posts", json=json, data={"client_secret": token})
        return Query(client, Paged(request, client._page))

    def at(token: str) -> Query[Any]:
        return Searchable(base_url=f"https://me:{token}@toy.test/api").search("cats")

    ways = [
        lambda token: client.paginate("posts", params={"access_token": token}),
        lambda token: client.paginate(f"posts?access_token={token}&sort=new"),
        lambda token: client.paginate(f"https://me:{token}@toy.test/api/posts"),
        lambda token: client.paginate("posts", headers={"X-Api-Key": token}),
        lambda token: client.paginate("posts", headers={"Authorization": f"Bearer {token}"}),
        lambda token: client.call("posts/list", access_token=token),
        lambda token: client.call("posts/list", accessToken=token),
        lambda token: client.call("posts/list", authorization=f"Bearer {token}"),
        lambda token: client.call("posts/list", x_foo_api_key=token),
        lambda token: client.call("posts/list", params={"X-Api-Key": token}),
        lambda token: client.search("cats", access_token=token),
        lambda token: client.search("cats", access_token=token).comments(),
        by_hand,
        in_a_body,
        at,
    ]
    assert_told_apart([ways[0]("A1"), ways[0]("B2")], [way("A1") for way in ways[1:5]])
    for number, way in enumerate(ways):
        assert _fingerprint(way("A1")) == _fingerprint(way("B2")), number


def test_a_parameter_with_a_name_like_a_credentials_tells_queries_apart():
    client = searchable()
    for name in ("page_token", "pageToken", "valid_token", "hide_secret"):
        for ask in (client.search, client.call):
            assert_told_apart([ask("cats", **{name: "a"})], [ask("cats", **{name: "b"})])


def test_a_query_continues_with_a_renewed_credential(tmp_path, collect):
    transport = MockTransport(ToyServer(posts=5, page_size=2))

    def posts(token: str) -> Query[Item]:
        client = Toy(transport=transport)
        instant(client)
        given = {"params": {"access_token": token}, "headers": {"X-Api-Key": token}}
        return client.paginate("posts", **given).resumable(tmp_path / "posts.checkpoint", every=0)

    iterator = iter(posts("A1"))
    assert ids([next(iterator) for _ in range(3)]) == ["p0", "p1", "p2"]
    iterator.save_checkpoint()
    asked = len(transport.requests)
    assert ids(collect(posts("B2"))) == ["p3", "p4"]
    for request in transport.requests[asked:]:
        assert (request.params["access_token"], request.headers["X-Api-Key"]) == ("B2", "B2")


#: The cursors of the pages of a :func:`posted` list. One is the text that stands for a credential.
CURSORS = ["c0", "REDACTED", "c2", "c3"]


def posted(part: str, first: dict[str, Any], cursor: str, sent: list[Any]) -> Query[Item]:
    """A list read by POST, two items a page, with its credential and ``cursor`` in the body.

    ``first`` is the body of the first request. Its list ``auth`` has one entry
    more on the second page, and one less on those after it.
    """

    def handle(request: Request):
        body = getattr(request, part)
        sent.append(body)
        page = CURSORS.index(body.get(cursor) or "c0")
        items = [{"id": f"p{page}a"}, {"id": f"p{page}b"}]
        return json_response({"items": items, "next": CURSORS[page + 1 : page + 2]})

    def parse(response: Response) -> Page[Item]:
        body, request = response.json(), response.request
        if not body["next"]:
            return Page(body["items"])
        given = {**getattr(request, part), cursor: body["next"][0]}
        if "auth" in given:
            auth = given["auth"]
            given["auth"] = [*auth, {"id": 3}] if len(auth) == 2 else auth[:1]
        return Page(body["items"], request.replace(**{part: given}))

    client = Toy(transport=MockTransport(handle))
    instant(client)
    return Query(client, Paged(Request("POST", "posts", **{part: first}), parse))


@pytest.mark.parametrize("part", ["json", "data"])
@pytest.mark.parametrize("cursor", ["page", "token", "key"])
@pytest.mark.parametrize("start", [None, "c0", "REDACTED"])
def test_a_list_with_a_credential_in_the_body_continues_where_it_stopped(
    tmp_path, collect, caplog, part, cursor, start
):
    def first(password: str) -> dict[str, Any]:
        given: Any = {"auth": [{"password": password}, {"id": 2}]}
        return {**(given if part == "json" else {"password": password}), cursor: start}

    whole = ids(collect(posted(part, first("OLD"), cursor, [])))
    assert whole[0] == ("p1a" if start == "REDACTED" else "p0a")
    for password, stop in itertools.product(("OLD", "NEW"), range(1, len(whole))):
        wanted: list[Any] = []
        collect(posted(part, first(password), cursor, wanted))
        progress = tmp_path / f"{password}{stop}.checkpoint"
        iterator = iter(posted(part, first("OLD"), cursor, []).resumable(progress, every=0))
        taken = ids([next(iterator) for _ in range(stop)])
        iterator.save_checkpoint()
        assert "OLD" not in progress.read_text()

        caplog.clear()
        saved = json.loads(json.dumps(iterator.checkpoint))
        for way in ("resume", "resumable"):
            sent: list[Any] = []
            query = posted(part, first(password), cursor, sent)
            again = query.resume(saved) if way == "resume" else query.resumable(progress)
            assert taken + ids(collect(again)) == whole
            assert sent == wanted[stop // 2 :]
        assert [record.getMessage().split(" is not ")[0] for record in caplog.records] == (
            [f"{progress}: the value of password"] if password == "NEW" else []
        )


@pytest.mark.parametrize("part", ["json", "data"])
def test_a_credential_in_the_body_is_left_out_if_the_query_has_none_now(part):
    iterator = iter(posted(part, {"password": "OLD", "tag": "x"}, "token", []))
    for _ in range(3):
        next(iterator)
    sent: list[Any] = []
    posted(part, {"tag": "x"}, "token", sent).resume(iterator.checkpoint).collect()
    assert sent == [{"tag": "x", "token": cursor} for cursor in CURSORS[1:]]


class Keyed(Searchable):
    """A client with a step whose own arguments have the names of credentials."""

    def feed(self, *, api_key: str = "", secret: bool = False, limit: int | None = None) -> Posts:
        request = Request.get("posts", api_key=api_key, secret=secret)
        return Posts(self, Limited(Paged(request, self._page), limit))


def test_a_steps_own_argument_can_be_a_credential():
    client = Keyed()
    assert_told_apart(
        [client.feed(api_key="A1").comments(), client.feed(api_key="B2").comments()],
        [client.feed().comments(), client.feed(api_key="A1", limit=3).comments()],
    )
    # A yes-or-no argument is none, even with the name of one.
    assert_told_apart([client.feed(secret=True)], [client.feed(secret=False)])


def by_hand(client: Toy, value: str) -> Query[Item]:
    return Query(client, Paged(Request.get("posts", key=value), client._page))


@pytest.mark.parametrize(
    ("name", "ask"),
    [
        ("key", lambda client, value: client.paginate("posts", params={"key": value})),
        ("key", lambda client, value: client.paginate(f"posts?key={value}")),
        ("x-api-key", lambda client, value: client.paginate("posts", headers={"X-Api-Key": value})),
        ("token", lambda client, value: client.call("posts/list", token=value)),
        ("token", lambda client, value: client.search("cats", token=value)),
        ("token", lambda client, value: client.search("cats", token=value).comments().limit(9)),
        ("api_key", lambda client, value: client.feed(api_key=value)),
        ("key", by_hand),
    ],
)
def test_a_value_that_was_hidden_and_has_changed_is_named(tmp_path, caplog, name, ask):
    progress = tmp_path / "progress.json"
    operation = {"operationId": "posts/list", "parameters": [{"name": "token", "in": "query"}]}
    spec = {"openapi": "3.0.0", "paths": {"/posts": {"get": operation}}}

    def run(value: str, count: int) -> None:
        client = Keyed(transport=MockTransport(ToyServer(posts=5, page_size=2)), spec=spec)
        instant(client)
        iterator = iter(ask(client, value).resumable(progress, every=0))
        for _ in range(count):
            next(iterator)
        iterator.save_checkpoint()

    run("Linux-hunter2", 1)
    run("Linux-hunter2", 1)
    assert not caplog.records
    run("macOS-hunter3", 1)
    (record,) = caplog.records
    assert f"{progress}: the value of {name} is not the one of the last run" in record.getMessage()
    # It says so once, and goes on.
    run("macOS-hunter3", 1)
    assert len(caplog.records) == 1
    saved = json.loads(progress.read_text())
    assert saved["items"] == 4
    # Two hex digits are all that is kept of a value.
    assert list(saved["hidden"]) == [name]
    assert len(saved["hidden"][name]) == 2
    with pytest.raises(ConfigurationError) as caught:
        searchable().search("dogs", token="Linux-hunter2").resumable(progress).collect()
    for text in (progress.read_text(), caplog.text, str(caught.value)):
        assert "hunter" not in text


def test_the_trace_of_a_hidden_value_is_the_same_wherever_it_is():
    params = redact_params({"key": "hunter2", "token": "hunter2", "sort": "new"})
    headers = redact_headers({"Cookie": "hunter2"})
    assert params == {"key": "REDACTED", "token": "REDACTED", "sort": "new"}
    assert repr(params["key"]) == "'REDACTED'"
    # A trace that depended on the file or the name would let somebody rule out more guesses.
    assert len({params["key"].trace, params["token"].trace, headers["Cookie"].trace}) == 1


def test_how_a_client_follows_a_list_does_not_tell_queries_apart():
    class Ends(Toy):
        def _paged(self, request: Request, limit: int | None) -> Node[Item]:
            return Limited(Ending(super()._paged(request, None), lambda error: False), limit)

    for ask in (lambda client: client.paginate("posts"), lambda client: client.call("posts/list")):
        assert _fingerprint(ask(Ends())) == _fingerprint(ask(Toy()))


FINGERPRINT_SCRIPT = """
import datetime
from tests.test_query import searchable
from socialreaper.query import _fingerprint
since = datetime.date(2026, 1, 2)
client = searchable()
query = client.search("cats", tags={"b", "a", "c"}, since=since)
print(_fingerprint(query.comments(order="top")))
print(_fingerprint(client.paginate("posts?sort=new", params={"n": 5}, headers={"A": "b"}, limit=3)))
print(_fingerprint(client.call("posts/list", tags={"b", "a", "c"}, since=since, limit=3)))
"""


@pytest.mark.parametrize("address", ["0x7f0b5c1d2e30", "0x000001F2A3B4C5D0"])
def test_the_address_of_an_object_is_no_part_of_a_fingerprint(address):
    class Named:
        def __init__(self, address: str) -> None:
            self.address = address

        def __repr__(self) -> str:
            return f"<function parse at {self.address}>"

    def fingerprint(address: str) -> str:
        parse: Any = Named(address)
        return _fingerprint(Query(toy()[0], Paged(Request.get("posts"), parse)))

    assert fingerprint(address) == fingerprint("0x1")


def test_fingerprints_are_the_same_in_every_process(tmp_path):
    root = Path(__file__).parent.parent
    prints = set()
    for seed in ("1", "2", "3"):
        result = subprocess.run(  # noqa: S603 - runs this interpreter
            [sys.executable, "-c", FINGERPRINT_SCRIPT],
            cwd=tmp_path,
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(root)},
            capture_output=True,
            text=True,
            check=True,
        )
        prints.add(tuple(result.stdout.split()))
    # A change here would make checkpoint files from earlier releases look like other queries.
    assert prints == {("d87ea53e6b628a3c", "6971cd852ea724e3", "0a0b6ecda367167b")}


def test_adding_or_removing_a_limit_after_resumable_makes_another_query(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=5, comments=3))
    iterator = iter(client.posts().comments().resumable(progress).limit(12))
    for _ in range(4):
        next(iterator)
    iterator.save_checkpoint()
    with pytest.raises(ConfigurationError, match="different query"):
        client.posts().comments().resumable(progress).collect()
    rest = client.posts().comments().resumable(progress).limit(5).collect()
    assert ids(rest) == ["p1c1"]


@pytest.mark.parametrize(
    ("given", "kind"),
    [("posts.checkpoint", "string"), (Path("posts.checkpoint"), "path"), (b"{}", "string")],
)
def test_resume_says_that_a_path_goes_to_resumable(given, kind):
    with pytest.raises(ConfigurationError, match=f"not a {kind}.*give its path to resumable"):
        toy()[0].posts().resume(given)


def test_a_checkpoint_file_from_another_version_is_refused(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy()
    query = client.posts().resumable(progress)
    for version in ({}, {"version": 1}, {"version": 2}):
        progress.write_text(json.dumps({**version, "query": "abc", "items": 1, "checkpoint": None}))
        with pytest.raises(
            ConfigurationError, match=r"another version of socialreaper.* delete it"
        ):
            query.collect()
    for text in ("[]", "", '{"id": "p0"}'):
        progress.write_text(text)
        with pytest.raises(
            ConfigurationError, match="is not a checkpoint file; give this query an"
        ):
            query.collect()


def nothing():
    return
    yield


def wrong_states(client: Toy) -> list[tuple[Node[Any], Any]]:
    paged = Paged(Request.get("posts"), client._page)
    paged_state = {"request": Request.get("posts").to_dict(), "given": ["p1"]}
    nested = client.posts().comments()._node
    nested_state = {"parent": None, "child": paged_state}
    limited_state = {"inner": paged_state, "count": 1}
    concat_state = {"node": 1, "inner": None}
    return [
        (paged, limited_state),
        (paged, nested_state),
        (paged, {"skip": 1}),
        (nested, paged_state),
        (nested, limited_state),
        (Limited(paged, 5), paged_state),
        (Limited(paged, 5), concat_state),
        (Lookup(Fixed([1]), lambda ids: Fixed(ids), 2), nested_state),
        (nested, {"parent": None, "left": [], "asked": []}),
        (Concat([paged]), limited_state),
        (Custom(nothing), paged_state),
        (Fixed([1, 2]), paged_state),
        (Fixed([1, 2]), ["index", 1]),
    ]


@pytest.mark.parametrize("number", range(len(wrong_states(toy()[0]))))
def test_a_step_refuses_a_checkpoint_made_by_another_kind_of_step(number):
    client, server, _ = toy()
    node, state = wrong_states(client)[number]
    with pytest.raises(ConfigurationError, match="does not fit this query"):
        Query(client, node).resume(state).collect()
    assert server.paths == []


def test_an_interrupted_call_does_not_leave_the_client_waiting_for_a_token():
    tokens = []

    def handle(request: Request):
        if request.url.endswith("/token"):
            tokens.append(request)
            if len(tokens) == 1:
                raise KeyboardInterrupt
            return json_response({"access_token": "fresh", "expires_in": 3600})
        return json_response({"items": []})

    client = Toy(transport=MockTransport(handle))
    client._auth = ClientCredentialsAuth("https://id.test/token", "id", "secret")
    instant(client)
    try:
        client.fetch("posts")
    except KeyboardInterrupt:
        # Retrying while the interruption is still being handled is the usual pattern.
        assert not client._acquiring
        assert client.fetch("posts") == {"items": []}
    assert len(tokens) == 2


def test_a_cancelled_async_call_does_not_leave_the_client_waiting_for_a_token():
    class Stalls:
        def __init__(self) -> None:
            self.tokens = 0

        async def asend(self, request: Request):
            if request.url.endswith("/token"):
                self.tokens += 1
                if self.tokens == 1:
                    await asyncio.sleep(3600)
                answer = json_response({"access_token": "fresh", "expires_in": 3600})
            else:
                answer = json_response({"items": []})
            return type(answer)(answer.status, answer.headers, answer.content, request)

        async def aclose(self) -> None:
            pass

    async def scenario() -> Any:
        client = Toy(transport=Stalls())
        client._auth = ClientCredentialsAuth("https://id.test/token", "id", "secret")
        try:
            await asyncio.wait_for(client.afetch("posts"), timeout=0.05)
        except TimeoutError:
            assert not client._acquiring
            return await asyncio.wait_for(client.afetch("posts"), timeout=2)

    assert asyncio.run(scenario()) == {"items": []}


def test_the_checkpoint_is_saved_when_the_loop_stops_between_saves(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    handled = []

    def interrupted():
        for item in client.posts().comments().resumable(progress, every=3600):
            if len(handled) == 3:
                raise KeyboardInterrupt
            handled.append(item)

    with pytest.raises(KeyboardInterrupt):
        interrupted()
    # The item the loop was on when it stopped comes again; the ones before it do not.
    assert json.loads(progress.read_text())["items"] == 3
    rest = client.posts().comments().resumable(progress).collect()
    assert ids(handled + rest) == EVERYTHING


def test_closing_a_resumable_iterator_saves_what_the_loop_finished_with(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    iterator = iter(client.posts().comments().resumable(progress, every=3600))
    assert ids([next(iterator), next(iterator)]) == ["p0c0", "p0c1"]
    iterator.close()
    assert json.loads(progress.read_text())["items"] == 1
    # first() hands over one item that nobody has finished with yet.
    assert client.posts().comments().resumable(progress).first()["id"] == "p0c1"
    assert json.loads(progress.read_text())["items"] == 1


# -- limits and checkpoints over several runs --------------------------------


def test_giving_a_step_a_limit_or_taking_it_away_makes_another_query(tmp_path):
    client, _, _ = toy(ToyServer(posts=20, page_size=5))
    for before, after in [(None, 10), (10, None)]:
        progress = tmp_path / f"{before}-{after}.json"
        iterator = iter(client.posts(limit=before).resumable(progress))
        for _ in range(7):
            next(iterator)
        iterator.save_checkpoint()
        with pytest.raises(ConfigurationError, match="different query"):
            client.posts(limit=after).resumable(progress).collect()
    # The number itself can change.
    rest = client.posts(limit=12).resumable(tmp_path / "10-None.json").collect()
    assert ids(rest) == [f"p{n}" for n in range(7, 12)]


def test_a_query_built_without_steps_is_told_apart_by_whether_it_has_a_limit():
    client, _, _ = toy()

    def paged(limit: int | None) -> Query[Any]:
        return Query(client, Limited(Paged(Request.get("posts"), client._page), limit))

    assert _fingerprint(paged(3)) == _fingerprint(paged(30))
    assert _fingerprint(paged(3)) != _fingerprint(paged(None))
    assert _fingerprint(client.paginate("posts", limit=3)) == _fingerprint(
        client.paginate("posts", limit=30)
    )
    assert _fingerprint(client.paginate("posts", limit=3)) != _fingerprint(client.paginate("posts"))


def test_a_limit_that_was_reached_can_be_raised(tmp_path, mode):
    client, server, _ = toy(ToyServer(posts=20, comments=2, page_size=5))

    def run(query: Query[Any], name: str) -> list[str]:
        query = query.resumable(tmp_path / name)
        return ids(query.collect() if mode == "sync" else asyncio.run(query.acollect()))

    assert run(client.posts(limit=4), "posts") == ["p0", "p1", "p2", "p3"]
    server.paths.clear()
    # The same limit again collects nothing, and sends nothing.
    assert run(client.posts(limit=4), "posts") == []
    assert server.paths == []
    assert run(client.posts(limit=8), "posts") == ["p4", "p5", "p6", "p7"]
    assert json.loads((tmp_path / "posts").read_text())["items"] == 8

    assert run(client.posts(limit=1).comments(), "nested") == ["p0c0", "p0c1"]
    assert run(client.posts(limit=2).comments(), "nested") == ["p1c0", "p1c1"]
    assert run(client.posts().comments().limit(3), "total") == ["p0c0", "p0c1", "p1c0"]
    assert run(client.posts().comments().limit(5), "total") == ["p1c1", "p2c0"]
    assert run(client.posts(limit=0), "zero") == []
    assert run(client.posts(limit=2), "zero") == ["p0", "p1"]


def test_a_later_steps_limit_can_be_raised_for_the_last_parent(tmp_path, mode):
    client, server, _ = toy(ToyServer(posts=3, comments=5, page_size=2))

    def run(query: Query[Any], name: str) -> list[str]:
        query = query.resumable(tmp_path / name)
        return ids(query.collect() if mode == "sync" else asyncio.run(query.acollect()))

    # One parent, as in x.user(...).posts(limit=...).
    assert run(client.posts(limit=1).comments(limit=2), "one") == ["p0c0", "p0c1"]
    assert run(client.posts(limit=1).comments(limit=2), "one") == []
    assert run(client.posts(limit=1).comments(limit=4), "one") == ["p0c2", "p0c3"]
    assert run(client.posts(limit=1).comments(limit=9), "one") == ["p0c4"]
    # The comments are done; the posts' own limit could still be raised.
    assert json.loads((tmp_path / "one").read_text())["checkpoint"]["child"] is None

    # Several parents: the comments of the first would be missing.
    assert run(client.posts(limit=2).comments(limit=1), "many") == ["p0c0", "p1c0"]
    saved = (tmp_path / "many").read_text()
    server.paths.clear()
    with pytest.raises(ConfigurationError) as caught:
        run(client.posts(limit=3).comments(limit=2), "many")
    assert "the limit of comments() was 1 in an earlier run and is 2 now" in str(caught.value)
    assert f"Go on with limit=1, or delete {tmp_path / 'many'} to start again" in str(caught.value)
    assert not server.paths
    assert (tmp_path / "many").read_text() == saved
    # The limit of the first step can go up all the same.
    assert run(client.posts(limit=3).comments(limit=1), "many") == ["p2c0"]
    server.paths.clear()
    assert run(client.posts(limit=3).comments(limit=1), "many") == []
    assert not any("comments" in path for path in server.paths)


def test_a_finished_query_is_not_done_when_a_limit_left_items_out(tmp_path, mode):
    client, server, _ = toy(ToyServer(posts=3, comments=2))
    server.comments["p2"] = server.comments["p2"][:1]
    progress = tmp_path / "progress.json"

    def run(limit: int) -> list[str]:
        query = client.posts().comments(limit=limit).resumable(progress)
        return ids(query.collect() if mode == "sync" else asyncio.run(query.acollect()))

    # The last post has no more than its one comment, and the others do.
    assert run(1) == ["p0c0", "p1c0", "p2c0"]
    with pytest.raises(ConfigurationError, match="was 1 in an earlier run and is 2 now"):
        run(2)
    server.paths.clear()
    assert run(1) == []
    assert not server.paths

    # Nothing was left out here, so a higher limit gives nothing more.
    progress.unlink()
    assert len(run(2)) == 5
    assert json.loads(progress.read_text())["checkpoint"] == DONE
    assert run(3) == []


def test_the_checkpoint_at_a_limit_continues_with_a_higher_one():
    client, _, _ = toy(ToyServer(posts=6, page_size=2))
    iterator = iter(client.posts(limit=3))
    assert ids(list(iterator)) == ["p0", "p1", "p2"]
    assert iterator.checkpoint != DONE
    assert client.posts(limit=3).resume(iterator.checkpoint).collect() == []
    assert ids(client.posts(limit=5).resume(iterator.checkpoint).collect()) == ["p3", "p4"]
    # A query that runs out of items before its limit is done.
    iterator = iter(client.posts(limit=10))
    assert len(list(iterator)) == 6
    assert iterator.checkpoint == DONE


class Quiet(Posts):
    def comments(self, *, limit: int | None = None) -> Query[Item]:
        client = self._client
        return self._each(
            lambda post: (
                Fixed([])
                if post.get("quiet")
                else Limited(
                    Paged(Request.get(f"posts/{post['id']}/comments"), client._page), limit
                )
            ),
            Query,
        )


def test_an_empty_step_accepts_any_checkpoint(tmp_path):
    client, server, _ = toy(ToyServer(posts=2, comments=3, page_size=2))
    paged_state = {"request": Request.get("posts").to_dict(), "given": ["p1"]}
    assert Query(client, Fixed([])).resume(paged_state).collect() == []

    progress = tmp_path / "progress.json"
    iterator = iter(Quiet(client, client.posts()._node).comments().resumable(progress))
    assert ids([next(iterator), next(iterator)]) == ["p0c0", "p0c1"]
    iterator.save_checkpoint()
    # Before the next run a post with nothing to ask for takes the saved place.
    server.posts.insert(0, {"id": "new", "quiet": True})
    rest = ids(Quiet(client, client.posts()._node).comments().resumable(progress).collect())
    assert rest[-3:] == ["p1c0", "p1c1", "p1c2"]


@pytest.mark.parametrize("ending", ["dropped", "closed", "closed asynchronously"])
def test_an_iterator_ended_late_leaves_a_newer_checkpoint_alone(tmp_path, ending):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=10, page_size=5))
    query = client.posts().resumable(progress, every=3600)
    if ending == "closed asynchronously":
        old_async = aiter(query)

        async def take() -> list[Any]:
            return [await anext(old_async) for _ in range(4)]

        taken = asyncio.run(take())
    else:
        old = iter(query)
        taken = [next(old) for _ in range(4)]
    assert ids(taken) == ["p0", "p1", "p2", "p3"]
    # The same query runs to its end while the first iterator is still about.
    assert len(query.collect()) == 10
    if ending == "dropped":
        del old
        gc.collect()
    elif ending == "closed":
        old.close()
    else:
        asyncio.run(old_async.aclose())
    assert json.loads(progress.read_text())["checkpoint"] == DONE
    assert query.collect() == []


def test_checkpoints_keep_no_credential_parameters(tmp_path):
    progress = tmp_path / "progress.json"
    server = ToyServer(posts=5, page_size=2)
    sent: list[dict[str, Any]] = []

    def handle(request: Request):
        sent.append(dict(request.params))
        return server(request)

    client = Toy(transport=MockTransport(handle))
    instant(client)
    secrets = {"access_token": "SECRET-1", "Key": "SECRET-2", "tag": "x"}
    query = client.paginate("posts", params=secrets)
    iterator = iter(query.resumable(progress, every=0))
    taken = [next(iterator) for _ in range(3)]
    iterator.save_checkpoint()
    assert "SECRET" not in json.dumps(iterator.checkpoint)
    assert "SECRET" not in progress.read_text()

    # Resuming takes them from the query again.
    sent.clear()
    rest = client.paginate("posts", params=secrets).resumable(progress).collect()
    assert ids(taken + rest) == ["p0", "p1", "p2", "p3", "p4"]
    assert [params.pop("cursor") for params in sent] == ["2", "4"]
    assert all(params == secrets for params in sent)
    # A query that does not have them sends none.
    sent.clear()
    client.paginate("posts", params={"tag": "x"}).resume(iterator.checkpoint).collect()
    assert sent
    assert all(set(params) == {"tag", "cursor"} for params in sent)
