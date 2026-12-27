"""``skip_errors()``: which errors it covers, and that every platform answers it alike."""

from __future__ import annotations

import contextlib
import inspect
import itertools
import json
import re
from collections.abc import Callable
from typing import Any, NamedTuple

import pytest

from socialreaper import (
    AuthenticationError,
    Bluesky,
    Facebook,
    ForbiddenError,
    GitHub,
    HackerNews,
    Kick,
    Mastodon,
    NotFoundError,
    Pinterest,
    Query,
    Request,
    Response,
    Retry,
    ServerError,
    StackExchange,
    Threads,
    Tumblr,
    Twitch,
    X,
    YouTube,
)
from socialreaper.platforms import all_platforms
from socialreaper.query import Concat, Fixed, Page, Paged, _fingerprint
from socialreaper.testing import MockTransport, instant, json_response

from .toy import OnePost, Posts, Toy, ToyServer


class Blog(OnePost, Toy):
    """The toy API, with a method that gets one post."""


def blog(server: ToyServer | None = None, **options: Any) -> tuple[Blog, ToyServer]:
    server = server or ToyServer()
    client = Blog(transport=MockTransport(server), **options)
    instant(client)
    return client, server


def ids(items: Any) -> list[str]:
    return [item["id"] for item in items]


def test_a_missing_start_gives_nothing(collect, caplog):
    client, server = blog()
    gone = client.post("gone")
    with pytest.raises(NotFoundError):
        collect(gone.comments())
    server.paths.clear()
    for query in (
        gone.skip_errors(),
        gone.comments().skip_errors(),
        gone.skip_errors().comments(),
        gone.comments().limit(3).skip_errors(),
        gone.limit(1).skip_errors().comments(),
        gone.where(bool).skip_errors().comments(),
    ):
        caplog.clear()
        assert collect(query) == []
        assert caplog.messages == [
            "skipping after error: toy: no such route (HTTP 404) [GET posts/gone]"
        ]
    assert server.paths == ["/posts/gone"] * 6


def test_it_works_the_same_before_a_step_as_after_it(collect):
    client, server = blog(ToyServer(posts=4, comments=2))
    server.broken = {"p1", "p3"}
    posts = client.posts()
    for query in (
        posts.comments().skip_errors(),
        posts.skip_errors().comments(),
        posts.skip_errors().where(lambda post: post["id"] != "p0").limit(9).comments(),
        posts.skip_errors(ForbiddenError).comments().skip_errors(NotFoundError),
        posts.skip_errors(NotFoundError).comments().skip_errors(ForbiddenError),
    ):
        assert ids(collect(query))[-2:] == ["p2c0", "p2c1"]
    # What it was given counts, before a step as after it.
    seen: list[str] = []

    def note(error: Any) -> bool:
        seen.append(error.request.url)
        return True

    assert len(collect(posts.skip_errors(note).comments())) == 4
    assert seen == ["posts/p1/comments", "posts/p3/comments"]
    with pytest.raises(NotFoundError):
        collect(posts.skip_errors(ServerError).comments())


def test_steps_that_look_up_several_ids_are_covered_from_before_too(collect):
    client, _ = blog(ToyServer(posts=4))

    def fetch(ids: list[str]) -> Any:
        path = "posts/gone" if "p1" in ids else f"posts/{ids[0]}"
        return Paged(Request.get(path), lambda response: Page([response.json()]))

    looked_up = client.posts().skip_errors()._look_up(fetch, Posts, size=2)
    assert ids(collect(looked_up)) == ["p2"]
    batched = (
        client.posts()
        .skip_errors()
        ._each(lambda posts: fetch([post["id"] for post in posts]), Posts, batch=2)
    )
    assert ids(collect(batched)) == ["p2"]


def test_a_known_id_still_saves_the_lookup(collect):
    client, server = blog()
    post = Posts(client, client.post("p1")._node, known=Fixed([{"id": "p1"}]))
    for query in (post.comments(), post.skip_errors().comments(), post.raise_errors().comments()):
        server.paths.clear()
        assert len(collect(query)) == 3
        assert "/posts/p1" not in server.paths


def test_raise_errors_takes_it_back(collect):
    client, server = blog(ToyServer(posts=3, comments=1))
    server.broken = {"p1"}
    posts = client.posts()
    for query in (
        posts.comments().skip_errors().raise_errors(),
        posts.skip_errors().comments().raise_errors(),
        posts.skip_errors().raise_errors().comments(),
        client.post("gone").skip_errors().raise_errors(),
        client.post("gone").skip_errors().raise_errors().comments(),
    ):
        with pytest.raises(NotFoundError):
            collect(query)
    # What an edge skips by itself is not something that a call before it changes.
    lenient = posts.raise_errors()._each(
        lambda post: Paged(Request.get(f"posts/{post['id']}/comments"), client._page),
        Query,
        skip=(NotFoundError,),
    )
    assert ids(collect(lenient)) == ["p0c0", "p2c0"]


@pytest.mark.parametrize(
    "query",
    [
        lambda client: client.posts(),
        lambda client: client.posts().comments(),
        lambda client: client.paginate("posts").where(bool),
    ],
)
def test_a_list_that_the_query_starts_from_still_raises(collect, query):
    client, server = blog(retry=Retry(attempts=0))
    server.failures = [404]
    with pytest.raises(NotFoundError):
        collect(query(client).skip_errors())
    # Part way through, too: the posts of the pages after it would be missing.
    server.failures = []

    def handle(request: Request) -> Response:
        if request.url.endswith("/posts") and "cursor" in request.params:
            return json_response({"error": {"message": "gone"}}, 404)
        answer = server(request)
        assert isinstance(answer, Response)
        return answer

    client._transport._handler = handle
    with pytest.raises(NotFoundError):
        collect(query(client).skip_errors())


def test_errors_that_are_never_skipped_stop_a_lookup_too(collect):
    client = Blog("wrong-token", transport=MockTransport(ToyServer()))
    instant(client)
    with pytest.raises(AuthenticationError):
        collect(client.post("p0").skip_errors(lambda error: True))


def test_it_does_not_make_another_query():
    client, _ = blog()
    by_hand = Query(client, client.post("p0")._node)
    for query in (client.post("p0"), client.post("p0").comments(), by_hand):
        assert _fingerprint(query.skip_errors()) == _fingerprint(query)
    assert _fingerprint(client.post("p0").skip_errors().comments()) == _fingerprint(
        client.post("p0").comments()
    )


# -- resuming ----------------------------------------------------------------


def several(client: Blog, *posts: str) -> Posts:
    """One lookup for each of several posts, as a platform might make them."""
    return Posts(client, Concat([client.post(post)._node for post in posts]))


@pytest.mark.parametrize(
    "build",
    [
        lambda client: several(client, "p0", "gone", "p1", "lost", "p2").skip_errors(),
        lambda client: several(client, "gone", "p0", "p1", "lost").comments().skip_errors(),
        lambda client: several(client, "p0", "gone", "p2").skip_errors().comments().limit(5),
        lambda client: client.posts().skip_errors().comments(),
        lambda client: client.post("gone").skip_errors().comments(),
    ],
)
def test_two_runs_give_what_one_gives(build):
    client, server = blog(ToyServer(posts=4, comments=3, page_size=2))
    server.broken = {"p1"}
    query = build(client)
    everything = ids(query)
    for taken in range(len(everything) + 2):
        iterator = iter(query)
        first = ids(itertools.islice(iterator, taken))
        checkpoint = json.loads(json.dumps(iterator.checkpoint))
        assert first + ids(query.resume(checkpoint)) == everything, taken
    # A run that stopped at the first error leaves a place to go on from.
    strict = iter(query.raise_errors())
    first = []
    with contextlib.suppress(NotFoundError):
        for item in strict:
            first += ids([item])
    assert first != everything or not everything
    assert first + ids(query.resume(strict.checkpoint)) == everything


def test_a_query_that_skipped_its_start_is_finished(tmp_path):
    client, server = blog()
    progress = tmp_path / "progress.json"
    query = client.post("gone").comments().resumable(progress)
    with pytest.raises(NotFoundError):
        query.collect()
    # The file of a run that stopped at the error is one that skip_errors() goes on from.
    assert query.skip_errors().collect() == []
    assert json.loads(progress.read_text())["checkpoint"] == {"done": True}
    server.paths.clear()
    assert query.collect() == []
    assert server.paths == []


# -- every platform ------------------------------------------------------------


class Missing(NamedTuple):
    """How to ask one platform for an account that it does not have."""

    client: Callable[..., Any]
    #: The ways to name the account.
    starts: list[Callable[[Any], Query[Any]]]
    #: A step from the account.
    step: Callable[[Any], Query[Any]]
    #: What the API answers about the account. Anything else gets a plain 404.
    answer: Response = json_response({"message": "Not Found"}, 404)
    #: The end of the address that the account is looked up at, if that has an answer of its own.
    path: str = ""


def bluesky_answer() -> Response:
    return json_response({"error": "InvalidRequest", "message": "Profile not found"}, 400)


def facebook_answer() -> Response:
    message = "Object with ID 'gone' does not exist, cannot be loaded due to missing permissions"
    return json_response({"error": {"message": message, "code": 100, "error_subcode": 33}}, 400)


#: Each platform with accounts, and for Pinterest, which has only the token's own, its boards.
MISSING = {
    "bluesky": Missing(
        Bluesky,
        [lambda client: client.profile("gone.example")],
        lambda profile: profile.posts(),
        bluesky_answer(),
    ),
    "facebook": Missing(
        lambda **options: Facebook("the-token", **options),
        [lambda client: client.page("gone")],
        lambda page: page.posts(),
        facebook_answer(),
    ),
    "github": Missing(
        GitHub,
        [lambda client: client.user("gone"), lambda client: client.org("gone")],
        lambda user: user.repos(),
    ),
    "hackernews": Missing(
        HackerNews,
        [lambda client: client.user("gone")],
        lambda user: user.submissions(),
        json_response(None),
        "user/gone.json",
    ),
    "kick": Missing(
        lambda **options: Kick(access_token="the-token", **options),
        [lambda client: client.channel("gone"), lambda client: client.channel(id=1)],
        lambda channel: channel.livestreams(),
        json_response({"data": [], "message": "OK"}),
        "channels",
    ),
    "mastodon": Missing(
        lambda **options: Mastodon("https://mastodon.example", **options),
        [lambda client: client.account("gone"), lambda client: client.account(id="1")],
        lambda account: account.statuses(),
    ),
    "pinterest": Missing(
        lambda **options: Pinterest("the-token", **options),
        [lambda client: client.board("1")],
        lambda board: board.pins(),
        json_response({"code": 40, "message": "Board not found."}, 404),
    ),
    "stackexchange": Missing(
        StackExchange,
        [lambda client: client.user(1)],
        lambda user: user.questions(limit=1),
        json_response({"items": [], "has_more": False}),
        "users/1",
    ),
    "threads": Missing(
        lambda **options: Threads("the-token", **options),
        [lambda client: client.profile("gone")],
        lambda profile: profile.posts(),
        json_response({}),
        "profile_lookup",
    ),
    "tumblr": Missing(
        lambda **options: Tumblr("the-api-key", **options),
        [lambda client: client.blog("gone")],
        lambda blog: blog.posts(),
    ),
    "twitch": Missing(
        lambda **options: Twitch(access_token="the-token", client_id="the-id", **options),
        [lambda client: client.user("gone"), lambda client: client.user(id="1")],
        lambda user: user.videos(),
        json_response({"data": []}),
        "users",
    ),
    "x": Missing(
        lambda **options: X("the-token", **options),
        [lambda client: client.user("gone"), lambda client: client.user(id=1)],
        lambda user: user.posts(limit=5),
        json_response({"errors": [{"title": "Not Found Error", "detail": "Could not find user"}]}),
        "users/by/username/gone",
    ),
    "youtube": Missing(
        lambda **options: YouTube("the-api-key", **options),
        [
            lambda client: client.channel("@gone"),
            lambda client: client.channel("UC0123456789012345678901"),
        ],
        lambda channel: channel.videos(),
        json_response({"items": []}),
        "channels",
    ),
}


def test_every_platform_is_asked_for_a_missing_account():
    assert MISSING.keys() == all_platforms().keys()


@pytest.mark.parametrize("name", MISSING)
def test_a_missing_account_gives_nothing_on_every_platform(name, collect, caplog):
    make, starts, step, answer, path = MISSING[name]

    def handle(request: Request) -> Response:
        # A step of its own is not found either way.
        return answer if request.url.endswith(path) else MISSING["github"].answer

    for start in starts:
        client = make(transport=MockTransport(handle))
        instant(client)
        account = start(client)
        for query in (account, step(account)):
            with pytest.raises(NotFoundError):
                collect(query)
        sent = []
        for query in (
            account.skip_errors(),
            step(account).skip_errors(),
            step(account.skip_errors()),
        ):
            caplog.clear()
            before = client.stats.requests
            assert collect(query) == []
            assert [message[:21] for message in caplog.messages] == ["skipping after error:"]
            sent.append(client.stats.requests - before)
        assert sent[1] == sent[2]


#: What the methods below take, where "1" would not do.
GIVEN: dict[str, tuple[str, ...]] = {
    "bluesky post": ("https://bsky.app/profile/gone.example/post/1",),
    "bluesky feed": ("https://bsky.app/profile/gone.example/feed/1",),
    "bluesky list": ("https://bsky.app/profile/gone.example/lists/1",),
    "github repo": ("gone/gone",),
    "tumblr post": ("gone", "1"),
}


def singles(name: str) -> list[str]:
    """The methods of a platform's client that raise NotFoundError for the one thing they get."""
    cls = all_platforms()[name]
    return [
        method
        for method, function in vars(cls).items()
        if inspect.isfunction(function)
        and re.search(r":raises NotFoundError: When\s+iterated", inspect.getdoc(function) or "")
    ]


@pytest.mark.parametrize("name", MISSING)
def test_every_lookup_of_one_thing_is_covered(name, collect):
    client = MISSING[name].client(transport=MockTransport(lambda _: MISSING["github"].answer))
    instant(client)
    assert singles(name)
    for method in singles(name):
        query = getattr(client, method)(*GIVEN.get(f"{name} {method}", ("1",)))
        with pytest.raises(NotFoundError):
            collect(query)
        assert collect(query.skip_errors()) == [], method


def test_a_status_from_another_server_is_covered(collect):
    found = json_response({"statuses": []})
    client = Mastodon(
        "https://mastodon.example", access_token="the-token", transport=MockTransport([found] * 2)
    )
    status = client.status("https://elsewhere.example/@ada/1")
    with pytest.raises(NotFoundError):
        collect(status)
    assert collect(status.skip_errors()) == []


def test_a_request_for_several_profiles_is_covered_on_bluesky(collect):
    def handle(request: Request) -> Response:
        if "h3.example" in request.params["actors"]:
            return bluesky_answer()
        return json_response({"profiles": [{"did": who} for who in request.params["actors"]]})

    client = Bluesky(transport=MockTransport(handle))
    profiles = client.profiles([f"h{n}.example" for n in range(30)])
    with pytest.raises(NotFoundError):
        collect(profiles)
    # As with lookups on other platforms, the rest of the request goes with it.
    assert len(collect(profiles.skip_errors())) == 5
