"""``since`` on the lists that come newest first from an API with no filter for dates."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Callable
from datetime import date
from typing import Any, NamedTuple

import pytest

from socialreaper import (
    Bluesky,
    ConfigurationError,
    Item,
    Mastodon,
    Query,
    Request,
    Response,
    Twitch,
    YouTube,
)
from socialreaper.cli import main
from socialreaper.testing import MockTransport, instant, json_response

#: How many items each list has, one a day, and how many of them are in a page.
ITEMS, PAGE = 10, 2
#: When the fourth item of each list was posted. It is the last from that day on.
SINCE = "2026-12-27T12:00:00Z"
NEW = 4


def day(number: int) -> str:
    return f"2026-12-{30 - number:02}T12:00:00Z"


class Servers:
    """The four APIs, with the same list for every account. ``dates`` replaces some of its dates."""

    def __init__(self, dates: dict[int, Any] | None = None) -> None:
        self.dates = [(dates or {}).get(number, day(number)) for number in range(ITEMS)]

    def page(self, start: Any) -> tuple[list[int], str | None]:
        numbers = list(range(ITEMS))[int(start or 0) :][:PAGE]
        following = numbers[-1] + 1
        return numbers, str(following) if following < ITEMS else None

    def bluesky(self, request: Request) -> Response:
        method, params = request.url.rsplit(".", 1)[-1], request.params
        if method == "createSession":
            return json_response({"accessJwt": "a", "refreshJwt": "r", "did": "did:plc:me"})
        if method == "getProfiles":
            return json_response({"profiles": [{"did": did} for did in params["actors"]]})
        owner = params.get("actor", "ann")
        numbers, cursor = self.page(params.get("cursor"))
        feed = [
            {
                "post": {
                    "uri": f"{owner}{n}",
                    "indexedAt": self.dates[n],
                    "record": {"createdAt": self.dates[n]},
                }
            }
            for n in numbers
        ]
        return json_response({"feed": feed, **({"cursor": cursor} if cursor else {})})

    def mastodon(self, request: Request) -> Response:
        path = request.url.split("/api/v1/")[-1]
        if path == "accounts/lookup":
            return json_response({"id": request.params["acct"]})
        numbers, following = self.page(request.params.get("max_id"))
        owner = path.split("/")[1]
        link = {"Link": f'<https://m.test/?max_id={following}>; rel="next"'} if following else {}
        statuses = [{"id": f"{owner}{n}", "created_at": self.dates[n]} for n in numbers]
        return json_response(statuses, headers=link)

    def twitch(self, request: Request) -> Response:
        if request.url.endswith("/token"):
            return json_response({"access_token": "t", "expires_in": 3600})
        if request.url.endswith("/users"):
            return json_response({"data": [{"id": n, "login": n} for n in request.params["login"]]})
        numbers, cursor = self.page(request.params.get("after"))
        owner = request.params["user_id"]
        # A video can be made long before it is published, and the list goes by the second.
        videos = [
            {"id": f"{owner}{n}", "created_at": "2020-01-01T00:00:00Z", "published_at": at}
            for n, at in ((n, self.dates[n]) for n in numbers)
        ]
        return json_response({"data": videos, "pagination": {"cursor": cursor} if cursor else {}})

    def youtube(self, request: Request) -> Response:
        path, params = request.url.rsplit("/", 1)[-1], request.params
        if path == "channels":
            name = params["forHandle"].removeprefix("@")
            playlists = {"relatedPlaylists": {"uploads": name}}
            return json_response({"items": [{"id": name, "contentDetails": playlists}]})
        if path == "videos":
            return json_response({"items": [{"id": id} for id in params["id"].split(",")]})
        numbers, token = self.page(params.get("pageToken"))
        items = [
            {
                "id": f"{params['playlistId']}{n}",
                "snippet": {"publishedAt": self.dates[n]},
                "contentDetails": {
                    "videoId": f"{params['playlistId']}{n}",
                    "videoPublishedAt": self.dates[n],
                },
            }
            for n in numbers
        ]
        return json_response({"items": items, **({"nextPageToken": token} if token else {})})


class Case(NamedTuple):
    """A step that takes ``since``."""

    client: Callable[..., Any]
    step: Callable[..., Query[Any]]
    #: The end of the address that its list is at.
    path: str
    command: str


SIGNED_IN = {"identifier": "ann.example", "app_password": "the-app-password"}
LIST = "at://did:plc:ann/app.bsky.graph.list/1"

CASES = {
    "bluesky posts": Case(
        Bluesky,
        lambda client, names, **options: client.profiles(names).posts(**options),
        "getAuthorFeed",
        "profiles ann,bob posts",
    ),
    "bluesky posts of a list": Case(
        Bluesky,
        lambda client, names, **options: client.list(LIST).posts(**options),
        "getListFeed",
        f"list {LIST} posts",
    ),
    "bluesky timeline": Case(
        lambda **options: Bluesky(**SIGNED_IN, **options),
        lambda client, names, **options: client.timeline(**options),
        "getTimeline",
        "timeline",
    ),
    "mastodon statuses": Case(
        lambda **options: Mastodon("m.test", **options),
        lambda client, names, **options: client.accounts(names).statuses(**options),
        "/statuses",
        "accounts ann,bob statuses",
    ),
    "twitch videos": Case(
        lambda **options: Twitch("the-id", "the-secret", **options),
        lambda client, names, **options: client.users(names).videos(**options),
        "/videos",
        "users ann,bob videos",
    ),
    "youtube uploads": Case(
        lambda **options: YouTube("the-key", **options),
        lambda client, names, **options: client.channels(names).uploads(**options),
        "/playlistItems",
        "channels ann,bob uploads",
    ),
    "youtube videos": Case(
        lambda **options: YouTube("the-key", **options),
        lambda client, names, **options: client.channels(names).videos(**options),
        "/playlistItems",
        "channels ann,bob videos",
    ),
}
#: Those that can start from several accounts.
SEVERAL = [name for name in CASES if name not in ("bluesky posts of a list", "bluesky timeline")]

every = pytest.mark.parametrize("name", CASES)


def build(name: str, dates: dict[int, Any] | None = None) -> tuple[Any, MockTransport]:
    transport = MockTransport(getattr(Servers(dates), name.split()[0]))
    client = CASES[name].client(transport=transport)
    instant(client)
    return client, transport


def ids(items: list[Item]) -> list[str]:
    return [item["post"]["uri"] if "post" in item else item["id"] for item in items]


def posted(*names: str, count: int = NEW) -> list[str]:
    return [f"{name}{n}" for name in names for n in range(count)]


@every
def test_the_list_ends_at_the_first_older_item(name, collect):
    client, transport = build(name)
    assert ids(collect(CASES[name].step(client, ["ann"], since=SINCE))) == posted("ann")
    pages = [one for one in transport.requests if one.url.endswith(CASES[name].path)]
    assert len(pages) == 3
    # The dates are not sent, as these APIs have no parameter for them.
    assert not any("2026" in str(one.params) for one in transport.requests)

    client, _ = build(name)
    later = CASES[name].step(client, ["ann"], since="2026-12-27T12:00:01Z")
    assert ids(collect(later)) == posted("ann", count=NEW - 1)
    client, _ = build(name)
    assert ids(collect(CASES[name].step(client, ["ann"]))) == posted("ann", count=ITEMS)


@pytest.mark.parametrize("name", SEVERAL)
def test_each_account_ends_on_its_own(name, collect):
    step = CASES[name].step
    client, _ = build(name)
    assert ids(collect(step(client, ["ann", "bob"], since=SINCE))) == posted("ann", "bob")
    few = step(client, ["ann", "bob"], since=SINCE, limit=3)
    assert ids(collect(few)) == posted("ann", "bob", count=3)
    many = step(client, ["ann", "bob"], since=SINCE, limit=9)
    assert ids(collect(many)) == posted("ann", "bob")
    assert ids(collect(many.limit(5))) == [*posted("ann"), "bob0"]


@pytest.mark.parametrize("name", SEVERAL)
def test_a_query_can_go_on_from_every_item(name, mode):
    client, _ = build(name)
    query = CASES[name].step(client, ["ann", "bob"], since=SINCE, limit=9)

    async def part(iterator: Any, count: int) -> list[Item]:
        return [await anext(iterator) for _ in range(count)]

    for count in range(2 * NEW + 1):
        if mode == "sync":
            iterator = iter(query)
            taken = [next(iterator) for _ in range(count)]
            rest = query.resume(iterator.checkpoint).collect()
        else:
            iterator = aiter(query)
            taken = asyncio.run(part(iterator, count))
            rest = asyncio.run(query.resume(iterator.checkpoint).acollect())
        assert ids([*taken, *rest]) == posted("ann", "bob")


@every
def test_a_run_that_since_ended_is_complete(name, tmp_path):
    client, transport = build(name)
    progress = tmp_path / "progress.json"
    query = CASES[name].step(client, ["ann"], since=SINCE, limit=9).resumable(progress)
    iterator = iter(query)
    assert ids(list(iterator)) == posted("ann")
    assert iterator.ended == "complete"
    before = len(transport.requests)
    assert query.collect() == []
    assert len(transport.requests) == before


@every
@pytest.mark.parametrize("unreadable", [None, "", "soon", "2026", 12345678901234567, {"at": 1}])
def test_an_item_with_a_date_that_cannot_be_read_does_not_end_the_list(name, unreadable, collect):
    client, _ = build(name, {1: unreadable})
    assert ids(collect(CASES[name].step(client, ["ann"], since=SINCE))) == posted("ann")


@every
def test_dates_are_compared_as_times_and_not_as_text(name, collect):
    forms = {
        2: "2026-12-29T02:00:00+14:00",
        3: "2026-12-27T12:00:00.000Z",
        4: "2026-12-27T23:59:59.999999+12:00",
    }
    client, _ = build(name, forms)
    for since in (SINCE, "2026-12-27T22:00:00+10:00", 1798372800, "2026-12-27 12:00"):
        found = collect(CASES[name].step(client, ["ann"], since=since))
        assert ids(found) == posted("ann"), since
    found = collect(CASES[name].step(client, ["ann"], since=date(2026, 12, 27)))
    assert ids(found) == posted("ann", count=NEW + 1)


@every
@pytest.mark.parametrize("typed", ["yesterday", "2026-12", "1798372800__bafy", "", "20261399"])
def test_a_since_that_is_no_time_is_refused(name, typed):
    client, transport = build(name)
    with pytest.raises(ConfigurationError, match=r"is not a time|is empty|no such date"):
        CASES[name].step(client, ["ann"], since=typed)
    assert transport.requests == []


@every
def test_the_command_line_takes_since(name, monkeypatch):
    platform = name.split()[0]
    client, _ = build(name)
    cls = type(client)
    monkeypatch.setattr(cls, "from_env", classmethod(lambda cls, **options: client))

    def run(*words: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        line = [platform, *CASES[name].command.split(), *words]
        status = main(line, platforms={platform: cls}, stdout=out, stderr=err)
        return status, out.getvalue(), err.getvalue()

    status, out, err = run("--since", "2026-12-28")
    assert status == 0, err
    names = ("ann", "bob") if name in SEVERAL else ("ann",)
    assert ids([json.loads(line) for line in out.splitlines()]) == posted(*names, count=3)
    status, out, err = run("--since", "yesterday")
    assert (status, out) == (2, "")
    assert "since='yesterday' is not a time" in err
    assert "at or after this time" in " ".join(run("--help")[1].split())
