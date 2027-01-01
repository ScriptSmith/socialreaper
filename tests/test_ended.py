"""Why a query stopped and which parents it skipped, on the iterator and in the checkpoint file."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import itertools
import json
from collections.abc import Callable, Collection
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from socialreaper import Client, Item, Query, Request, Response
from socialreaper.exceptions import ApiError, ConfigurationError, NotFoundError, ServerError
from socialreaper.query import (
    DONE,
    FIRST_SKIPPED,
    Custom,
    Ending,
    Fixed,
    Limited,
    Nested,
    Page,
    Paged,
    Skipped,
    advance,
    run_sync,
)
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.tools import CsvWriter, write_csv, write_json, write_jsonl

from .test_resuming import CHAINS, ENDED, Library, Reader, reader
from .toy import OnePost, Toy, ToyServer, toy


@pytest.fixture
def iterate(mode: str) -> Callable[..., Any]:
    """Take items from a query and give its iterator, synchronously or asynchronously.

    An error of the API that ends the query is left alone.
    """

    async def through(iterator: Any, taken: int | None) -> None:
        for _ in range(10**6) if taken is None else range(taken):
            await anext(iterator)

    def iterate(query: Any, taken: int | None = None) -> Any:
        """Query or iterator in, iterator out. ``taken`` is how many items, all by default."""
        if mode == "sync":
            iterator = iter(query)
            with contextlib.suppress(ApiError):
                for _ in itertools.islice(iterator, taken):
                    pass
            return iterator
        iterator = aiter(query)
        with contextlib.suppress(ApiError, StopAsyncIteration):
            asyncio.run(through(iterator, taken))
        return iterator

    return iterate


def saved(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


class Capped(Toy):
    """Gives five posts, or the first four with ``?capped=1``, and says that there are more."""

    def _page(self, response: Response) -> Page[Item]:
        page = super()._page(response)
        if (
            response.request.params.get("capped")
            and page.next
            and page.next.params["cursor"] == "4"
        ):
            return Page(page.items, page.next, capped="a list ends at 4 posts, and there are 5")
        return page


def capped(**params: Any) -> tuple[Query[Item], ToyServer]:
    server = ToyServer()
    client = Capped(transport=MockTransport(server))
    instant(client)
    return client.paginate("posts", params={"capped": 1, **params}), server


def slow(cursors: Collection[str | None]) -> tuple[Query[Item], ToyServer]:
    """Five posts, two to a page, where the pages at some cursors say that the list lacks items."""
    client, server, _ = toy()

    def parse(response: Response) -> Page[Item]:
        page = client._page(response)
        cursor = response.request.params.get("cursor")
        late = (None if cursor is None else str(cursor)) in cursors
        return replace(page, partial="a list ran out of time" if late else "")

    return Query(client, Paged(Request.get("posts"), parse)), server


# -- why it stopped --


def test_a_query_that_gave_everything_is_complete(iterate):
    client, _, _ = toy()
    query = client.posts()
    iterator = iter(query)
    assert iterator.ended is None
    next(iterator)
    assert iterator.ended is None
    assert iterate(query).ended == "complete"
    # What take_while() ends has nothing more to give either.
    assert iterate(query.take_while(lambda post: post["id"] < "p2")).ended == "complete"
    empty, _, _ = toy(ToyServer(posts=0))
    assert iterate(empty.posts()).ended == "complete"


@pytest.mark.parametrize(
    ("limit", "ended"),
    # Two posts to a page. The answer with the fifth says that it is the last.
    [(0, "limit"), (1, "limit"), (2, "limit"), (4, "limit"), (5, "complete"), (6, "complete")],
)
def test_a_limit_that_may_have_left_something_out_is_named(iterate, limit, ended):
    client, server, _ = toy()
    for query in (client.posts(limit=limit), client.posts().limit(limit)):
        server.paths.clear()
        assert iterate(query).ended == ended
        assert len(server.paths) == (min(limit, 5) + 1) // 2


def test_a_limit_counts_in_any_step(iterate):
    client, _, _ = toy()
    assert iterate(client.posts(limit=2).comments()).ended == "limit"
    # Every post has three comments.
    assert iterate(client.posts().comments(limit=2)).ended == "limit"
    assert iterate(client.posts().comments(limit=3)).ended == "complete"
    part = client.posts().comments(limit=2).take_while(lambda comment: comment["post"] < "p2")
    assert iterate(part).ended == "limit"
    assert iterate(client.posts().comments().limit(15)).ended == "complete"


def test_the_platforms_cap_is_named_and_logged(iterate, caplog):
    query, server = capped()
    assert iterate(query).ended == "cap"
    assert caplog.messages == [
        "toy: a list ends at 4 posts, and there are 5 [GET posts?capped=1&cursor=2]"
    ]
    # The page after the cap is not asked for.
    assert len(server.paths) == 2


@pytest.mark.parametrize(("limit", "ended"), [(3, "limit"), (4, "cap"), (5, "cap")])
def test_a_cap_goes_before_a_limit_that_reached_it(iterate, caplog, limit, ended):
    query, _ = capped()
    assert iterate(query.limit(limit)).ended == ended
    assert len(caplog.messages) == (ended == "cap")


def test_a_capped_page_without_items_counts(iterate, caplog):
    client, _, _ = toy(ToyServer(posts=0))
    query = Query(client, Paged(Request.get("posts"), lambda _: Page([], capped="no more")))
    assert iterate(query).ended == "cap"
    assert caplog.messages == ["toy: no more [GET posts]"]


def test_a_list_that_ends_at_an_error_names_its_request(iterate, caplog):
    client, server, _ = toy()
    server.broken = {"p1", "p3"}

    def comments(post: Item) -> Ending[Item]:
        request = Request.get(f"posts/{post['id']}/comments", who="good-token")
        return Ending(Paged(request, client._page), lambda error: error.status == 404, "no more")

    assert iterate(client.posts()._each(comments, Query)).ended == "cap"
    assert caplog.messages == [
        f"toy: no more: no such post [GET posts/{post}/comments?who=REDACTED]"
        for post in ("p1", "p3")
    ]


def test_a_list_that_may_lack_items_goes_on_and_says_so_once(iterate, caplog):
    query, server = slow({None, "2", "4"})
    assert [post["id"] for post in query] == ["p0", "p1", "p2", "p3", "p4"]
    caplog.clear()
    server.paths.clear()
    assert iterate(query).ended == "cap"
    assert len(server.paths) == 3
    assert caplog.messages == ["toy: a list ran out of time [GET posts]"]
    # Each list says it, also when two take turns on one client.
    caplog.clear()
    one, other = iter(query), iter(query)
    assert len(list(zip(one, other, strict=True))) == 5
    assert len(caplog.messages) == 2
    empty = Query(query._client, Paged(Request.get("posts"), lambda _: Page([], partial="slow")))
    assert iterate(empty).ended == "cap"


@pytest.mark.parametrize(
    ("limit", "ended"), [(1, "limit"), (2, "limit"), (3, "cap"), (4, "cap"), (5, "cap")]
)
def test_a_limit_before_the_page_that_lacks_items_is_only_a_limit(iterate, caplog, limit, ended):
    query, _ = slow({"2"})
    assert iterate(query.limit(limit)).ended == ended
    assert len(caplog.messages) == (ended == "cap")


@pytest.mark.parametrize("again", [True, False])
def test_a_run_that_goes_on_knows_that_an_earlier_page_lacked_items(
    iterate, tmp_path, caplog, again
):
    file = tmp_path / "run.checkpoint"
    for finished in range(5):
        file.unlink(missing_ok=True)
        # The loop does not ask past the last item that it takes.
        iterate(slow({"2"})[0].resumable(file), finished + 1).close()
        # The page has the third and the fourth post.
        known = finished > 2
        assert (saved(file)["capped"] if finished else False) == known
        caplog.clear()
        query, _ = slow({"2"} if again else set())
        iterator = iterate(query.resumable(file))
        assert iterator.ended == saved(file)["ended"] == ("cap" if known or again else "complete")
        assert len(caplog.messages) == (again and finished < 4)


def test_a_list_can_lack_items_and_end_at_a_cap(iterate, caplog):
    client, _, _ = toy()
    page = Page([{"id": 1}], partial="it ran out of time", capped="it has 9 more")
    assert iterate(Query(client, Paged(Request.get("posts"), lambda _: page))).ended == "cap"
    assert caplog.messages == [
        "toy: it ran out of time [GET posts]",
        "toy: it has 9 more [GET posts]",
    ]


def test_a_problem_goes_before_a_cap(iterate):
    client, _, _ = toy()
    page = Page([{"id": 1}], problem=ServerError("broken"), capped="no more")
    assert iterate(Query(client, Paged(Request.get("posts"), lambda _: page))).ended == "error"


def test_a_cap_in_one_of_many_lists_is_remembered(iterate, tmp_path, caplog):
    def each(client: Client) -> Query[Item]:
        def child(name: str) -> Any:
            options = {"capped": 1} if name == "a" else {}
            return Paged(Request.get("posts", **options), client._page)

        return Query(client, Limited(Nested(Fixed(["a", "b"]), child, key=str), None))

    file = tmp_path / "run.checkpoint"
    for taken in range(10):
        file.unlink(missing_ok=True)
        client = Capped(transport=MockTransport(ToyServer()))
        instant(client)
        iterate(each(client).resumable(file, every=0), taken).close()
        iterator = iterate(each(client).resumable(file, every=0))
        assert (iterator.ended, iterator.checkpoint) == ("cap", DONE), taken
        assert (saved(file)["ended"], saved(file)["capped"]) == ("cap", True)


def test_an_error_is_named_until_the_run_goes_on(iterate):
    client, server, _ = toy(retry=lambda error, attempt: None)
    iterator = iterate(client.posts(), 2)
    server.failures = [500]
    assert iterate(iterator).ended == "error"
    assert iterate(iterator, 1).ended is None
    iterator.close()
    assert iterator.ended == "stopped"
    # An error keeps its name when the iterator is closed after it.
    server.failures = [500]
    iterator = iterate(client.posts())
    iterator.close()
    assert iterator.ended == "error"


def test_an_error_of_the_callers_own_is_one_too():
    client, _, _ = toy()
    iterator = iter(client.posts().map(lambda post: post["nothing"]))
    with pytest.raises(KeyError):
        next(iterator)
    assert iterator.ended == "error"


def test_a_closed_iterator_was_stopped(iterate):
    client, _, _ = toy()
    iterator = iterate(client.posts(), 1)
    iterator.close()
    assert iterator.ended == "stopped"
    # It can still go on, as before.
    assert iterate(iterator).ended == "complete"
    iterator.close()
    assert iterator.ended == "complete"
    unused = iter(client.posts())
    unused.close()
    assert unused.ended == "stopped"


def test_ctrl_c_stops_a_run(tmp_path):
    client, _, _ = toy()
    file = tmp_path / "run.checkpoint"
    iterator = iter(client.posts().resumable(file))
    next(iterator)
    next(iterator)

    def interrupted(request: Request) -> Response:
        raise KeyboardInterrupt

    client._sync_transport()._handler = interrupted  # ty: ignore[unresolved-attribute]
    with pytest.raises(KeyboardInterrupt):
        next(iterator)
    assert iterator.ended == saved(file)["ended"] == "stopped"


def test_a_cancelled_task_stops_a_run(tmp_path):
    client, server, _ = toy()
    file = tmp_path / "run.checkpoint"

    async def run() -> Any:
        iterator = aiter(client.posts().resumable(file))
        await anext(iterator)
        await anext(iterator)

        async def forever(seconds: float) -> None:
            await asyncio.Event().wait()

        client._asleep = forever  # ty: ignore[invalid-assignment]
        server.failures = [500]
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await anext(iterator)
        return iterator

    assert asyncio.run(run()).ended == saved(file)["ended"] == "stopped"


def test_first_and_one_stop_and_change_nothing(tmp_path, first):
    client, _, _ = toy()
    file = tmp_path / "run.checkpoint"
    assert first(client.posts().resumable(file)) == {"id": "p0", "title": "Post 0"}
    # No item was asked past, so there is nothing to save.
    assert not file.exists()
    assert client.posts(limit=1).resumable(file).one()["id"] == "p0"
    assert not file.exists()


# -- the file --


def test_the_file_says_why_the_last_run_stopped(iterate, tmp_path):
    client, server, _ = toy(retry=lambda error, attempt: None)
    file = tmp_path / "run.checkpoint"
    query = client.posts().resumable(file, every=0)
    iterator = iterate(query, 3)
    # A file that is written on the way does not know yet.
    assert saved(file)["ended"] is None
    del iterator
    gc.collect()
    assert saved(file)["ended"] == "stopped"
    server.failures = [500]
    iterate(query)
    assert saved(file)["ended"] == "error"
    assert iterate(query).ended == saved(file)["ended"] == "complete"
    before = file.read_text()
    # A finished query says the same again, and leaves its file alone.
    assert iterate(query).ended == "complete"
    assert file.read_text() == before
    file.unlink()
    assert iterate(client.posts(limit=2).resumable(file)).ended == saved(file)["ended"] == "limit"
    assert iterate(client.posts(limit=2).resumable(file)).ended == "limit"
    assert iterate(client.posts(limit=9).resumable(file)).ended == saved(file)["ended"]
    assert saved(file)["ended"] == "complete"


def test_an_old_iterator_that_says_it_stopped_does_not_hold_up_a_new_one(tmp_path):
    client, _, _ = toy()
    file = tmp_path / "run.checkpoint"
    old = iter(client.posts().resumable(file, every=0))
    next(old)
    next(old)
    new = iter(client.posts().resumable(file))
    assert [next(new)["id"] for _ in range(3)] == ["p1", "p2", "p3"]
    # Only the latest iterator keeps the file.
    before = file.read_text()
    old.close()
    old.save_checkpoint()
    assert file.read_text() == before
    new.close()
    assert saved(file)["ended"] == "stopped"
    assert [post["id"] for post in client.posts().resumable(file)] == ["p3", "p4"]
    # One that has written another place since does.
    old = iter(client.posts().resumable(tmp_path / "other", every=0))
    next(old)
    next(old)
    client.posts().resumable(tmp_path / "other").collect()
    old.close()
    assert saved(tmp_path / "other")["ended"] == "complete"


def test_a_file_without_the_new_fields_still_loads(iterate, tmp_path):
    client, _, _ = toy()
    file = tmp_path / "run.checkpoint"
    query = client.posts().resumable(file, every=0)
    iterate(query, 3).close()
    data = saved(file)
    for name in ("ended", "capped", "skipped", "first_skipped"):
        del data[name]
    file.write_text(json.dumps(data))
    iterator = iterate(query, 1)
    assert (iterator.skipped, iterator.first_skipped) == (0, ())
    assert iterate(iterator).ended == "complete"


@pytest.mark.parametrize("write", [write_csv, write_json, write_jsonl])
def test_the_writers_save_why_a_run_stopped(tmp_path, write):
    client, server, _ = toy()
    server.broken = {"p1"}
    file, output = tmp_path / "run.checkpoint", tmp_path / "out"
    query = client.posts().comments().skip_errors().resumable(file)
    write(query.where(lambda comment: comment["post"] != "p9"), output)
    kept = {name: saved(file)[name] for name in ("ended", "skipped")}
    assert kept == {"ended": "complete", "skipped": 1}
    # Writing the finished query again leaves what the file says.
    write(query, output)
    assert {name: saved(file)[name] for name in ("ended", "skipped")} == kept


def test_a_csv_writer_that_closes_early_stops_the_run(tmp_path):
    client, _, _ = toy()
    file = tmp_path / "run.checkpoint"
    iterator = iter(client.posts().resumable(file, every=0))
    with CsvWriter(tmp_path / "a.csv", iterator=iterator) as out:
        out.write(next(iterator))
        out.write(next(iterator))
        next(iterator)
    assert iterator.ended == saved(file)["ended"] == "stopped"
    # The same iterator can go on into another file.
    assert len(list(iterator)) == 2
    assert iterator.ended == "complete"


# -- skipped parents --


def missing(post: str) -> str:
    return f"toy: no such post (HTTP 404) [GET posts/{post}/comments]"


def test_skipped_parents_are_named_with_their_errors(iterate, caplog):
    client, server, _ = toy()
    server.broken = {"p1", "p3"}
    iterator = iterate(client.posts().comments().skip_errors())
    assert iterator.ended == "complete"
    assert iterator.skipped == 2
    assert iterator.first_skipped == (
        Skipped("comments", "p1", missing("p1")),
        Skipped("comments", "p3", missing("p3")),
    )
    assert caplog.messages == [f"skipping after error: {missing(post)}" for post in ("p1", "p3")]
    # Another run of the same query counts for itself.
    assert iterate(client.posts().comments().skip_errors(), 1).skipped == 0


def test_a_start_that_is_missing_has_no_id(iterate):
    class Blog(OnePost, Toy):
        pass

    client = Blog(transport=MockTransport(ToyServer()))
    instant(client)
    iterator = iterate(client.post("gone").comments().skip_errors())
    error = "toy: no such route (HTTP 404) [GET posts/gone]"
    assert iterator.first_skipped == (Skipped("post", None, error),)
    assert iterator.ended == "complete"


def test_a_query_built_by_hand_has_no_name_for_its_step(iterate):
    client, server, _ = toy()
    server.broken = {"p0"}
    posts = Paged(Request.get("posts"), client._page)
    node = Nested(
        posts,
        lambda post: Paged(Request.get(f"posts/{post['id']}/comments"), client._page),
        skip=(NotFoundError,),
    )
    assert iterate(Query(client, node)).first_skipped == (Skipped(None, "p0", missing("p0")),)


class Broken(Library):
    """A library that fails for one post, and for the second page of the comments on another.

    Once its quota is used up it fails in a way that is never skipped.
    """

    def __init__(self, gone: str = "p6") -> None:
        super().__init__()
        self.gone = gone

    def __call__(self, request: Request) -> Response:
        path = request.url.removeprefix("https://library.test/")
        params = request.params
        if self.quota == 0:
            return json_response({"message": "no more"}, 401)
        names = str(params.get("ids", path)).replace(",", ";").partition("/")[2].split(";")
        second = path == "comments/p3" and "cursor" in params
        if second or self.gone in names or (path == "users" and "u3" in str(params["ids"])):
            self.requests.append(path)
            self.quota = self.quota and self.quota - 1
            return json_response({"message": f"no {path}"}, 404)
        return super().__call__(request)


@pytest.mark.parametrize("chain", {**CHAINS, **ENDED})
@pytest.mark.parametrize("gone", ["p6", "p5"])
@pytest.mark.parametrize("limit", [None, 4])
@pytest.mark.parametrize("way", ["closed", "saved", "quota"])
def test_a_run_in_parts_names_the_same_parents_once(iterate, tmp_path, chain, gone, limit, way):
    library = Broken(gone)
    file = tmp_path / "run.checkpoint"

    def query() -> Query[Item]:
        chained = {**CHAINS, **ENDED}[chain](reader(library), limit)
        return chained.skip_errors().resumable(file, every=0)

    whole = iterate(query())
    want = (whole.ended, whole.skipped, whole.first_skipped)
    total = len(library.requests)
    for stop in range(total + 1):
        file.unlink()
        library.quota = stop if way == "quota" else None
        iterator = iterate(query(), None if way == "quota" else stop)
        if way == "saved":
            iterator.save_checkpoint()
        iterator.close()
        library.quota = None
        rest = iterate(query())
        assert (rest.ended, rest.skipped, rest.first_skipped) == want, stop
        again = iterate(query())
        assert (again.ended, again.skipped, again.first_skipped) == want, stop
        assert saved(file)["skipped"] == rest.skipped
        first = [Skipped(**one) for one in saved(file)["first_skipped"]]
        assert tuple(first) == rest.first_skipped


@pytest.mark.parametrize("stop", range(12))
def test_a_retry_in_the_same_iterator_names_them_once(iterate, stop):
    library = Broken()
    query = CHAINS["batch of an edge"](reader(library), None).skip_errors()
    want = iterate(query).first_skipped
    assert [one.parent for one in want if one.step == "comments"] == ["p6", "p3"]
    library.quota = stop
    iterator = iterate(query)
    library.quota = None
    assert iterate(iterator).first_skipped == want


def test_each_parent_of_a_failed_batch_counts(iterate):
    library = Broken()
    iterator = iterate(CHAINS["batch"](reader(library), None).skip_errors())
    assert [(one.step, one.parent) for one in iterator.first_skipped] == [
        ("tags", "p7"),
        ("tags", "p6"),
        ("tags", "p5"),
    ]
    iterator = iterate(CHAINS["lookup"](reader(library), None).skip_errors())
    assert {one.step for one in iterator.first_skipped} == {"authors"}
    assert "u3" in [one.parent for one in iterator.first_skipped]


def test_many_skipped_parents_are_counted_and_the_first_named(iterate, tmp_path):
    client, server, _ = toy(ToyServer(posts=FIRST_SKIPPED + 30, page_size=50))
    server.broken = {post["id"] for post in server.posts}
    file = tmp_path / "run.checkpoint"
    query = client.posts().comments().skip_errors().resumable(file)
    iterator = iterate(query)
    assert iterator.skipped == FIRST_SKIPPED + 30
    assert [one.parent for one in iterator.first_skipped] == [f"p{n}" for n in range(FIRST_SKIPPED)]
    assert (saved(file)["skipped"], len(saved(file)["first_skipped"])) == (130, 100)


def test_a_run_that_starts_from_a_checkpoint_counts_from_zero(iterate, tmp_path):
    client, server, _ = toy()
    server.broken = {"p0", "p2"}
    query = client.posts().comments().skip_errors()
    iterator = iterate(query, 3)
    assert iterator.skipped == 1
    assert iterate(query.resume(iterator.checkpoint)).skipped == 1
    file = tmp_path / "run.checkpoint"
    iterate(query.resumable(file))
    assert saved(file)["skipped"] == 2


def test_notes_pass_through_flows_driven_by_hand(iterate):
    client, server, _ = toy()
    server.broken = {"p0"}
    node = client.posts().comments().skip_errors()._node
    emit = run_sync(advance(node.flow(client, None)), client)
    assert emit is not None
    assert emit.value["id"] == "p1c0"

    # A generator of the caller's own that runs another flow inside.
    def run() -> Any:
        flow = node.flow(client, None)
        while (emit := (yield from advance(flow))) is not None:
            yield emit.value

    query = Query(client, Custom(run))
    whole = iterate(query)
    assert [one.parent for one in whole.first_skipped] == ["p0"]
    stopped = iterate(query, 2)
    assert stopped.skipped == 1
    # It runs from the start again, and what was noted then is not new.
    assert iterate(query.resume(stopped.checkpoint)).skipped == 0
    # An error comes before an item that would have brought the note along.
    server.broken = {"p1"}
    client.retry = lambda error, attempt: None
    failing = iterate(query, 3)
    server.failures = [404, 500]
    assert (iterate(failing).ended, failing.skipped) == ("error", 0)
    assert iterate(failing).skipped == 1


def test_the_wrong_checkpoint_is_an_error():
    client, _, _ = toy()
    iterator = iter(client.posts().comments().resume({"index": 1}))
    with pytest.raises(ConfigurationError):
        next(iterator)
    assert iterator.ended == "error"


def test_a_limit_on_one_of_several_lists_counts(iterate):
    client = Reader(transport=MockTransport(Library()))
    instant(client)
    assert iterate(client.comments_on("p3", "p7", limit=1)).ended == "limit"
    assert iterate(client.comments_on("p3", "p7", limit=3)).ended == "complete"
