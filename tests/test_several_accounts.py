"""Queries that start from several accounts, on the platforms that look them up one at a time."""

from __future__ import annotations

import io
import itertools
import json
import re
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

import pytest

from socialreaper import (
    AuthenticationError,
    ConfigurationError,
    Facebook,
    ForbiddenError,
    GitHub,
    HackerNews,
    Item,
    Mastodon,
    NotFoundError,
    Query,
    Request,
    Response,
    Retry,
    ServerError,
    Threads,
    Tumblr,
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
        ("o/{}", "https://github.com/o/{}", "github.com/o/{}/issues"),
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
