"""Queries that start from several accounts or posts, looked up one at a time or many at once."""

from __future__ import annotations

import io
import itertools
import json
import logging
import re
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

import pytest

from socialreaper import (
    AuthenticationError,
    Bluesky,
    Client,
    ConfigurationError,
    Facebook,
    ForbiddenError,
    GitHub,
    HackerNews,
    Item,
    Kick,
    Mastodon,
    NotFoundError,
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
from socialreaper.cli import main
from socialreaper.testing import MockTransport, instant, json_response

#: The accounts that every server below has.
KNOWN = ("ann", "bob", "cat", "dan")
#: What each of them has made.
MADE = 3

NOT_FOUND = json_response({"message": "Not Found"}, 404)


def made(name: str, key: str = "id") -> list[Item]:
    return [{key: f"{name}{n}"} for n in range(MADE)]


def github(request: Request) -> Response:
    kind, name, *rest = request.url.removeprefix("https://api.github.com/").split("/")
    if kind == "repos":
        name, *rest = rest
        found = {"full_name": f"o/{name}"}
    else:
        found = {"login": name}
    if name not in KNOWN:
        return NOT_FOUND
    if not rest:
        return json_response(found)
    return json_response(made(name)[: int(request.params["per_page"])])


def hackernews(request: Request) -> Response:
    kind, name = request.url.split("/v0/")[-1].removesuffix(".json").split("/")
    if kind == "item":
        return json_response({"id": f"{KNOWN[int(name) // 10]}{int(name) % 10}"})
    if name not in KNOWN:
        return json_response(None)
    first = 10 * KNOWN.index(name)
    return json_response({"id": name, "submitted": list(range(first, first + MADE))})


def mastodon(request: Request) -> Response:
    path = request.url.split("/api/v1/")[-1]
    if path == "accounts/lookup":
        name = request.params["acct"].partition("@")[0]
        found = {"id": str(KNOWN.index(name)), "acct": name} if name in KNOWN else None
        return NOT_FOUND if found is None else json_response(found)
    if path == "accounts":
        # In an order of its own, without those it does not know.
        ids = [n for n in range(len(KNOWN)) if str(n) in request.params["id[]"]]
        return json_response([{"id": str(n), "acct": KNOWN[n]} for n in ids])
    return json_response(made(KNOWN[int(path.split("/")[1])]))


def tumblr(request: Request) -> Response:
    _, name, step = request.url.split("/v2/")[-1].split("/")
    name = name.removesuffix(".tumblr.com")
    if name not in KNOWN:
        return json_response({"meta": {"status": 404, "msg": "Not Found"}, "response": []}, 404)
    if step == "info":
        return json_response({"meta": {"status": 200}, "response": {"blog": {"name": name}}})
    posts = [] if "before" in request.params else made(name, "id_string")
    posts = [{**post, "timestamp": 100 - n} for n, post in enumerate(posts)]
    return json_response({"meta": {"status": 200}, "response": {"posts": posts}})


def threads(request: Request) -> Response:
    name = request.params["username"]
    if request.url.endswith("/profile_lookup"):
        return json_response({"username": name} if name in KNOWN else {})
    return json_response({"data": made(name)})


def facebook(request: Request) -> Response:
    name, *step = request.url.split("/v", 1)[1].split("/")[1:]
    if name not in KNOWN:
        error = {"message": "Object does not exist", "code": 100, "error_subcode": 33}
        return json_response({"error": error}, 400)
    return json_response({"data": made(name)} if step else {"id": name})


def channel_id(name: str) -> str:
    return "UC" + name.ljust(22, "-")


def youtube(request: Request) -> Response:
    params = request.params
    if request.url.endswith("/commentThreads"):
        return json_response({"items": made(params["allThreadsRelatedToChannelId"][2:5])})
    names = [id[2:].strip("-") for id in params.get("id", "").split(",")]
    names += [params.get("forHandle", "")[1:], params.get("forUsername", "").removeprefix("old-")]
    # In an order of its own, and five to a page unless more are asked for.
    found = [{"id": channel_id(name)} for name in reversed(KNOWN) if name in names]
    return json_response({"items": found[: int(params.get("maxResults", 5))]})


class Case(NamedTuple):
    """One platform's way to start from several accounts."""

    client: Callable[..., Any]
    answer: Callable[[Request], Response]
    start: Callable[[Any, Any], Query[Any]]
    step: Callable[[Any, int | None], Query[Any]]
    #: How each account is named, first by its plain name and then in other ways.
    forms: tuple[str, ...]


CASES = {
    "facebook pages": Case(
        lambda **options: Facebook("the-token", **options),
        facebook,
        lambda client, ids: client.pages(ids),
        lambda pages, limit: pages.posts(limit=limit),
        ("{}", "{}/"),
    ),
    "github orgs": Case(
        GitHub,
        github,
        lambda client, logins: client.orgs(logins),
        lambda orgs, limit: orgs.repos(limit=limit),
        ("{}", "@{}", "https://github.com/{}"),
    ),
    "github repos": Case(
        GitHub,
        github,
        lambda client, names: client.repos(names),
        lambda repos, limit: repos.issues(limit=limit),
        ("o/{}", "https://github.com/o/{}", "github.com/o/{}.git"),
    ),
    "github users": Case(
        GitHub,
        github,
        lambda client, logins: client.users(logins),
        lambda users, limit: users.repos(limit=limit),
        ("{}", "@{}", "https://github.com/{}"),
    ),
    "hackernews users": Case(
        HackerNews,
        hackernews,
        lambda client, names: client.users(names),
        lambda users, limit: users.submissions(limit=limit),
        ("{}", "https://news.ycombinator.com/user?id={}"),
    ),
    "mastodon accounts": Case(
        lambda **options: Mastodon("m.test", **options),
        mastodon,
        lambda client, names: client.accounts(names),
        lambda accounts, limit: accounts.statuses(limit=limit),
        ("{}", "@{}@m.test", "https://m.test/@{}"),
    ),
    "threads profiles": Case(
        lambda **options: Threads("the-token", **options),
        threads,
        lambda client, names: client.profiles(names),
        lambda profiles, limit: profiles.posts(limit=limit),
        ("{}", "@{}", "https://www.threads.com/@{}"),
    ),
    "tumblr blogs": Case(
        lambda **options: Tumblr("the-api-key", **options),
        tumblr,
        lambda client, names: client.blogs(names),
        lambda blogs, limit: blogs.posts(limit=limit),
        ("{}", "@{}", "{}.tumblr.com", "https://www.tumblr.com/{}"),
    ),
    "youtube channels": Case(
        lambda **options: YouTube("the-api-key", **options),
        youtube,
        lambda client, names: client.channels(names),
        lambda channels, limit: channels.comments(limit=limit),
        ("{}", "@{}", "https://www.youtube.com/@{}"),
    ),
}

every = pytest.mark.parametrize("name", CASES)


def build(
    name: str, answer: Callable[[Request], Response] | None = None, **options: Any
) -> tuple[Any, MockTransport]:
    transport = MockTransport(answer or CASES[name].answer)
    client = CASES[name].client(transport=transport, retry=Retry(attempts=0), **options)
    instant(client)
    return client, transport


def start(name: str, client: Any, accounts: Iterable[str]) -> Query[Any]:
    form = CASES[name].forms[0]
    return CASES[name].start(client, [form.format(account) for account in accounts])


def labels(items: Iterable[Item]) -> list[str]:
    """The names of accounts, or of what they made."""
    keys = ("login", "full_name", "acct", "username", "name", "id_string", "id")
    found = [str(next(item[key] for key in keys if key in item)) for item in items]
    return [re.sub(r"^(o/|UC)|-*$", "", label) for label in found]


def children(*accounts: str, limit: int = MADE) -> list[str]:
    return [f"{account}{n}" for account in accounts for n in range(limit)]


@every
def test_accounts_come_in_the_order_asked_for_without_those_not_found(name, collect, caplog):
    client, transport = build(name)
    query = start(name, client, ["cat", "gone", "ann", "bob"])
    assert labels(collect(query)) == ["cat", "ann", "bob"]
    assert len(transport.requests) == 4
    [message] = caplog.messages
    assert message.startswith("skipping after error:")
    assert start(name, client, []).collect() == []
    assert len(transport.requests) == 4


@every
def test_an_account_counts_once_in_whichever_form_it_is_given(name):
    case = CASES[name]
    client, transport = build(name)
    forms = [form.format(account) for account in ("ann", "bob") for form in case.forms]
    assert labels(case.start(client, forms).collect()) == ["ann", "bob"]
    assert labels(case.start(client, ", ".join(forms)).collect()) == ["ann", "bob"]
    assert len(transport.requests) == 4


@every
def test_the_steps_that_follow_count_for_each_account(name, collect):
    client, transport = build(name)
    accounts = start(name, client, ["ann", "gone", "cat"])
    assert labels(collect(CASES[name].step(accounts, None))) == children("ann", "cat")
    assert labels(collect(CASES[name].step(accounts, 2))) == children("ann", "cat", limit=2)
    asked = [json.dumps([request.url, dict(request.params)]) for request in transport.requests]
    # Once for each time that it was looked up.
    assert sum("gone" in request for request in asked) == 2


@every
@pytest.mark.parametrize("limit", [None, 2])
@pytest.mark.parametrize("total", [None, 5])
def test_a_query_goes_on_in_the_middle_of_any_account(name, limit, total):
    client, _ = build(name)

    def query() -> Query[Any]:
        accounts = start(name, client, ["bob", "gone", "ann", "dan", "cat"])
        found = CASES[name].step(accounts, limit)
        return found if total is None else found.limit(total)

    want = labels(query())
    assert want == children("bob", "ann", "dan", "cat", limit=limit or MADE)[:total]
    for taken in range(len(want) + 2):
        iterator = iter(query())
        first = labels(itertools.islice(iterator, taken))
        checkpoint = json.loads(json.dumps(iterator.checkpoint))
        assert first + labels(query().resume(checkpoint)) == want, taken


@every
def test_a_file_belongs_to_one_list_of_accounts(name, tmp_path):
    client, _ = build(name)
    step = CASES[name].step
    first = iter(
        step(start(name, client, ["ann", "bob"]), None).resumable(tmp_path / "progress.json")
    )
    assert labels(itertools.islice(first, 4)) == [*children("ann"), "bob0"]
    first.save_checkpoint()
    other = step(start(name, client, ["ann", "cat"]), None).resumable(tmp_path / "progress.json")
    with pytest.raises(ConfigurationError, match="different query"):
        other.collect()
    same = step(start(name, client, ["ann", "bob"]), None).resumable(tmp_path / "progress.json")
    assert labels(same) == ["bob1", "bob2"]


def refusing(name: str, status: int) -> Callable[[Request], Response]:
    """The platform's server, which answers ``status`` to anything about bob while told to."""

    def answer(request: Request) -> Response:
        text = json.dumps([request.url, dict(request.params)])
        about = "bob" in text or "accounts/1" in text
        if about and answer.on:  # ty: ignore[unresolved-attribute]
            error = {"code": status, "message": "no", "errors": [{"reason": "forbidden"}]}
            return json_response({"error": error, "message": "no"}, status)
        return CASES[name].answer(request)

    answer.on = True  # ty: ignore[unresolved-attribute]
    return answer


@every
def test_an_error_that_is_not_about_one_account_stops_the_query(name):
    # Hacker News has no credentials that it could refuse.
    status, error = (500, ServerError) if name == "hackernews users" else (401, AuthenticationError)
    answer = refusing(name, status)
    client, _ = build(name, answer)
    query = CASES[name].step(start(name, client, ["ann", "bob", "cat"]), None).skip_errors()
    iterator = iter(query)
    assert labels(itertools.islice(iterator, MADE)) == children("ann")
    with pytest.raises(error):
        next(iterator)
    answer.on = False  # ty: ignore[unresolved-attribute]
    rest = query.resume(iterator.checkpoint)
    assert labels(rest) == children("bob", "cat")


@every
def test_only_an_account_that_is_not_there_is_left_out_unasked(name, collect):
    client, _ = build(name, refusing(name, 403))
    query = CASES[name].step(start(name, client, ["ann", "bob", "cat"]), None)
    with pytest.raises(ForbiddenError):
        collect(query)
    assert labels(collect(query.skip_errors())) == children("ann", "cat")


@every
def test_a_missing_account_can_be_made_to_stop_the_query(name, collect):
    client, _ = build(name)
    accounts = start(name, client, ["ann", "gone", "cat"])
    for query in (accounts, CASES[name].step(accounts, None)):
        with pytest.raises(NotFoundError):
            collect(query.raise_errors())
        assert collect(query.raise_errors().skip_errors()) == collect(query)


@every
def test_what_an_account_made_can_have_its_name(name):
    client, _ = build(name)
    accounts = start(name, client, ["ann", "cat"])
    items = CASES[name].step(accounts, 1).with_parent("made_by").collect()
    keys = [accounts._key(account) for account in accounts]
    assert [item["made_by"] for item in items] == keys
    assert len(set(keys)) == 2
    with pytest.raises(ConfigurationError, match=r"with_parent\(\)"):
        accounts.with_parent()


@every
def test_a_name_that_cannot_be_one_is_refused_before_any_request(name):
    client, transport = build(name)
    form = CASES[name].forms[0]
    # Where the name is part of the path, dots would ask another endpoint.
    in_path = name not in ("mastodon accounts", "threads profiles", "youtube channels")
    for wrong in ("", " ", *([form.format("..")] if in_path else [])):
        with pytest.raises(ConfigurationError):
            CASES[name].start(client, [form.format("ann"), wrong])
    assert transport.requests == []


@every
def test_the_command_takes_accounts_as_words(name, monkeypatch):
    platform, method = name.split()
    transport = MockTransport(CASES[name].answer)
    cls = type(CASES[name].client(transport=transport))
    client = CASES[name].client(transport=transport)
    monkeypatch.setattr(cls, "from_env", classmethod(lambda cls, **options: client))
    step = {
        "facebook pages": "posts",
        "github repos": "issues",
        "hackernews users": "submissions",
        "mastodon accounts": "statuses",
        "threads profiles": "posts",
        "tumblr blogs": "posts",
        "youtube channels": "comments",
    }.get(name, "repos")
    form = CASES[name].forms[0]
    accounts = [form.format("cat"), form.format("ann")]
    out, err = io.StringIO(), io.StringIO()
    line = [platform, method, *accounts, step, "--limit", "2"]
    assert main(line, platforms={platform: cls}, stdout=out, stderr=err) == 0, err.getvalue()
    items = [json.loads(line) for line in out.getvalue().splitlines()]
    assert labels(items) == children("cat", "ann", limit=2)


# -- many in one request ------------------------------------------------------

DID = "did:plc:ann"


def answer(body: Any, status: int = 200) -> Callable[[Request], Response]:
    return lambda request: json_response(body, status)


def items(*ids: Any, key: str = "id", name: str = "data") -> Callable[[Request], Response]:
    return answer({name: [{key: id} for id in ids]})


def sky(request: Request) -> Response:
    if request.url.endswith("resolveHandle"):
        if request.params["handle"] == "typo.test":
            return json_response(
                {"error": "InvalidRequest", "message": "Unable to resolve handle"}, 400
            )
        return json_response({"did": DID})
    if request.url.endswith("getProfiles"):
        return json_response({"profiles": [{"did": DID, "handle": "ann.test"}]})
    return json_response({"posts": [{"uri": f"at://{DID}/app.bsky.feed.post/1"}]})


#: A client, its query, what the API answers, and the names that are not found.
LOOKUPS: dict[str, tuple[Client, Callable[[Any], Query[Any]], Any, list[Any]]] = {
    "x users": (
        X("t"),
        lambda c: c.users(["Ann", "typo"]),
        items("ann", key="username"),
        ["typo"],
    ),
    "x users by id": (X("t"), lambda c: c.users(ids=[1, 8, 9]), items("1"), ["8", "9"]),
    "x posts": (X("t"), lambda c: c.posts([1, 9]), items("1"), ["9"]),
    "twitch users": (
        Twitch("i", access_token="t"),
        lambda c: c.users(["Ann", "typo"]),
        items("ann", key="login"),
        ["typo"],
    ),
    "twitch games": (
        Twitch("i", access_token="t"),
        lambda c: c.games(ids=[1, 9]),
        items("1"),
        ["9"],
    ),
    "kick channels": (
        Kick(access_token="t"),
        lambda c: c.channels(["Ann", "typo"]),
        items("ann", key="slug"),
        ["typo"],
    ),
    "kick users": (
        Kick(access_token="t"),
        lambda c: c.users([1, 9]),
        items(1, key="user_id"),
        [9],
    ),
    "kick categories": (
        Kick(access_token="t"),
        lambda c: c.categories(ids=[1, 9]),
        items(1),
        [9],
    ),
    "youtube videos": (
        YouTube("k"),
        lambda c: c.videos(["aaaaaaaaaaa", "bbbbbbbbbbb"]),
        items("aaaaaaaaaaa", name="items"),
        ["bbbbbbbbbbb"],
    ),
    "youtube channels": (
        YouTube("k"),
        lambda c: c.channels(["UC" + "a" * 22, "UC" + "b" * 22]),
        items("UC" + "a" * 22, name="items"),
        ["UC" + "b" * 22],
    ),
    "mastodon accounts": (
        Mastodon("m.test"),
        lambda c: c.accounts(ids=[1, 9]),
        answer([{"id": "1"}]),
        ["9"],
    ),
    "stackexchange users": (
        StackExchange(),
        lambda c: c.users([1, 9], site="stackoverflow"),
        items(1, key="user_id", name="items"),
        [9],
    ),
    "bluesky profiles": (
        Bluesky(),
        lambda c: c.profiles(["Ann.test", "typo.test"]),
        sky,
        ["typo.test"],
    ),
    "bluesky posts": (
        Bluesky(),
        lambda c: c.posts([f"at://{DID}/app.bsky.feed.post/{key}" for key in (1, 9)]),
        sky,
        [f"at://{DID}/app.bsky.feed.post/9"],
    ),
    "bluesky posts by handle": (
        Bluesky(),
        lambda c: c.posts([f"at://{n}.test/app.bsky.feed.post/1" for n in ("ann", "typo")]),
        sky,
        ["at://typo.test/app.bsky.feed.post/1"],
    ),
    "hackernews items": (
        HackerNews(),
        lambda c: c.items([1, 9]),
        lambda request: json_response(None if request.url.endswith("/9.json") else {"id": 1}),
        ["9"],
    ),
}


def offline(client: Client, handler: Callable[[Request], Response]) -> Client:
    client._transport = MockTransport(handler)
    instant(client)
    return client


@pytest.fixture(params=LOOKUPS)
def lookup(request) -> tuple[Query[Any], list[Any]]:
    client, query, handler, missing = LOOKUPS[request.param]
    return query(offline(client, handler)), missing


def test_a_name_that_is_not_found_is_left_out_with_a_warning(lookup, caplog):
    query, missing = lookup
    iterator = iter(query)
    with caplog.at_level(logging.WARNING, "socialreaper"):
        assert len(list(iterator)) == 1
    assert iterator.skipped == len(missing)
    assert [str(skipped.parent) for skipped in iterator.first_skipped] == [*map(str, missing)]
    assert len(caplog.messages) == 1
    assert caplog.messages[0].startswith("skipping after error: ")


def test_a_name_that_is_not_found_is_an_error_when_asked(lookup):
    query, _ = lookup
    iterator = iter(query.raise_errors())
    assert next(iterator)
    with pytest.raises(NotFoundError):
        next(iterator)


def test_the_error_says_which_names_were_not_found():
    client = offline(X("t"), items("1"))
    with pytest.raises(NotFoundError, match=r"^x: nothing found for 2, 3, 4$"):
        client.posts([1, 2, 3, 4]).raise_errors().collect()
    with pytest.raises(NotFoundError, match=r"for 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 and 9 more$"):
        client.posts(range(1, 21)).raise_errors().collect()


@pytest.mark.parametrize(
    ("client", "query", "handler"),
    [
        # Off air.
        (
            Kick(access_token="t"),
            lambda c: c.livestreams(broadcaster_user_id=[1, 9]),
            items(1, key="broadcaster_user_id"),
        ),
        # Could be older than that.
        (
            StackExchange(),
            lambda c: c.questions([1, 9], site="stackoverflow", params={"fromdate": 5}),
            items(1, key="question_id", name="items"),
        ),
        # A deleted member.
        (
            Twitch("i", access_token="t"),
            lambda c: c.team("a").users(),
            lambda request: json_response(
                {"data": [{"id": "1"}]}
                if request.url.endswith("/users")
                else {"data": [{"id": "5", "users": [{"user_id": "1"}, {"user_id": "9"}]}]}
            ),
        ),
        # Found, but without the field that says which it is, or with something else in it.
        (X("t"), lambda c: c.users(["ann", "bob"]), answer({"data": [{"name": "Ann"}]})),
        (
            Kick(access_token="t"),
            lambda c: c.channels(["a_b", "typo"]),
            items("a-b", key="slug"),
        ),
    ],
)
def test_nothing_is_said_where_it_need_not_be_a_mistake(client, query, handler, caplog):
    iterator = iter(query(offline(client, handler)))
    assert len(list(iterator)) == 1
    assert (iterator.skipped, caplog.messages) == (0, [])


def test_an_account_asked_for_in_two_ways_does_not_hide_one_that_is_missing():
    client = offline(Bluesky(), sky)
    iterator = iter(client.profiles([DID, "ann.test", "typo.test"]))
    assert len(list(iterator)) == 1
    assert [skipped.parent for skipped in iterator.first_skipped] == ["typo.test"]


def test_a_lookup_that_fails_is_not_taken_for_names_that_were_not_found():
    client = offline(Twitch("i", access_token="t"), answer({"message": "Not Found"}, 404))
    with pytest.raises(NotFoundError, match="HTTP 404"):
        client.videos([1, 2]).collect()
