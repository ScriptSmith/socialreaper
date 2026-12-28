"""Stops queries after every item, resumes them, and compares with a run that was never stopped."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import itertools
import json
import re
from collections.abc import Callable
from typing import Any, Unpack

import pytest

from socialreaper import (
    Bluesky,
    Client,
    ClientOptions,
    Facebook,
    GitHub,
    HackerNews,
    Item,
    Kick,
    Mastodon,
    Query,
    Request,
    Response,
    Retry,
    Threads,
    Tumblr,
    Twitch,
    X,
    YouTube,
)
from socialreaper.cli import main
from socialreaper.exceptions import ApiError, ConfigurationError, NotFoundError, SchemaError
from socialreaper.platforms import all_platforms
from socialreaper.platforms import hackernews as hackernews_module
from socialreaper.query import Concat, Fixed, Limited, Lookup, Nested, Node, Page, Paged, TakeWhile
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.tools import CsvWriter, JsonlWriter, write_json, write_jsonl
from socialreaper.util import listify


class Library:
    """Serves posts, newest first, and what hangs off them.

    A cursor is the position of the last post in time, as in most APIs, so it
    points to the same place when posts are added or deleted.
    """

    def __init__(self, posts: int = 7) -> None:
        self.posts = [self.post(n) for n in range(posts, 0, -1)]
        self.requests: list[str] = []
        #: Requests to answer before the quota runs out, if it can.
        self.quota: int | None = None

    @staticmethod
    def post(n: int) -> Item:
        # Two posts in three have an author who is still there, and some authors wrote several.
        author = None if n % 5 == 0 else f"u{n % 4}"
        return {"id": f"p{n}", "at": n, "author": author, "comments": n % 4}

    def __call__(self, request: Request) -> Response:
        path = request.url.removeprefix("https://library.test/")
        self.requests.append(path)
        if self.quota is not None:
            if self.quota == 0:
                return json_response({"message": "quota used up"}, 403)
            self.quota -= 1
        params = request.params
        if path == "posts":
            return self._page(self.posts, params)
        if path == "users":
            # In an order of its own, without those it does not know.
            asked = str(params["ids"]).split(",")
            return json_response(
                {"items": [{"id": name} for name in sorted(asked, reverse=True) if name != "u1"]}
            )
        kind, _, names = path.partition("/")
        wanted = names.split(";")
        posts = [post for post in self.posts if post["id"] in wanted]
        if kind == "comments":
            found = [self.comment(post, n) for post in posts for n in range(post["comments"])]
        elif kind == "replies":
            # Three to the first comment of a post, and one fewer to each after it.
            found = [{"id": f"{names}r{n}", "at": 9 - n} for n in range(3 - int(names[-1]))]
        else:
            # The tags of many posts or comments in one list, sorted across all of them.
            places = [(post["id"], 10 * post["at"]) for post in self.posts]
            for post in self.posts:
                comments = [self.comment(post, n) for n in range(post["comments"])]
                places += [(one["id"], 10 * post["at"] + one["at"]) for one in comments]
            found = [
                {"tag": f"{name}t{n}", "at": 1000 * n + at}
                for n in (2, 1)
                for name, at in places
                if name in wanted
            ]
        return self._page(found, params)

    @staticmethod
    def comment(post: Item, n: int) -> Item:
        return {"id": f"{post['id']}c{n}", "at": 9 - n, "author": f"u{n % 3}"}

    @staticmethod
    def _page(items: list[Item], params: Any) -> Response:
        size = int(params.get("size", 100))
        left = [item for item in items if item["at"] < int(params.get("cursor", 10**6))]
        body: dict[str, Any] = {"items": left[:size]}
        if size < len(left):
            body["next"] = left[size - 1]["at"]
        return json_response(body)


KINDS = ("comments", "tags")


class Things(Query[Item]):
    _client: Reader

    def _key(self, item: Item) -> Any:
        return item.get("id") or item.get("tag")

    def comments(self, *, limit: int | None = None) -> Things:
        client = self._client
        return self._each(
            lambda post: client._list(f"comments/{self._key(post)}", limit),
            Things,
        )

    def replies(self, *, limit: int | None = None) -> Things:
        client = self._client
        return self._each(
            lambda comment: client._list(f"replies/{self._key(comment)}", limit), Things
        )

    def commenters(self, *, limit: int | None = None) -> Things:
        """The authors of each post's comments, in one step that goes through another."""
        return self.comments(limit=limit).authors()

    def answers(self, *, limit: int | None = None) -> Things:
        """The replies to every comment on each post, so many for each comment."""
        client = self._client

        def child(post: Item) -> Node[Item]:
            comments = client._list(f"comments/{post['id']}")
            return Nested(comments, lambda one: client._list(f"replies/{one['id']}", limit))

        return self._each(child, Things)

    def everything(self, *, limit: int | None = None) -> Things:
        """Two lists for each post, one after the other, with a limit on each."""
        client = self._client

        def child(post: Item) -> Node[Item]:
            return Concat([client._list(f"{kind}/{post['id']}", limit) for kind in KINDS])

        return self._each(child, Things)

    def tags(self) -> Things:
        client = self._client
        return self._each(
            lambda posts: client._list("tags/" + ";".join(map(self._key, posts))), Things, batch=3
        )

    def authors(self) -> Things:
        client = self._client

        def fetch(ids: list[str]) -> Node[Item]:
            return Paged(Request.get("users", ids=",".join(ids)), client._page)

        return self._look_up(fetch, Things, size=3, wants=lambda item: item["author"])


class Reader(Client):
    name = "library"
    title = "Library"
    base_url = "https://library.test"

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        following = body.get("next")
        request = response.request.with_params(cursor=following)
        return Page(body["items"], None if following is None else request)

    def _list(self, path: str, limit: int | None = None) -> Node[Item]:
        size = self._page_size(limit, 100)
        return Limited(Paged(Request.get(path, size=size), self._page), limit)

    def posts(self, *, limit: int | None = None) -> Things:
        return Things(self, self._list("posts", limit))

    def comments_on(self, *posts: str, limit: int | None = None) -> Things:
        """The comments on each of some posts, with a limit on each list."""
        return Things(self, Concat([self._list(f"comments/{post}", limit) for post in posts]))


class Sized(Reader):
    """Asks for pages of its own size when it continues."""

    _page_size_param = "size"


def reader(library: Library, page_size: int | None = 2, cls: type[Reader] = Reader) -> Reader:
    client = cls(transport=MockTransport(library), page_size=page_size)
    instant(client)
    return client


def quiet(post: Item) -> bool:
    return post["comments"] != 2


def recent(item: Item) -> bool:
    """Whether a post is one of the five newest, or a comment is on one or is ``p2c0``."""
    return int(item["id"][1]) > 2 or item["id"] == "p2c0"


CHAINS: dict[str, Callable[..., Things]] = {
    "list": lambda client, limit: client.posts(limit=limit),
    "edge": lambda client, limit: client.posts(limit=limit).comments(),
    "edge with a limit": lambda client, limit: client.posts(limit=limit).comments(limit=2),
    "filtered edge": lambda client, limit: client.posts(limit=limit).where(quiet).comments(),
    "lookup": lambda client, limit: client.posts(limit=limit).authors(),
    "batch": lambda client, limit: client.posts(limit=limit).tags(),
    "edge of a lookup": lambda client, limit: client.posts(limit=limit).comments().authors(),
    "batch of an edge": lambda client, limit: client.posts(limit=limit).comments().tags(),
}
#: Chains that end at an item which take_while() turns down.
ENDED: dict[str, Callable[..., Things]] = {
    "part of a list": lambda client, limit: client.posts(limit=limit).take_while(recent),
    "edge of a part": lambda client, limit: client.posts(limit=limit).take_while(recent).comments(),
    "part of an edge": lambda client, limit: (
        client.posts(limit=limit).comments().take_while(recent)
    ),
    "lookup of a part": lambda client, limit: (
        client.posts(limit=limit).take_while(recent).authors()
    ),
    "batch of a part": lambda client, limit: client.posts(limit=limit).take_while(recent).tags(),
}
#: The steps that take several parents to a request, whose items come in another
#: order when other parents share the request.
GROUPED = (
    "lookup",
    "batch",
    "edge of a lookup",
    "batch of an edge",
    "lookup of a part",
    "batch of a part",
)


def names(items: Any) -> list[str]:
    return [item.get("id") or item["tag"] for item in items]


def stopped(query: Query[Item], taken: int) -> tuple[list[str], Any]:
    """The first items of a query, and the checkpoint after them as a file gives it back."""
    iterator = iter(query)
    first = names(itertools.islice(iterator, taken))
    iterator.close()
    return first, json.loads(json.dumps(iterator.checkpoint))


@pytest.mark.parametrize("cls", [Reader, Sized])
@pytest.mark.parametrize("chain", {**CHAINS, **ENDED})
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({}, {}),
        ({"limit": 4}, {"limit": 4}),
        ({"limit": 4}, {"limit": 6}),
        ({"limit": 1}, {"limit": 6}),
        ({"page_size": 2}, {"page_size": 3}),
        ({"page_size": 3}, {"page_size": None}),
        ({"page_size": None, "limit": 4}, {"page_size": 1, "limit": 6}),
    ],
)
def test_two_runs_give_what_one_gives(chain, before, after, cls):
    library = Library()

    def query(page_size: int | None = 2, limit: int | None = None) -> Things:
        return {**CHAINS, **ENDED}[chain](reader(library, page_size, cls), limit)

    want = names(query(**after))
    for taken in range(len(names(query(**before))) + 2):
        first, checkpoint = stopped(query(**before), taken)
        got = first + names(query(**after).resume(checkpoint))
        if chain in GROUPED and before != after:
            assert sorted(got) == sorted(want), taken
        else:
            assert got == want, taken


@pytest.mark.parametrize("size", [1, 2, 5, None])
def test_items_without_an_id_come_once_in_pages_of_another_size(size):
    library = Library()
    library.posts = [{"at": post["at"]} for post in library.posts]

    def posts(page_size: int | None) -> Query[Item]:
        client = reader(library, page_size, Sized)
        return Query(client, client._list("posts"))

    for taken in range(8):
        iterator = iter(posts(3))
        first = list(itertools.islice(iterator, taken))
        assert first + posts(size).resume(iterator.checkpoint).collect() == library.posts, taken


def test_a_circle_is_not_followed_again_in_pages_of_another_size():
    pages: dict[str, Any] = {
        "start": (["p0"], "b"),
        "b": (["p1"], "c"),
        "c": ([], "b"),
    }

    def answer(request: Request) -> Response:
        found, following = pages[request.params.get("cursor", "start")]
        return json_response({"items": [{"id": name} for name in found], "next": following})

    def posts(page_size: int) -> Things:
        client = Sized(transport=MockTransport(answer), page_size=page_size)
        instant(client)
        return client.posts()

    iterator = iter(posts(2))
    assert names(itertools.islice(iterator, 2)) == ["p0", "p1"]
    with pytest.raises(SchemaError, match="never end"):
        next(iterator)
    iterator = iter(posts(5).resume(iterator.checkpoint))
    with pytest.raises(SchemaError, match="never end"):
        next(iterator)


#: Chains whose steps take limits, by name.
LIMITS: dict[str, Callable[..., Query[Item]]] = {
    "edge": lambda client, a=None, b=None: client.posts(limit=a).comments(limit=b),
    "filtered edge": lambda client, a=None, b=None: (
        client.posts(limit=a).where(quiet).comments(limit=b)
    ),
    "edge of an edge": lambda client, a=None, b=None, c=None: (
        client.posts(limit=a).comments(limit=b).replies(limit=c)
    ),
    "total": lambda client, a=None, b=None, total=None: (
        client.posts(limit=a).comments(limit=b).limit(total)
    ),
    "edge of a total": lambda client, b=None, c=None, total=None: (
        client.posts().comments(limit=b).limit(total).replies(limit=c)
    ),
    "edge, changed afterwards": lambda client, a=None, b=None: (
        client.posts(limit=a).comments(limit=b).skip_errors().map(dict)
    ),
    "edge inside an edge": lambda client, a=None, b=None: client.posts(limit=a).answers(limit=b),
    "several lists for each": lambda client, a=None, b=None: client.posts(limit=a).everything(
        limit=b
    ),
    "several lists first": lambda client, a=None: client.comments_on("p7", "p5", "p6", limit=a),
    "lookup": lambda client, a=None, b=None: client.posts(limit=a).comments(limit=b).authors(),
    "lookup in the step": lambda client, a=None, b=None: client.posts(limit=a).commenters(limit=b),
    "batch": lambda client, a=None, b=None: client.posts(limit=a).comments(limit=b).tags(),
    "part of an edge": lambda client, a=None, b=None: (
        client.posts(limit=a).comments(limit=b).take_while(lambda one: one["id"] != "p6c1")
    ),
    "edge of a part": lambda client, b=None, c=None: (
        client.posts().comments(limit=b).take_while(recent).replies(limit=c)
    ),
}
LIMITS_GROUPED = ("lookup", "lookup in the step", "batch")


def limits(chain: str) -> list[tuple[dict[str, int], dict[str, int]]]:
    """Every way for the limits of a chain to stay or go up, from a few to a few more."""
    names = inspect.signature(LIMITS[chain]).parameters.keys() - {"client"}
    steps = {"a": [(2, 2), (2, 5)], "b": [(1, 1), (1, 2), (2, 3)], "c": [(1, 1), (1, 2)]}
    steps["total"] = [(4, 4), (4, 7), (50, 50)]
    pairs = []
    for chosen in itertools.product(*(steps[name] for name in sorted(names))):
        both = dict(zip(sorted(names), chosen, strict=True))
        pairs.append(({k: v[0] for k, v in both.items()}, {k: v[1] for k, v in both.items()}))
    return pairs


@pytest.mark.parametrize("chain", LIMITS)
@pytest.mark.parametrize("page_size", [1, 2, None])
def test_a_raised_limit_gives_what_one_run_gives_or_is_refused(monkeypatch, chain, page_size):
    client = reader(Library(), page_size)
    build = LIMITS[chain]
    accepted = refused = 0
    for before, after in limits(chain):
        want = names(build(client, **after))
        assert want
        for taken in range(len(names(build(client, **before))) + 2):
            first, checkpoint = stopped(build(client, **before), taken)
            later = build(client, **after).resume(checkpoint)
            try:
                got = first + names(later)
            except ConfigurationError:
                refused += 1
                assert before != after
                if chain in LIMITS_GROUPED:
                    # What is missing can come back all the same, for another parent.
                    continue
                # It is refused only where the two runs would not give the same.
                with monkeypatch.context() as patch:
                    patch.setattr(Query, "_refuse_gaps", lambda *_: None)
                    assert first + names(later) != want, (before, after, taken)
                continue
            accepted += before != after
            if chain not in LIMITS_GROUPED:
                assert got == want, (before, after, taken)
            elif before == after or chain == "batch":
                assert sorted(got) == sorted(want), (before, after, taken)
            else:
                assert set(got) == set(want), (before, after, taken)
    assert accepted
    assert refused


@pytest.mark.parametrize("chain", LIMITS)
def test_a_limit_can_always_be_lowered(chain):
    client = reader(Library())
    low, high = {"a": 2, "b": 1, "c": 1, "total": 3}, {"a": 4, "b": 2, "c": 2, "total": 9}
    build = LIMITS[chain]
    taken_by = inspect.signature(build).parameters.keys() - {"client"}
    before = {name: high[name] for name in taken_by}
    after = {name: low[name] for name in taken_by}
    for taken in range(len(names(build(client, **before))) + 2):
        _, checkpoint = stopped(build(client, **before), taken)
        iterator = iter(build(client, **after).resume(checkpoint))
        for _ in iterator:
            pass


def test_a_limit_that_was_lowered_does_not_go_back_up_past_a_gap():
    def query(limit: int) -> Query[Item]:
        return reader(Library()).posts().comments(limit=limit)

    # p7 has three comments, p6 has two and p5 has one.
    first, checkpoint = stopped(query(3), 1)
    assert first == ["p7c0"]
    second, checkpoint = stopped(query(1).resume(checkpoint), 2)
    assert second == ["p6c0", "p5c0"]
    with pytest.raises(ConfigurationError, match=r"comments\(\) was 1 in an earlier run and is 3"):
        query(3).resume(checkpoint).collect()


@pytest.mark.parametrize(
    ("limited", "name"),
    [
        (lambda client, n: client.posts(limit=5).comments(limit=n).authors(), "comments"),
        (lambda client, n: client.posts(limit=5).commenters(limit=n), "commenters"),
        (lambda client, n: client.posts().comments().replies(limit=n), "replies"),
        (lambda client, n: client.comments_on("p7", "p6", "p5", limit=n), "comments_on"),
    ],
)
def test_the_error_names_the_step_whose_limit_went_up(limited, name):
    client = reader(Library())
    _, checkpoint = stopped(limited(client, 1), 99)
    assert limited(client, 1).resume(checkpoint).collect() == []
    message = rf"the limit of {name}\(\) was 1 in an earlier run and is 2 now.* start again without"
    with pytest.raises(ConfigurationError, match=message):
        limited(client, 2).resume(checkpoint).collect()
    # No limit at all is a higher one.
    with pytest.raises(ConfigurationError, match=rf"{name}\(\) was 1 .* and is gone now"):
        limited(client, None).resume(checkpoint).collect()


def drop(*positions: int) -> Callable[[Library], None]:
    def change(library: Library) -> None:
        library.posts = [post for n, post in enumerate(library.posts) if n not in positions]

    return change


def add(library: Library) -> None:
    library.posts = [library.post(9), library.post(8), *library.posts]


def add_and_drop(library: Library) -> None:
    drop(1, 2)(library)
    add(library)


@pytest.mark.parametrize("chain", {**CHAINS, **ENDED})
@pytest.mark.parametrize(
    "change",
    [add, drop(0), drop(1), drop(0, 1), drop(2, 3), drop(4), drop(6), add_and_drop],
    ids=["add", "drop 0", "drop 1", "drop 0 1", "drop 2 3", "drop 4", "drop 6", "add and drop"],
)
@pytest.mark.parametrize("page_size", [2, 3, None])
def test_a_list_that_changes_between_runs_loses_nothing(chain, change, page_size):
    changed = Library()
    change(changed)
    build = {**CHAINS, **ENDED}[chain]
    before = names(build(reader(Library(), page_size), None))
    after = names(build(reader(changed, page_size), None))
    for taken in range(len(before) + 1):
        library = Library()
        query = build(reader(library, page_size), None)
        first, checkpoint = stopped(query, taken)
        change(library)
        rest = names(query.resume(checkpoint))
        assert set(before) & set(after) <= {*first, *rest}, taken
        if chain not in GROUPED:
            assert len({*first, *rest}) == len(first + rest), taken


def test_every_place_waits_for_its_parent_while_new_ones_come_first():
    library = Library(0)
    library.posts = [library.post(3)]
    query = CHAINS["edge"](reader(library), None)
    first, checkpoint = stopped(query, 1)
    got = [first]
    # Each day a new post comes first, and the run stops among its comments.
    for new in (7, 11):
        library.posts.insert(0, library.post(new))
        more, checkpoint = stopped(query.resume(checkpoint), 1)
        got.append(more)
    assert got == [["p3c0"], ["p7c0"], ["p11c0"]]
    assert names(query.resume(checkpoint)) == ["p11c1", "p11c2", "p7c1", "p7c2", "p3c1", "p3c2"]


def test_a_place_whose_parent_is_gone_is_not_used():
    library = Library()
    query = CHAINS["edge"](reader(library), None)
    first, checkpoint = stopped(query, 1)
    assert first == ["p7c0"]
    drop(0)(library)
    # p6 has comments of its own, and none of them is passed over.
    assert names(query.resume(checkpoint)) == names(query)


class Lossy(Reader):
    """Cannot tell how to go on after some of the pages."""

    lost: Callable[[Request], bool]

    def _page(self, response: Response) -> Page[Item]:
        page = super()._page(response)
        if page.next is None or not self.lost(response.request):
            return page
        return Page(page.items, problem=SchemaError("no cursor"))


def lossy(lost: Callable[[Request], bool]) -> Lossy:
    client = Lossy(transport=MockTransport(Library()), page_size=2)
    client.lost = lost
    instant(client)
    return client


def first_posts(request: Request) -> bool:
    return request.url == "posts"


def second_posts(request: Request) -> bool:
    return request.url == "posts" and "cursor" in request.params


def children(request: Request) -> bool:
    return request.url.startswith(("comments/", "tags/"))


@pytest.mark.parametrize(
    ("chain", "lost"),
    [
        ("list", first_posts),
        ("list", second_posts),
        ("edge", second_posts),
        ("edge", children),
        ("filtered edge", children),
        ("lookup", second_posts),
        ("batch", children),
    ],
)
def test_a_page_with_no_way_on_gives_its_items_once_and_fails_in_every_run(chain, lost):
    client = lossy(lost)

    def query(total: int | None = None) -> Query[Item]:
        # A limit counts even when there is none, so that it can change between runs.
        made = CHAINS[chain](client, None)
        return Query(client, Limited(made._node, total))

    def fails(query: Query[Item]) -> list[str]:
        got: list[str] = []
        try:
            for item in query:
                got += names([item])
        except SchemaError:
            return got
        pytest.fail("it ended without the error")

    want = fails(query())
    assert 0 < len(want) < len(names(CHAINS[chain](reader(Library()), None)))
    for taken in range(len(want) + 1):
        first, checkpoint = stopped(query(), taken)
        assert first + fails(query().resume(checkpoint)) == want, taken
        # A limit that is reached first keeps the error away, until a run with a higher one.
        first, checkpoint = stopped(query(taken), taken + 1)
        assert first == want[:taken]
        assert first + fails(query(100).resume(checkpoint)) == want, taken


def test_a_query_goes_on_once_the_way_to_the_next_page_is_back():
    client = lossy(lambda request: True)
    iterator = iter(client.posts())
    assert names([next(iterator), next(iterator)]) == ["p7", "p6"]
    for _ in range(2):
        with pytest.raises(SchemaError):
            next(iterator)
    client.lost = lambda request: False
    assert names(iterator) == ["p5", "p4", "p3", "p2", "p1"]


class Failing(Library):
    """Answers some requests with an error."""

    def __init__(self) -> None:
        super().__init__()
        #: The status to answer a request with, or 0 to answer it as usual.
        self.status: Callable[[Request], int] = lambda request: 0

    def __call__(self, request: Request) -> Response:
        status = self.status(request)
        return (
            json_response({"message": "it broke"}, status) if status else super().__call__(request)
        )


def failing() -> tuple[Reader, Failing]:
    library = Failing()
    client = Reader(
        transport=MockTransport(library), page_size=2, max_wait=0, retry=Retry(attempts=0)
    )
    instant(client)
    return client, library


def until_error(query: Query[Item]) -> tuple[list[str], Any, ApiError]:
    """The items before a query fails, with the checkpoint of the error and the error itself."""
    got: list[str] = []
    try:
        for item in query:
            got += names([item])
    except ApiError as error:
        return got, json.loads(json.dumps(error.checkpoint)), error
    pytest.fail("it ended without the error")


@pytest.mark.parametrize("chain", CHAINS)
@pytest.mark.parametrize("given", [2, 4, 6])
@pytest.mark.parametrize("status", [404, 500, None])
def test_what_came_before_a_page_that_always_fails_is_given_in_full(chain, given, status):
    # A cursor is the position of the last post before the page.
    if status is None:
        client: Reader = lossy(
            lambda request: (
                request.url == "posts" and int(request.params.get("cursor", 8)) == 10 - given
            )
        )
    else:
        client, library = failing()
        library.status = lambda request: (
            status
            if request.url.endswith("/posts") and request.params.get("cursor") == str(8 - given)
            else 0
        )
    shorter = Library()
    shorter.posts = shorter.posts[:given]
    want = names(CHAINS[chain](reader(shorter), None))

    got, checkpoint, error = until_error(CHAINS[chain](client, None))
    assert got == want
    again, _, same = until_error(CHAINS[chain](client, None).resume(checkpoint))
    assert (again, str(same)) == ([], str(error))
    for taken in range(len(want) + 1):
        first, checkpoint = stopped(CHAINS[chain](client, None), taken)
        rest, _, _ = until_error(CHAINS[chain](client, None).resume(checkpoint))
        assert first + rest == want, taken
        # A limit that is reached first keeps the error away.
        assert names(CHAINS[chain](client, None).limit(taken)) == want[:taken]


def test_skip_errors_does_not_pass_over_the_list_that_a_group_comes_from():
    client, library = failing()
    # The third page of posts, and every request for users, which has the one id left by then.
    library.status = lambda request: (
        404 if request.url.endswith("/users") or request.params.get("cursor") == "4" else 0
    )
    got, checkpoint, error = until_error(client.posts().authors().skip_errors())
    assert got == []
    assert error.request is not None
    assert error.request.url == "posts"
    library.status = lambda request: 0
    # The requests that were skipped are not sent again.
    assert names(client.posts().authors().resume(checkpoint)) == ["u3", "u2"]


@pytest.mark.parametrize("chain", ["lookup", "batch"])
@pytest.mark.parametrize("status", [401, 429])
def test_a_group_waits_after_an_error_that_the_next_request_would_get_too(chain, status):
    client, library = failing()
    sent: list[int] = []

    def refuse(request: Request) -> int:
        if request.params.get("cursor") != "4":
            return 0
        sent.append(len(library.requests))
        return status

    library.status = refuse
    got, checkpoint, _ = until_error(CHAINS[chain](client, None))
    assert sent[-1] == len(library.requests)
    query = CHAINS[chain](failing()[0], None)
    assert got + names(query.resume(checkpoint)) == names(query)


@pytest.mark.parametrize("chain", {**CHAINS, **ENDED})
@pytest.mark.parametrize("status", [500, 401])
def test_a_request_that_fails_once_loses_and_repeats_nothing(chain, status):
    client, library = failing()
    query = {**CHAINS, **ENDED}[chain](client, None)
    want = names(query)
    for taken in range(len(want)):
        first, checkpoint = stopped(query, taken)
        library.requests.clear()
        names(query.resume(checkpoint))
        for position in range(len(library.requests)):
            numbers = itertools.count()
            library.status = lambda _, at=position, numbers=numbers: (
                status if next(numbers) == at else 0
            )
            got, place, _ = until_error(query.resume(checkpoint))
            library.status = lambda _: 0
            got = [*first, *got, *names(query.resume(place))]
            if chain in GROUPED:
                assert sorted(got) == sorted(want), (taken, position)
            else:
                assert got == want, (taken, position)


def rare(library: Library) -> None:
    library.posts = [
        {**library.post(n), "author": "u1", "comments": 1 if n == 3 else 0}
        for n in range(30, 0, -1)
    ]


#: Queries that need far more requests than they give items.
RARE: dict[str, Callable[[Reader], Query[Item]]] = {
    "empty edge": lambda client: client.posts().comments(),
    "filter": lambda client: client.posts().where(lambda post: post["id"] == "p3"),
    "filter after an edge": lambda client: client.posts().comments().where(lambda _: False),
    "edge of a filter": lambda client: client.posts().where(lambda post: False).comments(),
    "lookup of ids that are gone": lambda client: client.posts().authors(),
    "lookup after an empty edge": lambda client: client.posts().comments().authors(),
    "mapped, with a limit": lambda client: client.posts().comments().map(dict).limit(5),
}


@pytest.mark.parametrize("name", RARE)
def test_runs_that_give_no_items_get_further_each_time(tmp_path, name):
    library = Library()
    rare(library)
    want = names(RARE[name](reader(library)))
    needed = len(library.requests)

    library.requests.clear()
    progress = tmp_path / "progress.json"
    got: list[str] = []
    for _ in range(needed):
        library.quota = 4
        try:
            for item in RARE[name](reader(library)).resumable(progress):
                got += names([item])
            break
        except ApiError:
            continue
    else:
        pytest.fail("it never finished")
    assert got == want
    # A run asks again for the page of posts it stopped in, and for the request that failed.
    assert len(library.requests) <= needed * 2 + 2


@pytest.mark.parametrize("output", ["found.jsonl", "found.csv"])
def test_the_command_gets_further_without_items_too(tmp_path, output):
    library = Library()
    rare(library)

    class Shared(Reader):
        def __init__(self, **options: Unpack[ClientOptions]) -> None:
            super().__init__(transport=MockTransport(library), **options)
            instant(self)

    words = f"library -o {tmp_path / output} --checkpoint {tmp_path / 'state'} posts comments"
    codes: list[int] = []
    while not codes or codes[-1]:
        assert len(codes) < 20, "it never finished"
        library.quota = 7
        err = io.StringIO()
        platforms: dict[str, type[Client]] = {"library": Shared}
        codes.append(main(words.split(), platforms=platforms, stdout=io.StringIO(), stderr=err))
    assert len(codes) > 3
    assert (tmp_path / output).read_text().count("p3c0") == 1


def test_a_daily_quota_and_a_daily_post_do_not_keep_a_query_from_finishing(tmp_path):
    library = Library(0)
    library.posts = [{**library.post(n), "comments": 9} for n in range(12, 0, -1)]
    progress = tmp_path / "progress.json"
    got: list[str] = []
    for day in range(1, 60):
        library.quota = 9
        query = reader(library).posts().comments().resumable(progress)
        try:
            for comment in query:
                got += names([comment])
            break
        except ApiError:
            library.posts.insert(0, {**library.post(12 + day), "comments": 9})
    else:
        pytest.fail("it never finished")
    assert len(got) == len(set(got))
    assert {f"p{n}c{m}" for n in range(1, 13) for m in range(9)} <= set(got)


def test_the_checkpoint_is_saved_while_no_items_come(tmp_path):
    library = Library()
    rare(library)
    progress = tmp_path / "progress.json"
    seen: list[Any] = []

    def handle(request: Request) -> Response:
        if progress.exists():
            seen.append(json.loads(progress.read_text())["checkpoint"])
        return library(request)

    client = Reader(transport=MockTransport(handle), page_size=2)
    instant(client)
    assert names(client.posts().comments().resumable(progress, every=0)) == ["p3c0"]
    assert len({json.dumps(checkpoint) for checkpoint in seen}) > 20


def test_items_without_an_id_are_counted():
    def handle(request: Request) -> Response:
        start = int(request.params.get("cursor", 0))
        items = [{"text": n % 2} for n in range(start, start + 4)]
        return json_response({"items": items, **({"next": 4} if start == 0 else {})})

    client = Reader(transport=MockTransport(handle))
    instant(client)
    for taken in range(9):
        iterator = iter(client.posts())
        first = list(itertools.islice(iterator, taken))
        rest = client.posts().resume(iterator.checkpoint).collect()
        assert first + rest == [{"text": n % 2} for n in range(8)]


def test_items_are_told_apart_by_the_key_of_their_query_under_take_while_too():
    client = reader(Library())
    iterator = iter(Things(client, TakeWhile(client._list("tags/p7;p6"), bool)))
    assert next(iterator)["tag"] == "p7t2"
    assert iterator.checkpoint["inner"]["given"] == ["p7t2"]


def test_a_key_that_fails_does_not_stop_a_list():
    class Broken(Query[Item]):
        def _key(self, item: Item) -> Any:
            return item["missing"]["id"]

    bare = [{"text": "a"}, {"text": "b"}]
    client = Reader(transport=MockTransport(lambda _: json_response({"items": bare})))
    instant(client)
    query = Broken(client, client._list("posts"))
    assert query.collect() == bare
    iterator = iter(query)
    next(iterator)
    assert query.resume(iterator.checkpoint).collect() == bare[1:]


def test_a_list_of_ids_continues_at_the_same_id():
    client = reader(Library())
    iterator = iter(Query(client, Fixed(["a", "b", "c", "d"])))
    assert [next(iterator), next(iterator)] == ["a", "b"]
    saved = iterator.checkpoint
    assert Query(client, Fixed(["b", "c", "d"])).resume(saved).collect() == ["c", "d"]
    assert Query(client, Fixed(["new", "a", "b", "c", "d"])).resume(saved).collect() == ["c", "d"]
    # Without that id it goes by the position.
    assert Query(client, Fixed(["a", "b", "d"])).resume(saved).collect() == ["d"]


# -- the lookup step --------------------------------------------------------


def looked_up(ids: list[Any], **options: Any) -> tuple[Query[Item], list[list[Any]]]:
    """A lookup of ``ids``, two to a request, that knows every id but ``"gone"``."""
    asked: list[list[Any]] = []

    def fetch(part: list[Any]) -> Node[Item]:
        asked.append(part)
        return Fixed([{"id": id} for id in reversed(part) if id != "gone"])

    return Query(reader(Library()), Lookup(Fixed(ids), fetch, 2, **options)), asked


def test_a_lookup_asks_for_an_id_once_in_a_request():
    query, asked = looked_up(["a", "a", None, "b", "gone", "c", "a"])
    assert names(query) == ["a", "b", "c", "a"]
    assert asked == [["a"], ["b"], ["gone", "c"], ["a"]]


def test_a_lookup_resumes_with_the_ids_that_are_left():
    query, asked = looked_up(["gone", "a", "b", "c"])
    iterator = iter(query)
    assert next(iterator) == {"id": "a"}
    assert iterator.checkpoint == {
        "parent": {"index": 2, "next": "b"},
        "left": ["gone"],
    }
    asked.clear()
    assert names(query.resume(iterator.checkpoint)) == ["c", "b"]
    assert asked == [["gone"], ["b", "c"]]


def test_a_name_that_brings_nothing_back_counts_once_however_a_lookup_is_resumed():
    query, _ = looked_up(["gone", "a", "b", "c"], named=True, skip=(NotFoundError,))
    whole = iter(query)
    places = [None, *(whole.checkpoint for _ in whole)]
    assert (whole.skipped, len(places)) == (1, 4)
    for given, place in enumerate(places):
        rest = iter(query.resume(place))
        assert len(list(rest)) == 3 - given
        # The first item is of the request that did not find it, and comes before the news.
        assert rest.skipped == (1 if given < 2 else 0)
    strict = iter(query.raise_errors())
    assert next(strict) == {"id": "a"}
    with pytest.raises(NotFoundError, match="nothing found for gone") as caught:
        next(strict)
    assert names(query.resume(caught.value.checkpoint)) == ["c", "b"]


def test_a_lookup_can_compare_names_without_regard_to_case():
    def fetch(part: list[str]) -> Node[Item]:
        return Fixed([{"name": name.lower()} for name in part])

    client = reader(Library())
    node = Lookup(Fixed(["Ada", "Bob"]), fetch, 2, has=lambda item: item["name"], same=str.casefold)
    iterator = iter(Query(client, node))
    assert next(iterator) == {"name": "ada"}
    assert Query(client, node).resume(iterator.checkpoint).collect() == [{"name": "bob"}]


def test_errors_in_a_lookup_are_skipped_only_when_asked():
    library = Library()

    def handle(request: Request) -> Response:
        if request.url.endswith("/users") and "u0" in str(request.params["ids"]):
            return json_response({"message": "no such user"}, 404)
        return library(request)

    client = Reader(transport=MockTransport(handle), page_size=2)
    instant(client)
    query = client.posts().authors()
    with pytest.raises(NotFoundError):
        query.collect()
    assert names(query.skip_errors()) == ["u3", "u2"]
    with pytest.raises(NotFoundError):
        query.skip_errors().raise_errors().collect()


def test_with_parent_is_refused_on_a_lookup():
    with pytest.raises(ConfigurationError, match="many parents in one request"):
        reader(Library()).posts().authors().with_parent()


# -- steps that platforms define themselves ----------------------------------


def paged(items: list[Any], request: Request, size: str, cursor: str) -> tuple[list[Any], str]:
    """The items that a position cursor points to, and the cursor after them."""
    start = int(request.params.get(cursor, 0))
    end = start + int(request.params.get(size, 100))
    return items[start:end], str(end) if end < len(items) else ""


def hackernews(request: Request) -> Response:
    path = request.url.split("/v0/")[-1]
    if path.startswith("item/"):
        # Item 1 has kids 11 and 12, item 11 has 111 and 112, and so on for three levels.
        number = path.removeprefix("item/").removesuffix(".json")
        kids = [int(number + end) for end in "12"] if len(number) < 4 else []
        return json_response(None if number == "112" else {"id": int(number), "kids": kids})
    hits = [{"objectID": str(n), "created_at_i": 100 + n // 3} for n in range(20, 0, -1)]
    for name, moment in re.findall(r"created_at_i(<=|<)(\d+)", request.params["numericFilters"]):
        latest = int(moment) - (name == "<")
        hits = [hit for hit in hits if hit["created_at_i"] <= latest]
    reach = hits[: hackernews_module.HITS]
    size, page = int(request.params["hitsPerPage"]), int(request.params.get("page", 0))
    pages = -(-len(reach) // size)
    return json_response(
        {
            "hits": reach[page * size : (page + 1) * size],
            "page": page,
            "nbHits": len(hits),
            "nbPages": pages,
            "hitsPerPage": size,
        }
    )


def tumblr(request: Request) -> Response:
    before = int(request.params.get("before", 1000))
    posts = [{"id_string": str(n), "timestamp": 10 * n} for n in range(12, 0, -1)]
    left = [post for post in posts if post["timestamp"] < before]
    # Each page also has a post that belongs further on, as Tumblr's do.
    page = [*left[4:5], *left[:3]]
    return json_response({"meta": {"status": 200}, "response": page})


def x(request: Request) -> Response:
    # Two posts fewer than were asked for on every page.
    start = int(request.params.get("pagination_token", 0))
    end = start + int(request.params["max_results"]) - 2
    meta = {"next_token": str(end)} if end < 60 else {}
    return json_response({"data": [{"id": str(n)} for n in range(start, end)], "meta": meta})


def facebook(request: Request) -> Response:
    if not request.url.endswith("/comments"):
        return json_response({"id": "1_1"})
    start = int(request.params.get("after", 0))
    if start >= 6:
        message = "The After Cursor specified exceeds the max limit supported by this endpoint"
        return json_response({"error": {"code": 100, "message": f"(#100) {message}"}}, 400)
    comments = [{"id": f"c{n}"} for n in range(start, start + 2)]
    after = {"cursors": {"after": str(start + 2)}, "next": f"{request.url}?after={start + 2}"}
    return json_response({"data": comments, "paging": after})


def github(request: Request) -> Response:
    path = request.url.removeprefix("https://api.github.com/")
    if path.startswith("users/"):
        return json_response([{"full_name": f"a/{name}"} for name in ("one", "empty", "two")])
    if path == "repos/a/empty/commits":
        return json_response({"message": "Git Repository is empty."}, 409)
    commits = [{"sha": f"{path.split('/')[2]}{n}"} for n in range(5)]
    return json_response(commits[: int(request.params["per_page"])])


def youtube(request: Request) -> Response:
    def replies(thread: str) -> list[Item]:
        return [{"id": f"{thread}.r{n}"} for n in range(int(thread[1:]))]

    if request.url.endswith("/commentThreads"):
        threads = [
            {
                "id": thread,
                "snippet": {"totalReplyCount": int(thread[1:])},
                "replies": {"comments": replies(thread)[:5]},
            }
            for thread in ("t3", "t0", "t7", "t5")
        ]
        items, following = paged(threads, request, "maxResults", "pageToken")
    else:
        items, following = paged(
            replies(request.params["parentId"]), request, "maxResults", "pageToken"
        )
    return json_response({"items": items, **({"nextPageToken": following} if following else {})})


def graphql(request: Request) -> Response:
    numbers = [{"id": str(n)} for n in range(9)]
    start = int(request.json["variables"]["cursor"] or 0)
    info = {"hasNextPage": start + 2 < len(numbers), "endCursor": str(start + 2)}
    issues = {"nodes": numbers[start : start + 2], "pageInfo": info}
    return json_response({"data": {"issues": issues}})


#: A client, and a query of it that takes a limit, for each kind of step.
OWN: dict[str, tuple[Callable[..., Response], Callable[[Any, int | None], Query[Item]]]] = {
    "comments on Hacker News": (
        hackernews,
        lambda transport, limit: HackerNews(transport=transport).item(1).comments(limit=limit),
    ),
    "a search by date on Hacker News": (
        hackernews,
        lambda transport, limit: HackerNews(transport=transport, page_size=4).search(
            sort="date", until="2030-01-01", limit=limit
        ),
    ),
    "a tag on Tumblr": (
        tumblr,
        lambda transport, limit: Tumblr("the-api-key", transport=transport).tagged(
            "x", limit=limit
        ),
    ),
    "a search on X": (
        x,
        lambda transport, limit: X("the-token", transport=transport).search("q", limit=limit or 60),
    ),
    "comments on Facebook": (
        facebook,
        lambda transport, limit: (
            Facebook("the-token", transport=transport, page_size=2)
            .post("1_1")
            .comments(limit=limit)
        ),
    ),
    "commits on GitHub": (
        github,
        lambda transport, limit: (
            GitHub("the-token", transport=transport).user("a").repos().commits(limit=limit)
        ),
    ),
    "a GraphQL connection": (
        graphql,
        lambda transport, limit: GitHub("the-token", transport=transport).graphql(
            "query($cursor: String) { issues(first: 2, after: $cursor) { ... } }",
            path="issues",
            limit=limit,
        ),
    ),
    "replies on YouTube": (
        youtube,
        lambda transport, limit: (
            YouTube("the-api-key", transport=transport, page_size=2)
            .video("v")
            .comments()
            .replies(limit=limit)
        ),
    ),
}


def cursors(size: str, cursor: str, answer: Callable[..., Any]) -> Callable[[Request], Response]:
    """An API with 30 items, which ``answer`` puts into the form of a platform with the cursor."""

    def page(request: Request) -> Response:
        items, following = paged([{"id": str(n)} for n in range(30)], request, size, cursor)
        made = answer(items, following, request)
        return made if isinstance(made, Response) else json_response(made)

    return page


def linked(items: list[Item], after: str, request: Request) -> Response:
    size = request.params["limit"]
    link = f'<https://toot.example/api/v1/any?limit={size}&max_id={after}>; rel="next"'
    return json_response(items, headers={"link": link} if after else {})


def graph(items: list[Item], after: str, request: Request) -> Item:
    paging = {"cursors": {"after": after}, "next": "https://graph.facebook.com/next"}
    return {"data": items, **({"paging": paging} if after else {})}


#: The platforms whose cursors point to an item, with what each calls the size of a page.
PLACED: dict[str, tuple[str, Callable[..., Response], Callable[[Any, int | None], Any]]] = {
    "bluesky": (
        "limit",
        cursors("limit", "cursor", lambda items, after, _: {"follows": items, "cursor": after}),
        lambda transport, limit: (
            Bluesky(transport=transport).profile("did:plc:a").following(limit=limit)
        ),
    ),
    "facebook": (
        "limit",
        cursors("limit", "after", graph),
        lambda transport, limit: Facebook("t", transport=transport).page("p").posts(limit=limit),
    ),
    "kick": (
        "limit",
        cursors(
            "limit",
            "cursor",
            lambda items, after, _: {"data": items, "pagination": {"next_cursor": after}},
        ),
        lambda transport, limit: Kick(access_token="t", transport=transport).categories(
            limit=limit
        ),
    ),
    "mastodon": (
        "limit",
        cursors("limit", "max_id", linked),
        lambda transport, limit: (
            Mastodon("https://toot.example", transport=transport)
            .account(id="1")
            .statuses(limit=limit)
        ),
    ),
    "threads": (
        "limit",
        cursors("limit", "after", graph),
        lambda transport, limit: Threads("t", transport=transport).me().posts(limit=limit),
    ),
    "twitch": (
        "first",
        cursors(
            "first",
            "after",
            lambda items, after, _: {"data": items, "pagination": {"cursor": after}},
        ),
        lambda transport, limit: Twitch("i", access_token="t", transport=transport).top_games(
            limit=limit
        ),
    ),
    "youtube": (
        "maxResults",
        cursors(
            "maxResults",
            "pageToken",
            lambda items, after, _: {
                "items": items,
                **({"nextPageToken": after} if after else {}),
            },
        ),
        lambda transport, limit: YouTube("k", transport=transport).playlist("p").items(limit=limit),
    ),
}


@pytest.mark.parametrize("name", PLACED)
def test_a_raised_limit_asks_for_pages_of_its_own_size(name):
    size, answer, build = PLACED[name]

    def query(limit: int | None) -> Query[Item]:
        made = build(MockTransport(answer), limit)
        instant(made._client)
        return made

    def sizes(query: Query[Item]) -> list[str]:
        return [request.params[size] for request in query._client._transport.requests]

    fresh = query(28)
    want = own_names(fresh)
    largest = sizes(fresh)[0]
    assert int(largest) > 5
    # A run that its limit stopped has used up its page.
    first, checkpoint = stopped(query(5), 6)
    later = query(28)
    assert first + own_names(later.resume(checkpoint)) == want
    assert set(sizes(later)) == {largest}
    # One that stopped within a page asks for that page again as it was.
    first, checkpoint = stopped(query(5), 3)
    later = query(28)
    assert first + own_names(later.resume(checkpoint)) == want
    assert sizes(later)[0] == "5"
    assert set(sizes(later)[1:]) == {largest}


def test_platforms_that_count_by_page_keep_the_size_of_the_first_run():
    named = {name: cls._page_size_param for name, cls in all_platforms().items()}
    # X works out the size of each page by itself, and it is not known what a cursor of
    # Pinterest's or Tumblr's points to. The others have numbered pages.
    others = dict.fromkeys(["github", "hackernews", "pinterest", "stackexchange", "tumblr", "x"])
    assert named == {**{name: PLACED[name][0] for name in PLACED}, **others}

    def answer(request: Request) -> Response:
        size, page = int(request.params["per_page"]), int(request.params.get("page", 1))
        items = [{"id": str(n)} for n in range(30)][size * (page - 1) : size * page]
        url = f"https://api.github.com/user/1/repos?per_page={size}&page={page + 1}"
        return json_response(items, headers={"link": f'<{url}>; rel="next"'} if items else {})

    def repos(limit: int | None) -> Query[Item]:
        client = GitHub("the-token", transport=MockTransport(answer))
        return client.user("a").repos(limit=limit)

    first, checkpoint = stopped(repos(5), 6)
    assert first + names(repos(None).resume(checkpoint)) == [str(n) for n in range(30)]


def own_names(items: Any) -> list[str]:
    keys = ("sha", "objectID", "id_string", "id")
    return [str(next(item[key] for key in keys if key in item)) for item in items]


@pytest.mark.parametrize("name", OWN)
@pytest.mark.parametrize("limit", [None, 4])
@pytest.mark.parametrize("total", [None, 6])
def test_the_steps_of_platforms_resume_from_every_item(monkeypatch, name, limit, total):
    monkeypatch.setattr(hackernews_module, "HITS", 8)
    answer, build = OWN[name]

    def query(total: int | None = total) -> Query[Item]:
        made = build(MockTransport(answer), limit)
        instant(made._client)
        return made if total is None else made.limit(total)

    want = own_names(query())
    assert len(want) == len(set(want)) >= 4
    for taken in range(len(want) + 2):
        iterator = iter(query())
        first = own_names(itertools.islice(iterator, taken))
        checkpoint = json.loads(json.dumps(iterator.checkpoint))
        assert first + own_names(query().resume(checkpoint)) == want, taken
        if total is not None:
            higher = query(total + 3)
            assert first + own_names(higher.resume(checkpoint)) == own_names(higher), taken


@pytest.mark.parametrize("taken", [50, 99, 100, 101, 120])
def test_a_team_that_loses_a_member_loses_no_other(taken):
    members = [str(n) for n in range(150)]

    def answer(request: Request) -> Response:
        if request.url.endswith("/teams"):
            users = [{"user_id": member} for member in members]
            return json_response({"data": [{"id": "9", "users": users}]})
        asked = request.params["id"]
        ids = [asked] if isinstance(asked, str) else asked
        return json_response({"data": [{"id": id} for id in ids]})

    client = Twitch(access_token="the-token", client_id="the-id", transport=MockTransport(answer))
    instant(client)
    query = client.team("x").users()
    first, checkpoint = stopped(query, taken)
    del members[0]
    rest = names(query.resume(checkpoint))
    assert first + rest == [str(n) for n in range(150)]

    # A team that now fits in one request continues from a checkpoint of one that did not.
    del members[90:]
    assert set(names(query.resume(checkpoint))) <= set(rest)


def test_posts_on_bluesky_resume_when_a_handle_no_longer_resolves():
    gone: set[str] = set()

    def answer(request: Request) -> Response:
        if request.url.endswith("resolveHandle"):
            handle = request.params["handle"]
            if handle in gone:
                return json_response({"error": "InvalidRequest", "message": "Unable"}, 400)
            return json_response({"did": f"did:plc:{handle}"})
        uris = request.params["uris"]
        return json_response({"posts": [{"uri": uri} for uri in listify(uris)]})

    client = Bluesky(transport=MockTransport(answer))
    urls = [f"https://bsky.app/profile/h{n}.x/post/r" for n in range(30)]
    query = client.posts(urls)
    want = [post["uri"] for post in query]
    assert len(want) == 30
    iterator = iter(query)
    first = [next(iterator)["uri"] for _ in range(10)]
    # Another client, since one keeps the handles it has resolved.
    gone.add("h3.x")
    client = Bluesky(transport=MockTransport(answer))
    rest = [post["uri"] for post in client.posts(urls).resume(iterator.checkpoint)]
    assert first + rest == want


def failing_from(library: Library, request: int) -> None:
    library.requests.clear()
    library.quota = request - 1


def test_a_list_that_failed_is_collected_again(tmp_path):
    library = Library()
    query = reader(library).posts().resumable(tmp_path / "state", every=0)
    failing_from(library, 3)
    with pytest.raises(ApiError):
        query.collect()
    failing_from(library, 3)
    with pytest.raises(ApiError):
        asyncio.run(query.acollect())
    library.quota = None
    assert names(query.collect()) == names(library.posts)
    assert query.collect() == []


def test_no_step_follows_a_checkpoint(tmp_path):
    posts = reader(Library()).posts()
    _, checkpoint = stopped(posts, 2)
    for query in (posts.resumable(tmp_path / "state"), posts.resume(checkpoint)):
        with pytest.raises(ConfigurationError, match="go after the last step"):
            query.comments()


def test_a_run_without_an_output_keeps_what_the_file_says_of_the_earlier_one(tmp_path):
    library = Library()
    query = reader(library).posts().resumable(tmp_path / "state")
    output, elsewhere = tmp_path / "posts.jsonl", tmp_path / "mistyped.jsonl"
    failing_from(library, 3)
    with pytest.raises(ApiError):
        write_jsonl(query, output)
    failing_from(library, 1)
    with pytest.raises(ApiError):
        write_jsonl(query, elsewhere)
    library.quota = None
    write_jsonl(query, output)
    assert names(map(json.loads, output.read_text().splitlines())) == names(library.posts)
    assert not elsewhere.exists()


@pytest.mark.parametrize("writer", [JsonlWriter, CsvWriter])
def test_an_iterator_goes_back_to_the_item_that_was_not_written(tmp_path, writer):
    library = Library()
    iterator = iter(reader(library).posts().resumable(tmp_path / "state"))
    path = tmp_path / "output"
    for fails in (True, False):
        with contextlib.suppress(RuntimeError), writer(path, iterator=iterator) as out:
            for post in iterator:
                out.write(post)
                if fails and post["id"] == "p5":
                    raise RuntimeError
    text = path.read_text()
    assert [text.count(f"{post['id']}") for post in library.posts] == [1] * len(library.posts)


def test_an_interrupt_between_the_iterator_and_its_writer_loses_nothing(tmp_path, monkeypatch):
    library = Library()
    query = reader(library).posts().resumable(tmp_path / "state")
    mark, marks = JsonlWriter._mark, itertools.count()

    def interrupted(self: JsonlWriter) -> None:
        if next(marks) == 3:
            raise KeyboardInterrupt
        mark(self)

    monkeypatch.setattr(JsonlWriter, "_mark", interrupted)
    with pytest.raises(KeyboardInterrupt):
        write_jsonl(query, tmp_path / "posts.jsonl")
    write_jsonl(query, tmp_path / "posts.jsonl")
    written = (tmp_path / "posts.jsonl").read_text().splitlines()
    assert names(map(json.loads, written)) == names(library.posts)


@pytest.mark.parametrize("command", [False, True])
def test_a_run_killed_before_it_made_its_output_is_not_finished(tmp_path, monkeypatch, command):
    library = Library()
    state, output = tmp_path / "state", tmp_path / "posts.json"

    def go() -> None:
        if not command:
            write_json(reader(library).posts().resumable(state, every=0), output)
            return
        monkeypatch.setattr(Reader, "from_env", lambda **options: reader(library))
        argv = ["reader", "posts", "-o", str(output.with_suffix(".csv"))]
        found = main(
            [*argv, "--checkpoint", str(state)],
            platforms={"reader": Reader},
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )
        assert found in (0, 1, 3, 4)

    failing_from(library, 3)
    with contextlib.suppress(ApiError):
        go()
    library.quota = None
    # The last save of a run that was killed then says that it was still going on.
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir() if "posts" in path.name}
    go()
    saved = json.loads(state.read_text())
    saved["ended"] = saved["finished"] = None
    saved["written"]["output"]["size"] = len(next(iter(before.values())))
    state.write_text(json.dumps(saved))
    for name, content in before.items():
        (tmp_path / name).write_bytes(content)
    go()
    made = next(tmp_path.glob("posts.*")).read_text()
    assert all(post["id"] in made for post in library.posts)
