"""Queries: pagination, limits, nesting, checkpoints and resuming."""

from __future__ import annotations

import asyncio
import gc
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
    Retry,
    ServerError,
    StackExchange,
)
from socialreaper.auth import ClientCredentialsAuth
from socialreaper.query import (
    DONE,
    Concat,
    Custom,
    Fixed,
    Item,
    Limited,
    Mapped,
    Nested,
    Node,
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
        "custom with limit": Query(client, Custom(custom, limit=3)),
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
    query = client.posts()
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


def test_with_parent_reaches_through_a_total_limit(collect):
    client, _, _ = toy(ToyServer(posts=2, comments=2))
    comments = collect(client.posts().comments().limit(3).with_parent("post"))
    assert [c["post"] for c in comments] == ["p0", "p0", "p1"]


def test_with_parent_refuses_batched_steps():
    client, _, _ = toy()
    batched = client.posts()._each(lambda posts: Concat([]), Query, batch=10)
    with pytest.raises(ConfigurationError, match="many parents"):
        batched.with_parent()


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


def test_progress_never_gets_ahead_of_the_loop(tmp_path):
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


def test_progress_is_saved_from_time_to_time(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    iterator = iter(client.posts().comments().resumable(progress, every=3600))
    next(iterator)
    next(iterator)
    assert not progress.exists()
    iterator.save_progress()
    assert json.loads(progress.read_text())["items"] == 2


def test_a_progress_file_belongs_to_one_query(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    iterator = iter(client.posts().comments().limit(10).resumable(progress, every=0))
    next(iterator)
    next(iterator)
    iterator.save_progress()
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
            lambda post: Paged(
                Request.get(f"posts/{post['id']}/comments", order=order), client._page, limit
            ),
            Query,
        )


class Searchable(Toy):
    def search(self, text: str, *, limit: int | None = None, **params: Any) -> Searches:
        request = Request.get("posts", q=text, per_page=self._page_size(limit, 3), **params)
        return Searches(self, Paged(request, self._page, limit))


def searchable(**options: Any) -> Searchable:
    client = Searchable(transport=MockTransport(ToyServer(posts=5, comments=2)), **options)
    instant(client)
    return client


def test_limits_and_page_sizes_can_change_between_runs(tmp_path):
    progress = tmp_path / "progress.json"
    iterator = iter(searchable().search("cats", limit=2).comments().resumable(progress, every=0))
    assert ids([next(iterator), next(iterator), next(iterator)]) == ["p0c0", "p0c1", "p1c0"]
    iterator.save_progress()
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


def test_a_progress_file_refuses_a_query_whose_edge_has_other_arguments(tmp_path):
    progress = tmp_path / "progress.json"
    iterator = iter(searchable().search("cats").comments(order="new").resumable(progress))
    next(iterator)
    iterator.save_progress()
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


FINGERPRINT_SCRIPT = """
import datetime
from tests.test_query import searchable
from socialreaper.query import _fingerprint
query = searchable().search("cats", tags={"b", "a", "c"}, since=datetime.date(2026, 1, 2))
print(_fingerprint(query.comments(order="top")))
"""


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
        prints.add(result.stdout.strip())
    # A change here would make progress files from earlier releases look like other queries.
    assert prints == {"d87ea53e6b628a3c"}


def test_adding_or_removing_a_limit_after_resumable_makes_another_query(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=5, comments=3))
    iterator = iter(client.posts().comments().resumable(progress).limit(12))
    for _ in range(4):
        next(iterator)
    iterator.save_progress()
    with pytest.raises(ConfigurationError, match="different query"):
        client.posts().comments().resumable(progress).collect()
    rest = client.posts().comments().resumable(progress).limit(5).collect()
    assert ids(rest) == ["p1c1"]


def test_a_progress_file_from_another_version_is_refused(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy()
    query = client.posts().resumable(progress)
    progress.write_text(json.dumps({"query": "abc", "items": 1, "checkpoint": None}))
    with pytest.raises(ConfigurationError, match="delete it"):
        query.collect()
    progress.write_text("[]")
    with pytest.raises(ConfigurationError, match="delete it"):
        query.collect()


def nothing():
    return
    yield


def wrong_states(client: Toy) -> list[tuple[Node[Any], Any]]:
    paged = client.posts()._node
    paged_state = {"request": Request.get("posts").to_dict(), "index": 1}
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


def test_progress_is_saved_when_the_loop_stops_between_saves(tmp_path):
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
        iterator.save_progress()
        with pytest.raises(ConfigurationError, match="different query"):
            client.posts(limit=after).resumable(progress).collect()
    # The number itself can change.
    rest = client.posts(limit=12).resumable(tmp_path / "10-None.json").collect()
    assert ids(rest) == [f"p{n}" for n in range(7, 12)]


def test_a_query_built_without_steps_is_told_apart_by_whether_it_has_a_limit():
    client, _, _ = toy()

    def paged(limit: int | None) -> Query[Any]:
        return Query(client, Paged(Request.get("posts"), client._page, limit))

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

    # Several parents: the last one reached gets more, and so do the ones to come.
    assert run(client.posts(limit=2).comments(limit=1), "many") == ["p0c0", "p1c0"]
    assert run(client.posts(limit=3).comments(limit=2), "many") == ["p1c1", "p2c0", "p2c1"]
    server.paths.clear()
    assert run(client.posts(limit=3).comments(limit=2), "many") == []
    assert not any("comments" in path for path in server.paths)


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
                else Paged(Request.get(f"posts/{post['id']}/comments"), client._page, limit)
            ),
            Query,
        )


def test_an_empty_step_accepts_any_checkpoint(tmp_path):
    client, server, _ = toy(ToyServer(posts=2, comments=3, page_size=2))
    paged_state = {"request": Request.get("posts").to_dict(), "index": 1}
    assert Query(client, Fixed([])).resume(paged_state).collect() == []

    progress = tmp_path / "progress.json"
    iterator = iter(Quiet(client, client.posts()._node).comments().resumable(progress))
    assert ids([next(iterator), next(iterator)]) == ["p0c0", "p0c1"]
    iterator.save_progress()
    # Before the next run a post with nothing to ask for takes the saved place.
    server.posts.insert(0, {"id": "new", "quiet": True})
    rest = ids(Quiet(client, client.posts()._node).comments().resumable(progress).collect())
    assert rest[-3:] == ["p1c0", "p1c1", "p1c2"]


def test_an_iterator_dropped_late_leaves_newer_progress_alone(tmp_path):
    progress = tmp_path / "progress.json"
    client, _, _ = toy(ToyServer(posts=10, page_size=5))
    query = client.posts().resumable(progress, every=3600)
    old = iter(query)
    assert ids([next(old) for _ in range(4)]) == ["p0", "p1", "p2", "p3"]
    # The same query runs to its end while the first iterator is still about.
    assert len(query.collect()) == 10
    del old
    gc.collect()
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
    iterator.save_progress()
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
